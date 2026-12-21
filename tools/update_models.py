#!/usr/bin/env python3
"""Rebuild site/data/models.json from Hugging Face (public API, no token).
Only facts that were actually fetched are written. Missing -> omitted/null."""
import json, re, sys, datetime, urllib.request, pathlib
HERE = pathlib.Path(__file__).parent
OUT = HERE.parent / "site" / "data" / "models.json"
TODAY = datetime.date.today().isoformat()
QUANTS = ["Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0"]

def get(url, raw=False):
    req = urllib.request.Request(url, headers={"User-Agent": "llm-advisor-updater"})
    with urllib.request.urlopen(req, timeout=30) as r:
        b = r.read()
    return b.decode() if raw else json.loads(b)

def text_cfg(c):
    # language-model part of the config: text_config (Gemma/Qwen VLMs), llm_config (Nemotron VL), else the top level
    return c.get("text_config") or c.get("llm_config") or c

def kv_from_config(c):
    t = text_cfg(c)
    bt = t.get("layers_block_type")  # Nemotron-H hybrid: one entry per block (mamba / attention / moe / mlp)
    if not bt and isinstance(t.get("hybrid_override_pattern"), str):  # older Nemotron-H configs: M=mamba, *=attention, E=moe, -=mlp
        bt = [{"M": "mamba", "*": "attention", "E": "moe", "-": "mlp"}[ch] for ch in t["hybrid_override_pattern"]]
    lt = t.get("layer_types")
    shared = t.get("num_kv_shared_layers") or 0
    if lt and shared:  # Gemma 3n/4 E-models: the last N layers reuse earlier layers' KV and allocate no cache of their own
        lt = lt[:len(lt) - shared]
    kvh = t.get("num_key_value_heads"); hd = t.get("head_dim") or t["hidden_size"] // t["num_attention_heads"]
    L = len(bt) if bt else (t.get("num_hidden_layers") or t.get("n_layers"))  # n_layers: Mistral-format params.json
    if t.get("layer_types") and t.get("num_kv_shared_layers"): L = L - t["num_kv_shared_layers"]
    lin_layers, lin_bytes, lin_note = 0, 0, None
    if bt:
        full, swa = bt.count("attention"), 0
        mamba = bt.count("mamba")
        if mamba:  # Mamba-2: f32 SSM state (heads x head_dim x state) + conv state (conv_dim x (kernel-1)), fixed size
            nh, hdm, ds = t["mamba_num_heads"], t["mamba_head_dim"], t["ssm_state_size"]
            conv_dim = nh * hdm + 2 * t["n_groups"] * ds
            per = nh * hdm * ds * 4 + conv_dim * (t["conv_kernel"] - 1) * 4
            lin_layers, lin_bytes = mamba, mamba * per
            lin_note = "Mamba-2 layers keep a fixed-size f32 SSM + conv state (does not grow with context); computed from config.json mamba_* dims."
    elif lt:
        full = sum(1 for x in lt if x == "full_attention")
        swa = sum(1 for x in lt if x == "sliding_attention")
        nlin = sum(1 for x in lt if x == "linear_attention")
        nconv = sum(1 for x in lt if x == "conv")
        if nlin:  # Gated DeltaNet: f32 state (value heads x key dim x value dim) + conv state
            nk, nv = t["linear_num_key_heads"], t["linear_num_value_heads"]
            dk, dv = t["linear_key_head_dim"], t["linear_value_head_dim"]
            per = nv * dk * dv * 4 + (2 * nk * dk + nv * dv) * (t["linear_conv_kernel_dim"] - 1) * 4
            lin_layers, lin_bytes = nlin, nlin * per
            lin_note = "Gated DeltaNet layers keep a fixed-size f32 state (does not grow with context); computed from config.json linear_* dims."
        elif nconv and t.get("conv_L_cache"):  # LFM2 short-convolution layers: hidden_size x L_cache state (counted as f32)
            per = t["hidden_size"] * t["conv_L_cache"] * 4
            lin_layers, lin_bytes = nconv, nconv * per
            lin_note = "Short-convolution (LFM2/LFM3) layers keep a tiny fixed-size state (does not grow with context); computed from config.json hidden_size and conv_L_cache."
    elif t.get("model_type") == "bailing_hybrid" and t.get("layer_group_size"):  # Ling 3.x hybrid-linear: one Gated MLA layer per group of layer_group_size, the rest are KDA (Kimi Delta Attention)
        g = t["layer_group_size"]; full, swa = L // g, 0; nlin = L - full
        nh, dh, kc = t["num_attention_heads"], t["head_dim"], t.get("short_conv_kernel_size") or 4
        per = nh * dh * dh * 4 + 3 * nh * dh * (kc - 1) * 4  # f32 delta-rule state (heads x head_dim^2) + q/k/v short-conv state
        lin_layers, lin_bytes = nlin, nlin * per
        lin_note = (f"KDA (Kimi Delta Attention) linear layers keep a fixed-size f32 state (does not grow with context); {nlin} KDA + {full} MLA layers "
                    f"(one MLA layer per {g}, matching the model card's 5:1 layout); computed from config.json num_attention_heads, head_dim, short_conv_kernel_size.")
    elif t.get("loop_config") and t.get("local_layer_ids") is not None:  # looped transformer (Inkling 2 inkling2_loop): layers core_start..core_end-1 run num_passes times, each pass with its own KV cache
        lc = t["loop_config"]; local = set(t["local_layer_ids"])
        passes = [lc["num_passes"] if lc["core_start"] <= i < lc["core_end"] else 1 for i in range(L)]
        full = sum(p for i, p in enumerate(passes) if i not in local)
        swa = sum(p for i, p in enumerate(passes) if i in local)
        loop_note = (f"Looped layers {lc['core_start']}-{lc['core_end'] - 1} run {lc['num_passes']} times per token and each pass keeps its own KV cache, "
                     f"so the cache counts {sum(passes)} layer evaluations ({full} global, {swa} sliding-window) for {L} physical layers; computed from config.json loop_config and local_layer_ids. "
                     "The small fixed-size short-convolution state is not counted.")
    elif (t.get("num_loops") or 1) > 1:  # whole-stack looped transformer (Nanbeige 4.3 `nanbeige`): all layers run num_loops times; llama.cpp gives each loop slot its own KV cache (src/models/nanbeige.cpp)
        n = t["num_loops"]; full, swa = L * n, 0
        loop_note = (f"All {L} layers run {n} times per token and each pass keeps its own KV cache (weights shared), so the cache counts {L * n} layer evaluations; "
                     "computed from config.json num_loops and num_hidden_layers (llama.cpp src/models/nanbeige.cpp expands the KV to n_layer x n_loops).")
    elif t.get("hybrid_layer_pattern") and isinstance(t.get("gdp"), dict) and isinstance(t.get("dsa"), dict):  # Mistral 5 Nano / NemoChonk (Mistral-format params.json): M = GDP (Gated Delta Product) recurrent layer, * = sparse (DSA) attention layer, E = MoE FFN attached to the preceding mixer
        pat = t["hybrid_layer_pattern"].replace("-", "")
        nlin, full, swa = pat.count("M"), pat.count("*"), 0
        g = t["gdp"]; h, d, v, r, kc = g["n_qk_heads"], g["qk_head_dim"], g["v_head_dim"], g["num_householder"], g["conv_kernel_size"]
        per = d * d * h * 4 + (kc - 1) * h * (d + r * (d + v)) * 4  # f32 state (d x d per head) + short-conv state, as llama.cpp sizes them (llama-hparams n_embd_s / n_embd_r, householder branch)
        lin_layers, lin_bytes = nlin, nlin * per
        L = nlin + full
        dsa = t["dsa"]; idx_dim = dsa["head_dim"] if (dsa.get("sharing") or "").find("full") >= 0 or dsa.get("n_heads") else 0
        nemo = {"gdp_layers": nlin, "kv_heads": t["n_kv_heads"], "head_dim": t["head_dim"], "indexer_dim": idx_dim, "ctx": t.get("max_position_embeddings")}
        lin_note = (f"GDP (Gated Delta Product) recurrent layers keep a fixed-size f32 state ({h} heads x {d} x {d}) plus a short-conv state (does not grow with context); "
                    f"{nlin} GDP + {full} sparse-attention layers, counted from params.json hybrid_layer_pattern (llama.cpp merges the E blocks into 40 blocks). Computed from params.json gdp dims, matching llama.cpp src/models/nemochonk.cpp.")
    else:
        full, swa = L, 0
    out = {"layers": L, "full_layers": full,
           "full_kv_heads": t.get("num_global_key_value_heads") or kvh,
           "full_head_dim": t.get("global_head_dim") or hd}
    if t.get("kv_lora_rank"):  # MLA (DeepSeek-style latent attention): llama.cpp caches one latent of kv_lora_rank + qk_rope_head_dim per token per layer
        lat = t["kv_lora_rank"] + (t.get("qk_rope_head_dim") or 0)
        out.update({"full_kv_heads": 1, "full_head_dim": lat / 2, "mla_note": f"MLA: cached latent of {lat} values per token per layer (kv_lora_rank {t['kv_lora_rank']} + rope {t.get('qk_rope_head_dim') or 0}); stored as K+V of {lat / 2:g} each in this site's math."})
    if shared:
        out["kv_shared_layers"] = shared
    if swa:
        out.update({"swa_layers": swa, "swa_kv_heads": kvh, "swa_head_dim": hd, "window": t.get("sliding_window")})
    if not t.get("loop_config") and (t.get("num_loops") or 1) > 1:
        out["loop_note"] = loop_note
    if t.get("loop_config") and t.get("local_layer_ids") is not None:
        out["loop_note"] = loop_note
        if not t.get("sliding_window") and t.get("sliding_window_size"): out["window"] = t["sliding_window_size"]
        if t.get("swa_num_key_value_heads"): out["swa_kv_heads"] = t["swa_num_key_value_heads"]
        if t.get("swa_head_dim"): out["swa_head_dim"] = t["swa_head_dim"]
    if "nemo" in locals() and t.get("hybrid_layer_pattern") and isinstance(t.get("gdp"), dict):
        out.update({"layers": nemo["gdp_layers"] + full, "full_kv_heads": nemo["kv_heads"], "full_head_dim": nemo["head_dim"] + nemo["indexer_dim"] / 2})
        if nemo["indexer_dim"]:
            out["indexer_note"] = (f"Sparse-attention (DSA) layers cache K and V of {nemo['kv_heads']} head x {nemo['head_dim']} plus the lightning-indexer key ({nemo['indexer_dim']} values per token, llama.cpp llama-memory-hybrid-idx); "
                                    f"stored as K+V of {nemo['head_dim'] + nemo['indexer_dim'] / 2:g} each in this site's math. Attention itself reads at most the indexer's top-2048 tokens, so long-context speed estimates that count the whole cache are conservative.")
    if lin_layers:
        out.update({"linear_layers": lin_layers, "linear_state_gb": round(lin_bytes / 1e9, 4), "linear_note": lin_note})
    return out

def read_factor(c, total):
    """Whole-stack looped dense models: each extra pass re-reads every transformer layer's weights (the embedding table and
    output head are read once), so bytes read per token = file x (1 + (loops-1) x layer_params / total_params).
    Layer params are computed from config.json dims (attention q/k/v/o + gated MLP). Returns (factor, note) or (None, None)."""
    t = text_cfg(c); n = t.get("num_loops") or 1
    if n <= 1 or t.get("loop_config") or not total or t.get("num_experts"): return None, None
    h, nh, kvh, L, ff = t["hidden_size"], t["num_attention_heads"], t["num_key_value_heads"], t["num_hidden_layers"], t["intermediate_size"]
    hd = t.get("head_dim") or h // nh
    per = h * nh * hd + 2 * h * kvh * hd + nh * hd * h + 3 * h * ff
    lp = L * per; f = 1 + (n - 1) * lp / total
    return round(f, 3), (f"Looped model: the {L} layers ({lp / 1e9:.2f}B params, from config.json dims) run {n} times per token, so each token reads the layer weights "
                         f"{n} times and the embedding/output weights once: about {f:.2f}x the file size per token (used for the speed estimate).")

def gguf_sizes(repo):
    tree = get(f"https://huggingface.co/api/models/{repo}/tree/main?recursive=1")
    res = {}
    for q in QUANTS:
        # prefer the plain quant, then Unsloth dynamic UD-<q>, then UD-<q with _XL> (some big repos only ship XL dynamic quants)
        for label in (q, "UD-" + q, "UD-" + q.replace("_M", "_XL")) if q.endswith("_M") else (q, "UD-" + q):
            groups = {}  # one quant may be uploaded twice (root + folder); count one directory only
            for f in tree:
                p = f.get("path", ""); base = p.rsplit("/", 1)[-1]
                if not base.endswith(".gguf") or "mmproj" in base.lower() or "mtp" in p.lower() or base.lower().startswith(("dflash", "dspark")): continue  # skip vision projectors and MTP / DFlash / DSpark draft heads
                if re.search(r"(^|[-_.])" + re.escape(label) + r"(-\d{5}-of-\d{5})?\.gguf$", base) and (label.startswith("UD-") or "UD-" not in base):
                    d = p.rsplit("/", 1)[0] if "/" in p else ""
                    groups.setdefault(d, 0); groups[d] += f.get("size", 0)
            if groups:
                tot = groups[sorted(groups)[0]]
                res[q] = {"label": label, "gb": round(tot / 1e9, 2)}; break
    return res

def main():
    man = json.load(open(HERE / "model_manifest.json"))["models"]
    prev = {}
    if OUT.exists():
        prev = {m["id"]: m for m in json.load(open(OUT))["models"]}
    models, log = [], []
    for m in man:
        try:
            api = get(f"https://huggingface.co/api/models/{m['id']}")
            cfg = get(f"https://huggingface.co/{m.get('config_repo') or m['id']}/resolve/main/{m.get('config_file') or 'config.json'}")  # config_repo: ungated mirror for gated repos; config_file: Mistral-format params.json (noted in manifest)
            q = gguf_sizes(m["gguf"])
        except Exception as e:
            print("FAILED", m["id"], e, file=sys.stderr); continue
        total = api.get("safetensors", {}).get("total")
        if not total and m.get("params_gguf_repo"):  # packed-quant original weights: use the parameter count in the GGUF repo metadata (HF API gguf.total)
            total = (get(f"https://huggingface.co/api/models/{m['params_gguf_repo']}").get("gguf") or {}).get("total")
        card = api.get("cardData") or {}
        lic = card.get("license")
        if lic == "other" and card.get("license_name"): lic = card["license_name"]  # e.g. openmdw-1.1, lfm1.0
        rec = {"id": m["id"], "name": m["name"],
               "params_b": round(total / 1e9, 2) if total else None,
               "moe": m["moe"], "tags": m["tags"], "vision": m["vision"],
               "license": lic, "context_max": text_cfg(cfg).get("max_position_embeddings") or text_cfg(cfg).get("model_max_length"),
               "kv": kv_from_config(cfg), "gguf_repo": m["gguf"], "quants": q,
               "source_url": f"https://huggingface.co/{m['id']}",
               "gguf_source_url": f"https://huggingface.co/{m['gguf']}",
               "last_verified": TODAY}
        if m.get("context_extended"):  # editorial: copied from the model card (YaRN), see manifest
            rec["context_native"] = rec["context_max"]
            rec["context_extended"] = m["context_extended"]
        if m.get("active_b"):
            rec["active_params_b"] = m["active_b"]
            rec["active_source"] = "model card text on source_url"
        rf, rn = read_factor(cfg, total)
        if rf:
            rec["read_factor"] = rf; rec["read_note"] = rn
        if m.get("params_breakdown"):  # editorial: card counts vs stored total (e.g. n-gram embedding / MTP params)
            rec["params_breakdown"] = m["params_breakdown"]
            rec["active_source"] = "model card text on source_url (" + m["params_breakdown"]["note"].split(". ")[0] + ")"
        old = prev.get(m["id"])
        if old and old.get("mlx"): rec["mlx"] = old["mlx"]  # refreshed below by mlx_repos.py
        if old is None: log.append(f"added {m['name']}")
        else:
            for k in ("params_b", "license", "quants", "kv", "context_max", "context_extended", "read_factor"):
                if old.get(k) != rec.get(k): log.append(f"{m['name']}: {k} changed")
        models.append(rec)
    existing = json.load(open(OUT)) if OUT.exists() else {"changelog": []}
    changelog = existing.get("changelog", [])
    if log or not changelog:
        changelog.insert(0, {"date": TODAY, "changes": log or ["initial data"]})
    json.dump({"generated": TODAY, "models": models, "changelog": changelog}, open(OUT, "w"), indent=1)
    print("wrote", OUT, len(models), "models")
    if "--no-mlx" not in sys.argv:  # find/verify mlx-community conversions for every model (new models included)
        import subprocess; subprocess.run([sys.executable, str(HERE / "mlx_repos.py")], check=False)
    if "--no-demand" not in sys.argv:  # weekly popularity ranking (site/data/popularity.json)
        import subprocess; subprocess.run([sys.executable, str(HERE / "demand_rank.py")], check=False)
main()

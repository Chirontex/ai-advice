"""Fit sat_drive to a target integrated LUFS by bisection, then verify bands.

All numbers come from local measurement (ebur128 via bundled ffmpeg, STFT
bands via make_profile). No LLM in the loop.

Usage: python fit_chain.py <mix.wav> <out.wav> <config.json> <target_lufs>
       [vocals_stem.wav] [ref_profile.json]
Writes final config back to <config.json> with resolved sat_drive; prints
the fit log and, when a reference profile is given, per-band deltas.
"""
import json
import os
import re
import subprocess
import sys
import tempfile

import numpy as np
import imageio_ffmpeg

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
FF = imageio_ffmpeg.get_ffmpeg_exe()


def measure_lufs(path):
    t = subprocess.run([FF, "-hide_banner", "-nostats", "-i", path,
                        "-filter_complex", "ebur128=peak=true", "-f", "null", "-"],
                       capture_output=True, text=True).stderr
    gi = lambda pat: (re.findall(pat, t) or [None])[-1]
    return {"I": float(gi(r"I:\s+(-?[\d.]+) LUFS")),
            "LRA": float(gi(r"LRA:\s+(-?[\d.]+) LU")),
            "TP": float(gi(r"Peak:\s+(-?[\d.]+) dBFS"))}


def run_chain(cfg, mix, out, vood):
    cfg_path = os.path.join(tempfile.gettempdir(), "kilo_fit_cfg.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    args = [sys.executable, os.path.join(HERE, "master_chain.py"),
            mix, out, cfg_path] + ([vood] if vood else [])
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("chain failed: " + r.stderr.strip()[-500:])
    return json.loads(r.stdout.strip().splitlines()[-1])


def main():
    mix, out, cfg_path = sys.argv[1], sys.argv[2], sys.argv[3]
    target = float(sys.argv[4])
    vood = sys.argv[5] if len(sys.argv) > 5 else None
    ref = sys.argv[6] if len(sys.argv) > 6 else None

    cfg = json.load(open(cfg_path, encoding="utf-8"))
    tp_max = float(cfg.get("tp_max_dbtp", -1.0))
    lo, hi = 14.0, 30.0
    tmp = out + ".fit.wav"
    log = []
    best = None
    for _ in range(6):
        mid = (lo + hi) / 2.0
        cfg["sat_drive"] = mid
        stats = run_chain(cfg, mix, tmp, vood)
        m = measure_lufs(tmp)
        log.append({"sat_drive": mid, "I": m["I"], "TP": m["TP"], "plr": stats["plr_db"]})
        if m["TP"] > tp_max:  # TP ceiling breach: hotter drive only worsens it
            hi = mid
            continue
        if best is None or abs(m["I"] - target) < abs(best[1] - target):
            best = (mid, m["I"], tmp)
        if abs(m["I"] - target) <= 0.4:
            break
        if m["I"] < target:
            lo = mid
        else:
            hi = mid

    if best is None:
        raise SystemExit("no candidate met TP<=%.1f: %s" % (tp_max, json.dumps(log)))
    cfg["sat_drive"] = best[0]
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    run_chain(cfg, mix, out, vood)
    final = measure_lufs(out)
    result = {"resolved_config": cfg_path, "log": log, "final": final}

    if ref:
        import make_profile
        rp = json.load(open(ref, encoding="utf-8"))  # precomputed reference profile
        op = make_profile.profile(out)
        ks = [k for k in rp["bands_db"] if not k.startswith("16000")]
        ra = np.array([rp["bands_db"][k] for k in ks])
        oa = np.array([op["bands_db"][k] for k in ks])
        deltas = {k: round(float(o - r), 2) for k, o, r in
                  zip(ks, oa - np.median(oa), ra - np.median(ra))}
        result["band_deltas_vs_ref"] = deltas
        result["max_abs_delta_db"] = round(float(np.max(np.abs(list(deltas.values())))), 2)

    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

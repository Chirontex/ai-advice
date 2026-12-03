"""Mastering v2 chain runner: config-driven, pedalboard execution.

Density from memoryless oversampled clipping; TP safety from the same clip;
no release-memory element on the bus unless "bus_compressor" is set explicitly.
Stems serve parallel inserts only (vood_wet > 0 requires vocals stem path).

Usage: python master_chain.py <mix.wav> <out.wav> <config.json> [vocals_stem.wav]
Config keys:
  hp_hz, mono_hz            - infralow cut, mono-below crossover (Hz)
  mid_tilt / side_tilt      - lists of {"f","g","q"?,"type"?: "peak"|"lowshelf"|"highshelf"}
  sat_drive                 - dB, Distortion drive (density knob)
  clip_ceiling_db           - clip level in oversampled domain (default -1.15)
  oversample                - clip factor (default 8)
  vood_wet                  - parallel vocal insert weight (0 disables)
  vood_trim_db              - gain applied to processed vocal insert
  vood_deesser_hz/-db       - static cut on the insert
  bus_compressor            - optional {"threshold","ratio","attack_ms","release_ms"}
"""
import sys
import json
import numpy as np
import soundfile as sf
from scipy.signal import butter, sosfiltfilt, resample_poly
from pedalboard import (Pedalboard, Gain, HighpassFilter, PeakFilter,
                        HighShelfFilter, LowShelfFilter, Compressor,
                        Distortion)


def build_board(tilt_list, hp_hz=None):
    items = []
    if hp_hz:
        items.append(HighpassFilter(cutoff_frequency_hz=float(hp_hz)))
    for st in tilt_list:
        f, g = float(st["f"]), float(st["g"])
        kind = st.get("type", "peak")
        if kind == "peak":
            items.append(PeakFilter(cutoff_frequency_hz=f, gain_db=g,
                                    q=float(st.get("q", 1.0))))
        elif kind == "lowshelf":
            items.append(LowShelfFilter(cutoff_frequency_hz=f, gain_db=g))
        elif kind == "highshelf":
            items.append(HighShelfFilter(cutoff_frequency_hz=f, gain_db=g))
        else:
            raise ValueError(f"unknown tilt type: {kind}")
    return Pedalboard(items)


def mono_below(x, sr, cutoff_hz):
    sos = butter(2, cutoff_hz / (sr / 2), btype="low", output="sos")
    lo = sosfiltfilt(sos, x, axis=1)  # zero-phase: x - lo must cancel
    return (x - lo) + lo.mean(axis=0, keepdims=True).repeat(2, axis=0)


def clip_oversampled(x, level_db, factor):
    level = 10.0 ** (level_db / 20.0)
    up = resample_poly(x, factor, 1, axis=1)
    np.clip(up, -level, level, out=up)
    return resample_poly(up, 1, factor, axis=1).astype(np.float32)


def main():
    src, dst, cfg_path = sys.argv[1], sys.argv[2], sys.argv[3]
    vood_path = sys.argv[4] if len(sys.argv) > 4 else None
    cfg = json.load(open(cfg_path, encoding="utf-8"))

    audio, sr = sf.read(src, dtype="float32", always_2d=True)
    x = np.ascontiguousarray(audio.T)  # (ch, n)

    wet = float(cfg.get("vood_wet", 0.0))
    if wet > 0.0:
        if not vood_path:
            raise SystemExit("vood_wet > 0 requires a vocals stem path")
        v, _ = sf.read(vood_path, dtype="float32", always_2d=True)
        vboard = Pedalboard([
            Compressor(threshold_db=-26.0, ratio=3.0, attack_ms=5.0,
                       release_ms=120.0),
            PeakFilter(cutoff_frequency_hz=float(cfg.get("vood_deesser_hz", 6500.0)),
                       gain_db=float(cfg.get("vood_deesser_db", -2.0)), q=2.0),
            Gain(gain_db=float(cfg.get("vood_trim_db", 1.5))),
        ])
        x = x + wet * vboard(np.ascontiguousarray(v.T), sr)

    mono_hz = cfg.get("mono_hz")
    if mono_hz:
        x = mono_below(x, sr, float(mono_hz))

    mid = (x[0] + x[1]) / 2.0
    side = (x[0] - x[1]) / 2.0
    mid = build_board(cfg.get("mid_tilt", []), cfg.get("hp_hz"))(
        np.stack([mid, mid]), sr)[0]
    side = build_board(cfg.get("side_tilt", []))(
        np.stack([side, side]), sr)[0]
    bus = np.stack([mid + side, mid - side])

    bc = cfg.get("bus_compressor")
    if bc:
        bus = Pedalboard([Compressor(
            threshold_db=float(bc["threshold"]), ratio=float(bc["ratio"]),
            attack_ms=float(bc["attack_ms"]), release_ms=float(bc["release_ms"]),
        )])(bus, sr)

    bus = Distortion(drive_db=float(cfg["sat_drive"]))(bus, sr)
    bus = clip_oversampled(np.ascontiguousarray(bus),
                           float(cfg.get("clip_ceiling_db", -1.15)),
                           int(cfg.get("oversample", 8)))

    out = np.ascontiguousarray(bus.T)
    sf.write(dst, out, sr, subtype="PCM_24")
    pk = float(20 * np.log10(np.abs(out).max() + 1e-12))
    rms = float(20 * np.log10(np.sqrt((out ** 2).mean()) + 1e-12))
    print(json.dumps({"peak_dbfs": round(pk, 2), "rms_dbfs": round(rms, 2),
                      "plr_db": round(pk - rms, 2)}))


if __name__ == "__main__":
    main()

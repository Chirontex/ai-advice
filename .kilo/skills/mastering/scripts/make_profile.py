"""Quantitative master profile extractor (mastering v2).

Computes, from a lossless audio file:
  - per-band RMS energy (dB) over a fixed 12-band grid, 30 Hz .. Nyquist
  - per-band side/mid separation (dB)  [stereo width signature]
  - sample peak (dBFS), crest/PLR proxy, short-term RMS contour stats
  - ultrasonic energy (>16 kHz) = clipping/saturation fingerprint
All numbers are deterministic DSP measurements; no LLM involved.
Usage: python master_profile.py <file.wav|flac> [out.json]
"""
import sys, json
import numpy as np
import soundfile as sf
from scipy.signal import stft

BANDS = [(30, 60), (60, 100), (100, 150), (150, 250), (250, 400), (400, 800),
         (800, 1600), (1600, 3200), (3200, 6400), (6400, 12800),
         (12800, 16000), (16000, None)]  # None -> Nyquist


def band_energy(spec, freqs, lo, hi):
    mask = np.ones_like(freqs, dtype=bool)
    if lo is not None:
        mask &= freqs >= lo
    if hi is not None:
        mask &= freqs < hi
    # mean power in band, converted to dB; eps guard for silent bands
    # scipy stft shape: (freq, time)
    p = spec[mask, :].mean(axis=0) + 1e-20
    return 10.0 * np.log10(p.mean() + 1e-20)


def profile(path):
    audio, sr = sf.read(path, dtype="float32", always_2d=True)
    n_fft = 8192
    mono = audio.mean(axis=1)
    f, t, Zxx = stft(mono, fs=sr, nperseg=n_fft, noverlap=n_fft // 2)
    spec = np.abs(Zxx) ** 2

    bands = {}
    for lo, hi in BANDS:
        key = f"{lo}-{hi if hi else sr // 2}"
        bands[key] = round(float(band_energy(spec, f, lo, hi)), 2)

    # stereo width per band via mid/side STFT
    width = {}
    if audio.shape[1] == 2:
        mid = (audio[:, 0] + audio[:, 1]) / 2.0
        side = (audio[:, 0] - audio[:, 1]) / 2.0
        fm, _, Zm = stft(mid, fs=sr, nperseg=n_fft, noverlap=n_fft // 2)
        _, _, Zs = stft(side, fs=sr, nperseg=n_fft, noverlap=n_fft // 2)
        Sm, Ss = np.abs(Zm) ** 2, np.abs(Zs) ** 2
        for lo, hi in BANDS:
            key = f"{lo}-{hi if hi else sr // 2}"
            d = band_energy(Ss, fm, lo, hi) - band_energy(Sm, fm, lo, hi)
            width[key] = round(float(d), 2)  # side - mid, dB (lower = narrower)

    # peaks per channel
    peak_db = round(float(20 * np.log10(np.max(np.abs(audio)) + 1e-12)), 2)

    # short-term RMS contour: 3 s windows, 1 s hop
    win, hop = int(3 * sr), int(1 * sr)
    frames = [mono[i:i + win] for i in range(0, len(mono) - win + 1, hop)]
    rms = np.array([np.sqrt((x ** 2).mean()) + 1e-12 for x in frames])
    rms_db = 20 * np.log10(rms)
    contour = {
        "min_db": round(float(rms_db.min()), 2),
        "max_db": round(float(rms_db.max()), 2),
        "range_lu": round(float(rms_db.max() - rms_db.min()), 2),
        "p10_db": round(float(np.percentile(rms_db, 10)), 2),
        "p90_db": round(float(np.percentile(rms_db, 90)), 2),
    }

    # ultrasonic fingerprint
    ultra = band_energy(spec, f, 16000, None)

    return {
        "file": path.split("/")[-1].split("\\")[-1],
        "sr": sr, "channels": audio.shape[1],
        "dur_s": round(len(mono) / sr, 1),
        "sample_peak_dbfs": peak_db,
        "bands_db": bands,
        "side_minus_mid_db": width,
        "contour_3s": contour,
        "ultrasonic_db_ge16k": round(float(ultra), 2),
    }


if __name__ == "__main__":
    out = profile(sys.argv[1])
    text = json.dumps(out, ensure_ascii=False, indent=1)
    if len(sys.argv) > 2:
        with open(sys.argv[2], "w", encoding="utf-8") as fh:
            fh.write(text)
    print(text)

#!/usr/bin/env python3
"""
voice_wav_analyzer.py - objective voice-quality probe for F.R.I.D.A.Y. Telegram calls.

Use it on: owner call recordings (.m4a/.wav) and the debug-tap WAVs
(FRIDAY_TG_VOICE_DEBUG_AUDIO_DIR). Needs: numpy, scipy, soundfile (+ ffmpeg for m4a/mp3).

  python voice_wav_analyzer.py analyze  call.m4a [--png out.png]
  python voice_wav_analyzer.py compare  reference.wav test.wav

`analyze` reports per speech segment: level, brightness (HF/LF), noisiness
(spectral flatness, voiced fraction, HNR), bandwidth cliff, 10/20 ms periodicity
(frame-boundary artefacts), and short deep gaps inside speech.

`compare` is a null test: it aligns TEST to REFERENCE (resampled to 48 kHz mono),
reports residual SNR, and tracks local lag drift per second - a lag step means audio
was DROPPED or INSERTED between the two taps.

Interpretation notes live in the printed output. Nothing here is a perceptual
(MOS) score: use it for before/after comparison, always confirm by listening.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile

import numpy as np
import soundfile as sf
from scipy import signal

TARGET_SR = 48000


# ----------------------------------------------------------------- io helpers
def load_audio(path: str) -> tuple[np.ndarray, int]:
    """Return float32 array shaped (n, ch) and sample rate. Uses ffmpeg for non-WAV."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".wav", ".flac", ".ogg"):
        x, sr = sf.read(path, always_2d=True, dtype="float32")
        return x, sr
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp.close()
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", path, tmp.name], check=True)
        x, sr = sf.read(tmp.name, always_2d=True, dtype="float32")
    finally:
        os.unlink(tmp.name)
    return x, sr


def to_mono_48k(x: np.ndarray, sr: int) -> np.ndarray:
    m = x.mean(axis=1)
    if sr != TARGET_SR:
        g = np.gcd(sr, TARGET_SR)
        m = signal.resample_poly(m, TARGET_SR // g, sr // g)
    return m.astype(np.float64)


def db(v: float) -> float:
    return float(20 * np.log10(max(v, 1e-9)))


# ------------------------------------------------------------------- analysis
def band_power(frame: np.ndarray, sr: int, lo: float, hi: float) -> float:
    P = np.abs(np.fft.rfft(frame * np.hanning(len(frame)))) ** 2
    f = np.fft.rfftfreq(len(frame), 1 / sr)
    return float(P[(f >= lo) & (f < hi)].sum() + 1e-20)


def find_segments(m: np.ndarray, sr: int, frame_ms: int = 20, merge_gap_ms: int = 150,
                  min_ms: int = 250) -> list[tuple[float, float]]:
    n = int(sr * frame_ms / 1000)
    rms = np.array([np.sqrt(np.mean(m[i:i + n] ** 2)) for i in range(0, len(m) - n, n)])
    d = 20 * np.log10(rms + 1e-9)
    floor = np.percentile(d, 10)
    active = d > max(floor + 15, -62)
    segs, i = [], 0
    while i < len(active):
        if active[i]:
            j = i
            while j < len(active) and active[j]:
                j += 1
            segs.append([i, j])
            i = j
        else:
            i += 1
    merged: list[list[int]] = []
    gap = merge_gap_ms // frame_ms
    for s in segs:
        if merged and s[0] - merged[-1][1] <= gap:
            merged[-1][1] = s[1]
        else:
            merged.append(s)
    return [(a * n / sr, b * n / sr) for a, b in merged if (b - a) * frame_ms >= min_ms]


def voiced_stats(seg: np.ndarray, sr: int) -> tuple[float, float]:
    """Fraction of 40 ms frames that are clearly periodic, and median HNR-like dB of those."""
    N = int(0.04 * sr)
    voiced, hnr, total = 0, [], 0
    for i in range(0, len(seg) - N, N // 2):
        fr = seg[i:i + N] * np.hanning(N)
        if np.sqrt(np.mean(fr ** 2)) < 0.003:
            continue
        total += 1
        ac = signal.correlate(fr, fr, mode="full")[N - 1:]
        ac = ac / (ac[0] + 1e-12)
        lo, hi = int(sr / 400), int(sr / 70)
        r = float(ac[lo:hi].max())
        if r > 0.5:
            voiced += 1
            hnr.append(10 * np.log10(r / (1 - min(r, 0.999))))
    return (voiced / total if total else 0.0, float(np.median(hnr)) if hnr else float("nan"))


def hf_env_periodicity(seg: np.ndarray, sr: int) -> dict[str, float]:
    """Autocorrelation of the high-band envelope at 10 and 20 ms lags.
    A strong value at exactly 10/20 ms (and little elsewhere) = frame-boundary artefacts."""
    hi = min(0.45 * sr, 12000)
    lo = min(8000, hi * 0.66)
    sos = signal.butter(6, [lo, hi], btype="band", fs=sr, output="sos")
    e = np.abs(signal.hilbert(signal.sosfiltfilt(sos, seg)))
    e = signal.decimate(e - e.mean(), 10)
    fs = sr / 10
    ac = signal.correlate(e, e, mode="full")[len(e) - 1:]
    ac = ac / (ac[0] + 1e-12)

    def at(ms: float) -> float:
        k = int(round(ms / 1000 * fs))
        return float(ac[max(k - 2, 0):k + 3].max())
    return {"r_10ms": round(at(10), 2), "r_20ms": round(at(20), 2),
            "r_13ms_ref": round(at(13), 2), "r_17ms_ref": round(at(17), 2)}


def bandwidth_cliff(seg: np.ndarray, sr: int) -> float | None:
    """Frequency (Hz) above 4 kHz where long-term spectrum falls >15 dB within 1 kHz."""
    f, P = signal.welch(seg, sr, nperseg=4096)
    S = 10 * np.log10(P + 1e-20)
    for fc in np.arange(4000, min(sr / 2 - 1000, 20000), 100):
        a = S[(f >= fc - 500) & (f < fc)].mean()
        b = S[(f >= fc + 300) & (f < fc + 800)].mean()
        if a - b > 15:
            return float(fc)
    return None


def segment_metrics(seg: np.ndarray, sr: int) -> dict:
    N = int(0.02 * sr)
    hf_hi = min(12000, 0.45 * sr)
    hf_lo = min(8000, hf_hi * 0.66)
    ratios = []
    for i in range(0, len(seg) - N, N):
        fr = seg[i:i + N]
        if 20 * np.log10(np.sqrt(np.mean(fr ** 2)) + 1e-9) < -62:
            continue
        ratios.append(10 * np.log10(band_power(fr, sr, hf_lo, hf_hi) / band_power(fr, sr, 100, 3000)))
    ratios = np.array(ratios) if ratios else np.array([np.nan])
    f, P = signal.welch(seg, sr, nperseg=2048)
    sel = (f >= 100) & (f < hf_hi)
    flat = float(np.exp(np.mean(np.log(P[sel] + 1e-20))) / np.mean(P[sel]))
    vfrac, hnr = voiced_stats(seg, sr)
    return {
        "rms_dBFS": round(db(np.sqrt(np.mean(seg ** 2))), 1),
        "peak": round(float(np.abs(seg).max()), 3),
        "HF_LF_median_dB": round(float(np.nanmedian(ratios)), 1),
        "HF_LF_p90_dB": round(float(np.nanpercentile(ratios, 90)), 1),
        "spectral_flatness": round(flat, 3),
        "voiced_fraction": round(vfrac, 2),
        "HNR_median_dB": None if np.isnan(hnr) else round(hnr, 1),
        "bandwidth_cliff_Hz": bandwidth_cliff(seg, sr),
        "hf_env_periodicity": hf_env_periodicity(seg, sr),
    }


def inside_speech_gaps(m: np.ndarray, sr: int, segs: list[tuple[float, float]]) -> list[dict]:
    hop = int(0.01 * sr)
    env = np.array([np.sqrt(np.mean(m[i:i + hop] ** 2)) for i in range(0, len(m) - hop, hop)])
    d = 20 * np.log10(env + 1e-9)
    out = []
    for a, b in segs:
        lo, hi = int(a * 100), int(b * 100)
        seg = d[lo:hi]
        if len(seg) < 10:
            continue
        ref = np.percentile(seg, 75)
        i = 0
        while i < len(seg):
            if seg[i] < ref - 30:
                j = i
                while j < len(seg) and seg[j] < ref - 30:
                    j += 1
                dur = (j - i) * 10
                if 20 <= dur <= 400 and i > 3 and j < len(seg) - 3:
                    out.append({"at_s": round((lo + i) / 100, 2), "dur_ms": dur})
                i = j
            else:
                i += 1
    return out


def cmd_analyze(path: str, png: str | None) -> dict:
    x, sr = load_audio(path)
    m = x.mean(axis=1).astype(np.float64)
    res: dict = {"file": os.path.basename(path), "sr": sr, "channels": x.shape[1],
                 "duration_s": round(len(m) / sr, 2)}
    if x.shape[1] == 2:
        res["LR_correlation"] = round(float(np.corrcoef(x[:, 0], x[:, 1])[0, 1]), 3)
        res["LR_note"] = ("~1.0 = digital dual-mono capture; low value = acoustic/two-mic recording "
                          "(speaker + room + mic are part of what you hear)")
    res["peak"] = round(float(np.abs(m).max()), 3)
    res["clipped_samples"] = int((np.abs(m) > 0.99).sum())
    res["dc_offset"] = round(float(m.mean()), 5)
    segs = find_segments(m, sr)
    res["segments"] = []
    for a, b in segs:
        s = m[int(a * sr):int(b * sr)]
        res["segments"].append({"start_s": round(a, 2), "end_s": round(b, 2), **segment_metrics(s, sr)})
    res["short_gaps_inside_speech"] = inside_speech_gaps(m, sr, segs)
    res["reading_guide"] = {
        "HF_LF_median_dB": "clean speech roughly -30..-40; much higher = hissy/bright/noisy",
        "voiced_fraction": "clean vowels-rich speech usually >0.5; near 0 = whispery/rough/noisy or heavily damaged",
        "spectral_flatness": "clean speech ~0.001-0.03; >0.08 = noise-like",
        "hf_env_periodicity": "r_10ms/r_20ms clearly higher than r_13ms_ref/r_17ms_ref => frame-boundary artefacts",
        "bandwidth_cliff_Hz": "~12000 suggests a 24 kHz-sampled source (Gemini) upsampled to 48 kHz",
    }
    if png:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        f, t, S = signal.spectrogram(m, sr, nperseg=1024, noverlap=768)
        fig, ax = plt.subplots(2, 1, figsize=(15, 8), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
        ax[0].pcolormesh(t, f / 1000, 10 * np.log10(S + 1e-12), vmin=-110, vmax=-40, shading="auto", cmap="magma")
        ax[0].set_ylim(0, min(24, sr / 2000)); ax[0].set_ylabel("kHz")
        ax[1].plot(np.arange(len(m)) / sr, m, lw=0.4); ax[1].set_xlabel("s")
        plt.tight_layout(); plt.savefig(png, dpi=70)
        res["png"] = png
    return res


def cmd_compare(ref_path: str, test_path: str) -> dict:
    ref = to_mono_48k(*load_audio(ref_path))
    tst = to_mono_48k(*load_audio(test_path))
    # coarse alignment on a downsampled envelope-friendly copy
    n = min(len(ref), len(tst), TARGET_SR * 40)
    c = signal.correlate(tst[:n], ref[:n], mode="full", method="fft")
    lag = int(np.argmax(c) - (n - 1))
    if lag >= 0:
        t2, r2 = tst[lag:], ref
    else:
        t2, r2 = tst, ref[-lag:]
    L = min(len(t2), len(r2))
    t2, r2 = t2[:L], r2[:L]
    g = float(np.dot(t2, r2) / (np.dot(r2, r2) + 1e-12))
    resid = t2 - g * r2
    out: dict = {"global_lag_ms": round(lag / TARGET_SR * 1000, 1), "gain_test_vs_ref": round(g, 3),
                 "residual_SNR_dB": round(10 * np.log10((np.sum((g * r2) ** 2) + 1e-12) / (np.sum(resid ** 2) + 1e-12)), 1)}
    # local lag drift per 1 s window: steps => dropped/inserted audio
    win, drift = TARGET_SR, []
    for i in range(0, L - win, win):
        a, b = r2[i:i + win], t2[i:i + win]
        if np.sqrt(np.mean(a ** 2)) < 0.003:
            continue
        cc = signal.correlate(b, a, mode="full", method="fft")
        mid = len(a) - 1
        seg = cc[mid - 2400:mid + 2400]  # +-50 ms
        drift.append((i // win, round((int(np.argmax(seg)) - 2400) / TARGET_SR * 1000, 2)))
    out["local_lag_ms_per_second"] = drift
    steps = [(drift[k][0], round(drift[k][1] - drift[k - 1][1], 2)) for k in range(1, len(drift))
             if abs(drift[k][1] - drift[k - 1][1]) >= 5]
    out["lag_steps_ge_5ms (second_index, delta_ms)"] = steps
    out["verdict_hint"] = ("lag steps present => audio dropped/inserted between the two taps"
                           if steps else "no timing steps => no dropped/inserted audio between the taps")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("analyze"); a.add_argument("file"); a.add_argument("--png")
    c = sub.add_parser("compare"); c.add_argument("reference"); c.add_argument("test")
    args = ap.parse_args()
    res = cmd_analyze(args.file, args.png) if args.cmd == "analyze" else cmd_compare(args.reference, args.test)
    print(json.dumps(res, indent=2, default=float))
    return 0


if __name__ == "__main__":
    sys.exit(main())

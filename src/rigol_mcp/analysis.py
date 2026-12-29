"""Waveform post-processing: power ripple metrics, FFT peak extraction, and series stats."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy.fft import rfft, rfftfreq
from scipy.signal import find_peaks


def analyze_ripple_waveform(
    time_s: np.ndarray,
    voltage_v: np.ndarray,
    top_k: int = 3,
) -> dict[str, Any]:
    """Compute power supply ripple metrics and extract top-k FFT switching frequency peaks."""
    t = np.asarray(time_s, dtype=np.float64)
    v = np.asarray(voltage_v, dtype=np.float64)
    if t.size != v.size or v.size < 4:
        raise ValueError(
            f"Need at least 4 aligned samples for ripple analysis, got len(t)={t.size}, len(v)={v.size}"
        )

    dt_arr = np.diff(t)
    dt = float(np.median(dt_arr))
    if not math.isfinite(dt) or dt <= 0:
        raise ValueError(f"Invalid sample spacing dt={dt!r}")
    sample_rate_hz = 1.0 / dt

    v_mean_v = float(np.mean(v))
    v_ac = v - v_mean_v
    v_max_v = float(np.max(v))
    v_min_v = float(np.min(v))
    vpp_v = float(v_max_v - v_min_v)
    vrms_v = float(np.sqrt(np.mean(v_ac**2)))
    peak_pos_v = float(np.max(v_ac))
    peak_neg_v = float(np.min(v_ac))
    crest_factor = float(max(abs(peak_pos_v), abs(peak_neg_v)) / vrms_v) if vrms_v > 0 else 0.0

    n = v_ac.size
    window = np.hanning(n)
    win_sum = float(np.sum(window))
    spectrum = rfft(v_ac * window)
    freqs = rfftfreq(n, d=dt)
    mag = np.abs(spectrum) * (2.0 / win_sum)
    if mag.size > 0:
        mag[0] = 0.0  # exclude DC bin

    top_k = max(0, int(top_k))
    fft_peaks: list[dict[str, float]] = []
    if top_k > 0 and mag.size > 2:
        mag_no_dc = mag[1:]
        peak_indices, _ = find_peaks(mag_no_dc)
        candidates = peak_indices + 1  # shift back to full-array index

        if candidates.size < top_k:
            # Fallback: supplement with highest bins not already in candidates.
            sorted_all = np.argsort(mag_no_dc)[::-1] + 1
            seen = set(int(i) for i in candidates)
            merged = [int(i) for i in candidates]
            for idx in sorted_all:
                idx_i = int(idx)
                if idx_i not in seen:
                    merged.append(idx_i)
                    seen.add(idx_i)
                if len(merged) >= top_k:
                    break
            candidates = np.array(merged, dtype=int)

        ranked = sorted(candidates, key=lambda idx: float(mag[idx]), reverse=True)[:top_k]
        freq_step = float(freqs[1] - freqs[0]) if freqs.size > 1 else 0.0

        for idx in ranked:
            idx_i = int(idx)
            amp = float(mag[idx_i])
            if amp <= 0.0:
                continue
            freq_est = float(freqs[idx_i])
            # 3-point parabolic interpolation in log-magnitude domain for sub-bin accuracy.
            if 1 <= idx_i < mag.size - 1 and freq_step > 0.0:
                y_l = math.log(max(float(mag[idx_i - 1]), 1e-30))
                y_c = math.log(max(amp, 1e-30))
                y_r = math.log(max(float(mag[idx_i + 1]), 1e-30))
                denom = y_l - 2.0 * y_c + y_r
                if abs(denom) > 1e-12:
                    delta = 0.5 * (y_l - y_r) / denom
                    if -1.0 <= delta <= 1.0:
                        freq_est = float(freqs[idx_i] + delta * freq_step)

            amp_dbv = float(20.0 * math.log10(max(amp, 1e-15)))
            fft_peaks.append(
                {
                    "freq_hz": freq_est,
                    "amplitude_v_peak": amp,
                    "amplitude_vpp": 2.0 * amp,
                    "amplitude_dbv": amp_dbv,
                }
            )

    overshoot_ringing = analyze_overshoot_ringing(t, v)

    return {
        "sample_count": int(n),
        "sample_rate_hz": sample_rate_hz,
        "duration_s": float(t[-1] - t[0]),
        "v_mean_v": v_mean_v,
        "v_max_v": v_max_v,
        "v_min_v": v_min_v,
        "vpp_v": vpp_v,
        "vrms_v": vrms_v,
        "peak_pos_v": peak_pos_v,
        "peak_neg_v": peak_neg_v,
        "crest_factor": crest_factor,
        "fft_resolution_hz": float(sample_rate_hz / n),
        "dominant_peaks": fft_peaks,
        "overshoot_ringing": overshoot_ringing,
    }


def analyze_overshoot_ringing(time_s: np.ndarray, voltage_v: np.ndarray) -> dict[str, Any]:
    """Compute basic overshoot, undershoot, and ringing statistics on a waveform."""
    v = np.asarray(voltage_v, dtype=np.float64)
    v_mean = float(np.mean(v))
    v_ac = v - v_mean
    v_std = float(np.std(v_ac))
    pos_peak = float(np.max(v_ac))
    neg_peak = float(np.min(v_ac))
    crest = float(max(abs(pos_peak), abs(neg_peak)) / v_std) if v_std > 0 else 0.0

    # Zero-crossing count of the AC component as a quick oscillation/ringing indicator.
    signs = np.sign(v_ac)
    nonzero = signs[signs != 0]
    zero_crossings = int(np.sum(nonzero[1:] * nonzero[:-1] < 0)) if nonzero.size > 1 else 0

    return {
        "ac_std_v": v_std,
        "positive_overshoot_v": max(0.0, pos_peak),
        "negative_undershoot_v": max(0.0, -neg_peak),
        "crest_factor": crest,
        "ac_zero_crossings": zero_crossings,
    }


def summarize_series(values: list[float | None]) -> dict[str, Any]:
    """Summarize a polled measurement series while ignoring None values."""
    valid = [float(v) for v in values if v is not None]
    invalid_count = len(values) - len(valid)
    if not valid:
        return {
            "valid_count": 0,
            "invalid_count": invalid_count,
            "min": None,
            "max": None,
            "avg": None,
            "std": None,
        }
    arr = np.asarray(valid, dtype=np.float64)
    return {
        "valid_count": int(arr.size),
        "invalid_count": invalid_count,
        "min": float(np.min(arr)),
        "max": float(np.max(arr)),
        "avg": float(np.mean(arr)),
        "std": float(np.std(arr)),
    }

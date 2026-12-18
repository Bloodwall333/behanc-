"""Procedural soundtrack for /rewind, synced to Replay.cue_times() (numpy only, no samples).

Dark pulsing synth bed with a 120 BPM kick, whooshes on the title and panel entrances,
soft ticks as the day cursor passes each bar, a riser into the total, an impact on the
total flash, shimmers on the light sweeps. Mixed to roughly -14 LUFS, peak-limited to
-1 dBFS, faded out. Written as 16-bit stereo WAV for ffmpeg to encode as AAC.
"""

from __future__ import annotations

import wave

import numpy as np

SR = 44100
BPM = 120


def _env(n, attack, decay):
    t = np.arange(n) / SR
    return np.minimum(1.0, t / max(attack, 1e-4)) * np.exp(-t / decay)


def _band(x, lo, hi):
    """FFT band-pass (cheap and phase-free for short clips)."""
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    spec *= 1.0 / (1 + (lo / np.maximum(f, 1)) ** 4) / (1 + (f / hi) ** 4)
    return np.fft.irfft(spec, len(x))


def _add(buf, sig, at, pan=0.0, gain=1.0):
    i = int(at * SR)
    if i >= buf.shape[1] or i + len(sig) <= 0:
        return
    sig = sig[: buf.shape[1] - i] * gain
    buf[0, i:i + len(sig)] += sig * np.sqrt(0.5 * (1 - pan))
    buf[1, i:i + len(sig)] += sig * np.sqrt(0.5 * (1 + pan))


def _kick(dur=0.38, f0=115.0, f1=42.0):
    n = int(dur * SR)
    t = np.arange(n) / SR
    freq = f1 + (f0 - f1) * np.exp(-t / 0.045)
    body = np.sin(2 * np.pi * np.cumsum(freq) / SR) * _env(n, 0.002, dur / 3.5)
    click = _band(np.random.default_rng(1).standard_normal(n), 1500, 6000) * _env(n, 0.0005, 0.004)
    return body + 0.25 * click


def _whoosh(dur, rng, lo=300, hi=5000, rise=0.6):
    n = int(dur * SR)
    noise = rng.standard_normal(n)
    a, b = _band(noise, lo, hi / 3), _band(noise, hi / 3, hi)
    x = np.linspace(0, 1, n)
    env = np.where(x < rise, (x / rise) ** 2, ((1 - x) / (1 - rise)) ** 1.5)
    mix = np.clip((x - 0.2) / 0.6, 0, 1)                 # brightens as it passes
    return (a * (1 - mix) + b * mix * 1.4) * env


def _tick(rng, f=2600.0):
    n = int(0.05 * SR)
    t = np.arange(n) / SR
    return (np.sin(2 * np.pi * f * t) + 0.4 * np.sin(2 * np.pi * f * 1.5 * t)) * _env(n, 0.0005, 0.008)


def _riser(dur, rng):
    n = int(dur * SR)
    x = np.linspace(0, 1, n)
    freq = 180 * (7 ** x)
    tone = np.sin(2 * np.pi * np.cumsum(freq) / SR) + 0.5 * np.sin(2 * np.pi * np.cumsum(freq * 1.005) / SR)
    noise = _band(rng.standard_normal(n), 2000, 9000)
    return (0.5 * tone + 0.7 * noise * x) * x ** 2.2


def _impact(rng):
    n = int(1.6 * SR)
    t = np.arange(n) / SR
    freq = 30 + 90 * np.exp(-t / 0.08)
    sub = np.sin(2 * np.pi * np.cumsum(freq) / SR) * _env(n, 0.002, 0.55)
    crack = _band(rng.standard_normal(n), 120, 4000) * _env(n, 0.001, 0.12)
    tail = _band(rng.standard_normal(n), 60, 600) * _env(n, 0.01, 0.6)
    return 1.1 * sub + 0.6 * crack + 0.35 * tail


def _shimmer(dur, rng):
    n = int(dur * SR)
    t = np.arange(n) / SR
    out = np.zeros(n)
    for f in (2093.0, 2637.0, 3136.0, 4186.0, 5274.0):
        out += np.sin(2 * np.pi * f * t + rng.random() * 6.28) * (0.6 + 0.4 * np.sin(2 * np.pi * (5 + rng.random() * 4) * t))
    return out / 5 * np.sin(np.pi * np.linspace(0, 1, n)) ** 2


def _bed(total, start):
    """Detuned minor pad (A, C, E) with a kick-ducked pulse and a sub line."""
    n = int(total * SR)
    t = np.arange(n) / SR
    pad = np.zeros(n)
    for f, g in ((55.0, 1.0), (110.0, 0.7), (130.81, 0.45), (164.81, 0.4), (220.0, 0.25)):
        for det in (-0.35, 0.0, 0.4):
            ph = 2 * np.pi * (f + det) * t
            for h in range(1, 7):                       # dark saw: rolled-off harmonics
                pad += g * np.sin(ph * h) / h * np.exp(-h / 2.5)
    pad /= np.max(np.abs(pad)) + 1e-9
    beat = 60 / BPM
    phase = ((t - start) % beat) / beat
    duck = np.where(t >= start, 0.35 + 0.65 * (1 - np.exp(-phase * 6)), 1.0)
    swell = np.clip(t / 1.2, 0, 1)
    eighth = 0.75 + 0.25 * np.cos(2 * np.pi * t / (beat / 2))
    return pad * duck * swell * eighth


def synth(cues: dict) -> np.ndarray:
    rng = np.random.default_rng(812)
    total = float(cues.get("duration", 8.0))
    buf = np.zeros((2, int(total * SR) + 1))
    impact = float(cues["impact"])
    start = cues["panels"][0]
    bed = _bed(total, start)
    _add(buf, bed, 0, gain=0.5)
    kick = _kick()
    beat = 60 / BPM
    tt = start
    while tt < total - 0.4:
        if abs(tt - impact) > 0.2:
            _add(buf, kick, tt, gain=0.85 if tt < impact else 0.6)
        tt += beat
    _add(buf, _whoosh(0.7, rng), 0.0, pan=-0.3, gain=0.35)
    for i, at in enumerate(cues["letters"]):
        _add(buf, _tick(rng, 900 + 120 * i), at + 0.18, pan=-0.5 + 0.2 * i, gain=0.25)
    _add(buf, _whoosh(0.55, rng, 400, 7000, 0.5), cues["title_out"] - 0.1, pan=0.2, gain=0.45)
    for j, at in enumerate(cues["panels"]):
        _add(buf, _whoosh(0.45, rng, 250, 4000, 0.45), at - 0.05, pan=(-0.5 if j % 2 == 0 else 0.5), gain=0.28)
    for i, at in enumerate(cues["ticks"]):
        _add(buf, _tick(rng, 2200 + 60 * i), at, pan=-0.6 + i * 0.09, gain=0.22)
    for at in cues.get("swaps", []):
        _add(buf, _whoosh(0.3, rng, 800, 6000, 0.4), at - 0.1, pan=0.6, gain=0.2)
    rdur = 1.4
    _add(buf, _riser(rdur, rng), impact - rdur, gain=0.32)
    _add(buf, _impact(rng), impact, gain=0.9)
    for at in cues["shimmer"]:
        _add(buf, _shimmer(1.1, rng), at, pan=0.3, gain=0.22)
    # master: loudness to ~-14 LUFS (RMS proxy), soft limit at -1 dBFS, fades
    rms = np.sqrt(np.mean(buf ** 2)) + 1e-9
    buf *= 10 ** (-15.5 / 20) / rms
    ceil = 10 ** (-1 / 20)
    buf = ceil * np.tanh(buf / ceil)
    n = buf.shape[1]
    fo = int(0.8 * SR)
    buf[:, n - fo:] *= np.linspace(1, 0, fo) ** 2
    buf[:, : int(0.01 * SR)] *= np.linspace(0, 1, int(0.01 * SR))
    return buf


def write_wav(cues: dict, path: str) -> str:
    buf = synth(cues)
    pcm = (np.clip(buf.T, -1, 1) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return path

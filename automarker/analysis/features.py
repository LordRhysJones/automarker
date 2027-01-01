"""Level, loudness, rhythm and structure measurements."""
from __future__ import annotations

import numpy as np
import scipy.ndimage as ndi
import scipy.signal as sig

EPS = 1e-10


def db(x):
    return 20 * np.log10(np.maximum(x, EPS))


def frame_rms(x: np.ndarray, hop: int) -> np.ndarray:
    """RMS per non-overlapping frame; x is [n] or [n, channels] (channels are power-averaged)."""
    if x.ndim == 2:
        power = (x.astype(np.float32) ** 2).mean(axis=1)
    else:
        power = x.astype(np.float32) ** 2
    n = len(power) // hop
    if n == 0:
        return np.sqrt(power.mean(keepdims=True))
    return np.sqrt(power[:n * hop].reshape(n, hop).mean(axis=1))


def ranges(mask: np.ndarray, hop_ms: float, offset_ms: float = 0.0,
           min_ms: float = 0.0, join_ms: float = 0.0) -> list[list[int]]:
    """Boolean frames -> [[start, end], ...] in ms, joining small gaps then dropping blips."""
    if not mask.any():
        return []
    edges = np.flatnonzero(np.diff(np.concatenate([[0], mask.astype(np.int8), [0]])))
    out: list[list[float]] = []
    for s, e in zip(edges[::2] * hop_ms, edges[1::2] * hop_ms):
        if out and s - out[-1][1] <= join_ms:
            out[-1][1] = e
        else:
            out.append([s, e])
    return [[int(s + offset_ms), int(e + offset_ms)] for s, e in out if e - s >= min_ms]


# -- loudness (ITU-R BS.1770) -----------------------------------------------
def _k_weight(x: np.ndarray, sr: int) -> np.ndarray:
    f0, g, q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    k = np.tan(np.pi * f0 / sr)
    vh, vb = 10 ** (g / 20), (10 ** (g / 20)) ** 0.4996667741545416
    a0 = 1 + k / q + k * k
    b1 = [(vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0, (vh - vb * k / q + k * k) / a0]
    a1 = [1, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]
    f0, q = 38.13547087602444, 0.5003270373238773
    k = np.tan(np.pi * f0 / sr)
    a0 = 1 + k / q + k * k
    a2 = [1, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]
    return sig.sosfilt(np.array([[*b1, *a1], [1, -2, 1, *a2]]), x, axis=0).astype(np.float32)


def loudness(audio: np.ndarray, sr: int) -> tuple[float, float]:
    """(integrated LUFS, loudness range in LU)."""
    power = (_k_weight(audio, sr) ** 2).sum(axis=1)
    hop = sr // 10
    n = len(power) // hop
    if n < 4:
        return -70.0, 0.0
    p100 = power[:n * hop].reshape(n, hop).mean(axis=1)

    def windows(k: int) -> np.ndarray:
        c = np.concatenate([[0.0], np.cumsum(p100, dtype=np.float64)])
        return (c[k:] - c[:-k]) / k

    def lufs(p):
        return -0.691 + 10 * np.log10(np.maximum(p, EPS))

    w = windows(4)
    w = w[lufs(w) > -70]
    if not len(w):
        return -70.0, 0.0
    w = w[lufs(w) > lufs(w.mean()) - 10]
    integrated = float(lufs(w.mean()))
    lra = 0.0
    if n >= 30:
        st = windows(30)
        st = st[lufs(st) > -70]
        if len(st):
            lv = lufs(st)
            lv = lv[lv > lufs(st.mean()) - 20]
            lra = float(np.percentile(lv, 95) - np.percentile(lv, 10))
    return integrated, lra


# -- content and ending -----------------------------------------------------
def last_above(level: np.ndarray, threshold: float) -> int:
    hits = np.flatnonzero(level >= threshold)
    return int(hits[-1]) + 1 if len(hits) else 0


def content(audio: np.ndarray, sr: int) -> dict:
    """Where sound begins and ends and how it dies away.  10 ms resolution."""
    hop = sr // 100
    lv = db(frame_rms(audio, hop))
    loud = lv[lv > -60]
    if len(loud) < 20:
        return {"silent": True}
    smooth = db(np.sqrt(np.maximum(ndi.uniform_filter1d(10 ** (lv / 10), 40), 0)))      # 400 ms
    body = float(np.percentile(smooth[smooth > -60], 70))
    start_thr = float(np.clip(body - 38, -60, -45))
    end_thr = float(np.clip(body - 42, -65, -48))
    solid = ndi.minimum_filter1d(lv, 3) > start_thr
    first = int(np.flatnonzero(solid)[0]) if solid.any() else 0
    first = max(0, first - 2)
    last = min(len(lv), last_above(ndi.median_filter(lv, 5), end_thr) + 5)

    # the closing part is judged against the music that leads into it, not the whole song
    lead = smooth[max(first, last - 6000):max(first + 1, last - 300)]
    tail_ref = float(np.percentile(lead, 60)) if len(lead) > 200 else body
    tail_ref = min(tail_ref, body)
    sec = ndi.maximum_filter1d(smooth, 60)[:last]
    d3 = min(last, last_above(sec, tail_ref - 4))
    d12 = min(last, last_above(smooth[:last], tail_ref - 12))
    d25 = min(last, last_above(smooth[:last], tail_ref - 25))

    strong = np.flatnonzero(smooth[first:last] >= body - 9)
    strong_start = first + int(strong[0]) if len(strong) else first
    # the 400 ms smoothing blurs onsets: move to the first frame that is itself loud
    near = np.flatnonzero(lv[strong_start:strong_start + 60] >= body - 9)
    strong_start += int(near[0]) if len(near) else 0
    step = lv[:len(lv) // 10 * 10].reshape(-1, 10)
    return {
        "silent": False, "body": body, "tail_ref": tail_ref,
        "start": first * 10, "end": last * 10, "strong": strong_start * 10,
        "abrupt": bool(first == 0 and np.abs(audio[:max(1, sr // 500)]).max() > 10 ** ((body - 12) / 20)),
        "d3": d3 * 10, "d12": d12 * 10, "d25": d25 * 10,
        "curve": [int(round(v)) for v in 10 * np.log10(np.mean(10 ** (step / 10), axis=1) + 1e-9)],
    }


# -- rhythm -----------------------------------------------------------------
def rhythm(y: np.ndarray, sr: int) -> dict:
    """Beats, downbeats, phrases and section changes.  y is mono at ~22 kHz."""
    import librosa
    hop = 512
    spec = np.abs(librosa.stft(y, n_fft=2048, hop_length=hop)).astype(np.float32)
    mel = librosa.feature.melspectrogram(S=spec ** 2, sr=sr, n_mels=96, fmax=10000)
    logmel = librosa.power_to_db(mel, top_db=80)
    env = librosa.onset.onset_strength(S=logmel, sr=sr, hop_length=hop)
    empty = {"bpm": 0.0, "strength": 0.0, "beats": [], "downbeats": [], "phrases": [], "sections": []}
    if len(env) < 200 or env.max() <= 0:
        return empty
    tempo, frames = librosa.beat.beat_track(onset_envelope=env, sr=sr, hop_length=hop, trim=False)
    bpm = float(np.atleast_1d(tempo)[0])
    if len(frames) < 16 or bpm <= 0:
        return empty

    # Trackers often lock on to double time.  If every other beat is clearly weaker, use half time.
    if bpm > 135:
        acc = np.array([env[max(0, f - 1):f + 2].max() for f in frames])
        odd, even = acc[1::2].mean(), acc[0::2].mean()
        if min(odd, even) < 0.72 * max(odd, even):
            frames = frames[1::2] if odd > even else frames[0::2]
            bpm /= 2

    # pulse clarity: how much of the onset energy falls on the detected beats
    local = env - ndi.uniform_filter1d(env, int(sr / hop))
    on = np.mean([local[max(0, f - 1):f + 2].max() for f in frames])
    mids = (frames[:-1] + frames[1:]) // 2
    off = np.mean([local[max(0, f - 1):f + 2].max() for f in mids])
    steady = np.median(np.abs(np.diff(frames) - np.median(np.diff(frames)))) / np.median(np.diff(frames))
    strength = float(np.clip((on - 0.5 * off) / (local.std() * 3 + EPS), 0, 1) * np.clip(1 - 4 * steady, 0, 1))

    # refine to 5 ms with a fine energy-rise curve
    fh = sr // 200
    fine = np.maximum(np.diff(frame_rms(y, fh), prepend=0), 0)
    beats = []
    for f in frames:
        c = f * hop // fh
        lo, hi = max(0, c - 7), min(len(fine), c + 8)
        beats.append(int((lo + int(np.argmax(fine[lo:hi]))) * 1000 * fh / sr) if hi > lo else int(f * hop * 1000 / sr))

    # the tracker only knows a few dozen tempo values; the beats themselves are far more exact
    b = np.asarray(beats, float)
    span = min(16, len(b) - 1)
    bpm = 60000 * span / float(np.median(b[span:] - b[:-span]))

    # downbeat = the beat phase (of 4) that carries the most bass attack and harmonic change
    freqs = librosa.fft_frequencies(sr=sr, n_fft=2048)
    bass = np.maximum(np.diff(spec[(freqs > 30) & (freqs < 160)].sum(0), prepend=0), 0)
    chroma = librosa.feature.chroma_stft(S=spec ** 2, sr=sr)
    cs = librosa.util.sync(chroma, frames, aggregate=np.median)
    change = np.concatenate([[0], np.linalg.norm(np.diff(cs, axis=1), axis=0)])[1:len(frames) + 1]
    change = np.pad(change, (0, len(frames) - len(change)))
    kick = np.array([bass[max(0, f - 1):f + 3].max() for f in frames])
    score = kick / (kick.mean() + EPS) + 1.5 * change / (change.mean() + EPS)
    phase = int(np.argmax([score[p::4].mean() for p in range(4)]))

    # sections: checkerboard novelty over beat-synchronous timbre + harmony
    mfcc = librosa.feature.mfcc(S=logmel, n_mfcc=13)
    feat = np.vstack([librosa.util.sync(mfcc, frames, aggregate=np.mean), cs * 20])
    feat = (feat - feat.mean(1, keepdims=True)) / (feat.std(1, keepdims=True) + EPS)
    nov = _novelty(feat, 16)[1:len(frames) + 1]
    nov = np.pad(nov, (0, len(frames) - len(nov)))
    bars = np.arange(phase, len(frames), 4)
    shifts = [nov[bars[o::4]].mean() if len(bars[o::4]) else 0 for o in range(4)]
    phrase_idx = bars[int(np.argmax(shifts))::4]                    # four-bar phrases
    pk, _ = sig.find_peaks(nov, height=nov.mean() + nov.std(), distance=16)
    snap = [int(bars[np.argmin(np.abs(bars - p))]) for p in pk] if len(bars) else []
    return {"bpm": round(bpm, 1), "strength": round(strength, 3), "beats": beats,
            "downbeats": [beats[i] for i in bars], "phrases": [beats[i] for i in phrase_idx],
            "sections": sorted({beats[i] for i in snap})}


def _novelty(feat: np.ndarray, half: int) -> np.ndarray:
    norm = feat / (np.linalg.norm(feat, axis=0, keepdims=True) + EPS)
    n = norm.shape[1]
    sim = norm.T @ norm
    taper = np.exp(-((np.arange(-half, half) + 0.5) / (half * 0.7)) ** 2)
    sign = np.sign(np.arange(-half, half) + 0.5)
    kernel = np.outer(taper * sign, taper * sign)
    pad = np.pad(sim, half, mode="edge")
    return np.maximum([np.sum(pad[i:i + 2 * half, i:i + 2 * half] * kernel) for i in range(n)], 0)

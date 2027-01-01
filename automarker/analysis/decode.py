"""Audio decoding through FFmpeg.  Files are only ever opened for reading."""
from __future__ import annotations

import os
import subprocess

import numpy as np

from ..config import find_tool
from .model import AnalysisError

SR = 44100
NO_WINDOW = 0x08000000


def decode(path: str, timeout: float = 240.0, sr: int = SR, start_s: float = 0.0,
           duration_s: float = 0.0) -> tuple[np.ndarray, list[str]]:
    """Decode to float32 stereo [samples, 2].  Returns (audio, decoder warnings)."""
    try:
        size = os.stat(path).st_size
    except FileNotFoundError:
        raise AnalysisError("The audio file is missing") from None
    except OSError as e:
        raise AnalysisError(f"The audio file cannot be read: {e.strerror or e}") from None
    if size == 0:
        raise AnalysisError("The audio file is empty")
    cmd = [find_tool("ffmpeg"), "-nostdin", "-v", "error"]
    if start_s > 0:
        cmd += ["-ss", f"{start_s:.3f}"]
    cmd += ["-i", path]
    if duration_s > 0:
        cmd += ["-t", f"{duration_s:.3f}"]
    cmd += ["-map", "0:a:0", "-f", "f32le", "-ac", "2", "-ar", str(sr), "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise AnalysisError("Reading the audio file took too long") from None
    except MemoryError:
        raise AnalysisError("Not enough memory to decode this file") from None
    notes = [ln.strip() for ln in proc.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    usable = len(proc.stdout) // 8 * 8
    if usable < sr * 8 // 10:       # under a tenth of a second
        reason = notes[-1] if notes else "no audio data"
        if "Invalid data" in reason or "does not contain" in reason or "matches no streams" in reason:
            raise AnalysisError("Unsupported or corrupted audio file")
        raise AnalysisError(f"The file could not be decoded: {reason[:160]}")
    audio = np.frombuffer(proc.stdout[:usable], dtype="<f4").reshape(-1, 2)
    if not np.isfinite(audio).all():
        audio = np.nan_to_num(audio)
        notes.append("The decoded audio contained invalid samples")
    return audio, notes


def peaks(audio: np.ndarray, bins: int = 2000) -> np.ndarray:
    """[bins, 2] int8 min/max overview for drawing."""
    mono = audio.mean(axis=1)
    bins = min(bins, len(mono))
    edges = np.linspace(0, len(mono), bins + 1).astype(np.int64)[:-1]
    lo = np.minimum.reduceat(mono, edges)
    hi = np.maximum.reduceat(mono, edges)
    return (np.clip(np.stack([lo, hi], 1), -1, 1) * 127).astype(np.int8)

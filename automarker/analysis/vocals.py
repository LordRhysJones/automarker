"""Finding vocals and drums by source separation (Hybrid Demucs, runs locally)."""
from __future__ import annotations

import os
import threading

import numpy as np

from ..config import models_dir
from .decode import SR

_model = None
_device = "cpu"
_lock = threading.Lock()
STEMS = ("drums", "bass", "other", "vocals")


class SeparationUnavailable(Exception):
    pass


def load(use_gpu: bool = True) -> str:
    """Load the model once per process; returns the device in use."""
    global _model, _device
    with _lock:
        if _model is not None:
            return _device
        try:
            os.environ.setdefault("TORCH_HOME", str(models_dir()))
            import torch
            from torchaudio.pipelines import HDEMUCS_HIGH_MUSDB_PLUS as bundle
            model = bundle.get_model().eval()
            device = "cuda" if use_gpu and torch.cuda.is_available() else "cpu"
            _model, _device = model.to(device), device
        except Exception as e:      # missing package, no download possible, out of memory ...
            raise SeparationUnavailable(f"Vocal separation is unavailable: {e}") from e
        return _device


def separate(audio: np.ndarray, start_ms: int, end_ms: int, gpu_lock=None) -> dict[str, np.ndarray]:
    """Separate part of a track.  Returns mono-power stereo stems as [n, 2] arrays."""
    import torch
    a, b = int(start_ms * SR / 1000), int(end_ms * SR / 1000)
    x = torch.from_numpy(np.ascontiguousarray(audio[a:b].T)).float()
    n = x.shape[1]
    ref = x.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    x = (x - mean) / std

    seg, lap = SR * 10, SR // 2
    step = seg - lap
    starts = list(range(0, max(1, n - lap), step))
    chunks = torch.stack([torch.nn.functional.pad(x[:, s:s + seg], (0, seg - min(seg, n - s)))
                          for s in starts])
    ramp = torch.linspace(0, 1, lap)
    out = torch.zeros(4, 2, n)
    weight = torch.zeros(n)
    batch = 4 if _device == "cuda" else 1
    for i in range(0, len(starts), batch):
        part = chunks[i:i + batch]
        if gpu_lock is not None and _device == "cuda":
            with gpu_lock:
                res = _infer(part)
        else:
            res = _infer(part)
        for s, r in zip(starts[i:i + batch], res):
            m = min(seg, n - s)
            w = torch.ones(m)
            if s > 0:
                w[:lap] = ramp[:min(lap, m)] if m >= lap else ramp[:m]
            if s != starts[-1]:
                w[m - lap:] = torch.minimum(w[m - lap:], ramp.flip(0))
            out[:, :, s:s + m] += r[:, :, :m] * w
            weight[s:s + m] += w
    out = (out / weight.clamp(min=1e-4)) * std
    names = list(_model.sources)
    return {name: out[names.index(name)].T.numpy() for name in STEMS}


def _infer(part):
    import torch
    with torch.inference_mode():
        try:
            return _model(part.to(_device)).cpu()
        except torch.cuda.OutOfMemoryError:
            torch.cuda.empty_cache()
            return torch.cat([_model(p[None].to(_device)).cpu() for p in part])
        finally:
            # leave the memory to the other worker and other programs; a full card is far slower
            if _device == "cuda":
                torch.cuda.empty_cache()

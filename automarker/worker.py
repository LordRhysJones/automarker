"""Code that runs inside the analysis worker processes."""
from __future__ import annotations

import os
import traceback

_gpu_lock = None
_use_gpu = True


def init(gpu_lock, use_gpu: bool, threads: int) -> None:
    global _gpu_lock, _use_gpu
    _gpu_lock, _use_gpu = gpu_lock, use_gpu
    for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMBA_NUM_THREADS"):
        os.environ[name] = str(threads)
    try:        # stay out of the way of the playout software, which may be playing on this computer
        import psutil
        psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:
        pass
    try:
        import torch
        torch.set_num_threads(threads)
    except Exception:
        pass


def warm_up() -> str:
    from .analysis import vocals
    try:
        return vocals.load(_use_gpu)
    except vocals.SeparationUnavailable as e:
        return str(e)


def analyse(path: str, length_ms: int) -> dict:
    """Never raises: a problem with one file must not disturb the pool."""
    try:
        from .analysis import engine
        from .analysis.model import AnalysisError
        try:
            st = os.stat(path)
            a, peaks = engine.analyse(path, length_ms, _use_gpu, _gpu_lock)
        except FileNotFoundError:
            return {"ok": False, "error": "The audio file is missing", "retry": False}
        except AnalysisError as e:
            return {"ok": False, "error": str(e), "retry": "too long" in str(e) or "cannot be read" in str(e)}
        except OSError as e:
            return {"ok": False, "error": f"The audio file cannot be read: {e.strerror or e}", "retry": True}
        return {"ok": True, "data": a.to_json(), "peaks": peaks, "size": st.st_size, "mtime": st.st_mtime,
                "engine": a.engine, "length_ms": a.length_ms}
    except MemoryError:
        return {"ok": False, "error": "Not enough memory to analyse this file", "retry": True}
    except Exception as e:
        return {"ok": False, "error": f"Analysis error: {type(e).__name__}: {e}", "retry": True,
                "trace": traceback.format_exc()[-1500:]}

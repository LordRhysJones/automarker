"""Plays decoded audio through the default output device."""
from __future__ import annotations

from typing import Optional

import numpy as np

from .analysis.decode import SR


class Player:
    def __init__(self):
        self.audio: Optional[np.ndarray] = None
        self._pos = self._end = 0
        self._stream = None
        self.playing = False
        self.volume = 0.8

    def load(self, audio: Optional[np.ndarray]) -> None:
        self.stop()
        self.audio = audio

    def play(self, start_ms: float = 0, end_ms: Optional[float] = None) -> None:
        """Raises sounddevice.PortAudioError when there is no usable output device."""
        if self.audio is None:
            return
        self.stop()
        import sounddevice as sd
        n = len(self.audio)
        self._pos = min(max(0, int(start_ms * SR / 1000)), n)
        self._end = n if end_ms is None else min(n, int(end_ms * SR / 1000))
        self._stream = sd.OutputStream(SR, channels=2, dtype="float32", callback=self._fill, latency="low")
        self.playing = True
        self._stream.start()

    def _fill(self, out, frames, _time, _status) -> None:
        n = max(0, min(frames, self._end - self._pos))
        if n:
            out[:n] = self.audio[self._pos:self._pos + n] * self.volume
        out[n:] = 0
        self._pos += n
        if n < frames:
            self.playing = False

    def stop(self) -> None:
        self.playing = False
        stream, self._stream = self._stream, None
        if stream is not None:
            stream.abort()
            stream.close()

    @property
    def position_ms(self) -> float:
        delay = self._stream.latency if self._stream is not None and self.playing else 0
        return max(0.0, self._pos / SR - delay) * 1000

"""Result of analysing one file.  Plain data, so it can cross processes and be cached as JSON."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from typing import Optional

ENGINE_VERSION = 1      # raise this whenever results would change; cached results are then ignored


class AnalysisError(Exception):
    """The file cannot be analysed; the message is shown to the user."""


@dataclass
class TrackAnalysis:
    length_ms: int = 0
    engine: int = ENGINE_VERSION
    # loudness
    lufs: float = -70.0
    dynamic_range: float = 0.0
    body_db: float = -70.0              # typical level of the loud part of the track
    # content
    content_start: int = 0
    content_end: int = 0
    strong_start: int = 0               # first moment close to full level
    abrupt_start: bool = False          # file begins in the middle of sound
    # rhythm
    bpm: float = 0.0
    beat_strength: float = 0.0          # 0..1, how clear the pulse is
    beats: list[int] = field(default_factory=list)
    downbeats: list[int] = field(default_factory=list)
    phrases: list[int] = field(default_factory=list)
    sections: list[int] = field(default_factory=list)
    # elements, as [start, end] ranges; only searched inside `separated`
    vocals: list[list[int]] = field(default_factory=list)
    strong_vocals: list[list[int]] = field(default_factory=list)
    drums: list[list[int]] = field(default_factory=list)
    separated: list[list[int]] = field(default_factory=list)
    instrumental: bool = False
    vocal_contrast: float = 0.0         # dB the vocal stem lies above (+) or below (-) the decision level
    vocal_method: str = "none"          # "separation" or "spectral"
    # ending
    ending: str = "cold"                # fade | ring | cold
    decay_start: int = 0                # level leaves the body of the song for good
    decay_12: int = 0                   # ... and is 12 dB down for good
    quiet_from: int = 0                 # ... and is 25 dB down for good
    # coarse level curve, 100 ms steps, whole dB (recommendations reason about residual level)
    level: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def first_vocal(self) -> Optional[int]:
        return self.vocals[0][0] if self.vocals else None

    @property
    def last_vocal(self) -> Optional[int]:
        return self.vocals[-1][1] if self.vocals else None

    @property
    def last_strong_vocal(self) -> Optional[int]:
        return self.strong_vocals[-1][1] if self.strong_vocals else self.last_vocal

    def level_at(self, ms: float) -> float:
        if not self.level:
            return self.body_db
        return self.level[min(max(int(ms // 100), 0), len(self.level) - 1)]

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> "TrackAnalysis":
        raw = json.loads(text)
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in raw.items() if k in names})

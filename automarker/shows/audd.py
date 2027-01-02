"""Recognises songs with AudD (https://docs.audd.io/enterprise/).  Off unless the user enters a key of their own.

This is the only part of AutoMarker that sends audio out, and every 12 seconds that are recognised cost the user one
request.  So only the stretches nothing else could explain are sent, one piece in four is recognised, and every answer is
kept: preparing the same episode again costs nothing.  `Budget` refuses whatever would go over the user's limit, before it
is sent.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import ssl
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from ..analysis.decode import NO_WINDOW
from ..config import find_tool

HOST = "enterprise.audd.io"
PIECE_S = 12            # AudD counts one request per 12 seconds
SKIP = 3                # pieces left out after each one that is recognised
STEP_S = PIECE_S * (1 + SKIP)
TIMEOUT_S = 180


class AuddError(Exception):
    pass


class Budget:
    """Counts the requests.  AudD's answers do not tell how many are left, and when its month begins is not known here, so the
    limit holds for any 31 days."""
    DAYS = 31
    _lock = threading.Lock()

    def __init__(self, path: Path, limit: int):
        self.path, self.limit = path, limit

    def _entries(self) -> list[dict]:
        if not self.path.exists():
            return []
        try:
            since = time.time() - self.DAYS * 86400
            return [e for e in json.loads(self.path.read_text("utf-8")) if float(e["at"]) > since and int(e["n"]) > 0]
        except (OSError, ValueError, TypeError, KeyError):
            # not "nothing used yet"
            raise AuddError(f"The record of AudD requests cannot be read, so nothing is sent: {self.path}") from None

    def used(self) -> int:
        return sum(e["n"] for e in self._entries())

    def reserve(self, n: int) -> None:
        """Written down before anything is sent, and not taken back if it then fails: AudD may have counted it."""
        with Budget._lock:
            entries = self._entries()
            left = self.limit - sum(e["n"] for e in entries)
            if n > left:
                raise AuddError(f"Nothing was sent to AudD: {n} requests are needed, but only {max(0, left)} of your limit of "
                                f"{self.limit} in {self.DAYS} days are left")
            entries.append({"at": time.time(), "n": n})
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(entries), "utf-8")
                os.replace(tmp, self.path)
            except OSError as e:
                raise AuddError(f"The AudD requests cannot be counted, so nothing is sent: {e.strerror or e}") from None


@dataclass
class Heard:
    """One recognised piece.  Times in seconds within the file."""
    start_s: float
    end_s: float
    begin_s: float      # where the song would begin if it is played from its start
    artist: str
    title: str
    score: int = 0


def cost(seconds: float) -> int:
    """Requests for this much audio."""
    return math.ceil(seconds / STEP_S)


def _clock(text) -> float:
    total = 0.0
    for p in str(text).split(":"):
        total = total * 60 + float(p)
    return total


def parse(text: str, lo: float) -> list[Heard]:
    try:
        d = json.loads(text)
    except ValueError:
        raise AuddError("AudD sent an answer that is not understood") from None
    if not isinstance(d, dict) or d.get("status") != "success":
        e = d.get("error") if isinstance(d, dict) else None
        code = e.get("error_code", "") if isinstance(e, dict) else ""
        said = str(e.get("error_message", "") if isinstance(e, dict) else e or "no reason given")
        if str(code) in ("900", "901"):
            raise AuddError("AudD does not accept the key, or the free requests are used up. Check dashboard.audd.io")
        raise AuddError(f"AudD refused: {said[:200]}" + (f" (error {code})" if code else ""))
    out = []
    try:
        for piece in d.get("result") or []:
            at = lo + _clock(piece["offset"])
            for s in piece.get("songs") or []:
                a = at + float(s.get("start_offset") or 0) / 1000
                b = at + float(s.get("end_offset") or PIECE_S * 1000) / 1000
                out.append(Heard(a, b, a - _clock(s.get("timecode") or "0"), s.get("artist") or "", s.get("title") or "",
                                 int(s.get("score") or 0)))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise AuddError("AudD sent an answer that is not understood") from None
    return sorted(out, key=lambda h: h.start_s)


def _fingerprint(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


class Audd:
    def __init__(self, key: str, cache: Path, budget: Budget, stop: Callable[[], bool] = lambda: False,
                 progress: Callable[[str], None] = lambda t: None):
        self.key, self.cache, self.budget, self.stop, self.progress = key, cache, budget, stop, progress

    def _connect(self) -> http.client.HTTPConnection:
        return http.client.HTTPSConnection(HOST, timeout=TIMEOUT_S, context=ssl.create_default_context())

    def listen(self, path: str, lo: float, hi: float) -> list[Heard]:
        """What is played between these two positions of the file."""
        lo, hi = float(int(lo)), float(math.ceil(hi))
        store = self.cache / f"{_fingerprint(path)}.json"
        try:
            known = json.loads(store.read_text("utf-8"))
        except (OSError, ValueError):
            known = []
        new, at = [], lo        # only what was not asked before
        for k in sorted(known, key=lambda k: k["lo"]):
            if k["hi"] > at and k["lo"] < hi:
                new.append((at, k["lo"]))
                at = k["hi"]
        for a, b in [*new, (at, hi)]:
            if b - a < PIECE_S:
                continue
            audio = self._cut(path, a, b)
            self.cache.mkdir(parents=True, exist_ok=True)
            heard = parse(self._send(audio, cost(b - a)), a)
            known.append({"lo": a, "hi": b, "heard": [asdict(h) for h in heard]})
            tmp = store.with_suffix(".tmp")
            tmp.write_text(json.dumps(known, ensure_ascii=False), "utf-8")
            os.replace(tmp, store)
        every = (Heard(**x) for k in known for x in k["heard"])
        return sorted((h for h in every if h.end_s > lo and h.start_s < hi), key=lambda h: h.start_s)

    def _cut(self, path: str, lo: float, hi: float) -> bytes:
        """This stretch only, small and without any tags or names."""
        try:
            p = subprocess.run([find_tool("ffmpeg"), "-nostdin", "-v", "error", "-ss", str(lo), "-t", str(hi - lo), "-i", path,
                                "-map", "0:a:0", "-map_metadata", "-1", "-ac", "1", "-ar", "44100", "-b:a", "96k", "-f", "mp3", "-"],
                               capture_output=True, creationflags=NO_WINDOW, timeout=600)
        except (OSError, subprocess.TimeoutExpired):
            raise AuddError("The part of the show for AudD could not be cut out") from None
        if len(p.stdout) < 2000:
            raise AuddError("The part of the show for AudD could not be cut out")
        return p.stdout

    def _send(self, audio: bytes, n: int) -> str:
        edge = uuid.uuid4().hex
        fields = {"api_token": self.key, "accurate_offsets": "true", "skip": str(SKIP), "every": "1",
                  "limit": str(n)}
        head = "".join(f'--{edge}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
        head += f'--{edge}\r\nContent-Disposition: form-data; name="file"; filename="show.mp3"\r\n' \
                "Content-Type: audio/mpeg\r\n\r\n"
        start, end = head.encode(), f"\r\n--{edge}--\r\n".encode()

        def body():
            yield start
            for i in range(0, len(audio), 1 << 16):
                if self.stop():
                    raise AuddError("Stopped")
                if i % (1 << 20) == 0:
                    self.progress(f"Sending to AudD: {i * 100 // len(audio)} %")
                yield audio[i:i + (1 << 16)]
            self.progress("Waiting for AudD")
            yield end
        con = self._connect()
        try:
            con.connect()
            self.budget.reserve(n)
            con.request("POST", "/", body(), {"Content-Type": f"multipart/form-data; boundary={edge}", "User-Agent": "AutoMarker",
                                              "Content-Length": str(len(start) + len(audio) + len(end))})
            r = con.getresponse()
            text = r.read().decode("utf-8", "replace")
        except (OSError, http.client.HTTPException) as e:
            raise AuddError(f"AudD cannot be reached: {getattr(e, 'strerror', None) or type(e).__name__}") from None
        finally:
            con.close()
        if r.status != 200 and not text.lstrip().startswith("{"):
            raise AuddError(f"AudD answered with HTTP error {r.status}")
        return text

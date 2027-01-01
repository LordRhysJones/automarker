"""PlayIt Live through its documented Control API (part of the Remote Management module)."""
from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from .base import (ConflictError, ConnectionState, Diagnostic, Field, PlayoutService, Store, StoreError, ToolInfo,
                   TrackRef, TrackRow, UnsupportedStorage, path_key)
from .cues import from_raw, to_raw

# cuePoints, decimal seconds.  "The next track begins at" Cue Out, which is what AutoMarker calls Mix
POINTS = {"start": "cueIn", "intro": "intro", "mix": "cueOut", "hookin": "hookStart", "hookout": "hookEnd"}
CALCULATED = ("activeDuration",)        # follows from the cue points


class ControlApi:
    def __init__(self, url: str, key: str, timeout: float = 20.0):
        self.url = url.rstrip("/")
        self.key, self.timeout = key, timeout
        context = ssl.create_default_context()
        if urllib.parse.urlsplit(self.url).hostname in ("localhost", "127.0.0.1", "::1"):
            # PlayIt Live makes its own certificate; on the same computer nobody can be in between
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        # no system proxy and no redirects: the key goes to this address only
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(),
                                                   urllib.request.HTTPSHandler(context=context))

    def call(self, path: str, body: Optional[dict] = None, **query):
        url = f"{self.url}/api/control/{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        req = urllib.request.Request(url, None if body is None else json.dumps(body).encode("utf-8"), {
            "Authorization": f"Bearer {self.key}", "Accept": "application/json", "Content-Type": "application/json"})
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                data = r.read()
            return json.loads(data) if data.strip() else None
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise StoreError("PlayIt Live did not accept the API key") from e
            detail = e.read(300).decode("utf-8", "replace").strip()
            raise StoreError(f"PlayIt Live answered {e.code} {e.reason} to {path.split('/')[1]}: {detail}") from e
        except ssl.SSLError as e:
            raise StoreError(f"No secure connection to PlayIt Live: {e}") from e
        except (OSError, ValueError) as e:
            reason = getattr(e, "reason", e)
            raise StoreError(f"PlayIt Live cannot be reached at {self.url}: {reason}") from e


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class PlayItStore(Store):
    snapshot_ext = ".json"

    def __init__(self, api: ControlApi):
        self.api = api
        self.index: dict[str, list[str]] = {}       # path key -> track ids

    def refresh_index(self) -> None:
        r = self.api.call("tracks/listItems", columnIds="path")
        index: dict[str, list[str]] = {}
        try:
            at = [c["id"] for c in r["columns"]].index("path")
            for t in r["tracks"]:
                path = t["values"][at]["value"]
                if path:
                    index.setdefault(path_key(path), []).append(t["guid"])
        except (KeyError, TypeError, ValueError, IndexError) as e:
            raise UnsupportedStorage(f"PlayIt Live returned a track list AutoMarker does not understand ({e!r})") from e
        self.index = index

    def check_schema(self) -> None:
        self.refresh_index()
        first = next(iter(self.index.values()), None)
        if first:
            self._track(first[0])

    def can_write(self) -> tuple[bool, str]:
        return True, "Decided by PlayIt Live when a track is saved"

    def _track(self, guid: str) -> dict:
        t = self.api.call(f"tracks/{guid}")
        if not isinstance(t, dict) or not isinstance(t.get("cuePoints"), dict) or "duration" not in t \
                or not {"cueIn", "intro", "cueOut"} <= set(t["cuePoints"]):
            raise UnsupportedStorage("PlayIt Live returned a track in a form AutoMarker does not know")
        return t

    @staticmethod
    def _positions(t: dict) -> dict[str, Optional[int]]:
        pos = {}
        for key, name in POINTS.items():
            v = t["cuePoints"].get(name)
            pos[key] = round(v * 1000) if isinstance(v, (int, float)) and v >= 0 else None
        # cueIn and cueOut always have a value; these mean "not set"
        if pos["start"] == 0:
            pos["start"] = None
        if pos["mix"] is not None and (pos["mix"] == 0 or pos["mix"] >= round(t["duration"] * 1000) - 1):
            pos["mix"] = None
        return pos

    def _row(self, tracks: list[dict]) -> TrackRow:
        t = tracks[0]
        n = round((t["duration"] or 0) * 1000)
        kind = str(t.get("type") or "")
        return TrackRow(
            path_key(t["path"]), {x["guid"]: x["path"] for x in tracks},
            {x["guid"]: to_raw(self._positions(x), n) for x in tracks}, n, t.get("title") or "", t.get("artist") or "",
            t.get("album") or "", t.get("genre") or "", identifier="music" if kind.lower() in ("", "song") else kind,
            native={x["guid"]: json.dumps(x["cuePoints"]) for x in tracks})

    def read_all(self) -> dict[str, TrackRow]:
        self.refresh_index()
        index = self.index
        with ThreadPoolExecutor(6) as pool:
            tracks = {t["guid"]: t for t in pool.map(self._track, [g for ids in index.values() for g in ids])}
        return {k: self._row([tracks[g] for g in ids]) for k, ids in index.items()}

    def _ids(self, path: str) -> list[str]:
        key = path_key(path)
        if key not in self.index:
            self.refresh_index()
        return self.index.get(key, [])

    def read_track(self, path: str) -> Optional[TrackRow]:
        ids = self._ids(path)
        return self._row([self._track(g) for g in ids]) if ids else None

    def preview(self, row, changes, length_ms):
        out = dict(changes)
        pos = from_raw(changes, length_ms)
        if pos.get("start") == 0:
            out["start"] = -1
        if pos.get("mix") is not None and pos["mix"] >= length_ms - 1:
            out["mix"] = -1
        return out

    def write_markers(self, path, changes, expected=None, ref=TrackRef()) -> None:
        if not changes:
            return
        ids = self._ids(path)
        if not ids:
            raise StoreError("PlayIt Live does not have this file. Add it to its library first")
        tracks = [self._track(g) for g in ids]
        row = self._row(tracks)
        if not row.length_ms:
            raise StoreError("PlayIt Live has no duration for this track")
        if expected is not None and row.raw != expected:
            raise ConflictError("The cue points were edited in PlayIt Live while the track was analysed")
        pos = from_raw(changes, row.length_ms)
        for t in tracks:
            # the API replaces the whole track, so everything that was read goes back unchanged
            new = {**t, "cuePoints": dict(t["cuePoints"])}
            for key, ms in pos.items():
                neutral = {"start": 0, "mix": t["duration"]}.get(key)
                new["cuePoints"][POINTS[key]] = ms / 1000 if ms is not None else neutral
            self.api.call(f"tracks/updateTrack/{t['guid']}", {"track": new})
            after = self._track(t["guid"])
            lost = [k for k in t if k not in CALCULATED and k != "cuePoints" and after.get(k) != t[k]]
            if lost:
                raise StoreError(f"PlayIt Live also changed {', '.join(lost)} while saving. Stop here and report this")

    def snapshot(self, destination: Path) -> Path:
        """Every track as PlayIt Live returns it."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        self.refresh_index()
        with ThreadPoolExecutor(6) as pool:
            tracks = list(pool.map(self._track, [g for ids in self.index.values() for g in ids]))
        destination.write_text(json.dumps(tracks, ensure_ascii=False, indent=1), "utf-8")
        return destination


class PlayItService(PlayoutService):
    info = ToolInfo(
        "playitlive", "PlayIt Live", tuple(POINTS),
        how="Cue points are written through PlayIt Live's Control API and read back. This needs its Remote Management "
            "module and an API key. Without that module, choose “PlayIt Live (CSV file)”.",
        after="PlayIt Live's Cue Out is the moment the next track begins, so it receives AutoMarker's Mix position.",
        fields=(Field("url", "Address", default="https://localhost:25433"), Field("key", "API key", "password")),
        known_only=True, sets_own=True)

    def _connect(self, diag):
        if not self.option("key"):
            return ConnectionState.DISCONNECTED, "Enter the API key from PlayIt Live's Remote Management"
        url = self.option("url")
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            return ConnectionState.ERROR, "The address must begin with https:// or http://"
        store = PlayItStore(ControlApi(url, self.option("key")))
        try:
            store.check_schema()
        except StoreError as e:
            diag.append(Diagnostic("Control API", False, str(e)))
            return ConnectionState.ERROR, str(e)
        n = sum(map(len, store.index.values()))
        diag.append(Diagnostic("Control API", True, f"{url}, {n} tracks"))
        return self._open(store, diag, f"PlayIt Live - {n} tracks")

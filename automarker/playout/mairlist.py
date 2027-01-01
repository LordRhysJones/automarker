"""mAirList: an XML file with the extension .mmd beside each audio file ("song.mp3.mmd")."""
from __future__ import annotations

import os
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Optional

from .base import (ConflictError, ConnectionState, Diagnostic, PlayoutService, Store, StoreError, ToolInfo, TrackRef,
                   TrackRow, UnsupportedStorage, path_key)
from .cues import from_raw, to_raw

# decimal seconds from the start of the file
TYPES = {"start": "CueIn", "fadein": "FadeIn", "intro": "Ramp1", "outro": "Outro", "fadeout": "FadeOut",
         "mix": "StartNext", "end": "CueOut", "hookin": "HookIn", "hookout": "HookOut"}
OTHER_NAMES = {"Ramp": "intro"}
AUDIO_EXT = (".mp3", ".mp2", ".flac", ".wav", ".aac", ".m4a", ".ogg", ".opus", ".wma", ".aif", ".aiff", ".ape")


def _seconds(text: Optional[str]) -> Optional[float]:
    try:
        return float((text or "").replace(",", "."))
    except ValueError:
        return None


class Mmd:
    """One .mmd file.  Everything AutoMarker does not know is written back unchanged."""

    def __init__(self, data: bytes, name: str):
        self.bom = data.startswith(b"\xef\xbb\xbf")
        self.crlf = b"\r\n" in data
        try:
            parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
            self.root = ET.fromstring(data, parser)
        except (ET.ParseError, ValueError) as e:
            raise UnsupportedStorage(f"{name} is not readable as XML: {e}") from e
        if self.root.tag != "PlaylistItem":
            raise UnsupportedStorage(f"{name} has an unknown form (<{str(self.root.tag)[:60]}> instead of <PlaylistItem>)")
        if self.root.find("Markers") is None and self.root.find("CueData") is not None:
            raise UnsupportedStorage(f"{name} was written by an old mAirList version. Save it once in the current one")

    @classmethod
    def new(cls, ref: TrackRef) -> "Mmd":
        m = cls(b'<PlaylistItem Class="File"/>', "new")
        m.crlf = True
        for tag, text in (("Title", ref.title), ("Artist", ref.artist), ("Duration", f"{ref.length_ms / 1000:.3f}")):
            if text:
                ET.SubElement(m.root, tag).text = text
        ET.SubElement(m.root, "Markers")
        ET.indent(m.root)
        return m

    def text(self, tag: str) -> str:
        return (self.root.findtext(tag) or "").strip()

    @property
    def length_ms(self) -> int:
        return round((_seconds(self.text("Duration")) or 0) * 1000)

    def positions(self) -> dict[str, Optional[int]]:
        names = {v: k for k, v in TYPES.items()} | OTHER_NAMES
        out: dict[str, Optional[int]] = {}
        for m in self.root.findall("Markers/Marker"):
            key, v = names.get(m.get("Type", "")), _seconds(m.get("Position"))
            if key and key not in out and v is not None and v >= 0:
                out[key] = round(v * 1000)
        return out

    def change(self, changes: dict[str, Optional[int]]) -> None:
        box = self.root.find("Markers")
        if box is None:
            box = ET.SubElement(self.root, "Markers")
        for key, ms in changes.items():
            names = {TYPES[key]} | {n for n, k in OTHER_NAMES.items() if k == key}
            found = [m for m in box.findall("Marker") if m.get("Type") in names]
            for m in found[0 if ms is None else 1:]:
                box.remove(m)
            if ms is not None:
                m = found[0] if found else ET.SubElement(box, "Marker", {"Type": TYPES[key]})
                m.set("Position", f"{ms / 1000:.3f}")
        ET.indent(box, level=1)

    def data(self) -> bytes:
        text = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(self.root, encoding="unicode") + "\n"
        if self.crlf:
            text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        return (b"\xef\xbb\xbf" if self.bom else b"") + text.encode("utf-8")


class MmdStore(Store):
    snapshot_ext = ".zip"

    def __init__(self, folders: list[str]):
        self.folders = folders
        self.problems: list[str] = []

    def available(self) -> bool:
        return any(os.path.isdir(f) for f in self.folders)

    def can_write(self) -> tuple[bool, str]:
        for f in filter(os.path.isdir, self.folders):
            try:
                fd, name = tempfile.mkstemp(".tmp", "automarker-", f)
                os.close(fd)
                os.unlink(name)
            except OSError as e:
                return False, f"{f}: {e.strerror}"
        return (True, "Files can be created in the music folders") if self.available() else \
            (False, "None of the music folders is available")

    def files(self):
        for folder in self.folders:
            for root, _dirs, names in os.walk(folder):
                for n in names:
                    if n.lower().endswith(".mmd") and n[:-4].lower().endswith(AUDIO_EXT):
                        yield os.path.join(root, n)

    def _row(self, mmd: str) -> Optional[TrackRow]:
        try:
            m = Mmd(Path(mmd).read_bytes(), mmd)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise StoreError(f"{mmd} cannot be read: {e.strerror}") from e
        path = mmd[:-4]
        n = m.length_ms
        pos = m.positions()
        native = " ".join(f"{x.get('Type')}={x.get('Position')}" for x in m.root.findall("Markers/Marker"))
        kind = m.text("Type")
        return TrackRow(path_key(path), {0: path}, {0: to_raw(pos, n)}, n, m.text("Title"), m.text("Artist"),
                        identifier="" if kind.lower() in ("", "music") else kind, native={0: native})

    def read_all(self) -> dict[str, TrackRow]:
        out = {}
        self.problems = []
        for f in self.files():
            try:
                row = self._row(f)
                if row:
                    out[row.key] = row
            except StoreError as e:
                self.problems.append(str(e))
        return out

    def read_track(self, path: str) -> Optional[TrackRow]:
        return self._row(path + ".mmd")

    def write_markers(self, path, changes, expected=None, ref=TrackRef()) -> None:
        if not changes:
            return
        target = Path(path + ".mmd")
        try:
            old = target.read_bytes()
            m = Mmd(old, str(target))
        except FileNotFoundError:
            if expected:
                raise ConflictError("The .mmd file was deleted while the track was analysed") from None
            if not ref.length_ms:
                raise StoreError("The length of the track is unknown") from None
            old, m = None, Mmd.new(ref)
        except OSError as e:
            raise StoreError(f"{target} cannot be read: {e.strerror}") from e
        n = m.length_ms
        if not n:
            raise StoreError(f"{target} has no Duration")
        if old is not None and expected is not None and {0: to_raw(m.positions(), n)} != expected:
            raise ConflictError("The .mmd file was changed while the track was analysed")
        m.change(from_raw(changes, n))
        tmp = None
        try:
            # written beside the target and then swapped in, so mAirList never sees half a file
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix="automarker-", suffix=".tmp", delete=False) as f:
                tmp = f.name
                f.write(m.data())
                f.flush()
                os.fsync(f.fileno())
            if old is None and target.exists() or old is not None and target.read_bytes() != old:
                raise ConflictError("The .mmd file was changed at the same time")
            os.replace(tmp, target)
            tmp = None
        except OSError as e:
            raise StoreError(f"{target} cannot be written: {e.strerror}") from e
        finally:
            if tmp:
                os.unlink(tmp)

    def snapshot(self, destination: Path) -> Path:
        """All existing .mmd files with their full path inside the archive."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("README.txt", "The .mmd files as they were before AutoMarker changed them.\n")
                for f in self.files():
                    z.writestr(f.replace(":", "").replace("\\", "/").lstrip("/"), Path(f).read_bytes())
            with zipfile.ZipFile(destination) as z:
                bad = z.testzip()
        except OSError as e:
            raise StoreError(f"Backup failed: {e}") from e
        if bad:
            raise StoreError(f"The backup is damaged at {bad}")
        return destination


class MairListService(PlayoutService):
    info = ToolInfo(
        "mairlist", "mAirList", tuple(TYPES),
        how="Cue markers are written into mAirList metadata files (song.mp3.mmd) beside the audio files and read back. "
            "The audio files themselves are not touched.",
        after="mAirList reads these files when it opens or imports a track. Tracks that are already in mAirListDB keep "
              "their old markers until you select them in the database window and use Mass Edit to read the MMD files again.",
        uses_folders=True, sets_own=True)

    def _connect(self, diag):
        folders = self.settings.folders
        if not folders:
            return ConnectionState.DISCONNECTED, "Add the music folders mAirList uses (Settings > Music library)"
        for f in folders:
            ok = os.path.isdir(f)
            diag.append(Diagnostic("Music folder", ok, f if ok else f"{f} is not available"))
        store = MmdStore(list(folders))
        if not store.available():
            return ConnectionState.DISCONNECTED, "None of the music folders is available"
        rows = store.read_all()
        diag.append(Diagnostic("Metadata files", True, f"{len(rows)} .mmd files belong to audio files"))
        for p in store.problems[:20]:
            diag.append(Diagnostic("Unreadable metadata file", False, p))
        return self._open(store, diag, f"{len(folders)} music folder(s), {len(rows)} metadata files")

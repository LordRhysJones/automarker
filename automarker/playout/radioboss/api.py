"""Client for RadioBOSS's Remote Control API.

For markers it is only a second opinion after the database read-back: `readtag` reports what the running RadioBOSS
program sees.  `writetag` is deliberately not used - it takes the whole tag, title and artist included, and could
rewrite metadata inside the audio files.  The scheduler (schedule.py) is read and changed through this API only.
"""
from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from ...markers import MARKERS, normalise_raw


class ApiError(Exception):
    pass


class RadioBossApi:
    def __init__(self, port: int, password: str, host: str = "127.0.0.1", timeout: float = 5.0):
        self.host, self.port, self.password, self.timeout = host, port, password, timeout
        # never send the password through a system proxy
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _get(self, action: str, **params: str) -> str:
        query = urllib.parse.urlencode({"pass": self.password, "action": action, **params},
                                       quote_via=urllib.parse.quote)
        try:
            with self._opener.open(f"http://{self.host}:{self.port}/?{query}", timeout=self.timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise ApiError(f"RadioBOSS API answered {e.code}") from None
        except (OSError, urllib.error.URLError) as e:
            # the URL holds the password, so only the reason is reported
            raise ApiError(f"RadioBOSS API is not reachable: {getattr(e, 'reason', e)}") from None

    def _xml(self, action: str, **params: str) -> ET.Element:
        text = self._get(action, **params)
        try:
            return ET.fromstring(text)
        except ET.ParseError:
            raise ApiError(f"Unexpected answer from RadioBOSS: {text[:120]!r}") from None

    def schedule(self, kind: str, **params: str) -> str:
        """`list` answers with XML, `add`, `update`, `delete` and `run` with OK, `state` with on or off."""
        return self._get("schedule", type=kind, **params)

    def status(self) -> dict[str, str]:
        root = self._xml("status")
        player = root if root.tag == "Player" else root.find(".//Player")
        if player is None:
            raise ApiError("RadioBOSS did not report its status")
        return {k.lower(): v for k, v in player.attrib.items()}

    def read_markers(self, path: str) -> dict[str, int]:
        """Raw marker values for the markers readtag exposes (Mix Start is not among them)."""
        node = self._xml("readtag", fn=path).find(".//File")
        if node is None:
            raise ApiError("RadioBOSS returned no tag information for this file")
        attrs = {k.lower(): v for k, v in node.attrib.items()}
        return {k: normalise_raw(attrs[m.api_attr.lower()]) for k, m in MARKERS.items()
                if m.api_attr and m.api_attr.lower() in attrs}

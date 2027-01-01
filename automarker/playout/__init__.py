"""All supported playout tools.  docs/PLAYOUT_TOOLS.md tells where each format comes from."""
from __future__ import annotations

from ..config import Settings
from .base import (ConflictError, ConnectionState, Diagnostic, MarkerResult, PlayoutService, Store, StoreError, ToolInfo,
                   TrackRef, TrackRow, UnsupportedStorage, WriteOutcome, path_key)
from .export import CsvService, ExportService, MyriadService, PlayItCsvService, StationPlaylistService
from .mairlist import MairListService
from .mysql import RadioDJService, SamService
from .playitlive import PlayItService
from .radioboss import RadioBossService

TOOLS: dict[str, type[PlayoutService]] = {s.info.id: s for s in (
    RadioBossService, RadioDJService, MyriadService, MairListService, PlayItService, PlayItCsvService, SamService,
    StationPlaylistService, CsvService)}


def create(settings: Settings) -> PlayoutService:
    return TOOLS.get(settings.playout, RadioBossService)(settings)


__all__ = ["TOOLS", "create", "ConflictError", "ConnectionState", "Diagnostic", "ExportService", "MarkerResult",
           "PlayoutService", "Store", "StoreError", "ToolInfo", "TrackRef", "TrackRow", "UnsupportedStorage",
           "WriteOutcome", "path_key"]

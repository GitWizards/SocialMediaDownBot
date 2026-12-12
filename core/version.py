"""Versione del progetto (Semantic Versioning) letta dal file VERSION."""
from __future__ import annotations

from .config import ROOT

try:
    __version__ = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
except OSError:  # pragma: no cover
    __version__ = "0.0.0"

"""
Manutenzione: blocco dei download per singola piattaforma o per tutto il servizio.

Stato salvato nel database (meta 'maintenance'), così bot e sito — processi diversi — lo vedono
entrambi. Letto con una cache di pochi secondi: nessuna query per ogni messaggio.

Formato: {"_all": {...}, "instagram": {"on": true, "note": "…", "until": "2026-11-06T18:00", "since": "…"}}
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

import orjson

from . import db

ALL = "_all"
_TTL = 10
_cache: tuple[float, dict] = (0.0, {})
_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now()


def _parse(until: str | None) -> datetime | None:
    if not until:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(until, fmt)
        except ValueError:
            continue
    return None


def state(fresh: bool = False) -> dict:
    """Tutte le manutenzioni attive (quelle scadute vengono ignorate)."""
    global _cache
    if not fresh and time.monotonic() - _cache[0] < _TTL:
        return _cache[1]
    try:
        raw = orjson.loads(db.meta_get("maintenance") or "{}")
    except ValueError:
        raw = {}
    active = {}
    for key, m in raw.items():
        if not m.get("on"):
            continue
        end = _parse(m.get("until"))
        if end and end <= _now():
            continue                       # scaduta: torna disponibile da sola
        active[key] = m
    _cache = (time.monotonic(), active)
    return active


def blocked(platform_key: str) -> dict | None:
    """La manutenzione che blocca questa piattaforma (generale o specifica), oppure None."""
    s = state()
    return s.get(ALL) or s.get(platform_key)


def set_state(key: str, on: bool, note: str = "", until: str | None = None) -> None:
    global _cache
    with _lock:
        try:
            raw = orjson.loads(db.meta_get("maintenance") or "{}")
        except ValueError:
            raw = {}
        if on:
            raw[key] = {"on": True, "note": (note or "").strip()[:300], "until": until or None,
                        "since": raw.get(key, {}).get("since") if raw.get(key, {}).get("on") else
                        _now().strftime("%Y-%m-%d %H:%M")}
        else:
            raw.pop(key, None)
        db.meta_set("maintenance", orjson.dumps(raw).decode())
        _cache = (0.0, {})


def until_label(m: dict) -> str:
    end = _parse(m.get("until"))
    if not end:
        return ""
    return end.strftime("%H:%M") if end.date() == _now().date() else end.strftime("%d/%m %H:%M")

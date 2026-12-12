"""
Una sola istanza per volta (bot e sito).

Usa un lock del sistema operativo (flock) su un file nella cartella del progetto:
- se il processo muore, anche in modo brusco, il lock si libera da solo (niente file "orfani")
- una seconda istanza esce subito con codice 1, così la sua screen si chiude e non si accumulano copie
"""
from __future__ import annotations

import fcntl
import os
import sys

from .config import ROOT

_held: dict[str, object] = {}


def acquire(name: str) -> None:
    path = ROOT / f".{name}.lock"
    f = open(path, "a+")          # noqa: SIM115 — deve restare aperto per tutta la vita del processo
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.seek(0)
        pid = f.read().strip() or "?"
        sys.stderr.write(
            f"❌ {name} è già in esecuzione (PID {pid}): non avvio una seconda copia.\n"
            f"   Per riavviarlo:  bash scripts/screen.sh restart\n")
        sys.exit(1)
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    _held[name] = f


def running_pid(name: str) -> int | None:
    """PID dell'istanza attiva, se c'è (usato dagli script)."""
    path = ROOT / f".{name}.lock"
    if not path.exists():
        return None
    with open(path) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
            return None                 # nessuno lo tiene → non in esecuzione
        except BlockingIOError:
            txt = f.read().strip()
            return int(txt) if txt.isdigit() else None

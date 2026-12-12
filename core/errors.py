"""
Registro errori in un database separato (errors.db), pensato per essere inviato e analizzato.

- raccoglie: eccezioni del sito, del bot, avvisi dei downloader, errori di ffmpeg, link senza risultato
- errori identici vengono raggruppati (fingerprint): un contatore invece di mille righe uguali
- per ogni gruppo tiene traceback, contesto e gli ultimi link che lo hanno causato
- toglie token e password dai testi, non blocca mai il programma (best effort)
"""
from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
import traceback
from contextvars import ContextVar
from datetime import datetime

import orjson

from .config import ADMIN_PASSWORD, ROOT, SECRET_KEY, TOKEN
from .version import __version__

ERR_DB = ROOT / "errors.db"
MAX_GROUPS = 3000
MAX_SAMPLES = 8

# contesto della richiesta in corso (link, piattaforma, chat…): lo legge anche il logging
CONTEXT: ContextVar[dict | None] = ContextVar("error_context", default=None)
# True durante ricontrolli/test/pagina stato: sono verifiche di link già noti, non nuovi errori
MUTED: ContextVar[bool] = ContextVar("errors_muted", default=False)

_lock = threading.Lock()
_ready = False
_SECRETS = [s for s in (TOKEN, ADMIN_PASSWORD, SECRET_KEY) if s and len(s) >= 6]
_NUMS = re.compile(r"0x[0-9a-f]+|\b\d{3,}\b", re.I)
_URLS = re.compile(r"https?://\S+")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# problemi di rete verso Telegram/servizi: un'unica riga, aggiornata al massimo ogni NET_EVERY secondi
_NET_KINDS = ("NetworkError", "TimedOut", "ConnectError", "ConnectTimeout", "ReadTimeout", "RemoteProtocolError")
NET_EVERY = 600
_net_last: dict[str, float] = {}
# librerie che avvisano per cose normali (tentativi ripetuti, job già in corso): solo gli ERROR
_QUIET_LOGGERS = ("urllib3", "apscheduler", "httpx", "httpcore", "instaloader", "yt_dlp", "PIL")


def _redact(text: str | None) -> str:
    text = text or ""
    for s in _SECRETS:
        text = text.replace(s, "•••")
    return re.sub(r"bot\d+:[\w-]{30,}", "bot•••", text)


def _conn() -> sqlite3.Connection:
    global _ready
    conn = sqlite3.connect(ERR_DB, timeout=5, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=3000")
    if not _ready:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS errors (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT UNIQUE NOT NULL,
                source      TEXT,   -- web | bot | downloader | ffmpeg | job
                kind        TEXT,   -- classe dell'eccezione o tipo di problema
                place       TEXT,   -- rotta, funzione o piattaforma
                message     TEXT,
                traceback   TEXT,
                context     TEXT,   -- JSON dell'ultima occorrenza
                samples     TEXT,   -- JSON: ultimi link / dettagli
                count       INTEGER NOT NULL DEFAULT 1,
                first_ts    TEXT,
                last_ts     TEXT,
                version     TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_errors_last ON errors(last_ts);
        """)
        _ready = True
    return conn


def record(source: str, exc: BaseException | None = None, *, message: str | None = None,
           place: str | None = None, kind: str | None = None, tb: str | None = None, **context) -> None:
    """Registra un errore. Non solleva mai eccezioni."""
    try:
        if MUTED.get():
            return
        ctx = {**(CONTEXT.get() or {}), **{k: v for k, v in context.items() if v not in (None, "")}}
        kind = kind or (type(exc).__name__ if exc else "Problema")
        msg = _ANSI.sub("", _redact(message or (str(exc) if exc else "")))[:2000]
        if kind in _NET_KINDS and kind != "BadRequest":          # rete giù: niente valanghe di righe uguali
            import time as _t
            key = f"{source}|{kind}"
            if _t.monotonic() - _net_last.get(key, -NET_EVERY) < NET_EVERY:
                return
            _net_last[key] = _t.monotonic()
            place, tb = "rete", None
            msg = f"Rete non raggiungibile ({msg.splitlines()[0][:120] if msg else kind})"
        if exc and not tb and exc.__traceback__:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        tb = _redact(tb)[-12000:] if tb else None
        place = place or ctx.get("place") or ""
        # stessa origine + tipo + posto + messaggio "normalizzato" (senza numeri/ID) = stesso errore
        norm = _NUMS.sub("#", _URLS.sub("<url>", msg.splitlines()[0] if msg else ""))[:200]
        if place == "rete":
            norm = "rete"
        fp = hashlib.sha1(f"{source}|{kind}|{place}|{norm}".encode()).hexdigest()[:16]
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sample = {k: ctx[k] for k in ("url", "chat", "stage") if k in ctx}
        sample["ts"] = now
        with _lock:
            conn = _conn()
            try:
                row = conn.execute("SELECT samples FROM errors WHERE fingerprint = ?", (fp,)).fetchone()
                samples = (orjson.loads(row[0]) if row and row[0] else [])
                if len(sample) > 1:
                    samples = (samples + [sample])[-MAX_SAMPLES:]
                ctx_json = orjson.dumps(ctx, default=str).decode()[:4000]
                if row:
                    conn.execute(
                        "UPDATE errors SET count = count + 1, last_ts = ?, message = ?, traceback = COALESCE(?, traceback),"
                        " context = ?, samples = ?, version = ? WHERE fingerprint = ?",
                        (now, msg, tb, ctx_json, orjson.dumps(samples).decode(), __version__, fp))
                else:
                    conn.execute(
                        "INSERT INTO errors (fingerprint, source, kind, place, message, traceback, context, samples,"
                        " count, first_ts, last_ts, version) VALUES (?,?,?,?,?,?,?,?,1,?,?,?)",
                        (fp, source, kind, place, msg, tb, ctx_json, orjson.dumps(samples).decode(), now, now,
                         __version__))
                    n = conn.execute("SELECT COUNT(*) FROM errors").fetchone()[0]
                    if n > MAX_GROUPS:
                        conn.execute("DELETE FROM errors WHERE id IN (SELECT id FROM errors ORDER BY last_ts LIMIT ?)",
                                     (n - MAX_GROUPS,))
                conn.commit()
            finally:
                conn.close()
    except Exception:  # noqa: BLE001 — il registro errori non deve mai causare errori
        pass


class DBHandler(logging.Handler):
    """Manda nel registro tutti i WARNING/ERROR dei nostri logger (con il contesto della richiesta)."""

    SOURCES = {"downloaders": "downloader", "bot": "bot", "bot.delivery": "bot", "web": "web",
               "admin": "web", "flask.app": "web"}

    def emit(self, record_: logging.LogRecord) -> None:
        if record_.levelno < logging.WARNING:
            return
        name = record_.name
        if record_.levelno < logging.ERROR and name.split(".")[0] in _QUIET_LOGGERS:
            return
        source = self.SOURCES.get(name, self.SOURCES.get(name.split(".")[0], "app"))
        exc = record_.exc_info[1] if record_.exc_info else None
        tb = "".join(traceback.format_exception(*record_.exc_info)) if record_.exc_info else None
        msg = record_.getMessage()
        if msg.startswith("Exception on "):       # già registrata da got_request_exception
            return
        if "ffmpeg" in msg.lower():
            source = "ffmpeg"
        # posto: per i downloader la piattaforma ("TikTok: …"), altrimenti la rotta/fase in corso
        prefix = _URLS.sub("", msg.split(":", 1)[0]).strip(" (")[:40]
        place = prefix if source in ("downloader", "ffmpeg") else ((CONTEXT.get() or {}).get("place") or prefix)
        record(source, exc, message=msg, place=place, kind=type(exc).__name__ if exc else record_.levelname,
               tb=tb, logger=name, where=f"{record_.module}:{record_.lineno}")


class OneLineFormatter(logging.Formatter):
    """Nel log a schermo una riga per errore: il traceback completo va solo in errors.db."""

    def format(self, record_: logging.LogRecord) -> str:
        saved = record_.exc_info, record_.exc_text
        record_.exc_info = record_.exc_text = None
        try:
            text = super().format(record_)
        finally:
            record_.exc_info, record_.exc_text = saved
        return text + ("  [dettagli in errors.db]" if saved[0] else "")


_installed = False


def install_logging() -> None:
    global _installed
    if _installed:
        return
    root = logging.getLogger()
    for h in root.handlers:                       # console: niente traceback lunghi nelle screen
        if isinstance(h, logging.StreamHandler) and not isinstance(h, DBHandler):
            fmt = h.formatter._fmt if h.formatter else "%(asctime)s %(levelname)s %(name)s: %(message)s"
            h.setFormatter(OneLineFormatter(fmt))
    root.addHandler(DBHandler(level=logging.WARNING))
    _installed = True


# ─── lettura (gestionale) ───────────────────────────────────────────────────

def list_errors(source: str = "", q: str = "", limit: int = 200) -> list[dict]:
    try:
        conn = _conn()
        conn.row_factory = sqlite3.Row
        where, args = ["1=1"], []
        if source:
            where.append("source = ?")
            args.append(source)
        if q:
            where.append("(message LIKE ? OR place LIKE ? OR samples LIKE ?)")
            args += [f"%{q}%"] * 3
        rows = conn.execute(f"SELECT id, source, kind, place, message, count, first_ts, last_ts, version"
                            f" FROM errors WHERE {' AND '.join(where)} ORDER BY last_ts DESC LIMIT ?",
                            [*args, limit]).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def get_error(eid: int) -> dict | None:
    try:
        conn = _conn()
        conn.row_factory = sqlite3.Row
        r = conn.execute("SELECT * FROM errors WHERE id = ?", (eid,)).fetchone()
        conn.close()
        if not r:
            return None
        d = dict(r)
        d["context"] = orjson.loads(d["context"] or "{}")
        d["samples"] = orjson.loads(d["samples"] or "[]")
        return d
    except (sqlite3.Error, ValueError):
        return None


def stats() -> dict:
    try:
        conn = _conn()
        rows = conn.execute("SELECT source, COUNT(*), SUM(count) FROM errors GROUP BY source").fetchall()
        day = conn.execute("SELECT COALESCE(SUM(count),0) FROM errors WHERE last_ts >= datetime('now','-1 day')").fetchone()[0]
        conn.close()
        return {"by_source": {r[0]: (r[1], r[2]) for r in rows}, "groups": sum(r[1] for r in rows),
                "total": sum(r[2] or 0 for r in rows), "last_24h": day}
    except sqlite3.Error:
        return {"by_source": {}, "groups": 0, "total": 0, "last_24h": 0}


def delete(eid: int | None = None) -> None:
    with _lock:
        conn = _conn()
        if eid is None:
            conn.execute("DELETE FROM errors")
        else:
            conn.execute("DELETE FROM errors WHERE id = ?", (eid,))
        conn.commit()
        conn.close()


def snapshot(path) -> None:
    """Copia coerente di errors.db (anche con WAL attivo) da scaricare."""
    with _lock:
        src = _conn()
        dst = sqlite3.connect(path)
        src.backup(dst)
        dst.close()
        src.close()


def forget_chat(chat_id) -> None:
    """Oblio: toglie l'ID della chat dal contesto e dagli esempi degli errori (l'errore tecnico resta)."""
    cid = str(chat_id)
    try:
        with _conn() as conn:
            for eid, ctx, smp in conn.execute("SELECT id, context, samples FROM errors WHERE context LIKE ? OR samples LIKE ?",
                                               (f"%{cid}%", f"%{cid}%")).fetchall():
                conn.execute("UPDATE errors SET context = ?, samples = ? WHERE id = ?",
                             ((ctx or "").replace(cid, "anon"), (smp or "").replace(cid, "anon"), eid))
    except Exception:  # noqa: BLE001 — l'oblio sul DB principale non deve fallire per questo
        pass

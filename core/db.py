"""
Database SQLite condiviso tra bot e sito.

- WAL + busy_timeout: bot e sito scrivono in contemporanea senza "database is locked"
- migrazioni versionate (PRAGMA user_version)
- indici su chat_id / ts / name: le query del gestionale passano da secondi a millisecondi
"""
from __future__ import annotations

import csv
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Iterator

from .config import DB_PATH, ROOT
from .platforms import detect

SCHEMA_VERSION = 11
_lock = threading.Lock()
_migrated = False


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    migrate()
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# ─── Migrazioni ─────────────────────────────────────────────────────────────

def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _parse_legacy_date(value: str | None) -> str | None:
    if not value:
        return None
    for fmt in ("%d/%m/%y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None


def _platform_key(url: str | None) -> str:
    p = detect(url or "")
    return p.key if p else ""


def _m1(conn: sqlite3.Connection) -> None:
    """Schema base (compatibile con il vecchio database.db)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            message_user TEXT,
            chat_id TEXT,
            language TEXT,
            status TEXT,
            data_formattata TEXT
        )""")
    # import del vecchio backup.csv solo se il DB è vuoto
    if conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0:
        legacy = ROOT / "backup.csv"
        if legacy.exists():
            with legacy.open(encoding="utf-8", newline="") as f:
                rows = [
                    (r.get("name"), r.get("message_user"), r.get("chat_id"),
                     r.get("language"), r.get("status"), r.get("data_formattata"))
                    for r in csv.DictReader(f)
                ]
            conn.executemany(
                "INSERT INTO messages (name, message_user, chat_id, language, status, data_formattata)"
                " VALUES (?,?,?,?,?,?)", rows)


def _m2(conn: sqlite3.Connection) -> None:
    """Colonne ts/platform indicizzate + tabelle users, chat_status, meta."""
    cols = _columns(conn, "messages")
    if "ts" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN ts TEXT")
    if "platform" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN platform TEXT")

    rows = conn.execute(
        "SELECT id, data_formattata, message_user FROM messages WHERE ts IS NULL OR platform IS NULL"
    ).fetchall()
    conn.executemany(
        "UPDATE messages SET ts = ?, platform = ? WHERE id = ?",
        [(_parse_legacy_date(r[1]), _platform_key(r[2]), r[0]) for r in rows],
    )

    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id);
        CREATE INDEX IF NOT EXISTS idx_messages_ts   ON messages(ts);
        CREATE INDEX IF NOT EXISTS idx_messages_name ON messages(name);

        CREATE TABLE IF NOT EXISTS users (
            chat_id    TEXT PRIMARY KEY,
            lang       TEXT,
            blocked    INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS chat_status (
            chat_id    TEXT PRIMARY KEY,
            checked_at TEXT,
            status     TEXT
        );
        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
    """)

    # import dei vecchi file di stato, se presenti
    status_csv = ROOT / "status_chatid.csv"
    if status_csv.exists():
        with status_csv.open(encoding="utf-8", newline="") as f:
            conn.executemany(
                "INSERT OR IGNORE INTO chat_status (chat_id, checked_at, status) VALUES (?,?,?)",
                [(r["chat_id"], r["checked_at"], r["status"]) for r in csv.DictReader(f) if r.get("chat_id")],
            )
    banned = ROOT / "user_ban_bot.txt"
    if banned.exists():
        ids = {line.strip() for line in banned.read_text().splitlines() if line.strip()}
        conn.executemany(
            "INSERT INTO users (chat_id, blocked, updated_at) VALUES (?, 1, datetime('now'))"
            " ON CONFLICT(chat_id) DO UPDATE SET blocked = 1",
            [(i,) for i in ids],
        )
    rotation = ROOT / "rotation_state.json"
    if rotation.exists():
        import orjson
        try:
            idx = orjson.loads(rotation.read_bytes()).get("index", 0)
            conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('rotation_index', ?)", (str(idx),))
        except ValueError:
            pass


def _m3(conn: sqlite3.Connection) -> None:
    """Cache dei file già inviati: stesso link → reinvio istantaneo con il file_id di Telegram."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS media_cache (
            url        TEXT PRIMARY KEY,
            items      TEXT NOT NULL,      -- JSON [{"t": "video|photo|animation|document", "id": file_id}]
            caption    TEXT,
            platform   TEXT,
            hits       INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_media_cache_created ON media_cache(created_at);
    """)


def _m4(conn: sqlite3.Connection) -> None:
    """Foto profilo nel DB come data URI base64 (niente più file .jpg in cache/)."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS avatars (
            chat_id    TEXT PRIMARY KEY,
            data       TEXT,               -- data:image/jpeg;base64,…  (NULL = non trovata → immagine di default)
            source     TEXT,               -- tme | bot | file
            updated_at TEXT,               -- ultima immagine valida
            checked_at TEXT NOT NULL       -- ultimo tentativo
        );
    """)


def _m5(conn: sqlite3.Connection) -> None:
    """Limite di utilizzo per utente + sblocco con donazione."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
    if "user_id" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN user_id TEXT")
    # storico: nelle chat private l'utente coincide con la chat
    conn.execute("UPDATE messages SET user_id = chat_id WHERE user_id IS NULL AND chat_id NOT LIKE '-%' AND chat_id != ''")
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_messages_user_ts ON messages(user_id, ts);
        CREATE TABLE IF NOT EXISTS supporters (
            user_id    TEXT PRIMARY KEY,
            until      TEXT NOT NULL,          -- sblocco valido fino a (YYYY-MM-DD HH:MM:SS)
            donations  INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS donation_claims (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     TEXT NOT NULL,
            name        TEXT,
            lang        TEXT,
            ts          TEXT NOT NULL,
            status      TEXT NOT NULL DEFAULT 'pending',   -- pending | ok | no
            resolved_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_claims_status ON donation_claims(status);
    """)


def _m6(conn: sqlite3.Connection) -> None:
    """Coda dei link risolti da rinviare in chat (scritta dal gestionale, svuotata dal bot)."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS resend_queue (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id    TEXT NOT NULL,
            url        TEXT NOT NULL,
            lang       TEXT,
            request_id INTEGER,
            status     TEXT NOT NULL DEFAULT 'pending',   -- pending | sent | failed
            created_at TEXT NOT NULL,
            sent_at    TEXT,
            UNIQUE(chat_id, url, status)
        );
        CREATE INDEX IF NOT EXISTS idx_resend_status ON resend_queue(status);
    """)


def _m7(conn: sqlite3.Connection) -> None:
    """Amministratori aggiuntivi del gestionale (il proprietario resta quello del .env)."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS admins (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            username     TEXT NOT NULL UNIQUE COLLATE NOCASE,
            pass_hash    TEXT NOT NULL,
            totp_secret  TEXT,
            totp_pending TEXT,
            telegram_id  TEXT,
            created_at   TEXT NOT NULL,
            last_login   TEXT
        );
    """)


def _m8(conn: sqlite3.Connection) -> None:
    """Foto di Threads/Instagram finite in cache come video (link proxy senza estensione): si riscaricano."""
    conn.execute("""DELETE FROM media_cache WHERE platform IN ('threads', 'instagram') AND items LIKE '%"t": "video"%'
                    OR platform IN ('threads', 'instagram') AND items LIKE '%"t":"video"%'""")


def _m9(conn: sqlite3.Connection) -> None:
    """Foto prese col vecchio metodo t.me: spesso sono il logo di Telegram. Si riprendono dalla Bot API."""
    conn.execute("DELETE FROM avatars WHERE source = 'tme'")


def _m11(conn: sqlite3.Connection) -> None:
    """Threads: il JSON del servizio veniva inviato come documento e finiva in cache. Si riscarica."""
    conn.execute("""DELETE FROM media_cache WHERE platform = 'threads' AND items LIKE '%document%'""")


_MIGRATIONS = {1: _m1, 2: _m2, 3: _m3, 4: _m4, 5: _m5, 6: _m6, 7: _m7, 8: _m8, 9: _m9, 10: _m8, 11: _m11}  # 10: ripulisce di nuovo
#   gli album Threads/Instagram salvati come video dalla v2.15.1 (che correggeva solo i singoli media)


def migrate() -> None:
    global _migrated
    if _migrated:
        return
    with _lock:
        if _migrated:
            return
        conn = connect()
        try:
            current = conn.execute("PRAGMA user_version").fetchone()[0]
            for version in range(current + 1, SCHEMA_VERSION + 1):
                with conn:
                    _MIGRATIONS[version](conn)
                    conn.execute(f"PRAGMA user_version = {version}")
        finally:
            conn.close()
        _migrated = True


# ─── Log richieste ──────────────────────────────────────────────────────────

def log_request(name: str, url: str, chat_id, language: str, status: str, user_id=None) -> int:
    now = datetime.now()
    if user_id is None and not str(chat_id).startswith("-"):
        user_id = chat_id
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO messages (name, message_user, chat_id, language, status, data_formattata, ts, platform, user_id)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (name, url, str(chat_id), language, status,
             now.strftime("%d/%m/%y %H:%M"), now.strftime("%Y-%m-%d %H:%M:%S"), _platform_key(url),
             str(user_id) if user_id else None),
        )
        return int(cur.lastrowid)


def set_request_status(request_id: int, status: str) -> None:
    with db() as conn:
        conn.execute("UPDATE messages SET status = ? WHERE id = ?", (status, request_id))


def get_request_url(request_id: int) -> str | None:
    with db() as conn:
        row = conn.execute("SELECT message_user FROM messages WHERE id = ?", (request_id,)).fetchone()
        return row[0] if row else None


# ─── Utenti / lingua ────────────────────────────────────────────────────────

def get_user_lang(chat_id) -> str | None:
    with db() as conn:
        row = conn.execute("SELECT lang FROM users WHERE chat_id = ?", (str(chat_id),)).fetchone()
        return row[0] if row and row[0] else None


def set_user_lang(chat_id, lang: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO users (chat_id, lang, blocked, updated_at) VALUES (?, ?, 0, datetime('now'))"
            " ON CONFLICT(chat_id) DO UPDATE SET lang = excluded.lang, blocked = 0,"
            " updated_at = excluded.updated_at",
            (str(chat_id), lang),
        )


def unblock_all() -> int:
    """Segna di nuovo come attivi tutti gli utenti che risultavano aver bloccato il bot."""
    with db() as conn:
        n = conn.execute("UPDATE users SET blocked = 0, updated_at = datetime('now') WHERE blocked = 1").rowcount
        conn.execute("DELETE FROM chat_status WHERE status = 'blocked'")
        return n


def set_blocked(chat_id, blocked: bool = True) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO users (chat_id, blocked, updated_at) VALUES (?, ?, datetime('now'))"
            " ON CONFLICT(chat_id) DO UPDATE SET blocked = excluded.blocked, updated_at = excluded.updated_at",
            (str(chat_id), int(blocked)),
        )
        conn.execute(
            "INSERT INTO chat_status (chat_id, checked_at, status) VALUES (?, date('now'), ?)"
            " ON CONFLICT(chat_id) DO UPDATE SET checked_at = excluded.checked_at, status = excluded.status",
            (str(chat_id), "inactive" if blocked else "active"),
        )


def news_recipients() -> list[tuple[str, str | None, str]]:
    """(chat_id, lingua scelta o None, lingua di Telegram) delle chat private non bloccate."""
    with db() as conn:
        rows = conn.execute("""
            SELECT m.chat_id, u.lang,
                   (SELECT language FROM messages WHERE chat_id = m.chat_id ORDER BY id DESC LIMIT 1)
            FROM (SELECT DISTINCT chat_id FROM messages
                  WHERE chat_id IS NOT NULL AND chat_id != '' AND chat_id NOT LIKE '-%') m
            LEFT JOIN users u ON u.chat_id = m.chat_id
            WHERE COALESCE(u.blocked, 0) = 0
            ORDER BY m.chat_id
        """).fetchall()
        return [(r[0], r[1] or None, r[2] or "") for r in rows]


def recipient_langs(chat_id) -> tuple[str | None, str]:
    """(lingua scelta | None, lingua di Telegram) di una chat: stesse regole dell'invio a tutti."""
    with db() as conn:
        u = conn.execute("SELECT lang FROM users WHERE chat_id = ?", (str(chat_id),)).fetchone()
        m = conn.execute("SELECT language FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 1",
                         (str(chat_id),)).fetchone()
        return (u[0] if u and u[0] else None), (m[0] if m and m[0] else "")


def private_recipients() -> list[tuple[str, str]]:
    """(chat_id, lingua) di tutte le chat private non bloccate — una sola query."""
    with db() as conn:
        rows = conn.execute("""
            SELECT m.chat_id,
                   COALESCE(u.lang, (SELECT language FROM messages
                                     WHERE chat_id = m.chat_id ORDER BY id DESC LIMIT 1)) AS lang
            FROM (SELECT DISTINCT chat_id FROM messages
                  WHERE chat_id IS NOT NULL AND chat_id != '' AND chat_id NOT LIKE '-%') m
            LEFT JOIN users u ON u.chat_id = m.chat_id
            WHERE COALESCE(u.blocked, 0) = 0
            ORDER BY m.chat_id
        """).fetchall()
        return [(r[0], r[1] or "") for r in rows]


def meta_get(key: str, default: str = "") -> str:
    with db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default


def meta_set(key: str, value: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


# ─── Privacy ────────────────────────────────────────────────────────────────

ANON_LINK = "🔒 link rimosso"
ANON_NAME = "Utente anonimo"


def delete_user_data(chat_id) -> int:
    """
    Diritto all'oblio (/deletedata o gestionale): cancella tutto ciò che identifica la persona
    (nome, ID, link, lingua scelta, foto, donazioni, code) ma lascia le statistiche anonime:
    le righe restano con piattaforma, esito e data, con un ID casuale non collegabile e
    il link sostituito da un segnaposto.
    """
    cid = str(chat_id)
    anon = "anon-" + secrets.token_hex(5)                  # stesso utente anonimo per le sue righe, non risalibile
    with db() as conn:
        n = conn.execute(
            "UPDATE messages SET name = ?, message_user = ?, chat_id = ?, user_id = NULL, language = '' "
            "WHERE chat_id = ? OR user_id = ?", (ANON_NAME, ANON_LINK, anon, cid, cid)).rowcount
        for table in ("users", "chat_status", "avatars"):
            conn.execute(f"DELETE FROM {table} WHERE chat_id = ?", (cid,))
        for table in ("supporters", "donation_claims"):
            conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (cid,))
        conn.execute("DELETE FROM resend_queue WHERE chat_id = ?", (cid,))
        return n


def purge_older_than(days: int) -> int:
    """Cancella le richieste più vecchie del periodo di conservazione."""
    if days <= 0:
        return 0
    with db() as conn:
        return conn.execute("DELETE FROM messages WHERE ts < datetime('now', ?)", (f"-{int(days)} days",)).rowcount


# ─── Cache media (file_id Telegram) ─────────────────────────────────────────

def cache_get(url: str, max_days: int = 30) -> dict | None:
    import orjson
    with db() as conn:
        row = conn.execute("SELECT items, caption, platform FROM media_cache WHERE url = ? AND created_at >= "
                           "datetime('now', ?)", (url, f"-{int(max_days)} days")).fetchone()
        if not row:
            return None
        conn.execute("UPDATE media_cache SET hits = hits + 1 WHERE url = ?", (url,))
        return {"items": orjson.loads(row[0]), "caption": row[1], "platform": row[2]}


def cache_put(url: str, items: list[dict], caption: str | None, platform: str) -> None:
    import orjson
    if not items:
        return
    with db() as conn:
        conn.execute(
            "INSERT INTO media_cache (url, items, caption, platform, hits, created_at) VALUES (?,?,?,?,0,datetime('now'))"
            " ON CONFLICT(url) DO UPDATE SET items=excluded.items, caption=excluded.caption,"
            " platform=excluded.platform, created_at=excluded.created_at",
            (url, orjson.dumps(items).decode(), caption, platform))


def cache_drop(url: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM media_cache WHERE url = ?", (url,))


def cache_purge(max_days: int = 30) -> int:
    with db() as conn:
        return conn.execute("DELETE FROM media_cache WHERE created_at < datetime('now', ?)",
                            (f"-{int(max_days)} days",)).rowcount


# ─── Foto profilo (base64) ──────────────────────────────────────────────────

def avatar_get(chat_id) -> dict | None:
    with db() as conn:
        row = conn.execute("SELECT data, source, updated_at, checked_at FROM avatars WHERE chat_id = ?",
                           (str(chat_id),)).fetchone()
        return dict(zip(("data", "source", "updated_at", "checked_at"), row)) if row else None


def avatar_data(chat_ids) -> dict[str, str]:
    """{chat_id: data URI} per più chat in una sola query (liste del gestionale)."""
    ids = list({str(c) for c in chat_ids if c})
    if not ids:
        return {}
    out: dict[str, str] = {}
    with db() as conn:
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            q = f"SELECT chat_id, data FROM avatars WHERE data IS NOT NULL AND chat_id IN ({','.join('?' * len(part))})"
            out.update(conn.execute(q, part).fetchall())
    return out


def avatar_put(chat_id, data: str | None, source: str | None) -> None:
    """data=None: tentativo fallito → si conserva l'immagine precedente (se c'era)."""
    with db() as conn:
        if data:
            conn.execute(
                "INSERT INTO avatars (chat_id, data, source, updated_at, checked_at)"
                " VALUES (?, ?, ?, datetime('now'), datetime('now'))"
                " ON CONFLICT(chat_id) DO UPDATE SET data = excluded.data, source = excluded.source,"
                " updated_at = excluded.updated_at, checked_at = excluded.checked_at",
                (str(chat_id), data, source))
        else:
            conn.execute(
                "INSERT INTO avatars (chat_id, checked_at) VALUES (?, datetime('now'))"
                " ON CONFLICT(chat_id) DO UPDATE SET checked_at = excluded.checked_at", (str(chat_id),))


def avatar_checked_within(chat_id, days: int) -> bool:
    with db() as conn:
        return conn.execute("SELECT 1 FROM avatars WHERE chat_id = ? AND checked_at > datetime('now', ?)",
                            (str(chat_id), f"-{int(days)} days")).fetchone() is not None


def avatar_targets() -> list[tuple[str, str]]:
    """Tutte le chat del gestionale: (chat_id, nome più recente)."""
    with db() as conn:
        return conn.execute(
            "SELECT chat_id, MAX(name) FROM messages WHERE chat_id != '' AND chat_id NOT IN ('-100','-200')"
            " GROUP BY chat_id").fetchall()


def avatar_missing(limit: int = 30) -> list[str]:
    """Chat senza foto salvata, mai controllate o controllate più di 7 giorni fa (le più attive prima)."""
    with db() as conn:
        rows = conn.execute("""
            SELECT m.chat_id FROM messages m LEFT JOIN avatars a ON a.chat_id = m.chat_id
            LEFT JOIN users u ON u.chat_id = m.chat_id
            WHERE m.chat_id NOT IN ('', '-100', '-200') AND m.chat_id NOT LIKE 'anon-%'
              AND COALESCE(u.blocked, 0) = 0
              AND (a.chat_id IS NULL OR (a.data IS NULL AND a.checked_at < datetime('now', '-7 days')))
            GROUP BY m.chat_id ORDER BY MAX(m.ts) DESC LIMIT ?""", (limit,)).fetchall()
        return [r[0] for r in rows]


def avatar_stats() -> tuple[int, int, int]:
    """(con foto, senza foto, byte occupati)."""
    with db() as conn:
        r = conn.execute("SELECT SUM(data IS NOT NULL), SUM(data IS NULL), COALESCE(SUM(LENGTH(data)), 0)"
                         " FROM avatars").fetchone()
        return int(r[0] or 0), int(r[1] or 0), int(r[2] or 0)


def avatar_purge_orphans() -> int:
    """Foto di chat che non hanno più richieste (retention / oblio)."""
    with db() as conn:
        return conn.execute("DELETE FROM avatars WHERE chat_id NOT IN (SELECT DISTINCT chat_id FROM messages)").rowcount


def chat_for_name(name: str) -> str | None:
    with db() as conn:
        row = conn.execute("SELECT chat_id FROM messages WHERE name = ? COLLATE NOCASE ORDER BY ts DESC LIMIT 1",
                           (name,)).fetchone()
        return row[0] if row else None

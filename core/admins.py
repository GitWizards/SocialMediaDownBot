"""
Amministratori aggiuntivi.

- Il proprietario resta quello del .env (ADMIN_PASSWORD + ADMIN_ID): non si può eliminare.
- Ogni admin aggiunto ha nome utente, password (PBKDF2) e verifica in due passaggi propria,
  da attivare al primo accesso al gestionale.
- Facoltativo: il suo ID Telegram → nel bot non ha limiti, riceve e conferma le donazioni
  e le segnalazioni di link non funzionanti.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from datetime import datetime

from . import db
from .config import ADMIN_ID

_USER_RE = re.compile(r"^[a-zA-Z0-9._-]{3,32}$")
_ITER = 200_000
_cache: dict = {"ts": 0.0, "ids": set()}


def _hash(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITER)
    return f"pbkdf2${_ITER}${salt.hex()}${dk.hex()}"


def _verify(password: str, stored: str) -> bool:
    try:
        _, it, salt, dk = stored.split("$")
        test = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(test.hex(), dk)
    except (ValueError, TypeError):
        return False


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _row(r) -> dict:
    keys = ("id", "username", "telegram_id", "totp_on", "created_at", "last_login")
    return dict(zip(keys, r))


# ─── Gestione ────────────────────────────────────────────────────────────────

def all_admins() -> list[dict]:
    with db.db() as conn:
        rows = conn.execute("SELECT id, username, telegram_id, totp_secret IS NOT NULL AND totp_secret != '',"
                            " created_at, last_login FROM admins ORDER BY username").fetchall()
    return [_row(r) for r in rows]


def create(username: str, password: str, telegram_id: str | None = None) -> dict:
    username = (username or "").strip()
    if not _USER_RE.match(username) or username.lower() in ("admin", "owner", "proprietario"):
        raise ValueError("Nome utente non valido (3-32 caratteri: lettere, numeri, . _ -)")
    if len(password or "") < 8:
        raise ValueError("La password deve avere almeno 8 caratteri")
    tg = str(telegram_id or "").strip() or None
    if tg and not tg.isdigit():
        raise ValueError("L'ID Telegram deve essere un numero")
    with db.db() as conn:
        if conn.execute("SELECT 1 FROM admins WHERE username = ? COLLATE NOCASE", (username,)).fetchone():
            raise ValueError("Esiste già un admin con questo nome")
        cur = conn.execute("INSERT INTO admins (username, pass_hash, telegram_id, created_at) VALUES (?,?,?,?)",
                           (username, _hash(password), tg, _now()))
    _cache["ts"] = 0
    return {"id": int(cur.lastrowid), "username": username}


def delete(admin_id: int) -> None:
    with db.db() as conn:
        conn.execute("DELETE FROM admins WHERE id = ?", (int(admin_id),))
    _cache["ts"] = 0


def reset_2fa(admin_id: int) -> None:
    with db.db() as conn:
        conn.execute("UPDATE admins SET totp_secret = NULL, totp_pending = NULL WHERE id = ?", (int(admin_id),))


def set_password(admin_id: int, password: str) -> None:
    if len(password or "") < 8:
        raise ValueError("La password deve avere almeno 8 caratteri")
    with db.db() as conn:
        conn.execute("UPDATE admins SET pass_hash = ? WHERE id = ?", (_hash(password), int(admin_id)))


def set_telegram(admin_id: int, telegram_id: str | None) -> None:
    tg = str(telegram_id or "").strip() or None
    if tg and not tg.isdigit():
        raise ValueError("L'ID Telegram deve essere un numero")
    with db.db() as conn:
        conn.execute("UPDATE admins SET telegram_id = ? WHERE id = ?", (tg, int(admin_id)))
    _cache["ts"] = 0


# ─── Accesso al gestionale ───────────────────────────────────────────────────

def check_login(username: str, password: str) -> dict | None:
    """Admin aggiuntivo con nome e password corretti, altrimenti None."""
    with db.db() as conn:
        r = conn.execute("SELECT id, username, pass_hash FROM admins WHERE username = ? COLLATE NOCASE",
                         ((username or "").strip(),)).fetchone()
    if not r:
        _hash(password or "")                     # tempo costante anche per nomi inesistenti
        return None
    return {"id": r[0], "username": r[1]} if _verify(password or "", r[2]) else None


def totp_get(admin_id: int) -> tuple[str | None, str | None]:
    """(segreto attivo, segreto in attivazione)."""
    with db.db() as conn:
        r = conn.execute("SELECT totp_secret, totp_pending FROM admins WHERE id = ?", (int(admin_id),)).fetchone()
    return (r[0] or None, r[1] or None) if r else (None, None)


def totp_start(admin_id: int) -> str:
    secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
    with db.db() as conn:
        conn.execute("UPDATE admins SET totp_pending = ? WHERE id = ?", (secret, int(admin_id)))
    return secret


def totp_confirm(admin_id: int) -> None:
    with db.db() as conn:
        conn.execute("UPDATE admins SET totp_secret = totp_pending, totp_pending = NULL WHERE id = ?", (int(admin_id),))


def touch(admin_id: int) -> None:
    with db.db() as conn:
        conn.execute("UPDATE admins SET last_login = ? WHERE id = ?", (_now(), int(admin_id)))


# ─── Admin su Telegram ───────────────────────────────────────────────────────

def telegram_ids() -> set[int]:
    """ID Telegram di tutti gli admin (proprietario compreso); cache 30 s."""
    if time.monotonic() - _cache["ts"] > 30:
        try:
            with db.db() as conn:
                rows = conn.execute("SELECT telegram_id FROM admins WHERE telegram_id IS NOT NULL").fetchall()
            ids = {int(r[0]) for r in rows if str(r[0]).isdigit()}
        except Exception:  # noqa: BLE001 — tabella non ancora creata
            ids = set()
        if ADMIN_ID:
            ids.add(int(ADMIN_ID))
        _cache.update(ts=time.monotonic(), ids=ids)
    return set(_cache["ids"])


def is_telegram_admin(user_id) -> bool:
    try:
        return int(user_id) in telegram_ids()
    except (TypeError, ValueError):
        return False

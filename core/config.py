"""
Configurazione centralizzata.

Ordine di priorità per ogni valore:
  1. variabile d'ambiente
  2. file .env nella root del progetto
  3. vecchio config.py (retro-compatibilità: TOKEN, administrator_id, ...)
  4. default
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

try:  # .env opzionale
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:  # pragma: no cover
    pass

try:  # config.py legacy opzionale
    import config as _legacy  # type: ignore
except ImportError:
    _legacy = None


def _get(name: str, legacy_name: str | None = None, default: str = "") -> str:
    value = os.environ.get(name)
    if value:
        return value
    if _legacy is not None:
        legacy = getattr(_legacy, legacy_name or name, None)
        if legacy not in (None, ""):
            return str(legacy)
    return default


# ── Telegram ────────────────────────────────────────────────────────────────
TOKEN: str = _get("BOT_TOKEN", "TOKEN")
ADMIN_ID: int = int(_get("ADMIN_ID", "administrator_id", "0") or 0)
# chat d'appoggio per caricare i file dei messaggi inline (canale privato con il bot admin); default ADMIN_ID
STORAGE_CHAT_ID: int = int(_get("STORAGE_CHAT_ID", "storage_chat_id", "0") or 0) or ADMIN_ID

# ── Link esterni ────────────────────────────────────────────────────────────
DONATE_URL: str = _get("DONATE_URL", default="https://paypal.me/fast0n")
REPORT_FORM_URL: str = _get("REPORT_FORM_URL", default="")
BOT_LINK: str = _get("BOT_LINK", default="https://t.me/SocialMediaDownBot")

# URL pubblico del sito (serve per i file in temp_folder serviti al bot/sito)
PUBLIC_BASE_URL: str = _get("PUBLIC_BASE_URL", default="http://localhost:3636").rstrip("/")

# ── Titolare (pagine privacy e termini) ─────────────────────────────────────
OWNER_NAME: str = _get("OWNER_NAME", default="Massimiliano Montaleone")
OWNER_ADDRESS: str = _get("OWNER_ADDRESS", default="")
OWNER_EMAIL: str = _get("OWNER_EMAIL", default="massimilianomontaleone@gmail.com")
RETENTION_DAYS: int = int(_get("RETENTION_DAYS", default="730"))   # 0 = conserva per sempre

# ── Accesso al gestionale ───────────────────────────────────────────────────
# Default: codice OTP via email (serve SMTP). 2FA TOTP attivabile da /admin/sistema.
# Senza SMTP si entra con ADMIN_PASSWORD.
ADMIN_EMAIL: str = _get("ADMIN_EMAIL", default=OWNER_EMAIL)
SMTP_HOST: str = _get("SMTP_HOST")
SMTP_PORT: int = int(_get("SMTP_PORT", default="587"))
SMTP_USER: str = _get("SMTP_USER")
SMTP_PASSWORD: str = _get("SMTP_PASSWORD")
SMTP_FROM: str = _get("SMTP_FROM", default=SMTP_USER)
SMTP_SSL: bool = _get("SMTP_SSL", default="0") in ("1", "true", "yes")

# ── Web ─────────────────────────────────────────────────────────────────────
ADMIN_PASSWORD: str = _get("ADMIN_PASSWORD")
INTERNAL_API_KEY: str = _get("INTERNAL_API_KEY")
WEB_HOST: str = _get("WEB_HOST", default="0.0.0.0")
WEB_PORT: int = int(_get("WEB_PORT", "PORT", "3636"))
SSL_CERT: str = _get("SSL_CERT", default=str(ROOT / "cert" / "fullchain.pem"))
SSL_KEY: str = _get("SSL_KEY", default=str(ROOT / "cert" / "privkey.pem"))


def _secret_key() -> str:
    """SECRET_KEY da env, altrimenti generata una volta e salvata in .secret_key."""
    value = _get("SECRET_KEY")
    if value:
        return value
    path = ROOT / ".secret_key"
    try:
        if path.exists():
            return path.read_text().strip()
        value = secrets.token_hex(32)
        path.write_text(value)
        path.chmod(0o600)
        return value
    except OSError:
        return secrets.token_hex(32)


SECRET_KEY: str = _secret_key()

# ── Percorsi ────────────────────────────────────────────────────────────────
DB_PATH = Path(_get("DB_PATH", default=str(ROOT / "database.db")))
CACHE_DIR = ROOT / "cache"          # foto profilo utenti
TEMP_DIR = ROOT / "temp_folder"     # video rielaborati (ffmpeg)
LOCALES_DIR = ROOT / "locales"

# ── Varie ───────────────────────────────────────────────────────────────────
TIMEZONE: str = _get("TIMEZONE", default="Europe/Rome")
DEFAULT_LANG: str = _get("DEFAULT_LANG", default="en")
HTTP_TIMEOUT: int = int(_get("HTTP_TIMEOUT", default="15"))
MAX_UPLOAD_MB: int = int(_get("MAX_UPLOAD_MB", default="50"))  # limite Bot API
# Video oltre il limite: se durano al massimo SHRINK_MAX_MINUTES vengono compressi,
# altrimenti si manda un'anteprima con il link (valido SHARE_HOURS ore)
SHRINK_MAX_MINUTES: int = int(_get("SHRINK_MAX_MINUTES", default="10"))
SHARE_HOURS: int = int(_get("SHARE_HOURS", default="24"))
MAX_DOWNLOAD_MB: int = int(_get("MAX_DOWNLOAD_MB", default="1024"))   # oltre: solo link all'originale
MAX_PARALLEL_PER_USER: int = int(_get("MAX_PARALLEL_PER_USER", default="3"))  # anti-spam

for _d in (CACHE_DIR, TEMP_DIR):
    _d.mkdir(exist_ok=True)

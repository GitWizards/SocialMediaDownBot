"""
Foto profilo nel database come data URI base64 (il browser le mostra direttamente).

La foto arriva direttamente da Telegram (Bot API) quando la persona scarica qualcosa.
Immagini ridotte a 96 px JPEG (~2-4 KB). Se non si trova nulla → immagine di default
(SVG con le iniziali, generata al volo). Un aggiornamento fallito non cancella mai la foto
già salvata.
"""
from __future__ import annotations

import base64
import hashlib
import html
import io
import logging
import re

from . import db
from .config import CACHE_DIR

log = logging.getLogger("avatars")

SIZE = 96
QUALITY = 72
RAW_MAX = 60 * 1024                      # senza Pillow: si salva l'originale solo se piccolo

try:
    from PIL import Image
except ImportError:                       # Pillow facoltativo
    Image = None


# ─── Codifica ────────────────────────────────────────────────────────────────

def encode(raw: bytes) -> str | None:
    """Byte immagine → data URI JPEG 96 px. None se non è un'immagine valida."""
    if not raw:
        return None
    if Image is None:
        if len(raw) > RAW_MAX:
            return None
        mime = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/webp" if raw[8:12] == b"WEBP" else "image/jpeg"
        return f"data:{mime};base64,{base64.b64encode(raw).decode()}"
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        im = im.convert("RGB")
        w, h = im.size
        side = min(w, h)                                  # ritaglio quadrato centrato
        im = im.crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2))
        im = im.resize((SIZE, SIZE), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=QUALITY, optimize=True, progressive=True)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception as exc:  # noqa: BLE001
        log.debug("Immagine non valida: %s", exc)
        return None


def default(name: str | None) -> str:
    """Immagine di default: iniziali su sfumatura con tinta stabile per nome (~400 byte)."""
    label = re.sub(r"\s*\(.*\)$", "", name or "").lstrip("@").strip() or "?"
    initials = html.escape(label[:2].upper())
    hue = int(hashlib.md5(label.lower().encode()).hexdigest()[:4], 16) % 360
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><defs><linearGradient id="g" x1="0" y1="0" '
           f'x2="1" y2="1"><stop offset="0" stop-color="hsl({hue},70%,58%)"/><stop offset="1" '
           f'stop-color="hsl({(hue + 40) % 360},75%,45%)"/></linearGradient></defs><rect width="96" height="96" '
           f'fill="url(#g)"/><text x="48" y="50" dy=".35em" text-anchor="middle" font-family="system-ui,sans-serif" '
           f'font-size="38" font-weight="700" fill="#fff">{initials}</text></svg>')
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


# ─── API del modulo ──────────────────────────────────────────────────────────

def save(chat_id, raw: bytes | None) -> str:
    """
    Salva la foto scaricata da Telegram. Risultato: 'updated' (nuova foto), 'kept' (non arrivata,
    resta la vecchia), 'none' (nessuna foto → immagine di default).
    """
    data = encode(raw or b"")
    old = db.avatar_get(chat_id)
    db.avatar_put(chat_id, data, "telegram" if data else None)
    if data:
        return "updated"
    return "kept" if old and old.get("data") else "none"


def url(chat_id, name: str | None = None, cache: dict | None = None) -> str:
    """data URI da usare in <img src>: foto salvata o immagine di default."""
    if cache is not None:
        data = cache.get(str(chat_id))
    else:
        row = db.avatar_get(chat_id) if chat_id else None
        data = row.get("data") if row else None
    return data or default(name)


def import_legacy() -> int:
    """Porta nel DB le vecchie cache/<username>.jpg e le elimina dal disco."""
    n = 0
    for f in list(CACHE_DIR.glob("*.jpg")):
        try:
            cid = db.chat_for_name(f.stem)
            data = encode(f.read_bytes())
            if cid and data and not (db.avatar_get(cid) or {}).get("data"):
                db.avatar_put(cid, data, "file")
                n += 1
            f.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("Avatar %s non importato: %s", f.name, exc)
    if n:
        log.info("Foto profilo: %d immagini importate nel database", n)
    return n

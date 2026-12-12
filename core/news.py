"""
News e pubblicità: testi, impostazioni e registro invii (condivisi da bot e gestionale).

- Annuncio aggiornamento: inviato MANUALMENTE dal gestionale → "Il bot si è aggiornato alla versione X".
- Pubblicità settimanale: inviata dal bot (job delle 08:00) nel giorno scelto nel gestionale.
"""
from __future__ import annotations

import orjson

from . import db
from .config import BOT_LINK, DONATE_URL, PUBLIC_BASE_URL, REPORT_FORM_URL
from .i18n import languages, supported, t

DAYS = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
PROMO_DEFAULT = {"enabled": True, "weekday": 0, "mode": "all", "site_button": True}
LOG_MAX = 30


# ─── Lingua ──────────────────────────────────────────────────────────────────

FALLBACK = "en"


def resolve(chosen: str | None, telegram: str | None) -> tuple[str, bool]:
    """
    (lingua, mostra_selettore). Lingua scelta dall'utente → quella, senza selettore.
    Mai scelta → lingua di Telegram se supportata, altrimenti inglese; in entrambi i casi
    si aggiunge il selettore così l'utente la configura.
    """
    if chosen and supported(chosen):
        return chosen, False
    base = (telegram or "").lower().replace("_", "-").split("-")[0]
    return (base if supported(base) else FALLBACK), True


def hint_lang(chosen: str | None, telegram: str | None) -> str | None:
    """
    Lingua scelta diversa da quella di Telegram (es. Telegram IT, scelta AR): il messaggio resta
    nella lingua scelta e sotto si aggiunge, nella lingua di Telegram, come cambiarla con /language.
    """
    if not (chosen and supported(chosen)):
        return None
    base = (telegram or "").lower().replace("_", "-").split("-")[0]
    if not base or base == chosen:
        return None
    hint = base if supported(base) else FALLBACK
    return hint if hint != chosen else None


def _with_hint(text: str, hint: str | None) -> str:
    return f"{text}\n\n<i>{t(hint, 'bot.lang_hint')}</i>" if hint else text


def picker_rows(kind: str) -> list[list[tuple[str, str]]]:
    """Bandiere per scegliere la lingua; kind = 'u:<versione>' (annuncio) o 'p' (pubblicità)."""
    btns = [(f"{flag} {code.upper()}", f"cb:nl|{code}|{kind}") for code, _, flag in languages()]
    return [btns[i:i + 4] for i in range(0, len(btns), 4)]


# ─── Testi ───────────────────────────────────────────────────────────────────

Buttons = list[list[tuple[str, str]]]          # [[(etichetta, url | "cb:<callback>"), …], …]


def update_message(lang: str, version: str, site_button: bool = True, picker: bool = False,
                   hint: str | None = None) -> tuple[str, Buttons]:
    text = _with_hint(t(lang, "bot.news_update", version=version), hint)
    rows = [[(t(lang, "bot.btn_site"), PUBLIC_BASE_URL)]] if site_button and PUBLIC_BASE_URL else []
    if picker:
        rows += picker_rows(f"u:{version}")
    return text, rows


def promo_message(lang: str, site_button: bool = True, picker: bool = False,
                  hint: str | None = None) -> tuple[str, Buttons]:
    rows: Buttons = []
    if site_button and PUBLIC_BASE_URL:
        rows.append([(t(lang, "bot.btn_site"), PUBLIC_BASE_URL)])
    rows += [[(t(lang, "bot.btn_donate"), DONATE_URL)], [(t(lang, "bot.btn_feedback"), REPORT_FORM_URL)]]
    if picker:
        rows += picker_rows("p")
    return _with_hint(t(lang, "bot.promo", link=BOT_LINK), hint), rows


def _btn(label: str, target: str) -> dict:
    return {"text": label, "callback_data": target[3:]} if target.startswith("cb:") else {"text": label, "url": target}


def api_markup(rows: Buttons) -> str | None:
    """Tastiera per la Bot API HTTP (gestionale)."""
    if not rows:
        return None
    return orjson.dumps({"inline_keyboard": [[_btn(a, u) for a, u in r] for r in rows]}).decode()


def ptb_markup(rows: Buttons):
    """Tastiera python-telegram-bot (bot)."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    if not rows:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(a, callback_data=u[3:]) if u.startswith("cb:")
                                  else InlineKeyboardButton(a, url=u) for a, u in r] for r in rows])


# ─── Impostazioni pubblicità ─────────────────────────────────────────────────

def promo_settings() -> dict:
    try:
        saved = orjson.loads(db.meta_get("promo_settings", "") or "{}")
    except orjson.JSONDecodeError:
        saved = {}
    return {**PROMO_DEFAULT, **{k: v for k, v in saved.items() if k in PROMO_DEFAULT}}


def save_promo_settings(data: dict) -> dict:
    cfg = promo_settings()
    if "enabled" in data:
        cfg["enabled"] = bool(data["enabled"])
    if "site_button" in data:
        cfg["site_button"] = bool(data["site_button"])
    if str(data.get("weekday", "")).isdigit():
        cfg["weekday"] = int(data["weekday"]) % 7
    if data.get("mode") in ("all", "rotation"):
        cfg["mode"] = data["mode"]
    db.meta_set("promo_settings", orjson.dumps(cfg).decode())
    return cfg


# ─── Registro invii ──────────────────────────────────────────────────────────

def history() -> list[dict]:
    try:
        return orjson.loads(db.meta_get("news_log", "") or "[]")
    except orjson.JSONDecodeError:
        return []


def log_send(kind: str, title: str, sent: int, total: int, blocked: int = 0, failed: int = 0,
             cancelled: bool = False) -> None:
    from datetime import datetime
    items = history()
    items.insert(0, {"ts": datetime.now().strftime("%Y-%m-%d %H:%M"), "kind": kind, "title": title,
                     "sent": sent, "total": total, "blocked": blocked, "failed": failed, "cancelled": cancelled})
    db.meta_set("news_log", orjson.dumps(items[:LOG_MAX]).decode())


def version_sent(version: str) -> dict | None:
    return next((h for h in history() if h["kind"] == "update" and h["title"] == version and h["sent"]), None)

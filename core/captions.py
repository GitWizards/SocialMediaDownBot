"""
Formattazione caption per Telegram in HTML.

Prima si usava Markdown v1: basta un '_' o un '*' nella caption originale per far
fallire l'invio ("can't parse entities") e mostrare all'utente un falso errore.
Con HTML + escape il problema sparisce.
"""
from __future__ import annotations

import html
import re

from .platforms import Platform

CAPTION_LIMIT = 1024          # limite Telegram per le caption dei media
TEXT_LIMIT = 4096             # limite Telegram per i messaggi di testo

_TRAILING_TAGS = re.compile(r"(?:\s*#[\wÀ-￿]+)+\s*$")
_ALL_TAGS = re.compile(r"\s*#\S+")
_MENTION = re.compile(r"(?<![\w/])@([A-Za-z0-9_.]{1,30}[A-Za-z0-9_])")


def _clean(text: str, platform: Platform | None) -> str:
    text = (text or "").strip()
    text = _TRAILING_TAGS.sub("", text)
    if platform and platform.strip_all_hashtags:
        text = _ALL_TAGS.sub("", text)
    if not (platform and platform.keep_hash_symbol):
        text = text.replace("#", "")
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def format_caption(
    caption: str | None,
    platform: Platform | None,
    original_url: str = "",
    header: str = "",
    more_label: str = "more",
    limit: int = CAPTION_LIMIT,
) -> str:
    """
    Restituisce la caption in HTML pronta per Telegram.
    - header: HTML già sicuro (es. "Inviato da @utente")
    - la lunghezza visibile resta entro `limit`
    """
    text = _clean(caption or "", platform)

    reserve = len(header) + 2 if header else 0
    more = f"… {more_label}"
    budget = limit - reserve - len(more) - 2
    truncated = len(text) > budget
    if truncated:
        text = text[:max(budget, 0)].rstrip()

    body = html.escape(text, quote=False)
    if platform:
        base = platform.mention_base
        body = _MENTION.sub(lambda m: f'<a href="{base}{m.group(1)}">@{m.group(1)}</a>', body)

    if truncated:
        link = html.escape(original_url, quote=True)
        body += f'… <a href="{link}">{html.escape(more_label)}</a>' if original_url else "…"

    if header:
        return f"{header}\n\n{body}" if body else header
    return body


def plain(caption: str | None, platform: Platform | None, limit: int = 200) -> str:
    """Versione testuale breve (titoli inline query, sito)."""
    text = _clean(caption or "", platform)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"

"""
X / Twitter — api.fxtwitter.com, poi api.vxtwitter.com, poi yt-dlp (solo video).

v2.16: l'ID si legge dal link in qualunque forma (…/status/123/video/1, …/photo/1, i/status/123,
mobile, twitter.com) invece di passare l'intero percorso al servizio, che con /video/1 o /photo/1
rispondeva "non trovato".
"""
from __future__ import annotations

import re

from core.http import session

from ._ytdlp import fetch as ytdlp_fetch
from .base import Result, TEXT, error, from_links, log, reason_of

_ID_RE = re.compile(r"/status(?:es)?/(\d{5,})")
_HEADERS = {"Referer": "https://platform.twitter.com/", "User-Agent": "Mozilla/5.0 (compatible; SMDBot/2)"}


def _fx(tweet_id: str) -> Result | None:
    """None = servizio non raggiungibile/risposta strana → si prova il successivo."""
    r = session().get(f"https://api.fxtwitter.com/i/status/{tweet_id}", headers=_HEADERS, timeout=15)
    if r.status_code == 404:
        return error("unavailable")
    if r.status_code == 401:
        return error("private")
    if r.status_code != 200:
        return None
    tweet = r.json().get("tweet") or {}
    caption = tweet.get("text", "")
    media = tweet.get("media") or {}
    items = media.get("all") or (media.get("videos") or []) + (media.get("photos") or [])
    links = [i.get("url") for i in items if isinstance(i, dict) and i.get("url")]
    if not links:                                            # media solo nel post citato
        quoted = (tweet.get("quote") or {}).get("media") or {}
        q = quoted.get("all") or (quoted.get("videos") or []) + (quoted.get("photos") or [])
        links = [i.get("url") for i in q if isinstance(i, dict) and i.get("url")]
    if not links:
        return Result(None, caption, TEXT) if caption else None
    return from_links(links, caption)


def _vx(tweet_id: str) -> Result | None:
    r = session().get(f"https://api.vxtwitter.com/Twitter/status/{tweet_id}", headers=_HEADERS, timeout=15)
    if r.status_code != 200:
        return None
    data = r.json()
    links = [m.get("url") for m in data.get("media_extended") or [] if isinstance(m, dict) and m.get("url")]
    links = links or [u for u in data.get("mediaURLs") or [] if u]
    caption = data.get("text", "")
    if not links:
        return Result(None, caption, TEXT) if caption else None
    return from_links(links, caption)


class TweetDownloader:

    def get_url(self, url: str) -> Result:
        m = _ID_RE.search(url)
        if not m:
            return error("nopost")                          # profilo, ricerca, lista…
        tweet_id = m.group(1)
        text_only = None
        for name, source in (("fxtwitter", _fx), ("vxtwitter", _vx)):
            try:
                res = source(tweet_id)
            except Exception as exc:  # noqa: BLE001
                log.info("X/%s: %s", name, exc)
                continue
            if res is None:
                continue
            if res.kind == TEXT:                             # solo testo: magari l'altro servizio vede i media
                text_only = text_only or res
                continue
            if res.ok or reason_of(res):
                return res
        alt = ytdlp_fetch(f"https://x.com/i/status/{tweet_id}", "X")
        if alt.ok:
            return alt
        return text_only or (alt if reason_of(alt) else error())

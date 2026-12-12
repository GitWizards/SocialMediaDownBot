"""
YouTube Shorts — yt-dlp.

v2.16:
- prima il formato progressivo (un solo link audio+video, niente download sul server);
- se YouTube non lo offre più ("Requested format is not available") si scarica e si uniscono
  video e audio sul server;
- video rimossi, privati o di account chiusi non sono guasti: l'utente riceve la spiegazione
  e non finiscono nel registro errori.
"""
from __future__ import annotations

import yt_dlp

from ._ytdlp import _Silent, fetch as ytdlp_fetch
from .base import Result, URL, classify, error, log

OPTS = {
    "format": "b[ext=mp4][vcodec!=none][acodec!=none]/b[vcodec!=none][acodec!=none]",
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "skip_download": True,
    "color": "never",
    "socket_timeout": 20,
    "logger": _Silent(),
}


class ShortsDownloader:

    def get_url(self, url: str) -> Result:
        try:
            with yt_dlp.YoutubeDL(OPTS) as ydl:
                info = ydl.extract_info(url, download=False)
            media = info.get("url") or next(
                (f.get("url") for f in info.get("requested_formats") or [] if f.get("vcodec") != "none"), None)
            if media:
                return Result(media, info.get("title", ""), URL)
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            reason = classify(text)
            if reason:
                return error(reason)
            if "format is not available" not in text.lower():
                log.warning("YouTube: %s", text.splitlines()[0][:300], exc_info=True)
                return error()
        return ytdlp_fetch(url, "YouTube")                    # nessun formato progressivo: unione sul server

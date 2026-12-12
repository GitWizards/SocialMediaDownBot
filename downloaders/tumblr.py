"""Tumblr — parsing di ___INITIAL_STATE___ (una sola richiesta, prima erano due)."""
from __future__ import annotations

import json

from bs4 import BeautifulSoup

from core.http import session

from .base import Result, TEXT, error, from_links, log

_FIX = (("pnj", "png"), ("gifv", "gif"))


def _fix(url: str) -> str:
    for a, b in _FIX:
        url = url.replace(a, b)
    return url


class TumblrDownloader:

    def get_url(self, url: str) -> Result:
        try:
            r = session().get(url)
            soup = BeautifulSoup(r.text, "html.parser")
            script = soup.find("script", {"id": "___INITIAL_STATE___"})
            if not script or not script.string:
                return error()
            data = json.loads(script.string)
            blocks = data["PeeprRoute"]["initialTimeline"]["objects"][0]["content"]

            links, texts = [], []
            for b in blocks:
                kind = b.get("type", "")
                if kind == "image" and b.get("media"):
                    links.append(_fix(b["media"][0]["url"]))
                elif kind == "video":
                    src = b.get("url") or (b.get("media") or {}).get("url")
                    if src:
                        links.append(src)
                elif kind == "text" and b.get("text"):
                    texts.append(b["text"])

            title = soup.title.string.split("–")[0].strip() if soup.title and soup.title.string else ""
            caption = "\n".join(texts) or title
            if not links:
                return Result(None, caption, TEXT) if caption else error()
            return from_links(links, caption)
        except Exception as exc:  # noqa: BLE001
            log.warning("Tumblr: %s", exc, exc_info=True)
            return error()

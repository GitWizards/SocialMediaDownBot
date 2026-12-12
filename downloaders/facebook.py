"""Facebook — estrazione del link SD dalla pagina pubblica del reel/video."""
from __future__ import annotations

import html
import json
import re

from core.http import session

from ._ytdlp import fetch as ytdlp_fetch
from .base import Result, URL, error, from_links, log, reason_of

_SD_RE = re.compile(r'browser_native_(?:hd|sd)_url":"([^"]+)"')
_SD_ONLY_RE = re.compile(r'browser_native_sd_url":"([^"]+)"')
_PRELOAD_RE = re.compile(r'<link\s+rel="preload"\s+as="image"\s+href="(https://scontent[^"]+)"')
_DESC_RE = re.compile(r'<meta\s+name=["\']description["\']\s+content=["\'](.*?)["\']', re.I | re.S)

HEADERS = {
    "sec-fetch-user": "?1",
    "sec-ch-ua-mobile": "?0",
    "sec-fetch-site": "none",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "cache-control": "max-age=0",
    "upgrade-insecure-requests": "1",
    "accept-language": "en-GB,en;q=0.9",
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
}


def _unescape_json(s: str) -> str:
    return json.loads(f'"{s}"')


_OG_VIDEO_RE = re.compile(r'<meta\s+property=["\']og:video(?::(?:secure_)?url)?["\']\s+content=["\'](.*?)["\']', re.I)
_OG_IMAGE_RE = re.compile(r'<meta\s+property=["\']og:image["\']\s+content=["\'](.*?)["\']', re.I)
_PHOTO_RE = re.compile(r'"(?:photo_image|viewer_image|image)":\{"uri":"(https:[^"]+?)"(?:,"width":(\d+))?')
_LOGIN_HINTS = ('id="login_form"', "You must log in", "log in to continue", "/login/?next=", "login.php?next=")


def _photos(content: str) -> list[str]:
    """Foto di un post pubblico: le più grandi tra quelle incorporate nella pagina (max 10)."""
    best: dict[str, tuple[int, str]] = {}
    for raw, width in _PHOTO_RE.findall(content):
        try:
            link = _unescape_json(raw)
        except ValueError:
            continue
        if "scontent" not in link or "/emoji" in link or "static.xx" in link or "s60x60" in link or "p50x50" in link:
            continue
        key = link.split("?")[0].rsplit("/", 1)[-1]
        w = int(width or 0)
        if w >= 400 and (key not in best or w > best[key][0]):
            best[key] = (w, link)
    return [v[1] for v in best.values()][:10]


class FacebookDownloader:

    def get_url(self, url: str) -> Result:
        try:
            if "/stories/" in url:
                return error("story")                        # visibili solo dopo l'accesso
            r = session().get(url, headers=HEADERS, timeout=20)
            if r.status_code in (404, 410):
                return error("unavailable")
            r.raise_for_status()
            content = r.text

            d = _DESC_RE.search(content)
            caption = ""
            if d:
                caption = html.unescape(" ".join(d.group(1).split(". ")[:-1]))

            # 1) video: SD, compatibile con il limite di 20 MB per i link inviati a Telegram
            m = _SD_ONLY_RE.search(content) or _SD_RE.search(content)
            media = _unescape_json(m.group(1)) if m else None
            if not media:
                v = _OG_VIDEO_RE.search(content)
                media = html.unescape(v.group(1)) if v else None
            if media:
                return Result(media, caption, URL)

            # 2) video non in pagina → yt-dlp (reel e video condivisi con /share/v/, /watch…)
            is_video = any(x in r.url or x in url for x in ("/reel", "/videos/", "/watch", "/share/v/", "/share/r/", "fb.watch"))
            if is_video:
                alt = ytdlp_fetch(url, "Facebook")
                if alt.ok or reason_of(alt):
                    return alt

            # 3) foto del post (share/p, permalink dei gruppi, photo.php…)
            photos = _photos(content)
            if photos:
                return from_links(photos, caption)
            p = _PRELOAD_RE.search(content) or _OG_IMAGE_RE.search(content)
            if p and "scontent" in p.group(1):
                return Result(html.unescape(p.group(1)), caption, URL)

            if not is_video:                                 # ultimo tentativo anche per i post
                alt = ytdlp_fetch(url, "Facebook")
                if alt.ok or reason_of(alt):
                    return alt
            if any(h in content for h in _LOGIN_HINTS) or "/login" in r.url:
                return error("private")                      # gruppi privati, post per soli amici…
            return error()
        except Exception as exc:  # noqa: BLE001
            log.warning("Facebook: %s", exc, exc_info=True)
            return error()

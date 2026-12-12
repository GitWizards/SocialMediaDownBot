"""
Pinterest — senza API e senza chiavi.

v2.7: estrazione diretta dalla pagina pubblica del pin (approccio di
MSC72m/media_downloader, esteso ai video):
  1. video .mp4 presenti nella pagina (v1.pinimg.com/videos/…, qualità più alta)
  2. immagini: originals → og:image → pinterest:image → JSON-LD → oEmbed → regex pinimg
  3. fallback finale: pinterestdownloader.io (come prima)
Una sola richiesta alla pagina nella maggior parte dei casi.
"""
from __future__ import annotations

import html
import re

import orjson

from core.http import session

from .base import Result, URL, error, log

SERVICE = "https://pinterestdownloader.io/frontendService/DownloaderService"
OEMBED = "https://www.pinterest.com/oembed/"

_CURRENT_RE = re.compile(r'"current_url":"(.*?)"')
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.I | re.S)
_PIN_ID_RE = re.compile(r"/pin/(?:[^/]*--)?(\d+)")
_VIDEO_RE = re.compile(r'https://v\d*\.pinimg\.com/videos/[^"\'\\\s]+?\.mp4')
_IMG_RE = re.compile(r'https://i\.pinimg\.com/[^"\'\\\s]+?\.(?:jpg|jpeg|png|webp|gif)')
_META_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](og:image|pinterest:image|og:image:secure_url)["\'][^>]*'
    r'content=["\']([^"\']+)["\']|<meta[^>]+content=["\']([^"\']+)["\'][^>]*'
    r'(?:property|name)=["\'](og:image|pinterest:image|og:image:secure_url)["\']', re.I)
_LDJSON_RE = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.I | re.S)
_DESC_RE = re.compile(r'<meta[^>]+(?:property|name)=["\']og:description["\'][^>]*content=["\']([^"\']*)["\']', re.I)
_VIDEO_HINTS = ('"video_list"', "pinimg.com/videos", 'og:video', '"is_video":true', '"videos":{')

_QUALITY = ("expmp4", "1080p", "720p", "540p", "480p", "360p", "240p")


def _rank_video(u: str) -> int:
    for i, q in enumerate(_QUALITY):
        if f"/{q}/" in u:
            return i
    return len(_QUALITY)


def _rank_image(u: str) -> int:
    if "/originals/" in u:
        return 0
    m = re.search(r"/(\d+)x/", u)
    return 1 + max(0, 5000 - int(m.group(1))) if m else 9999


def _caption(text: str) -> str:
    t = _TITLE_RE.search(text)
    title = html.unescape(t.group(1)).strip() if t else ""
    if " | " in title and "Pin" in title:
        title = title.split(" | ")[1] if title.startswith("Pin") else title.split(" | ")[0]
    if not title or title.lower() in ("pinterest", "pin"):
        d = _DESC_RE.search(text)
        title = html.unescape(d.group(1)).strip() if d else ""
    return title


def _meta_images(text: str) -> list[str]:
    out = []
    for m in _META_RE.finditer(text):
        u = m.group(2) or m.group(3)
        if u and "pinimg.com" in u:
            out.append(html.unescape(u))
    return out


def _ldjson_images(text: str) -> list[str]:
    out = []
    for raw in _LDJSON_RE.findall(text):
        try:
            data = orjson.loads(raw.strip())
        except orjson.JSONDecodeError:
            continue
        for obj in data if isinstance(data, list) else [data]:
            img = obj.get("image") if isinstance(obj, dict) else None
            if isinstance(img, dict):
                img = img.get("url")
            if isinstance(img, list):
                img = img[0] if img else None
            if isinstance(img, str):
                out.append(img)
    return out


def _oembed(pin_url: str) -> str | None:
    try:
        r = session().get(OEMBED, params={"url": pin_url}, timeout=10)
        if r.ok:
            d = r.json()
            return d.get("url") or d.get("thumbnail_url")
    except Exception as exc:  # noqa: BLE001
        log.debug("Pinterest oEmbed: %s", exc)
    return None


def _service(pin_url: str) -> str | None:
    try:
        r = session().get(SERVICE, params={"url": pin_url},
                          headers={"referer": "https://pinterestdownloader.io/"}, timeout=20)
        medias = r.json().get("medias") or []
        return medias[-1]["url"] if medias else None
    except Exception as exc:  # noqa: BLE001
        log.warning("Pinterest servizio esterno: %s", exc)
        return None


def _originals(u: str) -> str:
    """736x → originals (qualità piena) se esiste davvero, altrimenti l'URL di partenza."""
    big = re.sub(r"pinimg\.com/\d+x(?:\d+)?(?:_[A-Z]+)?/", "pinimg.com/originals/", u, count=1)
    if big == u:
        return u
    try:
        r = session().head(big, timeout=6, allow_redirects=True)
        if r.ok and r.headers.get("content-type", "").startswith("image/"):
            return big
    except Exception:  # noqa: BLE001
        pass
    return u


class PinterestDownloader:

    def get_url(self, url: str) -> Result:
        try:
            page = session().get(url, timeout=15)       # segue anche i redirect di pin.it
            text = page.text
            m = _CURRENT_RE.search(text)
            pin_url = m.group(1).split("sent")[0] if m else page.url
            if pin_url.startswith("/"):
                pin_url = "https://www.pinterest.com" + pin_url
            pid = _PIN_ID_RE.search(pin_url) or _PIN_ID_RE.search(page.url)
            if pid:
                pin_url = f"https://www.pinterest.com/pin/{pid.group(1)}/"
            caption = _caption(text)

            # 1) video direttamente dalla pagina
            videos = sorted(set(_VIDEO_RE.findall(text.replace("\\/", "/"))), key=_rank_video)
            if videos:
                return Result(videos[0], caption, URL)
            is_video = any(h in text for h in _VIDEO_HINTS)
            if is_video:                                  # video non in pagina → servizio
                media = _service(pin_url)
                if media:
                    return Result(media, caption, URL)

            # 2) immagini (la più grande disponibile)
            meta = sorted(dict.fromkeys(_meta_images(text) + _ldjson_images(text)), key=_rank_image)
            image = meta[0] if meta else _oembed(pin_url)
            if not image and pid:
                imgs = sorted(set(_IMG_RE.findall(text)), key=_rank_image)
                image = imgs[0] if imgs else None
            if image:
                image = _originals(image)
            if image:
                return Result(image, caption, URL)

            # 3) fallback servizio esterno
            media = _service(pin_url)
            return Result(media, caption, URL) if media else error()
        except Exception as exc:  # noqa: BLE001
            log.warning("Pinterest: %s", exc, exc_info=True)
            return error()

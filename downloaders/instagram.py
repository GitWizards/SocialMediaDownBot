"""
Instagram — senza API e senza login.

Catena: Instaloader in modalità anonima (post, reel, caroselli pubblici) → pagina embed → yt-dlp.
threadsdown.to non accetta più i link di Instagram (v2.16) ed è stato tolto dalla catena.
Storie, dirette e profili non sono scaricabili senza accesso: l'utente riceve la spiegazione.

- Nessuna credenziale richiesta. Facoltativo: una sessione Instaloader già
  salvata (INSTAGRAM_SESSION_FILE + INSTAGRAM_USER nel .env) per i contenuti
  che Instagram mostra solo da loggati.
- Se Instagram risponde 401/403/429 (rate limit sugli IP dei server) Instaloader
  viene messo in pausa per INSTAGRAM_COOLDOWN secondi e si usa subito la riserva:
  nessuna attesa per l'utente.
"""
from __future__ import annotations

import html
import os
import re
import threading
import time

from urllib.parse import urlsplit

from core.http import session

from ._ytdlp import fetch as ytdlp_fetch
from .base import Result, TEXT, URL, error, from_links, log, reason_of

try:
    import instaloader
except ImportError:          # dipendenza facoltativa: senza, restano embed e yt-dlp
    instaloader = None

_SHORTCODE_RE = re.compile(r"instagram\.com/(?:[^/?#]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]{5,})")
_COOLDOWN = int(os.environ.get("INSTAGRAM_COOLDOWN", "900"))
_SESSION_FILE = os.environ.get("INSTAGRAM_SESSION_FILE", "").strip()
_SESSION_USER = os.environ.get("INSTAGRAM_USER", "").strip()

_lock = threading.Lock()
_paused_until = 0.0


def _pause(reason: str) -> None:
    global _paused_until
    with _lock:
        _paused_until = time.monotonic() + _COOLDOWN
    log.info("Instagram: Instaloader in pausa per %ss (%s), uso threadsdown.to", _COOLDOWN, reason)


def _available() -> bool:
    return instaloader is not None and time.monotonic() >= _paused_until


if instaloader is not None:
    class _NoWait(instaloader.RateController):
        """Mai dormire: meglio fallire subito e passare alla riserva."""

        def sleep(self, secs):  # noqa: D401
            return None

        def wait_before_query(self, query_type):
            return None

        def handle_429(self, query_type):
            raise instaloader.exceptions.TooManyRequestsException("429")


def _loader():
    L = instaloader.Instaloader(
        sleep=False, quiet=True, download_videos=False, download_video_thumbnails=False,
        download_geotags=False, download_comments=False, save_metadata=False,
        compress_json=False, max_connection_attempts=1, request_timeout=15,
        rate_controller=lambda ctx: _NoWait(ctx), iphone_support=False,
        fatal_status_codes=[400, 401, 403, 429],
    )
    if _SESSION_FILE and _SESSION_USER and os.path.isfile(_SESSION_FILE):
        try:
            L.load_session_from_file(_SESSION_USER, _SESSION_FILE)
        except Exception as exc:  # noqa: BLE001
            log.warning("Instagram: sessione non caricata (%s)", exc)
    return L


_hidden = threading.local()        # True se Instaloader ha risposto "post non visibile" (non un limite)


def _instaloader(url: str) -> Result | None:
    """Result se ok, None se bisogna passare alla riserva."""
    _hidden.flag = False
    m = _SHORTCODE_RE.search(url)
    if not m or not _available():
        return None
    try:
        L = _loader()
        post = instaloader.Post.from_shortcode(L.context, m.group(1))
        caption = post.caption or ""
        if post.typename == "GraphSidecar":
            links = [n.video_url if n.is_video else n.display_url for n in post.get_sidecar_nodes()]
        else:
            links = [post.video_url if post.is_video else post.url]
        res = from_links([u for u in links if u], caption)
        return res if res.ok and res.kind != TEXT else None
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        text = str(exc).lower()
        if name in ("TooManyRequestsException", "QueryReturnedForbiddenException",
                    "LoginRequiredException", "ConnectionException", "AbortDownloadException") and (
                name not in ("ConnectionException", "AbortDownloadException") or any(c in text for c in ("401", "403", "429", "wait"))):
            _pause(name)
        else:
            # "Fetching Post metadata failed" senza limiti in corso = Instagram non mostra il post a chi
            # non ha fatto l'accesso: rimosso, account privato, oppure riservato (età/paese)
            _hidden.flag = name in ("BadResponseException", "QueryReturnedNotFoundException",
                                    "PostChangedException") or "metadata failed" in text
            log.info("Instagram/Instaloader: %s: %s", name, exc)
        return None


# ─── Riserva 2: pagina "embed" pubblica del post (nessun login) ─────────────

_EMBED_VIDEO_RE = re.compile(r'video_url\\?":\\?"(https:.*?)\\?"')
_EMBED_IMG_RE = re.compile(r'class="EmbeddedMediaImage"[^>]*?src="([^"]+)"')
_EMBED_CAP_RE = re.compile(r'<div class="Caption">(.*?)<div class="CaptionComments">', re.S)
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/126.0 Safari/537.36", "Accept-Language": "en-US,en;q=0.9"}


def _unslash(value: str) -> str:
    for a, b in (("\\\\u0026", "&"), ("\\u0026", "&"), ("\\\\/", "/"), ("\\/", "/"), ("&amp;", "&")):
        value = value.replace(a, b)
    return value.rstrip("\\")


def _embed(shortcode: str) -> Result | None:
    try:
        r = session().get(f"https://www.instagram.com/p/{shortcode}/embed/captioned/", headers=_UA, timeout=15)
        if r.status_code != 200:
            return None
        text = r.text
        cap = _EMBED_CAP_RE.search(text)
        caption = html.unescape(re.sub(r"<[^>]+>", " ", cap.group(1))).strip() if cap else ""
        caption = re.sub(r"\s+", " ", caption)
        v = _EMBED_VIDEO_RE.search(text)
        if v:
            return Result(_unslash(v.group(1)), caption, URL)
        i = _EMBED_IMG_RE.search(text)
        if i:
            return Result(html.unescape(i.group(1)), caption, URL)
    except Exception as exc:  # noqa: BLE001
        log.info("Instagram/embed: %s", exc)
    return None


# ─── Storie (solo con una sessione: Instagram non le mostra senza accesso) ───

_STORY_RE = re.compile(r"instagram\.com/stories/([^/?#]+)/(\d+)")


def _story(url: str) -> Result:
    m = _STORY_RE.search(url)
    if not (instaloader and _SESSION_FILE and _SESSION_USER and os.path.isfile(_SESSION_FILE) and m):
        return error("story")
    try:
        item = instaloader.StoryItem.from_mediaid(_loader().context, int(m.group(2)))
        media = item.video_url if item.is_video else item.url
        return Result(media, "", URL) if media else error("story")
    except Exception as exc:  # noqa: BLE001
        log.info("Instagram/storia: %s: %s", type(exc).__name__, exc)
        return error("unavailable" if "not found" in str(exc).lower() or "404" in str(exc) else "story")


_POST_KINDS = ("p", "reel", "reels", "tv")
_NOT_POSTS = ("explore", "accounts", "direct", "about", "legal", "developer", "web")


def _resolve_share(url: str) -> str:
    """instagram.com/share/… è un reindirizzamento: serve il link vero per leggere il codice del post."""
    try:
        r = session().get(url, headers=_UA, timeout=12, allow_redirects=True)
        return r.url.split("?")[0] if "instagram.com" in r.url and "/login" not in r.url else url
    except Exception:  # noqa: BLE001
        return url


class InstagramDownloader:
    def get_url(self, url: str) -> Result:
        clean = url.split("?")[0].rstrip("/")
        parts = [p for p in urlsplit(clean).path.split("/") if p]
        if parts and parts[0] == "share":
            clean = _resolve_share(clean).rstrip("/")
            parts = [p for p in urlsplit(clean).path.split("/") if p]

        if parts and parts[0] == "stories":
            return _story(clean)
        if "live" in parts[1:2] or (parts and parts[0] == "live"):
            return error("live")
        m = _SHORTCODE_RE.search(clean + "/")
        if parts and parts[0] == "share":                 # link "share" non risolto: si lascia provare yt-dlp
            alt = ytdlp_fetch(url.split("?")[0], "Instagram")
            return alt if alt.ok or reason_of(alt) else error()
        if not m or (len(parts) >= 2 and parts[1] == "audio"):
            # profilo, audio di un reel, pagina esplora…: non è un post
            return error("nopost")

        res = _instaloader(clean)                         # 1) Instaloader anonimo (o con sessione)
        if res is not None:
            return res
        hidden = getattr(_hidden, "flag", False)
        res = _embed(m.group(1))                          # 2) pagina embed pubblica
        if res is not None:
            return res
        alt = ytdlp_fetch(clean, "Instagram")             # 3) yt-dlp
        if alt.ok or reason_of(alt):
            return alt
        # threadsdown.to non accetta più Instagram: non si prova nemmeno (erano 2-4 secondi persi)
        return error("private") if hidden else error()

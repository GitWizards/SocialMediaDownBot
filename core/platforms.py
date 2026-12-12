"""
Piattaforme supportate: unica fonte di verità per bot, sito e statistiche.

Il riconoscimento avviene sull'host (non su sottostringhe dell'URL), così
'netflix.com' non viene più scambiato per 'x.com'.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


@dataclass(frozen=True)
class Platform:
    key: str                 # id interno (usato anche per l'icona)
    name: str                # nome visualizzato
    host_re: re.Pattern      # regex sull'host
    mention_base: str        # base URL per linkare le @menzioni nelle caption
    path_re: re.Pattern | None = None   # vincolo opzionale sul path
    strip_all_hashtags: bool = False    # IG/Pinterest: elimina tutti gli hashtag
    keep_hash_symbol: bool = False      # X: lascia il simbolo '#'
    color: str = "#6c757d"
    fa_icon: str = "fa-link"


def _h(pattern: str) -> re.Pattern:
    return re.compile(rf"(^|\.)({pattern})$", re.IGNORECASE)


PLATFORMS: tuple[Platform, ...] = (
    Platform("bluesky", "Bluesky", _h(r"bsky\.app"), "https://bsky.app/profile/",
             color="#0085ff", fa_icon="fa-bluesky"),
    Platform("facebook", "Facebook", _h(r"facebook\.com|fb\.watch|fb\.com"), "https://www.facebook.com/",
             color="#1877f2", fa_icon="fa-facebook-f"),
    Platform("instagram", "Instagram", _h(r"instagram\.com|instagr\.am"), "https://www.instagram.com/",
             strip_all_hashtags=True, color="#e1306c", fa_icon="fa-instagram"),
    Platform("pinterest", "Pinterest", _h(r"pinterest\.[a-z.]{2,8}|pin\.it"), "https://www.pinterest.com/",
             strip_all_hashtags=True, color="#e60023", fa_icon="fa-pinterest"),
    Platform("threads", "Threads", _h(r"threads\.net|threads\.com"), "https://www.threads.com/@",
             color="#111111", fa_icon="fa-threads"),
    Platform("tiktok", "TikTok", _h(r"tiktok\.com"), "https://www.tiktok.com/@",
             color="#ff0050", fa_icon="fa-tiktok"),
    Platform("tumblr", "Tumblr", _h(r"tumblr\.com"), "https://www.tumblr.com/",
             color="#001935", fa_icon="fa-tumblr"),
    Platform("x", "X / Twitter", _h(r"x\.com|twitter\.com"), "https://x.com/",
             keep_hash_symbol=True, color="#111111", fa_icon="fa-x-twitter"),
    Platform("youtube", "YouTube", _h(r"youtube\.com"), "https://www.youtube.com/@",
             path_re=re.compile(r"^/shorts/"), color="#ff0000", fa_icon="fa-youtube"),
)

BY_KEY: dict[str, Platform] = {p.key: p for p in PLATFORMS}


def clean_url(url: str) -> str:
    """
    Ripulisce i link incollati male: due link attaccati ("https://…https://…" → il primo),
    caratteri non ASCII o punteggiatura rimasti in coda, spazi.
    """
    url = (url or "").strip()
    again = re.search(r"https?://", url[8:], re.I)
    if again:
        url = url[:8 + again.start()]
    url = re.sub(r"[^\x21-\x7e]+/?$", "", url)             # solo in coda: gli slug non ASCII nel mezzo restano
    return url.rstrip(".,;:!?)]}\"'")


def extract_url(text: str) -> str | None:
    """Primo URL presente nel testo, ripulito (punteggiatura finale, link doppi, caratteri estranei)."""
    m = URL_RE.search(text or "")
    return (clean_url(m.group(0)) or None) if m else None


def detect(url: str) -> Platform | None:
    """Restituisce la piattaforma a cui appartiene l'URL, o None."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    for p in PLATFORMS:
        if p.host_re.search(host):
            if p.path_re and not p.path_re.search(parts.path or ""):
                return None
            return p
    return None


def label(url: str) -> str:
    p = detect(url)
    return p.name if p else ""


# Host per il riconoscimento lato browser (anteprima icona nel campo di ricerca)
JS_HOSTS: dict[str, list[str]] = {
    "bluesky": ["bsky.app"],
    "facebook": ["facebook.com", "fb.watch", "fb.com"],
    "instagram": ["instagram.com", "instagr.am"],
    "pinterest": ["pin.it", "pinterest."],
    "threads": ["threads.net", "threads.com"],
    "tiktok": ["tiktok.com"],
    "tumblr": ["tumblr.com"],
    "x": ["x.com", "twitter.com"],
    "youtube": ["youtube.com"],
}


def js_map() -> list[dict]:
    return [{"key": p.key, "name": p.name, "icon": p.fa_icon, "color": p.color, "hosts": JS_HOSTS[p.key]} for p in PLATFORMS]

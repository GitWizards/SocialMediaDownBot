"""
Registro dei downloader: data una URL restituisce piattaforma + downloader.
Per aggiungere un social: crea il modulo, aggiungilo a core/platforms.py e qui.
"""
from __future__ import annotations

from core import errors
from core.platforms import Platform, detect

from .base import (
    ALBUM, ERROR, MEDIA, MP4, REASONS, TEXT, URL, Result, clean_url, is_gif, is_image, local_path, magic_kind,
    reason_of, sniff_kind,
)
from .bluesky import BlueskyDownloader
from .facebook import FacebookDownloader
from .instagram import InstagramDownloader
from .pinterest import PinterestDownloader
from .threads import ThreadsDownloader
from .tiktok import TikTokDownloader
from .tumblr import TumblrDownloader
from .twitter import TweetDownloader
from .youtube import ShortsDownloader

DOWNLOADERS = {
    "bluesky": BlueskyDownloader,
    "facebook": FacebookDownloader,
    "instagram": InstagramDownloader,
    "pinterest": PinterestDownloader,
    "threads": ThreadsDownloader,
    "tiktok": TikTokDownloader,
    "tumblr": TumblrDownloader,
    "x": TweetDownloader,
    "youtube": ShortsDownloader,
}

# Link usati dalla pagina /status per verificare che ogni modulo funzioni
TEST_URLS = {
    "facebook": "https://www.facebook.com/reel/7714107905385118",
    "instagram": "https://www.instagram.com/reel/C95Ex6yp7vl/",
    "tiktok": "https://www.tiktok.com/@maksmoskwa139/video/7627934255745748256",   # il vecchio link corto è stato rimosso
    "x": "https://x.com/The_AdProfessor/status/1777699997418729532",
    "youtube": "https://www.youtube.com/shorts/3Cy3iFRutpY",
    "threads": "https://www.threads.com/@blazyt.jpeg/post/DXAi8QaE0r6",
    "pinterest": "https://it.pinterest.com/pin/424605071139334523/",
    "tumblr": "https://www.tumblr.com/nosimpincurly/813657657485524992",
    "bluesky": "https://bsky.app/profile/bsky.app/post/3lbdmuh7axs2u",
}


def test_urls() -> dict[str, str]:
    """Link di test: quelli salvati dal gestionale (meta 'test_urls') sostituiscono i predefiniti."""
    import orjson
    from core import db
    try:
        saved = orjson.loads(db.meta_get("test_urls") or "{}")
    except ValueError:
        saved = {}
    return {k: saved.get(k) or v for k, v in TEST_URLS.items()}


def set_test_url(key: str, url: str | None) -> None:
    """Salva (o con url vuoto ripristina) il link di test di una piattaforma."""
    import orjson
    from core import db
    try:
        saved = orjson.loads(db.meta_get("test_urls") or "{}")
    except ValueError:
        saved = {}
    if url:
        saved[key] = url
    else:
        saved.pop(key, None)
    db.meta_set("test_urls", orjson.dumps(saved).decode())


def resolve(url: str) -> tuple[Platform, object] | None:
    platform = detect(url)
    if not platform:
        return None
    return platform, DOWNLOADERS[platform.key]()


def download(url: str) -> tuple[Platform | None, Result]:
    url = clean_url(url)
    found = resolve(url)
    if not found:
        return None, Result(None, None, ERROR)
    platform, dl = found
    try:
        result = dl.get_url(url)
        if not isinstance(result, tuple) or len(result) != 3:
            errors.record("downloader", message=f"Risultato non valido: {type(result).__name__}",
                          place=platform.key, kind="BadResult", url=url)
            return platform, Result(None, None, ERROR)
        result = Result(*result)
        if result.kind == ERROR and not reason_of(result):
            # nessuna eccezione ma nessun media: il servizio esterno è cambiato o il link non è pubblico.
            # (storie, privati, rimossi, profili… hanno un motivo e non sono guasti: non si registrano)
            errors.record("downloader", message=f"{platform.name}: nessun media trovato",
                          place=platform.key, kind="NoMedia", url=url)
        return platform, result
    except Exception as exc:  # noqa: BLE001  — un modulo rotto non deve far cadere bot/sito
        errors.record("downloader", exc, place=platform.key, url=url)
        return platform, Result(None, None, ERROR)


__all__ = [
    "ALBUM", "DOWNLOADERS", "ERROR", "MEDIA", "MP4", "TEST_URLS", "TEXT", "URL", "set_test_url", "test_urls",
    "REASONS", "Result", "clean_url", "download", "is_gif", "is_image", "local_path", "magic_kind", "reason_of",
    "resolve", "sniff_kind",
]

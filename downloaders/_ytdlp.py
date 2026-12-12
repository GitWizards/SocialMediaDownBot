"""
yt-dlp come riserva universale (Instagram, Facebook, X, TikTok, YouTube…).

Quando il metodo principale di una piattaforma non trova nulla, si prova yt-dlp, che è già
una dipendenza del progetto e non richiede chiavi. Il video viene scaricato sul server
(i link diretti di molti social scadono o vogliono cookie/intestazioni) e servito da temp_folder.
In modalità verifica (ricontrollo/stato) si controlla solo che il video esista, senza scaricarlo.
"""
from __future__ import annotations

import hashlib

from core.config import MAX_DOWNLOAD_MB

from .base import CHECK_ONLY, Result, URL, classify, error, log, public_url, report, temp_path

FORMAT = ("b[ext=mp4][vcodec!=none][acodec!=none][height<=1080]/"
          "bv*[ext=mp4][height<=1080]+ba[ext=m4a]/b[vcodec!=none][acodec!=none]/bv*+ba/b")


class _Silent:
    """yt-dlp scrive gli errori sulla console anche con quiet=True: qui finiscono nel nulla (li gestiamo noi)."""

    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def _opts(**extra) -> dict:
    return {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20, "retries": 2,
            "format": FORMAT, "merge_output_format": "mp4", "color": "never", "logger": _Silent(), **extra}


def _hook(d: dict) -> None:
    if d.get("status") == "downloading":
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if total:
            report("download", d.get("downloaded_bytes", 0) * 100 / total)


def fetch(url: str, label: str = "yt-dlp") -> Result:
    """Result con il video (file locale) oppure errore, con il motivo se yt-dlp lo dice chiaramente."""
    try:
        import yt_dlp
    except ImportError:
        return error()
    key = hashlib.sha1(url.encode()).hexdigest()[:16]
    out = temp_path(f"yd_{key}")
    try:
        if CHECK_ONLY.get():
            with yt_dlp.YoutubeDL(_opts(skip_download=True)) as ydl:
                info = ydl.extract_info(url, download=False)
            info = (info.get("entries") or [info])[0] if info else None
            media = info and (info.get("url") or next(
                (f.get("url") for f in info.get("requested_formats") or [] if f.get("vcodec") != "none"), None))
            return Result(media, _caption(info), URL) if media else error()
        if out.exists() and out.stat().st_size:
            return Result(public_url(out), "", URL)
        opts = _opts(outtmpl=str(out.with_suffix("")) + ".%(ext)s", max_filesize=MAX_DOWNLOAD_MB * 1024 * 1024,
                     progress_hooks=[_hook], playlist_items="1")
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        info = (info.get("entries") or [info])[0] if info else None
        if not out.exists():                                   # estensione diversa da mp4 (webm, mov…)
            alt = next((p for p in out.parent.glob(out.stem + ".*") if p.suffix not in (".part", ".ytdl")), None)
            if not alt:
                return error()
            alt.replace(out)
        return Result(public_url(out), _caption(info), URL) if out.stat().st_size else error()
    except Exception as exc:  # noqa: BLE001
        reason = classify(str(exc))
        if reason:
            return error(reason)
        log.info("%s (riserva yt-dlp) non riuscito: %s", label, str(exc).splitlines()[0][:200])
        return error()


def _caption(info: dict | None) -> str:
    if not info:
        return ""
    return (info.get("description") or info.get("title") or "").strip()

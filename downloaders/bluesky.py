"""
Bluesky — API pubblica AT Protocol.

v2: i video HLS vengono convertiti da ffmpeg leggendo direttamente la playlist
(niente più download dei singoli .ts in una cartella condivisa: era lento e
due richieste contemporanee si sovrascrivevano i file a vicenda).
"""
from __future__ import annotations

import re

from core.http import session

from .base import CHECK_ONLY, Result, TEXT, URL, error, ffmpeg, from_links, log, public_url, temp_path

API = "https://public.api.bsky.app/xrpc"
_POST_RE = re.compile(r"bsky\.app/profile/([^/]+)/post/([^/?#]+)")


class BlueskyDownloader:

    def _resolve_did(self, handle: str) -> str:
        if handle.startswith("did:"):
            return handle
        r = session().get(f"{API}/com.atproto.identity.resolveHandle", params={"handle": handle})
        r.raise_for_status()
        return r.json()["did"]

    def _video(self, playlist: str, post_id: str) -> str | None:
        out = temp_path(f"bsky_{post_id}")
        if out.exists() and out.stat().st_size > 0:
            return public_url(out)
        ok = ffmpeg("-i", playlist, "-c", "copy", "-bsf:a", "aac_adtstoasc",
                    "-movflags", "+faststart", str(out))
        return public_url(out) if ok and out.exists() else None

    def get_url(self, url: str) -> Result:
        try:
            m = _POST_RE.search(url)
            if not m:
                return error()
            handle, post_id = m.groups()
            try:
                did = self._resolve_did(handle)
            except Exception:  # noqa: BLE001 — profilo inesistente
                return error("unavailable")

            r = session().get(
                f"{API}/app.bsky.feed.getPostThread",
                params={"uri": f"at://{did}/app.bsky.feed.post/{post_id}", "depth": 0},
            )
            if r.status_code in (400, 404):                # post cancellato o account rimosso
                return error("unavailable")
            r.raise_for_status()
            thread = r.json().get("thread") or {}
            if "post" not in thread:                       # notFoundPost / blockedPost
                return error("unavailable" if "notFound" in thread.get("$type", "") else "private")
            post = thread["post"]
            caption = post.get("record", {}).get("text", "")

            embed = post.get("embed") or {}
            if "recordWithMedia" in embed.get("$type", ""):
                embed = embed.get("media") or {}
            elif embed.get("$type", "").startswith("app.bsky.embed.record"):
                # post che ne cita un altro: i media stanno nel post citato
                inner = ((embed.get("record") or {}).get("embeds") or [{}])[0]
                if "recordWithMedia" in inner.get("$type", ""):
                    inner = inner.get("media") or {}
                embed = inner or embed
            kind = embed.get("$type", "")

            if "video" in kind:
                if CHECK_ONLY.get():                   # verifica: la playlist basta, niente ffmpeg
                    return Result(embed["playlist"], caption, URL)
                video = self._video(embed["playlist"], post_id)
                return Result(video, caption, URL) if video else error()
            if "images" in kind:
                return from_links([i["fullsize"] for i in embed.get("images", [])], caption)
            if "external" in kind:
                ext = embed.get("external", {})
                thumb = ext.get("thumb")
                title = ext.get("title") or caption
                return Result(thumb, title, URL) if thumb else Result(None, f"{caption}\n{ext.get('uri', '')}", TEXT)
            return Result(None, caption, TEXT) if caption else error()
        except Exception as exc:  # noqa: BLE001
            log.warning("Bluesky: %s", exc, exc_info=True)
            return error()

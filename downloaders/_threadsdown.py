"""
Client per threadsdown.to (Threads).

Nota v2.16: il servizio non accetta più i link di Instagram ("WRONG_SERVICE", con "api": null):
era la causa dell'errore «'NoneType' object has no attribute 'get'» ripetuto centinaia di volte.
Ora Instagram non passa più da qui e le risposte senza dati non fanno più cadere il modulo.

Nota v2.17.1: per i VIDEO "mediaUrl" non è più il file ma un servizio che risponde con un JSON
({"status": "completed", "fileUrl": "…"}): il bot inviava quel JSON in chat. Ora si usa il link
diretto del video (mediaPreviewUrl, CDN di Instagram) oppure si legge fileUrl dal JSON, aspettando
se il file è ancora in preparazione.
"""
from __future__ import annotations

import time

from core.http import new_session

from .base import Result, TEXT, error, from_links, log

ENDPOINT = "https://threadsdown.to/proxy.php"
HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "x-requested-with": "XMLHttpRequest",
    "origin": "https://threadsdown.to",
    "referer": "https://threadsdown.to/",
}


def _api(resp) -> dict:
    """Risposta del servizio come dizionario, anche quando 'api' è null o non è JSON."""
    try:
        data = resp.json()
    except ValueError:
        return {}
    api = data.get("api") if isinstance(data, dict) else None
    return api if isinstance(api, dict) else {}


def _worker_file(s, url: str, max_wait: float = 25.0) -> str | None:
    """mediaUrl che risponde con un JSON di stato → link vero del file (aspetta se è in preparazione)."""
    deadline = time.monotonic() + max_wait
    while True:
        try:
            r = s.get(url, timeout=20, allow_redirects=True)
        except Exception as exc:  # noqa: BLE001
            log.info("threadsdown/worker: %s", exc)
            return None
        ctype = r.headers.get("Content-Type", "").lower()
        if "json" not in ctype:                     # è già il file: va bene il link così com'è
            return url if r.ok else None
        try:
            data = r.json()
        except ValueError:
            return None
        link = data.get("fileUrl") or data.get("url") or data.get("downloadUrl")
        status = str(data.get("status") or "").lower()
        if link and status in ("completed", "done", "ok", "success", ""):
            return link
        if status in ("error", "failed") or time.monotonic() > deadline:
            return None
        time.sleep(1.5)


def _media_link(s, item: dict) -> str | None:
    """Link scaricabile di un elemento: immagini così come sono, video dal CDN o dal worker."""
    link = item.get("mediaUrl")
    if not isinstance(link, str) or not link:
        return None
    is_video = str(item.get("type", "")).lower() == "video" or "/video/" in link
    if not is_video:
        return link
    preview = item.get("mediaPreviewUrl")
    if isinstance(preview, str) and preview.startswith("http") and ".mp4" in preview.split("?")[0]:
        return preview                              # link diretto del CDN: nessuna attesa, nessun JSON
    return _worker_file(s, link)


def fetch(url: str, max_wait: float = 12.0, poll: float = 1.5) -> Result:
    s = new_session()   # cookie isolati per ogni richiesta
    try:
        payload = {"url": url}
        data = _api(s.post(ENDPOINT, headers=HEADERS, data=payload, timeout=20))
        items = data.get("mediaItems") or []

        deadline = time.monotonic() + max_wait
        job_id = data.get("id")
        while not items and job_id and time.monotonic() < deadline:
            time.sleep(poll)
            data = _api(s.post(ENDPOINT, headers=HEADERS, data={**payload, "id": job_id}, timeout=20))
            items = data.get("mediaItems") or []

        caption = data.get("title") or ""
        links = [x for x in (_media_link(s, i) for i in items if isinstance(i, dict)) if x]
        if not links:
            code = str(data.get("error") or "").upper()         # il servizio dice perché non c'è nulla
            if "UNAVAILABLE" in code or "NOT_FOUND" in code or "DELETED" in code:
                return error("unavailable")
            if "PRIVATE" in code or "LOGIN" in code or "RESTRICTED" in code:
                return error("private")
            return Result(None, caption, TEXT) if caption else error()
        return from_links(links, caption)
    except Exception as exc:  # noqa: BLE001 — il link non va nel messaggio: stesso errore = stessa riga nel registro
        log.warning("threadsdown: %s", exc, exc_info=True)
        return error()
    finally:
        s.close()

"""
TikTok — video: ssstik.io → tikdown.com → tikwm.com → yt-dlp · foto: tikwm.com → yt-dlp.

v2.17.2: il metodo "task" di tikwm (POST /api/video/task/submit) è finito dietro la protezione
Cloudflare (403 "Just a moment…"): ogni link aspettava ~45 secondi di tentativi prima della riserva.
Ora si usa l'API semplice GET /api/?url=… che risponde subito; con Cloudflare non si insiste.

v2.16:
- tikwm gratuito accetta 1 richiesta al secondo: le richieste vengono distanziate e, se risponde
  "limite" o cade la connessione, si riprova (prima si arrendeva subito → "nessun media").
- i link /photo/ vengono convertiti in /video/ (tikwm li riconosce solo così), ripulendo l'ID.
- link che non sono post (discover, tag, music…) → messaggio chiaro all'utente.
- se tikwm non trova nulla si prova yt-dlp.
"""
from __future__ import annotations

import re
import threading
import time
from contextvars import ContextVar

from core.http import new_session, session

from ._ytdlp import fetch as ytdlp_fetch
from .base import (
    CHECK_ONLY, Result, URL, error, from_links, log, magic_kind, make_compatible, public_url, reason_of, stream_to_file, temp_path,
)

BASE = "https://www.tikwm.com"

HEADERS = {
    "accept": "application/json, text/javascript, */*; q=0.01",
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
    "origin": BASE,
    "referer": f"{BASE}/originalDownloader.html",
    "x-requested-with": "XMLHttpRequest",
}


_PHOTO_RE = re.compile(r"(tiktok\.com/@[^/]+)/photo/(\d+)\w*")
_VIDEO_ID_RE = re.compile(r"(/video/\d+)[A-Za-z]+")
_NOT_POSTS = ("/discover", "/tag/", "/music/", "/search", "/explore", "/foryou", "/live")

_gate = threading.Lock()          # tikwm gratuito: 1 richiesta/secondo per tutto il processo
_last = [0.0]


def _wait_turn() -> None:
    with _gate:
        wait = 1.1 - (time.monotonic() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.monotonic()


_SHORT_RE = re.compile(r"https?://(?:vm|vt|m)\.tiktok\.com/|tiktok\.com/t/", re.I)
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/126.0 Safari/537.36"}


def expand(url: str) -> str | None:
    """
    Link corto (vm./vt.tiktok.com, tiktok.com/t/…) → link completo. None se il link corto porta alla
    home di TikTok: succede quando il video è stato rimosso.
    """
    if not _SHORT_RE.search(url):
        return url
    try:
        r = session().get(url, headers=_UA, timeout=12, allow_redirects=True)
    except Exception:  # noqa: BLE001 — in dubbio si lascia il link com'è (i servizi sanno risolverlo)
        return url
    # v2.17.6: da alcuni server TikTok manda alla home anche i video esistenti (IP riconosciuto),
    # a volte dopo un primo passaggio sul link giusto → si guarda ogni redirect, non solo l'ultimo.
    for hop in [h.headers.get("Location", "") for h in r.history] + [r.url]:
        path = hop.split("?")[0].rstrip("/")
        if "tiktok.com" in path and ("/video/" in path or "/photo/" in path):
            return path
    path = r.url.split("?")[0].rstrip("/")
    if path.endswith("tiktok.com") or "/login" in path or path.endswith("/foryou"):
        return None                                   # "sembra rimosso": deciderà chi prova a scaricarlo
    return url


def normalize(url: str) -> str:
    """/photo/123 → /video/123 e ID ripulito da lettere finite in coda per errore."""
    url = _PHOTO_RE.sub(r"\1/video/\2", url)
    return _VIDEO_ID_RE.sub(r"\1", url)


# ─── guasti delle singole fonti → registro errori ────────────────────────────
# Ogni fonte che non funziona finisce negli errori dell'admin, anche se poi il video arriva da un'altra.
# "hard" = la fonte è proprio guasta (HTTP, token, Cloudflare, file non valido): si registra sempre.
# "soft" = risposta senza video: si registra solo se un'altra fonte il video l'ha trovato
#          (così un video rimosso o un post con foto non diventano falsi allarmi).

_FAILS: ContextVar[list | None] = ContextVar("tiktok_fails", default=None)


def _fail(src: str, why: str, hard: bool = True) -> None:
    log.info("TikTok/%s: %s", src, why)
    fails = _FAILS.get()
    if fails is not None:
        fails.append((src, why, hard))


def _report(fails: list, url: str, res: Result) -> None:
    from core import errors
    got_video = res.ok and ("*", "video", False) in fails      # un video è arrivato davvero da una fonte
    seen = set()
    for src, why, hard in fails:
        if src != "*" and (hard or got_video) and (src, why) not in seen:
            seen.add((src, why))
            errors.record("downloader", message=f"TikTok · {src}: {why}", place=f"tiktok/{src}",
                          kind="Fonte non funzionante", url=url)


# ─── ssstik.io: solo VIDEO (per i post con foto risponde vuoto) ─────────────

SSSTIK = "https://ssstik.io"
_SSS_UA = ("Mozilla/5.0 (Linux; Android 16; Pixel 10) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/157.0.0.0 Mobile Safari/537.36")
_SSS_TT_RE = re.compile(r"s_tt\s*=\s*['\"]([^'\"]+)")
_SSS_LINK_RE = re.compile(r'<a[^>]+href="(https://[^"]+)"[^>]*class="[^"]*without_watermark(?!_hd)[^"]*"')
_SSS_LINK2_RE = re.compile(r'href="(https://tikcdn\.io/ssstik/\d+[^"]*)"')
_SSS_CAP_RE = re.compile(r'<p[^>]*class="[^"]*(?:maintext|ssr-caption)[^"]*"[^>]*>(.*?)</p>', re.S)


def ssstik(url: str) -> dict | None:
    """
    Video senza filigrana da ssstik.io: il token "tt" si legge ogni volta dalla home (cambia spesso),
    poi la stessa richiesta del sito. Ritorna i dettagli come tikwm (download_url, title) o None.
    """
    from html import unescape
    s = new_session()
    try:
        home = s.get(SSSTIK + "/", headers={"User-Agent": _SSS_UA, "Accept-Language": "it-IT,it;q=0.9,en;q=0.8"},
                     timeout=15)
        m = _SSS_TT_RE.search(home.text)
        if home.status_code != 200 or not m:
            _fail("ssstik", "home non raggiungibile (Cloudflare)" if home.status_code == 403
                  else f"token non trovato nella home (HTTP {home.status_code})")
            return None
        headers = {"User-Agent": _SSS_UA, "Accept": "*/*", "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
                   "Content-Type": "application/x-www-form-urlencoded", "HX-Current-URL": SSSTIK + "/",
                   "HX-Request": "true", "HX-Target": "target", "HX-Trigger": "_gcaptcha_pt",
                   "Origin": SSSTIK, "Referer": SSSTIK + "/"}
        r = s.post(f"{SSSTIK}/abc?url=dl", headers=headers, data={"id": url, "locale": "en", "tt": m.group(1)},
                   timeout=25)
        text = r.text
        link = _SSS_LINK_RE.search(text) or _SSS_LINK2_RE.search(text)
        if r.status_code != 200:
            _fail("ssstik", f"richiesta rifiutata (HTTP {r.status_code})")
            return None
        if not link:
            _fail("ssstik", "nessun video nella risposta", hard=False)
            return None
        cap = _SSS_CAP_RE.search(text)
        title = unescape(re.sub(r"<[^>]+>", "", cap.group(1))).strip() if cap else ""
        vid = re.search(r"/video/(\d+)", url) or re.search(r"ssstik/(\d+)", link.group(1))
        return {"id": vid.group(1) if vid else None, "title": title, "images": [],
                "download_url": unescape(link.group(1)), "src": "ssstik"}
    except Exception as exc:  # noqa: BLE001
        _fail("ssstik", f"{type(exc).__name__}: {str(exc)[:150]}")
        return None
    finally:
        s.close()


# ─── tikdown.com: seconda fonte per i VIDEO ──────────────────────────────────

TIKDOWN = "https://tikdown.com"
_TD_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/157.0.0.0 Safari/537.36")


def tikdown(url: str) -> dict | None:
    """
    Video da tikdown.com: il token CSRF arriva come cookie dalla home (nuovo a ogni sessione).
    Il file vero è "previewUrl" (CDN TikTok); "v5Url" invece risponde con un JSON.
    """
    s = new_session()
    try:
        s.get(TIKDOWN + "/", headers={"User-Agent": _TD_UA}, timeout=15)
        tok = s.cookies.get("csrfToken")
        if not tok:
            _fail("tikdown", "token CSRF assente (home cambiata o bloccata)")
            return None
        r = s.post(f"{TIKDOWN}/api/extract.php", json={"url": url}, timeout=25,
                   headers={"User-Agent": _TD_UA, "Accept": "*/*", "Origin": TIKDOWN,
                            "Referer": TIKDOWN + "/", "X-CSRF-Token": tok})
        data = r.json() if "json" in (r.headers.get("Content-Type") or "") else {}
        res = data.get("result") or {}
        if not data.get("ok") or not res:
            code = data.get("error") or f"HTTP {r.status_code}"
            if code in ("VIDEO_NOT_FOUND",):                       # video rimosso: non è un guasto
                _fail("tikdown", "video non trovato", hard=False)
            elif code == "COOLDOWN":
                _fail("tikdown", "limite richieste (attesa di qualche secondo)")
            else:
                _fail("tikdown", f"risposta non valida ({code})")
            return None
        media = res.get("mediaItems") or []
        if any(m.get("type") == "image" for m in media):          # post con foto: lo gestisce tikwm
            return None
        items = [m for m in media if m.get("type") == "video"]
        sd = [m for m in items if m.get("task") == "download"]        # SD pronto (senza "render")
        link = next((m.get("previewUrl") for m in sd + items if m.get("previewUrl")), None) or res.get("previewUrl")
        if not link:
            _fail("tikdown", "nessun link al video nella risposta", hard=False)
            return None
        return {"id": str(res.get("id") or "") or None, "title": (res.get("description") or "").strip(),
                "images": [], "download_url": link, "src": "tikdown"}
    except Exception as exc:  # noqa: BLE001
        _fail("tikdown", f"{type(exc).__name__}: {str(exc)[:150]}")
        return None
    finally:
        s.close()


class TikTokDownloader:

    def __init__(self) -> None:
        self.s = new_session()

    def _call(self, path: str, data: dict, tries: int = 3, method: str = "post") -> dict:
        """
        Chiamata a tikwm rispettando il limite (1/s); riprova su limite o connessione caduta.
        Se risponde la protezione Cloudflare (403 "Just a moment…") non si riprova: non passerebbe comunque.
        """
        last: dict = {}
        for attempt in range(tries):
            _wait_turn()
            try:
                if method == "get":
                    r = self.s.get(f"{BASE}{path}", params=data, headers=_UA,
                                   timeout=15)
                else:
                    r = self.s.post(f"{BASE}{path}", headers=HEADERS, data={**data, "web": 1}, timeout=15)
                if r.status_code == 403 or "text/html" in r.headers.get("Content-Type", ""):
                    return {"code": -403, "msg": "protezione Cloudflare"}
                last = r.json()
            except (ValueError, OSError) as exc:             # JSON non valido o rete (requests deriva da OSError)
                last = {"code": -1, "msg": str(exc)}
            msg = str(last.get("msg", "")).lower()
            if last.get("code") == 0 or not ("limit" in msg or "frequen" in msg or "connection" in msg
                                             or "timed out" in msg or last.get("code") == -1 and not msg):
                return last
            time.sleep(1.2 * (attempt + 1))
        return last

    def _post(self, path: str, data: dict, tries: int = 3) -> dict:
        return self._call(path, data, tries)

    def _api(self, url: str) -> dict | None | bool:
        """
        API semplice di tikwm (GET /api/?url=…): risposta immediata, niente coda.
        dict = dettagli · False = TikTok dice che il video non esiste · None = non disponibile, prova altro.
        """
        data = self._call("/api/", {"url": url, "hd": 0}, method="get")
        if data.get("code") == 0 and isinstance(data.get("data"), dict):
            d = data["data"]
            return {"id": d.get("id"), "title": d.get("title", ""), "images": d.get("images") or [],
                    "download_url": d.get("play") or d.get("wmplay") or d.get("hdplay")}
        msg = str(data.get("msg", "")).lower()
        if "parsing is failed" in msg or "not exist" in msg or "deleted" in msg or "private" in msg:
            return False
        self._why = ("protezione Cloudflare" if data.get("code") == -403
                     else f"API: {msg[:120] or 'nessuna risposta'}")
        return None

    def _detail(self, url: str) -> dict | None | bool:
        quick = self._api(url)                              # 1) API semplice (v2.17.2: il metodo "task" ora è
        if quick is not None:                               #    dietro Cloudflare e restituisce 403)
            return quick
        data = self._post("/api/video/task/submit", {"url": url}, tries=1)
        if data.get("code") != 0:
            _fail("tikwm", getattr(self, "_why", "") or str(data.get("msg", ""))[:120])
            return None
        task = data.get("data") or {}
        if task.get("status") == 2 and task.get("detail"):
            return task["detail"]
        task_id = task.get("task_id")
        deadline = time.monotonic() + 30
        while task_id and time.monotonic() < deadline:
            time.sleep(1.5)
            res = self._post("/api/video/task/result", {"task_id": task_id})
            d = res.get("data") or {}
            if res.get("code") == 0 and d.get("status") == 2:
                return d.get("detail")
        _fail("tikwm", "elaborazione non completata in 30 s")
        return None

    def _serve_local(self, video_url: str, video_id: str) -> str | None:
        """Scarica il video e lo rende compatibile con iOS (H.264, pixel quadrati, faststart)."""
        out = temp_path(f"tt_{video_id}")
        if out.exists() and out.stat().st_size:
            return public_url(out)
        raw = temp_path(f"tt_{video_id}_raw")
        with session().get(video_url, stream=True, timeout=60, headers={"User-Agent": _SSS_UA}) as r:
            r.raise_for_status()
            stream_to_file(r, raw)
        with open(raw, "rb") as f:                            # niente HTML/JSON/vuoti spacciati per video
            kind = magic_kind(f.read(64))
        if kind != "video":
            raw.unlink(missing_ok=True)
            raise ValueError(f"il link non restituisce un video ({kind or 'vuoto'})")
        if make_compatible(raw, out):
            raw.unlink(missing_ok=True)
        else:
            raw.replace(out)
        return public_url(out)

    def _profile(self, url: str) -> Result:
        m = re.search(r"@([\w.]+)", url)
        if not m:
            return error()
        for _ in range(4):
            data = self._post("/api/user/posts", {"count": 1, "cursor": 0, "hd": 1, "unique_id": m.group(1)})
            if data.get("code") == -403:                  # dietro Cloudflare: il profilo non si può leggere
                _fail("tikwm", "profili: protezione Cloudflare")
                return error("nopost")
            videos = (data.get("data") or {}).get("videos") or []
            if data.get("code") == 0 and videos:
                author = videos[0]["author"]
                avatar = author["avatar"]
                return Result(avatar if avatar.startswith("http") else BASE + avatar, author.get("nickname", ""), URL)
            time.sleep(1.5)
        return error("nopost")

    def get_url(self, url: str) -> Result:
        fails: list = []
        tok = _FAILS.set(fails)
        try:
            res = self._get_url(url)
        finally:
            _FAILS.reset(tok)
        if fails:
            _report(fails, url, res)
        return res

    def _get_url(self, url: str) -> Result:
        try:
            if any(x in url for x in _NOT_POSTS) and "/video/" not in url:
                return error("nopost")
            if "@" in url and "/video/" not in url and "/photo/" not in url:
                return self._profile(url)

            full = expand(url)
            if full is None:                                  # porta alla home: rimosso o IP del server
                log.info("TikTok: il link corto porta alla home, lo passo così com'è ai servizi")
                full = url                                    # ssstik/tikdown/tikwm lo risolvono da soli
            url = normalize(full)
            detail = None
            extra = []                                        # fonti video ancora da provare
            if "/photo/" not in url:                          # video → ssstik, tikdown, poi tikwm
                extra = [ssstik, tikdown]
                while extra and not detail:
                    detail = extra.pop(0)(url)
            if not detail:
                extra = None                                  # da tikwm: nessuna altra fonte dopo
                detail = self._detail(url)
            if detail is False:                               # tikwm: link non valido o video rimosso
                alt = ytdlp_fetch(url, "TikTok")
                return alt if alt.ok else (alt if reason_of(alt) else error("unavailable"))
            if not detail:
                alt = ytdlp_fetch(url, "TikTok")              # riserva
                return alt if alt.ok or reason_of(alt) else error()
            caption = detail.get("title", "")

            if detail.get("images"):
                return from_links(detail["images"], caption)

            video = detail.get("download_url") or detail.get("play_url")
            if not video:
                return error()
            if video.startswith("/"):
                video = BASE + video

            # i video TikTok sono spesso H.265/HEVC o con proporzioni anomale: su iOS si vedono
            # deformati. Li passiamo sempre dal server per renderli compatibili.
            if CHECK_ONLY.get():                       # verifica: il link al video basta
                (_FAILS.get() if _FAILS.get() is not None else []).append(("*", "video", False))
                return Result(video, caption, URL)
            vid_id = str(detail.get("id") or "video")
            local = None
            while True:
                try:
                    local = self._serve_local(video, vid_id)
                    break
                except Exception as exc:  # noqa: BLE001
                    _fail(detail.get("src", "tikwm"), f"file non scaricabile ({str(exc)[:120]})")
                    if extra is None:
                        raise
                    other = None                              # link scaduto o rifiutato: fonte successiva
                    while extra and not other:
                        other = extra.pop(0)(url)
                    if not other:
                        other, extra = self._detail(url), None    # ultima: tikwm (se fallisce, errore)
                    detail = other if isinstance(other, dict) else detail
                    video = other.get("download_url") or other.get("play_url") if isinstance(other, dict) else None
                    if not video:
                        return error()
                    if video.startswith("/"):
                        video = BASE + video
            if local:
                (_FAILS.get() if _FAILS.get() is not None else []).append(("*", "video", False))
            return Result(local, caption, URL) if local else error()
        except Exception as exc:  # noqa: BLE001
            log.warning("TikTok: %s", exc, exc_info=True)
            return error()
        finally:
            self.s.close()

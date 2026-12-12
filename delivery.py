"""
Consegna dei contenuti su Telegram con messaggio di avanzamento.

Flusso: l'utente manda un link → il bot risponde subito con un messaggio "elaborazione"
(immagine + testo) che si aggiorna da solo (ricerca, download %, conversione %, coda, invio)
→ alla fine lo stesso messaggio si trasforma nel video/foto. In caso di errore diventa il
messaggio d'errore con il pulsante Segnala: l'utente è sempre aggiornato.
"""
from __future__ import annotations

import asyncio
import html
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import quote

from telegram import (
    InlineKeyboardButton, InlineKeyboardMarkup, InputFile, InputMediaAnimation, InputMediaDocument,
    InputMediaPhoto, InputMediaVideo, Message,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError

from core import db, errors
from core.captions import format_caption
from core.config import (
    MAX_DOWNLOAD_MB, MAX_UPLOAD_MB, PUBLIC_BASE_URL, ROOT, SHARE_HOURS, SHRINK_MAX_MINUTES, STORAGE_CHAT_ID,
    TEMP_DIR,
)
from core.http import session
from core.i18n import t
from core.platforms import BY_KEY, Platform
from core.teaser import make_teaser
from downloaders import ALBUM, ERROR, MEDIA, MP4, TEXT, URL, Result, local_path, magic_kind, reason_of, sniff_kind
from downloaders.base import extract_frame, probe, shrink, stream_to_file

log = logging.getLogger("bot.delivery")

MAX_BYTES = MAX_UPLOAD_MB * 1024 * 1024
PHOTO_MAX = 10 * 1024 * 1024                    # limite Telegram per le foto (oltre: documento)
ALBUM_GROUP_MAX = 45 * 1024 * 1024              # una richiesta a Telegram non può superare ~50 MB in totale
ALBUM_ITEM_MAX = 48 * 1024 * 1024
PLACEHOLDER = ROOT / "static" / "img" / "processing.mp4"      # animazione "Cerco il contenuto"
PLACEHOLDER_IMG = ROOT / "static" / "img" / "processing.jpg"  # riserva statica
_placeholder: dict[str, str] = {}                              # {"anim": file_id, "photo": file_id}
_placeholder_lock = asyncio.Lock()


async def placeholder_id(bot) -> str | None:
    """
    file_id dell'animazione di attesa: caricata una sola volta nella chat d'appoggio,
    poi riusata ovunque (chat, gruppi e messaggi inline) senza ricaricarla.
    """
    if "anim" in _placeholder:
        return _placeholder["anim"]
    async with _placeholder_lock:
        if "anim" in _placeholder:
            return _placeholder["anim"]
        stamp = str(int(PLACEHOLDER.stat().st_mtime)) if PLACEHOLDER.exists() else ""
        saved = await asyncio.to_thread(db.meta_get, "placeholder_anim", "")
        if saved and saved.startswith(stamp + ":"):
            _placeholder["anim"] = saved.split(":", 1)[1]
            return _placeholder["anim"]
        if not STORAGE_CHAT_ID or not PLACEHOLDER.exists():
            return None
        try:
            with PLACEHOLDER.open("rb") as f:
                m = await bot.send_animation(STORAGE_CHAT_ID, f, width=640, height=360, duration=2,
                                             disable_notification=True)
            _placeholder["anim"] = m.animation.file_id
            await asyncio.to_thread(db.meta_set, "placeholder_anim", f"{stamp}:{_placeholder['anim']}")
            try:
                await m.delete()
            except TelegramError:
                pass
            return _placeholder["anim"]
        except TelegramError as exc:
            log.warning("Animazione di attesa non caricata: %s", exc)
            return None


_SEND = {InputMediaVideo: ("send_video", "video"), InputMediaPhoto: ("send_photo", "photo"),
         InputMediaAnimation: ("send_animation", "animation"), InputMediaDocument: ("send_document", "document")}


class NotFound(Exception):
    pass


# ═════════════════════════════════════════════════════════════════════════════
# Messaggio di avanzamento
# ═════════════════════════════════════════════════════════════════════════════

class Progress:
    """
    Messaggio "in elaborazione" che si aggiorna da solo. È anche la callback che i downloader
    chiamano dai thread: progress("download", 42) → l'aggiornamento parte entro ~1,5 s.
    """
    STAGES = {"search": "bot.st_search", "download": "bot.st_download", "convert": "bot.st_convert",
              "compress": "bot.st_compress", "queue": "bot.st_queue", "upload": "bot.st_upload",
              "album": "bot.st_album", "preview": "bot.st_preview"}

    def __init__(self, msg: Message | None, lang: str, platform: Platform | None, *, bot=None,
                 inline_id: str | None = None):
        self.user_msg, self.lang, self.platform = msg, lang, platform
        self.bot = bot or (msg.get_bot() if msg else None)
        self.inline_id = inline_id          # messaggio inline (@bot link): si modifica per id
        self.m: Message | None = None
        self.stage, self.pct, self.extra = "search", None, {}
        self._shown = ""
        self._task: asyncio.Task | None = None
        self._stage_t0 = time.monotonic()
        self._eta: float | None = None          # ultima stima dei secondi mancanti
        self._eta_at = 0.0

    # chiamato anche dai thread: assegnazioni semplici, lette dal ticker
    def __call__(self, stage: str, pct: float | None = None, **extra) -> None:
        if stage != self.stage:
            self.extra = {}
            self._stage_t0, self._eta = time.monotonic(), None
        self.stage, self.pct = stage, (None if pct is None else max(0, min(100, int(pct))))
        if extra:
            self.extra = extra

    def _remaining(self) -> int | None:
        """
        Secondi mancanti alla fine della fase in corso, stimati dalla velocità reale
        (tempo trascorso / percentuale fatta) e smussati con la stima precedente,
        così il numero scende in modo regolare invece di saltare.
        """
        pct = self.pct
        if pct is None or pct < 3 or pct >= 100:
            return None
        now = time.monotonic()
        elapsed = now - self._stage_t0
        if elapsed < 2:                         # troppo presto per una stima sensata
            return None
        raw = elapsed * (100 - pct) / pct
        if self._eta is not None:
            prev = max(0.0, self._eta - (now - self._eta_at))
            raw = 0.5 * prev + 0.5 * raw
        self._eta, self._eta_at = raw, now
        return int(raw + 0.5)

    def _fmt_eta(self, sec: int) -> str:
        if sec < 5:
            return t(self.lang, "bot.eta_soon")
        if sec < 60:
            sec = (sec + 4) // 5 * 5            # arrotondato a 5 s: meno "nervoso"
            return t(self.lang, "bot.eta", time=f"{sec} s")
        m, s = divmod(sec, 60)
        return t(self.lang, "bot.eta", time=f"{m} min {s // 10 * 10:02d} s" if m < 10 else f"{m} min")

    def _render(self) -> str:
        head = f"{self.platform.name} · " if self.platform else ""
        text = head + t(self.lang, self.STAGES.get(self.stage, "bot.st_search"), **self.extra)
        if self.pct is not None:
            filled = round(self.pct / 10)
            text += f"\n{'▰' * filled}{'▱' * (10 - filled)} {self.pct}%"
            left = self._remaining()
            if left is not None:
                text += f"\n{self._fmt_eta(left)}"
        return text

    @property
    def inline(self) -> bool:
        return self.inline_id is not None

    async def start(self) -> None:
        caption = self._render()
        if self.inline:                         # il messaggio esiste già (risultato inline scelto)
            self._task = asyncio.create_task(self._ticker())
            return
        try:
            anim = await placeholder_id(self.bot)
            if anim:
                self.m = await self.user_msg.reply_animation(anim, caption=caption)
            elif "photo" in _placeholder:
                self.m = await self.user_msg.reply_photo(_placeholder["photo"], caption=caption)
            else:
                with PLACEHOLDER_IMG.open("rb") as f:
                    self.m = await self.user_msg.reply_photo(f, caption=caption)
                _placeholder["photo"] = self.m.photo[-1].file_id
        except TelegramError as exc:
            log.warning("Messaggio di avanzamento non inviato: %s", exc)
            return
        self._shown = caption
        self._task = asyncio.create_task(self._ticker())

    async def _edit_caption(self, text: str, markup=None, parse_html: bool = False) -> None:
        kw = {"caption": text, "reply_markup": markup, "parse_mode": ParseMode.HTML if parse_html else None}
        if self.inline:
            await self.bot.edit_message_caption(inline_message_id=self.inline_id, **kw)
        elif self.m:
            await self.m.edit_caption(**kw)

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(1.5)
            text = self._render()
            if text == self._shown or not (self.m or self.inline):
                continue
            try:
                await self._edit_caption(text)
                self._shown = text
            except RetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after))
            except BadRequest as exc:
                if "not modified" not in exc.message.lower():
                    log.info("Avanzamento non aggiornabile: %s", exc.message)
                    return
            except TelegramError:
                pass

    async def _stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _store(self, media):
        """
        I messaggi inline accettano solo URL o file_id: un file da caricare passa prima dalla
        chat d'appoggio (STORAGE_CHAT_ID), da lì si prende il file_id e il messaggio si cancella.
        """
        if isinstance(media.media, str):
            return media, None
        if not STORAGE_CHAT_ID:
            raise BadRequest("STORAGE_CHAT_ID/ADMIN_ID mancante: impossibile caricare file inline")
        method, attr = _SEND[type(media)]
        src = media.media
        upload = InputFile(src.input_file_content, filename=src.filename) if isinstance(src, InputFile) else src
        extra = {}
        if isinstance(media, InputMediaVideo):
            extra = {k: getattr(media, k, None) for k in ("width", "height", "duration")}
            extra = {k: v for k, v in extra.items() if v} | {"supports_streaming": True}
        stored = await getattr(self.bot, method)(STORAGE_CHAT_ID, upload, disable_notification=True, **extra)
        obj = getattr(stored, attr)
        file_id = obj[-1].file_id if isinstance(obj, (list, tuple)) else obj.file_id
        asyncio.create_task(_quiet_delete(stored))
        kw = {"caption": media.caption, "parse_mode": media.parse_mode}
        if isinstance(media, InputMediaVideo):
            kw["supports_streaming"] = True
        return type(media)(file_id, **kw), stored

    async def finish(self, media, markup=None) -> Message | None:
        """Trasforma il messaggio di avanzamento nel contenuto finale."""
        await self._stop()                    # niente aggiornamenti mentre il messaggio cambia tipo
        try:
            if self.inline:
                media, stored = await self._store(media)
                await self.bot.edit_message_media(inline_message_id=self.inline_id, media=media,
                                                  reply_markup=markup)
                return stored                                # contiene il file_id (per la cache)
            if not self.m:
                return None
            out = await self.m.edit_media(media=media, reply_markup=markup)
            return None if out is True else out
        except TelegramError:
            self._task = asyncio.create_task(self._ticker())  # tentativo fallito: si riprende ad aggiornare
            raise

    async def text(self, text: str, markup=None) -> None:
        """Risultato solo testo (o didascalia di un album)."""
        if self.inline:
            await self._stop()
            await self._edit_caption(text[:1024], markup, parse_html=True)
            return
        await self.remove()
        await self.user_msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                       disable_web_page_preview=True)

    async def remove(self) -> None:
        await self._stop()
        if self.m:
            try:
                await self.m.delete()
            except TelegramError:
                pass
            self.m = None

    async def fail(self, text: str, markup=None) -> None:
        await self._stop()
        try:
            if self.m or self.inline:
                await self._edit_caption(text, markup)
                return
        except TelegramError:
            pass
        if self.user_msg:
            try:
                await self.user_msg.reply_text(text, reply_markup=markup)
            except TelegramError:
                pass


class ChatTarget:
    """
    Fa le veci del messaggio dell'utente quando non c'è (es. rinvio di un link risolto):
    le risposte diventano normali messaggi nella chat.
    """

    def __init__(self, bot, chat_id):
        self.bot, self.chat_id = bot, int(chat_id)

    def get_bot(self):
        return self.bot

    async def reply_animation(self, animation, **kw):
        return await self.bot.send_animation(self.chat_id, animation, **kw)

    async def reply_photo(self, photo, **kw):
        return await self.bot.send_photo(self.chat_id, photo, **kw)

    async def reply_text(self, text, **kw):
        return await self.bot.send_message(self.chat_id, text, **kw)

    async def reply_media_group(self, media, **kw):
        return await self.bot.send_media_group(self.chat_id, media, **kw)

    async def reply_video(self, video, **kw):
        return await self.bot.send_video(self.chat_id, video, **kw)

    async def reply_document(self, document, **kw):
        return await self.bot.send_document(self.chat_id, document, **kw)


async def _quiet_delete(m: Message) -> None:
    try:
        await m.delete()
    except TelegramError:
        pass


# ═════════════════════════════════════════════════════════════════════════════
# Download
# ═════════════════════════════════════════════════════════════════════════════

def _real_type(head: bytes, ctype: str) -> str:
    """
    Content-Type affidabile: i proxy (es. threadsdown.to per Threads/Instagram) spesso mandano
    'application/octet-stream' o 'video/mp4' anche per le foto. Vincono i primi byte del file.
    """
    kind = magic_kind(head)
    if kind == "photo":
        return ctype if ctype.lower().startswith("image/") and "gif" not in ctype.lower() else "image/jpeg"
    if kind == "animation":
        return "image/gif"
    if kind == "video":
        return ctype if ctype.lower().startswith("video/") else "video/mp4"
    return ctype


def _not_media(head: bytes, ctype: str) -> bool:
    """JSON, HTML o testo arrivati al posto del file (servizio cambiato, errore, pagina di login)."""
    if magic_kind(head):
        return False
    c = (ctype or "").lower()
    start = head.lstrip()[:1]
    return any(x in c for x in ("json", "html", "text/", "xml")) or start in (b"{", b"[", b"<")


def fetch_bytes(url: str, limit: int = MAX_BYTES) -> tuple[bytes, str] | None:
    try:
        with session().get(url, stream=True, timeout=60) as r:
            if r.status_code != 200 or int(r.headers.get("Content-Length") or 0) > limit:
                return None
            buf = bytearray()
            for chunk in r.iter_content(1 << 16):
                buf += chunk
                if len(buf) > limit:
                    return None
            ctype = _real_type(bytes(buf[:64]), r.headers.get("Content-Type", ""))
            if _not_media(bytes(buf[:64]), ctype):
                log.warning("Non è un media (%s): %s", ctype, url[:80])
                return None
            return bytes(buf), ctype
    except Exception as exc:  # noqa: BLE001
        log.warning("Download fallito %s: %s", url[:80], exc)
        return None


def download_to_file(url: str) -> Path | None | bool:
    """Path se ok, False se supera MAX_DOWNLOAD_MB, None se errore."""
    limit = MAX_DOWNLOAD_MB * 1024 * 1024
    path = TEMP_DIR / f"dl_{secrets.token_hex(6)}.mp4"
    try:
        with session().get(url, stream=True, timeout=60) as r:
            if r.status_code != 200:
                return None
            if int(r.headers.get("Content-Length") or 0) > limit:
                return False
            stream_to_file(r, path, limit)
        with path.open("rb") as f:
            head = f.read(64)
        if _not_media(head, r.headers.get("Content-Type", "")):
            log.warning("Non è un media (%s): %s", r.headers.get("Content-Type", ""), url[:80])
            path.unlink(missing_ok=True)
            return None
        return path
    except OverflowError:
        path.unlink(missing_ok=True)
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("Download video fallito %s: %s", url[:80], exc)
        path.unlink(missing_ok=True)
        return None


def _file_items(m: Message | list[Message] | None) -> list[dict]:
    """file_id dei media inviati, per la cache."""
    out = []
    for x in (m if isinstance(m, list) else [m] if m else []):
        if x.video:
            out.append({"t": "video", "id": x.video.file_id})
        elif x.animation:
            out.append({"t": "animation", "id": x.animation.file_id})
        elif x.photo:
            out.append({"t": "photo", "id": x.photo[-1].file_id})
        elif x.document:
            out.append({"t": "document", "id": x.document.file_id})
    return out


_INPUT = {"video": InputMediaVideo, "photo": InputMediaPhoto, "animation": InputMediaAnimation,
          "document": InputMediaDocument}


def _input(kind: str, media, caption: str | None = None, **extra):
    cls = _INPUT[kind]
    kw = {"caption": caption or None, "parse_mode": ParseMode.HTML}
    if kind == "video":
        kw["supports_streaming"] = True
    return cls(media, **kw, **{k: v for k, v in extra.items() if v})


# ═════════════════════════════════════════════════════════════════════════════
# Consegna
# ═════════════════════════════════════════════════════════════════════════════

class Delivery:
    retry = False            # True: in caso di errore generico si promette un nuovo tentativo automatico
    retry_promised = False   # diventa True se la promessa è stata fatta (il chiamante pianifica il tentativo)

    def __init__(self, msg: Message, progress: Progress, lang: str, platform: Platform | None, url: str,
                 header: str, ok_kb, ko_kb):
        self.msg, self.p, self.lang, self.platform, self.url = msg, progress, lang, platform, url
        self.header, self.ok_kb, self.ko_kb = header, ok_kb, ko_kb
        self.raw_caption: str | None = None

    def caption(self, limit: int = 1024) -> str:
        return format_caption(self.raw_caption, self.platform, self.url, self.header, t(self.lang, "bot.more"),
                              limit=limit)

    # ── da cache: reinvio istantaneo ──
    async def from_cache(self, hit: dict) -> bool:
        self.raw_caption = hit.get("caption")
        if hit.get("platform") in BY_KEY:
            self.platform = BY_KEY[hit["platform"]]
        items = hit["items"]
        try:
            self.p("upload")
            if len(items) == 1:
                it = items[0]
                await self.p.finish(_input(it["t"], it["id"], self.caption()), self.ok_kb)
            else:
                await self._send_album_ids(items)
            return True
        except TelegramError as exc:
            log.info("Cache non valida per %s (%s): la rigenero", self.url, exc)
            await asyncio.to_thread(db.cache_drop, self.url)
            return False

    async def _send_album_ids(self, items: list[dict]) -> None:
        if self.p.inline:                       # inline: un solo media + pulsante per l'album completo
            it = items[0]
            await self.p.finish(_input(it["t"], it["id"], self.caption()), self._album_kb(len(items)))
            return
        group = [_input(it["t"], it["id"]) for it in items]
        for i in range(0, len(group), 10):
            await self.msg.reply_media_group(media=group[i:i + 10])
        await self.p.text(self.caption() or self.header or "🔗", self.ok_kb)

    def _album_kb(self, n: int):
        """Tastiera del messaggio inline di un album: apre tutti gli elementi sul sito."""
        rows = [list(r) for r in (self.ok_kb.inline_keyboard if self.ok_kb else [])]
        link = f"{PUBLIC_BASE_URL}/d?url={quote(self.url, safe='')}&lang={self.lang}"
        return InlineKeyboardMarkup([[InlineKeyboardButton(t(self.lang, "bot.btn_album_all", n=n), url=link)]] + rows)

    # ── consegna di un risultato del downloader ──
    async def deliver(self, result: Result) -> bool:
        media, self.raw_caption, kind = result
        try:
            if kind == ERROR or (media is None and kind != TEXT):
                raise NotFound
            if kind == TEXT:
                await self.p.text(self.caption(1024 if self.p.inline else 4096) or self.url, self.ok_kb)
                return True
            if kind in (URL, MP4) and isinstance(media, str):
                sent = await self._single(media)
                if sent:
                    await asyncio.to_thread(db.cache_put, self.url, _file_items(sent), self.raw_caption,
                                            self.platform.key if self.platform else "")
                return True
            if kind in (ALBUM, MEDIA) and isinstance(media, list):
                sent = await self._album(media, as_documents=(kind == MEDIA))
                await asyncio.to_thread(db.cache_put, self.url, _file_items(sent), self.raw_caption,
                                        self.platform.key if self.platform else "")
                return True
            raise NotFound
        except Exception as exc:  # noqa: BLE001
            if not isinstance(exc, NotFound):
                errors.record("bot", exc, place=f"invio {kind}", stage=self.p.stage, url=self.url,
                              platform=self.platform.key if self.platform else None)
            why = reason_of(result)                             # storia, privato, rimosso, profilo, diretta
            if why:
                await self.p.fail(t(self.lang, f"bot.nf_{why}"))
            else:
                text = t(self.lang, "bot.not_found")
                if self.retry:                                  # errore generico: spesso è temporaneo
                    text += "\n\n" + t(self.lang, "bot.retry_soon")
                    self.retry_promised = True
                await self.p.fail(text, self.ko_kb)
            return False

    async def _single(self, url: str) -> Message | None:
        path = local_path(url)
        if path:
            return await self._video_file(path)

        kind = await asyncio.to_thread(sniff_kind, url)          # le foto non diventano più video
        self.p("upload")
        try:                                                    # 1) Telegram scarica dall'URL (veloce)
            return await self.p.finish(_input(kind, url, self.caption()), self.ok_kb)
        except BadRequest as exc:
            log.info("Invio via URL fallito (%s): lo carico dal server", exc.message)

        if kind == "video":                                     # 2) scarico io e, se serve, comprimo
            self.p("download", 0)
            got = await asyncio.to_thread(download_to_file, url)
            if got is False:
                return await self._teaser(None, None)
            if got is None:
                raise NotFound
            with got.open("rb") as f:                           # rete di sicurezza: era un'immagine?
                real = magic_kind(f.read(64))
            if real in ("photo", "animation"):
                content = got.read_bytes()
                got.unlink(missing_ok=True)
                if real == "photo" and len(content) > PHOTO_MAX:
                    real = "document"
                self.p("upload")
                return await self.p.finish(_input(real, content, self.caption()), self.ok_kb)
            return await self._video_file(got)

        self.p("download", 0)                                   # foto / gif
        data = await asyncio.to_thread(fetch_bytes, url, MAX_BYTES)
        if not data:
            raise NotFound
        content, ctype = data
        if ctype.startswith("video/"):
            kind = "video"
        elif kind == "photo" and len(content) > PHOTO_MAX:
            kind = "document"
        self.p("upload")
        return await self.p.finish(_input(kind, content, self.caption()), self.ok_kb)

    async def _upload_video(self, path: Path) -> Message | None:
        info = await asyncio.to_thread(probe, path)             # dimensioni esatte → niente video deformati su iOS
        self.p("upload")
        with path.open("rb") as f:
            return await self.p.finish(
                _input("video", f, self.caption(), width=info.get("width"), height=info.get("height"),
                       duration=info.get("duration")), self.ok_kb)

    async def _video_file(self, path: Path) -> Message | None:
        """Sotto il limite: upload. Troppo grande ma breve: compressione. Lungo: anteprima + link."""
        if path.stat().st_size <= MAX_BYTES:
            sent = await self._upload_video(path)
            path.unlink(missing_ok=True)
            return sent
        info = await asyncio.to_thread(probe, path)
        if (info.get("duration") or 0) <= SHRINK_MAX_MINUTES * 60:
            self.p("compress", 0, mb=int(path.stat().st_size / 1e6))
            small = path.with_name(path.stem + "_tg.mp4")
            if await asyncio.to_thread(shrink, path, small, MAX_BYTES - 1024 * 1024, info):
                sent = await self._upload_video(small)
                small.unlink(missing_ok=True)
                path.unlink(missing_ok=True)
                return sent
        await self._teaser(path, info)
        return None                                             # il teaser non va in cache (il link scade)

    async def _album(self, urls: list[str], as_documents: bool) -> list[Message]:
        if self.p.inline:                       # inline: niente album → primo elemento + link a tutti
            total = len(urls)
            self.p("download", 0)
            res = await asyncio.to_thread(fetch_bytes, urls[0])
            if not res:
                raise NotFound
            content, ctype = res
            kind = "photo" if ctype.startswith("image/") and "gif" not in ctype else "video"
            if kind == "photo" and len(content) > PHOTO_MAX:
                kind = "document"
            self.p("upload")
            await self.p.finish(_input(kind, content, self.caption()), self._album_kb(total))
            return []                           # non va in cache: sarebbe un album incompleto
        n, done = len(urls), [0]
        self.p("album", 0, n=n)

        def get(u: str):
            res = fetch_bytes(u)
            done[0] += 1
            self.p("album", done[0] * 100 / n, n=n)
            return res

        results = await asyncio.gather(*(asyncio.to_thread(get, u) for u in urls))
        items: list[tuple[object, int, str, bytes]] = []       # (InputMedia, byte, tipo, contenuto)
        too_big = 0
        for i, res in enumerate(results):
            if not res:
                continue
            content, ctype = res
            if len(content) > ALBUM_ITEM_MAX:                   # da solo supera il limite di Telegram
                too_big += 1
                continue
            is_photo = ctype.startswith("image/") and "gif" not in ctype
            if as_documents or (is_photo and len(content) > PHOTO_MAX):
                ext = "gif" if "gif" in ctype else "jpg" if ctype.startswith("image/") else "mp4"
                items.append((InputMediaDocument(content, filename=f"media_{i + 1}.{ext}"), len(content), "document", content))
            elif is_photo:
                items.append((InputMediaPhoto(content), len(content), "photo", content))
            else:
                items.append((InputMediaVideo(content, supports_streaming=True), len(content), "video", content))
        if not items and not too_big:
            raise NotFound
        self.p("upload")
        sent: list[Message] = []
        # Telegram rifiuta le richieste oltre ~50 MB ("Request Entity Too Large"): gruppi da max 10
        # elementi E max ALBUM_GROUP_MAX byte; i documenti non si mescolano con foto/video.
        group: list[tuple[object, int, str, bytes]] = []
        groups: list[list] = []
        for it in items:
            mixed = group and ((it[2] == "document") != (group[0][2] == "document"))
            if group and (len(group) == 10 or sum(x[1] for x in group) + it[1] > ALBUM_GROUP_MAX or mixed):
                groups.append(group)
                group = []
            group.append(it)
        if group:
            groups.append(group)
        for grp in groups:
            if len(grp) == 1:                                   # un album vuole almeno 2 elementi
                _, _, kind, content = grp[0]
                send = {"photo": self.msg.reply_photo, "video": self.msg.reply_video,
                        "document": self.msg.reply_document}[kind]
                sent.append(await send(content))
            else:
                sent += list(await self.msg.reply_media_group(media=[x[0] for x in grp]))
        text = self.caption() or self.header or "🔗"
        kb = self.ok_kb
        if too_big:                                             # i più pesanti si aprono dal sito
            kb = self._album_kb(len(urls))
        await self.p.text(text, kb)
        return sent

    async def _teaser(self, path: Path | None, info: dict | None) -> None:
        """Video troppo grande: immagine accattivante con testo e pulsanti Guarda / Scarica / Originale."""
        lang, platform = self.lang, self.platform
        self.p("preview")
        info = info or {}
        token = secrets.token_urlsafe(8).replace("-", "x").replace("_", "y")
        frame = None
        if path:                                                # il file resta per SHARE_HOURS ore
            shared = TEMP_DIR / f"share_{token}.mp4"
            path.replace(shared)
            frame = TEMP_DIR / f"share_{token}.jpg"
            if not await asyncio.to_thread(extract_frame, shared, frame):
                frame = None
            size_mb = shared.stat().st_size / 1e6
            buttons = [[InlineKeyboardButton(t(lang, "bot.btn_watch"), url=f"{PUBLIC_BASE_URL}/v/{shared.name}?lang={lang}"),
                        InlineKeyboardButton(t(lang, "bot.btn_download"), url=f"{PUBLIC_BASE_URL}/v/{shared.name}?dl=1")],
                       [InlineKeyboardButton(t(lang, "bot.btn_original"), url=self.url)]]
            intro = t(lang, "bot.big_text", hours=SHARE_HOURS)
        else:
            size_mb = 0
            watch = f"{PUBLIC_BASE_URL}/d?url={quote(self.url, safe='')}&lang={lang}"
            buttons = [[InlineKeyboardButton(t(lang, "bot.btn_watch"), url=watch),
                        InlineKeyboardButton(t(lang, "bot.btn_original"), url=self.url)]]
            intro = t(lang, "bot.big_text_nofile")

        teaser = TEMP_DIR / f"teaser_{token}.jpg"
        try:
            await asyncio.to_thread(make_teaser, teaser, frame, t(lang, "bot.teaser_cta"),
                                    int(info.get("duration") or 0), size_mb,
                                    platform.name if platform else "", platform.color if platform else "#6d4aff")
            image = teaser
        except Exception as exc:  # noqa: BLE001 — senza Pillow: fotogramma semplice
            log.warning("Anteprima non generata: %s", exc)
            image = frame if frame and frame.exists() else None
        head = f"<b>{html.escape(intro)}</b>"
        body = self.caption(1024 - len(intro) - 10)
        text = f"{head}\n\n{body}" if body else head
        markup = InlineKeyboardMarkup(buttons)
        if image:
            with image.open("rb") as f:
                await self.p.finish(InputMediaPhoto(f, caption=text, parse_mode=ParseMode.HTML), markup)
        else:
            await self.p.text(text, markup)
        teaser.unlink(missing_ok=True)

"""
Social Media Downloader Bot (mascotte: Grabbit 🐰) — v2 (python-telegram-bot 21+/22, asyncio)

Novità principali rispetto alla v1:
  • asincrono con update concorrenti: più utenti scaricano in parallelo
  • scrittura diretta su database (niente più POST HTTP al sito per ogni link)
  • niente TinyURL / getChat / foto profilo bloccanti per ogni messaggio
  • album scaricati in parallelo, fallback automatico URL → upload
  • caption in HTML (niente più errori di parsing Markdown)
  • /language: lingua scelta dall'utente, salvata nel DB, 9 lingue
"""
from __future__ import annotations

import asyncio
import html
import logging
import random
import re
import secrets
import time
import warnings
from datetime import date, datetime, time as dtime
from zoneinfo import ZoneInfo

from dateutil.easter import easter
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultCachedDocument,
    InlineQueryResultArticle,
    LinkPreviewOptions,
    InlineQueryResultCachedGif,
    InlineQueryResultCachedMpeg4Gif,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InputTextMessageContent,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    InlineQueryHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from core import __version__
from core import admins, avatars, db, errors, maintenance, news, quota, resend, singleton
from core import recheck as recheck_core
from core.captions import format_caption, plain
from core.config import (
    ADMIN_ID, DONATE_URL, MAX_PARALLEL_PER_USER, PUBLIC_BASE_URL, RETENTION_DAYS, SHARE_HOURS, TEMP_DIR, TIMEZONE, TOKEN,
)
from core.http import session
from core.i18n import lang_name, languages, normalize, supported, t
from core.platforms import BY_KEY, PLATFORMS, Platform, detect, extract_url
from downloaders import ERROR, download
from delivery import ChatTarget, Delivery, Progress, placeholder_id
from downloaders.base import PROGRESS, encoder_label

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)   # niente log a ogni esecuzione dei job
errors.install_logging()                                    # WARNING/ERROR anche in errors.db
# Il ConversationHandler admin usa volutamente per_message=False (stato per utente, non per messaggio)
warnings.filterwarnings("ignore", message=r".*per_message=False.*", category=PTBUserWarning)
log = logging.getLogger("bot")

TZ = ZoneInfo(TIMEZONE)
SHORTENERS = ("tinyurl.com", "bit.ly", "t.co", "goo.gl", "cutt.ly", "is.gd")
ROTATION_GROUPS = 4
CHOOSING_USER, TYPING_MESSAGE, CONFIRMATION = range(3)

# cache in memoria della lingua scelta (evita una query per ogni messaggio)
_lang_cache: dict[str, str | None] = {}


# ─── Lingua ──────────────────────────────────────────────────────────────────

async def chat_lang(update: Update) -> str:
    chat_id = str(update.effective_chat.id) if update.effective_chat else ""
    if chat_id and chat_id not in _lang_cache:
        _lang_cache[chat_id] = await asyncio.to_thread(db.get_user_lang, chat_id)
    chosen = _lang_cache.get(chat_id)
    if chosen and supported(chosen):
        return chosen
    user = update.effective_user
    return normalize(user.language_code if user else None)


async def user_lang(user) -> str:
    """Lingua per gli update senza chat (inline): quella scelta nella chat privata col bot."""
    uid = str(user.id) if user else ""
    if uid and uid not in _lang_cache:
        _lang_cache[uid] = await asyncio.to_thread(db.get_user_lang, uid)
    chosen = _lang_cache.get(uid)
    return chosen if chosen and supported(chosen) else normalize(user.language_code if user else None)


def platforms_list() -> str:
    return "\n".join(f"• {p.name}" for p in PLATFORMS)


# ─── Utility di invio ────────────────────────────────────────────────────────

def _resolve_short(url: str) -> str:
    try:
        return session().head(url, allow_redirects=True, timeout=8).url
    except Exception:  # noqa: BLE001
        return url


def _keyboards(lang: str, url: str, request_id: int):
    row = [InlineKeyboardButton("🔗", url=url)]
    if random.random() < 0.5:
        row.insert(0, InlineKeyboardButton("💲", url=DONATE_URL))
    ok = InlineKeyboardMarkup([row])
    ko = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗", url=url)],
        [InlineKeyboardButton(t(lang, "bot.btn_report"), callback_data=f"rep|{request_id}")],
    ])
    return ok, ko


async def _fetch_avatar(bot, chat_id: int) -> str:
    """Foto direttamente da Telegram: getUserProfilePhotos (utenti) o getChat (gruppi) → base64 nel DB."""
    raw = None
    try:
        if chat_id > 0:
            photos = await bot.get_user_profile_photos(chat_id, limit=1)
            if photos.total_count and photos.photos:
                sizes = photos.photos[0]
                size = next((p for p in sizes if p.width >= avatars.SIZE), sizes[-1])
                raw = bytes(await (await size.get_file()).download_as_bytearray())
        else:
            full = await bot.get_chat(chat_id)
            if full.photo:
                raw = bytes(await (await bot.get_file(full.photo.small_file_id)).download_as_bytearray())
    except RetryAfter:
        raise
    except TelegramError as exc:
        log.debug("Foto profilo %s: %s", chat_id, exc)
    return await asyncio.to_thread(avatars.save, chat_id, raw)


async def _cache_avatar(context: ContextTypes.DEFAULT_TYPE, user, chat=None) -> None:
    """
    Foto profilo quando la persona scarica (chat private: l'utente, gruppi: la foto del gruppo).
    Al massimo un controllo al giorno; se Telegram non la restituisce resta quella salvata.
    """
    target = chat if chat and chat.type != ChatType.PRIVATE else user
    if not target or await asyncio.to_thread(db.avatar_checked_within, target.id, 1):
        return
    try:
        await _fetch_avatar(context.bot, target.id)
    except RetryAfter:
        pass


async def avatars_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Recupera in sottofondo le foto mancanti di tutti gli utenti già noti (non solo di chi scarica),
    piano piano per non disturbare Telegram. Chi ha la foto nascosta ai bot (privacy) resta con le iniziali.
    """
    got = 0
    for cid in await asyncio.to_thread(db.avatar_missing, 30):
        try:
            got += await _fetch_avatar(context.bot, int(cid)) == "updated"
        except RetryAfter as exc:
            log.info("Foto profilo: pausa di %ss richiesta da Telegram", exc.retry_after)
            return
        except (ValueError, TelegramError):
            pass
        await asyncio.sleep(1)
    if got:
        log.info("Foto profilo recuperate in sottofondo: %d", got)


# ─── Handler principali ──────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lang = await chat_lang(update)
    await update.effective_message.reply_text(
        t(lang, "bot.welcome", platforms=platforms_list(), bot=context.bot.username),
        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
    )


async def help_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    lang = await chat_lang(update)
    await update.effective_message.reply_text(t(lang, "bot.help"), parse_mode=ParseMode.HTML)


async def version_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    lang = await chat_lang(update)
    await update.effective_message.reply_text(t(lang, "bot.version", version=__version__),
                                              parse_mode=ParseMode.HTML)


def _d(dt) -> str:
    return dt.strftime("%d/%m/%Y")


def _quota_texts(lang: str, st: dict) -> dict:
    return {"period": t(lang, f"bot.period_{st['period']}"), "reset": _d(st["reset"]), "limit": st["limit"]}


async def quota_block(user, lang: str):
    """(testo, tastiera) se l'utente ha finito i download gratuiti, altrimenti None."""
    if not user:
        return None
    st = await asyncio.to_thread(quota.status, user.id)
    if st["allowed"]:
        return None
    cfg = await asyncio.to_thread(quota.settings)
    amount = quota.fmt_amount(cfg["amount"], lang)
    page = quota.donate_page(user.id, lang)
    text = t(lang, "bot.limit_reached", amount=amount, days=cfg["days"], code=quota.code(user.id), page=page,
             **_quota_texts(lang, st))
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(t(lang, "bot.btn_donate_amount", amount=amount), url=quota.paypal_url(cfg))],
        [InlineKeyboardButton(t(lang, "bot.btn_donated"), callback_data="don|claim")],
    ])
    return text, kb


def _donate_preview(user=None, lang: str = "") -> LinkPreviewOptions:
    """Anteprima grande del link alla pagina donazione presente nel testo (si vede subito l'importo)."""
    return LinkPreviewOptions(prefer_large_media=True)


async def _send_limit(msg, text: str, markup, user, lang: str) -> None:
    """
    Messaggio "download gratuiti finiti". Telegram può rifiutare l'anteprima (Webpage_url_invalid:
    sito non raggiungibile, porta non standard, certificato scaduto): in quel caso il messaggio
    parte lo stesso, senza anteprima. Prima l'utente non riceveva nulla.
    """
    try:
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                             link_preview_options=_donate_preview(user, lang))
    except BadRequest as exc:
        if "webpage" not in exc.message.lower() and "url" not in exc.message.lower():
            raise
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                             link_preview_options=LinkPreviewOptions(is_disabled=True))


async def usage_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    lang = await chat_lang(update)
    user = update.effective_user
    st = await asyncio.to_thread(quota.status, user.id)
    if st["supporter_until"]:
        text = t(lang, "bot.usage_unlimited", until=_d(st["supporter_until"]))
    elif st["unlimited"]:
        text = t(lang, "bot.usage_free")
    else:
        text = t(lang, "bot.usage_status", used=min(st["used"], st["limit"]), **_quota_texts(lang, st))
    block = await quota_block(user, lang)
    if block:
        await _send_limit(update.effective_message, block[0], block[1], user, lang)
        return
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML,
                                              link_preview_options=LinkPreviewOptions(is_disabled=True))


async def _usage_hint(msg, user, lang: str) -> None:
    """Avviso gentile quando restano 5 o 1 download gratuiti (solo chat private)."""
    st = await asyncio.to_thread(quota.status, user.id)
    if not st["unlimited"] and st["left"] in (5, 1):
        try:
            await msg.reply_text(t(lang, "bot.usage_low", left=st["left"], **_quota_texts(lang, st)),
                                 parse_mode=ParseMode.HTML, disable_notification=True)
        except TelegramError:
            pass


async def privacy_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    lang = await chat_lang(update)
    q = f"?lang={lang}"
    await update.effective_message.reply_text(
        t(lang, "bot.legal", privacy=f"{PUBLIC_BASE_URL}/privacy{q}", terms=f"{PUBLIC_BASE_URL}/terms{q}"),
        parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def deletedata_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    lang = await chat_lang(update)
    await update.effective_message.reply_text(t(lang, "bot.delete_confirm"), reply_markup=InlineKeyboardMarkup([[
        InlineKeyboardButton(t(lang, "bot.btn_delete_yes"), callback_data="del|yes"),
        InlineKeyboardButton(t(lang, "bot.btn_cancel"), callback_data="del|no"),
    ]]))


async def language_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    lang = await chat_lang(update)
    langs = languages()
    buttons = [InlineKeyboardButton(f"{flag} {name}" + (" ✓" if code == lang else ""),
                                    callback_data=f"lang|{code}") for code, name, flag in langs]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    await update.effective_message.reply_text(t(lang, "bot.lang_choose"),
                                              reply_markup=InlineKeyboardMarkup(rows))


_active: dict[int, int] = {}          # download in corso per utente


def maintenance_text(lang: str, platform: Platform, m: dict) -> str:
    general = maintenance.ALL in maintenance.state()
    text = t(lang, "bot.maintenance_all" if general else "bot.maintenance", platform=platform.name)
    if m.get("note"):
        text += "\n\n💬 " + html.escape(m["note"])
    when = maintenance.until_label(m)
    if when:
        text += "\n" + t(lang, "bot.maintenance_until", when=when)
    return text


async def link_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not msg.text:
        return
    url = extract_url(msg.text)
    if not url:
        return

    chat = update.effective_chat
    user = update.effective_user
    is_group = chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
    lang = await chat_lang(update)

    if any(s in url for s in SHORTENERS):
        url = await asyncio.to_thread(_resolve_short, url)

    platform = detect(url)
    if not platform:
        if not is_group:
            await msg.reply_text(t(lang, "bot.unsupported", platforms=", ".join(p.name for p in PLATFORMS)))
        return

    m = await asyncio.to_thread(maintenance.blocked, platform.key)
    if m:                                                      # piattaforma in manutenzione: niente download
        await msg.reply_text(maintenance_text(lang, platform, m), parse_mode=ParseMode.HTML)
        name = (user.username or user.first_name or "") if user else ""
        await asyncio.to_thread(db.log_request, name, url, chat.id, (user.language_code if user else "") or "",
                                "maintenance", user.id if user else None)
        return

    block = await quota_block(user, lang)                      # download gratuiti finiti → donazione
    if block:
        await _send_limit(msg, block[0], block[1], user, lang)
        name = (user.username or user.first_name or "") if user else ""
        await asyncio.to_thread(db.log_request, name, url, chat.id, (user.language_code if user else "") or "",
                                "limit", user.id)
        return

    uid = user.id if user else chat.id
    if _active.get(uid, 0) >= MAX_PARALLEL_PER_USER:          # anti-spam: max N download insieme
        await msg.reply_text(t(lang, "bot.busy", n=MAX_PARALLEL_PER_USER))
        return
    _active[uid] = _active.get(uid, 0) + 1
    try:
        await _process_link(update, context, url, platform, lang, is_group)
    finally:
        _active[uid] -= 1
        if _active[uid] <= 0:
            _active.pop(uid, None)


async def _process_link(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, platform: Platform,
                        lang: str, is_group: bool) -> None:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    only_link = msg.text.strip() == url
    context.application.create_task(_cache_avatar(context, user, chat))

    progress = Progress(msg, lang, platform)
    await progress.start()                                     # risposta immediata: "sto elaborando…"

    name = (user.username or user.first_name or "") if user else ""
    log_name = f"{name} ({chat.title})" if is_group and chat.title else name
    ulang = (user.language_code if user else "") or ""
    header = ""
    if is_group and user:
        header = t(lang, "bot.sent_by", user=f'<a href="tg://user?id={user.id}">@{html.escape(name)}</a>')

    sent = await _fetch_and_deliver(msg, progress, url, platform, lang, header, log_name, chat.id, ulang,
                                    user.id if user else None)
    if sent and user and not is_group:
        context.application.create_task(_usage_hint(msg, user, lang))

    if sent and only_link:
        try:
            await msg.delete()
        except TelegramError:
            pass  # nei gruppi serve il permesso di admin


async def _fetch_and_deliver(msg, progress: Progress, url: str, platform: Platform, lang: str, header: str,
                             log_name: str, chat_id: int, user_lang: str, user_id=None) -> bool:
    """Cache → download → consegna. Comune a messaggi normali e messaggi inline (msg=None)."""
    sent = False
    token = PROGRESS.set(progress)                             # i downloader riferiscono l'avanzamento
    errors.CONTEXT.set({"url": url, "platform": platform.key, "chat": chat_id, "place": platform.key})
    try:
        hit = await asyncio.to_thread(db.cache_get, url)
        if hit:                                                # già inviato in passato → istantaneo
            log.info("%s → %s (cache)", platform.key, url)
            request_id = await asyncio.to_thread(db.log_request, log_name, url, chat_id, user_lang, "success", user_id)
            ok_kb, ko_kb = _keyboards(lang, url, request_id)
            sent = await Delivery(msg, progress, lang, platform, url, header, ok_kb, ko_kb).from_cache(hit)

        if not sent:
            log.info("%s → %s%s", platform.key, url, " (inline)" if progress.inline else "")
            progress("search")
            _, result = await asyncio.to_thread(download, url)
            status = "error" if result.kind == ERROR else "success"
            request_id = await asyncio.to_thread(db.log_request, log_name, url, chat_id, user_lang, status, user_id)
            ok_kb, ko_kb = _keyboards(lang, url, request_id)
            d = Delivery(msg, progress, lang, platform, url, header, ok_kb, ko_kb)
            d.retry = msg is not None and not progress.inline and _can_retry(chat_id, url)
            sent = await d.deliver(result)
            if not sent and status == "success":
                await asyncio.to_thread(db.set_request_status, request_id, "error")
            if not sent and d.retry_promised:
                _schedule_retry(chat_id, url, request_id)
    finally:
        PROGRESS.reset(token)
    return sent


# ─── Nuovo tentativo automatico dopo un errore ──────────────────────────────

RETRY_MIN, RETRY_MAX = 45, 300                   # attesa casuale: da 45 secondi a 5 minuti
_retry_pending: set[tuple[int, str]] = set()
APP: Application | None = None


def _can_retry(chat_id, url: str) -> bool:
    return APP is not None and (int(chat_id), url) not in _retry_pending


def _schedule_retry(chat_id, url: str, request_id: int) -> None:
    """Pianifica un solo nuovo tentativo dopo un'attesa casuale (al massimo 5 minuti)."""
    if APP is None:
        return
    key = (int(chat_id), url)
    _retry_pending.add(key)
    delay = random.uniform(RETRY_MIN, RETRY_MAX)
    APP.job_queue.run_once(retry_job, delay, data={"chat": int(chat_id), "url": url, "rid": request_id},
                           name=f"retry-{chat_id}-{request_id}")
    log.info("Nuovo tentativo tra %ds: %s", delay, url)


async def retry_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Riprova in silenzio (senza scaricare tutto). Se ora funziona, il link entra nella coda di rinvio:
    resend_job lo scarica e lo manda in chat con "✅ Il link che prima non funzionava ora va!".
    Se fallisce ancora non si disturba l'utente: ci penserà il ricontrollo delle 08/16/00.
    """
    from downloaders.base import check_download
    data = context.job.data
    _retry_pending.discard((data["chat"], data["url"]))
    platform = detect(data["url"])
    if not platform or await asyncio.to_thread(maintenance.blocked, platform.key):
        return
    try:
        _, res = await asyncio.to_thread(check_download, data["url"])
    except Exception:  # noqa: BLE001
        return
    if res.kind == ERROR or not (res.url or res.kind == "text"):
        log.info("Nuovo tentativo fallito: %s", data["url"])
        return
    queued = await asyncio.to_thread(resend.enqueue_url, data["url"], data["rid"])
    await asyncio.to_thread(db.set_request_status, data["rid"], "success")
    log.info("Nuovo tentativo riuscito (%d in coda): %s", queued, data["url"])


# ─── Ricontrollo automatico 08:00 · 16:00 · 00:00 ───────────────────────────

async def recheck_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ricontrolla tutti i link in errore del database in un thread (stesso motore del tasto nel gestionale)."""
    loop = asyncio.get_running_loop()
    bot = context.bot

    def done(summary: dict) -> None:
        log.info("Ricontrollo automatico: %s/%s riparati, %s rinviati", summary.get("fixed"), summary.get("done"),
                 summary.get("resent"))
        if summary.get("fixed"):
            text = (f"🔄 <b>Ricontrollo automatico</b>\n{summary['fixed']} link su {summary['done']} tornati a funzionare"
                    f" · {summary.get('resent', 0)} rinviati agli utenti")
            asyncio.run_coroutine_threadsafe(_to_admins(bot, text), loop)

    res = await asyncio.to_thread(recheck_core.start, 0, "automatico", done)
    log.info("Ricontrollo automatico: %s", f"{res['total']} link" if res.get("ok") else res.get("error"))


async def _donation_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """don|claim (utente: «Ho donato») · don|ok|<id> / don|no|<id> (admin: conferma o rifiuta)."""
    q, user = update.callback_query, update.effective_user
    parts = data.split("|")
    if parts[1] == "claim":
        lang = await user_lang(user)
        name = user.username or user.first_name or str(user.id)
        cid = await asyncio.to_thread(quota.claim, user.id, name, lang)
        await q.answer()
        if cid is None:
            await context.bot.send_message(user.id, t(lang, "bot.donation_already"))
            return
        await context.bot.send_message(user.id, t(lang, "bot.donation_pending"))
        cfg = await asyncio.to_thread(quota.settings)
        st = await asyncio.to_thread(quota.status, user.id)
        handle = f"@{user.username}" if user.username else html.escape(user.first_name or "")
        await _to_admins(
            context.bot,
            f"💛 <b>Donazione da verificare</b>\n\n{handle} · <code>{user.id}</code>\n"
            f"Codice nella nota PayPal: <code>{quota.code(user.id)}</code>\n"
            f"Importo atteso: {quota.fmt_amount(cfg['amount'])} € · usati {st['used']}/{st['limit']}",
            InlineKeyboardMarkup([[
                InlineKeyboardButton(f"✅ Sblocca {cfg['days']} gg", callback_data=f"don|ok|{cid}"),
                InlineKeyboardButton("❌ Non trovata", callback_data=f"don|no|{cid}")]]))
        return
    if not user or not admins.is_telegram_admin(user.id) or len(parts) < 3:
        await q.answer()
        return
    res = await asyncio.to_thread(quota.resolve, int(parts[2]), parts[1] == "ok")
    if not res:
        await q.answer("Già gestita", show_alert=False)
        return
    await q.answer("Fatto")
    await _notify_donation(context.bot, res)
    try:
        await q.edit_message_text(q.message.text_html + ("\n\n✅ <b>Sbloccato</b>" if res["status"] == "ok"
                                                          else "\n\n❌ <b>Rifiutata</b>"),
                                  parse_mode=ParseMode.HTML)
    except TelegramError:
        pass


async def _to_admins(bot, text: str, markup=None) -> None:
    """Messaggio al proprietario e a tutti gli admin con ID Telegram."""
    for aid in await asyncio.to_thread(admins.telegram_ids):
        try:
            await bot.send_message(aid, text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                   disable_web_page_preview=True)
        except TelegramError:
            pass


async def _notify_donation(bot, res: dict) -> None:
    """Avvisa l'utente dell'esito (nella sua lingua)."""
    lang = res.get("lang") or "en"
    if res["status"] == "ok":
        text = t(lang, "bot.donation_ok", until=_d(res["until"]))
    else:
        text = t(lang, "bot.donation_no", code=quota.code(res["user_id"]))
    try:
        await bot.send_message(int(res["user_id"]), text, parse_mode=ParseMode.HTML)
    except TelegramError:
        pass


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    q = update.callback_query
    data = q.data or ""
    lang = await chat_lang(update)

    if data.startswith("don|"):
        await _donation_callback(update, context, data)
        return None

    if data.startswith("go|"):                                 # inline senza "inline feedback": avvio manuale
        await q.answer()
        await _start_inline(context, data[3:], q.inline_message_id, q.from_user)
        return None

    if data.startswith("nl|"):                                 # bandiere sotto news/pubblicità
        _, code, kind = (data.split("|", 2) + ["", ""])[:3]
        chat = update.effective_chat
        if not supported(code) or not chat:
            await q.answer()
            return None
        await asyncio.to_thread(db.set_user_lang, chat.id, code)
        _lang_cache[str(chat.id)] = code
        kb = q.message.reply_markup.inline_keyboard if q.message and q.message.reply_markup else []
        site = any(b.url == PUBLIC_BASE_URL for row in kb for b in row if b.url)
        if kind.startswith("u:"):
            text, rows = news.update_message(code, kind[2:], site)
        else:
            text, rows = news.promo_message(code, site)
        await q.answer(re.sub(r"<[^>]+>", "", t(code, "bot.lang_set", name=lang_name(code))))
        try:                                                   # il messaggio si riscrive nella nuova lingua
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=news.ptb_markup(rows),
                                      disable_web_page_preview=True)
        except TelegramError:
            pass
        return None

    if data.startswith("lang|"):
        code = data.split("|", 1)[1]
        chat = update.effective_chat
        if chat.type != ChatType.PRIVATE:
            member = await chat.get_member(update.effective_user.id)
            if member.status not in ("administrator", "creator"):
                await q.answer(t(lang, "bot.lang_admin_only"), show_alert=True)
                return None
        if supported(code):
            await asyncio.to_thread(db.set_user_lang, chat.id, code)
            _lang_cache[str(chat.id)] = code
            await q.answer()
            await q.edit_message_text(t(code, "bot.lang_set", name=lang_name(code)), parse_mode=ParseMode.HTML)
        return None

    if data.startswith("del|"):
        chat, user = update.effective_chat, update.effective_user
        if chat.type != ChatType.PRIVATE:
            member = await chat.get_member(user.id)
            if member.status not in ("administrator", "creator"):
                await q.answer(t(lang, "bot.lang_admin_only"), show_alert=True)
                return None
        await q.answer()
        if data == "del|yes":
            n = await asyncio.to_thread(db.delete_user_data, chat.id)
            await asyncio.to_thread(errors.forget_chat, chat.id)
            _lang_cache.pop(str(chat.id), None)
            await q.edit_message_text(t(lang, "bot.delete_done", n=n))
        else:
            await q.edit_message_text(t(lang, "bot.cancelled"))
        return None

    if data.startswith(("rep|", "message|")):
        key = data.split("|", 1)[1]
        link = await asyncio.to_thread(db.get_request_url, int(key)) if key.isdigit() else key
        if not link:
            await q.answer(t(lang, "bot.report_expired"), show_alert=True)
            return None
        if key.isdigit():
            await asyncio.to_thread(db.set_request_status, int(key), "error")
        await _to_admins(
            context.bot,
            f"⚠️ Link segnalato come non funzionante\n\n{html.escape(link)}\n\nChat: <code>"
            f"{update.effective_chat.id if update.effective_chat else update.effective_user.id}</code>")
        await q.answer(t(lang, "bot.btn_reported"))
        await q.edit_message_reply_markup(InlineKeyboardMarkup([
            [InlineKeyboardButton("🔗", url=link)],
            [InlineKeyboardButton(t(lang, "bot.btn_reported"), callback_data="noop")],
        ]))
        return None

    if data == "send_message":
        recipient = str(context.user_data.get("recipient", ""))
        text = context.user_data.get("message", "")
        if recipient.lstrip("-").isdigit():
            try:
                await context.bot.send_message(int(recipient), text)
                await q.edit_message_text("✅ Messaggio inviato.")
            except TelegramError as exc:
                await q.edit_message_text(f"❌ Errore: {exc}")
        else:
            await q.edit_message_text(f"❌ ID utente '{recipient}' non valido.")
        return ConversationHandler.END

    if data == "cancel":
        await q.edit_message_text("Invio annullato.")
        return ConversationHandler.END

    await q.answer()
    return None


_inline_pending: dict[str, tuple[str, float, str]] = {}   # token → (url, creato, lingua)
_inline_started: set[str] = set()
INLINE_TTL = 3600


async def inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    "@bot link" in qualsiasi chat: risposta immediata con l'animazione "Cerco il contenuto".
    Quando l'utente la sceglie (chosen_inline_result) il bot scarica e trasforma quel
    messaggio nel video/foto. Se è già in cache il contenuto arriva subito.
    """
    iq = update.inline_query
    url = extract_url((iq.query or "").strip())
    if not url:
        return
    if any(x in url for x in SHORTENERS):
        url = await asyncio.to_thread(_resolve_short, url)
    platform = detect(url)
    if not platform:
        return
    lang = await user_lang(iq.from_user)

    m = await asyncio.to_thread(maintenance.blocked, platform.key)
    if m:
        text = maintenance_text(lang, platform, m)
        await iq.answer([InlineQueryResultArticle(
            id="maint", title=f"🛠️ {platform.name}", description=re.sub(r"<[^>]+>", "", text)[:80],
            input_message_content=InputTextMessageContent(text, parse_mode=ParseMode.HTML))], cache_time=30)
        return

    hit = await asyncio.to_thread(db.cache_get, url)          # già inviato → risposta istantanea
    if hit and len(hit["items"]) == 1:
        it, plat = hit["items"][0], BY_KEY.get(hit.get("platform") or "")
        title = plain(hit.get("caption"), plat, 60) or (plat.name if plat else "Media")
        cap = format_caption(hit.get("caption"), plat, url)
        cls = {"video": InlineQueryResultCachedVideo, "photo": InlineQueryResultCachedPhoto,
               "animation": InlineQueryResultCachedGif, "document": InlineQueryResultCachedDocument}[it["t"]]
        field = {"video": "video_file_id", "photo": "photo_file_id", "animation": "gif_file_id",
                 "document": "document_file_id"}[it["t"]]
        try:
            await iq.answer([cls("cache", **{field: it["id"]}, title=title, caption=cap,
                                 parse_mode=ParseMode.HTML)], cache_time=300)
            return
        except TelegramError as exc:
            log.info("Inline da cache non riuscito: %s", exc)

    anim = await placeholder_id(context.bot)
    if not anim:
        log.warning("Inline: animazione di attesa non disponibile (controlla ADMIN_ID/STORAGE_CHAT_ID)")
        return
    now = time.monotonic()
    for k in [k for k, v in _inline_pending.items() if now - v[1] > INLINE_TTL]:
        _inline_pending.pop(k, None)
        _inline_started.discard(k)
    token = secrets.token_urlsafe(9)
    _inline_pending[token] = (url, now, lang)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "bot.btn_inline_start"), callback_data=f"go|{token}")]])
    res = InlineQueryResultCachedMpeg4Gif(
        id=token, mpeg4_file_id=anim, title=t(lang, "bot.inline_title"),
        caption=f"{platform.name} · {t(lang, 'bot.st_search')}", reply_markup=kb)
    try:
        await iq.answer([res], cache_time=0, is_personal=True)
    except TelegramError as exc:
        log.info("Inline query: %s", exc)


async def chosen_inline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    c = update.chosen_inline_result
    await _start_inline(context, c.result_id, c.inline_message_id, c.from_user)


async def _start_inline(context: ContextTypes.DEFAULT_TYPE, token: str, inline_id: str | None, user) -> None:
    """Avvia il download per un messaggio inline (una sola volta per token)."""
    if not inline_id or token in _inline_started or token not in _inline_pending:
        return
    _inline_started.add(token)
    url, _, lang = _inline_pending[token]
    platform = detect(url)
    progress = Progress(None, lang, platform, bot=context.bot, inline_id=inline_id)
    uid = user.id if user else 0
    if _active.get(uid, 0) >= MAX_PARALLEL_PER_USER:
        await progress.fail(t(lang, "bot.busy", n=MAX_PARALLEL_PER_USER))
        _inline_started.discard(token)                          # potrà riprovare col pulsante
        return
    block = await quota_block(user, lang)
    if block:
        await progress.fail(re.sub(r"</?(?:b|i|code)>", "", block[0]), block[1])
        _inline_pending.pop(token, None)
        return
    _active[uid] = _active.get(uid, 0) + 1
    context.application.create_task(_cache_avatar(context, user))
    try:
        await progress.start()
        name = (user.username or user.first_name or "") if user else ""
        await _fetch_and_deliver(None, progress, url, platform, lang, "", f"{name} (inline)", uid,
                                 (user.language_code if user else "") or "", uid)
    finally:
        _active[uid] -= 1
        if _active[uid] <= 0:
            _active.pop(uid, None)
        _inline_pending.pop(token, None)


# ─── Admin ───────────────────────────────────────────────────────────────────

async def send_message_start(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END
    await update.message.reply_text("A chi vuoi inviare il messaggio? Scrivi l'ID utente.")
    return CHOOSING_USER


async def choosing_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["recipient"] = update.message.text.strip()
    await update.message.reply_text("Cosa vuoi scrivere?")
    return TYPING_MESSAGE


async def typing_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["message"] = update.message.text
    await update.message.reply_text(
        f"Destinatario: <code>{html.escape(context.user_data['recipient'])}</code>\n\n"
        f"{html.escape(update.message.text)}",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Invia", callback_data="send_message"),
            InlineKeyboardButton("✖️ Annulla", callback_data="cancel"),
        ]]),
    )
    return CONFIRMATION


async def cancel(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Operazione annullata.")
    return ConversationHandler.END


# ─── Job programmati ─────────────────────────────────────────────────────────

async def _broadcast(context: ContextTypes.DEFAULT_TYPE, recipients, build) -> int:
    """
    Invio di massa rispettando i limiti Telegram (~25 msg/s).
    recipients: [(chat_id, lingua scelta | None, lingua Telegram)] · build(lang, picker) → (text, markup).
    Lingua scelta → quella; mai scelta → lingua di Telegram o inglese + bandiere per configurarla;
    errore con la traduzione → di nuovo in inglese.
    """
    sent = 0
    for chat_id, chosen, tg_lang in recipients:
        lang, picker = news.resolve(chosen, tg_lang)
        hint = news.hint_lang(chosen, tg_lang)                 # es. Telegram IT ma scelta AR → "cambia con /language"
        attempts = [(lang, picker, hint)] + ([(news.FALLBACK, True, None)] if lang != news.FALLBACK else [])
        for a_lang, a_picker, a_hint in attempts:
            text, markup = build(a_lang, a_picker, a_hint)
            result = None
            for _ in range(2):
                try:
                    await context.bot.send_message(chat_id, text, reply_markup=markup,
                                                   parse_mode=ParseMode.HTML, disable_web_page_preview=True)
                    result = "ok"
                    break
                except RetryAfter as exc:
                    await asyncio.sleep(float(exc.retry_after) + 1)
                except Forbidden:
                    await asyncio.to_thread(db.set_blocked, chat_id, True)
                    result = "blocked"
                    break
                except TelegramError:
                    result = "failed"
                    break
            if result != "failed":
                break
        sent += result == "ok"
        await asyncio.sleep(0.04)
    return sent


def _holiday(today: date) -> str | None:
    if (today.month, today.day) == (1, 1):
        return "bot.new_year"
    if (today.month, today.day) == (12, 25):
        return "bot.christmas"
    if today == easter(today.year):
        return "bot.easter"
    return None


async def daily_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    today = datetime.now(TZ).date()
    all_users = await asyncio.to_thread(db.news_recipients)

    key = _holiday(today)
    if key:
        sent = await _broadcast(context, all_users, lambda lang, picker, hint: (t(lang, key), None))
        log.info("Auguri '%s' inviati a %d utenti", key, sent)

    cfg = await asyncio.to_thread(news.promo_settings)
    if cfg["enabled"] and today.weekday() == cfg["weekday"] and all_users:   # pubblicità settimanale
        group, label = all_users, "tutti"
        if cfg["mode"] == "rotation":                       # 1/4 degli utenti a rotazione
            index = int(await asyncio.to_thread(db.meta_get, "rotation_index", "0") or 0) % ROTATION_GROUPS
            k, m = divmod(len(all_users), ROTATION_GROUPS)
            start = index * k + min(index, m)
            group = all_users[start:start + k + (1 if index < m else 0)]
            label = f"gruppo {index + 1}/{ROTATION_GROUPS}"
            await asyncio.to_thread(db.meta_set, "rotation_index", str((index + 1) % ROTATION_GROUPS))

        def build(lang: str, picker: bool, hint: str | None):
            text, rows = news.promo_message(lang, cfg["site_button"], picker, hint)
            return text, news.ptb_markup(rows)

        sent = await _broadcast(context, group, build)
        await asyncio.to_thread(news.log_send, "promo", f"Pubblicità settimanale ({label})", sent, len(group))
        try:
            await context.bot.send_message(ADMIN_ID, f"📣 Pubblicità settimanale: {sent}/{len(group)} utenti ({label})")
        except TelegramError:
            pass


_resend_busy = False


async def resend_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Rinvia in chat i link risolti dal gestionale (coda resend_queue). Non contano nel limite.
    Il lavoro vero gira in un task a parte: il job torna subito, così lo scheduler non segnala più
    "maximum number of running instances reached" quando un rinvio dura più di 15 secondi.
    """
    global _resend_busy
    if _resend_busy or not await asyncio.to_thread(resend.pending, 1):
        return
    _resend_busy = True

    async def work() -> None:
        global _resend_busy
        try:
            await _resend_batch(context)
        finally:
            _resend_busy = False

    context.application.create_task(work())


async def _resend_batch(context: ContextTypes.DEFAULT_TYPE) -> None:
    for item in await asyncio.to_thread(resend.pending, 3):
        url, chat_id = item["url"], item["chat_id"]
        platform = detect(url)
        if not platform:
            await asyncio.to_thread(resend.mark, item["id"], False)
            continue
        chosen = await asyncio.to_thread(db.get_user_lang, chat_id)
        lang = news.resolve(chosen, item.get("lang"))[0]
        target = ChatTarget(context.bot, chat_id)
        ok = False
        try:
            await target.reply_text(f"{t(lang, 'bot.resend_intro')}\n{html.escape(url)}", parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True)
            progress = Progress(target, lang, platform)
            await progress.start()
            ok = await _fetch_and_deliver(target, progress, url, platform, lang, "", "(rinvio link risolto)",
                                          int(chat_id), item.get("lang") or "", "")
        except Forbidden:
            await asyncio.to_thread(db.set_blocked, chat_id, True)
        except Exception as exc:  # noqa: BLE001 — un rinvio fallito non deve fermare gli altri
            errors.record("bot", exc, place="rinvio link risolto", url=url, chat=chat_id)
        await asyncio.to_thread(resend.mark, item["id"], ok)
        log.info("Rinvio %s → %s: %s", url, chat_id, "ok" if ok else "fallito")


async def cleanup_job(_: ContextTypes.DEFAULT_TYPE) -> None:
    """Elimina i file temporanei: dopo 2 ore, i video condivisi via link dopo SHARE_HOURS ore."""
    now = time.time()
    for f in TEMP_DIR.glob("*"):
        if not f.is_file():
            continue
        max_age = SHARE_HOURS * 3600 if f.name.startswith("share_") else 7200
        if f.stat().st_mtime < now - max_age:
            f.unlink(missing_ok=True)


async def retention_job(_: ContextTypes.DEFAULT_TYPE) -> None:
    """Conservazione dati come da informativa: richieste oltre RETENTION_DAYS e foto di chat senza più richieste."""
    n = await asyncio.to_thread(db.purge_older_than, RETENTION_DAYS)
    await asyncio.to_thread(db.cache_purge, 30)
    await asyncio.to_thread(db.avatar_purge_orphans)
    if n:
        log.info("Retention: eliminate %d richieste più vecchie di %d giorni", n, RETENTION_DAYS)


_conflicts: list[float] = []


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, Conflict):
        # un altro processo usa lo stesso token (altro PC, vecchio processo, webhook attivo).
        # Un singolo conflitto può essere il controllo d'avvio di una copia che poi esce: si tollera.
        now = time.monotonic()
        _conflicts[:] = [x for x in _conflicts if x > now - 120] + [now]
        if len(_conflicts) >= 3:
            log.critical("Conflitto persistente con un'altra istanza del bot (%s): mi fermo.", context.error.message)
            context.application.stop_running()
        else:
            log.warning("Conflitto con un'altra istanza del bot (%d/3)", len(_conflicts))
        return
    info = {}
    if isinstance(update, Update):
        info = {"chat": update.effective_chat.id if update.effective_chat else None,
                "text": (update.effective_message.text or "")[:300] if update.effective_message else None,
                "kind": "callback" if update.callback_query else "inline" if update.inline_query else "message"}
    err = context.error
    if isinstance(err, (TimedOut, NetworkError)) and not isinstance(err, BadRequest):
        # Telegram o la rete del server non rispondono (DNS, Bad Gateway, timeout): python-telegram-bot
        # riprova da solo. Una sola riga nel registro ogni 10 minuti invece di centinaia.
        errors.record("bot", err, kind="NetworkError")
        log.info("Rete: %s", err)
        return
    if isinstance(err, BadRequest) and any(x in err.message.lower() for x in (
            "not modified", "query is too old", "message to edit not found", "message to delete not found",
            "message can't be deleted", "message to be replied not found")):
        return                                             # innocui: doppio tocco, messaggio già cancellato…
    if isinstance(err, Forbidden):                         # l'utente ha bloccato il bot a metà invio
        if info.get("chat"):
            await asyncio.to_thread(db.set_blocked, info["chat"], True)
        return
    errors.record("bot", err, place="handler", **info)     # (il traceback completo sta nel registro)
    log.info("Errore non gestito: %s", err)


async def _set_identity(bot) -> None:
    """Descrizioni del bot (per lingua) con la mascotte Grabbit; il nome del bot non si tocca. Solo se cambiano."""
    for code, _, _ in [("", "", "")] + languages():
        lang = code or "en"
        short = t(lang, "web.slogan")[:120]
        desc = (t(lang, "web.slogan") + "\n\n" + t(lang, "web.tagline"))[:512]
        try:
            if (await bot.get_my_short_description(language_code=code)).short_description != short:
                await bot.set_my_short_description(short, language_code=code)
            if (await bot.get_my_description(language_code=code)).description != desc:
                await bot.set_my_description(desc, language_code=code)
        except TelegramError as exc:
            log.info("Descrizioni bot (%s): %s", code or "default", exc)


async def post_init(app: Application) -> None:
    """Controllo conflitti + comandi del bot tradotti in ogni lingua (menu '/' di Telegram)."""
    global APP
    APP = app
    # Se un'altra copia sta già ricevendo gli aggiornamenti (anche su un altro computer),
    # Telegram risponde Conflict: in quel caso non partiamo affatto.
    try:
        await app.bot.get_updates(limit=1, timeout=0)      # senza offset: non conferma/scarta nulla
    except Conflict as exc:
        log.critical("Un'altra istanza del bot è già attiva con questo token (%s). Esco.", exc.message)
        raise SystemExit(1) from None
    cmds = ("start", "usage", "language", "help", "privacy", "deletedata", "version")
    for code, _, _ in languages():
        try:
            await app.bot.set_my_commands([BotCommand(c, t(code, f"bot.cmd_{c}")) for c in cmds],
                                          language_code=code)
        except TelegramError:
            pass
    await app.bot.set_my_commands([BotCommand(c, t("en", f"bot.cmd_{c}")) for c in cmds])
    await _set_identity(app.bot)
    log.info("Bot v%s avviato come @%s", __version__, app.bot.username)
    log.info("Codifica video: %s", await asyncio.to_thread(encoder_label))
    await asyncio.to_thread(avatars.import_legacy)            # vecchie cache/*.jpg → database (una volta)
    if not await asyncio.to_thread(db.meta_get, "errors_reset_2_16", ""):
        # il registro errori fino alla v2.15 era gonfiato dai ricontrolli e dai guasti di rete:
        # si riparte da zero una volta sola, così i numeri tornano a dire qualcosa
        await asyncio.to_thread(errors.delete, None)
        await asyncio.to_thread(db.meta_set, "errors_reset_2_16", "1")
    if not await placeholder_id(app.bot):
        log.warning("Animazione di attesa non caricata: imposta ADMIN_ID o STORAGE_CHAT_ID e avvia il bot in quella chat")


# ─── Main ────────────────────────────────────────────────────────────────────

def main() -> None:
    if not TOKEN:
        raise SystemExit("BOT_TOKEN mancante: impostalo nel file .env")
    singleton.acquire("bot")          # seconda copia sullo stesso server → esce subito
    db.migrate()

    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .concurrent_updates(32)
        .connect_timeout(15).read_timeout(60).write_timeout(120).media_write_timeout(300)
        .pool_timeout(30).connection_pool_size(64)
        .post_init(post_init)
    )
    try:  # rispetta da solo i limiti di Telegram (30 msg/s, 20/min nei gruppi) e ritenta dopo un 429
        from telegram.ext import AIORateLimiter
        app = app.rate_limiter(AIORateLimiter(max_retries=3))
    except (ImportError, RuntimeError):
        log.warning("Rate limiter non disponibile: esegui 'poetry install --no-root --only main'")
    app = app.build()

    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler("send_message", send_message_start)],
        states={
            CHOOSING_USER: [MessageHandler(filters.TEXT & ~filters.COMMAND, choosing_user)],
            TYPING_MESSAGE: [MessageHandler(filters.TEXT & ~filters.COMMAND, typing_message)],
            CONFIRMATION: [CallbackQueryHandler(callback_handler)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        per_message=False,
    ))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("version", version_cmd))
    app.add_handler(CommandHandler(["usage", "limite", "stato"], usage_cmd))
    app.add_handler(CommandHandler(["language", "lang", "lingua"], language_cmd))
    app.add_handler(CommandHandler(["privacy", "terms", "termini"], privacy_cmd))
    app.add_handler(CommandHandler("deletedata", deletedata_cmd))
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(r"https?://"), link_handler))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(InlineQueryHandler(inline_query))
    app.add_handler(ChosenInlineResultHandler(chosen_inline))
    app.add_error_handler(error_handler)

    app.job_queue.run_daily(daily_job, time=dtime(8, 0, tzinfo=TZ), name="daily")
    app.job_queue.run_repeating(cleanup_job, interval=1800, first=60, name="cleanup")
    app.job_queue.run_repeating(resend_job, interval=15, first=30, name="resend")
    app.job_queue.run_repeating(avatars_job, interval=600, first=90, name="avatars")
    app.job_queue.run_daily(retention_job, time=dtime(4, 0, tzinfo=TZ), name="retention")
    for hour in (8, 16, 0):                                    # ricontrollo di tutti i link in errore
        app.job_queue.run_daily(recheck_job, time=dtime(hour, 0, tzinfo=TZ), name=f"recheck-{hour:02d}")

    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()

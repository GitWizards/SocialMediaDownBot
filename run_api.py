"""
Sito web + API + gestionale — v2

  Pubblico   /            ricerca               /d?url=…      risultato (cache 10 min)
             /status      stato servizi (cache)  /m/<token>    proxy media firmato (streaming, Range)
             /?api=…      API legacy v1          /api/v2/download?url=…   API v2 (JSON leggero)
  Gestionale /admin       dashboard              /admin/requests  richieste con filtri
             /admin/users utenti                 /admin/api/*     dati JSON per i grafici

Avvio sviluppo:   python run_api.py
Avvio produzione: gunicorn -c gunicorn.conf.py run_api:app
"""
from __future__ import annotations

import base64
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import orjson
from flask import (
    Flask, Response, abort, g, got_request_exception, redirect, render_template, request, send_from_directory, session,
    stream_with_context, url_for,
)
from itsdangerous import BadSignature, URLSafeSerializer
from werkzeug.middleware.proxy_fix import ProxyFix

from core import __version__
from core import db, errors, maintenance
from core.captions import plain
from core.config import (
    OWNER_ADDRESS, OWNER_EMAIL, OWNER_NAME, RETENTION_DAYS, SHARE_HOURS, BOT_LINK, INTERNAL_API_KEY, SECRET_KEY, SSL_CERT, SSL_KEY, TEMP_DIR,
    WEB_HOST, WEB_PORT,
)
from core.http import session as http
from core.i18n import COUNTRY_LANG, direction, languages, normalize, pick_lang, section, supported, t
from core.platforms import clean_url, BY_KEY, PLATFORMS, detect, js_map
from downloaders import ERROR, TEST_URLS, TEXT, download, is_gif, is_image, local_path, reason_of, sniff_kind, test_urls
from downloaders.base import check_download

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("web")

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = SECRET_KEY
app.config.update(
    SEND_FILE_MAX_AGE_DEFAULT=31536000,       # static con ?v=versione → cache 1 anno
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
try:  # compressione gzip/brotli se disponibile
    from flask_compress import Compress
    Compress(app)
except ImportError:  # pragma: no cover
    pass

signer = URLSafeSerializer(SECRET_KEY, salt="media")
PAGE_SIZE = 50
PLATFORM_NAMES = {p.key: p.name for p in PLATFORMS}


# ═════════════════════════════════════════════════════════════════════════════
# Helper
# ═════════════════════════════════════════════════════════════════════════════

def json_response(data, status: int = 200) -> Response:
    return Response(orjson.dumps(data), status=status, mimetype="application/json")


class TTLCache:
    """Cache in memoria thread-safe con scadenza."""

    def __init__(self, ttl: int, maxsize: int = 256):
        self.ttl, self.maxsize, self._d, self._lock = ttl, maxsize, {}, threading.Lock()

    def get(self, key):
        with self._lock:
            item = self._d.get(key)
            if item and item[0] > time.time():
                return item[1]
            self._d.pop(key, None)
            return None

    def set(self, key, value):
        with self._lock:
            if len(self._d) >= self.maxsize:
                self._d.pop(next(iter(self._d)))
            self._d[key] = (time.time() + self.ttl, value)


results_cache = TTLCache(ttl=600)


def cached_download(url: str):
    hit = results_cache.get(url)
    if hit:
        return hit
    platform, result = download(url)
    if result.kind != ERROR:
        results_cache.set(url, (platform, result))
    return platform, result


def media_src(url: str, dl: bool = False, name: str = "media") -> str:
    """URL per il browser: file locale diretto oppure proxy firmato (evita blocchi hotlink)."""
    path = local_path(url)
    if path:
        return url_for("serve_temp", filename=path.name)
    token = signer.dumps(url)
    if dl:
        return url_for("media_proxy", token=token, dl=1, name=name)
    return url_for("media_proxy", token=token)


def media_kind(url: str) -> str:
    """Per il sito: dall'URL o, se non basta (link proxy senza estensione), dal contenuto."""
    if is_gif(url):
        return "gif"
    if is_image(url):
        return "image"
    if local_path(url):
        return "video"
    return {"photo": "image", "animation": "gif"}.get(sniff_kind(url), "video")


def fmt_ts(ts: str | None) -> str:
    if not ts:
        return "—"
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").strftime("%d/%m/%y %H:%M")
    except ValueError:
        return ts


app.jinja_env.filters["ts"] = fmt_ts
app.jinja_env.filters["num"] = lambda n: f"{int(n or 0):,}".replace(",", ".")


@app.context_processor
def inject_globals():
    return {
        "version": __version__,
        "lang": g.get("lang", "en"),
        "dir": direction(g.get("lang", "en")),
        "T": g.get("T", {}),
        "lang_src": g.get("lang_src", "explicit"),
        "country_langs": COUNTRY_LANG,
        "languages": languages(),
        "platforms": PLATFORMS,
        "platform_names": PLATFORM_NAMES,
        "bot_link": BOT_LINK,
        "media_src": media_src,
        "media_kind": media_kind,
        "js_map": js_map,
        "maint": maintenance.state(),
        "now_year": datetime.now().year,
        "is_admin": session.get("auth", False),
        "admin_url": lambda: url_for("admin.dashboard"),
    }


@app.before_request
def error_context():
    errors.CONTEXT.set({"place": request.path, "method": request.method,
                        "url": request.args.get("url") or request.args.get("api") or None})


@app.teardown_request
def error_context_reset(_exc):
    errors.CONTEXT.set(None)


@app.before_request
def detect_lang():
    """
    Lingua del sito, in ordine: scelta esplicita (?lang o menu) → lingue del browser in ordine di preferenza
    → posizione (paese dal proxy/Cloudflare, oppure dal fuso orario rilevato dal browser) → inglese.
    """
    code = request.args.get("lang") or request.cookies.get("lang")
    g.lang_auto = not supported(code)
    if g.lang_auto:
        accepted = [c for c, _ in sorted(request.accept_languages, key=lambda x: -x[1])]
        country = (request.headers.get("CF-IPCountry") or request.headers.get("X-Country-Code")
                   or request.cookies.get("geo") or "")
        code = pick_lang(accepted, country)
        from core.i18n import browser_lang
        g.lang_src = "browser" if browser_lang(accepted) else ("country" if COUNTRY_LANG.get(country.upper()) else "default")
    else:
        g.lang_src = "explicit"
    g.lang = normalize(code)
    g.T = section(g.lang, "web")


@app.after_request
def security_headers(resp: Response):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return resp


# ═════════════════════════════════════════════════════════════════════════════
# Pagine pubbliche
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/", methods=["GET", "POST"])
def search():
    if request.method == "POST":                       # retro-compatibilità vecchio form
        q = clean_url((request.form.get("query") or "").strip())
        return redirect(url_for("result", url=q) if q else url_for("search"))
    api_url = request.args.get("api")
    if api_url:
        return legacy_api(api_url)
    return render_template("search.html")


@app.route("/d")
def result():
    url = clean_url((request.args.get("url") or "").strip())
    if not url:
        return redirect(url_for("search"))
    if not detect(url):
        return render_template("error.html", reason="invalid"), 400
    m = maintenance.blocked(detect(url).key)
    if m:
        db.log_request("WEB", url, "-200", g.lang, "maintenance")
        return render_template("error.html", reason="maintenance", platform=detect(url), m=m,
                               until=maintenance.until_label(m), general=maintenance.ALL in maintenance.state()), 503

    platform, res = cached_download(url)
    db.log_request("WEB", url, "-200", g.lang, "error" if res.kind == ERROR else "success")
    if res.kind == ERROR or (res.url is None and res.kind != TEXT):
        why = reason_of(res)                                   # storia, privato, rimosso, profilo, diretta
        text = re.sub(r"^\W+\s*", "", t(g.lang, f"bot.nf_{why}")) if why else None
        return render_template("error.html", reason="not_found", why=text), 404

    items = [res.url] if isinstance(res.url, str) else list(res.url or [])
    return render_template("result.html", platform=platform, items=items,
                           caption=plain(res.caption, platform, 600), original=url)


@app.route("/m/<token>")
def media_proxy(token: str):
    """Proxy in streaming: supporta Range (seek nei video) e download con nome file."""
    try:
        url = signer.loads(token)
    except BadSignature:
        abort(404)
    headers = {"Range": request.headers["Range"]} if "Range" in request.headers else {}
    upstream = http().get(url, headers=headers, stream=True, timeout=30)
    if upstream.status_code >= 400:
        upstream.close()
        abort(502)

    out = {k: upstream.headers[k] for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")
           if k in upstream.headers}
    out["Cache-Control"] = "public, max-age=3600"
    if request.args.get("dl"):
        ctype = upstream.headers.get("Content-Type", "")
        ext = "mp4" if "video" in ctype else "gif" if "gif" in ctype else "jpg"
        name = re.sub(r"[^\w-]", "", request.args.get("name", "media"))[:40] or "media"
        out["Content-Disposition"] = f'attachment; filename="{name}.{ext}"'

    def generate():
        try:
            yield from upstream.iter_content(1 << 16)
        finally:
            upstream.close()

    return Response(stream_with_context(generate()), status=upstream.status_code, headers=out)


_SHARE_RE = re.compile(r"share_[A-Za-z0-9]{6,20}\.mp4")


@app.route("/v/<name>")
def watch(name: str):
    """Pagina per i video troppo grandi per Telegram: player, download e anteprima link col fotogramma."""
    if not _SHARE_RE.fullmatch(name):
        abort(404)
    path = TEMP_DIR / name
    if not path.exists():
        return render_template("watch.html", expired=True, title=g.T["expired"]), 410
    if request.args.get("dl"):
        return send_from_directory(TEMP_DIR, name, as_attachment=True,
                                   download_name=f"video-{name[6:-4]}.mp4", conditional=True)
    poster = path.with_suffix(".jpg")
    expires = datetime.fromtimestamp(path.stat().st_mtime + SHARE_HOURS * 3600)
    base = request.host_url.rstrip("/")
    return render_template(
        "watch.html", expired=False, src=url_for("serve_temp", filename=name),
        poster=url_for("serve_temp", filename=poster.name) if poster.exists() else None,
        size_mb=path.stat().st_size / 1e6, expires=expires.strftime("%d/%m %H:%M"),
        dl=url_for("watch", name=name, dl=1), title=g.T["watch_title"],
        og_image=f"{base}/temp_folder/{poster.name}" if poster.exists() else None,
        og_video=f"{base}/temp_folder/{name}",
    )


@app.route("/temp_folder/<path:filename>")
def serve_temp(filename: str):
    return send_from_directory(TEMP_DIR, filename, conditional=True, max_age=3600)


@app.route("/lang/<code>")
def set_lang(code: str):
    resp = redirect(request.referrer or url_for("search"))
    if supported(code):
        resp.set_cookie("lang", code, max_age=31536000, samesite="Lax")
    return resp


# ── Stato servizi (cache 5 min, refresh in background) ──────────────────────

_status: dict = {"data": {}, "at": 0.0}
_status_lock = threading.Lock()


def _check(key: str) -> tuple[str, str]:
    try:
        _, res = check_download(test_urls()[key])
        return key, "ok" if res.kind != ERROR and res.url else "error"
    except Exception as exc:  # noqa: BLE001
        return key, f"error: {exc}"[:80]


def refresh_status() -> None:
    with ThreadPoolExecutor(max_workers=9) as pool:
        data = dict(pool.map(_check, TEST_URLS))
    _status.update(data=data, at=time.time())


def set_status(key: str, value: str) -> None:
    """Aggiorna lo stato di una sola piattaforma (dopo aver cambiato il link di test)."""
    _status["data"] = {**_status["data"], key: value}


_refreshing = threading.Event()


def _refresh_bg() -> None:
    try:
        refresh_status()
    finally:
        _refreshing.clear()


def get_status(max_age: int = 300, wait: bool = True) -> dict:
    """
    Stato dei downloader in cache. Se è vecchio lo aggiorna in background (risposta immediata);
    solo la primissima volta, e solo se wait=True, aspetta il controllo.
    """
    stale = time.time() - _status["at"] > max_age
    if stale and not _refreshing.is_set():
        if _status["data"] or not wait:
            _refreshing.set()
            threading.Thread(target=_refresh_bg, daemon=True).start()
        elif _status_lock.acquire(blocking=True):
            try:
                if time.time() - _status["at"] > max_age:
                    refresh_status()
            finally:
                _status_lock.release()
    return _status


def counters() -> dict:
    with db.db() as conn:
        users = conn.execute(
            "SELECT COUNT(DISTINCT chat_id) FROM messages WHERE chat_id NOT LIKE '-%' AND chat_id != ''"
        ).fetchone()[0]
        links = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    return {"users": users, "links": links}


@app.route("/status")
def status_html():
    st = get_status()
    return render_template("status.html", status=st["data"],
                           ago=max(0, int(time.time() - st["at"])) // 60, **counters())


@app.route("/api")
def status_json():
    st = get_status()
    names = {"x": "Twitter", "bluesky": "BlueSky"}
    return json_response({names.get(k, BY_KEY[k].name): ("Operational" if v == "ok" else v)
                          for k, v in st["data"].items()})


@app.route("/api/version")
def api_version():
    return json_response({"version": __version__})


@app.route("/api/changelog")
def api_changelog():
    return send_from_directory(Path(__file__).parent, "CHANGELOG.json", mimetype="application/json", max_age=300)


# ── API ─────────────────────────────────────────────────────────────────────

def legacy_api(api_url: str):
    """Formato v1 (album con base64) mantenuto per chi già usa l'API."""
    if detect(api_url) and maintenance.blocked(detect(api_url).key):
        return json_response({"error": "Piattaforma in manutenzione"}, 503)
    platform, res = cached_download(api_url)
    if platform is None:
        return json_response({"error": "Nessun downloader per questo URL"}, 404)
    db.log_request("API", api_url, "-100", "api", "error" if res.kind == ERROR else "success")
    if res.kind == ERROR:
        return json_response({"error": "Download fallito"}, 502)

    url = res.url
    if isinstance(url, list):
        def b64(u):
            r = http().get(u, timeout=20)
            return [u, base64.b64encode(r.content).decode(), r.headers.get("Content-Type", "")]
        with ThreadPoolExecutor(max_workers=6) as pool:
            url = list(pool.map(b64, url))
    payload = {"social": platform.name, "url": url, "caption": res.caption,
               "type_link": res.kind, "original_link": api_url}
    if isinstance(url, str):
        payload["name"] = os.path.basename(urlsplit(url).path) or "media"
    return json_response(payload)


@app.route("/api/v2/download")
def api_v2():
    url = (request.args.get("url") or "").strip()
    if url and detect(url) and maintenance.blocked(detect(url).key):
        m = maintenance.blocked(detect(url).key)
        return json_response({"ok": False, "error": "maintenance", "note": m.get("note"), "until": m.get("until")}, 503)
    platform, res = cached_download(url) if url and detect(url) else (None, None)
    if platform is None:
        return json_response({"ok": False, "error": "unsupported_url"}, 400)
    db.log_request("API", url, "-100", "api", "error" if res.kind == ERROR else "success")
    if res.kind == ERROR:
        return json_response({"ok": False, "error": "download_failed"}, 502)
    items = [res.url] if isinstance(res.url, str) else list(res.url or [])
    base = request.host_url.rstrip("/")
    return json_response({
        "ok": True, "platform": platform.key, "type": res.kind, "caption": res.caption,
        "items": [{"url": u, "kind": media_kind(u), "proxy": base + media_src(u)} for u in items],
    })


# ── Pagine legali ───────────────────────────────────────────────────────────

LEGAL_UPDATED = {"it": "4 novembre 2026", "en": "4 November 2026"}  # aggiornare se cambiano i testi


def _legal(doc: str, title_it: str, title_en: str):
    doc_lang = "it" if g.lang == "it" else "en"
    return render_template(
        "legal.html", doc=doc, doc_lang=doc_lang, title=title_it if doc_lang == "it" else title_en,
        updated=LEGAL_UPDATED[doc_lang], retention_months=max(1, RETENTION_DAYS // 30) if RETENTION_DAYS else "∞",
        owner={"name": OWNER_NAME, "address": OWNER_ADDRESS, "email": OWNER_EMAIL}, share_hours=SHARE_HOURS,
    )


@app.route("/privacy")
def privacy():
    return _legal("privacy", "Informativa sulla privacy", "Privacy policy")


@app.route("/terms")
@app.route("/termini")
def terms():
    return _legal("terms", "Termini e condizioni", "Terms of use")


# ── Donazione (link con anteprima mandato dal bot) ──────────────────────────

_CODE_RE = re.compile(r"^SMD-[0-9A-Z]{1,14}$")


@app.route("/dona")
@app.route("/donate")
def donate():
    from core import quota
    cfg = quota.settings()
    code = (request.args.get("c") or "").strip().upper()
    code = code if _CODE_RE.match(code) else ""
    amount = quota.fmt_amount(cfg["amount"], g.lang)
    amount_txt = f"€{amount}" if g.lang in ("en", "nl") else f"{amount} €"
    img = url_for("donate_og", a=quota.amount_raw(cfg["amount"]), d=cfg["days"], lang=g.lang, _external=True)
    return render_template("donate.html", title=g.T["donate_title"].format(amount=amount),
                           description=g.T["donate_desc"].format(amount=amount, days=cfg["days"]),
                           og_image=img, amount=amount, amount_txt=amount_txt, days=cfg["days"], code=code,
                           paypal=quota.paypal_url(cfg))


@app.route("/dona/og.jpg")
def donate_og():
    """Immagine di anteprima con l'importo ben visibile (generata una volta e messa in cache)."""
    from core import quota
    from core.config import CACHE_DIR, ROOT
    from core.i18n import t
    try:
        amount = round(max(0.1, min(100.0, float(request.args.get("a", "1")))), 2)
        days = max(1, min(366, int(request.args.get("d", "30"))))
    except ValueError:
        abort(400)
    lang = request.args.get("lang", "it")
    lang = lang if supported(lang) and lang != "ar" else "en"     # l'arabo non si disegna bene senza shaping
    out = CACHE_DIR / f"og-dona-{lang}-{quota.amount_raw(amount)}-{days}.jpg"
    if not out.exists():
        try:
            from PIL import Image, ImageDraw, ImageFilter, ImageFont
        except ImportError:
            return redirect(url_for("static", filename="img/og-image.jpg"))
        W, H = 1200, 630
        im = Image.new("RGB", (W, H), "#140d18")
        glow = Image.new("RGB", (W, H), "#140d18")
        dg = ImageDraw.Draw(glow)
        dg.ellipse((700, -300, 1500, 350), fill="#7a2a33")
        dg.ellipse((-300, 330, 450, 950), fill="#6a3a1c")
        im = Image.blend(im, glow.filter(ImageFilter.GaussianBlur(140)), .9)
        icon = Image.open(ROOT / "static/img/icon-512.png").convert("RGBA").resize((300, 300))
        im.paste(icon, (90, 165), icon)
        fonts = ROOT / "static/fonts"
        big = ImageFont.truetype(str(fonts / "Inter-Bold.otf"), 150)
        mid = ImageFont.truetype(str(fonts / "Inter-SemiBold.otf"), 40)
        small = ImageFont.truetype(str(fonts / "Inter-SemiBold.otf"), 28)
        a_txt = quota.fmt_amount(amount, lang)
        a_txt = f"€{a_txt}" if lang in ("en", "nl") else f"{a_txt} €"
        x = 450
        # importo con la sfumatura carota → frutti di bosco
        mask = Image.new("L", (W, H), 0)
        ImageDraw.Draw(mask).text((x, 150), a_txt, font=big, fill=255)
        grad = Image.new("RGB", (W, H))
        gd = ImageDraw.Draw(grad)
        for i in range(W):
            k = i / W
            c1, c2 = (255, 154, 60), (232, 48, 106)
            gd.line([(i, 0), (i, H)], fill=tuple(int(c1[j] + (c2[j] - c1[j]) * k) for j in range(3)))
        im.paste(grad, (0, 0), mask)
        d = ImageDraw.Draw(im)
        d.text((x, 340), "= " + t(lang, "web.donate_og", days=days), font=mid, fill="#fff8f0")
        d.text((x, 410), "Social Media Downloader · @SocialMediaDownBot", font=small, fill="#ffd9c7")
        out.parent.mkdir(parents=True, exist_ok=True)
        im.save(out, "JPEG", quality=88)
    return send_from_directory(out.parent, out.name, max_age=86400)


# ── SEO / PWA ───────────────────────────────────────────────────────────────

@app.route("/robots.txt")
def robots():
    return Response("User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /m/\nDisallow: /d\n"
                    f"Sitemap: {request.host_url}sitemap.xml\n", mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap():
    base = request.host_url.rstrip("/")
    urls = "".join(f"<url><loc>{base}/?lang={c}</loc></url>" for c, _, _ in languages())
    return Response('<?xml version="1.0" encoding="UTF-8"?>'
                    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    f"<url><loc>{base}/</loc></url><url><loc>{base}/status</loc></url>"
                    f"<url><loc>{base}/privacy</loc></url><url><loc>{base}/terms</loc></url>{urls}</urlset>",
                    mimetype="application/xml")


@app.route("/manifest.webmanifest")
def manifest():
    return Response(orjson.dumps({
        "name": "Social Media Downloader", "short_name": "SMDown", "start_url": "/",
        "display": "standalone", "background_color": "#140d18", "theme_color": "#ff5a4e",
        "icons": [{"src": url_for("static", filename="img/icon-192.png"), "sizes": "192x192", "type": "image/png"},
                  {"src": url_for("static", filename="img/icon-512.png"), "sizes": "512x512", "type": "image/png"},
                  {"src": url_for("static", filename="img/icon-maskable-512.png"), "sizes": "512x512",
                   "type": "image/png", "purpose": "maskable"},
                  {"src": url_for("static", filename="img/icon.svg"), "sizes": "any", "type": "image/svg+xml"}],
    }), mimetype="application/manifest+json")


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "img/favicon.ico", max_age=31536000)


@app.route("/icon/<path:filename>")
def legacy_icon(filename: str):
    return redirect(url_for("static", filename=f"icons/{filename}"), 301)


# ═════════════════════════════════════════════════════════════════════════════
# Gestionale (admin.py)
# ═════════════════════════════════════════════════════════════════════════════

from admin import bp as admin_bp  # noqa: E402

app.config["STATUS_FN"] = lambda: get_status(wait=False)   # il gestionale non aspetta mai
app.config["REFRESH_STATUS_FN"] = refresh_status
app.config["SET_STATUS_FN"] = set_status
app.register_blueprint(admin_bp)


# ── Scrittura esterna nel DB (retro-compatibile, ora protetta da chiave) ────

@app.route("/scrivi_csv", methods=["POST"])
def scrivi_csv():
    if not INTERNAL_API_KEY or request.headers.get("X-Api-Key", request.form.get("key")) != INTERNAL_API_KEY:
        abort(403)
    d = request.form
    rid = db.log_request(d.get("name", ""), d.get("message_user", ""), d.get("chat_id", ""),
                         d.get("language", ""), d.get("status", ""))
    return json_response({"status": "ok", "id": rid})


# ── Errori ──────────────────────────────────────────────────────────────────

@app.route("/error")
def error_page():
    return render_template("error.html", reason="not_found")


def _on_exception(sender, exception, **extra):
    errors.record("web", exception, place=request.path, method=request.method,
                  args={k: v for k, v in request.args.items() if k not in ("password", "code")},
                  endpoint=request.endpoint, ip=request.remote_addr)


got_request_exception.connect(_on_exception, app)
errors.install_logging()


@app.errorhandler(500)
def server_error(_):
    if request.path.startswith(("/api", "/m/", "/admin/api")):
        return json_response({"error": "server_error"}, 500)
    return render_template("error.html", reason="server"), 500


@app.errorhandler(404)
def not_found(_):
    if request.path.startswith(("/api", "/m/", "/admin/api")):
        return json_response({"error": "not_found"}, 404)
    return render_template("error.html", reason="not_found"), 404


# ── Avvio ───────────────────────────────────────────────────────────────────

db.migrate()

if __name__ == "__main__":
    from core import singleton
    singleton.acquire("web")          # seconda copia → esce subito (con gunicorn lo fa gunicorn.conf.py)
    ssl = (SSL_CERT, SSL_KEY) if Path(SSL_CERT).exists() and Path(SSL_KEY).exists() else None
    app.run(host=WEB_HOST, port=WEB_PORT, ssl_context=ssl, threaded=True,
            debug=os.environ.get("FLASK_DEBUG") == "1")

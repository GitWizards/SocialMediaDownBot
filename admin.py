"""
Gestionale /admin — dashboard, richieste, utenti, sistema.

Accesso (come negli altri progetti):
  1. codice OTP via email ad ADMIN_EMAIL (se SMTP è configurato), altrimenti ADMIN_PASSWORD
  2. 2FA TOTP opzionale (Ente Auth / Google Authenticator), attivabile da /admin/sistema
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import smtplib
import struct
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from functools import wraps

from pathlib import Path

import orjson
from flask import (
    Blueprint, Response, current_app, g, redirect, render_template, request, send_from_directory, session,
    url_for,
)

from core import __version__, admins, avatars, db, errors, maintenance, news, quota, resend
from core import recheck as recheck_core
from core.i18n import lang_name, t
from core.config import (
    ADMIN_ID,
    ADMIN_EMAIL, ADMIN_PASSWORD, DB_PATH, ROOT, SECRET_KEY, SMTP_FROM, SMTP_HOST, SMTP_PASSWORD,
    SMTP_PORT, SMTP_SSL, SMTP_USER, TEMP_DIR, TOKEN,
)
from core.http import session as http
from core.platforms import BY_KEY
from downloaders import ERROR
from downloaders.base import check_download, encoder_label

bp = Blueprint("admin", __name__)
PAGE_SIZE = 40
WEB_CHATS = ("-100", "-200")          # righe registrate da sito / API


def jr(data, status: int = 200) -> Response:
    return Response(orjson.dumps(data), status=status, mimetype="application/json")


# ═════════════════════════════════════════════════════════════════════════════
# Autenticazione: OTP email + TOTP
# ═════════════════════════════════════════════════════════════════════════════

_attempts: dict[str, list[float]] = {}
_lock = threading.Lock()


def _too_many(ip: str) -> bool:
    with _lock:
        recent = [t for t in _attempts.get(ip, []) if t > time.time() - 600]
        _attempts[ip] = recent
        return len(recent) >= 8


def _fail(ip: str) -> None:
    with _lock:
        _attempts.setdefault(ip, []).append(time.time())


def smtp_ready() -> bool:
    return bool(SMTP_HOST and ADMIN_EMAIL)


def _send_mail(to: str, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = SMTP_FROM or SMTP_USER, to, subject
    msg.set_content(body)
    cls = smtplib.SMTP_SSL if SMTP_SSL else smtplib.SMTP
    with cls(SMTP_HOST, SMTP_PORT, timeout=15) as s:
        if not SMTP_SSL:
            s.starttls()
        if SMTP_USER:
            s.login(SMTP_USER, SMTP_PASSWORD)
        s.send_message(msg)


def _hash_code(code: str) -> str:
    return hmac.new(SECRET_KEY.encode(), code.encode(), hashlib.sha256).hexdigest()


def totp_now(secret: str, offset: int = 0) -> str:
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    counter = struct.pack(">Q", int(time.time() // 30) + offset)
    digest = hmac.new(key, counter, hashlib.sha1).digest()
    o = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_ok(secret: str, code: str) -> bool:
    code = re.sub(r"\D", "", code or "")
    return len(code) == 6 and any(hmac.compare_digest(totp_now(secret, i), code) for i in (-1, 0, 1))


def totp_secret() -> str | None:
    return db.meta_get("totp_secret") or None


def mask(email: str) -> str:
    user, _, dom = email.partition("@")
    return (user[:2] + "•" * max(1, len(user) - 2) + "@" + dom) if dom else email


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("auth"):
            if request.path.startswith("/admin/api"):
                return jr({"ok": False, "error": "auth"}, 401)
            return redirect(url_for("admin.login", next=request.path))
        return f(*args, **kwargs)
    return wrapper


def current_admin() -> dict:
    """Chi è collegato: id 0 = proprietario (.env). Le sessioni vecchie senza 'who' sono del proprietario."""
    return session.get("who") or {"id": 0, "name": "Proprietario"}


def is_owner() -> bool:
    return current_admin().get("id", 0) == 0


def owner_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not is_owner():
            return jr({"ok": False, "error": "Solo il proprietario può farlo"}, 403)
        return f(*args, **kwargs)
    return wrapper


def _pending_who() -> dict | None:
    p = session.get("pending")
    if p is True:                                   # sessioni avviate con la versione precedente
        return {"id": 0, "name": "Proprietario"}
    return p or None


def _totp_state(who: dict) -> tuple[str | None, str | None]:
    """(segreto attivo, segreto in attivazione) dell'account che sta entrando."""
    if who["id"] == 0:
        return totp_secret(), (db.meta_get("totp_pending") or None)
    return admins.totp_get(who["id"])


def _finish_login():
    who = _pending_who() or {"id": 0, "name": "Proprietario"}
    session.pop("pending", None)
    session.pop("otp", None)
    session.permanent = True
    session["auth"] = True
    session["who"] = who
    if who["id"]:
        admins.touch(who["id"])
    nxt = session.pop("next", "")
    return redirect(nxt if nxt.startswith("/admin") else url_for("admin.dashboard"))


def _first_factor_ok(who: dict | None = None):
    """Password ok → 2FA obbligatoria: se non è ancora configurata la si attiva subito (primo accesso)."""
    who = who or {"id": 0, "name": "Proprietario"}
    session["pending"] = who
    active, pending = _totp_state(who)
    if active:
        return redirect(url_for("admin.login", step="totp"))
    if not pending:
        if who["id"] == 0:
            db.meta_set("totp_pending", base64.b32encode(secrets.token_bytes(20)).decode().rstrip("="))
        else:
            admins.totp_start(who["id"])
    return redirect(url_for("admin.login", step="setup"))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if session.get("auth"):
        return redirect(url_for("admin.dashboard"))
    if request.args.get("next"):
        session["next"] = request.args["next"]

    ip = request.remote_addr or "?"
    step = request.args.get("step") or ("email" if smtp_ready() else "password")
    error = info = ""

    if request.method == "POST":
        action = request.form.get("action", "")
        if _too_many(ip):
            error = "Troppi tentativi. Riprova tra 10 minuti."
        elif action == "send" and smtp_ready():
            code = f"{secrets.randbelow(1_000_000):06d}"
            try:
                _send_mail(ADMIN_EMAIL, f"Codice di accesso {code} · SocialMediaDown",
                           f"Il tuo codice per il gestionale è: {code}\n\nScade tra 10 minuti. "
                           f"Se non sei stato tu, ignora questa email.")
                session["otp"] = {"h": _hash_code(code), "exp": time.time() + 600}
                return redirect(url_for("admin.login", step="code"))
            except Exception as exc:  # noqa: BLE001
                error = f"Invio email non riuscito: {exc}"
        elif action == "code":
            otp = session.get("otp") or {}
            code = re.sub(r"\D", "", request.form.get("code", ""))
            if otp and otp["exp"] > time.time() and hmac.compare_digest(otp["h"], _hash_code(code)):
                return _first_factor_ok()
            _fail(ip)
            error, step = "Codice errato o scaduto.", "code"
        elif action == "password":
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password", "")
            if username and username.lower() not in ("admin", "proprietario", "owner"):
                found = admins.check_login(username, password)       # admin aggiunto dal proprietario
                if found:
                    return _first_factor_ok({"id": found["id"], "name": found["username"]})
                _fail(ip)
                error, step = "Nome utente o password errati.", "password"
            elif not ADMIN_PASSWORD:
                error = "Nessuna password configurata: imposta ADMIN_PASSWORD nel file .env."
            elif hmac.compare_digest(password, ADMIN_PASSWORD):
                return _first_factor_ok()
            else:
                _fail(ip)
                error, step = "Password errata.", "password"
        elif action == "setup" and _pending_who():
            who = _pending_who()
            active, pending = _totp_state(who)
            if not active and pending and totp_ok(pending, request.form.get("code", "")):
                if who["id"] == 0:
                    db.meta_set("totp_secret", pending)
                    db.meta_set("totp_pending", "")
                else:
                    admins.totp_confirm(who["id"])
                return _finish_login()
            _fail(ip)
            error, step = "Codice non valido: controlla che l'ora del telefono sia corretta.", "setup"
        elif action == "totp" and _pending_who():
            active, _ = _totp_state(_pending_who())
            if totp_ok(active or "", request.form.get("code", "")):
                return _finish_login()
            _fail(ip)
            error, step = "Codice dell'app non valido.", "totp"

    who = _pending_who()
    if step in ("totp", "setup") and not who:
        step = "email" if smtp_ready() else "password"
    active, pending = _totp_state(who) if who else (None, None)
    if step == "setup" and active:
        step = "totp"
    pending = pending if step == "setup" else ""
    label = "admin" if not who or who["id"] == 0 else who["name"]
    uri = (f"otpauth://totp/SocialMediaDown:{label}?secret={pending}&issuer=SocialMediaDown" if pending else "")
    return render_template("admin/login.html", step=step, error=error, info=info, totp_key=pending, totp_uri=uri, who=who,
                           email=mask(ADMIN_EMAIL), smtp=smtp_ready(), has_password=bool(ADMIN_PASSWORD))


@bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("admin.login"))


@bp.route("/gestionale")
@bp.route("/gestionale/page/<int:page>")
@bp.route("/stats")
def legacy(page: int = 1):
    return redirect(url_for("admin.dashboard"))


# ═════════════════════════════════════════════════════════════════════════════
# Helper dati
# ═════════════════════════════════════════════════════════════════════════════

def avatar_url(chat_id, name: str | None = None) -> str | None:
    """Foto profilo come data URI base64 dal DB (o immagine di default con le iniziali)."""
    if not chat_id and not name:
        return None
    cache = g.setdefault("_avatars", {})                     # una query per chat per richiesta HTTP
    key = str(chat_id or "")
    if key not in cache:
        try:
            row = db.avatar_get(key) if key else None
        except Exception:  # noqa: BLE001 — tabella non ancora creata
            row = None
        cache[key] = row.get("data") if row else None
    return cache[key] or avatars.default(name)


def _days() -> int:
    try:
        return max(1, min(int(request.args.get("days", 30)), 3650))
    except ValueError:
        return 30


def _delta(cur: int, prev: int) -> float | None:
    if not prev:
        return None
    return round((cur - prev) / prev * 100, 1)


def _row(r) -> dict:
    d = dict(r)
    p = BY_KEY.get(d.get("platform") or "")
    d["platform_name"] = p.name if p else (d.get("platform") or "—")
    d["platform_icon"] = p.fa_icon if p else "fa-link"
    d["platform_color"] = p.color if p else "#888"
    if "chat_id" in d or "name" in d:
        d["avatar"] = avatar_url(d.get("chat_id"), d.get("name"))
    return d


@bp.app_template_filter("ago")
def ago(ts: str | None) -> str:
    if not ts:
        return "—"
    try:
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts
    s = (datetime.now() - dt).total_seconds()
    if s < 60:
        return "ora"
    if s < 3600:
        return f"{int(s // 60)} min fa"
    if s < 86400:
        return f"{int(s // 3600)} h fa"
    if s < 86400 * 7:
        return f"{int(s // 86400)} g fa"
    return dt.strftime("%d/%m/%y")


def qurl(endpoint: str, base: dict, **changes) -> str:
    """URL con i filtri correnti modificati (i valori vuoti vengono tolti); cambiando filtro si torna a pagina 1."""
    params = {**base, **changes}
    if "page" not in changes:
        params.pop("page", None)
    return url_for(endpoint, **{k: v for k, v in params.items() if v not in ("", None)})


@bp.app_context_processor
def admin_ctx():
    return {"avatar": avatar_url, "smtp_ready": smtp_ready, "qurl": qurl}


# ═════════════════════════════════════════════════════════════════════════════
# Dashboard
# ═════════════════════════════════════════════════════════════════════════════

@bp.route("/admin")
@login_required
def dashboard():
    days = _days()
    now = datetime.now()
    since = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    prev = (now - timedelta(days=days * 2)).strftime("%Y-%m-%d %H:%M:%S")
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    priv = "chat_id NOT LIKE '-%' AND chat_id != ''"

    with db.db() as c:
        one = lambda sql, *a: c.execute(sql, a).fetchone()[0] or 0  # noqa: E731
        k = {
            "users": one(f"SELECT COUNT(DISTINCT chat_id) FROM messages WHERE {priv}"),
            "links": one("SELECT COUNT(*) FROM messages"),
            "today": one("SELECT COUNT(*) FROM messages WHERE ts >= ?", today),
            "yesterday": one("SELECT COUNT(*) FROM messages WHERE ts >= ? AND ts < ?", yesterday, today),
            "period": one("SELECT COUNT(*) FROM messages WHERE ts >= ?", since),
            "period_prev": one("SELECT COUNT(*) FROM messages WHERE ts >= ? AND ts < ?", prev, since),
            "errors": one("SELECT COUNT(*) FROM messages WHERE ts >= ? AND status='error'", since),
            "errors_prev": one("SELECT COUNT(*) FROM messages WHERE ts >= ? AND ts < ? AND status='error'", prev, since),
            "active": one(f"SELECT COUNT(DISTINCT chat_id) FROM messages WHERE ts >= ? AND {priv}", since),
            "active_prev": one(f"SELECT COUNT(DISTINCT chat_id) FROM messages WHERE ts >= ? AND ts < ? AND {priv}",
                               prev, since),
            "new": one(f"SELECT COUNT(*) FROM (SELECT MIN(ts) f FROM messages WHERE {priv} GROUP BY chat_id) "
                       "WHERE f >= ?", since),
            "groups": one("SELECT COUNT(DISTINCT chat_id) FROM messages WHERE chat_id LIKE '-100_%'"),
            "web": one("SELECT COUNT(*) FROM messages WHERE ts >= ? AND chat_id IN ('-100','-200')", since),
            "blocked": one("SELECT COUNT(*) FROM users WHERE blocked=1"),
            "last_ts": c.execute("SELECT MAX(ts) FROM messages").fetchone()[0],
        }
        per_platform = c.execute("""SELECT COALESCE(NULLIF(platform,''),'altro') p, COUNT(*) n, SUM(status='error') e
                                    FROM messages WHERE ts >= ? GROUP BY p ORDER BY n DESC""", (since,)).fetchall()
        per_lang = c.execute("""SELECT COALESCE(NULLIF(lower(substr(language,1,2)),''),'?') l, COUNT(*) n
                                FROM messages WHERE ts >= ? GROUP BY l ORDER BY n DESC LIMIT 8""", (since,)).fetchall()
        top = c.execute(f"""SELECT MAX(name) name, chat_id, COUNT(*) n, MAX(ts) last FROM messages
                            WHERE ts >= ? AND {priv} GROUP BY chat_id ORDER BY n DESC LIMIT 6""", (since,)).fetchall()
        errors = c.execute("""SELECT id, name, message_user, platform, ts, chat_id FROM messages
                              WHERE status='error' ORDER BY id DESC LIMIT 6""").fetchall()
        recent = c.execute("""SELECT id, name, message_user, platform, ts, status, chat_id FROM messages
                              ORDER BY id DESC LIMIT 8""").fetchall()

    k["d_period"] = _delta(k["period"], k["period_prev"])
    k["d_active"] = _delta(k["active"], k["active_prev"])
    k["d_today"] = _delta(k["today"], k["yesterday"])
    k["err_rate"] = round(k["errors"] / k["period"] * 100, 1) if k["period"] else 0
    k["err_rate_prev"] = round(k["errors_prev"] / k["period_prev"] * 100, 1) if k["period_prev"] else 0
    hour = now.hour
    greet = "Buongiorno" if 5 <= hour < 13 else "Buon pomeriggio" if hour < 18 else "Buonasera"
    try:
        maint = maintenance.state(fresh=True)
    except Exception:  # noqa: BLE001
        maint = {}
    return render_template(
        "admin/dashboard.html", k=k, days=days, greet=greet, maint=maint,
        per_platform=[_row({"platform": r["p"], "n": r["n"], "e": r["e"]}) for r in per_platform],
        per_lang=[list(r) for r in per_lang], top=[_row(r) for r in top],
        errors=[_row(r) for r in errors], recent=[_row(r) for r in recent],
    )


@bp.route("/admin/api/timeseries")
@login_required
def timeseries():
    day = request.args.get("date")
    with db.db() as c:
        if day and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            rows = c.execute("""SELECT CAST(substr(ts,12,2) AS INTEGER) h, COUNT(*), SUM(status='error')
                                FROM messages WHERE ts >= ? AND ts < date(?, '+1 day') GROUP BY h""",
                             (day, day)).fetchall()
            by = {r[0]: (r[1], r[2]) for r in rows}
            return jr({"labels": [f"{h:02d}" for h in range(24)],
                       "total": [by.get(h, (0, 0))[0] for h in range(24)],
                       "errors": [by.get(h, (0, 0))[1] for h in range(24)]})
        since = (datetime.now() - timedelta(days=_days())).strftime("%Y-%m-%d")
        rows = c.execute("""SELECT substr(ts,1,10) d, COUNT(*), SUM(status='error'), COUNT(DISTINCT chat_id)
                            FROM messages WHERE ts >= ? GROUP BY d ORDER BY d""", (since,)).fetchall()
    return jr({"labels": [r[0] for r in rows], "total": [r[1] for r in rows],
               "errors": [r[2] for r in rows], "users": [r[3] for r in rows]})


@bp.route("/admin/api/live")
@login_required
def live():
    """Contatori leggeri per l'aggiornamento automatico della dashboard."""
    today = datetime.now().strftime("%Y-%m-%d")
    with db.db() as c:
        n = c.execute("SELECT COUNT(*) FROM messages WHERE ts >= ?", (today,)).fetchone()[0]
        last = c.execute("SELECT MAX(id) FROM messages").fetchone()[0]
    return jr({"today": n, "last_id": last})


# ═════════════════════════════════════════════════════════════════════════════
# Richieste
# ═════════════════════════════════════════════════════════════════════════════

@bp.route("/admin/requests")
@login_required
def requests_page():
    f = {k: (request.args.get(k) or "").strip() for k in ("q", "platform", "status", "lang", "chat", "date", "source")}
    page = max(1, request.args.get("page", 1, type=int))
    where, args = ["1=1"], []
    if f["q"]:
        where.append("(m.name LIKE ? OR m.message_user LIKE ? OR m.chat_id = ?)")
        args += [f"%{f['q']}%", f"%{f['q']}%", f["q"]]
    for key, col in (("platform", "m.platform"), ("status", "m.status"), ("chat", "m.chat_id")):
        if f[key]:
            where.append(f"{col} = ?")
            args.append(f[key])
    if f["lang"]:
        where.append("lower(m.language) LIKE ?")
        args.append(f"{f['lang'].lower()}%")
    if f["date"]:
        where.append("m.ts >= ? AND m.ts < date(?, '+1 day')")
        args += [f["date"], f["date"]]
    if f["source"] == "bot":
        where.append("m.chat_id NOT IN ('-100','-200')")
    elif f["source"] == "web":
        where.append("m.chat_id IN ('-100','-200')")
    sql = " AND ".join(where)
    with db.db() as c:
        total = c.execute(f"SELECT COUNT(*) FROM messages m WHERE {sql}", args).fetchone()[0]
        rows = c.execute(f"""SELECT m.id, m.name, m.message_user, m.chat_id, m.language, m.status, m.ts, m.platform
                             FROM messages m WHERE {sql} ORDER BY m.id DESC LIMIT ? OFFSET ?""",
                         [*args, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        langs = [r[0] for r in c.execute("""SELECT lower(substr(language,1,2)) l FROM messages
                                            WHERE language != '' GROUP BY l ORDER BY COUNT(*) DESC""") if r[0]]
    pages = max(1, -(-total // PAGE_SIZE))
    active = {k: v for k, v in f.items() if v}
    return render_template("admin/requests.html", rows=[_row(r) for r in rows], total=total, page=page,
                           pages=pages, f=f, active=active, langs=langs)


@bp.route("/admin/api/request/<int:rid>", methods=["GET", "DELETE"])
@login_required
def request_detail(rid: int):
    with db.db() as c:
        if request.method == "DELETE":
            c.execute("DELETE FROM messages WHERE id = ?", (rid,))
            return jr({"ok": True})
        r = c.execute("SELECT * FROM messages WHERE id = ?", (rid,)).fetchone()
        if not r:
            return jr({"ok": False}, 404)
        same = c.execute("SELECT COUNT(*) FROM messages WHERE message_user = ?", (r["message_user"],)).fetchone()[0]
    d = _row(r)
    d.update(ok=True, same_link=same, site_url=url_for("result", url=r["message_user"]))
    return jr(d)


@bp.route("/admin/api/test", methods=["POST"])
@bp.route("/admin/test", methods=["POST"])
@login_required
def test_link():
    data = request.get_json(silent=True) or {}
    rid, url = data.get("id"), (data.get("url") or "").strip()
    t0 = time.time()
    _, res = check_download(url)
    status = "error" if res.kind == ERROR else "success"
    resent = 0
    if str(rid).isdigit():
        if status == "success":                       # era in errore → l'utente lo riceve in chat
            resent = resend.enqueue_url(url, int(rid))
        db.set_request_status(int(rid), status)
    n = 1 if isinstance(res.url, str) else len(res.url or [])
    return jr({"ok": status == "success", "status": status, "kind": res.kind, "items": n, "resent": resent,
               "ms": int((time.time() - t0) * 1000)})


# ═════════════════════════════════════════════════════════════════════════════
# Utenti
# ═════════════════════════════════════════════════════════════════════════════

@bp.route("/admin/users")
@login_required
def users():
    q = (request.args.get("q") or "").strip()
    sort = request.args.get("sort", "last")
    kind = request.args.get("kind", "")
    order = {"last": "last DESC", "count": "n DESC", "first": "first DESC", "errors": "errors DESC"}.get(sort, "last DESC")
    page = max(1, request.args.get("page", 1, type=int))
    where, args = ["m.chat_id != ''", "m.chat_id NOT IN ('-100','-200')", "m.chat_id NOT LIKE 'anon-%'"], []
    if q:
        where.append("(m.name LIKE ? OR m.chat_id = ?)")
        args += [f"%{q}%", q]
    if kind == "users":
        where.append("m.chat_id NOT LIKE '-%'")
    elif kind == "groups":
        where.append("m.chat_id LIKE '-%'")
    having = ""
    if kind == "blocked":
        having = "HAVING blocked = 1"
    sql = " AND ".join(where)
    with db.db() as c:
        base = f"""SELECT m.chat_id, MAX(m.name) name, COUNT(*) n, SUM(m.status='error') errors,
                          MIN(m.ts) first, MAX(m.ts) last, MAX(m.language) language,
                          u.lang chosen, COALESCE(u.blocked,0) blocked
                   FROM messages m LEFT JOIN users u ON u.chat_id = m.chat_id
                   WHERE {sql} GROUP BY m.chat_id {having}"""
        total = c.execute(f"SELECT COUNT(*) FROM ({base})", args).fetchone()[0]
        rows = c.execute(f"{base} ORDER BY {order} LIMIT ? OFFSET ?",
                         [*args, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
    pages = max(1, -(-total // PAGE_SIZE))
    out = []
    for r in rows:
        d = dict(r)
        d["avatar"] = avatar_url(d["chat_id"], d["name"])
        d["is_group"] = d["chat_id"].startswith("-")
        out.append(d)
    with db.db() as c:
        n_blocked = c.execute("SELECT COUNT(*) FROM users WHERE blocked = 1").fetchone()[0]
    return render_template("admin/users.html", rows=out, total=total, page=page, pages=pages,
                           q=q, sort=sort, kind=kind, n_blocked=n_blocked)


@bp.route("/admin/api/users/unblock-all", methods=["POST"])
@login_required
def users_unblock_all():
    """Tutti i 'bloccati' tornano attivi: chi ha davvero bloccato il bot verrà risegnato al prossimo invio."""
    return jr({"ok": True, "unblocked": db.unblock_all()})


@bp.route("/admin/api/user/<chat_id>")
@login_required
def user_detail(chat_id: str):
    with db.db() as c:
        s = c.execute("""SELECT MAX(name) name, COUNT(*) n, SUM(status='error') errors, MIN(ts) first, MAX(ts) last,
                                MAX(language) language FROM messages WHERE chat_id = ?""", (chat_id,)).fetchone()
        if not s or not s["n"]:
            return jr({"ok": False}, 404)
        u = c.execute("SELECT lang, blocked FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
        plats = c.execute("""SELECT COALESCE(NULLIF(platform,''),'altro') p, COUNT(*) n FROM messages
                             WHERE chat_id = ? GROUP BY p ORDER BY n DESC""", (chat_id,)).fetchall()
        last = c.execute("""SELECT id, message_user, platform, status, ts FROM messages WHERE chat_id = ?
                            ORDER BY id DESC LIMIT 12""", (chat_id,)).fetchall()
    d = dict(s)
    d.update(ok=True, chat_id=chat_id, avatar=avatar_url(chat_id, s["name"]), is_group=chat_id.startswith("-"),
             chosen=u["lang"] if u else None, blocked=bool(u["blocked"]) if u else False,
             platforms=[_row({"platform": r["p"], "n": r["n"]}) for r in plats],
             recent=[_row(r) for r in last], can_message=bool(TOKEN))
    if not d["is_group"]:
        st = quota.status(chat_id)
        d["quota"] = {"used": st["used"], "limit": st["limit"], "unlimited": st["unlimited"],
                      "admin": quota.is_admin(chat_id), "enabled": st["enabled"],
                      "until": st["supporter_until"].strftime("%d/%m/%Y") if st["supporter_until"] else None,
                      "reset": st["reset"].strftime("%d/%m"), "code": quota.code(chat_id)}
    return jr(d)


@bp.route("/admin/api/user/<chat_id>/<action>", methods=["POST"])
@login_required
def user_action(chat_id: str, action: str):
    if action == "delete":
        n = db.delete_user_data(chat_id)
        errors.forget_chat(chat_id)
        return jr({"ok": True, "deleted": n})
    if action == "unblock":
        db.set_blocked(chat_id, False)
        return jr({"ok": True})
    if action == "unlock":                                    # sblocco manuale (donazione vista su PayPal)
        until = quota.grant(chat_id)
        _tg_send(chat_id, t(_user_lang(chat_id), "bot.donation_ok", until=until.strftime("%d/%m/%Y")), None)
        return jr({"ok": True, "until": until.strftime("%d/%m/%Y")})
    if action == "revoke":
        quota.revoke(chat_id)
        return jr({"ok": True})
    if action == "message":
        text = ((request.get_json(silent=True) or {}).get("text") or "").strip()
        if not text or not TOKEN:
            return jr({"ok": False, "error": "Testo vuoto o token mancante"}, 400)
        r = http().post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                        json={"chat_id": chat_id, "text": text}, timeout=15).json()
        if not r.get("ok") and r.get("error_code") == 403:
            db.set_blocked(chat_id, True)
        return jr({"ok": bool(r.get("ok")), "error": r.get("description")})
    return jr({"ok": False}, 400)


# ═════════════════════════════════════════════════════════════════════════════
# Sistema
# ═════════════════════════════════════════════════════════════════════════════

def _size(path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _dir_size(path) -> tuple[int, int]:
    files = [f for f in path.glob("*") if f.is_file()] if path.exists() else []
    return len(files), sum(_size(f) for f in files)


def _safe(fn, default, what: str, problems: list[str]):
    """Ogni sezione della pagina Sistema è indipendente: se una fallisce, le altre si vedono lo stesso."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        errors.record("web", exc, place=f"/admin/sistema · {what}")
        problems.append(f"{what}: {type(exc).__name__}: {exc}")
        return default


def _tests() -> dict:
    from downloaders import TEST_URLS, test_urls
    cur = test_urls()
    return {k: {"url": cur[k], "custom": cur[k] != TEST_URLS[k]} for k in TEST_URLS}


@bp.route("/admin/sistema")
@login_required
def system():
    problems: list[str] = []
    status_fn = current_app.config.get("STATUS_FN")
    st = _safe(lambda: status_fn() if status_fn else {"data": {}, "at": 0}, {"data": {}, "at": 0}, "stato servizi", problems)

    def db_info():
        with db.db() as c:
            q = lambda sql, d=0: (c.execute(sql).fetchone() or [d])  # noqa: E731
            info = {"rows": q("SELECT COUNT(*) FROM messages")[0], "users": q("SELECT COUNT(*) FROM users")[0],
                    "schema": q("PRAGMA user_version")[0], "first": q("SELECT MIN(ts) FROM messages")[0]}
            try:
                info["cache"] = tuple(q("SELECT COUNT(*), COALESCE(SUM(hits),0) FROM media_cache"))
            except Exception:  # noqa: BLE001 — tabella non ancora creata (bot non riavviato)
                info["cache"] = (0, 0)
            return info

    info = _safe(db_info, {"rows": 0, "users": 0, "schema": "?", "first": None, "cache": (0, 0)}, "database", problems)
    db_size = _safe(lambda: sum(_size(DB_PATH.with_name(DB_PATH.name + s)) for s in ("", "-wal", "-shm")), 0, "dimensione DB", problems)
    tmp = _safe(lambda: _dir_size(TEMP_DIR), (0, 0), "temp_folder", problems)
    av = _safe(db.avatar_stats, (0, 0, 0), "foto profilo", problems)
    changelog = _safe(lambda: orjson.loads((ROOT / "CHANGELOG.json").read_bytes()).get("releases", [])[:6], [], "changelog", problems)
    encoder = _safe(encoder_label, "non disponibile", "encoder video", problems)
    err_stats = _safe(errors.stats, {"groups": 0, "total": 0, "last_24h": 0, "by_source": {}}, "registro errori", problems)
    return render_template(
        "admin/system.html", st=st.get("data", {}), st_ago=int(time.time() - st["at"]) // 60 if st.get("at") else None,
        info=info, db_size=db_size, tmp=tmp, av=av, changelog=changelog, problems=problems,
        totp_on=_safe(lambda: bool(totp_secret() if is_owner() else admins.totp_get(current_admin()["id"])[0]),
                      False, "2FA", problems), admin_email=mask(ADMIN_EMAIL),
        me=current_admin(), owner=is_owner(), owner_tg=ADMIN_ID,
        admin_list=_safe(admins.all_admins, [], "amministratori", problems) if is_owner() else [],
        smtp=smtp_ready(), has_password=bool(ADMIN_PASSWORD), pid=os.getpid(), encoder=encoder, err=err_stats,
        tests=_safe(_tests, {}, "link di test", problems),
        maint=_safe(lambda: maintenance.state(fresh=True), {}, "manutenzione", problems),
    )


# ═════════════════════════════════════════════════════════════════════════════
# Errori (errors.db)
# ═════════════════════════════════════════════════════════════════════════════

@bp.route("/admin/errori")
@login_required
def errors_page():
    source = request.args.get("source", "")
    q = (request.args.get("q") or "").strip()
    return render_template("admin/errors.html", rows=errors.list_errors(source, q), stats=errors.stats(),
                           source=source, q=q)


@bp.route("/admin/api/error/<int:eid>", methods=["GET", "DELETE"])
@login_required
def error_detail(eid: int):
    if request.method == "DELETE":
        errors.delete(eid)
        return jr({"ok": True})
    e = errors.get_error(eid)
    return jr({"ok": True, **e}) if e else jr({"ok": False}, 404)


@bp.route("/admin/api/errors/clear", methods=["POST"])
@login_required
def errors_clear():
    errors.delete()
    return jr({"ok": True})


@bp.route("/admin/errors.db")
@login_required
def errors_download():
    import tempfile
    tmp = Path(tempfile.mkdtemp()) / f"errors-{datetime.now():%Y%m%d-%H%M}.db"
    errors.snapshot(tmp)
    return send_from_directory(tmp.parent, tmp.name, as_attachment=True, max_age=0)


# ═════════════════════════════════════════════════════════════════════════════
# Ricontrollo dei link in errore (thread in background)
# ═════════════════════════════════════════════════════════════════════════════

@bp.route("/admin/api/recheck", methods=["GET", "POST", "DELETE"])
@login_required
def recheck():
    """POST avvia (giorni = periodo, 0 = tutti), GET stato/avanzamento, DELETE ferma."""
    if request.method == "GET":
        return jr({**recheck_core.status(), "last": recheck_core.last()})
    if request.method == "DELETE":
        recheck_core.stop()
        return jr({"ok": True})
    days = max(0, int((request.get_json(silent=True) or {}).get("days", 30)))
    res = recheck_core.start(days, origin="gestionale")
    return jr(res, 200 if res.get("ok") or "Nessun" in res.get("error", "") else 409)


@bp.route("/admin/api/maintenance", methods=["POST"])
@login_required
def maintenance_set():
    """Attiva/disattiva la manutenzione di una piattaforma (o di tutto con key='_all')."""
    data = request.get_json(silent=True) or {}
    key = data.get("key", "")
    if key != maintenance.ALL and key not in BY_KEY:
        return jr({"ok": False, "error": "Piattaforma sconosciuta"}, 400)
    until = (data.get("until") or "").strip() or None
    if until and maintenance._parse(until) and maintenance._parse(until) <= datetime.now():
        return jr({"ok": False, "error": "L'orario di fine è già passato"}, 400)
    maintenance.set_state(key, bool(data.get("on")), data.get("note", ""), until)
    return jr({"ok": True, "state": maintenance.state(fresh=True)})


@bp.route("/admin/api/test-url", methods=["POST"])
@login_required
def test_url_save():
    """Prova un link di test e, se richiesto, lo salva. url vuoto = ripristina il predefinito."""
    from core.platforms import detect
    from downloaders import TEST_URLS, set_test_url, test_urls
    data = request.get_json(silent=True) or {}
    key, url, save = data.get("key", ""), (data.get("url") or "").strip(), bool(data.get("save"))
    if key not in TEST_URLS:
        return jr({"ok": False, "error": "Piattaforma sconosciuta"}, 400)
    if save and not url:
        set_test_url(key, None)
        url = TEST_URLS[key]
    p = detect(url)
    if not p or p.key != key:
        return jr({"ok": False, "error": f"Il link non è di {BY_KEY[key].name}"}, 400)
    t0 = time.time()
    _, res = check_download(url)
    ok = res.kind != ERROR and bool(res.url)
    n = 1 if isinstance(res.url, str) else len(res.url or [])
    if save:
        if ok or data.get("force"):
            set_test_url(key, url if url != TEST_URLS[key] else None)
        else:
            return jr({"ok": False, "tested": False, "error": "Il link non funziona: non salvato",
                       "ms": int((time.time() - t0) * 1000)})
    fn = current_app.config.get("SET_STATUS_FN")
    if fn:
        fn(key, "ok" if ok else "error")
    return jr({"ok": ok, "tested": True, "items": n, "kind": res.kind, "url": test_urls()[key] if save else url,
               "ms": int((time.time() - t0) * 1000)})


@bp.route("/admin/api/system/<action>", methods=["POST"])
@login_required
def system_action(action: str):
    data = request.get_json(silent=True) or {}
    if action == "status":
        fn = current_app.config.get("REFRESH_STATUS_FN")
        if fn:
            fn()
        return jr({"ok": True})
    if action == "clean-temp":
        n = 0
        for f in TEMP_DIR.glob("*"):
            if f.is_file():
                f.unlink(missing_ok=True)
                n += 1
        return jr({"ok": True, "deleted": n})
    if action == "vacuum":
        with db.db() as c:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn = db.connect()
        try:
            conn.execute("VACUUM")
            conn.execute("PRAGMA optimize")
        finally:
            conn.close()
        return jr({"ok": True})
    if action == "totp-reset":
        # nuovo telefono / nuova app: si conferma con il codice attuale, al prossimo accesso si riconfigura
        me = current_admin()
        secret = totp_secret() if me["id"] == 0 else admins.totp_get(me["id"])[0]
        if secret and totp_ok(secret, data.get("code", "")):
            if me["id"] == 0:
                db.meta_set("totp_secret", "")
                db.meta_set("totp_pending", "")
            else:
                admins.reset_2fa(me["id"])
            session.clear()
            return jr({"ok": True})
        return jr({"ok": False, "error": "Codice non valido"}, 400)
    if action == "test-mail":
        if not smtp_ready():
            return jr({"ok": False, "error": "SMTP non configurato"}, 400)
        try:
            _send_mail(ADMIN_EMAIL, "Test email · SocialMediaDown", "L'invio delle email funziona ✅")
            return jr({"ok": True})
        except Exception as exc:  # noqa: BLE001
            return jr({"ok": False, "error": str(exc)}, 500)
    return jr({"ok": False}, 400)


# ═════════════════════════════════════════════════════════════════════════════
# File
# ═════════════════════════════════════════════════════════════════════════════

@bp.route("/admin/avatar/<path:filename>")
@login_required
def avatar(filename: str):
    """Compatibilità con i vecchi link: le foto ora sono nel DB (base64)."""
    svg = base64.b64decode(avatars.default(Path(filename).stem).split(",", 1)[1])
    return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": "max-age=86400"})


# ═════════════════════════════════════════════════════════════════════════════
# News: annuncio aggiornamento (manuale) e pubblicità settimanale
# ═════════════════════════════════════════════════════════════════════════════

_news: dict = {"running": False}
_news_lock = threading.Lock()
NEWS_RATE = 0.04                  # ~25 messaggi/s: sotto il limite Telegram (30/s)


def _tg_send(chat_id, text: str, markup: str | None) -> str:
    """'ok' | 'blocked' | 'failed' — ritenta da solo dopo un 429."""
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = markup
    for _ in range(3):
        try:
            r = http().post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=payload, timeout=15).json()
        except Exception:  # noqa: BLE001
            return "failed"
        if r.get("ok"):
            return "ok"
        code = r.get("error_code")
        if code == 429:
            time.sleep(float((r.get("parameters") or {}).get("retry_after", 3)) + 1)
            continue
        if code == 403 or "chat not found" in (r.get("description") or "").lower():
            db.set_blocked(chat_id, True)
            return "blocked"
        return "failed"
    return "failed"


def _news_run(recipients: list[tuple[str, str | None, str]], version: str, site: bool,
              cancel: threading.Event) -> None:
    job = _news
    try:
        for chat_id, chosen, tg_lang in recipients:
            if cancel.is_set():
                break
            lang, picker = news.resolve(chosen, tg_lang)
            text, rows = news.update_message(lang, version, site, picker, news.hint_lang(chosen, tg_lang))
            res = _tg_send(chat_id, text, news.api_markup(rows))
            if res == "failed" and lang != news.FALLBACK:     # errore con la traduzione → inglese + scelta lingua
                text, rows = news.update_message(news.FALLBACK, version, site, picker=True)
                res = _tg_send(chat_id, text, news.api_markup(rows))
                if res == "ok":
                    with _news_lock:
                        job["fallback"] = job.get("fallback", 0) + 1
            with _news_lock:
                job["done"] += 1
                job[res] = job.get(res, 0) + 1
            time.sleep(NEWS_RATE)
    finally:
        with _news_lock:
            job.update(running=False, cancelled=cancel.is_set(), ended=time.time())
        news.log_send("update", version, job.get("ok", 0), job["total"], job.get("blocked", 0),
                      job.get("failed", 0), cancel.is_set())


def _news_public() -> dict:
    j = {k: v for k, v in _news.items() if k != "cancel"}
    if j.get("running") and j.get("done"):
        j["eta"] = int((time.time() - j["started"]) / j["done"] * (j["total"] - j["done"]))
    return j


@bp.route("/admin/news")
@login_required
def news_page():
    cfg = news.promo_settings()
    recipients = db.news_recipients()
    langs: dict[str, int] = {}
    unset = hinted = 0
    for _, chosen, tg_lang in recipients:
        code, picker = news.resolve(chosen, tg_lang)
        langs[code] = langs.get(code, 0) + 1
        unset += picker
        hinted += news.hint_lang(chosen, tg_lang) is not None
    upd_text, upd_rows = news.update_message("it", __version__)
    promo_text, promo_rows = news.promo_message("it", cfg["site_button"])
    weekly = len(recipients) if cfg["mode"] == "all" else -(-len(recipients) // 4)
    return render_template(
        "admin/news.html", version=__version__, total=len(recipients), langs=[(lang_name(c), n) for c, n in sorted(langs.items(), key=lambda x: -x[1])],
        cfg=cfg, days=news.DAYS, history=news.history(), already=news.version_sent(__version__),
        upd_text=upd_text, upd_rows=upd_rows, promo_text=promo_text, promo_rows=promo_rows, weekly=weekly,
        site_label=t("it", "bot.btn_site"), can_send=bool(TOKEN), unset=unset, hinted=hinted)


@bp.route("/admin/api/news", methods=["GET", "POST", "DELETE"])
@login_required
def news_send():
    """POST {version, site, test?, force?} invia l'annuncio (test = solo a me), GET avanzamento, DELETE ferma."""
    with _news_lock:
        if request.method == "GET":
            return jr(_news_public())
        if request.method == "DELETE":
            if _news.get("running") and _news.get("cancel"):
                _news["cancel"].set()
            return jr({"ok": True})
        if _news.get("running"):
            return jr({"ok": False, "error": "Invio già in corso", **_news_public()}, 409)
    if not TOKEN:
        return jr({"ok": False, "error": "BOT_TOKEN mancante"}, 400)
    data = request.get_json(silent=True) or {}
    version = str(data.get("version") or __version__).strip()[:20]
    if not re.fullmatch(r"\d+(\.\d+){1,3}[a-z0-9.-]*", version):
        return jr({"ok": False, "error": "Versione non valida (es. 2.9.0)"}, 400)
    site = bool(data.get("site", True))
    if data.get("test"):
        from core.config import ADMIN_ID
        if not ADMIN_ID:
            return jr({"ok": False, "error": "ADMIN_ID non impostato"}, 400)
        lang, picker, hint = _my_langs(ADMIN_ID)
        text, rows = news.update_message(lang, version, site, picker, hint)
        res = _tg_send(ADMIN_ID, text, news.api_markup(rows))
        return jr({"ok": res == "ok", "lang": lang_name(lang),
                   "error": None if res == "ok" else "Invio di prova non riuscito"})
    prev = news.version_sent(version)
    if prev and not data.get("force"):
        return jr({"ok": False, "confirm": True,
                   "error": f"La versione {version} è già stata annunciata il {prev['ts']} a {prev['sent']} utenti"})
    recipients = db.news_recipients()
    if not recipients:
        return jr({"ok": False, "error": "Nessun utente a cui inviare"})
    cancel = threading.Event()
    with _news_lock:
        _news.clear()
        _news.update(running=True, cancel=cancel, total=len(recipients), done=0, ok=0, blocked=0, failed=0, fallback=0,
                     version=version, started=time.time(), ended=None, cancelled=False)
    threading.Thread(target=_news_run, args=(recipients, version, site, cancel), name="news", daemon=True).start()
    return jr({"ok": True, **_news_public()})


def _my_langs(chat_id) -> tuple[str, bool, str | None]:
    """La prova arriva come la riceverebbe l'admin nell'invio vero (lingua scelta, bandiere, avviso)."""
    chosen, tg_lang = db.recipient_langs(chat_id)
    lang, picker = news.resolve(chosen, tg_lang)
    return lang, picker, news.hint_lang(chosen, tg_lang)


@bp.route("/admin/api/promo", methods=["POST"])
@login_required
def promo_save():
    """Salva le impostazioni della pubblicità; {test: true} la invia solo a me."""
    data = request.get_json(silent=True) or {}
    if data.get("test"):
        from core.config import ADMIN_ID
        lang, picker, hint = _my_langs(ADMIN_ID)
        text, rows = news.promo_message(lang, news.promo_settings()["site_button"], picker, hint)
        res = _tg_send(ADMIN_ID, text, news.api_markup(rows)) if ADMIN_ID and TOKEN else "failed"
        return jr({"ok": res == "ok", "lang": lang_name(lang),
                   "error": None if res == "ok" else "Invio di prova non riuscito"})
    return jr({"ok": True, "cfg": news.save_promo_settings(data)})


# ═════════════════════════════════════════════════════════════════════════════
# Donazioni e limite di utilizzo
# ═════════════════════════════════════════════════════════════════════════════

def _user_lang(chat_id) -> str:
    chosen, tg_lang = db.recipient_langs(chat_id)
    return news.resolve(chosen, tg_lang)[0]


@bp.route("/admin/donazioni")
@login_required
def donations_page():
    ov = quota.overview()
    pending = quota.claims("pending")
    for c in pending:
        st = quota.status(c["user_id"])
        c.update(code=quota.code(c["user_id"]), used=st["used"], avatar=avatar_url(c["user_id"], c["name"]))
    for m in ov["months"]:
        for u in m["top"]:
            u["avatar"] = avatar_url(u["user_id"], u["name"])
    sups = quota.supporters()
    for x in sups:
        x["avatar"] = avatar_url(x["user_id"], x["name"])
    return render_template("admin/donations.html", ov=ov, cfg=ov["cfg"], pending=pending, supporters=sups,
                           history=[c for c in quota.claims(limit=30) if c["status"] != "pending"],
                           paypal=quota.paypal_url(ov["cfg"]), amount=quota.fmt_amount(ov["cfg"]["amount"]),
                           page=quota.donate_page())


@bp.route("/admin/api/donazioni", methods=["POST"])
@login_required
def donations_api():
    """{settings: {...}} salva · {claim: id, ok: bool} conferma/rifiuta · {unlock|revoke: user_id}."""
    data = request.get_json(silent=True) or {}
    if "settings" in data:
        return jr({"ok": True, "cfg": quota.save_settings(data["settings"] or {})})
    if "claim" in data:
        res = quota.resolve(int(data["claim"]), bool(data.get("ok")))
        if not res:
            return jr({"ok": False, "error": "Richiesta già gestita"}, 409)
        lang = res.get("lang") or "en"
        text = (t(lang, "bot.donation_ok", until=res["until"].strftime("%d/%m/%Y")) if res["status"] == "ok"
                else t(lang, "bot.donation_no", code=quota.code(res["user_id"])))
        _tg_send(res["user_id"], text, None)
        return jr({"ok": True, "status": res["status"]})
    if data.get("unlock"):
        uid = str(data["unlock"]).strip()
        if not uid.lstrip("-").isdigit():
            return jr({"ok": False, "error": "Chat ID non valido"}, 400)
        until = quota.grant(uid)
        _tg_send(uid, t(_user_lang(uid), "bot.donation_ok", until=until.strftime("%d/%m/%Y")), None)
        return jr({"ok": True, "until": until.strftime("%d/%m/%Y")})
    if data.get("revoke"):
        quota.revoke(str(data["revoke"]))
        return jr({"ok": True})
    return jr({"ok": False}, 400)


# ═════════════════════════════════════════════════════════════════════════════
# Amministratori (solo il proprietario li gestisce)
# ═════════════════════════════════════════════════════════════════════════════

@bp.route("/admin/api/admins", methods=["GET", "POST"])
@login_required
@owner_required
def admins_api():
    """GET elenco · POST {action: add|delete|reset2fa|password|telegram, ...}."""
    if request.method == "GET":
        return jr({"ok": True, "admins": admins.all_admins()})
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    try:
        if action == "add":
            new = admins.create(data.get("username", ""), data.get("password", ""), data.get("telegram_id"))
            return jr({"ok": True, **new})
        aid = int(data.get("id") or 0)
        if not aid:
            return jr({"ok": False, "error": "Admin non indicato"}, 400)
        if action == "delete":
            admins.delete(aid)
        elif action == "reset2fa":
            admins.reset_2fa(aid)
        elif action == "password":
            admins.set_password(aid, data.get("password", ""))
        elif action == "telegram":
            admins.set_telegram(aid, data.get("telegram_id"))
        else:
            return jr({"ok": False, "error": "Azione sconosciuta"}, 400)
        return jr({"ok": True})
    except ValueError as exc:
        return jr({"ok": False, "error": str(exc)}, 400)

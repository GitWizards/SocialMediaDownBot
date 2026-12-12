"""
Limite di utilizzo + sblocco con donazione.

- Ogni utente ha N download gratuiti per periodo (mese solare o settimana da lunedì).
- Contano solo i download andati a buon fine (anche quelli serviti dalla cache).
- Oltre il limite: donazione di 1 € su PayPal.me → l'utente tocca "Ho donato" → l'admin conferma
  (da Telegram o dal gestionale) → download illimitati per SUPPORT_DAYS giorni.
- L'admin non ha limiti. Il sito resta libero.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import orjson

from . import db
from .config import ADMIN_ID

DEFAULTS = {"enabled": True, "limit": 30, "period": "month", "days": 30, "amount": 1, "paypal": "fast0n"}
FMT = "%Y-%m-%d %H:%M:%S"


# ─── Impostazioni ────────────────────────────────────────────────────────────

def settings() -> dict:
    try:
        saved = orjson.loads(db.meta_get("quota_settings", "") or "{}")
    except orjson.JSONDecodeError:
        saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def save_settings(data: dict) -> dict:
    cfg = settings()
    if "enabled" in data:
        cfg["enabled"] = bool(data["enabled"])
    for key, lo, hi in (("limit", 1, 10000), ("days", 1, 366)):
        if str(data.get(key, "")).strip().isdigit():
            cfg[key] = max(lo, min(hi, int(data[key])))
    if "amount" in data:                                   # anche decimali: 0,50 € va bene
        try:
            cfg["amount"] = round(max(0.1, min(100.0, float(str(data["amount"]).replace(",", ".")))), 2)
        except ValueError:
            pass
    if data.get("period") in ("month", "week"):
        cfg["period"] = data["period"]
    if isinstance(data.get("paypal"), str) and data["paypal"].strip():
        cfg["paypal"] = data["paypal"].strip().strip("/").split("/")[-1][:40]
    db.meta_set("quota_settings", orjson.dumps(cfg).decode())
    return cfg


# ─── Periodo ─────────────────────────────────────────────────────────────────

def period_bounds(period: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """(inizio, prossimo azzeramento) del periodo corrente."""
    now = now or datetime.now()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=7)
    start = day.replace(day=1)
    nxt = (start + timedelta(days=32)).replace(day=1)
    return start, nxt


# ─── Stato utente ────────────────────────────────────────────────────────────

def is_admin(user_id) -> bool:
    """Proprietario o admin con ID Telegram: nessun limite."""
    from .admins import is_telegram_admin
    return (bool(ADMIN_ID) and str(user_id) == str(ADMIN_ID)) or is_telegram_admin(user_id)


def used(user_id, cfg: dict | None = None) -> int:
    cfg = cfg or settings()
    start, _ = period_bounds(cfg["period"])
    with db.db() as conn:
        return conn.execute("SELECT COUNT(*) FROM messages WHERE user_id = ? AND status = 'success' AND ts >= ?",
                            (str(user_id), start.strftime(FMT))).fetchone()[0]


def supporter_until(user_id) -> datetime | None:
    with db.db() as conn:
        row = conn.execute("SELECT until FROM supporters WHERE user_id = ?", (str(user_id),)).fetchone()
    if not row:
        return None
    until = datetime.strptime(row[0], FMT)
    return until if until > datetime.now() else None


def status(user_id) -> dict:
    cfg = settings()
    n = used(user_id, cfg)
    _, reset = period_bounds(cfg["period"])
    sup = supporter_until(user_id)
    unlimited = is_admin(user_id) or not cfg["enabled"] or sup is not None
    return {"used": n, "limit": cfg["limit"], "left": max(0, cfg["limit"] - n), "reset": reset,
            "supporter_until": sup, "unlimited": unlimited, "allowed": unlimited or n < cfg["limit"],
            "period": cfg["period"], "enabled": cfg["enabled"]}


def code(user_id) -> str:
    """Codice breve da scrivere nella nota PayPal (identifica l'utente)."""
    n, out = abs(int(user_id)), ""
    alphabet = "0123456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    while n:
        n, r = divmod(n, len(alphabet))
        out = alphabet[r] + out
    return "SMD-" + (out or "0")


def amount_raw(amount) -> str:
    """1 → '1' · 0.5 → '0.50' (formato per PayPal.me)."""
    a = float(amount)
    return str(int(a)) if a.is_integer() else f"{a:.2f}"


def fmt_amount(amount, lang: str = "it") -> str:
    """Importo leggibile: 1 → '1', 0.5 → '0,50' (punto solo in inglese)."""
    raw = amount_raw(amount)
    return raw if lang == "en" else raw.replace(".", ",")


def paypal_url(cfg: dict | None = None) -> str:
    cfg = cfg or settings()
    return f"https://paypal.me/{cfg['paypal']}/{amount_raw(cfg['amount'])}EUR"


def donate_page(user_id=None, lang: str = "it") -> str:
    """Pagina del sito con anteprima (importo, giorni, codice): è il link che appare nel messaggio del bot."""
    from urllib.parse import urlencode
    from .config import PUBLIC_BASE_URL
    q = {"lang": lang, **({"c": code(user_id)} if user_id else {})}
    return f"{PUBLIC_BASE_URL}/dona?{urlencode(q)}"


# ─── Sostenitori ─────────────────────────────────────────────────────────────

def grant(user_id, days: int | None = None) -> datetime:
    """Sblocco per N giorni (si somma a uno sblocco ancora attivo)."""
    days = days or settings()["days"]
    base = max(datetime.now(), supporter_until(user_id) or datetime.now())
    until = base + timedelta(days=days)
    now = datetime.now().strftime(FMT)
    with db.db() as conn:
        conn.execute(
            "INSERT INTO supporters (user_id, until, donations, updated_at) VALUES (?, ?, 1, ?)"
            " ON CONFLICT(user_id) DO UPDATE SET until = excluded.until, donations = donations + 1,"
            " updated_at = excluded.updated_at", (str(user_id), until.strftime(FMT), now))
    return until


def revoke(user_id) -> None:
    with db.db() as conn:
        conn.execute("UPDATE supporters SET until = ?, updated_at = ? WHERE user_id = ?",
                     (datetime.now().strftime(FMT), datetime.now().strftime(FMT), str(user_id)))


def supporters() -> list[dict]:
    with db.db() as conn:
        rows = conn.execute(
            "SELECT s.user_id, s.until, s.donations, s.updated_at,"
            " (SELECT name FROM messages WHERE user_id = s.user_id ORDER BY id DESC LIMIT 1)"
            " FROM supporters s ORDER BY s.until DESC").fetchall()
    now = datetime.now().strftime(FMT)
    return [{"user_id": r[0], "until": r[1], "donations": r[2], "updated_at": r[3], "name": r[4] or r[0],
             "active": r[1] > now} for r in rows]


# ─── Richieste "Ho donato" ───────────────────────────────────────────────────

def claim(user_id, name: str, lang: str) -> int | None:
    """Nuova richiesta di sblocco; None se ce n'è già una in attesa."""
    with db.db() as conn:
        if conn.execute("SELECT 1 FROM donation_claims WHERE user_id = ? AND status = 'pending'",
                        (str(user_id),)).fetchone():
            return None
        cur = conn.execute("INSERT INTO donation_claims (user_id, name, lang, ts) VALUES (?, ?, ?, ?)",
                           (str(user_id), name, lang, datetime.now().strftime(FMT)))
        return int(cur.lastrowid)


def get_claim(claim_id: int) -> dict | None:
    with db.db() as conn:
        r = conn.execute("SELECT id, user_id, name, lang, ts, status FROM donation_claims WHERE id = ?",
                         (int(claim_id),)).fetchone()
    return dict(zip(("id", "user_id", "name", "lang", "ts", "status"), r)) if r else None


def resolve(claim_id: int, ok: bool) -> dict | None:
    """Chiude una richiesta in attesa; se ok sblocca l'utente. None se già gestita."""
    c = get_claim(claim_id)
    if not c or c["status"] != "pending":
        return None
    with db.db() as conn:
        conn.execute("UPDATE donation_claims SET status = ?, resolved_at = ? WHERE id = ?",
                     ("ok" if ok else "no", datetime.now().strftime(FMT), int(claim_id)))
    c["status"] = "ok" if ok else "no"
    if ok:
        c["until"] = grant(c["user_id"])
    return c


def claims(status: str | None = None, limit: int = 50) -> list[dict]:
    q = "SELECT id, user_id, name, lang, ts, status, resolved_at FROM donation_claims"
    args: tuple = ()
    if status:
        q += " WHERE status = ?"
        args = (status,)
    with db.db() as conn:
        rows = conn.execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    return [dict(zip(("id", "user_id", "name", "lang", "ts", "status", "resolved_at"), r)) for r in rows]


# ─── Statistiche per il gestionale ───────────────────────────────────────────

def overview(top: int = 15) -> dict:
    """
    Stato del periodo corrente + CLASSIFICA MESE PER MESE (ultimi 12 mesi): per ogni mese gli utenti che
    hanno scaricato di più, con il totale del mese e se avrebbero superato il limite attuale
    (con il periodo settimanale: se l'hanno superato in almeno una settimana di quel mese).
    """
    cfg = settings()
    start, reset = period_bounds(cfg["period"])
    bucket = "%Y-%m" if cfg["period"] == "month" else "%Y-%W"
    with db.db() as conn:
        current = conn.execute(
            "SELECT user_id, COUNT(*) FROM messages WHERE status = 'success' AND user_id IS NOT NULL AND ts >= ?"
            " GROUP BY user_id", (start.strftime(FMT),)).fetchall()
        rows = conn.execute(
            f"SELECT strftime('%Y-%m', ts), user_id, strftime('{bucket}', ts), COUNT(*), MAX(name) FROM messages"
            f" WHERE status = 'success' AND user_id IS NOT NULL AND ts >= date('now', 'start of month', '-11 months')"
            f" GROUP BY 1, 2, 3").fetchall()
    per: dict[str, dict[str, dict]] = {}                  # mese → utente → {total, peak, name}
    for month, uid, _, n, name in rows:
        u = per.setdefault(month, {}).setdefault(uid, {"user_id": uid, "name": name or uid, "total": 0, "peak": 0})
        u["total"] += n
        u["peak"] = max(u["peak"], n)
    months = []
    first = datetime.now().replace(day=1)
    for _ in range(12):                                   # tutti i 12 mesi, anche quelli senza attività
        key = first.strftime("%Y-%m")
        users = sorted(per.get(key, {}).values(), key=lambda u: -u["total"])
        for u in users:
            u["admin"] = is_admin(u["user_id"])
            u["over"] = not u["admin"] and u["peak"] > cfg["limit"]
        months.append({"month": key, "active": len(users), "downloads": sum(u["total"] for u in users),
                       "over": sum(1 for u in users if u["over"]), "top": users[:top]})
        first = (first - timedelta(days=1)).replace(day=1)
    at_limit = sum(1 for uid, n in current if n >= cfg["limit"] and not is_admin(uid))
    return {"cfg": cfg, "start": start, "reset": reset, "active": len(current), "at_limit": at_limit, "months": months}

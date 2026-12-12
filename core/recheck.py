"""
Ricontrollo dei link in errore — comune a gestionale (tasto) e bot (08:00 · 16:00 · 00:00).

- Gira in un thread con pochi worker: sito e bot restano liberi.
- Un lock di sistema (flock) impedisce due ricontrolli insieme, anche tra bot e sito.
- Link tornato a funzionare → le richieste diventano "OK" e chi l'aveva chiesto lo riceve in chat
  (coda resend_queue, svuotata dal bot).
- Le piattaforme in manutenzione si saltano. Nessuna scrittura nel registro errori (check_download è muto).
"""
from __future__ import annotations

import fcntl
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import db, errors, maintenance, resend
from .config import ROOT
from .platforms import detect

WORKERS = 3
LIMIT = 3000
_state: dict = {"running": False}
_lock = threading.Lock()


def _targets(days: int) -> tuple[list[tuple[str, int]], int]:
    where, args = "status = 'error'", []
    if days:
        where += " AND ts >= datetime('now', ?)"
        args.append(f"-{days} days")
    with db.db() as c:
        rows = c.execute(f"SELECT message_user, COUNT(*) FROM messages WHERE {where} AND message_user LIKE 'http%'"
                         f" GROUP BY message_user ORDER BY MAX(id) DESC LIMIT {LIMIT}", args).fetchall()
    urls, skipped = [], 0
    for url, n in rows:
        p = detect(url or "")
        if not p:
            continue
        if maintenance.blocked(p.key):
            skipped += 1
            continue
        urls.append((url, n))
    return urls, skipped


def _run(urls: list[tuple[str, int]], cancel: threading.Event, flock, on_done) -> None:
    from downloaders import ERROR
    from downloaders.base import check_download

    job = _state

    def one(item: tuple[str, int]) -> None:
        url, n = item
        if cancel.is_set():
            return
        p = detect(url)
        errors.CONTEXT.set({"place": "ricontrollo", "url": url})
        try:
            _, res = check_download(url)
            ok = res.kind != ERROR and bool(res.url or res.kind == "text")
        except Exception:  # noqa: BLE001
            ok = False
        resent = 0
        if ok:
            resent = resend.enqueue_url(url)                  # chi l'aveva chiesto lo riceve in chat
            with db.db() as c:                                # tutte le richieste con quel link tornano "OK"
                c.execute("UPDATE messages SET status = 'success' WHERE message_user = ? AND status = 'error'", (url,))
        with _lock:
            job["done"] += 1
            key = p.key if p else "altro"
            stat = job["by_platform"].setdefault(key, [0, 0])
            if ok:
                job["fixed"] += 1
                job["fixed_rows"] += n
                job["resent"] += resent
                stat[0] += 1
                job["recent"] = ([{"url": url, "platform": key}] + job["recent"])[:12]
            else:
                stat[1] += 1

    try:
        with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="recheck") as pool:
            list(pool.map(one, urls))
    finally:
        with _lock:
            job.update(running=False, cancelled=cancel.is_set(), ended=time.time())
            summary = public()
        try:
            db.meta_set("recheck_last", f"{time.strftime('%Y-%m-%d %H:%M')}|{job.get('origin', '')}|"
                                        f"{job['done']}|{job['fixed']}|{job['resent']}")
        except Exception:  # noqa: BLE001
            pass
        fcntl.flock(flock, fcntl.LOCK_UN)
        flock.close()
        if on_done:
            try:
                on_done(summary)
            except Exception:  # noqa: BLE001
                pass


def start(days: int = 0, origin: str = "manuale", on_done=None) -> dict:
    """
    Avvia il ricontrollo (days=0: tutti i link in errore). Ritorna lo stato pubblico, oppure
    {"ok": False, "error": …} se è già in corso (qui o nell'altro processo) o se non c'è nulla da fare.
    """
    with _lock:
        if _state.get("running"):
            return {"ok": False, "error": "Ricontrollo già in corso", **public()}
    flock = open(ROOT / ".recheck.lock", "a+")  # noqa: SIM115 — resta aperto finché il thread lavora
    try:
        fcntl.flock(flock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        flock.close()
        return {"ok": False, "error": "Ricontrollo già in corso (avviato dal bot o dal sito)"}
    urls, skipped = _targets(days)
    if not urls:
        fcntl.flock(flock, fcntl.LOCK_UN)
        flock.close()
        return {"ok": False, "error": "Nessun link in errore da ricontrollare"
                                      + (f" ({skipped} in manutenzione)" if skipped else "")}
    cancel = threading.Event()
    with _lock:
        _state.clear()
        _state.update(running=True, cancel=cancel, total=len(urls), done=0, fixed=0, fixed_rows=0, resent=0,
                      skipped=skipped, days=days, origin=origin, started=time.time(), ended=None, cancelled=False,
                      by_platform={}, recent=[])
    threading.Thread(target=_run, args=(urls, cancel, flock, on_done), name="recheck-errors", daemon=True).start()
    return {"ok": True, **public()}


def stop() -> None:
    with _lock:
        if _state.get("running") and _state.get("cancel"):
            _state["cancel"].set()


def public() -> dict:
    """Stato senza oggetti interni, con ETA e riepilogo per piattaforma (chiamare anche sotto _lock)."""
    from .platforms import PLATFORMS
    j = {k: v for k, v in _state.items() if k != "cancel"}
    if j.get("running") and j.get("done"):
        j["eta"] = int((time.time() - j["started"]) / j["done"] * (j["total"] - j["done"]))
    names = {p.key: p.name for p in PLATFORMS}
    j["by_platform"] = [{"key": k, "name": names.get(k, k), "fixed": v[0], "broken": v[1]}
                        for k, v in sorted((j.get("by_platform") or {}).items(), key=lambda x: -sum(x[1]))]
    return j


def status() -> dict:
    with _lock:
        return public()


def last() -> dict | None:
    """Ultimo ricontrollo concluso (anche quelli automatici del bot)."""
    raw = db.meta_get("recheck_last", "") or ""
    parts = raw.split("|")
    if len(parts) != 5:
        return None
    return {"when": parts[0], "origin": parts[1], "done": int(parts[2]), "fixed": int(parts[3]), "resent": int(parts[4])}

"""
Link risolti → rinvio automatico in chat.

Il gestionale (ricontrollo dei link in errore o "Riprova il download") mette in coda le chat che
avevano chiesto quel link; il bot svuota la coda ogni pochi secondi e manda il contenuto con un
breve messaggio "ora funziona". Le richieste dal sito (nessuna chat) vengono ignorate.
"""
from __future__ import annotations

from datetime import datetime

from . import db

WEB_CHATS = ("-100", "-200", "")        # richieste dal sito, non hanno una chat Telegram
FMT = "%Y-%m-%d %H:%M:%S"


def enqueue_url(url: str, request_id: int | None = None) -> int:
    """Accoda tutte le chat che hanno ancora quel link in errore (una volta per chat)."""
    with db.db() as conn:
        q = ("SELECT m.chat_id, MAX(m.id), MAX(m.language) FROM messages m"
             " LEFT JOIN users u ON u.chat_id = m.chat_id"
             " WHERE m.message_user = ? AND m.status = 'error' AND COALESCE(u.blocked, 0) = 0")
        args: tuple = (url,)
        if request_id is not None:
            q += " AND m.id = ?"
            args = (url, int(request_id))
        rows = conn.execute(q + " GROUP BY m.chat_id", args).fetchall()
        n = 0
        for chat_id, rid, lang in rows:
            if chat_id in WEB_CHATS:
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO resend_queue (chat_id, url, lang, request_id, created_at) VALUES (?,?,?,?,?)",
                (chat_id, url, lang, rid, datetime.now().strftime(FMT)))
            n += cur.rowcount
        return n


def pending(limit: int = 5) -> list[dict]:
    with db.db() as conn:
        rows = conn.execute("SELECT id, chat_id, url, lang, request_id FROM resend_queue WHERE status = 'pending'"
                            " ORDER BY id LIMIT ?", (limit,)).fetchall()
    return [dict(zip(("id", "chat_id", "url", "lang", "request_id"), r)) for r in rows]


def mark(item_id: int, ok: bool) -> None:
    with db.db() as conn:
        conn.execute("DELETE FROM resend_queue WHERE id != ? AND chat_id = (SELECT chat_id FROM resend_queue WHERE id = ?)"
                     " AND url = (SELECT url FROM resend_queue WHERE id = ?) AND status = ?",
                     (item_id, item_id, item_id, "sent" if ok else "failed"))
        conn.execute("UPDATE resend_queue SET status = ?, sent_at = ? WHERE id = ?",
                     ("sent" if ok else "failed", datetime.now().strftime(FMT), item_id))


def stats() -> dict:
    with db.db() as conn:
        return dict(conn.execute("SELECT status, COUNT(*) FROM resend_queue GROUP BY status").fetchall())

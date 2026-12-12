"""
Diagnostica di un link, passo per passo, eseguita SUL SERVER (stessa rete e stesso IP del bot).

    poetry run python scripts/prova_link.py https://vm.tiktok.com/ZN8aVyuwS/

Mostra: versione, servizi raggiungibili (e se c'è la protezione Cloudflare), risultato del downloader,
file prodotto. Non scrive nel registro errori e non manda nulla su Telegram.
Copia tutto l'output e mandalo a Claude.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import errors  # noqa: E402
from core.config import ROOT  # noqa: E402
from core.http import new_session  # noqa: E402

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0 Safari/537.36"}


def step(title: str) -> None:
    print(f"\n── {title}")


def probe(name: str, url: str, **kw) -> None:
    s = new_session()
    t = time.time()
    try:
        r = s.get(url, timeout=15, headers=UA, **kw)
        body = r.text[:160].replace("\n", " ")
        cf = " ⚠️ CLOUDFLARE" if r.status_code == 403 or "Just a moment" in body else ""
        print(f"  {name:<22} {r.status_code} {time.time() - t:4.1f}s{cf}  {body[:110]}")
    except Exception as exc:  # noqa: BLE001
        print(f"  {name:<22} ERRORE {type(exc).__name__}: {str(exc)[:120]}")


def main() -> None:
    if len(sys.argv) < 2:
        print("Uso: poetry run python scripts/prova_link.py <link>")
        sys.exit(1)
    url = sys.argv[1].strip()
    errors.MUTED.set(True)

    step("Versione")
    print("  VERSION:", (ROOT / "VERSION").read_text().strip())

    step("Servizi raggiungibili da questo server")
    probe("tikwm /api", "https://www.tikwm.com/api/", params={"url": url, "hd": 0})
    probe("tikwm home", "https://www.tikwm.com/")
    probe("ssstik home", "https://ssstik.io/")
    probe("tikdown home", "https://tikdown.com/")
    if "tiktok" in url:
        from downloaders.tiktok import ssstik, tikdown
        for name, fn in (("ssstik", ssstik), ("tikdown", tikdown)):
            d = fn(url)
            print(f"  {name:<14} → {'OK ' + d['download_url'][:60] if d else 'nessun video'}")
    probe("threadsdown", "https://threadsdown.to/")
    probe("fxtwitter", "https://api.fxtwitter.com/i/status/1777699997418729532")
    probe("instagram embed", "https://www.instagram.com/p/C95Ex6yp7vl/embed/captioned/")

    from downloaders import download, reason_of
    from downloaders.base import CHECK_ONLY, local_path

    if "tiktok.com" in url:
        from downloaders import tiktok
        step("TikTok: link corto risolto")
        print("  ", tiktok.expand(url))
        try:
            from core.http import session
            r = session().get(url, headers=tiktok._UA, timeout=12)
            for h in r.history:
                print(f"     redirect {h.status_code} → {h.headers.get('Location', '')[:110]}")
            print(f"     arrivo → {r.url[:110]}")
        except Exception as exc:  # noqa: BLE001
            print("     redirect non leggibili:", exc)

    step("Downloader (solo verifica, senza scaricare)")
    tok = CHECK_ONLY.set(True)
    t = time.time()
    p, res = download(url)
    CHECK_ONLY.reset(tok)
    print(f"  {time.time() - t:.1f}s piattaforma={p.key if p else None} esito={reason_of(res) or res.kind}")
    print("  ", str(res.url)[:200])

    step("Downloader completo (come il bot)")
    t = time.time()
    p, res = download(url)
    print(f"  {time.time() - t:.1f}s esito={reason_of(res) or res.kind}")
    print("  ", str(res.url)[:200])
    links = res.url if isinstance(res.url, list) else [res.url] if res.url else []
    for link in links[:3]:
        path = local_path(link)
        if path:
            print(f"   file locale: {path.name} · {path.stat().st_size / 1e6:.1f} MB")
            try:
                out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                      "stream=codec_name,width,height:format=duration", "-of", "compact", str(path)],
                                     capture_output=True, text=True, timeout=20)
                print("  ", out.stdout.strip().replace("\n", " | ") or out.stderr.strip()[:200])
            except Exception as exc:  # noqa: BLE001
                print("   ffprobe:", exc)

    step("Ultimi errori registrati per questo link")
    try:
        import sqlite3
        c = sqlite3.connect(errors.ERR_DB)
        rows = c.execute("SELECT last_ts, kind, place, substr(message, 1, 160) FROM errors "
                         "WHERE context LIKE ? OR samples LIKE ? ORDER BY last_ts DESC LIMIT 5",
                         (f"%{url[-12:]}%", f"%{url[-12:]}%")).fetchall()
        for r in rows or [("—", "nessuno", "", "")]:
            print("  ", " · ".join(str(x) for x in r))
    except Exception as exc:  # noqa: BLE001
        print("  ", exc)


if __name__ == "__main__":
    main()

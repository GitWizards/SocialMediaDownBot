"""Configurazione gunicorn per il sito (produzione)."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

bind = f"{os.getenv('WEB_HOST', '0.0.0.0')}:{os.getenv('WEB_PORT', '3636')}"
worker_class = "gthread"
workers = 1          # 1 processo: le cache in memoria (stato servizi, risultati) restano condivise
threads = 16         # download e proxy sono I/O-bound: i thread bastano
timeout = 120
keepalive = 5
accesslog = "-"
errorlog = "-"

_cert = os.getenv("SSL_CERT", "cert/fullchain.pem")
_key = os.getenv("SSL_KEY", "cert/privkey.pem")
if Path(_cert).exists() and Path(_key).exists():
    certfile, keyfile = _cert, _key


def on_starting(server):
    """Una sola istanza del sito: se è già attiva, questa esce subito."""
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from core import singleton
    singleton.acquire("web")

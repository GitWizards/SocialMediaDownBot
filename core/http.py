"""
Sessione HTTP condivisa: connection pooling + retry automatici.
Riutilizzare la stessa sessione evita handshake TLS ripetuti → richieste molto più rapide.
"""
from __future__ import annotations

import threading

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import HTTP_TIMEOUT

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

_local = threading.local()


class _TimeoutSession(requests.Session):
    """Session con timeout di default (requests non ne ha uno)."""

    def request(self, method, url, **kwargs):  # type: ignore[override]
        kwargs.setdefault("timeout", HTTP_TIMEOUT)
        return super().request(method, url, **kwargs)


def _build() -> requests.Session:
    s = _TimeoutSession()
    retry = Retry(
        total=2,
        backoff_factor=0.4,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "HEAD"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    return s


def session() -> requests.Session:
    """Una sessione per thread (requests.Session non è garantita thread-safe)."""
    s = getattr(_local, "session", None)
    if s is None:
        s = _local.session = _build()
    return s


def new_session() -> requests.Session:
    """Sessione isolata (per servizi che usano cookie per richiesta)."""
    return _build()

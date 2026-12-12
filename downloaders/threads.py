"""Threads — via threadsdown.to."""
from __future__ import annotations

from ._threadsdown import fetch
from .base import Result


class ThreadsDownloader:
    def get_url(self, url: str) -> Result:
        return fetch(url)

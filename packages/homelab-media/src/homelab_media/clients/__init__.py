"""HTTP API clients for qBittorrent, Jellyfin, TMDB, and TVDB."""

from __future__ import annotations

import ssl
import threading

import httpx

DEFAULT_HTTP_TIMEOUT = httpx.Timeout(5.0, connect=2.0)

_ssl_lock = threading.Lock()
_ssl_ctx: ssl.SSLContext | None = None


def get_ssl_context() -> ssl.SSLContext:
    """Return a process-wide cached default SSLContext to avoid re-reading CA bundles."""
    global _ssl_ctx
    if _ssl_ctx is None:
        with _ssl_lock:
            if _ssl_ctx is None:
                _ssl_ctx = ssl.create_default_context()
    return _ssl_ctx


__all__ = ["DEFAULT_HTTP_TIMEOUT", "get_ssl_context"]

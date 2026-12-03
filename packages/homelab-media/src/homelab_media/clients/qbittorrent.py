"""qBittorrent WebUI REST API client for querying torrent download states."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from homelab_media.clients import DEFAULT_HTTP_TIMEOUT as DEFAULT_TIMEOUT
from homelab_media.clients import get_ssl_context
from homelab_media.models import TorrentItem


class QBittorrentClient:
    """Client for qBittorrent v2 WebUI REST API."""

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        *,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout

    def fetch_torrents(self) -> tuple[bool, list[TorrentItem]]:
        """Authenticate and fetch all torrents from qBittorrent.

        Returns (is_online, list_of_torrents). Falls back gracefully on network/auth errors.
        """
        try:
            with httpx.Client(base_url=self.base_url, timeout=self.timeout, verify=get_ssl_context()) as client:
                if self.username and self.password:
                    login_resp = client.post(
                        "/api/v2/auth/login",
                        data={"username": self.username, "password": self.password},
                    )
                    if not login_resp.is_success or login_resp.text.strip() == "Fails.":
                        return False, []

                resp = client.get("/api/v2/torrents/info")
                resp.raise_for_status()
                raw_items: list[dict[str, Any]] = resp.json()
        except (httpx.HTTPError, ValueError):
            return False, []

        return True, [
            TorrentItem(
                hash=str(item.get("hash", "")),
                name=str(item.get("name", "")),
                category=str(item.get("category", "")),
                progress=float(item.get("progress", 0.0)),
                state=str(item.get("state", "")),
                dlspeed=int(item.get("dlspeed", 0)),
                eta=int(item.get("eta", 0)),
                size=int(item.get("size", 0)),
                content_path=Path(str(item.get("content_path", ""))),
            )
            for item in raw_items
        ]

    def fetch_completed_files(self, torrent_hash: str) -> tuple[set[str], int]:
        """Return (completed_relative_paths, total_file_count) for a torrent."""
        return self.fetch_completed_files_many([torrent_hash]).get(torrent_hash, (set(), 0))

    def fetch_completed_files_many(
        self, torrent_hashes: list[str], *, max_workers: int = 4
    ) -> dict[str, tuple[set[str], int]]:
        """Fetch per-torrent file lists with one login and bounded concurrent requests."""
        hashes = list(dict.fromkeys(h for h in torrent_hashes if h))
        if not hashes:
            return {}
        try:
            with httpx.Client(base_url=self.base_url, timeout=self.timeout, verify=get_ssl_context()) as client:
                if self.username and self.password:
                    login_resp = client.post(
                        "/api/v2/auth/login",
                        data={"username": self.username, "password": self.password},
                    )
                    if not login_resp.is_success or login_resp.text.strip() == "Fails.":
                        return {h: (set(), 0) for h in hashes}

                def fetch(torrent_hash: str) -> tuple[str, tuple[set[str], int]]:
                    try:
                        resp = client.get("/api/v2/torrents/files", params={"hash": torrent_hash})
                        resp.raise_for_status()
                        raw_files: list[dict[str, Any]] = resp.json()
                        completed = {
                            str(f.get("name", "")) for f in raw_files
                            if float(f.get("progress", 0.0)) >= 1.0 and f.get("name")
                        }
                        return torrent_hash, (completed, len(raw_files))
                    except (httpx.HTTPError, ValueError, TypeError):
                        return torrent_hash, (set(), 0)

                with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(hashes)))) as pool:
                    return dict(pool.map(fetch, hashes))
        except (httpx.HTTPError, ValueError):
            return {h: (set(), 0) for h in hashes}

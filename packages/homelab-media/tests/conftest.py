"""Shared pytest fixtures and test helpers for homelab-media."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from homelab_media.clients.qbittorrent import QBittorrentClient
from homelab_media.clients.tmdb import TmdbClient, TmdbMatch
from homelab_media.config import MediaConfig

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from homelab_media.models import MediaKind, TorrentItem


def make_test_config(tmp_path: Path) -> MediaConfig:
    """Create a MediaConfig rooted under `tmp_path` with `torrents/{tv,movies}` and `media/{tv,movies}`."""
    for subdir in ("torrents/tv", "torrents/movies", "media/tv", "media/movies"):
        (tmp_path / subdir).mkdir(parents=True, exist_ok=True)
    return MediaConfig(torrents_dir=tmp_path / "torrents", media_dir=tmp_path / "media")


def make_sparse_video(path: Path, size: int = 100 * 1024 * 1024) -> Path:
    """Create a sparse regular file of the given size without allocating disk blocks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        f.truncate(size)
    return path


@pytest.fixture
def media_config(tmp_path: Path) -> MediaConfig:
    """Fixture returning a temporary MediaConfig with initialized directory structure."""
    return make_test_config(tmp_path)


@pytest.fixture
def make_video() -> Callable[..., Path]:
    """Fixture returning the `make_sparse_video(path, size=...)` helper."""
    return make_sparse_video


class FakeQBittorrentClient(QBittorrentClient):
    """Typed in-memory fake for QBittorrentClient checked statically by `ty`."""

    def __init__(
        self,
        *,
        online: bool = True,
        torrents: list[TorrentItem] | None = None,
        completed_files: dict[str, tuple[set[str], int]] | None = None,
    ) -> None:
        super().__init__("http://qb.test")
        self.online = online
        self.torrents = torrents if torrents is not None else []
        self.completed_files = completed_files if completed_files is not None else {}

    def fetch_torrents(self) -> tuple[bool, list[TorrentItem]]:
        return self.online, list(self.torrents)

    def fetch_completed_files(self, torrent_hash: str) -> tuple[set[str], int]:
        return self.completed_files.get(torrent_hash, (set(), 0))

    def fetch_completed_files_many(self, torrent_hashes: list[str], *, max_workers: int = 4) -> dict[str, tuple[set[str], int]]:
        return {h: self.fetch_completed_files(h) for h in torrent_hashes}


class FakeTmdbClient(TmdbClient):
    """Typed in-memory fake for TmdbClient checked statically by `ty`."""

    def __init__(
        self,
        resolver: Callable[[MediaKind, str], tuple[TmdbMatch | None, list[TmdbMatch]]] | None = None,
    ) -> None:
        super().__init__(api_key="test")
        self._resolver = resolver

    @property
    def is_configured(self) -> bool:
        return True

    def resolve(self, kind: MediaKind, query: str) -> tuple[TmdbMatch | None, list[TmdbMatch]]:
        if self._resolver is not None:
            return self._resolver(kind, query)
        return None, []

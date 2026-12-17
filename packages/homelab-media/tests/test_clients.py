"""Unit tests for TMDB, qBittorrent, and Jellyfin HTTP clients."""

from __future__ import annotations

import json
import threading
import time

import httpx
from homelab_media.clients.jellyfin import JellyfinClient, JellyfinLibraryAudit
from homelab_media.clients.qbittorrent import QBittorrentClient
from homelab_media.clients.tmdb import TmdbClient
from homelab_media.clients.tvdb import TvdbClient
from homelab_media.config import MediaConfig, is_local_target
from homelab_media.models import MediaKind


def test_tmdb_client_caches_and_resolves_exact_match() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.headers["Authorization"] == "Bearer tok123"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": 1001,
                        "name": "NIPPON SANGOKU: The Three Nations",
                        "original_name": "日本三国",
                        "first_air_date": "2026-04-05",
                    }
                ]
            },
        )

    client = TmdbClient(read_token="tok123", transport=httpx.MockTransport(handler))

    match, _ = client.resolve(MediaKind.TV, "Nippon Sangoku")
    assert match is not None
    assert match.year == 2026
    assert match.folder_name == "NIPPON SANGOKU - The Three Nations (2026)"

    match2, _ = client.resolve(MediaKind.TV, "Nippon Sangoku")
    assert match2 == match
    assert calls == 1


def test_tmdb_client_ambiguous_returns_candidates() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"id": 438631, "title": "Dune", "original_title": "Dune", "release_date": "2021-09-15"},
                    {"id": 841, "title": "Dune", "original_title": "Dune", "release_date": "1984-12-14"},
                ]
            },
        )

    client = TmdbClient(api_key="key123", transport=httpx.MockTransport(handler))

    best, candidates = client.resolve(MediaKind.MOVIE, "Dune")
    assert best is None
    assert len(candidates) == 2
    assert candidates[0].folder_name == "Dune (2021)"
    assert candidates[1].folder_name == "Dune (1984)"


def test_tmdb_client_handles_http_error_gracefully() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"status_message": "Rate limit"})

    client = TmdbClient(api_key="key123", transport=httpx.MockTransport(handler))

    best, candidates = client.resolve(MediaKind.TV, "Some Show")
    assert best is None
    assert candidates == []


def test_qbittorrent_accepts_204_login_and_parses_torrents(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(204)
        if request.url.path == "/api/v2/torrents/info":
            return httpx.Response(
                200,
                json=[
                    {
                        "hash": "abc",
                        "name": "Ramy (2019)",
                        "progress": 1.0,
                        "state": "stalledUP",
                        "size": 1234,
                        "content_path": "/mnt/mango/torrents/tv/Ramy (2019)",
                    }
                ],
            )
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )
    qb = QBittorrentClient("https://qb.local", "ehtesh", "secret")
    online, items = qb.fetch_torrents()
    assert online is True
    assert len(items) == 1
    assert items[0].name == "Ramy (2019)"


def test_qbittorrent_rejects_fails_and_handles_timeout(monkeypatch) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="Fails.")

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )
    qb = QBittorrentClient("https://qb.local", "ehtesh", "wrong")
    online, items = qb.fetch_torrents()
    assert online is False
    assert items == []


def test_qbittorrent_fetch_completed_files(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(200, text="Ok.")
        if request.url.path == "/api/v2/torrents/files":
            return httpx.Response(
                200,
                json=[
                    {"name": "Show/E01.mkv", "progress": 1.0},
                    {"name": "Show/E02.mkv", "progress": 0.52},
                ],
            )
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )
    qb = QBittorrentClient("https://qb.local", "ehtesh", "secret")
    assert qb.fetch_completed_files("abc123") == ({"Show/E01.mkv"}, 2)


def test_qbittorrent_batch_logs_in_once_and_bounds_concurrency(monkeypatch) -> None:
    lock = threading.Lock()
    active = 0
    peak = 0
    logins = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak, logins
        if request.url.path == "/api/v2/auth/login":
            with lock:
                logins += 1
            return httpx.Response(200, text="Ok.")
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return httpx.Response(200, json=[{"name": f"{request.url.params['hash']}.mkv", "progress": 1}])

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw)
    )
    result = QBittorrentClient("https://qb.local", "user", "pass").fetch_completed_files_many(
        [f"hash-{n}" for n in range(12)], max_workers=3
    )
    assert logins == 1
    assert peak == 3
    assert len(result) == 12


def test_media_roots_must_be_mounted_directories_on_same_device(tmp_path, monkeypatch) -> None:
    torrents = tmp_path / "torrents"
    media = tmp_path / "media"
    torrents.mkdir()
    media.mkdir()
    monkeypatch.setattr("homelab_media.config.os.path.ismount", lambda path: path == tmp_path)
    assert is_local_target(MediaConfig(torrents_dir=torrents, media_dir=media))
    monkeypatch.setattr("homelab_media.config.os.path.ismount", lambda _path: False)
    assert not is_local_target(MediaConfig(torrents_dir=torrents, media_dir=media))
    assert not is_local_target(MediaConfig(torrents_dir=torrents, media_dir=tmp_path / "missing"))


def test_jellyfin_client_missing_key_and_success(monkeypatch) -> None:
    jf_no_key = JellyfinClient("https://jf.local", "")
    ok, msg = jf_no_key.trigger_refresh()
    assert ok is False
    assert "JELLYFIN_API_KEY" in msg

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/Library/Refresh"
        return httpx.Response(204)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )
    jf = JellyfinClient("https://jf.local", "secret-token")
    ok, _ = jf.trigger_refresh()
    assert ok is True


def test_jellyfin_identify_unmatched_applies_top_match_and_handles_502(monkeypatch) -> None:
    applied: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Items":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "1",
                            "Name": "Already Matched",
                            "Type": "Series",
                            "ProviderIds": {"Tmdb": "10"},
                            "ImageTags": {"Primary": "abc"},
                        },
                        {"Id": "2", "Name": "Darker than Black", "Type": "Series", "ProviderIds": {}, "ProductionYear": 2007},
                        {"Id": "3", "Name": "False Memory", "Type": "Series", "ProviderIds": {}},
                    ]
                },
            )
        if request.url.path == "/Items/RemoteSearch/Series":
            return httpx.Response(200, json=[{"Name": "Match", "ProviderIds": {"Tmdb": "99"}}])
        if request.url.path == "/Items/RemoteSearch/Apply/2":
            applied.append("2")
            return httpx.Response(204)
        if request.url.path == "/Items/RemoteSearch/Apply/3":
            applied.append("3")
            return httpx.Response(502)
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )
    jf = JellyfinClient("https://jf.local", "secret-token")
    updated, probed = jf.reconcile_library()
    assert updated == ["Darker than Black", "False Memory"]
    assert probed == 0
    assert applied == ["2", "3"]


def test_jellyfin_probe_missing_media_info(monkeypatch) -> None:
    probed_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Items":
            if request.url.params.get("IncludeItemTypes") == "Series,Movie":
                return httpx.Response(200, json={"Items": []})
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "ok-1",
                            "MediaSources": [{"MediaStreams": [{"Type": "Video", "Width": 1920}]}],
                        },
                        {"Id": "missing-valid", "MediaSources": [{"MediaStreams": []}]},
                        {"Id": "missing-corrupt", "MediaSources": [{"MediaStreams": []}]},
                    ]
                },
            )
        if request.url.path == "/Items/missing-valid/PlaybackInfo":
            probed_ids.append("missing-valid")
            return httpx.Response(
                200,
                json={"MediaSources": [{"MediaStreams": [{"Type": "Video", "Width": 1920}]}]},
            )
        if request.url.path == "/Items/missing-corrupt/PlaybackInfo":
            probed_ids.append("missing-corrupt")
            return httpx.Response(200, json={"MediaSources": [{"MediaStreams": []}]})
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )
    jf = JellyfinClient("https://jf.local", "secret-token")
    _updated, probed = jf.reconcile_library()
    assert probed == 1
    assert probed_ids == ["missing-valid", "missing-corrupt"]


def test_tvdb_get_season_episodes() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v4/login":
            return httpx.Response(200, json={"data": {"token": "jwt-token"}})
        if request.url.path == "/v4/series/376098/episodes/default/eng":
            assert request.headers["Authorization"] == "Bearer jwt-token"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "episodes": [
                            {
                                "seasonNumber": 1,
                                "number": 3,
                                "name": "OutKast",
                                "overview": "Episode 3 overview",
                                "image": "https://artworks.thetvdb.com/ep3.jpg",
                            }
                        ]
                    },
                    "links": {"next": None},
                },
            )
        return httpx.Response(404)

    with TvdbClient(api_key="test-key", transport=httpx.MockTransport(handler)) as tvdb:
        eps = tvdb.get_season_episodes(376098, 1)
        eps_cached = tvdb.get_season_episodes(376098, 1)

    assert calls == ["/v4/login", "/v4/series/376098/episodes/default/eng"]
    assert eps == eps_cached
    assert eps == {
        3: {
            "episode_number": 3,
            "name": "OutKast",
            "overview": "Episode 3 overview",
            "image_url": "https://artworks.thetvdb.com/ep3.jpg",
        }
    }


def test_tvdb_get_season_episodes_partial_translation_backfills_from_default() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v4/login":
            return httpx.Response(200, json={"data": {"token": "jwt-token"}})
        if request.url.path == "/v4/series/376098/episodes/default/eng":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "episodes": [
                            {
                                "seasonNumber": 0,
                                "number": 13,
                                "name": "English Special 13",
                                "overview": "",
                                "image": "https://artworks.thetvdb.com/eng13.jpg",
                            },
                            {
                                "seasonNumber": 0,
                                "number": 16,
                                "name": "",
                                "overview": None,
                                "image": None,
                            },
                        ]
                    },
                    "links": {"next": None},
                },
            )
        if request.url.path == "/v4/series/376098/episodes/default":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "episodes": [
                            {
                                "seasonNumber": 0,
                                "number": 13,
                                "name": "Native Special 13",
                                "overview": "Native overview 13",
                                "image": "https://artworks.thetvdb.com/native13.jpg",
                            },
                            {
                                "seasonNumber": 0,
                                "number": 16,
                                "name": "Native Special 16",
                                "overview": "Native overview 16",
                                "image": "https://artworks.thetvdb.com/native16.jpg",
                            },
                            {
                                "seasonNumber": 0,
                                "number": 17,
                                "name": "Native Special 17",
                                "overview": "Native overview 17",
                                "image": "",
                            },
                        ]
                    },
                    "links": {"next": None},
                },
            )
        return httpx.Response(404)

    with TvdbClient(api_key="test-key", transport=httpx.MockTransport(handler)) as tvdb:
        eps = tvdb.get_season_episodes(376098, 0)

    assert calls == [
        "/v4/login",
        "/v4/series/376098/episodes/default/eng",
        "/v4/series/376098/episodes/default",
    ]
    assert eps == {
        13: {
            "episode_number": 13,
            "name": "English Special 13",
            "overview": "Native overview 13",
            "image_url": "https://artworks.thetvdb.com/eng13.jpg",
        },
        16: {
            "episode_number": 16,
            "name": "Native Special 16",
            "overview": "Native overview 16",
            "image_url": "https://artworks.thetvdb.com/native16.jpg",
        },
        17: {
            "episode_number": 17,
            "name": "Native Special 17",
            "overview": "Native overview 17",
            "image_url": "",
        },
    }


def test_tvdb_get_season_episodes_eng_404_falls_back_to_default() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v4/login":
            return httpx.Response(200, json={"data": {"token": "jwt-token"}})
        if request.url.path == "/v4/series/376098/episodes/default/eng":
            return httpx.Response(404)
        if request.url.path == "/v4/series/376098/episodes/default":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "episodes": [
                            {
                                "seasonNumber": 1,
                                "number": 1,
                                "name": "Native Ep 1",
                                "overview": "Overview 1",
                                "image": "",
                            }
                        ]
                    },
                    "links": {"next": None},
                },
            )
        return httpx.Response(404)

    with TvdbClient(api_key="test-key", transport=httpx.MockTransport(handler)) as tvdb:
        eps = tvdb.get_season_episodes(376098, 1)

    assert calls == [
        "/v4/login",
        "/v4/series/376098/episodes/default/eng",
        "/v4/series/376098/episodes/default",
    ]
    assert eps == {
        1: {
            "episode_number": 1,
            "name": "Native Ep 1",
            "overview": "Overview 1",
            "image_url": "",
        }
    }


def test_tvdb_get_season_episodes_no_key() -> None:
    assert TvdbClient(api_key="").get_season_episodes(376098, 1) == {}


def test_jellyfin_reconcile_falls_back_to_tvdb(monkeypatch) -> None:
    posted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Items" and request.url.params.get("IncludeItemTypes") == "Series,Movie":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "series-1",
                            "Name": "Lanterns",
                            "Type": "Series",
                            "ProviderIds": {"Tmdb": "165308", "Tvdb": "376098"},
                            "ImageTags": {"Primary": "tag"},
                        }
                    ]
                },
            )
        if request.url.path == "/Items":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "ep-3",
                            "Name": "S01E03",
                            "Type": "Episode",
                            "SeriesId": "series-1",
                            "SeriesName": "Lanterns",
                            "ParentIndexNumber": None,
                            "IndexNumber": None,
                            "MediaSources": [{"MediaStreams": [{"Type": "Video"}]}],
                        }
                    ]
                },
            )
        if request.url.path == "/Users":
            return httpx.Response(200, json=[{"Id": "user-1"}])
        if request.url.path == "/Users/user-1/Items/ep-3":
            return httpx.Response(200, json={"Id": "ep-3", "Name": "S01E03"})
        if request.url.path == "/Items/ep-3" and request.method == "POST":
            posted.append(json.loads(request.content))
            return httpx.Response(204)
        if request.url.path == "/Items/ep-3/RemoteImages/Download":
            return httpx.Response(204)
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )

    class _EmptyTmdb(TmdbClient):
        def get_season_episodes(self, tmdb_id: int, season_num: int) -> dict[int, dict[str, object]]:
            return {}

    class _StubTvdb(TvdbClient):
        def get_season_episodes(self, tvdb_id: int, season_num: int) -> dict[int, dict[str, object]]:
            return {3: {"episode_number": 3, "name": "OutKast", "overview": "Ep 3", "image_url": ""}}

    jf = JellyfinClient("https://jf.local", "secret-token")
    updated, _probed = jf.reconcile_library(
        tmdb_client=_EmptyTmdb(api_key="tmdb-key"),
        tvdb_client=_StubTvdb(api_key="tvdb-key"),
    )
    assert updated == ["Lanterns"]
    assert posted == [{"Id": "ep-3", "Name": "OutKast", "Overview": "Ep 3", "ParentIndexNumber": 1, "IndexNumber": 3}]


def test_jellyfin_reconcile_tvdb_only_without_tmdb(monkeypatch) -> None:
    posted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Items" and request.url.params.get("IncludeItemTypes") == "Series,Movie":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "series-1",
                            "Name": "Lanterns",
                            "Type": "Series",
                            "ProviderIds": {"Tmdb": "not-an-int", "Tvdb": "376098"},
                            "ImageTags": {"Primary": "tag"},
                        }
                    ]
                },
            )
        if request.url.path == "/Items":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "ep-4",
                            "Name": "S01E04",
                            "Type": "Episode",
                            "SeriesId": "series-1",
                            "SeriesName": "Lanterns",
                            "ParentIndexNumber": 1,
                            "IndexNumber": 4,
                            "MediaSources": [{"MediaStreams": [{"Type": "Video", "Width": 1920}]}],
                        }
                    ]
                },
            )
        if request.url.path == "/Users":
            return httpx.Response(200, json=[{"Id": "user-1"}])
        if request.url.path == "/Users/user-1/Items/ep-4":
            return httpx.Response(200, json={"Id": "ep-4", "Name": "S01E04", "ParentIndexNumber": 1, "IndexNumber": 4})
        if request.url.path == "/Items/ep-4" and request.method == "POST":
            posted.append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )

    class _StubTvdb(TvdbClient):
        def get_season_episodes(self, tvdb_id: int, season_num: int) -> dict[int, dict[str, object]]:
            return {4: {"episode_number": 4, "name": "The Weenie", "overview": "Ep 4", "image_url": ""}}

    jf = JellyfinClient("https://jf.local", "secret-token")
    updated, _probed = jf.reconcile_library(tmdb_client=None, tvdb_client=_StubTvdb(api_key="tvdb-key"))
    assert updated == ["Lanterns"]
    assert posted[0]["Name"] == "The Weenie"


def test_jellyfin_find_unpopulated_episodes_uses_slim_query(monkeypatch) -> None:
    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "Type": "Episode",
                        "Name": "Pilot",
                        "SeriesId": "s1",
                        "SeriesName": "Clean Show",
                        "ParentIndexNumber": 1,
                        "IndexNumber": 1,
                    },
                    {
                        "Type": "Episode",
                        "Name": "S02E03",
                        "SeriesId": "s2",
                        "SeriesName": "Raw Show",
                        "ParentIndexNumber": 2,
                        "IndexNumber": 3,
                    },
                    {
                        "Type": "Episode",
                        "Name": "Named But Unlinked",
                        "SeriesId": None,
                        "SeriesName": "Orphan Show",
                        "ParentIndexNumber": 1,
                        "IndexNumber": 2,
                    },
                ]
            },
        )

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )

    jf = JellyfinClient("https://jf.local", "secret-token")
    counts = jf.find_unpopulated_episodes()
    assert counts == {"Raw Show": 1, "Orphan Show": 1}
    assert seen_params == [
        {
            "Recursive": "true",
            "IncludeItemTypes": "Episode",
            "EnableImages": "false",
            "EnableUserData": "false",
        }
    ]


def test_jellyfin_audit_library_issues_single_query(monkeypatch) -> None:
    assert JellyfinClient("https://jf.local", "").audit_library_issues() == JellyfinLibraryAudit({}, {})

    seen_params: list[dict[str, str]] = []
    items = [
        {
            "Id": "ep-ok",
            "Type": "Episode",
            "Name": "Pilot",
            "SeriesId": "s1",
            "SeriesName": "Good Show",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
            "RunTimeTicks": 123456,
            "MediaStreams": [{"Type": "Video", "Width": 1920}],
        },
        {
            "Id": "ep-no-runtime",
            "Type": "Episode",
            "Name": "S01E02",
            "SeriesId": "s2",
            "SeriesName": "Zero Runtime Show",
            "ParentIndexNumber": 1,
            "IndexNumber": 2,
            "RunTimeTicks": 0,
            "MediaStreams": [{"Type": "Video", "Width": 1920}],
        },
        {
            "Id": "ep-no-streams",
            "Type": "Episode",
            "Name": "Broken Ep",
            "SeriesId": "s3",
            "SeriesName": "No Streams Show",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
            "RunTimeTicks": 654321,
            "MediaStreams": [],
        },
        {
            "Id": "mov-broken-year",
            "Type": "Movie",
            "Name": "Broken Film",
            "ProductionYear": 2025,
            "RunTimeTicks": 500000,
            "MediaStreams": [],
        },
        {
            "Id": "mov-broken-noyear",
            "Type": "Movie",
            "Name": "No Year Film",
            "RunTimeTicks": None,
            "MediaStreams": [{"Type": "Video"}],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(200, json={"Items": items})

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )

    audit = JellyfinClient("https://jf.local", "secret-token").audit_library_issues()
    assert audit.unpopulated_episodes == {"Zero Runtime Show": 1}
    assert audit.unprobed_items == {
        "Zero Runtime Show": 1,
        "No Streams Show": 1,
        "Broken Film (2025)": 1,
        "No Year Film": 1,
    }
    assert seen_params == [
        {
            "Recursive": "true",
            "IncludeItemTypes": "Episode,Movie",
            "Fields": "MediaStreams",
            "EnableImages": "false",
            "EnableUserData": "false",
        }
    ]


def test_jellyfin_audit_library_issues_handles_http_error(monkeypatch) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )

    audit = JellyfinClient("https://jf.local", "secret-token").audit_library_issues()
    assert audit == JellyfinLibraryAudit({}, {})

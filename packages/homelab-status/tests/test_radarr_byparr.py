from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from homelab_status.models import HealthStatus, StatusContext, TargetConnection
from homelab_status.services._arr_common import collect_naming_formats, extract_naming_id_tokens
from homelab_status.services.byparr import check_byparr
from homelab_status.services.radarr import check_radarr


def _ctx(*, no_docker: bool = True) -> MagicMock:
    ctx = MagicMock(spec=StatusContext)
    ctx.username = "user"
    ctx.password = "secret"
    ctx.no_docker = no_docker
    ctx.http_timeout = 2.0
    ctx.connection = TargetConnection(host="m70q.lan", ip="192.168.1.2", route="lan", description="LAN")
    ctx.config = MagicMock()
    ctx.config.hostname = "m70q.lan"
    ctx.base_url = MagicMock(side_effect=lambda svc: f"http://{svc}:7878")
    ctx.exec_container = AsyncMock(return_value=(0, "2049\n2049"))
    ctx.get_container = AsyncMock(
        return_value=MagicMock(
            status="running",
            health="healthy",
            restart_count=0,
            attrs={"Config": {"Env": ["PUID=1000", "PGID=1000"]}},
        )
    )
    ctx.get_container_version = AsyncMock(return_value="v5.0.0")
    return ctx


def _client(transport: httpx.MockTransport):
    real = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any):
        kwargs["transport"] = transport
        return real(*args, **kwargs)

    return patch("httpx.AsyncClient", side_effect=factory)


def test_naming_token_scan_includes_new_id_tokens_without_code_changes() -> None:
    future_formats = collect_naming_formats({"futureSpecialEpisodeFormat": "{TvdbId} {TmdbId} {ImdbId} {NewCatalogId}"})
    assert extract_naming_id_tokens(future_formats) == {
        "Future Special Episode format": ["ImdbId", "NewCatalogId", "TmdbId", "TvdbId"]
    }


def test_collect_naming_formats_includes_all_fields_ending_in_format() -> None:
    assert collect_naming_formats(
        {
            "standardEpisodeFormat": "{Series Title}",
            "futureFormat": "{NewCatalogId}",
            "colonReplacementFormat": "smart",
            "customColonReplacementFormat": "smart",
            "unrelated": "ignore",
        }
    ) == {
        "Standard Episode format": "{Series Title}",
        "Future format": "{NewCatalogId}",
    }


@pytest.mark.anyio
async def test_byparr_requires_identity_and_version() -> None:
    ctx = _ctx()
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"msg": "Byparr is working!", "version": "3.1.1"})
    )
    with _client(transport):
        result = await check_byparr(ctx)
    assert result.status == HealthStatus.HEALTHY
    assert "3.1.1" in result.summary

    bad = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))
    with _client(bad):
        result = await check_byparr(ctx)
    assert result.status == HealthStatus.UNHEALTHY
    assert "identity" in result.summary.lower()


@pytest.mark.anyio
async def test_radarr_checks_identity_and_movie_summary() -> None:
    ctx = _ctx(no_docker=False)
    api_key = "k"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/login":
            return httpx.Response(302, headers={"Location": "/", "Set-Cookie": "RadarrAuth=ok"})
        if req.url.path == "/initialize.json":
            return httpx.Response(200, json={"apiKey": api_key, "version": "5.0.0.0"})
        if req.headers.get("X-Api-Key") != api_key:
            return httpx.Response(401)
        routes = {
            "/api/v3/system/status": {"appName": "Radarr", "version": "5.0.0"},
            "/api/v3/health": [],
            "/api/v3/rootfolder": [{"path": "/mnt/mango/media/movies", "accessible": True}],
            "/api/v3/movie": [
                {"title": "A Movie", "monitored": True, "statistics": {"movieFileCount": 1, "sizeOnDisk": 1000}}
            ],
            "/api/v3/queue?page=1&pageSize=100": {"totalRecords": 0, "records": []},
            "/api/v3/downloadclient": [
                {
                    "name": "qBittorrent",
                    "implementation": "QBittorrent",
                    "enable": True,
                    "fields": [{"name": "movieCategory", "value": "radarr"}],
                }
            ],
            "/api/v3/indexer": [{"name": "EZTV", "enableRss": True}],
            "/api/v3/notification": [
                {
                    "name": "Jellyfin",
                    "implementation": "MediaBrowser",
                    "enable": True,
                    "onDownload": True,
                    "fields": [{"name": "updateLibrary", "value": True}],
                }
            ],
            "/api/v3/config/mediamanagement": {"copyUsingHardlinks": True},
            "/api/v3/config/naming": {
                "renameMovies": True,
                "movieFolderFormat": "{Movie Title} ({Release Year}) [{TmdbId}]",
                "standardMovieFormat": "{Movie Title} ({Release Year}) [{TmdbId}]",
            },
        }
        return httpx.Response(
            200,
            json=routes[req.url.path]
            if req.url.path in routes
            else routes.get(req.url.path + "?" + req.url.query.decode(), {}),
        )

    with _client(httpx.MockTransport(handler)):
        result = await check_radarr(ctx)
    assert result.status == HealthStatus.HEALTHY
    assert "1 movie" in result.summary
    assert len(result.branches) == 5
    assert any("Wiring:" in branch for branch in result.branches)
    assert any("TMDb" in branch and "Naming IDs:" in branch for branch in result.branches)
    assert any("[bold cyan]" in branch and "Movies:" in branch for branch in result.branches)
    assert any("Movie root writable" in branch for branch in result.raw_data["diagnostics"])
    assert result.raw_data["all_passed"] is True
    check_names = {check["name"] for check in result.raw_data["checks"]}
    assert {
        "Inspection Route",
        "Container Lifecycle",
        "WebUI Auth & API Key",
        "Root Folders",
        "Hardlinks & Atomic Mount",
        "Movie Naming Format",
        "Naming ID Tokens",
        "Download Clients",
        "Synced Indexers",
        "Jellyfin Connect",
        "Movie Catalog",
        "Download Queue",
    } <= check_names
    assert "secret" not in " ".join(result.branches)
    assert ctx.exec_container.await_args.kwargs["user"] == "1000:1000"


@pytest.mark.anyio
async def test_radarr_rejects_wrong_app_identity() -> None:
    ctx = _ctx(no_docker=True)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/login":
            return httpx.Response(302, headers={"Set-Cookie": "RadarrAuth=ok"})
        if req.url.path == "/initialize.json":
            return httpx.Response(200, json={"apiKey": "k", "version": "5.0"})
        if req.url.path == "/api/v3/system/status":
            return httpx.Response(200, json={"appName": "Sonarr", "version": "5.0"})
        return httpx.Response(
            200,
            json=[]
            if req.url.path.endswith(("health", "rootfolder", "movie", "downloadclient", "indexer", "notification"))
            else {},
        )

    with _client(httpx.MockTransport(handler)):
        result = await check_radarr(ctx)
    assert result.status == HealthStatus.UNHEALTHY
    assert "Radarr" in result.summary

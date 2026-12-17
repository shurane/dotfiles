"""Unit tests simulating failure modes and edge cases for Sonarr and Prowlarr inspection."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from homelab_status.main import app
from homelab_status.models import HealthStatus, StatusContext, TargetConnection
from homelab_status.services.prowlarr import check_prowlarr, run_prowlarr_deep_check
from homelab_status.services.sonarr import _format_sonarr_branches, check_sonarr, run_sonarr_deep_check
from typer.testing import CliRunner

runner = CliRunner()


def _make_mock_context(
    *,
    no_docker: bool = False,
    container_found: bool = True,
    container_status: str = "running",
    mount_code: int = 0,
    mount_out: str = "2049\n2049",
) -> MagicMock:
    ctx = MagicMock(spec=StatusContext)
    ctx.username = "username"
    ctx.password = "secret"
    ctx.base_domain = "example.com"
    ctx.no_docker = no_docker
    ctx.http_timeout = 5.0
    ctx.connection = TargetConnection(host="server.lan", ip="192.168.1.10", route="lan", description="Direct LAN")
    ctx.base_url = MagicMock(side_effect=lambda svc: f"https://{svc}.example.com")
    ctx.config = MagicMock()
    ctx.config.hostname = "server.lan"

    c_mock = MagicMock()
    c_mock.status = container_status
    c_mock.health = "healthy"
    c_mock.restart_count = 0

    async def _get_container(name: str, full: bool = False) -> MagicMock | None:
        if no_docker or not container_found:
            return None
        return c_mock

    async def _exec_container(name: str, cmd: str | list[str]) -> tuple[int, str]:
        if no_docker:
            return (-1, "Docker client not available")
        return (mount_code, mount_out)

    ctx.get_container = AsyncMock(side_effect=_get_container)
    ctx.exec_container = AsyncMock(side_effect=_exec_container)
    ctx.get_container_version = AsyncMock(return_value=None if no_docker else "v4.0.0")
    return ctx


def _sonarr_transport(
    *,
    login_failed: bool = False,
    api_key: str = "sonarr-test-key",
    version: str = "4.0.14.2939",
    health: list[dict[str, Any]] | None = None,
    root_folders: list[dict[str, Any]] | None = None,
    series: list[dict[str, Any]] | None = None,
    queue: dict[str, Any] | None = None,
    download_clients: list[dict[str, Any]] | None = None,
    indexers: list[dict[str, Any]] | None = None,
    notifications: list[dict[str, Any]] | None = None,
    copy_using_hardlinks: bool = True,
    response_overrides: dict[str, Any] | None = None,
) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/login":
            if login_failed:
                return httpx.Response(302, headers={"Location": "/login?loginFailed=true"})
            return httpx.Response(
                302,
                headers={"Location": "/", "Set-Cookie": "SonarrAuth=valid-cookie; Path=/; HttpOnly"},
            )
        if path == "/initialize.json":
            return httpx.Response(200, json={"apiKey": api_key, "version": version})

        if request.headers.get("X-Api-Key") != api_key:
            return httpx.Response(401, json={"error": "Unauthorized"})

        routes: dict[str, Any] = {
            "/api/v3/health": [] if health is None else health,
            "/api/v3/rootfolder": (
                [{"path": "/mnt/mango/media/tv", "accessible": True, "freeSpace": 500 * 1024**3}]
                if root_folders is None
                else root_folders
            ),
            "/api/v3/series": (
                [
                    {
                        "title": "Show A",
                        "monitored": True,
                        "statistics": {"episodeFileCount": 12, "sizeOnDisk": 6 * 1024**3},
                    },
                    {
                        "title": "Show B",
                        "monitored": False,
                        "statistics": {"episodeFileCount": 4, "sizeOnDisk": 2 * 1024**3},
                    },
                ]
                if series is None
                else series
            ),
            "/api/v3/queue": {"totalRecords": 0, "records": []} if queue is None else queue,
            "/api/v3/downloadclient": (
                [{"name": "qBittorrent", "implementation": "QBittorrent", "enable": True}]
                if download_clients is None
                else download_clients
            ),
            "/api/v3/indexer": (
                [
                    {
                        "name": "Nyaa.si (Prowlarr)",
                        "implementation": "Torznab",
                        "enableRss": True,
                        "enableAutomaticSearch": True,
                        "enableInteractiveSearch": True,
                    }
                ]
                if indexers is None
                else indexers
            ),
            "/api/v3/notification": (
                [
                    {
                        "name": "Jellyfin",
                        "implementation": "MediaBrowser",
                        "onDownload": True,
                        "fields": [{"name": "updateLibrary", "value": True}],
                    }
                ]
                if notifications is None
                else notifications
            ),
            "/api/v3/config/mediamanagement": {"copyUsingHardlinks": copy_using_hardlinks},
            "/api/v3/config/naming": {
                "seriesFolderFormat": "{Series TitleYear} {TvdbId}",
                "seasonFolderFormat": "Season {season:00}",
                "specialsFolderFormat": "Season 00",
                "standardEpisodeFormat": "{Series Title} - S{season:00}E{episode:00} {TmdbId}",
                "dailyEpisodeFormat": "{Series Title} - {Air-Date} {ImdbId}",
                "animeEpisodeFormat": "{Series Title} - {absolute:00} {TvMazeId}",
            },
        }
        if response_overrides is not None and path in response_overrides:
            return httpx.Response(200, json=response_overrides[path])
        if path in routes:
            return httpx.Response(200, json=routes[path])
        return httpx.Response(404)

    return httpx.MockTransport(_handler)


def _prowlarr_transport(
    *,
    login_failed: bool = False,
    api_key: str = "prowlarr-test-key",
    version: str = "1.31.2.4975",
    health: list[dict[str, Any]] | None = None,
    indexers: list[dict[str, Any]] | None = None,
    indexer_statuses: list[dict[str, Any]] | None = None,
    applications: list[dict[str, Any]] | None = None,
    indexer_stats: dict[str, Any] | None = None,
    response_overrides: dict[str, Any] | None = None,
) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/login":
            if login_failed:
                return httpx.Response(302, headers={"Location": "/login?loginFailed=true"})
            return httpx.Response(
                302,
                headers={"Location": "/", "Set-Cookie": "ProwlarrAuth=valid-cookie; Path=/; HttpOnly"},
            )
        if path == "/initialize.json":
            return httpx.Response(200, json={"apiKey": api_key, "version": version})

        if request.headers.get("X-Api-Key") != api_key:
            return httpx.Response(401, json={"error": "Unauthorized"})

        routes: dict[str, Any] = {
            "/api/v1/health": [] if health is None else health,
            "/api/v1/indexer": (
                [
                    {"id": 1, "name": "Nyaa.si", "enable": True, "tags": [1]},
                    {"id": 2, "name": "Backup", "enable": False},
                ]
                if indexers is None
                else indexers
            ),
            "/api/v1/indexerstatus": [] if indexer_statuses is None else indexer_statuses,
            "/api/v1/applications": (
                [{"name": "Sonarr", "implementation": "Sonarr", "syncLevel": "fullSync"}]
                if applications is None
                else applications
            ),
            "/api/v1/indexerstats": (
                {"indexers": [{"numberOfQueries": 42, "numberOfGrabs": 7, "numberOfFailedQueries": 1}]}
                if indexer_stats is None
                else indexer_stats
            ),
            "/api/v1/indexerProxy": [
                {
                    "id": 7,
                    "name": "Byparr",
                    "implementation": "FlareSolverr",
                    "configContract": "FlareSolverrSettings",
                    "fields": [{"name": "host", "value": "http://server.lan:8191"}],
                    "tags": [1],
                }
            ],
            "/api/v1/tag": [{"id": 1, "label": "byparr"}],
        }
        if request.method == "POST" and path.lower() == "/api/v1/indexerproxy/test":
            return httpx.Response(200, json={})
        if response_overrides is not None and path in response_overrides:
            return httpx.Response(200, json=response_overrides[path])
        if path in routes:
            return httpx.Response(200, json=routes[path])
        return httpx.Response(404)

    return httpx.MockTransport(_handler)


def _patch_async_client(transport: httpx.MockTransport):
    real_async_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    return patch("httpx.AsyncClient", side_effect=_factory)


@pytest.mark.anyio
async def test_check_sonarr_healthy() -> None:
    ctx = _make_mock_context()
    with _patch_async_client(_sonarr_transport()):
        res = await check_sonarr(ctx)

    assert res.status == HealthStatus.HEALTHY
    assert res.version == "v4.0.14"
    assert "1/2" in res.summary
    assert any("16" in b and "8.00 GB" in b for b in res.branches)
    assert any("qBittorrent" in b and "Jellyfin Connect" in b for b in res.branches)
    assert any("hardlinks on" in b for b in res.branches)


@pytest.mark.anyio
async def test_check_prowlarr_healthy() -> None:
    ctx = _make_mock_context()
    with _patch_async_client(_prowlarr_transport()):
        res = await check_prowlarr(ctx)

    assert res.status == HealthStatus.HEALTHY
    assert res.version == "v1.31.2"
    assert "1/2 indexers enabled" in res.summary
    assert any("Nyaa.si" in b for b in res.branches)
    assert any("Sonarr" in b and "fullSync" in b for b in res.branches)
    assert any("42" in b and "7" in b for b in res.branches)
    assert any("Byparr" in b and "PASSED" in b and "Nyaa.si" in b for b in res.branches)


@pytest.mark.anyio
async def test_arr_list_endpoint_rejects_object_payload() -> None:
    ctx = _make_mock_context()

    with _patch_async_client(_sonarr_transport(response_overrides={"/api/v3/health": {}})):
        sonarr_result = await check_sonarr(ctx)
    assert sonarr_result.status == HealthStatus.UNHEALTHY
    assert "/api/v3/health: unexpected response shape" in (sonarr_result.error or "")

    with _patch_async_client(_prowlarr_transport(response_overrides={"/api/v1/indexer": {}})):
        prowlarr_result = await check_prowlarr(ctx)
    assert prowlarr_result.status == HealthStatus.UNHEALTHY
    assert "/api/v1/indexer: unexpected response shape" in (prowlarr_result.error or "")


@pytest.mark.anyio
async def test_arr_dictionary_endpoint_rejects_list_payload() -> None:
    ctx = _make_mock_context()
    with _patch_async_client(_sonarr_transport(response_overrides={"/api/v3/queue": []})):
        result = await check_sonarr(ctx)

    assert result.status == HealthStatus.UNHEALTHY
    assert "/api/v3/queue: unexpected response shape" in (result.error or "")


@pytest.mark.anyio
async def test_deep_checks_healthy() -> None:
    ctx = _make_mock_context(mount_code=0, mount_out="2049\n2049")
    with _patch_async_client(_sonarr_transport()):
        sonarr_report = await run_sonarr_deep_check(ctx)

    assert sonarr_report.all_passed is True
    assert sonarr_report.version == "v4.0.14"
    assert sonarr_report.catalog.total_series == 2
    assert sonarr_report.catalog.monitored_series == 1
    assert sonarr_report.catalog.episode_files == 16
    assert sonarr_report.wiring.copy_using_hardlinks is True
    assert sonarr_report.wiring.naming_id_tokens == {
        "Series folder": ["TvdbId"],
        "Season folder": [],
        "Specials folder": [],
        "Standard episode": ["TmdbId"],
        "Daily episode": ["ImdbId"],
        "Anime episode": ["TvMazeId"],
    }
    sonarr_branches, _ = _format_sonarr_branches(sonarr_report)
    naming_branch = next(branch for branch in sonarr_branches if "Naming IDs:" in branch)
    assert all(token in naming_branch for token in ("TVDB", "IMDb", "TMDb", "TVMaze"))

    with _patch_async_client(_prowlarr_transport()):
        prowlarr_report = await run_prowlarr_deep_check(ctx)

    assert prowlarr_report.all_passed is True
    assert prowlarr_report.version == "v1.31.2"
    assert prowlarr_report.indexers.enabled == 1
    assert prowlarr_report.stats.queries == 42
    assert prowlarr_report.stats.grabs == 7


@pytest.mark.anyio
async def test_auth_rejection_and_missing_api_key() -> None:
    ctx = _make_mock_context()

    with _patch_async_client(_sonarr_transport(login_failed=True)):
        res_s = await check_sonarr(ctx)
    assert res_s.status == HealthStatus.UNHEALTHY
    assert "loginFailed=true" in res_s.summary

    with _patch_async_client(_prowlarr_transport(login_failed=True)):
        res_p = await check_prowlarr(ctx)
    assert res_p.status == HealthStatus.UNHEALTHY
    assert "loginFailed=true" in res_p.summary

    with _patch_async_client(_sonarr_transport(api_key="")):
        res_s_nokey = await check_sonarr(ctx)
    assert res_s_nokey.status == HealthStatus.UNHEALTHY

    with _patch_async_client(_prowlarr_transport(api_key="")):
        res_p_nokey = await check_prowlarr(ctx)
    assert res_p_nokey.status == HealthStatus.UNHEALTHY


@pytest.mark.anyio
async def test_sonarr_inaccessible_root_folder_unhealthy() -> None:
    ctx = _make_mock_context()
    transport = _sonarr_transport(
        root_folders=[{"path": "/mnt/mango/media/tv", "accessible": False, "freeSpace": 0}],
    )
    with _patch_async_client(transport):
        res = await check_sonarr(ctx)
        report = await run_sonarr_deep_check(ctx)

    assert res.status == HealthStatus.UNHEALTHY
    assert report.all_passed is False
    rf_check = next(c for c in report.checks if c.name == "Root Folders")
    assert rf_check.passed is False


@pytest.mark.anyio
async def test_sonarr_cross_device_mount_mismatch() -> None:
    ctx = _make_mock_context(mount_code=0, mount_out="2049\n2065")
    with _patch_async_client(_sonarr_transport()):
        report = await run_sonarr_deep_check(ctx)

    assert report.all_passed is False
    hl_check = next(c for c in report.checks if c.name == "Hardlinks & Atomic Mount")
    assert hl_check.passed is False
    assert "Cross-device mount mismatch" in hl_check.details


@pytest.mark.anyio
async def test_sonarr_degraded_modes() -> None:
    ctx = _make_mock_context()

    with _patch_async_client(_sonarr_transport(copy_using_hardlinks=False)):
        assert (await check_sonarr(ctx)).status == HealthStatus.DEGRADED

    with _patch_async_client(_sonarr_transport(indexers=[])):
        assert (await check_sonarr(ctx)).status == HealthStatus.DEGRADED

    with _patch_async_client(_sonarr_transport(download_clients=[])):
        assert (await check_sonarr(ctx)).status == HealthStatus.DEGRADED

    with _patch_async_client(
        _sonarr_transport(queue={"totalRecords": 1, "records": [{"title": "Ep1", "trackedDownloadStatus": "warning"}]})
    ):
        assert (await check_sonarr(ctx)).status == HealthStatus.DEGRADED

    with _patch_async_client(_sonarr_transport(health=[{"type": "warning", "message": "Disk low"}])):
        assert (await check_sonarr(ctx)).status == HealthStatus.DEGRADED

    with _patch_async_client(_sonarr_transport(health=[{"type": "error", "message": "Root missing"}])):
        assert (await check_sonarr(ctx)).status == HealthStatus.UNHEALTHY


@pytest.mark.anyio
async def test_prowlarr_degraded_and_error_modes() -> None:
    ctx = _make_mock_context()

    with _patch_async_client(_prowlarr_transport(indexers=[{"id": 1, "name": "Nyaa.si", "enable": False}])):
        assert (await check_prowlarr(ctx)).status == HealthStatus.DEGRADED

    with _patch_async_client(_prowlarr_transport(applications=[])):
        assert (await check_prowlarr(ctx)).status == HealthStatus.DEGRADED

    with _patch_async_client(
        _prowlarr_transport(
            indexer_statuses=[{"indexerId": 1, "disabledTill": "2026-12-03T10:00:00Z", "mostRecentFailure": "timeout"}]
        )
    ):
        assert (await check_prowlarr(ctx)).status == HealthStatus.DEGRADED

    with _patch_async_client(_prowlarr_transport(health=[{"type": "warning", "message": "Indexer slow"}])):
        assert (await check_prowlarr(ctx)).status == HealthStatus.DEGRADED

    with _patch_async_client(_prowlarr_transport(health=[{"type": "error", "message": "FlareSolverr down"}])):
        assert (await check_prowlarr(ctx)).status == HealthStatus.UNHEALTHY


@pytest.mark.anyio
async def test_no_docker_mode() -> None:
    ctx = _make_mock_context(no_docker=True)

    with _patch_async_client(_sonarr_transport()):
        s_res = await check_sonarr(ctx)
        s_report = await run_sonarr_deep_check(ctx)

    assert s_res.status == HealthStatus.HEALTHY
    assert s_report.all_passed is True
    assert ctx.get_container.await_count == 0
    assert ctx.exec_container.await_count == 0
    lc_check = next(c for c in s_report.checks if c.name == "Container Lifecycle")
    assert lc_check.passed is True
    assert "--no-docker" in lc_check.details

    with _patch_async_client(_prowlarr_transport()):
        p_res = await check_prowlarr(ctx)
        p_report = await run_prowlarr_deep_check(ctx)

    assert p_res.status == HealthStatus.HEALTHY
    assert p_report.all_passed is True


def test_cli_sonarr_and_prowlarr_json_output() -> None:
    ctx = _make_mock_context()

    with (
        patch("homelab_status.commands.sonarr.StatusContext.build", return_value=ctx),
        _patch_async_client(_sonarr_transport()),
    ):
        s_out = runner.invoke(app, ["sonarr", "--json"])
    assert s_out.exit_code == 0
    s_data = json.loads(s_out.stdout)
    assert s_data["all_passed"] is True
    assert s_data["version"] == "v4.0.14"
    assert s_data["catalog"]["episode_files"] == 16

    with (
        patch("homelab_status.commands.prowlarr.StatusContext.build", return_value=ctx),
        _patch_async_client(_prowlarr_transport()),
    ):
        p_out = runner.invoke(app, ["prowlarr", "--json"])
    assert p_out.exit_code == 0
    p_data = json.loads(p_out.stdout)
    assert p_data["all_passed"] is True
    assert p_data["version"] == "v1.31.2"
    assert p_data["indexers"]["enabled"] == 1

    # Verify non-zero exit code on critical failure (cross-device mount mismatch)
    bad_ctx = _make_mock_context(mount_code=0, mount_out="2049\n2065")
    with (
        patch("homelab_status.commands.sonarr.StatusContext.build", return_value=bad_ctx),
        _patch_async_client(_sonarr_transport()),
    ):
        s_fail = runner.invoke(app, ["sonarr", "--json"])
    assert s_fail.exit_code == 1
    assert json.loads(s_fail.stdout)["all_passed"] is False


@pytest.mark.anyio
async def test_sonarr_container_missing_with_http_failure() -> None:
    ctx = _make_mock_context(no_docker=False, container_found=False)
    with patch("httpx.AsyncClient.post", side_effect=httpx.ConnectError("Connection refused")):
        res = await check_sonarr(ctx)

    assert res.status == HealthStatus.UNHEALTHY
    assert "container missing" in res.summary


@pytest.mark.anyio
async def test_sonarr_v4_indexer_enabled_detection() -> None:
    ctx = _make_mock_context()

    # Realistic Sonarr v4 indexer (no 'enable' key, RSS + AutoSearch enabled)
    v4_enabled = [
        {
            "name": "Nyaa.si (Prowlarr)",
            "implementation": "Torznab",
            "enableRss": True,
            "enableAutomaticSearch": True,
            "enableInteractiveSearch": False,
        }
    ]
    with _patch_async_client(_sonarr_transport(indexers=v4_enabled)):
        res_ok = await check_sonarr(ctx)
    assert res_ok.status == HealthStatus.HEALTHY
    assert res_ok.raw_data["wiring"]["enabled_indexers"] == ["Nyaa.si (Prowlarr)"]

    # All search/RSS flags disabled -> DEGRADED
    v4_disabled = [
        {
            "name": "Nyaa.si (Prowlarr)",
            "implementation": "Torznab",
            "enableRss": False,
            "enableAutomaticSearch": False,
            "enableInteractiveSearch": False,
        }
    ]
    with _patch_async_client(_sonarr_transport(indexers=v4_disabled)):
        res_off = await check_sonarr(ctx)
    assert res_off.status == HealthStatus.DEGRADED
    assert res_off.raw_data["wiring"]["enabled_indexers"] == []

    # Explicit enable=False overrides RSS/Search flags
    explicit_disabled = [
        {
            "name": "Nyaa.si (Prowlarr)",
            "implementation": "Torznab",
            "enable": False,
            "enableRss": True,
            "enableAutomaticSearch": True,
        }
    ]
    with _patch_async_client(_sonarr_transport(indexers=explicit_disabled)):
        res_exp_off = await check_sonarr(ctx)
    assert res_exp_off.status == HealthStatus.DEGRADED
    assert res_exp_off.raw_data["wiring"]["enabled_indexers"] == []

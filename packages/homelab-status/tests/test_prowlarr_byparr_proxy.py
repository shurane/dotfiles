from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from homelab_status.models import StatusContext
from homelab_status.services.prowlarr import ProwlarrRawData, _run_byparr_proxy_test


def _ctx(*, no_docker: bool = False) -> MagicMock:
    ctx = MagicMock(spec=StatusContext)
    ctx.config = MagicMock(hostname="m70q.lan")
    ctx.http_timeout = 2.0
    ctx.no_docker = no_docker
    ctx.base_url.return_value = "http://prowlarr"
    ctx.exec_container = AsyncMock(return_value=(0, '{"msg":"Byparr is working!","version":"3.1.1"}\n200'))
    return ctx


def _raw() -> ProwlarrRawData:
    return ProwlarrRawData(
        api_key="secret-api-key",
        proxies=[
            {
                "id": 12,
                "name": "Byparr",
                "implementation": "FlareSolverr",
                "configContract": "FlareSolverrSettings",
                "fields": [{"name": "host", "value": "http://m70q.lan:8191"}],
                "tags": [3],
            }
        ],
        tags=[{"id": 3, "label": "byparr"}],
        indexers=[{"id": 5, "name": "EZTV", "enable": True, "tags": [3]}],
    )


def _client(transport: httpx.MockTransport):
    real = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any):
        kwargs["transport"] = transport
        return real(*args, **kwargs)

    return patch("httpx.AsyncClient", side_effect=factory)


@pytest.mark.anyio
async def test_prowlarr_proxy_test_posts_full_resource_once() -> None:
    ctx = _ctx()
    raw = _raw()
    seen: list[httpx.Request] = []
    with _client(httpx.MockTransport(lambda req: (seen.append(req), httpx.Response(200, json={}))[1])):
        await _run_byparr_proxy_test(ctx, raw)
    assert len(seen) == 1
    assert seen[0].url.path == "/api/v1/indexerproxy/test"
    assert seen[0].headers["X-Api-Key"] == "secret-api-key"
    assert json.loads(seen[0].content) == raw.proxies[0]
    assert raw.byparr_state == "passed"
    assert raw.byparr_eligible == ["EZTV"]


@pytest.mark.anyio
async def test_proxy_test_falls_back_only_to_trusted_byparr_health() -> None:
    ctx = _ctx()
    raw = _raw()
    with _client(httpx.MockTransport(lambda req: httpx.Response(500, json={"error": "test failed"}))):
        await _run_byparr_proxy_test(ctx, raw)
    assert raw.byparr_state.startswith("failed")
    assert raw.byparr_fallback == "Byparr /health reachable from Prowlarr"
    command = ctx.exec_container.await_args.args[1]
    assert command[-1] == "http://m70q.lan:8191/health"
    assert "sh" not in command


@pytest.mark.anyio
async def test_proxy_host_mismatch_never_sends_test_or_fallback() -> None:
    ctx = _ctx()
    raw = _raw()
    raw.proxies[0]["fields"][0]["value"] = "http://attacker.invalid:8191"
    with _client(httpx.MockTransport(lambda req: httpx.Response(200, json={}))):
        await _run_byparr_proxy_test(ctx, raw)
    assert raw.byparr_state.startswith("failed")
    assert "trusted configured host" in raw.byparr_state
    ctx.exec_container.assert_not_awaited()


@pytest.mark.anyio
async def test_no_docker_skips_only_the_container_fallback() -> None:
    ctx = _ctx(no_docker=True)
    raw = _raw()
    with _client(httpx.MockTransport(lambda req: httpx.Response(503, json={}))):
        await _run_byparr_proxy_test(ctx, raw)
    assert raw.byparr_state.startswith("failed")
    assert raw.byparr_fallback == "skipped (--no-docker)"
    ctx.exec_container.assert_not_awaited()


@pytest.mark.anyio
async def test_fallback_wrong_identity_is_actionable_but_no_secret_is_passed() -> None:
    ctx = _ctx()
    ctx.exec_container = AsyncMock(return_value=(0, '{"msg":"unrelated service","version":"1"}\n200'))
    raw = _raw()
    with _client(httpx.MockTransport(lambda req: httpx.Response(502, json={}))):
        await _run_byparr_proxy_test(ctx, raw)
    assert raw.byparr_fallback == "wrong service identity from Prowlarr container"
    assert "secret-api-key" not in repr(ctx.exec_container.await_args.args[1])

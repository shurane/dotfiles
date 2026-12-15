from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx
import pytest
from homelab_auth.common import build_options
from homelab_auth.models import HomelabAuth, Service
from homelab_auth.services.arr import (
    PROWLARR_TARGET,
    RADARR_TARGET,
    SONARR_TARGET,
    apply_arr,
    arr_login,
    read_arr_api_key,
    verify_arr,
    wait_for_arr_api_key,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def auth() -> HomelabAuth:
    return HomelabAuth(HOMELAB_USERNAME="testuser", HOMELAB_PASSWORD="testpassword123")


def test_arr_services_registered_in_build_options() -> None:
    opts = build_options(skip_backup=False, parallel=False, services_value="radarr,sonarr,prowlarr")
    assert opts.services == (Service.RADARR, Service.SONARR, Service.PROWLARR)


def test_radarr_target_uses_v3_and_radarr_cookie() -> None:
    assert RADARR_TARGET.service is Service.RADARR
    assert RADARR_TARGET.api_version == "v3"
    assert RADARR_TARGET.cookie_name == "RadarrAuth"


def test_read_arr_api_key(tmp_path: Path) -> None:
    cfg = tmp_path / "config.xml"
    assert read_arr_api_key(cfg) is None

    cfg.write_text("<Config><Port>8989</Port><ApiKey>abc123def456</ApiKey></Config>", encoding="utf-8")
    assert read_arr_api_key(cfg) == "abc123def456"

    cfg.write_text("<Config><ApiKey>   </ApiKey></Config>", encoding="utf-8")
    assert read_arr_api_key(cfg) is None


def test_wait_for_arr_api_key_times_out(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="timed out waiting for <ApiKey>"):
        wait_for_arr_api_key(tmp_path / "missing.xml", timeout_seconds=0.01, poll_interval=0.01)


def test_arr_login_cookie_and_redirect_handling() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        if "password=secret" in body:
            return httpx.Response(
                302,
                headers={"Location": "/", "Set-Cookie": "SonarrAuth=valid-session; Path=/; HttpOnly"},
            )
        return httpx.Response(302, headers={"Location": "/login?returnUrl=&loginFailed=true"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert arr_login(client, "https://sonarr.example.com", "SonarrAuth", "admin", "secret") is True
        assert arr_login(client, "https://sonarr.example.com", "SonarrAuth", "admin", "wrong") is False


def test_apply_arr_updates_host_config(tmp_path: Path, auth: HomelabAuth, monkeypatch: pytest.MonkeyPatch) -> None:
    sonarr_cfg_dir = tmp_path / "sonarr" / "config"
    sonarr_cfg_dir.mkdir(parents=True)
    (sonarr_cfg_dir / "config.xml").write_text("<Config><ApiKey>secret-api-key</ApiKey></Config>", encoding="utf-8")

    put_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-Api-Key") == "secret-api-key"
        if request.url.path == "/ping":
            return httpx.Response(200, json={"status": "OK"})
        if request.url.path == "/api/v3/config/host" and request.method == "GET":
            return httpx.Response(200, json={"port": 8989, "authenticationMethod": "none"})
        if request.url.path == "/api/v3/config/host" and request.method == "PUT":
            put_payloads.append(json.loads(request.content))
            return httpx.Response(202, json={})
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr("homelab_auth.services.arr.ROOT", tmp_path)
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )

    with (
        patch("homelab_auth.services.arr.ensure_state_dir"),
        patch("homelab_auth.services.arr.compose_up") as mock_up,
    ):
        apply_arr(SONARR_TARGET, auth, base_url="https://sonarr.example.com")
        mock_up.assert_called_once_with("sonarr")

    assert len(put_payloads) == 1
    assert put_payloads[0]["authenticationMethod"] == "forms"
    assert put_payloads[0]["authenticationRequired"] == "enabled"
    assert put_payloads[0]["username"] == "testuser"
    assert put_payloads[0]["password"] == "testpassword123"
    assert put_payloads[0]["passwordConfirmation"] == "testpassword123"


def test_apply_arr_uses_radarr_config_path_and_compose_service(
    tmp_path: Path, auth: HomelabAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    radarr_cfg_dir = tmp_path / "radarr" / "config"
    radarr_cfg_dir.mkdir(parents=True)
    (radarr_cfg_dir / "config.xml").write_text("<Config><ApiKey>radarr-api-key</ApiKey></Config>", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-Api-Key") == "radarr-api-key"
        if request.url.path == "/ping":
            return httpx.Response(200, json={"status": "OK"})
        if request.url.path == "/api/v3/config/host" and request.method == "GET":
            return httpx.Response(200, json={"port": 7878, "authenticationMethod": "none"})
        if request.url.path == "/api/v3/config/host" and request.method == "PUT":
            return httpx.Response(202, json={})
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr("homelab_auth.services.arr.ROOT", tmp_path)
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )

    with patch("homelab_auth.services.arr.ensure_state_dir"), patch("homelab_auth.services.arr.compose_up") as mock_up:
        apply_arr(RADARR_TARGET, auth, base_url="https://radarr.example.com")
        mock_up.assert_called_once_with("radarr")


def test_apply_arr_short_circuits_when_already_configured(
    tmp_path: Path, auth: HomelabAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    sonarr_cfg_dir = tmp_path / "sonarr" / "config"
    sonarr_cfg_dir.mkdir(parents=True)
    (sonarr_cfg_dir / "config.xml").write_text("<Config><ApiKey>secret-api-key</ApiKey></Config>", encoding="utf-8")

    put_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_called
        if request.url.path == "/ping":
            return httpx.Response(200, json={"status": "OK"})
        if request.url.path == "/api/v3/config/host" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "port": 8989,
                    "authenticationMethod": "forms",
                    "authenticationRequired": "enabled",
                    "username": "testuser",
                },
            )
        if request.url.path == "/login" and request.method == "POST":
            return httpx.Response(
                302,
                headers={"Location": "/", "Set-Cookie": "SonarrAuth=ok; Path=/; HttpOnly"},
            )
        if request.url.path == "/api/v3/config/host" and request.method == "PUT":
            put_called = True
            return httpx.Response(202, json={})
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr("homelab_auth.services.arr.ROOT", tmp_path)
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )

    with (
        patch("homelab_auth.services.arr.ensure_state_dir"),
        patch("homelab_auth.services.arr.compose_up"),
    ):
        apply_arr(SONARR_TARGET, auth, base_url="https://sonarr.example.com")

    assert put_called is False


def test_verify_arr_raises_when_rejected(auth: HomelabAuth) -> None:
    with (
        patch("homelab_auth.services.arr.arr_login", return_value=False),
        pytest.raises(RuntimeError, match="Prowlarr rejected centralized credentials"),
    ):
        verify_arr(PROWLARR_TARGET, auth, base_url="https://prowlarr.example.com")


def test_read_arr_api_key_invalid_utf8(tmp_path: Path) -> None:
    cfg = tmp_path / "config.xml"
    cfg.write_bytes(b"\xff\xfe")
    assert read_arr_api_key(cfg) is None


def test_apply_arr_raises_on_non_dict_host_config(
    tmp_path: Path, auth: HomelabAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    sonarr_cfg_dir = tmp_path / "sonarr" / "config"
    sonarr_cfg_dir.mkdir(parents=True)
    (sonarr_cfg_dir / "config.xml").write_text("<Config><ApiKey>secret-api-key</ApiKey></Config>", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ping":
            return httpx.Response(200, json={"status": "OK"})
        if request.url.path == "/api/v3/config/host" and request.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr("homelab_auth.services.arr.ROOT", tmp_path)
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw),
    )

    with (
        patch("homelab_auth.services.arr.ensure_state_dir"),
        patch("homelab_auth.services.arr.compose_up"),
        pytest.raises(RuntimeError, match="Unexpected non-object /config/host response"),
    ):
        apply_arr(SONARR_TARGET, auth, base_url="https://sonarr.example.com")

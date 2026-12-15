from __future__ import annotations

import contextlib
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from homelab_core.services import Service, get_service_meta

from homelab_auth.common import ensure_state_dir, wait_for_http
from homelab_auth.compose import compose_up
from homelab_auth.config import ROOT, get_service_url

if TYPE_CHECKING:
    from pathlib import Path

    from homelab_auth.models import HomelabAuth

_APPLY_TIMEOUT = httpx.Timeout(15.0, connect=2.0)
@dataclass(frozen=True, slots=True)
class ArrTarget:
    service: Service
    display_name: str
    api_version: str
    cookie_name: str

    @property
    def service_name(self) -> str:
        return self.service.value


SONARR_TARGET = ArrTarget(Service.SONARR, "Sonarr", "v3", "SonarrAuth")
PROWLARR_TARGET = ArrTarget(Service.PROWLARR, "Prowlarr", "v1", "ProwlarrAuth")
RADARR_TARGET = ArrTarget(Service.RADARR, "Radarr", "v3", "RadarrAuth")


_CHECK_TIMEOUT = httpx.Timeout(5.0, connect=0.5)


def _service_base_url(service: Service) -> str:
    meta = get_service_meta(service)
    port = meta.default_port if meta else 80
    env_var = f"{service.value.upper()}_URL"
    return get_service_url(service.value, port, env_var)


def get_sonarr_url() -> str:
    return _service_base_url(Service.SONARR)


def get_prowlarr_url() -> str:
    return _service_base_url(Service.PROWLARR)


def get_radarr_url() -> str:
    return _service_base_url(Service.RADARR)


def read_arr_api_key(config_xml_path: Path) -> str | None:
    """Read <ApiKey> from a Servarr config.xml file."""
    if not config_xml_path.exists():
        return None
    try:
        root = ET.parse(config_xml_path).getroot()
    except (ET.ParseError, OSError, UnicodeDecodeError):
        return None
    api_key = (root.findtext("ApiKey") or "").strip()
    return api_key or None


def wait_for_arr_api_key(
    config_xml_path: Path,
    timeout_seconds: float = 60.0,
    poll_interval: float = 1.0,
) -> str:
    """Poll until a Servarr container generates its config.xml with a non-empty <ApiKey>."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if api_key := read_arr_api_key(config_xml_path):
            return api_key
        time.sleep(poll_interval)
    raise RuntimeError(f"timed out waiting for <ApiKey> in {config_xml_path}")


def arr_login(
    client: httpx.Client,
    base_url: str,
    cookie_name: str,
    username: str,
    password: str,
) -> bool:
    """Verify Servarr Forms login credentials without following redirects."""
    request = client.build_request(
        "POST",
        f"{base_url.rstrip('/')}/login",
        data={"username": username, "password": password},
    )
    response = client.send(request, follow_redirects=False)
    if response.status_code not in {200, 302, 303}:
        return False
    location = response.headers.get("location", "")
    if "loginFailed=true" in location:
        return False
    return cookie_name in response.cookies


def apply_arr(target: ArrTarget, auth: HomelabAuth, *, base_url: str | None = None) -> None:
    resolved_url = base_url or _service_base_url(target.service)
    print(f"Applying {target.display_name} credentials")
    config_dir = ROOT / target.service_name / "config"
    ensure_state_dir(config_dir)
    compose_up(target.service_name)
    api_key = wait_for_arr_api_key(config_dir / "config.xml")

    with httpx.Client(timeout=_APPLY_TIMEOUT, headers={"X-Api-Key": api_key}) as client:
        wait_for_http(client, f"{resolved_url}/ping", {200})
        host_resp = client.get(f"{resolved_url}/api/{target.api_version}/config/host")
        host_resp.raise_for_status()
        host_cfg = host_resp.json()
        if not isinstance(host_cfg, dict):
            raise RuntimeError(f"Unexpected non-object /config/host response from {target.display_name}")

        login_ok = False
        with contextlib.suppress(httpx.HTTPError, OSError):
            login_ok = arr_login(client, resolved_url, target.cookie_name, auth.username, auth.password)

        already_configured = (
            host_cfg.get("authenticationMethod") == "forms"
            and host_cfg.get("authenticationRequired") == "enabled"
            and host_cfg.get("username") == auth.username
            and login_ok
        )
        if already_configured:
            return

        host_cfg["authenticationMethod"] = "forms"
        host_cfg["authenticationRequired"] = "enabled"
        host_cfg["username"] = auth.username
        host_cfg["password"] = auth.password
        host_cfg["passwordConfirmation"] = auth.password

        put_resp = client.put(f"{resolved_url}/api/{target.api_version}/config/host", json=host_cfg)
        put_resp.raise_for_status()


def verify_arr(target: ArrTarget, auth: HomelabAuth, *, base_url: str | None = None) -> None:
    resolved_url = base_url or _service_base_url(target.service)
    print(f"Verifying {target.display_name} login")
    with httpx.Client(timeout=_APPLY_TIMEOUT) as client:
        if not arr_login(client, resolved_url, target.cookie_name, auth.username, auth.password):
            raise RuntimeError(f"{target.display_name} rejected centralized credentials for user {auth.username!r}")


def check_arr(target: ArrTarget, auth: HomelabAuth) -> bool:
    base_url = _service_base_url(target.service)
    with (
        contextlib.suppress(httpx.HTTPError, OSError),
        httpx.Client(timeout=_CHECK_TIMEOUT) as client,
    ):
        return arr_login(client, base_url, target.cookie_name, auth.username, auth.password)
    return False


def check_sonarr(auth: HomelabAuth) -> bool:
    return check_arr(SONARR_TARGET, auth)


def apply_and_verify_sonarr(auth: HomelabAuth) -> None:
    url = get_sonarr_url()
    apply_arr(SONARR_TARGET, auth, base_url=url)
    verify_arr(SONARR_TARGET, auth, base_url=url)


def check_prowlarr(auth: HomelabAuth) -> bool:
    return check_arr(PROWLARR_TARGET, auth)


def apply_and_verify_prowlarr(auth: HomelabAuth) -> None:
    url = get_prowlarr_url()
    apply_arr(PROWLARR_TARGET, auth, base_url=url)
    verify_arr(PROWLARR_TARGET, auth, base_url=url)


def check_radarr(auth: HomelabAuth) -> bool:
    return check_arr(RADARR_TARGET, auth)


def apply_and_verify_radarr(auth: HomelabAuth) -> None:
    url = get_radarr_url()
    apply_arr(RADARR_TARGET, auth, base_url=url)
    verify_arr(RADARR_TARGET, auth, base_url=url)

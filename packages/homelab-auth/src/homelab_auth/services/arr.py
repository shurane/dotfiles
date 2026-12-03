from __future__ import annotations

import contextlib
import time
import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING

import httpx

from homelab_auth.common import ensure_state_dir, wait_for_http
from homelab_auth.compose import compose_up
from homelab_auth.config import ROOT, get_service_url

if TYPE_CHECKING:
    from pathlib import Path

    from homelab_auth.models import HomelabAuth


def get_sonarr_url() -> str:
    return get_service_url("sonarr", 8989, "SONARR_URL")


def get_prowlarr_url() -> str:
    return get_service_url("prowlarr", 9696, "PROWLARR_URL")


def read_arr_api_key(config_xml_path: Path) -> str | None:
    """Read <ApiKey> from a Servarr (Sonarr/Prowlarr) config.xml file."""
    if not config_xml_path.exists():
        return None
    try:
        root = ET.parse(config_xml_path).getroot()
    except (ET.ParseError, OSError):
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


def apply_arr(
    *,
    service_name: str,
    display_name: str,
    base_url: str,
    api_version: str,
    auth: HomelabAuth,
) -> None:
    print(f"Applying {display_name} credentials")
    config_dir = ROOT / service_name / "config"
    ensure_state_dir(config_dir)
    compose_up(service_name)
    api_key = wait_for_arr_api_key(config_dir / "config.xml")

    with httpx.Client(timeout=15, headers={"X-Api-Key": api_key}) as client:
        wait_for_http(client, f"{base_url}/ping", {200})
        host_resp = client.get(f"{base_url}/api/{api_version}/config/host")
        host_resp.raise_for_status()
        host_cfg = host_resp.json()
        host_cfg["authenticationMethod"] = "forms"
        host_cfg["authenticationRequired"] = "enabled"
        host_cfg["username"] = auth.username
        host_cfg["password"] = auth.password
        host_cfg["passwordConfirmation"] = auth.password

        put_resp = client.put(f"{base_url}/api/{api_version}/config/host", json=host_cfg)
        put_resp.raise_for_status()


def verify_arr(
    *,
    display_name: str,
    base_url: str,
    cookie_name: str,
    auth: HomelabAuth,
) -> None:
    print(f"Verifying {display_name} login")
    with httpx.Client(timeout=15) as client:
        if not arr_login(client, base_url, cookie_name, auth.username, auth.password):
            raise RuntimeError(f"{display_name} rejected centralized credentials for user {auth.username!r}")


def check_arr(*, base_url: str, cookie_name: str, auth: HomelabAuth) -> bool:
    with (
        contextlib.suppress(httpx.HTTPError, OSError),
        httpx.Client(timeout=httpx.Timeout(5.0, connect=0.5)) as client,
    ):
        return arr_login(client, base_url, cookie_name, auth.username, auth.password)
    return False


def check_sonarr(auth: HomelabAuth) -> bool:
    return check_arr(base_url=get_sonarr_url(), cookie_name="SonarrAuth", auth=auth)


def apply_and_verify_sonarr(auth: HomelabAuth) -> None:
    url = get_sonarr_url()
    apply_arr(
        service_name="sonarr",
        display_name="Sonarr",
        base_url=url,
        api_version="v3",
        auth=auth,
    )
    verify_arr(display_name="Sonarr", base_url=url, cookie_name="SonarrAuth", auth=auth)


def check_prowlarr(auth: HomelabAuth) -> bool:
    return check_arr(base_url=get_prowlarr_url(), cookie_name="ProwlarrAuth", auth=auth)


def apply_and_verify_prowlarr(auth: HomelabAuth) -> None:
    url = get_prowlarr_url()
    apply_arr(
        service_name="prowlarr",
        display_name="Prowlarr",
        base_url=url,
        api_version="v1",
        auth=auth,
    )
    verify_arr(display_name="Prowlarr", base_url=url, cookie_name="ProwlarrAuth", auth=auth)

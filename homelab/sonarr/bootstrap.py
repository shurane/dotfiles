#!/usr/bin/env -S uv run
# /// script
# requires-python = "==3.14.*"
# dependencies = [
#     "httpx>=0.27.0",
#     "rich>=13.0.0",
# ]
# ///
"""Sonarr, Prowlarr, and optional Radarr Inter-Service Bootstrap Manager.

Idempotently configures Sonarr, Prowlarr, and Radarr (when present) via their REST APIs after
validating upstream preconditions concurrently (Sonarr, Prowlarr, qBittorrent auth, Jellyfin API key):
1. Sonarr Media Management & Naming (hardlinks enabled, Episode renaming + `Season {season:00}`)
2. Sonarr Root Folder (`{MEDIA_DIR}/tv`, defaulting to `/mnt/mango/media/tv`)
3. Sonarr Indexer Config (`rssSyncInterval = 60` minutes)
4. Sonarr -> qBittorrent Download Client (`http://qbittorrent:8080`, category `tv`)
5. Sonarr -> Jellyfin Connect Notification (`http://jellyfin:8096`, `updateLibrary = True`)
6. Radarr -> Jellyfin Connect Notification when Radarr is running
7. Prowlarr -> Sonarr App Sync (`fullSync`, TV + Anime categories)
8. Prowlarr Baseline Indexer (`Nyaa.si` via schema template + immediate `ApplicationIndexerSync`)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, NamedTuple, Protocol

import httpx
from rich.console import Console
from rich.table import Table

console = Console()
DEFAULT_MEDIA_DIR = "/mnt/mango/media"
SYNC_CATEGORIES = [5000, 5010, 5020, 5030, 5040, 5045, 5050, 5070]
ANIME_SYNC_CATEGORIES = [5070]
_PROBE_TIMEOUT = httpx.Timeout(10.0, connect=2.0)
_RECONCILE_TIMEOUT = httpx.Timeout(20.0, connect=2.0)


class ArrBootstrapConfig(NamedTuple):
    homelab_dir: Path
    env_file: Path
    media_dir: str
    tv_root_folder: str
    sonarr_url: str
    radarr_url: str
    prowlarr_url: str
    qbittorrent_url: str
    jellyfin_url: str
    sonarr_config_xml: Path
    radarr_config_xml: Path
    prowlarr_config_xml: Path
    sonarr_api_key: str | None
    radarr_api_key: str | None
    prowlarr_api_key: str | None
    homelab_username: str
    homelab_password: str
    jellyfin_api_key: str


class PreconditionResult(NamedTuple):
    name: str
    ok: bool
    detail: str


class StepResult(NamedTuple):
    name: str
    changed: bool
    summary: str


class _ServarrProbeSpec(NamedTuple):
    label: str
    service_slug: str
    base_url: str
    api_ver: str
    api_key: str | None
    config_xml: Path


class _ConfigSpec(NamedTuple):
    step_name: str
    endpoint: str
    desired: dict[str, Any]
    ok_summary: str


class _ProviderSpec(NamedTuple):
    step_name: str
    endpoint: str
    health_sources: frozenset[str]
    implementation: str
    config_contract: str
    resource_name: str
    top_level: dict[str, Any]
    desired_fields: dict[str, Any]
    masked_field_name: str
    create_summary: str
    ok_summary: str
    update_summary: str


def format_path(path: Path | None) -> str:
    """Format path relative to user's home directory (e.g. ~/dotfiles/...) if applicable."""
    if path is None:
        return "<none>"
    with contextlib.suppress(ValueError, RuntimeError):
        resolved = path.resolve()
        home = Path.home().resolve()
        if resolved == home:
            return "~"
        if resolved.is_relative_to(home):
            return f"~/{resolved.relative_to(home)}"
    return str(path)


def mask_secret(value: str | None) -> str:
    """Mask an API key or password for safe diagnostic output."""
    if not value:
        return "<missing>"
    return "********" if len(value) <= 8 else f"{value[:4]}...{value[-4:]}"


def parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a .env file without external dependencies."""
    if not env_path.exists():
        return {}
    try:
        content = env_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    result: dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            result[key] = val
    return result


def read_xml_api_key(config_xml: Path) -> str | None:
    """Extract <ApiKey> from an Arr service config.xml."""
    if not config_xml.exists():
        return None
    try:
        key = (ET.parse(config_xml).getroot().findtext("ApiKey") or "").strip()
    except (ET.ParseError, OSError, UnicodeDecodeError):
        return None
    return key or None


def resolve_url(service: str, default_port: int, env: dict[str, str]) -> str:
    """Resolve external/reachable HTTP URL for a homelab service."""
    env_key = f"{service.upper()}_URL"
    if override := (os.environ.get(env_key) or env.get(env_key)):
        return override.rstrip("/")
    if domain := (os.environ.get("HOSTNAME_BASE") or env.get("HOSTNAME_BASE")):
        clean = domain.removeprefix("https://").removeprefix("http://").rstrip("/")
        return f"https://{service}.{clean}"
    if host := (os.environ.get("HOMELAB_HOSTNAME") or env.get("HOMELAB_HOSTNAME")):
        return f"http://{host}:{default_port}"
    return f"http://127.0.0.1:{default_port}"


def load_bootstrap_config(
    homelab_dir: Path | None = None,
    env_file: Path | None = None,
) -> ArrBootstrapConfig:
    """Load paths, URLs, credentials, and XML API keys for the Arr services."""
    resolved_homelab = homelab_dir or Path(__file__).resolve().parent.parent
    resolved_env = env_file or (resolved_homelab / ".env")
    env = parse_env_file(resolved_env)

    def _get(key: str, default: str = "") -> str:
        return os.environ.get(key) or env.get(key) or default

    media_dir = _get("MEDIA_DIR", DEFAULT_MEDIA_DIR).rstrip("/")
    sonarr_xml = resolved_homelab / "sonarr" / "config" / "config.xml"
    radarr_xml = resolved_homelab / "radarr" / "config" / "config.xml"
    prowlarr_xml = resolved_homelab / "prowlarr" / "config" / "config.xml"

    return ArrBootstrapConfig(
        homelab_dir=resolved_homelab,
        env_file=resolved_env,
        media_dir=media_dir,
        tv_root_folder=f"{media_dir}/tv",
        sonarr_url=resolve_url("sonarr", 8989, env),
        radarr_url=resolve_url("radarr", 7878, env),
        prowlarr_url=resolve_url("prowlarr", 9696, env),
        qbittorrent_url=resolve_url("qbittorrent", 8080, env),
        jellyfin_url=resolve_url("jellyfin", 8096, env),
        sonarr_config_xml=sonarr_xml,
        radarr_config_xml=radarr_xml,
        prowlarr_config_xml=prowlarr_xml,
        sonarr_api_key=_get("SONARR_API_KEY") or read_xml_api_key(sonarr_xml),
        radarr_api_key=_get("RADARR_API_KEY") or read_xml_api_key(radarr_xml),
        prowlarr_api_key=_get("PROWLARR_API_KEY") or read_xml_api_key(prowlarr_xml),
        homelab_username=_get("HOMELAB_USERNAME"),
        homelab_password=_get("HOMELAB_PASSWORD"),
        jellyfin_api_key=_get("JELLYFIN_API_KEY"),
    )


def _json_dict(resp: httpx.Response, endpoint: str) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"Unexpected JSON payload from {endpoint}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected JSON payload from {endpoint}")  # noqa: TRY004
    return data


def _json_list(resp: httpx.Response, endpoint: str) -> list[dict[str, Any]]:
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"Unexpected JSON payload from {endpoint}") from exc
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise RuntimeError(f"Unexpected JSON payload from {endpoint}")
    return data


def _probe_servarr(client: httpx.Client, spec: _ServarrProbeSpec) -> PreconditionResult:
    if not spec.api_key:
        return PreconditionResult(
            spec.label,
            False,
            f"Missing <ApiKey> in {format_path(spec.config_xml)} (start {spec.service_slug} first)",
        )
    endpoint = f"/api/{spec.api_ver}/system/status"
    try:
        resp = client.get(f"{spec.base_url}{endpoint}", headers={"X-Api-Key": spec.api_key})
        if resp.status_code == 200:
            ver = _json_dict(resp, endpoint).get("version", "unknown")
            return PreconditionResult(spec.label, True, f"Reachable (v{ver}) at {spec.base_url}")
        return PreconditionResult(spec.label, False, f"HTTP {resp.status_code} from {spec.base_url}")
    except (httpx.HTTPError, RuntimeError) as exc:
        return PreconditionResult(spec.label, False, f"Unreachable ({exc})")


def _probe_qbittorrent(client: httpx.Client, cfg: ArrBootstrapConfig) -> PreconditionResult:
    if not cfg.homelab_username or not cfg.homelab_password:
        return PreconditionResult("qBittorrent Auth", False, "Missing HOMELAB_USERNAME or HOMELAB_PASSWORD in .env")
    try:
        resp = client.post(
            f"{cfg.qbittorrent_url}/api/v2/auth/login",
            data={"username": cfg.homelab_username, "password": cfg.homelab_password},
        )
        if resp.status_code == 204 or (resp.status_code == 200 and resp.text.strip() == "Ok."):
            return PreconditionResult(
                "qBittorrent Auth",
                True,
                f"Authenticated as '{cfg.homelab_username}' at {cfg.qbittorrent_url}",
            )
        return PreconditionResult(
            "qBittorrent Auth",
            False,
            f"Login rejected at {cfg.qbittorrent_url} (run `auth --apply --services qbittorrent`)",
        )
    except httpx.HTTPError as exc:
        return PreconditionResult("qBittorrent Auth", False, f"Unreachable ({exc})")


def _probe_jellyfin(client: httpx.Client, cfg: ArrBootstrapConfig) -> PreconditionResult:
    if not cfg.jellyfin_api_key:
        return PreconditionResult("Jellyfin API Key", False, "Missing JELLYFIN_API_KEY in .env")
    try:
        jf_auth = (
            'MediaBrowser Client="homelab-bootstrap", Device="homelab", '
            f'DeviceId="homelab", Version="1.0.0", Token="{cfg.jellyfin_api_key}"'
        )
        resp = client.get(
            f"{cfg.jellyfin_url}/System/Info",
            headers={"Authorization": jf_auth, "X-Emby-Token": cfg.jellyfin_api_key},
        )
        if resp.status_code == 200:
            return PreconditionResult("Jellyfin API Key", True, f"Valid token at {cfg.jellyfin_url}")
        return PreconditionResult(
            "Jellyfin API Key",
            False,
            f"HTTP {resp.status_code} at {cfg.jellyfin_url} (verify JELLYFIN_API_KEY in Jellyfin)",
        )
    except httpx.HTTPError as exc:
        return PreconditionResult("Jellyfin API Key", False, f"Unreachable ({exc})")


def check_preconditions(
    cfg: ArrBootstrapConfig,
    transport: httpx.BaseTransport | None = None,
    *,
    client: httpx.Client | None = None,
) -> list[PreconditionResult]:
    """Verify Wave 1 & Wave 2 dependencies concurrently before cross-service wiring."""
    with contextlib.ExitStack() as stack:
        active_client = client or stack.enter_context(httpx.Client(timeout=_PROBE_TIMEOUT, transport=transport))
        sonarr_probe = _ServarrProbeSpec(
            label="Sonarr API",
            service_slug="sonarr",
            base_url=cfg.sonarr_url,
            api_ver="v3",
            api_key=cfg.sonarr_api_key,
            config_xml=cfg.sonarr_config_xml,
        )
        prowlarr_probe = _ServarrProbeSpec(
            label="Prowlarr API",
            service_slug="prowlarr",
            base_url=cfg.prowlarr_url,
            api_ver="v1",
            api_key=cfg.prowlarr_api_key,
            config_xml=cfg.prowlarr_config_xml,
        )
        probes = [
            lambda: _probe_servarr(active_client, sonarr_probe),
            lambda: _probe_servarr(active_client, prowlarr_probe),
            lambda: _probe_qbittorrent(active_client, cfg),
            lambda: _probe_jellyfin(active_client, cfg),
        ]
        if cfg.radarr_api_key:
            radarr_probe = _ServarrProbeSpec(
                label="Radarr API",
                service_slug="radarr",
                base_url=cfg.radarr_url,
                api_ver="v3",
                api_key=cfg.radarr_api_key,
                config_xml=cfg.radarr_config_xml,
            )
            probes.append(lambda: _probe_servarr(active_client, radarr_probe))
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(probes)) as pool:
            futures = [pool.submit(probe) for probe in probes]
            return [fut.result() for fut in futures]


class _ApiClient(Protocol):
    def get(self, url: str) -> httpx.Response: ...
    def post(self, url: str, *, json: Any = None) -> httpx.Response: ...
    def put(self, url: str, *, json: Any = None) -> httpx.Response: ...


class _ServarrClient:
    """Adapter binding a Servarr base URL and API key onto a shared httpx.Client."""

    def __init__(self, client: httpx.Client, base_url: str, api_key: str) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._headers = {"X-Api-Key": api_key}

    def get(self, url: str) -> httpx.Response:
        return self._client.get(f"{self._base_url}{url}", headers=self._headers)

    def post(self, url: str, *, json: Any = None) -> httpx.Response:
        return self._client.post(f"{self._base_url}{url}", headers=self._headers, json=json)

    def put(self, url: str, *, json: Any = None) -> httpx.Response:
        return self._client.put(f"{self._base_url}{url}", headers=self._headers, json=json)


def _fields_to_map(fields: list[dict[str, Any]]) -> dict[str, Any]:
    return {str(f["name"]): f.get("value") for f in fields if "name" in f}


def _merge_fields(existing_fields: list[dict[str, Any]], desired: dict[str, Any]) -> list[dict[str, Any]]:
    updated: list[dict[str, Any]] = []
    seen: set[str] = set()
    for field in existing_fields:
        name = str(field.get("name", ""))
        copy_field = dict(field)
        if name in desired:
            copy_field["value"] = desired[name]
            seen.add(name)
        updated.append(copy_field)
    for name, val in desired.items():
        if name not in seen:
            updated.append({"name": name, "value": val})
    return updated


def _unhealthy_sources(client: _ApiClient, api_ver: str) -> set[str]:
    """Return set of failing health-check source names via read-only GET."""
    endpoint = f"/api/{api_ver}/health"
    with contextlib.suppress(httpx.HTTPError, RuntimeError):
        resp = client.get(endpoint)
        if resp.status_code == 200:
            return {
                str(item.get("source", ""))
                for item in _json_list(resp, endpoint)
                if item.get("type") in {"error", "warning"}
            }
    return set()


def _reconcile_config(client: _ApiClient, spec: _ConfigSpec, *, dry_run: bool) -> StepResult:
    """Idempotently reconcile a Servarr `/config/*` dictionary resource."""
    resp = client.get(spec.endpoint)
    resp.raise_for_status()
    payload = _json_dict(resp, spec.endpoint)
    diffs = [f"{k}: {payload.get(k)!r} -> {v!r}" for k, v in spec.desired.items() if payload.get(k) != v]
    if not diffs:
        return StepResult(spec.step_name, False, spec.ok_summary)
    if not dry_run:
        payload.update(spec.desired)
        client.put(spec.endpoint, json=payload).raise_for_status()
    return StepResult(spec.step_name, True, "; ".join(diffs))


def _reconcile_provider(
    client: _ApiClient,
    spec: _ProviderSpec,
    *,
    unhealthy_sources: set[str],
    dry_run: bool,
) -> StepResult:
    """Idempotently upsert a Servarr provider (DownloadClient, Notification, or Application)."""
    resp = client.get(spec.endpoint)
    resp.raise_for_status()
    items = _json_list(resp, spec.endpoint)
    existing = next((item for item in items if item.get("implementation") == spec.implementation), None)

    if existing is None:
        if not dry_run:
            payload = {
                "name": spec.resource_name,
                "implementation": spec.implementation,
                "configContract": spec.config_contract,
                **spec.top_level,
                "fields": [{"name": k, "value": v} for k, v in spec.desired_fields.items()],
            }
            client.post(spec.endpoint, json=payload).raise_for_status()
        return StepResult(spec.step_name, True, spec.create_summary)

    fmap = _fields_to_map(existing.get("fields", []))
    top_ok = all(existing.get(k) == v for k, v in spec.top_level.items())
    fields_ok = all(
        bool(fmap.get(k)) if k == spec.masked_field_name else fmap.get(k) == v
        for k, v in spec.desired_fields.items()
    )
    health_ok = spec.health_sources.isdisjoint(unhealthy_sources)

    if (
        top_ok
        and fields_ok
        and health_ok
        and (dry_run or client.post(f"{spec.endpoint}/test", json=existing).status_code in {200, 204})
    ):
        return StepResult(spec.step_name, False, spec.ok_summary)

    if not dry_run:
        updated = dict(existing)
        updated.update(spec.top_level)
        updated["fields"] = _merge_fields(existing.get("fields", []), spec.desired_fields)
        client.put(f"{spec.endpoint}/{existing['id']}", json=updated).raise_for_status()
    return StepResult(spec.step_name, True, spec.update_summary)


def reconcile_sonarr_media_management(client: _ApiClient, *, dry_run: bool) -> StepResult:
    spec = _ConfigSpec(
        step_name="Sonarr Hardlinks",
        endpoint="/api/v3/config/mediamanagement",
        desired={"copyUsingHardlinks": True},
        ok_summary="copyUsingHardlinks is already enabled",
    )
    return _reconcile_config(client, spec, dry_run=dry_run)


def reconcile_sonarr_naming(client: _ApiClient, *, dry_run: bool) -> StepResult:
    spec = _ConfigSpec(
        step_name="Sonarr Episode Naming",
        endpoint="/api/v3/config/naming",
        desired={
            "renameEpisodes": True,
            "seriesFolderFormat": "{Series TitleYear}",
            "seasonFolderFormat": "Season {season:00}",
            "specialsFolderFormat": "Season 00",
        },
        ok_summary="Standard episode format active with '{Series TitleYear}/Season {season:00}' (Specials='Season 00')",
    )
    return _reconcile_config(client, spec, dry_run=dry_run)


def reconcile_sonarr_root_folder(client: _ApiClient, tv_root_folder: str, *, dry_run: bool) -> StepResult:
    endpoint = "/api/v3/rootfolder"
    resp = client.get(endpoint)
    resp.raise_for_status()
    existing_paths = {str(f.get("path", "")).rstrip("/") for f in _json_list(resp, endpoint)}
    target = tv_root_folder.rstrip("/")
    if target in existing_paths:
        return StepResult("Sonarr Root Folder", False, f"Root folder '{target}' already configured")
    if not dry_run:
        client.post(endpoint, json={"path": target}).raise_for_status()
    return StepResult("Sonarr Root Folder", True, f"Add root folder '{target}'")


def reconcile_sonarr_indexer_config(client: _ApiClient, *, dry_run: bool) -> StepResult:
    spec = _ConfigSpec(
        step_name="Sonarr RSS Sync",
        endpoint="/api/v3/config/indexer",
        desired={"rssSyncInterval": 60},
        ok_summary="rssSyncInterval is already 60 minutes",
    )
    return _reconcile_config(client, spec, dry_run=dry_run)


def reconcile_sonarr_qbittorrent(
    client: _ApiClient,
    username: str,
    password: str,
    *,
    unhealthy_sources: set[str] | None = None,
    dry_run: bool,
) -> StepResult:
    spec = _ProviderSpec(
        step_name="Sonarr -> qBittorrent",
        endpoint="/api/v3/downloadclient",
        health_sources=frozenset({"DownloadClientCheck", "DownloadClientStatusCheck"}),
        implementation="QBittorrent",
        config_contract="QBittorrentSettings",
        resource_name="qBittorrent",
        top_level={
            "enable": True,
            "protocol": "torrent",
            "priority": 1,
            "removeCompletedDownloads": False,
            "removeFailedDownloads": True,
        },
        desired_fields={
            "host": "qbittorrent",
            "port": 8080,
            "useSsl": False,
            "username": username,
            "password": password,
            "tvCategory": "tv",
        },
        masked_field_name="password",
        create_summary="Create qBittorrent download client (http://qbittorrent:8080)",
        ok_summary="qBittorrent client already configured and verified",
        update_summary="Update qBittorrent download client settings/credentials",
    )
    return _reconcile_provider(client, spec, unhealthy_sources=unhealthy_sources or set(), dry_run=dry_run)


def reconcile_sonarr_jellyfin(
    client: _ApiClient,
    jellyfin_api_key: str,
    *,
    unhealthy_sources: set[str] | None = None,
    dry_run: bool,
) -> StepResult:
    spec = _ProviderSpec(
        step_name="Sonarr -> Jellyfin",
        endpoint="/api/v3/notification",
        health_sources=frozenset({"NotificationStatusCheck"}),
        implementation="MediaBrowser",
        config_contract="MediaBrowserSettings",
        resource_name="Jellyfin",
        top_level={
            "onGrab": False,
            "onDownload": True,
            "onUpgrade": True,
            "onRename": True,
            "onSeriesAdd": False,
            "onSeriesDelete": True,
            "onEpisodeFileDelete": True,
            "onEpisodeFileDeleteForUpgrade": True,
            "onHealthIssue": False,
            "onHealthRestored": False,
            "onApplicationUpdate": False,
            "onManualInteractionRequired": False,
        },
        desired_fields={
            "host": "jellyfin",
            "port": 8096,
            "useSsl": False,
            "apiKey": jellyfin_api_key,
            "notify": False,
            "updateLibrary": True,
        },
        masked_field_name="apiKey",
        create_summary="Create Jellyfin Connect notification (http://jellyfin:8096)",
        ok_summary="Jellyfin Connect already configured and verified",
        update_summary="Update Jellyfin Connect notification settings/token",
    )
    return _reconcile_provider(client, spec, unhealthy_sources=unhealthy_sources or set(), dry_run=dry_run)


def reconcile_radarr_jellyfin(
    client: _ApiClient,
    jellyfin_api_key: str,
    *,
    unhealthy_sources: set[str] | None = None,
    dry_run: bool,
) -> StepResult:
    spec = _ProviderSpec(
        step_name="Radarr -> Jellyfin",
        endpoint="/api/v3/notification",
        health_sources=frozenset({"NotificationStatusCheck"}),
        implementation="MediaBrowser",
        config_contract="MediaBrowserSettings",
        resource_name="Jellyfin",
        top_level={
            "onGrab": False,
            "onDownload": True,
            "onUpgrade": True,
            "onRename": True,
            "onMovieAdded": False,
            "onMovieDelete": True,
            "onMovieFileDelete": True,
            "onMovieFileDeleteForUpgrade": True,
            "onHealthIssue": False,
            "onHealthRestored": False,
            "onApplicationUpdate": False,
            "onManualInteractionRequired": False,
        },
        desired_fields={
            "host": "jellyfin",
            "port": 8096,
            "useSsl": False,
            "apiKey": jellyfin_api_key,
            "notify": False,
            "updateLibrary": True,
        },
        masked_field_name="apiKey",
        create_summary="Create Jellyfin Connect notification (http://jellyfin:8096)",
        ok_summary="Jellyfin Connect already configured and verified",
        update_summary="Update Jellyfin Connect notification settings/token",
    )
    return _reconcile_provider(client, spec, unhealthy_sources=unhealthy_sources or set(), dry_run=dry_run)


def reconcile_prowlarr_sonarr_app(
    client: _ApiClient,
    sonarr_api_key: str,
    *,
    unhealthy_sources: set[str] | None = None,
    dry_run: bool,
) -> StepResult:
    spec = _ProviderSpec(
        step_name="Prowlarr -> Sonarr",
        endpoint="/api/v1/applications",
        health_sources=frozenset({"ApplicationStatusCheck", "ApplicationCheck"}),
        implementation="Sonarr",
        config_contract="SonarrSettings",
        resource_name="Sonarr",
        top_level={"syncLevel": "fullSync"},
        desired_fields={
            "prowlarrUrl": "http://prowlarr:9696",
            "baseUrl": "http://sonarr:8989",
            "apiKey": sonarr_api_key,
            "syncCategories": SYNC_CATEGORIES,
            "animeSyncCategories": ANIME_SYNC_CATEGORIES,
        },
        masked_field_name="apiKey",
        create_summary="Link Sonarr application in Prowlarr (fullSync)",
        ok_summary="Sonarr application sync already configured and verified",
        update_summary="Update Sonarr application sync settings/API key",
    )
    return _reconcile_provider(client, spec, unhealthy_sources=unhealthy_sources or set(), dry_run=dry_run)


def reconcile_prowlarr_nyaa_indexer(client: _ApiClient, *, dry_run: bool) -> StepResult:
    endpoint = "/api/v1/indexer"
    resp = client.get(endpoint)
    resp.raise_for_status()
    if any(i.get("definitionName") == "nyaasi" for i in _json_list(resp, endpoint)):
        return StepResult("Prowlarr -> Nyaa.si", False, "Nyaa.si indexer already present in Prowlarr")

    if not dry_run:
        schema_endpoint = "/api/v1/indexer/schema"
        schema_resp = client.get(schema_endpoint)
        schema_resp.raise_for_status()
        template = next(
            (s for s in _json_list(schema_resp, schema_endpoint) if s.get("definitionName") == "nyaasi"),
            None,
        )
        if template is None:
            raise RuntimeError("Prowlarr indexer schema did not contain 'nyaasi'")
        payload = {
            **template,
            "name": "Nyaa.si",
            "enable": True,
            "appProfileId": template.get("appProfileId") or 1,
            "priority": template.get("priority") or 25,
        }
        client.post(endpoint, json=payload).raise_for_status()
        client.post("/api/v1/command", json={"name": "ApplicationIndexerSync"}).raise_for_status()

    return StepResult("Prowlarr -> Nyaa.si", True, "Add Nyaa.si indexer and trigger ApplicationIndexerSync")


def _run_sonarr_track(
    cfg: ArrBootstrapConfig,
    *,
    dry_run: bool,
    transport: httpx.BaseTransport | None,
    client: httpx.Client | None = None,
) -> list[StepResult]:
    assert cfg.sonarr_api_key is not None
    with contextlib.ExitStack() as stack:
        if client is None:
            api_client: _ApiClient = stack.enter_context(
                httpx.Client(
                    base_url=cfg.sonarr_url,
                    headers={"X-Api-Key": cfg.sonarr_api_key},
                    timeout=_RECONCILE_TIMEOUT,
                    transport=transport,
                )
            )
        else:
            api_client = _ServarrClient(client, cfg.sonarr_url, cfg.sonarr_api_key)
        unhealthy = _unhealthy_sources(api_client, "v3")
        return [
            reconcile_sonarr_media_management(api_client, dry_run=dry_run),
            reconcile_sonarr_naming(api_client, dry_run=dry_run),
            reconcile_sonarr_root_folder(api_client, cfg.tv_root_folder, dry_run=dry_run),
            reconcile_sonarr_indexer_config(api_client, dry_run=dry_run),
            reconcile_sonarr_qbittorrent(
                api_client,
                cfg.homelab_username,
                cfg.homelab_password,
                unhealthy_sources=unhealthy,
                dry_run=dry_run,
            ),
            reconcile_sonarr_jellyfin(
                api_client,
                cfg.jellyfin_api_key,
                unhealthy_sources=unhealthy,
                dry_run=dry_run,
            ),
        ]


def _run_prowlarr_track(
    cfg: ArrBootstrapConfig,
    *,
    dry_run: bool,
    transport: httpx.BaseTransport | None,
    client: httpx.Client | None = None,
) -> list[StepResult]:
    assert cfg.prowlarr_api_key is not None
    assert cfg.sonarr_api_key is not None
    with contextlib.ExitStack() as stack:
        if client is None:
            api_client: _ApiClient = stack.enter_context(
                httpx.Client(
                    base_url=cfg.prowlarr_url,
                    headers={"X-Api-Key": cfg.prowlarr_api_key},
                    timeout=_RECONCILE_TIMEOUT,
                    transport=transport,
                )
            )
        else:
            api_client = _ServarrClient(client, cfg.prowlarr_url, cfg.prowlarr_api_key)
        unhealthy = _unhealthy_sources(api_client, "v1")
        return [
            reconcile_prowlarr_sonarr_app(
                api_client,
                cfg.sonarr_api_key,
                unhealthy_sources=unhealthy,
                dry_run=dry_run,
            ),
            reconcile_prowlarr_nyaa_indexer(api_client, dry_run=dry_run),
        ]


def _run_radarr_track(
    cfg: ArrBootstrapConfig,
    *,
    dry_run: bool,
    transport: httpx.BaseTransport | None,
    client: httpx.Client | None = None,
) -> list[StepResult]:
    assert cfg.radarr_api_key is not None
    with contextlib.ExitStack() as stack:
        if client is None:
            api_client: _ApiClient = stack.enter_context(
                httpx.Client(
                    base_url=cfg.radarr_url,
                    headers={"X-Api-Key": cfg.radarr_api_key},
                    timeout=_RECONCILE_TIMEOUT,
                    transport=transport,
                )
            )
        else:
            api_client = _ServarrClient(client, cfg.radarr_url, cfg.radarr_api_key)
        unhealthy = _unhealthy_sources(api_client, "v3")
        return [
            reconcile_radarr_jellyfin(
                api_client,
                cfg.jellyfin_api_key,
                unhealthy_sources=unhealthy,
                dry_run=dry_run,
            )
        ]


def run_reconciliation(
    cfg: ArrBootstrapConfig,
    *,
    dry_run: bool,
    transport: httpx.BaseTransport | None = None,
    client: httpx.Client | None = None,
) -> list[StepResult]:
    """Run Sonarr, Prowlarr, and Radarr (when available) bootstrap tracks concurrently."""
    if not cfg.sonarr_api_key or not cfg.prowlarr_api_key:
        raise RuntimeError("Sonarr and Prowlarr API keys are required before reconciliation")

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        s_fut = pool.submit(_run_sonarr_track, cfg, dry_run=dry_run, transport=transport, client=client)
        p_fut = pool.submit(_run_prowlarr_track, cfg, dry_run=dry_run, transport=transport, client=client)
        futures = [s_fut, p_fut]
        if cfg.radarr_api_key:
            futures.append(pool.submit(_run_radarr_track, cfg, dry_run=dry_run, transport=transport, client=client))
        return [result for future in futures for result in future.result()]


# ==============================================================================
# CLI Output Helpers & Entrypoint
# ==============================================================================


def _render_info_table(cfg: ArrBootstrapConfig, preconditions: list[PreconditionResult]) -> int:
    table = Table(title="Arr Services Bootstrap Diagnostics")
    table.add_column("Property", style="cyan", no_wrap=True)
    table.add_column("Value", style="green")
    rows = (
        ("Homelab Directory", format_path(cfg.homelab_dir)),
        (".env File", format_path(cfg.env_file)),
        ("MEDIA_DIR", cfg.media_dir),
        ("TV Root Folder", cfg.tv_root_folder),
        ("Sonarr URL", cfg.sonarr_url),
        ("Sonarr API Key", mask_secret(cfg.sonarr_api_key)),
        ("Radarr URL", cfg.radarr_url),
        ("Radarr API Key", mask_secret(cfg.radarr_api_key)),
        ("Prowlarr URL", cfg.prowlarr_url),
        ("Prowlarr API Key", mask_secret(cfg.prowlarr_api_key)),
        ("qBittorrent URL", cfg.qbittorrent_url),
        ("Jellyfin URL", cfg.jellyfin_url),
        ("Jellyfin API Key", mask_secret(cfg.jellyfin_api_key)),
    )
    for label, val in rows:
        table.add_row(label, val)
    for pre in preconditions:
        status_str = f"[bold green]OK[/] — {pre.detail}" if pre.ok else f"[bold red]FAIL[/] — {pre.detail}"
        table.add_row(f"Precondition: {pre.name}", status_str)
    console.print(table)
    return 0 if all(p.ok for p in preconditions) else 1


def _render_execution(
    cfg: ArrBootstrapConfig,
    preconditions: list[PreconditionResult],
    *,
    dry_run: bool,
    client: httpx.Client | None = None,
) -> int:
    mode_label = "[bold yellow](DRY RUN)[/]" if dry_run else "[bold green](APPLY)[/]"
    prefix = "[bold cyan]\\[sonarr/bootstrap][/]"
    console.print(f"{prefix} {mode_label} Bootstrapping Sonarr + Prowlarr + Radarr (when available)")
    console.print(f"{prefix} TV Root Folder: [magenta]{cfg.tv_root_folder}[/]\n")

    console.print("[bold]Preconditions:[/]")
    for pre in preconditions:
        icon = "[bold green]✓[/]" if pre.ok else "[bold red]✗[/]"
        console.print(f"  {icon} [cyan]{pre.name}:[/] {pre.detail}")
    console.print()

    if not all(p.ok for p in preconditions):
        console.print("[bold red]Aborting: upstream preconditions failed. Resolve the items above first.[/]")
        return 1

    steps = run_reconciliation(cfg, dry_run=dry_run, client=client)
    changes = sum(1 for s in steps if s.changed)
    console.print("[bold]Reconciliation Steps:[/]")
    for step in steps:
        if step.changed:
            icon = "[bold yellow]~[/]" if dry_run else "[bold green]✓[/]"
            verb = "Would apply" if dry_run else "Applied"
            console.print(f"  {icon} [cyan]{step.name}:[/] {verb} — {step.summary}")
        else:
            console.print(f"  [bold green]✓[/] [cyan]{step.name}:[/] {step.summary}")

    if changes == 0:
        console.print("\n[bold green]Selected Arr services are fully configured and verified. No changes needed.[/]")
    elif dry_run:
        console.print(
            "\n[bold yellow]Dry-run complete. Re-run with [bold green]--apply[/bold green] to commit changes.[/]"
        )
    else:
        console.print(f"\n[bold green]Applied {changes} bootstrap change(s) across the Arr services.[/]")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sonarr, Prowlarr, and optional Radarr Inter-Service Bootstrap Manager")
    parser.add_argument(
        "-a",
        "--apply",
        action="store_true",
        help="Apply changes to Sonarr, Prowlarr, and Radarr when available (default: dry-run preview)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying services (default behavior)",
    )
    parser.add_argument(
        "--info",
        action="store_true",
        help="Print diagnostic configuration and upstream precondition table",
    )
    parser.add_argument("--homelab-dir", type=Path, default=None, help="Path to homelab directory")
    parser.add_argument("--env-file", type=Path, default=None, help="Path to homelab .env file")
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    cfg = load_bootstrap_config(homelab_dir=args.homelab_dir, env_file=args.env_file)
    with httpx.Client(timeout=_RECONCILE_TIMEOUT) as shared_client:
        preconditions = check_preconditions(cfg, client=shared_client)
        if args.info:
            return _render_info_table(cfg, preconditions)
        return _render_execution(cfg, preconditions, dry_run=not args.apply, client=shared_client)


if __name__ == "__main__":
    sys.exit(main())

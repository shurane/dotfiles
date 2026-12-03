#!/usr/bin/env -S uv run
# /// script
# requires-python = "==3.14.*"
# dependencies = [
#     "httpx>=0.27.0",
#     "rich>=13.0.0",
# ]
# ///
"""Sonarr & Prowlarr Inter-Service Bootstrap Manager.

Idempotently configures both Sonarr and Prowlarr via their REST APIs after
validating upstream preconditions (Sonarr, Prowlarr, qBittorrent auth, Jellyfin API key):
1. Sonarr Media Management & Naming (hardlinks enabled, Episode renaming + `Season {season:00}`)
2. Sonarr Root Folder (`{MEDIA_DIR}/tv`, defaulting to `/mnt/mango/media/tv`)
3. Sonarr Indexer Config (`rssSyncInterval = 60` minutes)
4. Sonarr -> qBittorrent Download Client (`http://qbittorrent:8080`, category `tv`)
5. Sonarr -> Jellyfin Connect Notification (`http://jellyfin:8096`, `updateLibrary = True`)
6. Prowlarr -> Sonarr App Sync (`fullSync`, TV + Anime categories)
7. Prowlarr Baseline Indexer (`Nyaa.si` via schema template + immediate `ApplicationIndexerSync`)
"""

# ruff: noqa: S101
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, NamedTuple, override

import httpx
from rich.console import Console
from rich.table import Table

console = Console()
DEFAULT_MEDIA_DIR = "/mnt/mango/media"
SYNC_CATEGORIES = [5000, 5010, 5020, 5030, 5040, 5045, 5050, 5070]
ANIME_SYNC_CATEGORIES = [5070]


class ArrBootstrapConfig(NamedTuple):
    homelab_dir: Path
    env_file: Path
    media_dir: str
    tv_root_folder: str
    sonarr_url: str
    prowlarr_url: str
    qbittorrent_url: str
    jellyfin_url: str
    sonarr_config_xml: Path
    prowlarr_config_xml: Path
    sonarr_api_key: str | None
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
    if len(value) <= 8:
        return "********"
    return f"{value[:4]}...{value[-4:]}"


def parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a .env file without external dependencies."""
    if not env_path.exists():
        return {}
    result: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            result[key] = val
    return result


def read_xml_api_key(config_xml: Path) -> str | None:
    """Extract <ApiKey> from Sonarr or Prowlarr config.xml."""
    if not config_xml.exists():
        return None
    try:
        tree = ET.parse(config_xml)
        key = (tree.getroot().findtext("ApiKey") or "").strip()
        return key or None
    except (ET.ParseError, OSError):
        return None


def resolve_url(
    service: str,
    default_port: int,
    env: dict[str, str],
) -> str:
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
    """Load paths, URLs, credentials, and XML API keys for Sonarr & Prowlarr."""
    resolved_homelab = homelab_dir or Path(__file__).resolve().parent.parent
    resolved_env = env_file or (resolved_homelab / ".env")
    env = parse_env_file(resolved_env)

    def _get(key: str, default: str = "") -> str:
        return os.environ.get(key) or env.get(key) or default

    media_dir = _get("MEDIA_DIR", DEFAULT_MEDIA_DIR).rstrip("/")
    sonarr_xml = resolved_homelab / "sonarr" / "config" / "config.xml"
    prowlarr_xml = resolved_homelab / "prowlarr" / "config" / "config.xml"

    return ArrBootstrapConfig(
        homelab_dir=resolved_homelab,
        env_file=resolved_env,
        media_dir=media_dir,
        tv_root_folder=f"{media_dir}/tv",
        sonarr_url=resolve_url("sonarr", 8989, env),
        prowlarr_url=resolve_url("prowlarr", 9696, env),
        qbittorrent_url=resolve_url("qbittorrent", 8080, env),
        jellyfin_url=resolve_url("jellyfin", 8096, env),
        sonarr_config_xml=sonarr_xml,
        prowlarr_config_xml=prowlarr_xml,
        sonarr_api_key=_get("SONARR_API_KEY") or read_xml_api_key(sonarr_xml),
        prowlarr_api_key=_get("PROWLARR_API_KEY") or read_xml_api_key(prowlarr_xml),
        homelab_username=_get("HOMELAB_USERNAME"),
        homelab_password=_get("HOMELAB_PASSWORD"),
        jellyfin_api_key=_get("JELLYFIN_API_KEY"),
    )


def check_preconditions(
    cfg: ArrBootstrapConfig,
    transport: httpx.BaseTransport | None = None,
) -> list[PreconditionResult]:
    """Verify Wave 1 & Wave 2 dependencies before attempting cross-service wiring."""
    results: list[PreconditionResult] = []
    client_kwargs: dict[str, Any] = {"timeout": 10.0}
    if transport is not None:
        client_kwargs["transport"] = transport

    with httpx.Client(**client_kwargs) as client:
        # 1. Sonarr API key + reachability
        if not cfg.sonarr_api_key:
            results.append(
                PreconditionResult(
                    "Sonarr API",
                    False,
                    f"Missing <ApiKey> in {format_path(cfg.sonarr_config_xml)} (start sonarr first)",
                )
            )
        else:
            try:
                resp = client.get(
                    f"{cfg.sonarr_url}/api/v3/system/status",
                    headers={"X-Api-Key": cfg.sonarr_api_key},
                )
                if resp.status_code == 200:
                    ver = resp.json().get("version", "unknown")
                    results.append(PreconditionResult("Sonarr API", True, f"Reachable (v{ver}) at {cfg.sonarr_url}"))
                else:
                    results.append(
                        PreconditionResult("Sonarr API", False, f"HTTP {resp.status_code} from {cfg.sonarr_url}")
                    )
            except (httpx.HTTPError, ValueError) as exc:
                results.append(PreconditionResult("Sonarr API", False, f"Unreachable ({exc})"))

        # 2. Prowlarr API key + reachability
        if not cfg.prowlarr_api_key:
            results.append(
                PreconditionResult(
                    "Prowlarr API",
                    False,
                    f"Missing <ApiKey> in {format_path(cfg.prowlarr_config_xml)} (start prowlarr first)",
                )
            )
        else:
            try:
                resp = client.get(
                    f"{cfg.prowlarr_url}/api/v1/system/status",
                    headers={"X-Api-Key": cfg.prowlarr_api_key},
                )
                if resp.status_code == 200:
                    ver = resp.json().get("version", "unknown")
                    results.append(
                        PreconditionResult("Prowlarr API", True, f"Reachable (v{ver}) at {cfg.prowlarr_url}")
                    )
                else:
                    results.append(
                        PreconditionResult("Prowlarr API", False, f"HTTP {resp.status_code} from {cfg.prowlarr_url}")
                    )
            except (httpx.HTTPError, ValueError) as exc:
                results.append(PreconditionResult("Prowlarr API", False, f"Unreachable ({exc})"))

        # 3. qBittorrent reachability + credentials
        if not cfg.homelab_username or not cfg.homelab_password:
            results.append(
                PreconditionResult(
                    "qBittorrent Auth",
                    False,
                    "Missing HOMELAB_USERNAME or HOMELAB_PASSWORD in .env",
                )
            )
        else:
            try:
                resp = client.post(
                    f"{cfg.qbittorrent_url}/api/v2/auth/login",
                    data={"username": cfg.homelab_username, "password": cfg.homelab_password},
                )
                if resp.status_code == 204 or (resp.status_code == 200 and resp.text.strip() == "Ok."):
                    results.append(
                        PreconditionResult(
                            "qBittorrent Auth",
                            True,
                            f"Authenticated as '{cfg.homelab_username}' at {cfg.qbittorrent_url}",
                        )
                    )
                else:
                    results.append(
                        PreconditionResult(
                            "qBittorrent Auth",
                            False,
                            f"Login rejected at {cfg.qbittorrent_url} (run `auth --apply --services qbittorrent`)",
                        )
                    )
            except httpx.HTTPError as exc:
                results.append(PreconditionResult("qBittorrent Auth", False, f"Unreachable ({exc})"))

        # 4. Jellyfin reachability + API key
        if not cfg.jellyfin_api_key:
            results.append(PreconditionResult("Jellyfin API Key", False, "Missing JELLYFIN_API_KEY in .env"))
        else:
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
                    results.append(
                        PreconditionResult("Jellyfin API Key", True, f"Valid token at {cfg.jellyfin_url}")
                    )
                else:
                    results.append(
                        PreconditionResult(
                            "Jellyfin API Key",
                            False,
                            f"HTTP {resp.status_code} at {cfg.jellyfin_url} (verify JELLYFIN_API_KEY in Jellyfin)",
                        )
                    )
            except httpx.HTTPError as exc:
                results.append(PreconditionResult("Jellyfin API Key", False, f"Unreachable ({exc})"))

    return results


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


def reconcile_sonarr_media_management(client: httpx.Client, *, dry_run: bool) -> StepResult:
    resp = client.get("/api/v3/config/mediamanagement")
    resp.raise_for_status()
    mm = resp.json()
    if mm.get("copyUsingHardlinks") is True:
        return StepResult("Sonarr Hardlinks", False, "copyUsingHardlinks is already enabled")
    if not dry_run:
        mm["copyUsingHardlinks"] = True
        client.put("/api/v3/config/mediamanagement", json=mm).raise_for_status()
    return StepResult("Sonarr Hardlinks", True, "copyUsingHardlinks -> True")


def reconcile_sonarr_naming(client: httpx.Client, *, dry_run: bool) -> StepResult:
    resp = client.get("/api/v3/config/naming")
    resp.raise_for_status()
    naming = resp.json()
    changes: list[str] = []
    if naming.get("renameEpisodes") is not True:
        changes.append(f"renameEpisodes: {naming.get('renameEpisodes')} -> True")
        naming["renameEpisodes"] = True
    if naming.get("seasonFolderFormat") != "Season {season:00}":
        changes.append(f"seasonFolderFormat: {naming.get('seasonFolderFormat')!r} -> 'Season {{season:00}}'")
        naming["seasonFolderFormat"] = "Season {season:00}"

    if not changes:
        return StepResult(
            "Sonarr Episode Naming",
            False,
            "Standard episode format active with renameEpisodes=True and 'Season {season:00}'",
        )
    if not dry_run:
        client.put("/api/v3/config/naming", json=naming).raise_for_status()
    return StepResult("Sonarr Episode Naming", True, "; ".join(changes))


def reconcile_sonarr_root_folder(client: httpx.Client, tv_root_folder: str, *, dry_run: bool) -> StepResult:
    resp = client.get("/api/v3/rootfolder")
    resp.raise_for_status()
    folders = resp.json()
    existing_paths = {str(f.get("path", "")).rstrip("/") for f in folders}
    target = tv_root_folder.rstrip("/")
    if target in existing_paths:
        return StepResult("Sonarr Root Folder", False, f"Root folder '{target}' already configured")
    if not dry_run:
        client.post("/api/v3/rootfolder", json={"path": target}).raise_for_status()
    return StepResult("Sonarr Root Folder", True, f"Add root folder '{target}'")


def reconcile_sonarr_indexer_config(client: httpx.Client, *, dry_run: bool) -> StepResult:
    resp = client.get("/api/v3/config/indexer")
    resp.raise_for_status()
    cfg = resp.json()
    if cfg.get("rssSyncInterval") == 60:
        return StepResult("Sonarr RSS Sync", False, "rssSyncInterval is already 60 minutes")
    old = cfg.get("rssSyncInterval")
    if not dry_run:
        cfg["rssSyncInterval"] = 60
        client.put("/api/v3/config/indexer", json=cfg).raise_for_status()
    return StepResult("Sonarr RSS Sync", True, f"rssSyncInterval: {old} -> 60 minutes")


def reconcile_sonarr_qbittorrent(
    client: httpx.Client,
    username: str,
    password: str,
    *,
    dry_run: bool,
) -> StepResult:
    resp = client.get("/api/v3/downloadclient")
    resp.raise_for_status()
    clients = resp.json()
    existing = next((c for c in clients if c.get("implementation") == "QBittorrent"), None)

    desired_fields: dict[str, Any] = {
        "host": "qbittorrent",
        "port": 8080,
        "useSsl": False,
        "username": username,
        "password": password,
        "tvCategory": "tv",
    }

    if existing is None:
        if not dry_run:
            payload = {
                "enable": True,
                "protocol": "torrent",
                "priority": 1,
                "removeCompletedDownloads": False,
                "removeFailedDownloads": True,
                "name": "qBittorrent",
                "implementation": "QBittorrent",
                "configContract": "QBittorrentSettings",
                "fields": [{"name": k, "value": v} for k, v in desired_fields.items()],
            }
            client.post("/api/v3/downloadclient", json=payload).raise_for_status()
        return StepResult("Sonarr -> qBittorrent", True, "Create qBittorrent download client (http://qbittorrent:8080)")

    fmap = _fields_to_map(existing.get("fields", []))
    non_secret_ok = (
        existing.get("enable") is True
        and existing.get("removeCompletedDownloads") is False
        and existing.get("removeFailedDownloads") is True
        and fmap.get("host") == "qbittorrent"
        and fmap.get("port") == 8080
        and fmap.get("useSsl") is False
        and fmap.get("username") == username
        and fmap.get("tvCategory") == "tv"
        and bool(fmap.get("password"))
    )
    if non_secret_ok:
        test_resp = client.post("/api/v3/downloadclient/test", json=existing)
        if test_resp.status_code == 200:
            return StepResult("Sonarr -> qBittorrent", False, "qBittorrent client already configured and verified")

    if not dry_run:
        updated = dict(existing)
        updated["enable"] = True
        updated["removeCompletedDownloads"] = False
        updated["removeFailedDownloads"] = True
        updated["fields"] = _merge_fields(existing.get("fields", []), desired_fields)
        client.put(f"/api/v3/downloadclient/{existing['id']}", json=updated).raise_for_status()
    return StepResult("Sonarr -> qBittorrent", True, "Update qBittorrent download client settings/credentials")


def reconcile_sonarr_jellyfin(
    client: httpx.Client,
    jellyfin_api_key: str,
    *,
    dry_run: bool,
) -> StepResult:
    resp = client.get("/api/v3/notification")
    resp.raise_for_status()
    notifs = resp.json()
    existing = next((n for n in notifs if n.get("implementation") == "MediaBrowser"), None)

    desired_fields: dict[str, Any] = {
        "host": "jellyfin",
        "port": 8096,
        "useSsl": False,
        "apiKey": jellyfin_api_key,
        "notify": False,
        "updateLibrary": True,
    }
    desired_triggers: dict[str, bool] = {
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
    }

    if existing is None:
        if not dry_run:
            payload = {
                "name": "Jellyfin",
                "implementation": "MediaBrowser",
                "configContract": "MediaBrowserSettings",
                **desired_triggers,
                "fields": [{"name": k, "value": v} for k, v in desired_fields.items()],
            }
            client.post("/api/v3/notification", json=payload).raise_for_status()
        return StepResult("Sonarr -> Jellyfin", True, "Create Jellyfin Connect notification (http://jellyfin:8096)")

    fmap = _fields_to_map(existing.get("fields", []))
    triggers_ok = all(existing.get(k) == v for k, v in desired_triggers.items())
    non_secret_ok = (
        triggers_ok
        and fmap.get("host") == "jellyfin"
        and fmap.get("port") == 8096
        and fmap.get("useSsl") is False
        and fmap.get("updateLibrary") is True
        and bool(fmap.get("apiKey"))
    )
    if non_secret_ok:
        test_resp = client.post("/api/v3/notification/test", json=existing)
        if test_resp.status_code == 200:
            return StepResult("Sonarr -> Jellyfin", False, "Jellyfin Connect already configured and verified")

    if not dry_run:
        updated = dict(existing)
        updated.update(desired_triggers)
        updated["fields"] = _merge_fields(existing.get("fields", []), desired_fields)
        client.put(f"/api/v3/notification/{existing['id']}", json=updated).raise_for_status()
    return StepResult("Sonarr -> Jellyfin", True, "Update Jellyfin Connect notification settings/token")


def reconcile_prowlarr_sonarr_app(
    client: httpx.Client,
    sonarr_api_key: str,
    *,
    dry_run: bool,
) -> StepResult:
    resp = client.get("/api/v1/applications")
    resp.raise_for_status()
    apps = resp.json()
    existing = next((a for a in apps if a.get("implementation") == "Sonarr"), None)

    desired_fields: dict[str, Any] = {
        "prowlarrUrl": "http://prowlarr:9696",
        "baseUrl": "http://sonarr:8989",
        "apiKey": sonarr_api_key,
        "syncCategories": SYNC_CATEGORIES,
        "animeSyncCategories": ANIME_SYNC_CATEGORIES,
    }

    if existing is None:
        if not dry_run:
            payload = {
                "name": "Sonarr",
                "syncLevel": "fullSync",
                "implementation": "Sonarr",
                "configContract": "SonarrSettings",
                "fields": [{"name": k, "value": v} for k, v in desired_fields.items()],
            }
            client.post("/api/v1/applications", json=payload).raise_for_status()
        return StepResult("Prowlarr -> Sonarr", True, "Link Sonarr application in Prowlarr (fullSync)")

    fmap = _fields_to_map(existing.get("fields", []))
    non_secret_ok = (
        existing.get("syncLevel") == "fullSync"
        and fmap.get("prowlarrUrl") == "http://prowlarr:9696"
        and fmap.get("baseUrl") == "http://sonarr:8989"
        and fmap.get("syncCategories") == SYNC_CATEGORIES
        and fmap.get("animeSyncCategories") == ANIME_SYNC_CATEGORIES
        and bool(fmap.get("apiKey"))
    )
    if non_secret_ok:
        test_resp = client.post("/api/v1/applications/test", json=existing)
        if test_resp.status_code == 200:
            return StepResult("Prowlarr -> Sonarr", False, "Sonarr application sync already configured and verified")

    if not dry_run:
        updated = dict(existing)
        updated["syncLevel"] = "fullSync"
        updated["fields"] = _merge_fields(existing.get("fields", []), desired_fields)
        client.put(f"/api/v1/applications/{existing['id']}", json=updated).raise_for_status()
    return StepResult("Prowlarr -> Sonarr", True, "Update Sonarr application sync settings/API key")


def reconcile_prowlarr_nyaa_indexer(client: httpx.Client, *, dry_run: bool) -> StepResult:
    resp = client.get("/api/v1/indexer")
    resp.raise_for_status()
    indexers = resp.json()
    existing = next((i for i in indexers if i.get("definitionName") == "nyaasi"), None)
    if existing is not None:
        return StepResult("Prowlarr -> Nyaa.si", False, "Nyaa.si indexer already present in Prowlarr")

    if not dry_run:
        schema_resp = client.get("/api/v1/indexer/schema")
        schema_resp.raise_for_status()
        template = next((s for s in schema_resp.json() if s.get("definitionName") == "nyaasi"), None)
        if template is None:
            raise RuntimeError("Prowlarr indexer schema did not contain 'nyaasi'")
        payload = dict(template)
        payload["name"] = "Nyaa.si"
        payload["enable"] = True
        payload["appProfileId"] = payload.get("appProfileId") or 1
        payload["priority"] = payload.get("priority") or 25
        client.post("/api/v1/indexer", json=payload).raise_for_status()
        client.post("/api/v1/command", json={"name": "ApplicationIndexerSync"}).raise_for_status()

    return StepResult("Prowlarr -> Nyaa.si", True, "Add Nyaa.si indexer and trigger ApplicationIndexerSync")


def run_reconciliation(
    cfg: ArrBootstrapConfig,
    *,
    dry_run: bool,
    transport: httpx.BaseTransport | None = None,
) -> list[StepResult]:
    """Run all Sonarr and Prowlarr bootstrap steps in order."""
    if not cfg.sonarr_api_key or not cfg.prowlarr_api_key:
        raise RuntimeError("Sonarr and Prowlarr API keys are required before reconciliation")

    sonarr_kwargs: dict[str, Any] = {
        "base_url": cfg.sonarr_url,
        "headers": {"X-Api-Key": cfg.sonarr_api_key},
        "timeout": 20.0,
    }
    prowlarr_kwargs: dict[str, Any] = {
        "base_url": cfg.prowlarr_url,
        "headers": {"X-Api-Key": cfg.prowlarr_api_key},
        "timeout": 20.0,
    }
    if transport is not None:
        sonarr_kwargs["transport"] = transport
        prowlarr_kwargs["transport"] = transport

    results: list[StepResult] = []
    with httpx.Client(**sonarr_kwargs) as s_client:
        results.append(reconcile_sonarr_media_management(s_client, dry_run=dry_run))
        results.append(reconcile_sonarr_naming(s_client, dry_run=dry_run))
        results.append(reconcile_sonarr_root_folder(s_client, cfg.tv_root_folder, dry_run=dry_run))
        results.append(reconcile_sonarr_indexer_config(s_client, dry_run=dry_run))
        results.append(
            reconcile_sonarr_qbittorrent(
                s_client,
                cfg.homelab_username,
                cfg.homelab_password,
                dry_run=dry_run,
            )
        )
        results.append(reconcile_sonarr_jellyfin(s_client, cfg.jellyfin_api_key, dry_run=dry_run))

    with httpx.Client(**prowlarr_kwargs) as p_client:
        results.append(reconcile_prowlarr_sonarr_app(p_client, cfg.sonarr_api_key, dry_run=dry_run))
        results.append(reconcile_prowlarr_nyaa_indexer(p_client, dry_run=dry_run))

    return results


# ==============================================================================
# Unit Test Suite
# ==============================================================================


class TestBootstrapArr(unittest.TestCase):
    """Unit tests for config loading, preconditions, and idempotent API reconciliation."""

    @override
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.homelab_dir = Path(self.temp_dir.name)
        (self.homelab_dir / "sonarr" / "config").mkdir(parents=True)
        (self.homelab_dir / "prowlarr" / "config").mkdir(parents=True)
        (self.homelab_dir / "sonarr" / "config" / "config.xml").write_text(
            "<Config><ApiKey>sonarr-key-1234</ApiKey></Config>",
            encoding="utf-8",
        )
        (self.homelab_dir / "prowlarr" / "config" / "config.xml").write_text(
            "<Config><ApiKey>prowlarr-key-5678</ApiKey></Config>",
            encoding="utf-8",
        )
        (self.homelab_dir / ".env").write_text(
            "HOSTNAME_BASE=example.com\n"
            "MEDIA_DIR=/srv/storage/media\n"
            "HOMELAB_USERNAME=admin\n"
            "HOMELAB_PASSWORD=secretpw\n"
            "JELLYFIN_API_KEY=jf-token-9999\n",
            encoding="utf-8",
        )

    @override
    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_load_bootstrap_config_respects_media_dir_and_xml(self) -> None:
        old_env = os.environ.copy()
        try:
            for k in ("MEDIA_DIR", "HOSTNAME_BASE", "SONARR_API_KEY", "PROWLARR_API_KEY"):
                os.environ.pop(k, None)
            cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
            assert cfg.media_dir == "/srv/storage/media"
            assert cfg.tv_root_folder == "/srv/storage/media/tv"
            assert cfg.sonarr_url == "https://sonarr.example.com"
            assert cfg.prowlarr_url == "https://prowlarr.example.com"
            assert cfg.sonarr_api_key == "sonarr-key-1234"
            assert cfg.prowlarr_api_key == "prowlarr-key-5678"
            assert cfg.jellyfin_api_key == "jf-token-9999"
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_preconditions_pass_and_fail_cleanly(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)

        def ok_handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/v3/system/status":
                return httpx.Response(200, json={"version": "4.0.0"})
            if req.url.path == "/api/v1/system/status":
                return httpx.Response(200, json={"version": "1.0.0"})
            if req.url.path == "/api/v2/auth/login":
                return httpx.Response(200, text="Ok.")
            if req.url.path == "/System/Info":
                return httpx.Response(200, json={"ServerName": "JF"})
            return httpx.Response(404)

        checks = check_preconditions(cfg, transport=httpx.MockTransport(ok_handler))
        assert all(c.ok for c in checks)

        def fail_qbit_handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/v2/auth/login":
                return httpx.Response(200, text="Fails.")
            return ok_handler(req)

        checks_fail = check_preconditions(cfg, transport=httpx.MockTransport(fail_qbit_handler))
        qbit_res = next(c for c in checks_fail if c.name == "qBittorrent Auth")
        assert not qbit_res.ok
        assert "auth --apply --services qbittorrent" in qbit_res.detail

    def test_reconciliation_dry_run_apply_and_idempotent_rerun(self) -> None:
        cfg = load_bootstrap_config(homelab_dir=self.homelab_dir)
        state: dict[str, Any] = {
            "mm": {"copyUsingHardlinks": False},
            "naming": {
                "renameEpisodes": False,
                "seasonFolderFormat": "Season {season}",
                "standardEpisodeFormat": "{Series Title} - S{season:00}E{episode:00} - {Episode Title}",
            },
            "rootfolders": [],
            "indexer_cfg": {"rssSyncInterval": 15},
            "downloadclients": [],
            "notifications": [],
            "apps": [],
            "indexers": [],
            "commands": [],
        }

        def handler(req: httpx.Request) -> httpx.Response:
            p, m = req.url.path, req.method
            if p == "/api/v3/config/mediamanagement":
                if m == "PUT":
                    state["mm"] = json.loads(req.content)
                return httpx.Response(200, json=state["mm"])
            if p == "/api/v3/config/naming":
                if m == "PUT":
                    state["naming"] = json.loads(req.content)
                return httpx.Response(200, json=state["naming"])
            if p == "/api/v3/rootfolder":
                if m == "POST":
                    body = json.loads(req.content)
                    state["rootfolders"].append({"id": 1, "path": body["path"]})
                    return httpx.Response(201, json=state["rootfolders"][-1])
                return httpx.Response(200, json=state["rootfolders"])
            if p == "/api/v3/config/indexer":
                if m == "PUT":
                    state["indexer_cfg"] = json.loads(req.content)
                return httpx.Response(200, json=state["indexer_cfg"])
            if p == "/api/v3/downloadclient":
                if m == "POST":
                    body = json.loads(req.content)
                    body["id"] = 1
                    for f in body["fields"]:
                        if f["name"] == "password":
                            f["value"] = "********"
                    state["downloadclients"].append(body)
                    return httpx.Response(201, json=body)
                return httpx.Response(200, json=state["downloadclients"])
            if p == "/api/v3/downloadclient/test":
                return httpx.Response(200, json={})
            if p == "/api/v3/notification":
                if m == "POST":
                    body = json.loads(req.content)
                    body["id"] = 1
                    for f in body["fields"]:
                        if f["name"] == "apiKey":
                            f["value"] = "********"
                    state["notifications"].append(body)
                    return httpx.Response(201, json=body)
                return httpx.Response(200, json=state["notifications"])
            if p == "/api/v3/notification/test":
                return httpx.Response(200, json={})
            if p == "/api/v1/applications":
                if m == "POST":
                    body = json.loads(req.content)
                    body["id"] = 1
                    for f in body["fields"]:
                        if f["name"] == "apiKey":
                            f["value"] = "********"
                    state["apps"].append(body)
                    return httpx.Response(201, json=body)
                return httpx.Response(200, json=state["apps"])
            if p == "/api/v1/applications/test":
                return httpx.Response(200, json={})
            if p == "/api/v1/indexer":
                if m == "POST":
                    body = json.loads(req.content)
                    body["id"] = 1
                    state["indexers"].append(body)
                    return httpx.Response(201, json=body)
                return httpx.Response(200, json=state["indexers"])
            if p == "/api/v1/indexer/schema":
                return httpx.Response(200, json=[{"definitionName": "nyaasi", "fields": []}])
            if p == "/api/v1/command" and m == "POST":
                state["commands"].append(json.loads(req.content))
                return httpx.Response(201, json={})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)

        # 1. Dry-run reports all 8 changes without mutating state
        dry_res = run_reconciliation(cfg, dry_run=True, transport=transport)
        assert len(dry_res) == 8
        assert all(r.changed for r in dry_res)
        assert state["rootfolders"] == []

        # 2. Apply mutates all 8 resources
        apply_res = run_reconciliation(cfg, dry_run=False, transport=transport)
        assert all(r.changed for r in apply_res)
        assert state["rootfolders"][0]["path"] == cfg.tv_root_folder
        assert state["naming"]["seasonFolderFormat"] == "Season {season:00}"
        assert state["naming"]["renameEpisodes"]
        assert len(state["commands"]) == 1

        # 3. Re-run is completely idempotent (0 changes)
        rerun_res = run_reconciliation(cfg, dry_run=False, transport=transport)
        assert all(not r.changed for r in rerun_res)


def run_tests() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestBootstrapArr)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


# ==============================================================================
# CLI Entrypoint
# ==============================================================================


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sonarr & Prowlarr Inter-Service Bootstrap Manager",
    )
    parser.add_argument(
        "-a",
        "--apply",
        action="store_true",
        help="Apply changes to Sonarr and Prowlarr via REST API (default: dry-run preview)",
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
    parser.add_argument(
        "-t",
        "--test",
        action="store_true",
        help="Run built-in unit test suite and exit",
    )
    parser.add_argument(
        "--homelab-dir",
        type=Path,
        default=None,
        help="Path to homelab directory (default: auto-detected)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Path to homelab .env file (default: auto-detected)",
    )

    args = parser.parse_args()
    if args.test:
        return run_tests()

    cfg = load_bootstrap_config(homelab_dir=args.homelab_dir, env_file=args.env_file)
    preconditions = check_preconditions(cfg)

    if args.info:
        table = Table(title="Sonarr & Prowlarr Bootstrap Diagnostics")
        table.add_column("Property", style="cyan", no_wrap=True)
        table.add_column("Value", style="green")
        table.add_row("Homelab Directory", format_path(cfg.homelab_dir))
        table.add_row(".env File", format_path(cfg.env_file))
        table.add_row("MEDIA_DIR", cfg.media_dir)
        table.add_row("TV Root Folder", cfg.tv_root_folder)
        table.add_row("Sonarr URL", cfg.sonarr_url)
        table.add_row("Sonarr API Key", mask_secret(cfg.sonarr_api_key))
        table.add_row("Prowlarr URL", cfg.prowlarr_url)
        table.add_row("Prowlarr API Key", mask_secret(cfg.prowlarr_api_key))
        table.add_row("qBittorrent URL", cfg.qbittorrent_url)
        table.add_row("Jellyfin URL", cfg.jellyfin_url)
        table.add_row("Jellyfin API Key", mask_secret(cfg.jellyfin_api_key))
        for pre in preconditions:
            status_str = f"[bold green]OK[/] — {pre.detail}" if pre.ok else f"[bold red]FAIL[/] — {pre.detail}"
            table.add_row(f"Precondition: {pre.name}", status_str)
        console.print(table)
        return 0 if all(p.ok for p in preconditions) else 1

    is_dry_run = not args.apply
    mode_label = "[bold yellow](DRY RUN)[/]" if is_dry_run else "[bold green](APPLY)[/]"
    prefix = "[bold cyan]\\[sonarr/bootstrap][/]"
    console.print(f"{prefix} {mode_label} Bootstrapping Sonarr + Prowlarr")
    console.print(f"{prefix} TV Root Folder: [magenta]{cfg.tv_root_folder}[/]\n")

    console.print("[bold]Preconditions:[/]")
    failed_pre = False
    for pre in preconditions:
        if pre.ok:
            console.print(f"  [bold green]✓[/] [cyan]{pre.name}:[/] {pre.detail}")
        else:
            console.print(f"  [bold red]✗[/] [cyan]{pre.name}:[/] {pre.detail}")
            failed_pre = True
    console.print()

    if failed_pre:
        console.print("[bold red]Aborting: upstream preconditions failed. Resolve the items above first.[/]")
        return 1

    steps = run_reconciliation(cfg, dry_run=is_dry_run)
    changes = 0
    console.print("[bold]Reconciliation Steps:[/]")
    for step in steps:
        if step.changed:
            changes += 1
            icon = "[bold yellow]~[/]" if is_dry_run else "[bold green]✓[/]"
            verb = "Would apply" if is_dry_run else "Applied"
            console.print(f"  {icon} [cyan]{step.name}:[/] {verb} — {step.summary}")
        else:
            console.print(f"  [bold green]✓[/] [cyan]{step.name}:[/] {step.summary}")

    if changes == 0:
        console.print("\n[bold green]Sonarr and Prowlarr are fully configured and verified. No changes needed.[/]")
    elif is_dry_run:
        console.print(
            "\n[bold yellow]Dry-run complete. Re-run with [bold green]--apply[/bold green] to commit changes.[/]"
        )
    else:
        console.print(f"\n[bold green]Applied {changes} bootstrap change(s) across Sonarr and Prowlarr.[/]")

    return 0


if __name__ == "__main__":
    sys.exit(main())

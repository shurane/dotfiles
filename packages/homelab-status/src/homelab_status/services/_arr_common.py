"""Shared Servarr (*arr) authentication, concurrent API fetching, and diagnostic helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio
import httpx
from pydantic import TypeAdapter, ValidationError
from rich.panel import Panel
from rich.table import Table

from homelab_status.common import format_route_line
from homelab_status.models import HealthStatus, ServiceResult, TargetConnection

_ARR_LIST_PAYLOAD = TypeAdapter(list[dict[str, Any]])
_ARR_DICT_PAYLOAD = TypeAdapter(dict[str, Any])
_NAMING_ID_TOKEN = re.compile(r"\{([A-Za-z][A-Za-z0-9]*Id)\}", re.IGNORECASE)
_ARR_LIST_ENDPOINTS = frozenset(
    {
        "health",
        "rootfolder",
        "series",
        "downloadclient",
        "indexer",
        "notification",
        "indexerstatus",
        "applications",
        "movie",
        "indexerproxy",
        "tag",
    }
)
_ARR_DICT_ENDPOINTS = frozenset({"queue", "mediamanagement", "naming", "indexerstats", "systemstatus"})


@dataclass(slots=True)
class ArrCheckItem:
    """One shared deep health check row for a Servarr service."""

    name: str
    passed: bool
    details: str
    warning: bool = False

if TYPE_CHECKING:
    from homelab_status.models import StatusContext


@dataclass(slots=True)
class ArrAuthFetchResult:
    auth_ok: bool = False
    auth_error: str = ""
    api_key: str = ""
    version: str | None = None
    payloads: dict[str, Any] = field(default_factory=dict)
    api_errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ArrContainerSnapshot:
    found: bool = False
    status: str = "unknown"
    health: str = "unknown"
    restart_count: int = 0


def format_arr_version(raw_version: str) -> str | None:
    """Normalize an *arr version string (e.g. '4.0.14.2939' -> 'v4.0.14')."""
    v = raw_version.strip()
    if not v:
        return None
    m = re.match(r"^(\d+\.\d+(\.\d+)?)", v)
    return f"v{m.group(1)}" if m else (v if v.startswith("v") else f"v{v}")


def extract_naming_id_tokens(formats: dict[str, str]) -> dict[str, list[str]]:
    """Find identifier tokens by naming format, including tokens added by future Servarr versions."""
    return {name: sorted(set(_NAMING_ID_TOKEN.findall(value)), key=str.casefold) for name, value in formats.items()}


def collect_naming_formats(config: dict[str, Any], labels: dict[str, str] | None = None) -> dict[str, str]:
    """Collect configured *arr naming formats, including fields added by future versions."""
    known_labels = labels or {}
    formats: dict[str, str] = {}
    for key, value in config.items():
        if key.casefold().endswith("colonreplacementformat"):
            continue
        if key.endswith("Format") and isinstance(value, str):
            name = known_labels.get(key)
            if name is None:
                words = re.sub(r"(?<!^)(?=[A-Z])", " ", key.removesuffix("Format"))
                name = f"{words.title()} format"
            formats[name] = value
    return formats


def display_naming_id_token(token: str) -> str:
    """Format known external IDs consistently and leave future tokens visible."""
    return {
        "imdbid": "IMDb",
        "tmdbid": "TMDb",
        "tvdbid": "TVDB",
        "tvmazeid": "TVMaze",
    }.get(token.casefold(), token.removesuffix("Id"))


def render_arr_checks_table(title: str, checks: list[ArrCheckItem], console: Any) -> None:
    """Render a consistent detailed-check table for Sonarr and Radarr."""
    table = Table(title=title, show_header=True, header_style="bold magenta")
    table.add_column("Check", style="bold", width=30)
    table.add_column("Status", width=10, justify="center")
    table.add_column("Details", style="dim")
    for item in checks:
        if item.passed:
            badge = "[bold green]PASS ✔[/bold green]"
        elif item.warning:
            badge = "[bold yellow]WARN ⚠[/bold yellow]"
        else:
            badge = "[bold red]FAIL ✖[/bold red]"
        table.add_row(item.name, badge, item.details)
    console.print()
    console.print(table)
    console.print()


def render_arr_verdict(
    console: Any,
    *,
    service_label: str,
    connection: TargetConnection | None,
    all_passed: bool,
    checks: list[ArrCheckItem],
    catalog_label: str,
    catalog_details: str,
    root_folders: str,
    hardlinks_enabled: bool,
    download_clients: list[str],
    indexers: list[str],
    jellyfin_enabled: bool,
    queue_total: int,
    queue_warnings: int,
) -> None:
    """Render a consistent detailed verdict panel for Sonarr and Radarr."""
    route_line = format_route_line(connection)
    label = service_label.upper()
    if all_passed:
        hardlinks = "enabled" if hardlinks_enabled else "disabled"
        jellyfin = "enabled (updateLibrary)" if jellyfin_enabled else "inactive"
        verdict = Panel(
            f"[bold green]✔ ALL {label} STORAGE, HARDLINK & WIRING CHECKS PASSED[/bold green]\n\n"
            f"{route_line}"
            f"• [bold]{catalog_label}:[/bold] {catalog_details}\n"
            f"• [bold]Root & Hardlinks:[/bold] [bold magenta]{root_folders}[/bold magenta] "
            f"[dim](copyUsingHardlinks: [bold cyan]{hardlinks}[/bold cyan])[/dim]\n"
            f"• [bold]Wiring:[/bold] Client=[bold cyan]{', '.join(download_clients) or 'none'}[/bold cyan] • "
            f"Indexers=[bold cyan]{', '.join(indexers) or 'none'}[/bold cyan] • "
            f"Jellyfin=[bold cyan]{jellyfin}[/bold cyan]\n"
            f"• [bold]Queue:[/bold] [bold cyan]{queue_total}[/bold cyan] active "
            f"[dim]({queue_warnings} warnings/errors)[/dim]",
            title="[bold green]Status: HEALTHY & WIRED[/bold green]",
            border_style="green",
        )
    else:
        failed = sum(1 for check in checks if not check.passed and not check.warning)
        verdict = Panel(
            f"[bold red]✖ {failed} CRITICAL CHECK(S) FAILED[/bold red]\n\n"
            f"{route_line}"
            "Review the table above for auth, root folder accessibility, cross-device mounts, or health errors.",
            title="[bold red]Status: DEGRADED / UNHEALTHY[/bold red]",
            border_style="red",
        )
    console.print(verdict)
    console.print()


def format_arr_naming_id_branch(tokens_by_format: dict[str, list[str]]) -> str:
    """Format the ID token summary branch identically for Sonarr and Radarr."""
    tokens = sorted({token for values in tokens_by_format.values() for token in values}, key=str.casefold)
    names = ", ".join(display_naming_id_token(token) for token in tokens) or "none configured"
    style = "[bold cyan]" if tokens else "[dim]"
    closing_style = "[/bold cyan]" if tokens else "[/dim]"
    return f"🏷 Naming IDs: {style}{names}{closing_style}"


def extract_health_alerts(health_items: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Extract (errors, warnings) messages from a Servarr /health payload."""
    errors: list[str] = []
    warnings: list[str] = []
    for item in health_items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        msg = str(item.get("message") or item.get("source") or "Unknown health issue")
        if item_type == "error":
            errors.append(msg)
        elif item_type == "warning":
            warnings.append(msg)
    return errors, warnings


def _validate_login_response(login_res: httpx.Response, cookie_name: str) -> str:
    """Return an empty string if WebUI /login succeeded, else a concise failure reason."""
    location = login_res.headers.get("location", "")
    if "loginFailed=true" in location:
        return "Authentication failed: invalid credentials (loginFailed=true)"
    if login_res.status_code not in {200, 302, 303}:
        return f"Authentication failed: HTTP {login_res.status_code}"
    if cookie_name not in login_res.cookies:
        return f"Authentication failed: missing {cookie_name} cookie"
    return ""


async def _fetch_arr_endpoints(
    client: httpx.AsyncClient,
    api_key: str,
    endpoints: dict[str, str],
) -> tuple[dict[str, Any], list[str]]:
    """Fetch Servarr REST endpoints concurrently with X-Api-Key."""
    payloads: dict[str, Any] = {}
    api_errors: list[str] = []
    headers = {"X-Api-Key": api_key}

    async def _fetch_one(key: str, path: str) -> None:
        try:
            resp = await client.get(path, headers=headers)
            if resp.status_code != 200:
                api_errors.append(f"{path}: HTTP {resp.status_code}")
                return
            payload = resp.json()
            if key in _ARR_LIST_ENDPOINTS:
                payloads[key] = _ARR_LIST_PAYLOAD.validate_python(payload)
            elif key in _ARR_DICT_ENDPOINTS:
                payloads[key] = _ARR_DICT_PAYLOAD.validate_python(payload)
            else:
                api_errors.append(f"{path}: no response shape defined for endpoint '{key}'")
        except ValidationError as exc:
            api_errors.append(f"{path}: unexpected response shape ({exc.title})")
        except Exception as exc:
            api_errors.append(f"{path}: {exc}")

    async with anyio.create_task_group() as tg:
        for key, path in endpoints.items():
            tg.start_soon(_fetch_one, key, path)

    return payloads, api_errors


async def authenticate_and_fetch_arr(
    ctx: StatusContext,
    service_slug: str,
    cookie_name: str,
    endpoints: dict[str, str],
) -> ArrAuthFetchResult:
    """Log into a Servarr WebUI, resolve apiKey + version, and fetch API endpoints concurrently."""
    async with httpx.AsyncClient(base_url=ctx.base_url(service_slug), timeout=ctx.http_timeout) as client:
        login_res = await client.post(
            "/login",
            data={"username": ctx.username, "password": ctx.password},
            follow_redirects=False,
        )
        if login_err := _validate_login_response(login_res, cookie_name):
            return ArrAuthFetchResult(auth_ok=False, auth_error=login_err)

        init_res = await client.get("/initialize.json")
        if init_res.status_code != 200:
            return ArrAuthFetchResult(
                auth_ok=False,
                auth_error=f"Failed to query /initialize.json: HTTP {init_res.status_code}",
            )

        init_data = init_res.json()
        api_key = str(init_data.get("apiKey") or "").strip()
        version = format_arr_version(str(init_data.get("version") or ""))
        if not api_key:
            return ArrAuthFetchResult(
                auth_ok=False,
                auth_error="Missing apiKey in /initialize.json",
                version=version,
            )

        payloads, api_errors = await _fetch_arr_endpoints(client, api_key, endpoints)
        return ArrAuthFetchResult(
            auth_ok=True,
            api_key=api_key,
            version=version,
            payloads=payloads,
            api_errors=api_errors,
        )


async def fetch_arr_container_snapshot(ctx: StatusContext, container_name: str) -> ArrContainerSnapshot:
    """Inspect Docker container status/health/restarts unless --no-docker is enabled."""
    if ctx.no_docker:
        return ArrContainerSnapshot()
    c = await ctx.get_container(container_name, full=True)
    if not c:
        return ArrContainerSnapshot()
    return ArrContainerSnapshot(
        found=True,
        status=getattr(c, "status", "unknown"),
        health=getattr(c, "health", "none") or "none",
        restart_count=getattr(c, "restart_count", 0),
    )


def eval_container_lifecycle(
    snap: ArrContainerSnapshot,
    container_name: str,
    *,
    no_docker: bool,
) -> tuple[bool, bool, str]:
    """Evaluate (passed, warning, details) for an *arr container lifecycle check."""
    if no_docker:
        return True, False, "Docker inspection skipped (--no-docker)"
    if not snap.found:
        return False, False, f"Container '{container_name}' not found"
    is_running = snap.status == "running"
    h_str = f" • Health: '{snap.health}'" if snap.health != "none" else ""
    r_str = f" • {snap.restart_count} restarts" if snap.restart_count > 0 else ""
    return is_running, is_running and snap.restart_count > 0, f"State: '{snap.status}'{h_str}{r_str}"


def eval_auth_status(
    auth_ok: bool,
    auth_error: str,
    api_key: str,
    api_errors: list[str],
    username: str,
) -> tuple[bool, str]:
    """Evaluate (passed, details) for WebUI auth, apiKey retrieval, and REST fetches."""
    if not auth_ok or not api_key:
        return False, auth_error or "Authentication failed or missing API key"
    if api_errors:
        return False, f"API fetch failed: {'; '.join(api_errors)}"
    return True, f"Authenticated as '{username}' via /login • API key acquired"


def eval_health_alert_status(
    errors: list[str],
    warnings: list[str],
    api_path: str,
) -> tuple[bool, bool, str]:
    """Evaluate (passed, warning, details) for Servarr /health alerts."""
    if errors:
        return False, False, f"{len(errors)} error(s): {'; '.join(errors[:2])}"
    if warnings:
        return False, True, f"{len(warnings)} warning(s): {'; '.join(warnings[:2])}"
    return True, False, f"0 health errors or warnings reported by {api_path}"


@dataclass(frozen=True, slots=True)
class ArrServiceIdentity:
    service_id: str
    name: str
    container: str


async def build_arr_unhealthy_result(
    ctx: StatusContext,
    identity: ArrServiceIdentity,
    elapsed_ms: float,
    branches: list[str],
    summary_and_error: tuple[str, str],
) -> ServiceResult:
    """Build a standardized UNHEALTHY ServiceResult with optional missing-container note."""
    summary, error = summary_and_error
    missing_note = ""
    if not ctx.no_docker and not await ctx.get_container(identity.container):
        missing_note = " (container missing)"
    return ServiceResult(
        service_id=identity.service_id,
        name=identity.name,
        container=identity.container,
        status=HealthStatus.UNHEALTHY,
        latency_ms=elapsed_ms,
        summary=f"{summary}{missing_note}",
        branches=[f"{b}{missing_note}" if missing_note else b for b in branches],
        error=error,
    )

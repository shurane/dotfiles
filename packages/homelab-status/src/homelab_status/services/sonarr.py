"""Sonarr TV automation, hardlink filesystem, and inter-service wiring health check."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio
from rich.panel import Panel

from homelab_status.common import format_bytes, format_connection_badge, format_route_line, render_command_header
from homelab_status.models import ContainerName, HealthStatus, ServiceResult, StatusContext, TargetConnection
from homelab_status.services._arr_common import (
    ArrCheckItem,
    ArrContainerSnapshot,
    ArrServiceIdentity,
    authenticate_and_fetch_arr,
    build_arr_unhealthy_result,
    collect_naming_formats,
    display_naming_id_token,
    eval_auth_status,
    eval_container_lifecycle,
    eval_health_alert_status,
    extract_health_alerts,
    extract_naming_id_tokens,
    fetch_arr_container_snapshot,
    format_arr_naming_id_branch,
    format_arr_version,
    render_arr_checks_table,
)

if TYPE_CHECKING:
    from rich.console import Console

_format_arr_version = format_arr_version
SONARR_IDENTITY = ArrServiceIdentity(service_id="sonarr", name="Sonarr", container=ContainerName.SONARR)

HARDLINK_EXEC_CMD = (
    "sh -c 'test -d /mnt/mango/media/tv && test -w /mnt/mango/media/tv "
    '&& stat -c "%d" /mnt/mango/torrents /mnt/mango/media/tv\''
)
SONARR_ENDPOINTS: dict[str, str] = {
    "health": "/api/v3/health",
    "rootfolder": "/api/v3/rootfolder",
    "series": "/api/v3/series",
    "queue": "/api/v3/queue",
    "downloadclient": "/api/v3/downloadclient",
    "indexer": "/api/v3/indexer",
    "notification": "/api/v3/notification",
    "mediamanagement": "/api/v3/config/mediamanagement",
    "naming": "/api/v3/config/naming",
}


SonarrCheckItem = ArrCheckItem


@dataclass(slots=True)
class SonarrCatalogSummary:
    total_series: int = 0
    monitored_series: int = 0
    episode_files: int = 0
    size_on_disk_bytes: int = 0


@dataclass(slots=True)
class SonarrRootFolderInfo:
    path: str
    accessible: bool = False
    free_space_bytes: int = 0


@dataclass(slots=True)
class SonarrWiringSummary:
    enabled_download_clients: list[str] = field(default_factory=list)
    enabled_indexers: list[str] = field(default_factory=list)
    jellyfin_connected: bool = False
    jellyfin_updates_library: bool = False
    copy_using_hardlinks: bool = False
    series_folder_format: str = ""
    season_folder_format: str = ""
    specials_folder_format: str = ""
    standard_episode_format: str = ""
    daily_episode_format: str = ""
    anime_episode_format: str = ""
    naming_id_tokens: dict[str, list[str]] = field(default_factory=dict)


@dataclass(slots=True)
class SonarrQueueSummary:
    total_records: int = 0
    warning_or_error_count: int = 0
    issue_titles: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SonarrRawData:
    username: str = "username"
    no_docker: bool = False
    container_found: bool = False
    container_status: str = "unknown"
    container_health: str = "unknown"
    restart_count: int = 0
    version: str | None = None
    auth_ok: bool = False
    auth_error: str = ""
    api_key: str = ""
    api_errors: list[str] = field(default_factory=list)
    health_items: list[dict[str, Any]] = field(default_factory=list)
    root_folders: list[dict[str, Any]] = field(default_factory=list)
    series: list[dict[str, Any]] = field(default_factory=list)
    queue: dict[str, Any] = field(default_factory=dict)
    download_clients: list[dict[str, Any]] = field(default_factory=list)
    indexers: list[dict[str, Any]] = field(default_factory=list)
    notifications: list[dict[str, Any]] = field(default_factory=list)
    media_management: dict[str, Any] = field(default_factory=dict)
    naming: dict[str, Any] = field(default_factory=dict)
    mount_check_code: int = -1
    mount_check_out: str = ""
    torrents_dev_id: str = ""
    tv_dev_id: str = ""


@dataclass(slots=True)
class SonarrDeepReport:
    connection: TargetConnection | None = None
    version: str | None = None
    all_passed: bool = True
    checks: list[SonarrCheckItem] = field(default_factory=list)
    catalog: SonarrCatalogSummary = field(default_factory=SonarrCatalogSummary)
    root_folders: list[SonarrRootFolderInfo] = field(default_factory=list)
    wiring: SonarrWiringSummary = field(default_factory=SonarrWiringSummary)
    queue: SonarrQueueSummary = field(default_factory=SonarrQueueSummary)
    health_errors: list[str] = field(default_factory=list)
    health_warnings: list[str] = field(default_factory=list)
    raw_data: dict[str, Any] = field(default_factory=dict)


def _is_notification_enabled(item: dict[str, Any]) -> bool:
    """Return True if a Sonarr notification entry is enabled."""
    if item.get("enable") is False:
        return False
    trigger_keys = (
        "onGrab",
        "onDownload",
        "onUpgrade",
        "onRename",
        "onSeriesAdd",
        "onSeriesDelete",
        "onEpisodeFileDelete",
        "onEpisodeFileDeleteForUpgrade",
    )
    if any(k in item for k in trigger_keys):
        return any(bool(item.get(k)) for k in trigger_keys)
    return bool(item.get("enable", True))


def _notification_updates_library(item: dict[str, Any]) -> bool:
    """Return True if a MediaBrowser notification has updateLibrary enabled."""
    if "updateLibrary" in item:
        return bool(item.get("updateLibrary"))
    for field_item in item.get("fields") or []:
        if isinstance(field_item, dict) and field_item.get("name") == "updateLibrary":
            return bool(field_item.get("value"))
    return False


def _parse_stat_device_ids(output: str) -> tuple[str, str]:
    """Extract filesystem device IDs for torrents and media/tv from `stat -c '%d'` output."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if len(lines) >= 2:
        return lines[0], lines[1]
    return "", ""


def _summarize_catalog(series_list: list[dict[str, Any]]) -> SonarrCatalogSummary:
    """Summarize monitored series, episode file counts, and disk usage."""
    monitored = sum(1 for s in series_list if s.get("monitored") is True)
    episode_files = 0
    size_bytes = 0
    for s in series_list:
        stats = s.get("statistics") or {}
        if isinstance(stats, dict):
            episode_files += int(stats.get("episodeFileCount", 0) or 0)
            size_bytes += int(stats.get("sizeOnDisk", 0) or 0)
    return SonarrCatalogSummary(
        total_series=len(series_list),
        monitored_series=monitored,
        episode_files=episode_files,
        size_on_disk_bytes=size_bytes,
    )


def _summarize_queue(queue_data: dict[str, Any]) -> SonarrQueueSummary:
    """Summarize active Sonarr download queue and tracked warning/error records."""
    records = queue_data.get("records") or []
    total_records = int(queue_data.get("totalRecords", len(records)) or 0)
    issues = [
        str(r.get("title") or "Unknown")
        for r in records
        if isinstance(r, dict) and r.get("trackedDownloadStatus") in {"warning", "error"}
    ]
    return SonarrQueueSummary(
        total_records=total_records,
        warning_or_error_count=len(issues),
        issue_titles=issues,
    )


def _is_indexer_enabled(item: dict[str, Any]) -> bool:
    """Return True if a Sonarr v3/v4 indexer entry is enabled."""
    if item.get("enable") is False:
        return False
    return item.get("enable") is True or any(
        item.get(flag) is True for flag in ("enableRss", "enableAutomaticSearch", "enableInteractiveSearch")
    )


def _summarize_wiring(raw: SonarrRawData) -> SonarrWiringSummary:
    """Extract download clients, indexers, Jellyfin Connect, hardlink, and naming settings."""
    enabled_clients = [
        str(dc.get("name") or dc.get("implementation") or "Unknown")
        for dc in raw.download_clients
        if isinstance(dc, dict) and dc.get("enable") is True
    ]
    enabled_indexers = [
        str(idx.get("name") or idx.get("implementation") or "Unknown")
        for idx in raw.indexers
        if isinstance(idx, dict) and _is_indexer_enabled(idx)
    ]
    media_browser = [
        n
        for n in raw.notifications
        if isinstance(n, dict)
        and (n.get("implementation") == "MediaBrowser" or "jellyfin" in str(n.get("name", "")).lower())
    ]
    naming_formats = collect_naming_formats(
        raw.naming,
        {
            "seriesFolderFormat": "Series folder",
            "seasonFolderFormat": "Season folder",
            "specialsFolderFormat": "Specials folder",
            "standardEpisodeFormat": "Standard episode",
            "dailyEpisodeFormat": "Daily episode",
            "animeEpisodeFormat": "Anime episode",
        },
    )
    id_tokens_by_format = extract_naming_id_tokens(naming_formats)
    return SonarrWiringSummary(
        enabled_download_clients=enabled_clients,
        enabled_indexers=enabled_indexers,
        jellyfin_connected=any(_is_notification_enabled(n) for n in media_browser),
        jellyfin_updates_library=any(
            _is_notification_enabled(n) and _notification_updates_library(n) for n in media_browser
        ),
        copy_using_hardlinks=bool(raw.media_management.get("copyUsingHardlinks", False)),
        series_folder_format=str(raw.naming.get("seriesFolderFormat", "")),
        season_folder_format=str(raw.naming.get("seasonFolderFormat", "")),
        specials_folder_format=str(raw.naming.get("specialsFolderFormat", "")),
        standard_episode_format=naming_formats.get("Standard episode", ""),
        daily_episode_format=naming_formats.get("Daily episode", ""),
        anime_episode_format=naming_formats.get("Anime episode", ""),
        naming_id_tokens=id_tokens_by_format,
    )


def _populate_raw_from_payloads(raw: SonarrRawData, payloads: dict[str, Any]) -> None:
    """Store fetched JSON payloads on SonarrRawData."""
    raw.health_items = list(payloads.get("health") or [])
    raw.root_folders = list(payloads.get("rootfolder") or [])
    raw.series = list(payloads.get("series") or [])
    raw.queue = dict(payloads.get("queue") or {})
    raw.download_clients = list(payloads.get("downloadclient") or [])
    raw.indexers = list(payloads.get("indexer") or [])
    raw.notifications = list(payloads.get("notification") or [])
    raw.media_management = dict(payloads.get("mediamanagement") or {})
    raw.naming = dict(payloads.get("naming") or {})


async def _gather_sonarr_raw_data(ctx: StatusContext) -> SonarrRawData:
    """Collect Docker container state, hardlink filesystem stats, and Sonarr REST API telemetry."""
    raw = SonarrRawData(username=ctx.username, no_docker=ctx.no_docker)

    async def _fetch_docker() -> None:
        snap = await fetch_arr_container_snapshot(ctx, ContainerName.SONARR)
        raw.container_found = snap.found
        raw.container_status = snap.status
        raw.container_health = snap.health
        raw.restart_count = snap.restart_count

    async def _fetch_hardlink_mount() -> None:
        if ctx.no_docker:
            return
        code, out = await ctx.exec_container(ContainerName.SONARR, HARDLINK_EXEC_CMD)
        raw.mount_check_code = code
        raw.mount_check_out = out.strip()
        if code == 0:
            raw.torrents_dev_id, raw.tv_dev_id = _parse_stat_device_ids(out)

    async def _fetch_api() -> None:
        try:
            res = await authenticate_and_fetch_arr(ctx, "sonarr", "SonarrAuth", SONARR_ENDPOINTS)
            raw.auth_ok = res.auth_ok
            raw.auth_error = res.auth_error
            raw.api_key = res.api_key
            raw.version = res.version
            raw.api_errors = res.api_errors
            _populate_raw_from_payloads(raw, res.payloads)
        except Exception as exc:
            raw.auth_ok = False
            raw.auth_error = str(exc)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_fetch_docker)
        tg.start_soon(_fetch_hardlink_mount)
        tg.start_soon(_fetch_api)

    if not raw.version and not ctx.no_docker:
        raw.version = await ctx.get_container_version(ContainerName.SONARR)

    return raw


def _check_root_folders(root_folders: list[SonarrRootFolderInfo]) -> SonarrCheckItem:
    if not root_folders:
        return SonarrCheckItem(name="Root Folders", passed=False, details="No root folders configured in Sonarr")
    inaccessible = [rf.path for rf in root_folders if not rf.accessible]
    if inaccessible:
        return SonarrCheckItem(
            name="Root Folders",
            passed=False,
            details=f"Inaccessible root folder(s): {', '.join(inaccessible)}",
        )
    descs = [
        f"{rf.path} ({format_bytes(rf.free_space_bytes)} free)" if rf.free_space_bytes > 0 else rf.path
        for rf in root_folders
    ]
    return SonarrCheckItem(name="Root Folders", passed=True, details=f"Accessible: {', '.join(descs)}")


def _check_hardlinks(raw: SonarrRawData, *, copy_hardlinks: bool) -> SonarrCheckItem:
    if raw.no_docker:
        if copy_hardlinks:
            return SonarrCheckItem(
                name="Hardlinks & Atomic Mount",
                passed=True,
                details="copyUsingHardlinks enabled (Docker mount check skipped via --no-docker)",
            )
        return SonarrCheckItem(
            name="Hardlinks & Atomic Mount",
            passed=False,
            warning=True,
            details="copyUsingHardlinks is DISABLED (Docker mount check skipped via --no-docker)",
        )
    if raw.mount_check_code != 0:
        extra = f": {raw.mount_check_out}" if raw.mount_check_out else ""
        return SonarrCheckItem(
            name="Hardlinks & Atomic Mount",
            passed=False,
            details=f"/mnt/mango/media/tv missing or unwritable (exit {raw.mount_check_code}){extra}",
        )
    if not raw.torrents_dev_id or not raw.tv_dev_id or raw.torrents_dev_id != raw.tv_dev_id:
        return SonarrCheckItem(
            name="Hardlinks & Atomic Mount",
            passed=False,
            details=(
                f"Cross-device mount mismatch: /mnt/mango/torrents (dev {raw.torrents_dev_id or '?'}) "
                f"!= /mnt/mango/media/tv (dev {raw.tv_dev_id or '?'}) — atomic hardlinks disabled!"
            ),
        )
    if not copy_hardlinks:
        return SonarrCheckItem(
            name="Hardlinks & Atomic Mount",
            passed=False,
            warning=True,
            details=f"Same filesystem (dev {raw.tv_dev_id}) • copyUsingHardlinks is DISABLED in Sonarr!",
        )
    return SonarrCheckItem(
        name="Hardlinks & Atomic Mount",
        passed=True,
        details=f"copyUsingHardlinks enabled • same filesystem device ({raw.tv_dev_id})",
    )


def _build_sonarr_wiring_checks(wiring: SonarrWiringSummary) -> list[SonarrCheckItem]:
    items: list[SonarrCheckItem] = []
    if wiring.season_folder_format or wiring.series_folder_format:
        items.append(
            SonarrCheckItem(
                name="Episode Naming Format",
                passed=True,
                details=(
                    f"Series: '{wiring.series_folder_format or 'default'}' • "
                    f"Season: '{wiring.season_folder_format or 'default'}' • "
                    f"Specials: '{wiring.specials_folder_format or 'default'}' • "
                    f"Standard episode: '{wiring.standard_episode_format or 'default'}' • "
                    f"Daily: '{wiring.daily_episode_format or 'default'}' • "
                    f"Anime: '{wiring.anime_episode_format or 'default'}'"
                ),
            )
        )
    found_tokens = sorted({token for values in wiring.naming_id_tokens.values() for token in values}, key=str.casefold)
    token_names = ", ".join(display_naming_id_token(token) for token in found_tokens) or "none configured"
    per_format = "; ".join(
        f"{name}: {', '.join(display_naming_id_token(token) for token in tokens) or 'none'}"
        for name, tokens in wiring.naming_id_tokens.items()
    )
    items.append(
        SonarrCheckItem(
            name="Naming ID Tokens",
            passed=True,
            details=f"Detected: {token_names} • {per_format}",
        )
    )
    clients = wiring.enabled_download_clients
    items.append(
        SonarrCheckItem(
            name="Download Clients",
            passed=bool(clients),
            warning=not clients,
            details=(
                f"{len(clients)} enabled: {', '.join(clients)}" if clients else "0 enabled download clients configured"
            ),
        )
    )
    indexers = wiring.enabled_indexers
    items.append(
        SonarrCheckItem(
            name="Synced Indexers",
            passed=bool(indexers),
            warning=not indexers,
            details=(
                f"{len(indexers)} enabled: {', '.join(indexers)}"
                if indexers
                else "0 enabled indexers synced (check Prowlarr sync)"
            ),
        )
    )
    jf_ok = wiring.jellyfin_connected and wiring.jellyfin_updates_library
    items.append(
        SonarrCheckItem(
            name="Jellyfin Connect",
            passed=True,
            warning=not jf_ok,
            details=(
                "MediaBrowser notification enabled with updateLibrary=True"
                if jf_ok
                else "Jellyfin MediaBrowser notification missing or updateLibrary disabled"
            ),
        )
    )
    return items


def _build_sonarr_raw_data_dict(report: SonarrDeepReport) -> dict[str, Any]:
    cat = report.catalog
    wiring = report.wiring
    q = report.queue
    return {
        "catalog": {
            "total_series": cat.total_series,
            "monitored_series": cat.monitored_series,
            "episode_files": cat.episode_files,
            "size_on_disk_bytes": cat.size_on_disk_bytes,
        },
        "root_folders": [
            {"path": rf.path, "accessible": rf.accessible, "free_space_bytes": rf.free_space_bytes}
            for rf in report.root_folders
        ],
        "wiring": {
            "enabled_download_clients": wiring.enabled_download_clients,
            "enabled_indexers": wiring.enabled_indexers,
            "jellyfin_connected": wiring.jellyfin_connected,
            "jellyfin_updates_library": wiring.jellyfin_updates_library,
            "copy_using_hardlinks": wiring.copy_using_hardlinks,
            "series_folder_format": wiring.series_folder_format,
            "season_folder_format": wiring.season_folder_format,
            "specials_folder_format": wiring.specials_folder_format,
            "standard_episode_format": wiring.standard_episode_format,
            "daily_episode_format": wiring.daily_episode_format,
            "anime_episode_format": wiring.anime_episode_format,
            "naming_id_tokens": wiring.naming_id_tokens,
        },
        "queue": {
            "total_records": q.total_records,
            "warning_or_error_count": q.warning_or_error_count,
            "issue_titles": q.issue_titles,
        },
        "health_errors": report.health_errors,
        "health_warnings": report.health_warnings,
    }


def evaluate_sonarr_report(
    raw: SonarrRawData,
    connection: TargetConnection | None = None,
) -> SonarrDeepReport:
    """Evaluate raw Sonarr telemetry into a structured deep inspection report."""
    report = SonarrDeepReport(connection=connection, version=raw.version)
    report.catalog = _summarize_catalog(raw.series)
    report.queue = _summarize_queue(raw.queue)
    report.root_folders = [
        SonarrRootFolderInfo(
            path=str(rf.get("path", "")),
            accessible=bool(rf.get("accessible", False)),
            free_space_bytes=int(rf.get("freeSpace", 0) or 0),
        )
        for rf in raw.root_folders
        if isinstance(rf, dict)
    ]
    report.wiring = _summarize_wiring(raw)
    report.health_errors, report.health_warnings = extract_health_alerts(raw.health_items)

    badge, endpoint, _ = format_connection_badge(connection)
    snap = ArrContainerSnapshot(
        found=raw.container_found,
        status=raw.container_status,
        health=raw.container_health,
        restart_count=raw.restart_count,
    )
    lc_ok, lc_warn, lc_details = eval_container_lifecycle(snap, ContainerName.SONARR, no_docker=raw.no_docker)
    auth_ok, auth_details = eval_auth_status(raw.auth_ok, raw.auth_error, raw.api_key, raw.api_errors, raw.username)
    h_ok, h_warn, h_details = eval_health_alert_status(report.health_errors, report.health_warnings, "/api/v3/health")

    cat = report.catalog
    q = report.queue
    report.checks.extend(
        [
            SonarrCheckItem(
                name="Inspection Route",
                passed=True,
                details=f"Connected via {badge} [dim]({endpoint})[/dim]",
            ),
            SonarrCheckItem(name="Container Lifecycle", passed=lc_ok, warning=lc_warn, details=lc_details),
            SonarrCheckItem(name="WebUI Auth & API Key", passed=auth_ok, details=auth_details),
            SonarrCheckItem(name="Sonarr Health Alerts", passed=h_ok, warning=h_warn, details=h_details),
            _check_root_folders(report.root_folders),
            _check_hardlinks(raw, copy_hardlinks=report.wiring.copy_using_hardlinks),
            *_build_sonarr_wiring_checks(report.wiring),
            SonarrCheckItem(
                name="Series Catalog",
                passed=True,
                details=(
                    f"{cat.monitored_series:,}/{cat.total_series:,} monitored • "
                    f"{cat.episode_files:,} episodes ({format_bytes(cat.size_on_disk_bytes)})"
                ),
            ),
            SonarrCheckItem(
                name="Download Queue",
                passed=q.warning_or_error_count == 0,
                warning=q.warning_or_error_count > 0,
                details=(
                    f"{q.warning_or_error_count} warning/error item(s) out of {q.total_records}: "
                    f"{', '.join(q.issue_titles[:2])}"
                    if q.warning_or_error_count > 0
                    else f"{q.total_records} active queue item(s) • 0 warnings/errors"
                ),
            ),
        ]
    )

    report.all_passed = all(c.passed for c in report.checks if not c.warning)
    report.raw_data = _build_sonarr_raw_data_dict(report)
    return report


async def run_sonarr_deep_check(ctx: StatusContext) -> SonarrDeepReport:
    """Execute the full Sonarr deep verification suite with concurrent I/O."""
    raw = await _gather_sonarr_raw_data(ctx)
    return evaluate_sonarr_report(raw, connection=ctx.connection)


def render_sonarr_deep_report(report: SonarrDeepReport, console: Console) -> None:
    """Render structured Sonarr inspection results with Rich panels and table."""
    if report.connection:
        render_command_header(
            "📺 Sonarr TV Automation Deep Health Inspector",
            report.connection,
            console,
            border_style="magenta",
        )

    render_arr_checks_table("📺 Sonarr Service, Hardlinks & Wiring Status", report.checks, console)

    route_line = format_route_line(report.connection)
    cat = report.catalog
    wiring = report.wiring
    q = report.queue

    if report.all_passed:
        rf_str = ", ".join(rf.path for rf in report.root_folders) or "none"
        clients_str = ", ".join(wiring.enabled_download_clients) or "none"
        idx_str = ", ".join(wiring.enabled_indexers) or "none"
        jf_str = (
            "enabled (updateLibrary)" if wiring.jellyfin_connected and wiring.jellyfin_updates_library else "inactive"
        )
        hl_str = "enabled" if wiring.copy_using_hardlinks else "disabled"

        verdict = Panel(
            "[bold green]✔ ALL SONARR STORAGE, HARDLINK & WIRING CHECKS PASSED[/bold green]\n\n"
            f"{route_line}"
            f"• [bold]Series Catalog:[/bold] [bold cyan]{cat.monitored_series:,}[/bold cyan]/"
            f"[bold cyan]{cat.total_series:,}[/bold cyan] monitored • "
            f"[bold cyan]{cat.episode_files:,}[/bold cyan] episodes "
            f"[dim]({format_bytes(cat.size_on_disk_bytes)})[/dim]\n"
            f"• [bold]Root & Hardlinks:[/bold] [bold magenta]{rf_str}[/bold magenta] "
            f"[dim](copyUsingHardlinks: [bold cyan]{hl_str}[/bold cyan])[/dim]\n"
            f"• [bold]Wiring:[/bold] Client=[bold cyan]{clients_str}[/bold cyan] • "
            f"Indexers=[bold cyan]{idx_str}[/bold cyan] • Jellyfin=[bold cyan]{jf_str}[/bold cyan]\n"
            f"• [bold]Queue:[/bold] [bold cyan]{q.total_records}[/bold cyan] active "
            f"[dim]({q.warning_or_error_count} warnings/errors)[/dim]",
            title="[bold green]Status: HEALTHY & WIRED[/bold green]",
            border_style="green",
        )
    else:
        failed = sum(1 for c in report.checks if not c.passed and not c.warning)
        verdict = Panel(
            f"[bold red]✖ {failed} CRITICAL CHECK(S) FAILED[/bold red]\n\n"
            f"{route_line}"
            "Review the table above for auth, root folder accessibility, cross-device mounts, or health errors.",
            title="[bold red]Status: DEGRADED / UNHEALTHY[/bold red]",
            border_style="red",
        )

    console.print(verdict)
    console.print()


def _classify_sonarr_status(report: SonarrDeepReport) -> HealthStatus:
    has_inaccessible_rf = not report.root_folders or any(not rf.accessible for rf in report.root_folders)
    if report.health_errors or has_inaccessible_rf:
        return HealthStatus.UNHEALTHY
    wiring = report.wiring
    is_degraded = (
        not wiring.enabled_download_clients
        or not wiring.enabled_indexers
        or not wiring.copy_using_hardlinks
        or report.queue.warning_or_error_count > 0
        or bool(report.health_warnings)
    )
    return HealthStatus.DEGRADED if is_degraded else HealthStatus.HEALTHY


def _format_sonarr_branches(report: SonarrDeepReport) -> tuple[list[str], str]:
    cat = report.catalog
    wiring = report.wiring
    queue = report.queue
    size_str = format_bytes(cat.size_on_disk_bytes) if cat.size_on_disk_bytes > 0 else "0 B"

    client_str = (
        f"[bold green]{', '.join(wiring.enabled_download_clients)}[/bold green]"
        if wiring.enabled_download_clients
        else "[bold yellow]0 download clients[/bold yellow]"
    )
    idx_str = (
        f"[bold cyan]{len(wiring.enabled_indexers)}[/bold cyan] indexer(s)"
        if wiring.enabled_indexers
        else "[bold yellow]0 indexers[/bold yellow]"
    )
    jf_str = (
        "[bold green]Jellyfin Connect[/bold green]"
        if wiring.jellyfin_connected and wiring.jellyfin_updates_library
        else "[dim]Jellyfin inactive[/dim]"
    )

    if not report.root_folders:
        rf_part = "[bold red]0 root folders[/bold red]"
    else:
        rf_items = []
        for rf in report.root_folders:
            free_part = f" ({format_bytes(rf.free_space_bytes)} free)" if rf.free_space_bytes > 0 else ""
            if rf.accessible:
                rf_items.append(f"[bold magenta]{rf.path}[/bold magenta]{free_part}")
            else:
                rf_items.append(f"[bold red]{rf.path} (INACCESSIBLE)[/bold red]")
        rf_part = ", ".join(rf_items)

    hardlinks_check = next((check for check in report.checks if check.name == "Hardlinks & Atomic Mount"), None)
    hardlinks_ok = hardlinks_check is not None and hardlinks_check.passed
    hl_part = (
        "[bold green]hardlinks on[/bold green]"
        if hardlinks_ok
        else "[bold yellow]hardlinks OFF[/bold yellow]"
    )
    queue_branch = (
        f"📥 Queue: [bold yellow]{queue.total_records} active "
        f"({queue.warning_or_error_count} warning/error)[/bold yellow]"
        if queue.warning_or_error_count > 0
        else f"📥 Queue: [bold cyan]{queue.total_records}[/bold cyan] active"
    )

    branches: list[str] = [
        (
            f"📺 Series: [bold cyan]{cat.monitored_series:,}[/bold cyan]/"
            f"[bold cyan]{cat.total_series:,}[/bold cyan] monitored • "
            f"[bold cyan]{cat.episode_files:,}[/bold cyan] episodes ([bold cyan]{size_str}[/bold cyan])"
        ),
        f"🔗 Wiring: {client_str} [dim]•[/dim] {idx_str} [dim]•[/dim] {jf_str}",
        format_arr_naming_id_branch(wiring.naming_id_tokens),
        f"💾 Root: {rf_part} [dim]•[/dim] {hl_part}",
        queue_branch,
    ]
    branches.extend(f"[bold red]✖ Health [error]: {msg}[/bold red]" for msg in report.health_errors)
    branches.extend(f"[bold yellow]⚠ Health [warning]: {msg}[/bold yellow]" for msg in report.health_warnings)

    summary = (
        f"{cat.monitored_series}/{cat.total_series} series ({cat.episode_files} episodes, {size_str}) • "
        f"{len(wiring.enabled_download_clients)} client, {len(wiring.enabled_indexers)} indexer(s) • "
        f"{queue.total_records} queued"
    )
    return branches, summary


async def check_sonarr(ctx: StatusContext) -> ServiceResult:
    """Standard service tree check for Sonarr."""
    t0 = time.perf_counter()
    try:
        res = await authenticate_and_fetch_arr(ctx, "sonarr", "SonarrAuth", SONARR_ENDPOINTS)
        elapsed = (time.perf_counter() - t0) * 1000

        if not res.auth_ok or not res.api_key:
            msg = res.auth_error or "Missing apiKey"
            return await build_arr_unhealthy_result(
                ctx, SONARR_IDENTITY, elapsed, [f"[bold red]✖ {msg}[/bold red]"], (msg, msg)
            )

        if res.api_errors:
            return await build_arr_unhealthy_result(
                ctx,
                SONARR_IDENTITY,
                elapsed,
                [f"[bold red]✖ {err}[/bold red]" for err in res.api_errors[:3]],
                (f"API query failed: {res.api_errors[0]}", "; ".join(res.api_errors)),
            )

        version = res.version or (None if ctx.no_docker else await ctx.get_container_version(ContainerName.SONARR))
        raw = SonarrRawData(username=ctx.username, no_docker=True, auth_ok=True, api_key=res.api_key, version=version)
        _populate_raw_from_payloads(raw, res.payloads)
        report = evaluate_sonarr_report(raw, connection=ctx.connection)

        branches, summary = _format_sonarr_branches(report)
        return ServiceResult(
            service_id="sonarr",
            name="Sonarr",
            container=ContainerName.SONARR,
            status=_classify_sonarr_status(report),
            latency_ms=elapsed,
            summary=summary,
            version=version,
            branches=branches,
            raw_data=report.raw_data,
        )
    except Exception as exc:
        elapsed = (time.perf_counter() - t0) * 1000
        return await build_arr_unhealthy_result(
            ctx,
            SONARR_IDENTITY,
            elapsed,
            [f"[bold red]✖ Error: {exc}[/bold red]"],
            (f"Error: {exc}", str(exc)),
        )

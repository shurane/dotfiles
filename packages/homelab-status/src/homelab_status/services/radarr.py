"""Movie-oriented Radarr health and wiring checks."""

from __future__ import annotations

import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from homelab_status.common import (
    format_bytes,
    format_connection_badge,
    render_command_header,
)
from homelab_status.models import ContainerName, HealthStatus, ServiceResult, StatusContext
from homelab_status.services._arr_common import (
    ArrCheckItem,
    ArrContainerSnapshot,
    authenticate_and_fetch_arr,
    collect_naming_formats,
    display_naming_id_token,
    eval_auth_status,
    eval_container_lifecycle,
    eval_health_alert_status,
    extract_health_alerts,
    extract_naming_id_tokens,
    format_arr_naming_id_branch,
    render_arr_checks_table,
    render_arr_verdict,
)

if TYPE_CHECKING:
    from rich.console import Console

    from homelab_status.models import TargetConnection

RADARR_ENDPOINTS = {
    "systemstatus": "/api/v3/system/status",
    "health": "/api/v3/health",
    "rootfolder": "/api/v3/rootfolder",
    "movie": "/api/v3/movie",
    "queue": "/api/v3/queue?page=1&pageSize=100",
    "downloadclient": "/api/v3/downloadclient",
    "indexer": "/api/v3/indexer",
    "notification": "/api/v3/notification",
    "mediamanagement": "/api/v3/config/mediamanagement",
    "naming": "/api/v3/config/naming",
}
MOVIE_ROOT = "/mnt/mango/media/movies"


def render_radarr_deep_report(result: ServiceResult, connection: TargetConnection | None, console: Console) -> None:
    """Render Radarr's detailed checks using the same table pattern as Sonarr."""
    if connection:
        render_command_header(
            "🎞 Radarr Movie Automation Deep Health Inspector",
            connection,
            console,
            border_style="magenta",
        )
    checks = result.raw_data.get("checks", [])
    check_items = [ArrCheckItem(**item) for item in checks]
    render_arr_checks_table("🎞 Radarr Service, Storage & Wiring Status", check_items, console)
    checks_by_name = {item.name: item for item in check_items}
    root_details = checks_by_name.get("Root Folders")
    hardlinks = checks_by_name.get("Hardlinks & Atomic Mount")
    catalog = checks_by_name.get("Movie Catalog")
    jellyfin = checks_by_name.get("Jellyfin Connect")
    render_arr_verdict(
        console,
        service_label="Radarr",
        connection=connection,
        all_passed=bool(result.raw_data.get("all_passed", False)),
        checks=check_items,
        catalog_label="Movie Catalog",
        catalog_details=catalog.details if catalog else result.summary,
        root_folders=(root_details.details.removeprefix("Accessible: ") if root_details else "unknown"),
        hardlinks_enabled=hardlinks is not None and hardlinks.passed,
        download_clients=result.raw_data.get("enabled_download_clients", []),
        indexers=result.raw_data.get("enabled_indexers", []),
        jellyfin_enabled=jellyfin is not None and jellyfin.passed,
        queue_total=int(result.raw_data.get("queue_total", 0)),
        queue_warnings=int(result.raw_data.get("queue_warnings", 0)),
    )


def _field(item: dict[str, Any], name: str) -> Any:
    if name in item:
        return item[name]
    return next((f.get("value") for f in item.get("fields", []) if isinstance(f, dict) and f.get("name") == name), None)


async def check_radarr(ctx: StatusContext) -> ServiceResult:
    started = time.perf_counter()
    branches: list[str] = []
    different_filesystems = False
    container_snapshot = ArrContainerSnapshot()
    if not ctx.no_docker:
        container = await ctx.get_container(ContainerName.RADARR, full=True)
        if container is None or getattr(container, "status", "unknown") != "running":
            state = "not found" if container is None else getattr(container, "status", "unknown")
            return ServiceResult(
                service_id="radarr",
                name="Radarr",
                container=ContainerName.RADARR,
                status=HealthStatus.UNHEALTHY,
                latency_ms=(time.perf_counter() - started) * 1000,
                summary=f"Radarr container {state}",
                branches=[f"[bold red]✖ Container {state}[/bold red]"],
            )
        container_snapshot = ArrContainerSnapshot(
            found=True,
            status=getattr(container, "status", "unknown"),
            health=getattr(container, "health", "none") or "none",
            restart_count=getattr(container, "restart_count", 0),
        )
        config = (getattr(container, "attrs", {}) or {}).get("Config", {})
        env = config.get("Env", []) if isinstance(config, dict) else []
        runtime_env = dict(item.split("=", 1) for item in env if isinstance(item, str) and "=" in item)
        puid, pgid = runtime_env.get("PUID"), runtime_env.get("PGID")
        if not (puid and pgid and puid.isdigit() and pgid.isdigit()):
            return ServiceResult(
                service_id="radarr",
                name="Radarr",
                container=ContainerName.RADARR,
                status=HealthStatus.UNHEALTHY,
                latency_ms=(time.perf_counter() - started) * 1000,
                summary="Cannot determine Radarr runtime PUID/PGID from container configuration",
                branches=["[bold red]✖ Runtime UID/GID unavailable for movie-root write probe[/bold red]"],
            )
        runtime_user = f"{puid}:{pgid}"
        branches.append("[green]✔ Container running[/green]")
    else:
        branches.append("[dim]Docker inspection skipped (--no-docker)[/dim]")

    try:
        result = await authenticate_and_fetch_arr(ctx, "radarr", "RadarrAuth", RADARR_ENDPOINTS)
        if not result.auth_ok or not result.api_key:
            raise ValueError(result.auth_error or "Radarr authentication/API key failed")
        if result.api_errors:
            raise ValueError("Required API request failed: " + "; ".join(result.api_errors))
        status_payload = result.payloads.get("systemstatus")
        if (
            not isinstance(status_payload, dict)
            or status_payload.get("appName") != "Radarr"
            or not str(status_payload.get("version") or "").strip()
        ):
            raise ValueError(
                "Radarr identity check failed: /api/v3/system/status must identify Radarr and include a version"
            )
        version = str(status_payload["version"])
        health_errors, health_warnings = extract_health_alerts(result.payloads["health"])
        if health_errors:
            raise ValueError("Radarr health errors: " + "; ".join(health_errors[:2]))
        if health_warnings:
            branches.append("[yellow]⚠ Radarr health warnings: " + "; ".join(health_warnings[:2]) + "[/yellow]")

        movies = result.payloads["movie"]
        files = sum(int((m.get("statistics") or {}).get("movieFileCount", 0) or 0) for m in movies)
        size = sum(int((m.get("statistics") or {}).get("sizeOnDisk", 0) or 0) for m in movies)
        monitored = sum(m.get("monitored") is True for m in movies)
        branches.append(
            f"🎞 Movies: {len(movies)} total, {monitored} monitored, {files} files, {size / 1024**3:.2f} GiB"
        )

        roots = result.payloads["rootfolder"]
        root = next((r for r in roots if r.get("path") == MOVIE_ROOT), None)
        if root is None or root.get("accessible") is not True:
            raise ValueError(f"Expected movie root {MOVIE_ROOT} is missing or inaccessible")
        branches.append(f"[green]✔ Movie root accessible: {MOVIE_ROOT}[/green]")
        if not ctx.no_docker:
            code, output = await ctx.exec_container(
                ContainerName.RADARR,
                [
                    "sh",
                    "-c",
                    (
                        "test -d /mnt/mango/media/movies && test -w /mnt/mango/media/movies "
                        "&& stat -c '%d' /mnt/mango/torrents /mnt/mango/media/movies"
                    ),
                ],
                user=runtime_user,
            )
            devs = [line.strip() for line in output.splitlines() if line.strip()]
            if code != 0 or len(devs) < 2:
                raise ValueError(f"Movie root is not writable by Radarr runtime UID/GID {runtime_user}")
            branches.append(f"[green]✔ Movie root writable as {runtime_user}[/green]")
            different_filesystems = devs[0] != devs[1]
            branches.append(
                "[yellow]⚠ Media and torrent paths are on different filesystems[/yellow]"
                if different_filesystems
                else "[green]✔ Media and torrent paths share filesystem[/green]"
            )

        q = result.payloads["queue"]
        records = q.get("records") if isinstance(q.get("records"), list) else []
        total = int(q.get("totalRecords", len(records)) or 0)
        warnings = [
            r for r in records if r.get("status") in {"warning", "error"} or r.get("trackedDownloadStatus") == "warning"
        ]
        branches.append(
            f"Queue: {len(records)}/{total} checked (one page, max 100); {len(warnings)} warning/error items"
        )
        if total > 100:
            branches.append("[yellow]⚠ Queue warning scan is partial (more than 100 items)[/yellow]")

        clients = [x for x in result.payloads["downloadclient"] if x.get("enable") is True]
        indexers = [x for x in result.payloads["indexer"] if x.get("enableRss", x.get("enable", False))]
        qb = next((x for x in clients if "qbittorrent" in str(x.get("implementation", "")).lower()), None)
        qb_ok = qb is not None and _field(qb, "movieCategory") == "radarr"
        notifications = [
            n
            for n in result.payloads["notification"]
            if n.get("implementation") == "MediaBrowser" and n.get("enable", True) is not False
        ]
        jellyfin = next(
            (n for n in notifications if n.get("onDownload") is True and _field(n, "updateLibrary") is True), None
        )
        mm = result.payloads["mediamanagement"]
        naming = result.payloads["naming"]
        has_tmdb = "{TmdbId}" in str(naming.get("movieFolderFormat", "")) and "{TmdbId}" in str(
            naming.get("standardMovieFormat", "")
        )
        naming_formats = collect_naming_formats(
            naming,
            {"movieFolderFormat": "Movie folder", "standardMovieFormat": "Movie file"},
        )
        id_tokens_by_format = extract_naming_id_tokens(naming_formats)
        id_tokens = sorted({token for values in id_tokens_by_format.values() for token in values}, key=str.casefold)
        id_token_names = ", ".join(display_naming_id_token(token) for token in id_tokens) or "none configured"
        branches.append(
            "[green]✔ qBittorrent movieCategory=radarr[/green]"
            if qb_ok
            else "[red]✖ qBittorrent movieCategory=radarr missing[/red]"
        )
        branches.append(
            "[green]✔ Jellyfin Connect updates on download[/green]"
            if jellyfin
            else "[red]✖ Jellyfin MediaBrowser onDownload/updateLibrary missing[/red]"
        )
        branches.append(
            f"[green]✔ {len(clients)} enabled download client(s), {len(indexers)} enabled RSS indexer(s)[/green]"
        )
        branches.append(
            "[green]✔ Hardlinks enabled[/green]"
            if mm.get("copyUsingHardlinks") is True
            else "[yellow]⚠ Hardlinks disabled[/yellow]"
        )
        branches.append(
            "[green]✔ TMDb ID included in both movie naming formats[/green]"
            if naming.get("renameMovies") is True and has_tmdb
            else "[yellow]⚠ Movie rename/TMDb naming is not fully configured[/yellow]"
        )
        broken = (
            not qb_ok
            or not jellyfin
            or not clients
            or not indexers
            or mm.get("copyUsingHardlinks") is not True
            or naming.get("renameMovies") is not True
            or not has_tmdb
        )
        partial = bool(health_warnings) or bool(warnings) or total > 100 or different_filesystems
        status = HealthStatus.DEGRADED if broken or partial else HealthStatus.HEALTHY
        client_names = [str(x.get("name") or x.get("implementation") or "Unknown") for x in clients]
        indexer_names = [str(x.get("name") or "Unknown") for x in indexers]
        wiring_parts = [", ".join(client_names) if client_names else "no enabled download clients"]
        wiring_parts.append(f"{len(indexers)} indexer(s)")
        wiring_parts.append("Jellyfin Connect" if jellyfin else "Jellyfin Connect missing")
        root_summary = f"{MOVIE_ROOT} ({format_bytes(int(root.get('freeSpace', 0) or 0))} free)"
        client_display = (
            f"[bold green]{', '.join(client_names)}[/bold green]"
            if client_names
            else "[bold yellow]0 download clients[/bold yellow]"
        )
        indexer_display = (
            f"[bold cyan]{len(indexers)} indexer(s)[/bold cyan]"
            if indexers
            else "[bold yellow]0 indexers[/bold yellow]"
        )
        jellyfin_display = "[bold green]Jellyfin Connect[/bold green]" if jellyfin else "[dim]Jellyfin inactive[/dim]"
        root_display = (
            f"[bold magenta]{MOVIE_ROOT}[/bold magenta] ({format_bytes(int(root.get('freeSpace', 0) or 0))} free)"
        )
        hardlink_display = (
            "[bold green]hardlinks on[/bold green]"
            if mm.get("copyUsingHardlinks") is True and not different_filesystems
            else "[bold yellow]hardlinks OFF[/bold yellow]"
        )
        queue_display = (
            f"📥 Queue: [bold yellow]{len(records)} active ({len(warnings)} warning/error)[/bold yellow]"
            if warnings
            else f"📥 Queue: [bold cyan]{len(records)}[/bold cyan] active"
        )
        summary_branches = [
            (
                f"🎞 Movies: [bold cyan]{len(movies):,}[/bold cyan] total, "
                f"[bold cyan]{monitored:,}[/bold cyan] monitored • [bold cyan]{files:,}[/bold cyan] files "
                f"([bold cyan]{format_bytes(size)}[/bold cyan])"
            ),
            f"🔗 Wiring: {client_display} [dim]•[/dim] {indexer_display} [dim]•[/dim] {jellyfin_display}",
            format_arr_naming_id_branch(id_tokens_by_format),
            f"💾 Root: {root_display} [dim]•[/dim] {hardlink_display}",
            queue_display,
        ]
        lifecycle_ok, lifecycle_warning, lifecycle_details = eval_container_lifecycle(
            container_snapshot, ContainerName.RADARR, no_docker=ctx.no_docker
        )
        auth_ok, auth_details = eval_auth_status(
            result.auth_ok, result.auth_error, result.api_key, result.api_errors, ctx.username
        )
        health_ok, health_warning, health_details = eval_health_alert_status(
            health_errors, health_warnings, "/api/v3/health"
        )
        checks = [
            ArrCheckItem("Inspection Route", True, f"Connected via {format_connection_badge(ctx.connection)[0]}"),
            ArrCheckItem("Container Lifecycle", lifecycle_ok, lifecycle_details, warning=lifecycle_warning),
            ArrCheckItem("WebUI Auth & API Key", auth_ok, auth_details),
            ArrCheckItem("Radarr Health Alerts", health_ok, health_details, warning=health_warning),
            ArrCheckItem("Root Folders", True, f"Accessible: {root_summary}"),
            ArrCheckItem(
                "Hardlinks & Atomic Mount",
                mm.get("copyUsingHardlinks") is True and not different_filesystems,
                "copyUsingHardlinks enabled • root writable as runtime UID:GID "
                + ("check skipped (--no-docker)" if ctx.no_docker else runtime_user)
                + (" • same-filesystem probe skipped (--no-docker)" if ctx.no_docker else " • same filesystem")
                if mm.get("copyUsingHardlinks") is True and not different_filesystems
                else "Hardlinks are disabled or media and torrent paths are on different filesystems",
                warning=mm.get("copyUsingHardlinks") is not True,
            ),
            ArrCheckItem(
                "Movie Naming Format",
                naming.get("renameMovies") is True and has_tmdb,
                "; ".join(f"{name}: {value or 'default'}" for name, value in naming_formats.items()),
                warning=naming.get("renameMovies") is not True or not has_tmdb,
            ),
            ArrCheckItem(
                "Naming ID Tokens",
                True,
                f"Detected: {id_token_names} • "
                + "; ".join(
                    f"{name}: {', '.join(display_naming_id_token(token) for token in tokens) or 'none'}"
                    for name, tokens in id_tokens_by_format.items()
                ),
            ),
            ArrCheckItem(
                "Download Clients",
                bool(clients) and qb_ok,
                f"{len(clients)} enabled: {', '.join(client_names) or 'none'} • "
                + ("qBittorrent movieCategory=radarr" if qb_ok else "qBittorrent movieCategory=radarr missing"),
                warning=not clients,
            ),
            ArrCheckItem(
                "Synced Indexers",
                bool(indexers),
                f"{len(indexers)} enabled: {', '.join(indexer_names) or 'none'}",
                warning=not indexers,
            ),
            ArrCheckItem(
                "Jellyfin Connect",
                bool(jellyfin),
                "MediaBrowser notification enabled with onDownload and updateLibrary=True"
                if jellyfin
                else "Jellyfin MediaBrowser notification missing or onDownload/updateLibrary disabled",
                warning=not jellyfin,
            ),
            ArrCheckItem(
                "Movie Catalog",
                True,
                f"{monitored:,}/{len(movies):,} monitored • {files:,} files ({format_bytes(size)})",
            ),
            ArrCheckItem(
                "Download Queue",
                not warnings,
                f"{total} active item(s) • {len(warnings)} warning/error(s)"
                + (" • scan partial (max 100 checked)" if total > 100 else ""),
                warning=bool(warnings) or total > 100,
            ),
        ]
        all_passed = all(check.passed for check in checks if not check.warning)
        diagnostics = [asdict(check) for check in checks]
        return ServiceResult(
            service_id="radarr",
            name="Radarr",
            container=ContainerName.RADARR,
            status=status,
            latency_ms=(time.perf_counter() - started) * 1000,
            summary=(
                f"{len(movies)} movies, {files} movie files, {len(clients)} download clients, "
                f"{len(indexers)} RSS indexers"
            ),
            version=version,
            branches=summary_branches,
            raw_data={
                "diagnostics": branches,
                "checks": diagnostics,
                "all_passed": all_passed,
                "naming_id_tokens": id_tokens_by_format,
                "enabled_download_clients": client_names,
                "enabled_indexers": indexer_names,
                "queue_total": total,
                "queue_warnings": len(warnings),
            },
        )
    except Exception as exc:
        msg = str(exc)
        return ServiceResult(
            service_id="radarr",
            name="Radarr",
            container=ContainerName.RADARR,
            status=HealthStatus.UNHEALTHY,
            latency_ms=(time.perf_counter() - started) * 1000,
            summary=msg,
            error=msg,
            branches=[f"[bold red]✖ {msg}[/bold red]"],
        )

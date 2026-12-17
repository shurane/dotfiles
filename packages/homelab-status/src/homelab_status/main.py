"""Homelab Deep Health & Content Inspector - CLI Entrypoint."""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any

import anyio
import typer
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text
from rich.tree import Tree
from whenever import SYSTEM_TZ, Instant, ZonedDateTime

from homelab_status.commands.byparr import byparr_command
from homelab_status.commands.jellyfin import jellyfin_command
from homelab_status.commands.prowlarr import prowlarr_command
from homelab_status.commands.qbittorrent import qbittorrent_command
from homelab_status.commands.radarr import radarr_command
from homelab_status.commands.samba import samba_command
from homelab_status.commands.sonarr import sonarr_command
from homelab_status.commands.vpn import vpn_command
from homelab_status.common import format_connection_badge
from homelab_status.config import format_size, render_sparkbar
from homelab_status.models import HealthStatus, ServiceResult, StatusContext
from homelab_status.services import CHECK_REGISTRY, CheckFn

# Silence noisy third-party loggers
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("docker").setLevel(logging.WARNING)

app = typer.Typer(
    help="Run deep health & content availability checks on homelab services.",
    add_completion=False,
)
console = Console()


async def _run_all_checks(
    ctx: StatusContext,
    checks: dict[str, CheckFn],
    show_progress: bool = True,
) -> list[ServiceResult]:
    """Execute all selected checks concurrently using an AnyIO task group."""
    check_items = list(checks.items())
    total_count = len(check_items)
    results: list[ServiceResult | None] = [None] * total_count
    completed_count = 0
    recent: deque[str] = deque(maxlen=3)
    t0 = time.perf_counter()

    def _render_ticker() -> Table:
        tbl = Table.grid(padding=(0, 1))
        elapsed = time.perf_counter() - t0
        spinner = Spinner("dots", style="magenta")
        hdr = Text.assemble(
            (" Checking services... ", "bold magenta"),
            (f"{completed_count}/{total_count}", "bold green"),
            (" completed ", "dim"),
            (f"({elapsed:.1f}s)", "dim"),
        )
        tbl.add_row(spinner, hdr)
        for item in recent:
            tbl.add_row("", Text.from_markup(f"  {item}"))
        return tbl

    async def _execute(idx: int, service_id: str, fn: CheckFn, live: Live | None) -> None:
        nonlocal completed_count
        try:
            res = await fn(ctx)
            results[idx] = res
        except Exception as exc:
            res = ServiceResult(
                service_id=service_id,
                name=service_id.capitalize(),
                container=f"homelab-{service_id}-1",
                status=HealthStatus.UNHEALTHY,
                latency_ms=0.0,
                summary=f"Unexpected check failure: {exc}",
                branches=[f"[bold red]✖ Unexpected check failure: {exc}[/bold red]"],
                error=str(exc),
            )
            results[idx] = res

        completed_count += 1
        if live is not None:
            if res.status == HealthStatus.HEALTHY:
                icon_prefix = ""
            elif res.status == HealthStatus.DEGRADED:
                icon_prefix = "🟡 "
            else:
                icon_prefix = "🔴 "

            if res.latency_ms < 100:
                lat_color = "green"
            elif res.latency_ms < 500:
                lat_color = "yellow"
            else:
                lat_color = "red"

            ver = f" [dim cyan]({res.version})[/dim cyan]" if res.version else ""
            line = (
                f"{icon_prefix}[bold white]{res.name}[/bold white]{ver} "
                f"[dim]•[/dim] [{lat_color}]{res.latency_ms:.0f}ms[/{lat_color}]"
            )
            recent.append(line)
            live.update(_render_ticker())

    async def _fetch_disk() -> None:
        with contextlib.suppress(Exception):
            await ctx.get_disk_usage()

    if show_progress:
        with Live(_render_ticker(), console=console, refresh_per_second=10, transient=True) as live:
            with contextlib.suppress(Exception):
                await ctx.get_all_containers()
            async with anyio.create_task_group() as tg:
                tg.start_soon(_fetch_disk)
                for idx, (service_id, fn) in enumerate(check_items):
                    tg.start_soon(_execute, idx, service_id, fn, live)
    else:
        with contextlib.suppress(Exception):
            await ctx.get_all_containers()
        async with anyio.create_task_group() as tg:
            tg.start_soon(_fetch_disk)
            for idx, (service_id, fn) in enumerate(check_items):
                tg.start_soon(_execute, idx, service_id, fn, None)

    return [r for r in results if r is not None]


def render_tree(
    results: list[ServiceResult],
    total_elapsed: float,
    disks: list[dict[str, Any]] | None = None,
) -> None:
    """Render check results as a hierarchical, deep-inspection Rich Tree."""
    all_healthy = all(r.is_healthy for r in results)
    passed_count = sum(1 for r in results if r.is_healthy)
    total_count = len(results)

    if all_healthy:
        status_tag = f"[bold green][{passed_count}/{total_count} healthy][/bold green]"
    else:
        status_tag = f"[bold yellow][{passed_count}/{total_count} healthy][/bold yellow]"

    console.print(f"[bold magenta]🔮 Homelab Services[/bold magenta] {status_tag} [dim]({total_elapsed:.2f}s)[/dim]")

    if disks:
        mango = next((d for d in disks if d.get("mount") == "/mnt/mango"), None)
        root_d = next((d for d in disks if d.get("mount") == "/"), None)
        parts = []
        if mango:
            used = format_size(mango["used_bytes"])
            total = format_size(mango["total_bytes"])
            free = format_size(mango["free_bytes"])
            pct = mango["use_percent"]
            spark = render_sparkbar(pct / 100.0, width=10)
            pct_color = "red" if pct >= 90 else ("yellow" if pct >= 70 else "green")
            parts.append(
                f"💾 [bold white]Storage (/mnt/mango):[/bold white] "
                f"[bold cyan]{used}[/bold cyan] / [bold cyan]{total}[/bold cyan] "
                f"{spark} [{pct_color}]{pct}%[/{pct_color}] [dim]•[/dim] "
                f"[bold green]{free} free[/bold green]"
            )
        if root_d:
            used = format_size(root_d["used_bytes"])
            total = format_size(root_d["total_bytes"])
            pct = root_d["use_percent"]
            spark = render_sparkbar(pct / 100.0, width=8)
            pct_color = "red" if pct >= 90 else ("yellow" if pct >= 70 else "green")
            if mango:
                parts.append(f"[dim]• System (/): {used} / {total} {spark} {pct}%[/dim]")
            else:
                free = format_size(root_d["free_bytes"])
                parts.append(
                    f"💾 [bold white]Storage (/):[/bold white] "
                    f"[bold cyan]{used}[/bold cyan] / [bold cyan]{total}[/bold cyan] "
                    f"{spark} [{pct_color}]{pct}%[/{pct_color}] [dim]•[/dim] "
                    f"[bold green]{free} free[/bold green]"
                )
        if parts:
            console.print(" ".join(parts))

    root = Tree("", hide_root=True, guide_style="dim")

    for r in results:
        if r.status == HealthStatus.HEALTHY:
            icon_prefix = ""
        elif r.status == HealthStatus.DEGRADED:
            icon_prefix = "🟡 "
        else:
            icon_prefix = "🔴 "

        if r.latency_ms < 100:
            lat_str = f"[green]{r.latency_ms:.0f}ms[/green]"
        elif r.latency_ms < 500:
            lat_str = f"[yellow]{r.latency_ms:.0f}ms[/yellow]"
        else:
            lat_str = f"[red]{r.latency_ms:.0f}ms[/red]"

        ver_str = f" [dim cyan]({r.version})[/dim cyan]" if r.version else ""
        node_header = (
            f"{icon_prefix}[bold white]{r.name}[/bold white] "
            f"[dim cyan]{r.container}[/dim cyan]{ver_str} [dim]•[/dim] {lat_str}"
        )
        branch_node = root.add(node_header)

        # Add child branches
        if r.branches:
            for b in r.branches:
                branch_node.add(b)
        else:
            branch_node.add(f"[dim]{r.summary}[/dim]")

    console.print(root)


@app.callback(invoke_without_command=True)
def main(
    ctx_typer: typer.Context,
    services: list[str] = typer.Option(
        None,
        "--service",
        help="Specific service(s) to check (e.g. --service jellyfin --service bookorbit)",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Output raw check results as formatted JSON",
    ),
    env_file: Path | None = typer.Option(
        None,
        "--env-file",
        "-e",
        help="Path to homelab .env file",
    ),
    docker_host: str | None = typer.Option(
        None,
        "--docker-host",
        help="Override Docker daemon URL (e.g. ssh://user@server.lan)",
    ),
    no_docker: bool = typer.Option(
        False,
        "--no-docker",
        help="Skip Docker inspection and execute network/HTTP checks only",
    ),
    lan_host: str | None = typer.Option(
        None,
        "--lan-host",
        "--host",
        "-H",
        help="Target host for connection (auto-resolves from HOMELAB_HOSTNAME, LAN, or Tailscale)",
    ),
    timeout: float = typer.Option(
        10.0,
        "--timeout",
        "-t",
        help="Per-service check timeout in seconds",
    ),
) -> None:
    """Run deep health & content availability checks across homelab services."""
    if ctx_typer.invoked_subcommand is not None:
        return

    ctx = StatusContext.build(
        lan_host=lan_host,
        env_file=env_file,
        docker_host=docker_host,
        no_docker=no_docker,
        timeout=timeout,
    )
    if ctx.config is None:
        raise RuntimeError("Configuration not initialized")
    if ctx.connection is None:
        raise RuntimeError("Target connection not initialized")
    config = ctx.config
    conn = ctx.connection

    # Determine which checks to run
    if services:
        selected_keys = [s.lower().strip() for s in services]
        invalid = [s for s in selected_keys if s not in CHECK_REGISTRY]
        if invalid:
            console.print(f"[bold red]Unknown service(s):[/bold red] {', '.join(invalid)}")
            console.print(f"Available services: {', '.join(CHECK_REGISTRY.keys())}")
            sys.exit(1)
        selected_checks = {k: fn for k, fn in CHECK_REGISTRY.items() if k in selected_keys}
    else:
        selected_checks = CHECK_REGISTRY

    # Terminal UI output mode: print header panel immediately before checks
    if not json_output:
        now_str = ZonedDateTime.now(SYSTEM_TZ).format("YYYY-MM-DD HH:mm:ss")
        header_text = Text()
        header_text.append("🔮 Homelab Deep Health & Content Inspector\n", style="bold magenta")

        route_badge, _, _ = format_connection_badge(conn)

        ip_info = f" ({conn.ip})" if conn.ip and conn.ip != "unknown" else ""
        header_text.append(f"Target: {conn.host}{ip_info}  •  Route: ", style="dim")
        header_text.append_text(Text.from_markup(route_badge))
        header_text.append(
            f"\nDomain: {config.base_domain}  •  Auth: {config.username}  •  Time: {now_str}",
            style="dim",
        )
        console.print(Panel(header_text, border_style="magenta", expand=False))

    show_progress = not json_output and console.is_terminal
    t_start = time.perf_counter()
    results = anyio.run(_run_all_checks, ctx, selected_checks, show_progress)
    total_elapsed = time.perf_counter() - t_start

    # Preserve consistent ordering matching CHECK_REGISTRY
    order = list(CHECK_REGISTRY.keys())
    results.sort(key=lambda r: order.index(r.service_id) if r.service_id in order else 999)

    # JSON output mode
    if json_output:
        out_dict = {
            "timestamp": Instant.now().format_iso(),
            "connection": asdict(conn),
            "target_host": conn.host,
            "base_domain": config.base_domain,
            "total_elapsed_seconds": round(total_elapsed, 3),
            "all_healthy": all(r.is_healthy for r in results),
            "disk_usage": ctx.disk_usage or [],
            "services": [asdict(r) for r in results],
        }
        print(json.dumps(out_dict, indent=2))
        sys.exit(0 if all(r.is_healthy for r in results) else 1)

    render_tree(results, total_elapsed, ctx.disk_usage)

    # Summary footer
    passed_count = sum(1 for r in results if r.is_healthy)
    total_count = len(results)
    all_passed = all(r.is_healthy for r in results)

    console.print()
    if all_passed:
        console.print(
            f"✔ [bold green]All {passed_count}/{total_count} services healthy[/bold green] "
            f"[dim]•[/dim] [bold white]Total time:[/bold white] [bold cyan]{total_elapsed:.2f}s[/bold cyan] "
            f"[dim](verified logins, content & containers)[/dim]\n"
        )
        sys.exit(0)
    else:
        failed_count = total_count - passed_count
        console.print(
            f"✖ [bold red]{failed_count}/{total_count} services unhealthy or degraded[/bold red] "
            f"[dim]•[/dim] [bold white]Total time:[/bold white] [bold yellow]{total_elapsed:.2f}s[/bold yellow]\n"
        )
        sys.exit(1)


app.command(
    "vpn",
    help="Deep inspection of ProtonVPN tunnel, Gluetun kill switch, port forwarding, and qBittorrent.",
)(vpn_command)

app.command(
    "jellyfin",
    help="Deep inspection of Jellyfin container, Intel QuickSync (QSV) transcode, memory cgroup, and sessions.",
)(jellyfin_command)

app.command(
    "qbittorrent",
    help="Deep inspection of qBittorrent container, VPN tunnel binding, port alignment, and torrent catalog.",
)(qbittorrent_command)

app.command(
    "samba",
    help="Deep inspection of Samba container, port 445 connectivity, authenticated SMB, drive mounts, and locks.",
)(samba_command)

app.command(
    "sonarr",
    help="Deep inspection of Sonarr container, hardlink filesystem, root folders, wiring, and TV catalog.",
)(sonarr_command)

app.command(
    "prowlarr",
    help="Deep inspection of Prowlarr container, indexers, backoff status, connected apps, and query stats.",
)(prowlarr_command)

app.command("radarr", help="Inspect Radarr movie library, storage, wiring, and naming.")(radarr_command)
app.command("byparr", help="Check Byparr container and direct /health endpoint.")(byparr_command)


if __name__ == "__main__":
    app()

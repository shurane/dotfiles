"""Byparr container and host-published health check."""

from __future__ import annotations

import time

import httpx

from homelab_status.models import ContainerName, HealthStatus, ServiceResult, StatusContext


async def check_byparr(ctx: StatusContext) -> ServiceResult:
    started = time.perf_counter()
    branches: list[str] = []
    if ctx.no_docker:
        branches.append("[dim]Docker inspection skipped (--no-docker)[/dim]")
    else:
        container = await ctx.get_container(ContainerName.BYPARR, full=True)
        if container is None:
            return ServiceResult(
                service_id="byparr",
                name="Byparr",
                container=ContainerName.BYPARR,
                status=HealthStatus.UNHEALTHY,
                latency_ms=(time.perf_counter() - started) * 1000,
                summary="Byparr container not found",
                branches=["[bold red]✖ Container not found[/bold red]"],
            )
        if getattr(container, "status", "unknown") != "running":
            return ServiceResult(
                service_id="byparr",
                name="Byparr",
                container=ContainerName.BYPARR,
                status=HealthStatus.UNHEALTHY,
                latency_ms=(time.perf_counter() - started) * 1000,
                summary=f"Byparr container is {getattr(container, 'status', 'unknown')}",
                branches=[f"[bold red]✖ Container state: {getattr(container, 'status', 'unknown')}[/bold red]"],
            )
        branches.append("[green]✔ Container running[/green]")

    host = ctx.connection.host if ctx.connection else getattr(getattr(ctx, "config", None), "hostname", "localhost")
    try:
        async with httpx.AsyncClient(timeout=ctx.http_timeout, follow_redirects=False) as client:
            response = await client.get(f"http://{host}:8191/health")
        data = response.json() if response.status_code == 200 else None
        valid = (
            isinstance(data, dict)
            and "byparr" in str(data.get("msg", "")).lower()
            and bool(str(data.get("version") or "").strip())
        )
        if not valid:
            summary = "Byparr health identity/version check failed"
            branches.append("[bold red]✖ /health did not identify Byparr with a version[/bold red]")
            status = HealthStatus.UNHEALTHY
            version = None
        else:
            version = str(data["version"])
            summary = f"Byparr health endpoint healthy (v{version.lstrip('v')})"
            branches.append(f"[green]✔ Direct HTTP /health identifies Byparr v{version}[/green]")
            status = HealthStatus.HEALTHY
    except (httpx.HTTPError, ValueError) as exc:
        summary = f"Byparr /health request failed: {exc}"
        branches.append(f"[bold red]✖ {summary}[/bold red]")
        status = HealthStatus.UNHEALTHY
        version = None
    return ServiceResult(
        service_id="byparr",
        name="Byparr",
        container=ContainerName.BYPARR,
        status=status,
        latency_ms=(time.perf_counter() - started) * 1000,
        summary=summary,
        version=version,
        branches=branches,
    )

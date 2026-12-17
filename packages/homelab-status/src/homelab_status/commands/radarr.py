"""Standalone deep inspection command for Radarr movie automation."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

import anyio
import typer
from rich.console import Console
from whenever import Instant

from homelab_status.models import StatusContext
from homelab_status.services.radarr import check_radarr, render_radarr_deep_report

console = Console()


def radarr_command(
    json_output: bool = typer.Option(False, "--json", "-j", help="Output raw check results as formatted JSON"),
    env_file: Path | None = typer.Option(None, "--env-file", "-e", help="Path to homelab .env file"),
    docker_host: str | None = typer.Option(None, "--docker-host", help="Override Docker daemon URL"),
    no_docker: bool = typer.Option(False, "--no-docker", help="Skip Docker inspection and execute HTTP checks only"),
    lan_host: str | None = typer.Option(None, "--lan-host", "--host", "-H", help="Target host for Radarr connection"),
    timeout: float = typer.Option(10.0, "--timeout", "-t", help="Check timeout in seconds"),
) -> None:
    """Deep inspection of Radarr container, movie library, storage, naming, and wiring."""
    ctx = StatusContext.build(
        lan_host=lan_host,
        env_file=env_file,
        docker_host=docker_host,
        no_docker=no_docker,
        timeout=timeout,
    )
    result = anyio.run(check_radarr, ctx)
    all_passed = bool(result.raw_data.get("all_passed", False))
    if json_output:
        print(
            json.dumps(
                {
                    "timestamp": Instant.now().format_iso(),
                    "connection": asdict(ctx.connection) if ctx.connection else None,
                    "all_passed": all_passed,
                    **asdict(result),
                },
                indent=2,
            )
        )
        sys.exit(0 if all_passed else 1)
    render_radarr_deep_report(result, ctx.connection, console)
    sys.exit(0 if all_passed else 1)

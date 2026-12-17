"""Shared CLI execution and JSON output for simple service checks."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

import anyio
from rich.console import Console
from whenever import Instant

from homelab_status.models import ServiceResult, StatusContext


def run_service_command(
    check: Callable[[StatusContext], Any],
    *,
    json_output: bool,
    env_file: Path | None,
    docker_host: str | None,
    no_docker: bool,
    lan_host: str | None,
    timeout: float,
    details_key: str | None = None,
) -> None:
    ctx = StatusContext.build(
        lan_host=lan_host,
        env_file=env_file,
        docker_host=docker_host,
        no_docker=no_docker,
        timeout=timeout,
    )
    result: ServiceResult = anyio.run(check, ctx)
    if json_output:
        print(json.dumps({"timestamp": Instant.now().format_iso(), **asdict(result)}, indent=2))
        sys.exit(0 if result.is_healthy else 1)
    console = Console()
    console.print(f"[bold]{result.name}[/bold] [{result.status.value}] {result.summary}")
    for branch in result.branches:
        console.print(f"  {branch}")
    if details_key:
        details = result.raw_data.get(details_key, [])
        if isinstance(details, list):
            console.print("[bold]Detailed checks[/bold]")
            for detail in details:
                console.print(f"  {detail}")
    sys.exit(0 if result.is_healthy else 1)

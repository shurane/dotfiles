"""Radarr status command."""

from pathlib import Path

import typer

from homelab_status.commands._service_command import run_service_command
from homelab_status.services.radarr import check_radarr


def radarr_command(
    json_output: bool = typer.Option(False, "--json", "-j"),
    env_file: Path | None = typer.Option(None, "--env-file", "-e"),
    docker_host: str | None = typer.Option(None, "--docker-host"),
    no_docker: bool = typer.Option(False, "--no-docker"),
    lan_host: str | None = typer.Option(None, "--lan-host", "--host", "-H"),
    timeout: float = typer.Option(10.0, "--timeout", "-t"),
) -> None:
    """Inspect Radarr identity, movie library, storage, and integrations."""
    run_service_command(
        check_radarr,
        json_output=json_output,
        env_file=env_file,
        docker_host=docker_host,
        no_docker=no_docker,
        lan_host=lan_host,
        timeout=timeout,
        details_key="diagnostics",
    )

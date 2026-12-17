"""Data models and context for homelab status inspection."""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
from homelab_core.docker import exec_container as core_exec_container
from homelab_core.models import HomelabConfig
from homelab_core.network import TargetConnection
from homelab_core.services import ContainerName

from homelab_status.config import get_docker_client, load_env, resolve_target_connection

if TYPE_CHECKING:
    from collections.abc import Mapping

    import docker
    from docker.models.containers import Container

__all__ = [
    "ContainerName",
    "HealthStatus",
    "HomelabConfig",
    "ServiceResult",
    "StatusContext",
    "TargetConnection",
]


class HealthStatus(StrEnum):
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    UNHEALTHY = "UNHEALTHY"


@dataclass
class ServiceResult:
    service_id: str
    name: str
    container: str
    status: HealthStatus
    latency_ms: float
    summary: str
    version: str | None = None
    branches: list[str] = field(default_factory=list)
    raw_data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    @property
    def is_healthy(self) -> bool:
        return self.status == HealthStatus.HEALTHY


@dataclass
class StatusContext:
    username: str
    password: str
    base_domain: str
    lan_host: str
    docker_client: docker.DockerClient | None
    http_timeout: float = 10.0
    no_docker: bool = False
    connection: TargetConnection | None = None
    config: HomelabConfig | None = None
    env: Mapping[Any, Any] = field(default_factory=dict)
    _disk_usage: list[dict[str, Any]] | None = field(default=None, init=False)
    _containers_cache: dict[str, Container] | None = field(default=None, init=False)
    _version_cache: dict[str, str] | None = field(default=None, init=False)

    @classmethod
    def build(
        cls,
        *,
        lan_host: str | None = None,
        env_file: Path | None = None,
        docker_host: str | None = None,
        no_docker: bool = False,
        timeout: float = 10.0,
    ) -> StatusContext:
        """Construct a fully resolved StatusContext using target connection, env, and docker client."""
        conn = resolve_target_connection(lan_host)
        config = load_env(env_file, conn.host)
        docker_client = get_docker_client(docker_host, conn.host, no_docker)

        return cls(
            config=config,
            username=config.username,
            password=config.password,
            base_domain=config.base_domain,
            lan_host=conn.host,
            docker_client=docker_client,
            http_timeout=timeout,
            no_docker=no_docker,
            connection=conn,
        )

    def _get_version_cache(self) -> dict[str, str]:
        if self._version_cache is not None:
            return self._version_cache
        cache_file = Path.home() / ".cache" / "homelab" / "image_versions.json"
        if cache_file.exists():
            try:
                self._version_cache = json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                self._version_cache = {}
        else:
            self._version_cache = {}
        return self._version_cache

    def _save_version_cache(self, image_id: str, version: str) -> None:
        cache = self._get_version_cache()
        cache[image_id] = version
        cache_file = Path.home() / ".cache" / "homelab" / "image_versions.json"
        temp_path: Path | None = None
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=cache_file.parent,
                prefix=f".{cache_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                json.dump(cache, temp_file, indent=2)
                temp_file.write("\n")
            temp_path.replace(cache_file)
        except OSError:
            pass
        finally:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    temp_path.unlink()

    @property
    def disk_usage(self) -> list[dict[str, Any]] | None:
        return self._disk_usage

    def base_url(self, subdomain: str | None = None) -> str:
        if subdomain:
            return f"https://{subdomain}.{self.base_domain}"
        return f"https://{self.base_domain}"

    def handle_missing_container(
        self,
        service_id: str,
        name: str,
        container: str,
        latency_ms: float,
    ) -> ServiceResult:
        """Return standardized ServiceResult when target container is not found or Docker is unreachable."""
        if self.no_docker:
            return ServiceResult(
                service_id=service_id,
                name=name,
                container=container,
                status=HealthStatus.HEALTHY,
                latency_ms=latency_ms,
                summary="Container running (Docker inspection skipped via --no-docker)",
                branches=["[dim]Docker inspection skipped (--no-docker)[/dim]"],
            )
        return ServiceResult(
            service_id=service_id,
            name=name,
            container=container,
            status=HealthStatus.UNHEALTHY,
            latency_ms=latency_ms,
            summary="Container not found or Docker unreachable",
            branches=["[bold red]✖ Container not found or Docker unreachable[/bold red]"],
        )

    async def get_all_containers(self) -> dict[str, Container]:
        """Fetch all running containers in one single Docker API call and cache them."""
        if self._containers_cache is not None:
            return self._containers_cache

        if not self.docker_client:
            self._containers_cache = {}
            return self._containers_cache

        client = self.docker_client

        def _fetch() -> dict[str, Container]:
            try:
                conts = client.containers.list(sparse=True)
                result: dict[str, Container] = {}
                for c in conts:
                    names = c.attrs.get("Names") or []
                    if names and "Name" not in c.attrs:
                        c.attrs["Name"] = names[0]
                    if "Config" not in c.attrs:
                        c.attrs["Config"] = {"Labels": c.attrs.get("Labels", {})}
                    c_name = names[0].lstrip("/") if names else (c.name or "")
                    if c_name:
                        result[c_name] = c
                return result
            except Exception:
                return {}

        self._containers_cache = await anyio.to_thread.run_sync(_fetch)
        return self._containers_cache

    async def get_container(self, name: str, full: bool = False) -> Container | None:
        """Fetch container by name, checking pre-fetched cache first."""
        clean_name = name.lstrip("/")
        conts = await self.get_all_containers()
        if clean_name in conts:
            c = conts[clean_name]
            config = (c.attrs or {}).get("Config") or {}
            if full and "Env" not in config:
                await anyio.to_thread.run_sync(c.reload)
            return c

        if not self.docker_client:
            return None

        client = self.docker_client

        def _get() -> Container | None:
            try:
                return client.containers.get(clean_name)
            except Exception:
                return None

        return await anyio.to_thread.run_sync(_get)

    async def exec_container(
        self, container_name: str, cmd: str | list[str], *, user: str | int | None = None
    ) -> tuple[int, str]:
        """Execute command in container."""
        if not self.docker_client:
            return (-1, "Docker client not available")

        c = await self.get_container(container_name)
        if not c:
            return (-1, f"Container {container_name} not found")

        def _sync_exec() -> tuple[int, str]:
            try:
                return core_exec_container(c, cmd, check=False, user=user)
            except Exception as exc:
                return (-1, str(exc))

        return await anyio.to_thread.run_sync(_sync_exec)

    async def get_container_logs(self, container_name: str, tail: int | str = 25, *, since: int | None = None) -> str:
        """Fetch recent container logs."""
        if not self.docker_client:
            return ""

        c = await self.get_container(container_name)
        if not c:
            return ""

        def _get_logs() -> str:
            try:
                kwargs = {"tail": tail}
                if since is not None:
                    kwargs["since"] = since
                raw = c.logs(**kwargs)
                return raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            except Exception:
                return ""

        return await anyio.to_thread.run_sync(_get_logs)

    async def get_container_version(self, container_name: str) -> str | None:
        """Extract software version from container labels, environment variables, or exec."""
        if not self.docker_client:
            return None

        cont = await self.get_container(container_name)
        if not cont:
            return None

        attrs = cont.attrs or {}
        img_id = str(attrs.get("Image", ""))
        vcache = self._get_version_cache()
        if img_id and img_id in vcache:
            return vcache[img_id]

        labels = cont.labels or {}
        for k in ("org.opencontainers.image.version", "version", "image.version"):
            if (v := labels.get(k)) and v != "nightly":
                m = re.match(r"^(\d+\.\d+(\.\d+)?)", v)
                ver = f"v{m.group(1)}" if m else (v if v.startswith("v") else f"v{v}")
                if img_id:
                    self._save_version_cache(img_id, ver)
                return ver

        config = attrs.get("Config") or {}
        if "Env" not in config:
            with contextlib.suppress(Exception):
                await anyio.to_thread.run_sync(cont.reload)
                attrs = cont.attrs or {}
                config = attrs.get("Config") or {}
        raw_env = config.get("Env") or []
        env = dict(e.split("=", 1) for e in raw_env if isinstance(e, str) and "=" in e)
        for k in ("APP_VERSION", "PG_VERSION", "CADDY_VERSION", "VERSION"):
            if v := env.get(k):
                m = re.match(r"^(\d+\.\d+(\.\d+)?)", v)
                ver = f"v{m.group(1)}" if m else (v if v.startswith("v") else f"v{v}")
                if img_id:
                    self._save_version_cache(img_id, ver)
                return ver

        name = cont.name or container_name
        if "samba" in name:
            code, out = await self.exec_container(container_name, "smbd -V")
            if code == 0:
                m = re.search(r"(\d+\.\d+(\.\d+)?)", out)
                if m:
                    ver = f"v{m.group(1)}"
                    if img_id:
                        self._save_version_cache(img_id, ver)
                    return ver
        elif "glance" in name:
            code, out = await self.exec_container(container_name, "/app/glance --version")
            if code == 0:
                m = re.search(r"v?(\d+\.\d+(\.\d+)?)", out)
                if m:
                    ver = f"v{m.group(1)}"
                    if img_id:
                        self._save_version_cache(img_id, ver)
                    return ver

        return None

    async def get_disk_usage(self) -> list[dict[str, Any]]:
        """Fetch disk usage for storage partitions (e.g. /mnt/mango and /)."""
        if self._disk_usage is not None:
            return self._disk_usage

        disks: list[dict[str, Any]] = []

        # 1. If running locally on target host:
        if self.connection and self.connection.is_local:

            def _local_stat() -> list[dict[str, Any]]:
                found = []
                targets = ["/mnt/mango", "/"] if Path("/mnt/mango").exists() else ["/"]
                for path in targets:
                    with contextlib.suppress(OSError):
                        st = os.statvfs(path)
                        total = st.f_blocks * st.f_frsize
                        free = st.f_bavail * st.f_frsize
                        used = total - (st.f_bfree * st.f_frsize)
                        total_avail = used + free
                        pct = round(used / total_avail * 100) if total_avail else 0
                        found.append(
                            {
                                "mount": path,
                                "total_bytes": total,
                                "used_bytes": used,
                                "free_bytes": free,
                                "use_percent": pct,
                            }
                        )
                return found

            disks = await anyio.to_thread.run_sync(_local_stat)
            self._disk_usage = disks
            return disks

        # 2. If running remotely with docker client:
        if self.docker_client and not self.no_docker:
            code, out = await self.exec_container(ContainerName.QBITTORRENT, "df -k /mnt/mango/torrents /")
            if code != 0:
                code, out = await self.exec_container(ContainerName.SAMBA, "df -k /shares/mango /")

            if code == 0:
                for line in out.strip().splitlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 6:
                        m = parts[5]
                        if "mango" in m or "downloads" in m:
                            mount_name = "/mnt/mango"
                        elif m == "/":
                            mount_name = "/"
                        else:
                            continue

                        if any(d["mount"] == mount_name for d in disks):
                            continue

                        with contextlib.suppress(ValueError, IndexError):
                            total = int(parts[1]) * 1024
                            used = int(parts[2]) * 1024
                            free = int(parts[3]) * 1024
                            pct = int(parts[4].rstrip("%"))
                            disks.append(
                                {
                                    "mount": mount_name,
                                    "total_bytes": total,
                                    "used_bytes": used,
                                    "free_bytes": free,
                                    "use_percent": pct,
                                }
                            )

        self._disk_usage = disks
        return disks

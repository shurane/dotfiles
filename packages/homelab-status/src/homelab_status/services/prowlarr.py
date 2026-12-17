"""Prowlarr indexer proxy, app sync, backoff status, and query telemetry health check."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import anyio
import httpx
from rich.panel import Panel
from rich.table import Table

from homelab_status.common import format_connection_badge, format_route_line, render_command_header
from homelab_status.models import ContainerName, HealthStatus, ServiceResult, StatusContext, TargetConnection
from homelab_status.services._arr_common import (
    ArrContainerSnapshot,
    ArrServiceIdentity,
    authenticate_and_fetch_arr,
    build_arr_unhealthy_result,
    eval_auth_status,
    eval_container_lifecycle,
    eval_health_alert_status,
    extract_health_alerts,
    fetch_arr_container_snapshot,
    format_arr_version,
)

if TYPE_CHECKING:
    from rich.console import Console

_format_arr_version = format_arr_version
PROWLARR_IDENTITY = ArrServiceIdentity(service_id="prowlarr", name="Prowlarr", container=ContainerName.PROWLARR)

PROWLARR_ENDPOINTS: dict[str, str] = {
    "health": "/api/v1/health",
    "indexer": "/api/v1/indexer",
    "indexerstatus": "/api/v1/indexerstatus",
    "applications": "/api/v1/applications",
    "indexerstats": "/api/v1/indexerstats",
    "indexerproxy": "/api/v1/indexerProxy",
    "tag": "/api/v1/tag",
}


@dataclass(slots=True)
class ProwlarrCheckItem:
    name: str
    passed: bool
    details: str
    warning: bool = False


@dataclass(slots=True)
class ProwlarrIndexerSummary:
    total: int = 0
    enabled: int = 0
    enabled_names: list[str] = field(default_factory=list)
    failing_count: int = 0
    failing_details: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ProwlarrAppInfo:
    name: str
    sync_level: str = "unknown"


@dataclass(slots=True)
class ProwlarrStatsSummary:
    queries: int = 0
    grabs: int = 0
    failed_queries: int = 0


@dataclass(slots=True)
class ProwlarrRawData:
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
    indexers: list[dict[str, Any]] = field(default_factory=list)
    indexer_statuses: list[dict[str, Any]] = field(default_factory=list)
    applications: list[dict[str, Any]] = field(default_factory=list)
    indexer_stats: dict[str, Any] = field(default_factory=dict)
    proxies: list[dict[str, Any]] = field(default_factory=list)
    tags: list[dict[str, Any]] = field(default_factory=list)
    byparr_state: str = "unknown"
    byparr_fallback: str = "skipped"
    byparr_eligible: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ProwlarrDeepReport:
    connection: TargetConnection | None = None
    version: str | None = None
    all_passed: bool = True
    checks: list[ProwlarrCheckItem] = field(default_factory=list)
    indexers: ProwlarrIndexerSummary = field(default_factory=ProwlarrIndexerSummary)
    applications: list[ProwlarrAppInfo] = field(default_factory=list)
    stats: ProwlarrStatsSummary = field(default_factory=ProwlarrStatsSummary)
    health_errors: list[str] = field(default_factory=list)
    health_warnings: list[str] = field(default_factory=list)
    raw_data: dict[str, Any] = field(default_factory=dict)


def _is_failing_indexer_status(item: dict[str, Any]) -> bool:
    """Return True if an /api/v1/indexerstatus entry indicates active backoff or failure."""
    if "disabledTill" in item or "mostRecentFailure" in item:
        return bool(item.get("disabledTill") or item.get("mostRecentFailure"))
    return bool(item)


def _summarize_indexers(
    indexers: list[dict[str, Any]],
    indexer_statuses: list[dict[str, Any]],
) -> ProwlarrIndexerSummary:
    """Summarize enabled indexers and backed-off/failing indexer statuses."""
    id_to_name = {
        idx.get("id"): str(idx.get("name") or idx.get("definitionName") or f"id:{idx.get('id')}")
        for idx in indexers
        if isinstance(idx, dict) and idx.get("id") is not None
    }
    enabled_names = [
        str(idx.get("name") or idx.get("definitionName") or "Unknown")
        for idx in indexers
        if isinstance(idx, dict) and idx.get("enable") is True
    ]

    failing_details: list[str] = []
    for st in indexer_statuses:
        if not isinstance(st, dict) or not _is_failing_indexer_status(st):
            continue
        idx_id = st.get("indexerId")
        idx_name = id_to_name.get(idx_id, f"indexer #{idx_id}" if idx_id is not None else "unknown indexer")
        reason = st.get("disabledTill") or st.get("mostRecentFailure") or "backoff active"
        failing_details.append(f"{idx_name} ({reason})")

    return ProwlarrIndexerSummary(
        total=len(indexers),
        enabled=len(enabled_names),
        enabled_names=enabled_names,
        failing_count=len(failing_details),
        failing_details=failing_details,
    )


def _summarize_stats(stats_data: dict[str, Any]) -> ProwlarrStatsSummary:
    """Aggregate query, grab, and failure counts across all Prowlarr indexers."""
    indexer_stats = stats_data.get("indexers") or []
    queries = 0
    grabs = 0
    failed = 0
    for item in indexer_stats:
        if not isinstance(item, dict):
            continue
        queries += int(item.get("numberOfQueries", 0) or 0)
        grabs += int(item.get("numberOfGrabs", 0) or 0)
        failed += int(item.get("numberOfFailedQueries", 0) or 0)
    return ProwlarrStatsSummary(queries=queries, grabs=grabs, failed_queries=failed)


def _populate_raw_from_payloads(raw: ProwlarrRawData, payloads: dict[str, Any]) -> None:
    """Store fetched JSON payloads on ProwlarrRawData."""
    raw.health_items = list(payloads.get("health") or [])
    raw.indexers = list(payloads.get("indexer") or [])
    raw.indexer_statuses = list(payloads.get("indexerstatus") or [])
    raw.applications = list(payloads.get("applications") or [])
    raw.indexer_stats = dict(payloads.get("indexerstats") or {})
    raw.proxies = list(payloads.get("indexerproxy") or [])
    raw.tags = list(payloads.get("tag") or [])


def _proxy_host(proxy: dict[str, Any]) -> str:
    fields = proxy.get("fields") or []
    for item in fields:
        if isinstance(item, dict) and item.get("name") in {"host", "url"}:
            return str(item.get("value") or "").rstrip("/")
    return str(proxy.get("host") or "").rstrip("/")


def _expected_byparr_url(ctx: StatusContext) -> str:
    hostname = getattr(ctx.config, "hostname", None) if ctx.config else None
    if not hostname:
        return ""
    return f"http://{hostname}:8191"


def _validate_byparr_resource(ctx: StatusContext, raw: ProwlarrRawData) -> tuple[dict[str, Any] | None, str]:
    matches = [p for p in raw.proxies if p.get("name") == "Byparr" and p.get("implementation") == "FlareSolverr"]
    if len(matches) != 1:
        return None, f"expected exactly one Byparr FlareSolverr proxy; found {len(matches)}"
    proxy = matches[0]
    if not proxy.get("id") or not proxy.get("configContract") or not isinstance(proxy.get("fields"), list):
        return None, "Byparr proxy resource is incomplete (ID, contract, and fields are required)"
    expected = _expected_byparr_url(ctx)
    actual = _proxy_host(proxy)
    try:
        a, e = urlsplit(actual), urlsplit(expected)
        valid = (
            bool(expected)
            and a.scheme == "http"
            and a.hostname == e.hostname
            and a.port == 8191
            and not a.username
            and not a.password
            and a.path in {"", "/"}
            and not a.query
            and not a.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        return None, "Byparr proxy host does not match the trusted configured host and port"
    tag_names = {item.get("id"): item.get("label") or item.get("name") for item in raw.tags if isinstance(item, dict)}
    proxy_tag_ids = set(proxy.get("tags") or [])
    if any(tag_id not in tag_names for tag_id in proxy_tag_ids):
        return None, "Byparr proxy contains unknown tag IDs"
    eligible = [
        str(idx.get("name") or "Unknown")
        for idx in raw.indexers
        if idx.get("enable") is True and bool(set(idx.get("tags") or []) & proxy_tag_ids)
    ]
    raw.byparr_eligible = eligible
    if not proxy_tag_ids or not eligible:
        return proxy, "Byparr proxy has no enabled indexers sharing its tags"
    return proxy, ""


async def _run_byparr_proxy_test(ctx: StatusContext, raw: ProwlarrRawData) -> None:
    """Run one native Prowlarr proxy test, then bounded health fallback on failure."""
    proxy, problem = _validate_byparr_resource(ctx, raw)
    if proxy is None:
        raw.byparr_state = "failed: " + problem
        return
    if problem:
        raw.byparr_state = "failed: " + problem
    deadline = time.monotonic() + min(ctx.http_timeout, 70.0)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raw.byparr_state = "inconclusive: deadline exhausted"
        return
    try:
        async with httpx.AsyncClient(
            base_url=ctx.base_url("prowlarr"), timeout=remaining, follow_redirects=False
        ) as client:
            response = await client.post("/api/v1/indexerproxy/test", json=proxy, headers={"X-Api-Key": raw.api_key})
        body = response.text.strip()
        if response.status_code == 200 and body in {"", "{}"}:
            raw.byparr_state = "passed"
            return
        raw.byparr_state = f"failed: HTTP {response.status_code} or unexpected response"
    except httpx.TimeoutException:
        raw.byparr_state = "inconclusive: deadline exhausted"
        return
    except httpx.HTTPError:
        raw.byparr_state = "failed: native Prowlarr proxy request failed"

    if raw.byparr_state.startswith("inconclusive") or ctx.no_docker:
        raw.byparr_fallback = (
            "skipped (deadline exhausted)" if raw.byparr_state.startswith("inconclusive") else "skipped (--no-docker)"
        )
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raw.byparr_fallback = "skipped (deadline exhausted)"
        return
    url = _expected_byparr_url(ctx) + "/health"
    try:
        with anyio.fail_after(remaining):
            code, output = await ctx.exec_container(
                ContainerName.PROWLARR,
                [
                    "curl",
                    "--silent",
                    "--show-error",
                    "--max-redirs",
                    "0",
                    "--max-time",
                    f"{remaining:.2f}",
                    "--write-out",
                    "\\n%{http_code}",
                    url,
                ],
            )
    except TimeoutError:
        raw.byparr_fallback = "undetermined (fallback exceeded shared deadline)"
        return
    if code in {-1, 126, 127} or "docker client not available" in output.lower() or "not found" in output.lower():
        raw.byparr_fallback = "undetermined (Docker or curl unavailable)"
        return
    if code != 0:
        raw.byparr_fallback = (
            "undetermined (curl failed or timed out)"
            if code == 28
            else "Byparr unreachable from Prowlarr (curl connection failure)"
        )
        return
    try:
        body, _, status_code = output.rpartition("\n")
        payload = json.loads(body)
        if (
            status_code.strip() == "200"
            and isinstance(payload, dict)
            and "byparr" in str(payload.get("msg", "")).lower()
            and str(payload.get("version") or "").strip()
        ):
            raw.byparr_fallback = "Byparr /health reachable from Prowlarr"
        else:
            raw.byparr_fallback = "wrong service identity from Prowlarr container"
    except ValueError, TypeError:
        raw.byparr_fallback = "undetermined (malformed /health response)"


async def _gather_prowlarr_raw_data(ctx: StatusContext) -> ProwlarrRawData:
    """Collect Docker container state and Prowlarr REST API telemetry."""
    raw = ProwlarrRawData(username=ctx.username, no_docker=ctx.no_docker)

    async def _fetch_docker() -> None:
        snap = await fetch_arr_container_snapshot(ctx, ContainerName.PROWLARR)
        raw.container_found = snap.found
        raw.container_status = snap.status
        raw.container_health = snap.health
        raw.restart_count = snap.restart_count

    async def _fetch_api() -> None:
        try:
            res = await authenticate_and_fetch_arr(ctx, "prowlarr", "ProwlarrAuth", PROWLARR_ENDPOINTS)
            raw.auth_ok = res.auth_ok
            raw.auth_error = res.auth_error
            raw.api_key = res.api_key
            raw.version = res.version
            raw.api_errors = res.api_errors
            _populate_raw_from_payloads(raw, res.payloads)
            if raw.auth_ok and not raw.api_errors:
                await _run_byparr_proxy_test(ctx, raw)
        except Exception as exc:
            raw.auth_ok = False
            raw.auth_error = str(exc)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_fetch_docker)
        tg.start_soon(_fetch_api)

    if not raw.version and not ctx.no_docker:
        raw.version = await ctx.get_container_version(ContainerName.PROWLARR)

    return raw


def _build_prowlarr_checks(report: ProwlarrDeepReport) -> list[ProwlarrCheckItem]:
    idx = report.indexers
    apps = report.applications
    st = report.stats
    return [
        ProwlarrCheckItem(
            name="Configured Indexers",
            passed=idx.enabled > 0,
            warning=idx.enabled == 0,
            details=(
                f"{idx.enabled}/{idx.total} enabled: {', '.join(idx.enabled_names)}"
                if idx.enabled > 0
                else f"0/{idx.total} enabled indexers configured"
            ),
        ),
        ProwlarrCheckItem(
            name="Indexer Status & Backoff",
            passed=idx.failing_count == 0,
            warning=idx.failing_count > 0,
            details=(
                f"{idx.failing_count} failing/backed-off indexer(s): {'; '.join(idx.failing_details[:2])}"
                if idx.failing_count > 0
                else "All indexers active with 0 active backoffs or failures"
            ),
        ),
        ProwlarrCheckItem(
            name="Connected Applications",
            passed=bool(apps),
            warning=not apps,
            details=(
                f"{len(apps)} app(s) synced: {', '.join(f'{a.name} ({a.sync_level})' for a in apps)}"
                if apps
                else "0 applications configured (Sonarr sync missing)"
            ),
        ),
        ProwlarrCheckItem(
            name="Indexer Query Stats",
            passed=True,
            details=f"{st.queries:,} queries • {st.grabs:,} grabs • {st.failed_queries:,} failed queries",
        ),
    ]


def _build_prowlarr_raw_data_dict(report: ProwlarrDeepReport) -> dict[str, Any]:
    idx = report.indexers
    st = report.stats
    return {
        "indexers": {
            "total": idx.total,
            "enabled": idx.enabled,
            "enabled_names": idx.enabled_names,
            "failing_count": idx.failing_count,
            "failing_details": idx.failing_details,
        },
        "applications": [{"name": a.name, "sync_level": a.sync_level} for a in report.applications],
        "stats": {"queries": st.queries, "grabs": st.grabs, "failed_queries": st.failed_queries},
        "health_errors": report.health_errors,
        "health_warnings": report.health_warnings,
    }


def evaluate_prowlarr_report(
    raw: ProwlarrRawData,
    connection: TargetConnection | None = None,
) -> ProwlarrDeepReport:
    """Evaluate raw Prowlarr telemetry into a structured deep inspection report."""
    report = ProwlarrDeepReport(connection=connection, version=raw.version)
    report.indexers = _summarize_indexers(raw.indexers, raw.indexer_statuses)
    report.applications = [
        ProwlarrAppInfo(
            name=str(app.get("name") or app.get("implementation") or "Unknown"),
            sync_level=str(app.get("syncLevel") or "unknown"),
        )
        for app in raw.applications
        if isinstance(app, dict)
    ]
    report.stats = _summarize_stats(raw.indexer_stats)
    report.health_errors, report.health_warnings = extract_health_alerts(raw.health_items)
    byparr_data = {
        "proxy_test": raw.byparr_state,
        "fallback": raw.byparr_fallback,
        "eligible_indexers": raw.byparr_eligible,
    }

    badge, endpoint, _ = format_connection_badge(connection)
    snap = ArrContainerSnapshot(
        found=raw.container_found,
        status=raw.container_status,
        health=raw.container_health,
        restart_count=raw.restart_count,
    )
    lc_ok, lc_warn, lc_details = eval_container_lifecycle(snap, ContainerName.PROWLARR, no_docker=raw.no_docker)
    auth_ok, auth_details = eval_auth_status(raw.auth_ok, raw.auth_error, raw.api_key, raw.api_errors, raw.username)
    h_ok, h_warn, h_details = eval_health_alert_status(report.health_errors, report.health_warnings, "/api/v1/health")

    report.checks.extend(
        [
            ProwlarrCheckItem(
                name="Inspection Route",
                passed=True,
                details=f"Connected via {badge} [dim]({endpoint})[/dim]",
            ),
            ProwlarrCheckItem(name="Container Lifecycle", passed=lc_ok, warning=lc_warn, details=lc_details),
            ProwlarrCheckItem(name="WebUI Auth & API Key", passed=auth_ok, details=auth_details),
            ProwlarrCheckItem(name="Prowlarr Health Alerts", passed=h_ok, warning=h_warn, details=h_details),
            *_build_prowlarr_checks(report),
            ProwlarrCheckItem(
                name="Byparr Proxy & Native Test",
                passed=raw.byparr_state == "passed" and bool(raw.byparr_eligible),
                warning=False,
                details=(
                    f"{raw.byparr_state}; tag-eligible indexers: {', '.join(raw.byparr_eligible) or 'none'}; "
                    f"fallback: {raw.byparr_fallback}. Native test uses Servarr ping; it does not query a tracker."
                ),
            ),
        ]
    )

    report.all_passed = all(c.passed for c in report.checks if not c.warning)
    report.raw_data = _build_prowlarr_raw_data_dict(report)
    report.raw_data["byparr"] = byparr_data
    return report


async def run_prowlarr_deep_check(ctx: StatusContext) -> ProwlarrDeepReport:
    """Execute the full Prowlarr deep verification suite with concurrent I/O."""
    raw = await _gather_prowlarr_raw_data(ctx)
    return evaluate_prowlarr_report(raw, connection=ctx.connection)


def render_prowlarr_deep_report(report: ProwlarrDeepReport, console: Console) -> None:
    """Render structured Prowlarr inspection results with Rich panels and table."""
    if report.connection:
        render_command_header(
            "🔎 Prowlarr Indexer Proxy Deep Health Inspector",
            report.connection,
            console,
            border_style="magenta",
        )

    table = Table(title="🔎 Prowlarr Indexers, Sync & Telemetry Status", show_header=True, header_style="bold magenta")
    table.add_column("Check", style="bold", width=30)
    table.add_column("Status", width=10, justify="center")
    table.add_column("Details", style="dim")

    for check in report.checks:
        if check.passed:
            badge = "[bold green]PASS ✔[/bold green]"
        elif check.warning:
            badge = "[bold yellow]WARN ⚠[/bold yellow]"
        else:
            badge = "[bold red]FAIL ✖[/bold red]"
        table.add_row(check.name, badge, check.details)

    console.print()
    console.print(table)
    console.print()

    route_line = format_route_line(report.connection)
    idx = report.indexers
    st = report.stats

    if report.all_passed:
        idx_names = ", ".join(idx.enabled_names) or "none"
        apps_str = ", ".join(f"{a.name} ({a.sync_level})" for a in report.applications) or "none"
        verdict = Panel(
            "[bold green]✔ ALL PROWLARR INDEXER & APPLICATION SYNC CHECKS PASSED[/bold green]\n\n"
            f"{route_line}"
            f"• [bold]Indexers:[/bold] [bold cyan]{idx.enabled}[/bold cyan]/[bold cyan]{idx.total}[/bold cyan] "
            f"enabled [dim]({idx_names})[/dim] • [bold cyan]{idx.failing_count}[/bold cyan] backed-off\n"
            f"• [bold]Connected Apps:[/bold] [bold cyan]{apps_str}[/bold cyan]\n"
            f"• [bold]Query Telemetry:[/bold] [bold cyan]{st.queries:,}[/bold cyan] queries • "
            f"[bold cyan]{st.grabs:,}[/bold cyan] grabs • [bold cyan]{st.failed_queries:,}[/bold cyan] failed",
            title="[bold green]Status: HEALTHY & SYNCED[/bold green]",
            border_style="green",
        )
    else:
        failed = sum(1 for c in report.checks if not c.passed and not c.warning)
        verdict = Panel(
            f"[bold red]✖ {failed} CRITICAL CHECK(S) FAILED[/bold red]\n\n"
            f"{route_line}"
            "Review the table above for container status, authentication failures, or health errors.",
            title="[bold red]Status: DEGRADED / UNHEALTHY[/bold red]",
            border_style="red",
        )

    console.print(verdict)
    console.print()


def _classify_prowlarr_status(report: ProwlarrDeepReport) -> HealthStatus:
    lifecycle = next((c for c in report.checks if c.name == "Container Lifecycle"), None)
    auth = next((c for c in report.checks if c.name == "WebUI Auth & API Key"), None)
    if (
        report.health_errors
        or (lifecycle is not None and not lifecycle.passed and not lifecycle.warning)
        or (auth is not None and not auth.passed)
    ):
        return HealthStatus.UNHEALTHY
    idx = report.indexers
    is_degraded = (
        idx.enabled == 0
        or not report.applications
        or idx.failing_count > 0
        or bool(report.health_warnings)
        or report.raw_data.get("byparr", {}).get("proxy_test") != "passed"
        or not report.raw_data.get("byparr", {}).get("eligible_indexers")
        or "unreachable" in str(report.raw_data.get("byparr", {}).get("fallback", ""))
        or "wrong service identity" in str(report.raw_data.get("byparr", {}).get("fallback", ""))
    )
    return HealthStatus.DEGRADED if is_degraded else HealthStatus.HEALTHY


def _format_prowlarr_branches(report: ProwlarrDeepReport) -> tuple[list[str], str]:
    idx = report.indexers
    apps = report.applications
    stats = report.stats

    styled_names = ", ".join(f"[bold yellow]{n}[/bold yellow]" for n in idx.enabled_names) or "none"
    apps_desc = (
        ", ".join(f"[bold green]{a.name}[/bold green] [dim]({a.sync_level})[/dim]" for a in apps)
        if apps
        else "[bold yellow]0 apps configured[/bold yellow]"
    )
    byparr = report.raw_data.get("byparr", {})
    proxy_state = str(byparr.get("proxy_test", "unknown"))
    proxy_badge = (
        "[bold green]PASSED[/bold green]" if proxy_state == "passed" else f"[bold red]{proxy_state}[/bold red]"
    )
    fallback = str(byparr.get("fallback", "fallback not run"))
    if proxy_state == "passed" and fallback == "skipped":
        fallback = "fallback not needed"

    branches: list[str] = [
        (
            f"🔎 Indexers: [bold cyan]{idx.enabled}[/bold cyan]/[bold cyan]{idx.total}[/bold cyan] "
            f"enabled ({styled_names})"
        ),
        (
            f"🛡 [bold cyan]Byparr[/bold cyan] proxy test: {proxy_badge} • eligible: "
            + ", ".join(byparr.get("eligible_indexers", []))
            + f" • {fallback}"
        ),
        f"🔗 Apps: {apps_desc}",
        (
            f"📊 Stats: [bold cyan]{stats.queries:,}[/bold cyan] queries • "
            f"[bold cyan]{stats.grabs:,}[/bold cyan] grabs • "
            f"[bold cyan]{stats.failed_queries:,}[/bold cyan] failed"
        ),
    ]
    if idx.failing_count > 0:
        branches.append(
            f"[bold yellow]⚠ Backoff: {idx.failing_count} failing indexer(s) "
            f"({'; '.join(idx.failing_details[:2])})[/bold yellow]"
        )
    branches.extend(f"[bold red]✖ Health [error]: {msg}[/bold red]" for msg in report.health_errors)
    branches.extend(f"[bold yellow]⚠ Health [warning]: {msg}[/bold yellow]" for msg in report.health_warnings)

    summary = (
        f"{idx.enabled}/{idx.total} indexers enabled • "
        f"{len(apps)} app(s) • "
        f"{stats.queries} queries, {stats.grabs} grabs"
    )
    return branches, summary


async def check_prowlarr(ctx: StatusContext) -> ServiceResult:
    """Standard service tree check for Prowlarr."""
    t0 = time.perf_counter()
    try:
        raw = await _gather_prowlarr_raw_data(ctx)
        elapsed = (time.perf_counter() - t0) * 1000
        version = raw.version or (None if ctx.no_docker else await ctx.get_container_version(ContainerName.PROWLARR))
        raw.version = version
        report = evaluate_prowlarr_report(raw, connection=ctx.connection)

        branches, summary = _format_prowlarr_branches(report)
        auth_check = next((c for c in report.checks if c.name == "WebUI Auth & API Key"), None)
        error = None
        if auth_check is not None and not auth_check.passed:
            summary = auth_check.details
            error = auth_check.details
        return ServiceResult(
            service_id="prowlarr",
            name="Prowlarr",
            container=ContainerName.PROWLARR,
            status=_classify_prowlarr_status(report),
            latency_ms=elapsed,
            summary=summary,
            version=version,
            branches=branches,
            raw_data=report.raw_data,
            error=error,
        )
    except Exception as exc:
        elapsed = (time.perf_counter() - t0) * 1000
        return await build_arr_unhealthy_result(
            ctx,
            PROWLARR_IDENTITY,
            elapsed,
            [f"[bold red]✖ Error: {exc}[/bold red]"],
            (f"Error: {exc}", str(exc)),
        )

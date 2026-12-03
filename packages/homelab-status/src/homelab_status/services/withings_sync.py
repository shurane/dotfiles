"""Withings Health Sync scheduler and execution health check."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from whenever import Instant, hours

from homelab_status.models import ContainerName, HealthStatus, ServiceResult, StatusContext

FRESHNESS = hours(30)
STARTUP_GRACE = hours(30)
STUCK_AFTER = hours(1)
WEEK = hours(168)
LOG_EVENT = re.compile(
    r'time="(?P<time>[^"]+)".*?msg="(?P<message>[^"]+)"'
    r'(?:.*?job\.schedule="(?P<schedule>[^"]+)")?'
)
METRICS_EVENT = re.compile(
    r"HOMELAB_WITHINGS_METRICS (?:run_id=(?P<run_id>\S+) outcome=(?P<outcome>\S+) )?"
    r"fetched_groups=(?P<fetched>\d+|unknown) "
    r"prepared_events=(?P<prepared>\d+|unknown) "
    r"delivered_garmin_events=(?P<garmin>\d+|unknown) "
    r"delivered_trainerroad_events=(?P<trainerroad>\d+|unknown)"
)


@dataclass(frozen=True)
class WithingsLogSummary:
    last_status: str | None
    last_sync: Instant | None
    last_success: Instant | None
    last_start: Instant | None
    schedule: str
    starts_7d: int
    successes_7d: int
    failures_7d: int
    reason: str
    fetched_groups_last_run: int | None
    prepared_events_last_run: int | None
    delivered_garmin_last_run: int | None
    delivered_trainerroad_last_run: int | None


def _parse_time(value: str | None) -> Instant | None:
    if not value:
        return None
    try:
        parsed = Instant.parse_iso(value)
    except ValueError:
        return None
    return parsed


def summarize_withings_logs(logs: str, now: Instant, started_at: Instant | None) -> WithingsLogSummary:
    cutoff = now - WEEK
    events: list[tuple[Instant, str, str]] = []
    for match in LOG_EVENT.finditer(logs):
        timestamp = _parse_time(match.group("time"))
        if timestamp is None:
            continue
        message = match.group("message")
        kind = "starting" if message == "starting" else message.removeprefix("job ")
        schedule = match.group("schedule") or "/home/withings-sync/cronjob"
        events.append((timestamp, kind, schedule))
    events.sort(key=lambda event: event[0])
    window = [event for event in events if cutoff <= event[0] <= now]
    starts = [event for event in window if event[1] == "starting"]
    successes = [event for event in window if event[1] == "succeeded"]
    failures = [event for event in window if event[1] == "failed"]
    metric_matches = list(METRICS_EVENT.finditer(logs))
    latest_metrics = metric_matches[-1] if metric_matches else None

    def metric_count(field: str) -> int | None:
        if latest_metrics is None or latest_metrics.group(field) == "unknown":
            return None
        return int(latest_metrics.group(field))

    terminals = [event for event in events if event[1] in {"succeeded", "failed"}]
    successful_events = [event for event in events if event[1] == "succeeded"]
    last_terminal = terminals[-1] if terminals else None
    last_success = successful_events[-1] if successful_events else None
    last_start = starts[-1] if starts else None
    schedule = last_terminal[2] if last_terminal else (events[-1][2] if events else "/home/withings-sync/cronjob")

    if last_start and (last_terminal is None or last_start[0] > last_terminal[0]) and now - last_start[0] > STUCK_AFTER:
        reason = "job has been running for over one hour"
    elif last_terminal is None:
        if started_at and now - started_at < STARTUP_GRACE:
            reason = "waiting for first scheduled run"
        else:
            reason = "no completed run recorded"
    elif last_terminal[1] == "failed":
        reason = "last scheduled run failed"
    elif now - last_terminal[0] > FRESHNESS:
        reason = "last success is stale"
    else:
        reason = "recent successful run"

    return WithingsLogSummary(
        last_status=last_terminal[1] if last_terminal else None,
        last_sync=last_terminal[0] if last_terminal else None,
        last_success=last_success[0] if last_success else None,
        last_start=last_start[0] if last_start else None,
        schedule=schedule,
        starts_7d=len(starts),
        successes_7d=len(successes),
        failures_7d=len(failures),
        reason=reason,
        fetched_groups_last_run=metric_count("fetched"),
        prepared_events_last_run=metric_count("prepared"),
        delivered_garmin_last_run=metric_count("garmin"),
        delivered_trainerroad_last_run=metric_count("trainerroad"),
    )


def _container_started_at(attrs: dict) -> Instant | None:
    state = attrs.get("State")
    return _parse_time(state.get("StartedAt")) if isinstance(state, dict) else None


async def check_withings_sync(ctx: StatusContext) -> ServiceResult:
    service_id = "withings-sync"
    name = "Withings Health Sync"
    container = ContainerName.WITHINGS_SYNC
    t0 = time.perf_counter()

    c = await ctx.get_container(container, full=True)
    if not c:
        elapsed = (time.perf_counter() - t0) * 1000
        return ctx.handle_missing_container(service_id, name, container, elapsed)

    try:
        attrs = c.attrs or {}
        state_obj = attrs.get("State")
        if isinstance(state_obj, dict):
            status_val = c.status or str(state_obj.get("Status", "running"))
            health = state_obj.get("Health") or {}
            health_val = health.get("Status", "none")
        else:
            status_val = c.status or str(attrs.get("State", "running"))
            raw_stat = str(attrs.get("Status", "")).lower()
            health_val = "healthy" if "healthy" in raw_stat else ("unhealthy" if "unhealthy" in raw_stat else "none")
        has_proc = (health_val == "healthy") or (health_val == "none" and status_val == "running")
        if not has_proc or status_val != "running":
            elapsed = (time.perf_counter() - t0) * 1000
            return ServiceResult(
                service_id=service_id,
                name=name,
                container=container,
                status=HealthStatus.UNHEALTHY,
                latency_ms=elapsed,
                summary=f"Scheduler process inactive (status={status_val}, health={health_val})",
                branches=[f"[bold red]✖ Scheduler process inactive ({status_val}, {health_val})[/bold red]"],
            )

        logs = await ctx.get_container_logs(container, tail="all", since=int(time.time()) - 604800)
        now = Instant.now()
        report = summarize_withings_logs(logs, now, _container_started_at(attrs))
        age_seconds = (now - report.last_sync).total("seconds") if report.last_sync else None
        status = (
            HealthStatus.HEALTHY
            if report.reason in {"recent successful run", "waiting for first scheduled run"}
            else HealthStatus.DEGRADED
        )
        last_sync = report.last_sync.format("YYYY-MM-DD HH:mm '[UTC]'") if report.last_sync else "Unknown"
        summary = f"Supercronic active • last sync: {last_sync} ({report.last_status or 'none'}) • {report.reason}"
        branches = [f"⏱️ Scheduler: [bold green]Supercronic active[/bold green] [dim]({health_val})[/dim]"]
        if report.last_sync:
            style = "bold green" if status == HealthStatus.HEALTHY else "bold yellow"
            branches.append(
                f"🔄 Last Sync: [{style}]{last_sync}[/{style}] "
                f"[dim]({report.last_status} • schedule: [bold cyan]{report.schedule}[/bold cyan])[/dim]"
            )
        else:
            branches.append(f"🔄 Cronjob: [dim]{report.schedule}[/dim]")
        branches.append(
            f"📊 Last 7 days: {report.starts_7d} runs started, "
            f"{report.successes_7d} succeeded, {report.failures_7d} failed"
        )
        if report.prepared_events_last_run is not None:
            branches.append(
                f"📦 Last run: {report.fetched_groups_last_run} groups fetched, "
                f"{report.prepared_events_last_run} events prepared, "
                f"Garmin {report.delivered_garmin_last_run}, "
                f"TrainerRoad {report.delivered_trainerroad_last_run}"
            )
        elapsed = (time.perf_counter() - t0) * 1000
        version = await ctx.get_container_version(container)
        return ServiceResult(
            service_id=service_id,
            name=name,
            container=container,
            status=status,
            latency_ms=elapsed,
            summary=summary,
            version=version,
            branches=branches,
            raw_data={
                "status": status_val,
                "health": health_val,
                "last_sync": last_sync,
                "last_success_at": report.last_success.format_iso()
                if report.last_success
                else None,
                "last_job_status": report.last_status,
                "last_job_age_seconds": age_seconds,
                "health_reason": report.reason,
                "starts_7d": report.starts_7d,
                "successes_7d": report.successes_7d,
                "failures_7d": report.failures_7d,
                "fetched_measurement_groups_last_run": report.fetched_groups_last_run,
                "prepared_events_last_run": report.prepared_events_last_run,
                "delivered_garmin_events_last_run": report.delivered_garmin_last_run,
                "delivered_trainerroad_events_last_run": report.delivered_trainerroad_last_run,
            },
        )
    except Exception as exc:
        elapsed = (time.perf_counter() - t0) * 1000
        return ServiceResult(
            service_id=service_id,
            name=name,
            container=container,
            status=HealthStatus.UNHEALTHY,
            latency_ms=elapsed,
            summary=f"Error: {exc}",
            branches=[f"[bold red]✖ Error: {exc}[/bold red]"],
            error=str(exc),
        )

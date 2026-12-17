from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
from homelab_status.models import HealthStatus
from homelab_status.services.withings_sync import check_withings_sync, summarize_withings_logs
from whenever import Instant, hours


def test_weekly_counts_ignore_events_older_than_seven_days() -> None:
    now = Instant.parse_iso("2026-12-03T18:00:00Z")
    logs = (
        'time="2026-12-03T12:00:00Z" level=info msg="starting" job.schedule="0 12 * * *"\n'
        'time="2026-12-03T12:00:03Z" level=info msg="job succeeded" job.schedule="0 12 * * *"\n'
        'time="2026-11-27T12:00:00Z" level=info msg="job failed" job.schedule="0 12 * * *"'
    )
    summary = summarize_withings_logs(logs, now, Instant.parse_iso("2026-11-30T00:00:00Z"))
    assert (summary.starts_7d, summary.successes_7d, summary.failures_7d) == (1, 1, 1)
    assert summary.last_status == "succeeded"


def test_missing_history_uses_container_start_grace() -> None:
    now = Instant.parse_iso("2026-12-03T18:00:00Z")
    assert summarize_withings_logs("", now, now - hours(2)).reason == "waiting for first scheduled run"
    assert summarize_withings_logs("", now, now - hours(32)).reason == "no completed run recorded"


def test_offset_timestamps_and_seven_day_boundary() -> None:
    now = Instant.parse_iso("2026-12-03T18:00:00Z")
    logs = (
        'time="2026-11-26T13:00:00-05:00" msg="job succeeded" job.schedule="0 13 * * *"\n'
        'time="2026-11-26T17:59:59Z" msg="job failed" job.schedule="0 13 * * *"\n'
        'time="not-a-time" msg="job failed" job.schedule="0 13 * * *"'
    )
    report = summarize_withings_logs(logs, now, None)
    assert report.successes_7d == 1
    assert report.failures_7d == 0
    assert report.last_sync == now - hours(168)


def test_stale_success_and_stuck_start_are_degraded() -> None:
    now = Instant.parse_iso("2026-12-03T18:00:00Z")
    stale = 'time="2026-12-01T12:00:00Z" msg="job succeeded" job.schedule="0 12 * * *"'
    assert summarize_withings_logs(stale, now, now - hours(72)).reason == "last success is stale"
    stuck = stale + "\n" + 'time="2026-12-03T12:00:00Z" msg="starting" job.schedule="0 12 * * *"'
    assert summarize_withings_logs(stuck, now, now - hours(72)).reason == "job has been running for over one hour"


def test_failure_does_not_erase_previous_success_timestamp() -> None:
    now = Instant.parse_iso("2026-12-03T18:00:00Z")
    logs = (
        'time="2026-12-03T12:00:00Z" msg="job succeeded" job.schedule="0 12 * * *"\n'
        'time="2026-12-03T13:00:00Z" msg="job failed" job.schedule="0 12 * * *"'
    )
    report = summarize_withings_logs(logs, now, None)
    assert report.reason == "last scheduled run failed"
    assert report.last_success == Instant.parse_iso("2026-12-03T12:00:00Z")


def test_run_metrics_require_run_id_and_outcome_and_ignore_old_runs() -> None:
    now = Instant.parse_iso("2026-12-03T18:00:00Z")
    logs = (
        "HOMELAB_WITHINGS_METRICS run_id=old outcome=success fetched_groups=7 prepared_events=6 "
        "delivered_garmin_events=6 delivered_trainerroad_events=1\n"
        "HOMELAB_WITHINGS_METRICS run_id=current outcome=failed fetched_groups=0 prepared_events=0 "
        "delivered_garmin_events=0 delivered_trainerroad_events=0"
    )
    report = summarize_withings_logs(logs, now, None)
    assert report.fetched_groups_last_run == 0
    assert report.prepared_events_last_run == 0
    assert report.delivered_garmin_last_run == 0


def test_service_includes_counts_and_reason() -> None:
    now = Instant.now()
    recent_success = (now - hours(1)).format_iso()
    ctx = SimpleNamespace(
        get_container=AsyncMock(
            return_value=SimpleNamespace(
                attrs={
                    "State": {"Status": "running", "Health": {"Status": "healthy"}, "StartedAt": "2026-12-03T00:00:00Z"}
                },
                status="running",
            )
        ),
        get_container_logs=AsyncMock(
            return_value=(
                f'time="{recent_success}" msg="job succeeded" job.schedule="0 12 * * *"\n'
                "HOMELAB_WITHINGS_METRICS fetched_groups=4 prepared_events=3 "
                "delivered_garmin_events=3 delivered_trainerroad_events=1"
            )
        ),
        get_container_version=AsyncMock(return_value=None),
        handle_missing_container=AsyncMock(),
    )
    result = anyio.run(check_withings_sync, ctx)
    assert result.status == HealthStatus.HEALTHY
    assert result.raw_data["successes_7d"] == 1
    assert result.raw_data["health_reason"] == "recent successful run"
    assert result.raw_data["fetched_measurement_groups_last_run"] == 4
    assert result.raw_data["delivered_garmin_events_last_run"] == 3

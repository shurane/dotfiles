"""Count sync activity without recording any measurement values."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any


@dataclass
class SyncMetrics:
    run_id: str = "unknown"
    outcome: str = "failed"
    fetched_groups: int | None = None
    prepared_events: int | None = None
    delivered_garmin_events: int | None = None
    delivered_trainerroad_events: int | None = None
    _fit_event_counts: dict[int, int] = field(default_factory=dict, repr=False)

    def log_line(self) -> str:
        fetched = "unknown" if self.fetched_groups is None else str(self.fetched_groups)
        prepared = (
            "unknown" if self.prepared_events is None else str(self.prepared_events)
        )
        garmin = (
            "unknown"
            if self.delivered_garmin_events is None
            else str(self.delivered_garmin_events)
        )
        trainerroad = (
            "unknown"
            if self.delivered_trainerroad_events is None
            else str(self.delivered_trainerroad_events)
        )
        return (
            "HOMELAB_WITHINGS_METRICS "
            f"run_id={self.run_id} outcome={self.outcome} "
            f"fetched_groups={fetched} prepared_events={prepared} "
            f"delivered_garmin_events={garmin} "
            f"delivered_trainerroad_events={trainerroad}"
        )


def instrument_sync_module(module: Any) -> SyncMetrics:
    """Wrap sync boundaries to count data already in memory during a run."""
    metrics = SyncMetrics()
    prepare = getattr(module, "prepare_syncdata", None)
    generate = getattr(module, "generate_fitdata", None)
    upload = getattr(module, "sync_garmin", None)
    trainerroad = getattr(module, "sync_trainerroad", None)
    if not callable(prepare) or not callable(generate) or not callable(upload):
        return metrics
    metrics.delivered_garmin_events = 0

    def counted_prepare(height: Any, groups: Any) -> Any:
        metrics.fetched_groups = len(groups) if groups is not None else 0
        result = prepare(height, groups)
        if isinstance(result, tuple) and result and isinstance(result[-1], list):
            metrics.prepared_events = len(result[-1])
        return result

    def counted_generate(syncdata: list[dict[str, Any]]) -> Any:
        counts = Counter(record.get("type") for record in syncdata)
        result = generate(syncdata)
        if isinstance(result, tuple):
            for fit_data, kind in zip(
                result, ("weight", "blood_pressure"), strict=False
            ):
                if fit_data is not None:
                    metrics._fit_event_counts[id(fit_data)] = counts[kind]
        return result

    def counted_upload(fit_data: Any, *args: Any, **kwargs: Any) -> Any:
        succeeded = upload(fit_data, *args, **kwargs)
        if succeeded:
            metrics.delivered_garmin_events = (
                metrics.delivered_garmin_events or 0
            ) + metrics._fit_event_counts.get(id(fit_data), 0)
        return succeeded

    module.prepare_syncdata = counted_prepare
    module.generate_fitdata = counted_generate
    module.sync_garmin = counted_upload
    if callable(trainerroad):
        metrics.delivered_trainerroad_events = 0

        def counted_trainerroad(weight: Any) -> Any:
            result = trainerroad(weight)
            if result:
                metrics.delivered_trainerroad_events = (
                    metrics.delivered_trainerroad_events or 0
                ) + 1
            return result

        module.sync_trainerroad = counted_trainerroad
    return metrics

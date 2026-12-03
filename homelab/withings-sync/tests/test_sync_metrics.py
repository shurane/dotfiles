from types import SimpleNamespace

from sync_metrics import instrument_sync_module


class FakeFitData:
    pass


def test_metrics_count_prepared_records_and_only_successful_uploads() -> None:
    weight = FakeFitData()
    pressure = FakeFitData()
    module = SimpleNamespace(
        prepare_syncdata=lambda height, groups: ("weight", None, groups),
        generate_fitdata=lambda records: (weight, pressure),
        sync_garmin=lambda fit_data, **kwargs: fit_data is weight,
        sync_trainerroad=lambda value: value,
    )
    metrics = instrument_sync_module(module)
    records = [
        {"type": "weight", "weight": 70.0},
        {"type": "blood_pressure", "systolic": 120},
        {"type": "weight", "weight": 71.0},
    ]

    result = module.prepare_syncdata(None, records)
    module.generate_fitdata(result[-1])
    assert module.sync_garmin(weight) is True
    assert module.sync_garmin(pressure) is False
    assert module.sync_trainerroad(71.0) == 71.0

    assert metrics.fetched_groups == 3
    assert metrics.prepared_events == 3
    assert metrics.delivered_garmin_events == 2
    assert metrics.delivered_trainerroad_events == 1
    assert "fetched_groups=3" in metrics.log_line()


def test_missing_library_hooks_report_counts_as_unknown() -> None:
    metrics = instrument_sync_module(SimpleNamespace())
    assert "fetched_groups=unknown" in metrics.log_line()

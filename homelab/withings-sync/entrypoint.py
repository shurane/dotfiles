#!/usr/bin/env python3
import importlib
import logging
import os
import secrets
import sys
from datetime import date, timedelta
from pathlib import Path

CRONJOB = Path("/home/withings-sync/cronjob")
ENTRYPOINT = "/home/withings-sync/entrypoint.py"
SUPERCRONIC = "/usr/bin/supercronic"
VENV_PYTHON = "/home/withings-sync/.venv/bin/python"
logger = logging.getLogger("homelab.withings_sync")


def run_sync() -> None:
    os.execv(VENV_PYTHON, [VENV_PYTHON, ENTRYPOINT, "sync-internal"])


def run_sync_internal() -> None:
    fromdate = (date.today() - timedelta(days=2)).isoformat()
    sys.argv = [
        "withings-sync",
        "--config-folder",
        "/config",
        "--fromdate",
        fromdate,
    ]
    sync_module = importlib.import_module("withings_sync.sync")
    instrument_sync_module = importlib.import_module(
        "sync_metrics"
    ).instrument_sync_module

    metrics = instrument_sync_module(sync_module)
    metrics.run_id = secrets.token_hex(8)
    try:
        sync_module.main()
        metrics.outcome = "success"
    finally:
        logger.info(metrics.log_line())


def run_cron() -> None:
    offset = secrets.randbelow(120)
    minute = offset % 60
    hour = 12 + (offset // 60)
    CRONJOB.write_text(f"{minute} {hour} * * * {ENTRYPOINT} sync\n")
    os.execv(SUPERCRONIC, ["supercronic", "-passthrough-logs", str(CRONJOB)])


def main() -> None:
    if len(sys.argv) != 2:
        raise ValueError("expected exactly one mode: cron, sync, or sync-internal")

    mode = sys.argv[1]
    if mode == "sync":
        run_sync()
    elif mode == "sync-internal":
        run_sync_internal()
    elif mode == "cron":
        run_cron()
    else:
        raise ValueError(f"unknown mode: {mode}")


if __name__ == "__main__":
    main()

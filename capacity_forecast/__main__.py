import argparse
import fcntl
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .backtest import add_backtest_arguments, run_backtest
from .forecast import (
    HORIZON_DAYS,
    MODEL_PATH,
    REPLAY_PATH,
    ROOT,
    atomic_json,
    daily_forecast,
    origin,
    read_calibration,
    read_capacity,
)
from .inputs import demo_appointments, load_appointments
from .scoring import DEFAULT_SPARK_MASTER, ProcedureScorer


LOG = logging.getLogger("capacity_forecast")


def repo_path(value):
    return ROOT / Path(value).expanduser()


def publish(args, capacity):
    as_of = datetime.now(capacity.timezone)
    start = as_of.date()
    end = start + timedelta(days=HORIZON_DAYS)
    if args.appointments is None:
        mode = "demo"
        appointments = demo_appointments(REPLAY_PATH, start, end)
        input_updated_at = None
    else:
        mode = "appointments"
        appointments, input_time = load_appointments(
            args.appointments, as_of, start, end, capacity.max_snapshot_age_hours,
        )
        input_updated_at = input_time.isoformat()

    bands = read_calibration(args.calibration, mode, capacity, as_of)
    predictions = []
    if appointments:
        with ProcedureScorer(MODEL_PATH, args.master) as scorer:
            predictions = scorer.predict(appointments)
    days = daily_forecast(appointments, predictions, start, capacity, bands)
    atomic_json(args.output, {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "as_of": as_of.isoformat(),
        "timezone": capacity.timezone.key,
        "mode": mode,
        "input_updated_at": input_updated_at,
        "resource_name": capacity.name,
        "minutes_per_procedure": capacity.minutes,
        "capacity_is_simulated": capacity.simulated,
        "days": days,
    })
    LOG.info("Published %s forecast to %s", mode, args.output)


def run_once(args, capacity):
    args.output.parent.mkdir(parents=True, exist_ok=True)
    status_path = args.output.with_name(args.output.name + ".status.json")
    lock_path = args.output.with_name(args.output.name + ".lock")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.warning("A forecast update is already in progress")
            return False
        try:
            publish(args, capacity)
        except Exception:
            LOG.exception("Forecast update failed. Last published forecast retained.")
            atomic_json(status_path, {
                "state": "failed",
                "attempted_at": datetime.now(timezone.utc).isoformat(),
                "message": "The latest forecast update failed. Any displayed forecast is from an earlier run.",
            })
            return False
        atomic_json(status_path, {
            "state": "ok",
            "attempted_at": datetime.now(timezone.utc).isoformat(),
            "message": "The forecast was updated successfully.",
        })
        return True


def schedule(args, capacity):
    LOG.info("Daily schedule at %s %s. Running the first update now.", capacity.run_time, capacity.timezone.key)
    while True:
        for attempt in range(3):
            if run_once(args, capacity):
                break
            if attempt < 2:
                LOG.info("Retrying in five minutes")
                time.sleep(300)
        now = datetime.now(capacity.timezone)
        next_run = origin(now.date(), capacity)
        if next_run <= now:
            next_run = origin(now.date() + timedelta(days=1), capacity)
        LOG.info("Next forecast update at %s", next_run.isoformat())
        while (remaining := next_run.timestamp() - time.time()) > 0:
            time.sleep(min(remaining, 60))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__ or "Outpatient capacity forecasting")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "schedule", "backtest"):
        command = commands.add_parser(name)
        command.add_argument("--config", type=repo_path, default=os.getenv("HCC_CONFIG") or "capacity_forecast/capacity.json")
        command.add_argument("--master", default=os.getenv("HCC_SPARK_MASTER") or DEFAULT_SPARK_MASTER)
        if name == "backtest":
            add_backtest_arguments(command)
        else:
            command.add_argument("--appointments", type=repo_path, default=os.getenv("HCC_APPOINTMENTS_CSV") or None)
            command.add_argument("--output", type=repo_path, default=os.getenv("HCC_FORECAST_OUTPUT") or "data/runtime/capacity_forecast.json")
            command.add_argument("--calibration", type=repo_path, default=os.getenv("HCC_CALIBRATION") or None)
    args = parser.parse_args()
    capacity = read_capacity(args.config)
    if args.command == "backtest":
        run_backtest(args, capacity)
        return 0
    if args.command == "schedule":
        schedule(args, capacity)
    return 0 if run_once(args, capacity) else 1


if __name__ == "__main__":
    raise SystemExit(main())

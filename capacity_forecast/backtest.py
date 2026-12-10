"""Evaluate rolling forecasts against historical outpatient workloads."""

import csv
import json
from bisect import bisect_right
from collections import Counter
from datetime import date, timedelta, timezone
from pathlib import Path
from statistics import fmean, quantiles

from . import inputs
from .forecast import (
    HORIZON_DAYS,
    MODEL_PATH,
    MODEL_TRAINING_CUTOFF,
    REPLAY_PATH,
    atomic_json,
    daily_forecast,
    number,
    origin,
)
from .scoring import ProcedureScorer


MIN_CALIBRATION_DAYS = 10
ACTUAL_COLUMNS = {"date", "actual_procedures", "actual_room_hours"}


def _date(text):
    day = date.fromisoformat(text)
    if day.isoformat() != text:
        raise ValueError("Use YYYY-MM-DD for dates")
    return day


def add_backtest_arguments(parser):
    parser.add_argument("--start", type=_date, required=True, help="First forecast origin, YYYY-MM-DD")
    parser.add_argument("--end", type=_date, required=True, help="Exclusive end of forecast origins, YYYY-MM-DD")
    parser.add_argument("--calibration-end", type=_date, required=True, help="First evaluation origin, YYYY-MM-DD")
    parser.add_argument("--snapshots", type=Path, help="Directory of archived appointment CSVs")
    parser.add_argument("--actuals", type=Path, help="CSV of observed procedures and room hours")
    parser.add_argument("--report", type=Path, required=True, help="Output path for backtest metrics")
    parser.add_argument("--calibration-output", type=Path, help="Output path for reusable demand intervals")


def _days(start, end):
    return (start + timedelta(days=offset) for offset in range((end - start).days))


def _read_actuals(path):
    actuals = {}
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, strict=True)
        try:
            header = reader.fieldnames or []
            if len(header) != len(ACTUAL_COLUMNS) or set(header) != ACTUAL_COLUMNS:
                raise ValueError("Actuals CSV requires date, actual_procedures, and actual_room_hours")
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError(f"Actuals CSV row {reader.line_num} has the wrong number of fields")
                try:
                    day = _date(row["date"].strip())
                    procedures = number(float(row["actual_procedures"]), "actual procedures")
                    hours = number(float(row["actual_room_hours"]), "actual room hours")
                except ValueError as error:
                    raise ValueError(f"Invalid date or workload in actuals CSV row {reader.line_num}") from error
                if day in actuals:
                    raise ValueError(f"Duplicate actuals date {day}")
                actuals[day] = procedures, hours
        except csv.Error as error:
            raise ValueError(f"Malformed actuals CSV near row {reader.line_num}") from error
    return actuals


def _demo_actuals(minutes):
    with REPLAY_PATH.open(encoding="utf-8") as file:
        replay = json.load(file)
    first_day, end = (_date(replay[key]) for key in ("simulation_start", "simulation_end"))
    procedures = Counter()
    prior_appointment_days = []
    for row in replay["appointments"]:
        if row["encounter_type"] == "AMB":
            day = _date(row["day"])
            prior_appointment_days.append(day)
            procedures[day] += number(row["procedures"], "replay procedure count")
    actuals = {day: (procedures[day], procedures[day] * minutes / 60) for day in _days(first_day, end)}
    return actuals, first_day, end, min(prior_appointment_days, default=end)


def _snapshot_archive(directory):
    if not directory.is_dir():
        raise ValueError("--snapshots must be a directory")
    snapshots = {}
    for path in sorted(directory.glob("*.csv")):
        try:
            timestamp = inputs.read_snapshot_time(path)
        except ValueError as error:
            raise ValueError(f"Invalid archived snapshot {path.name}: {error}") from error
        if timestamp in snapshots:
            raise ValueError(f"Duplicate snapshot timestamp {timestamp.isoformat()}")
        snapshots[timestamp] = path
    return snapshots, sorted(snapshots)


def _snapshot_appointments(snapshots, times, day, end, capacity):
    as_of = origin(day, capacity)
    latest = bisect_right(times, as_of) - 1
    if latest < 0:
        return None, "no_snapshot_at_origin"
    timestamp = times[latest]
    age = as_of.astimezone(timezone.utc) - timestamp.astimezone(timezone.utc)
    if age > timedelta(hours=capacity.max_snapshot_age_hours):
        return None, "stale_snapshot"
    path = snapshots[timestamp]
    try:
        appointments, _ = inputs.load_appointments(path, as_of, day, end, capacity.max_snapshot_age_hours)
    except ValueError as error:
        raise ValueError(f"Invalid snapshot {path.name} at origin {day}: {error}") from error
    return appointments, None


def _calibrate(folds, actuals, split, capacity):
    residuals = {str(lead): [] for lead in range(HORIZON_DAYS)}
    for day, appointments, predictions in folds:
        for lead, forecast in enumerate(daily_forecast(appointments, predictions, day, capacity)):
            target = _date(forecast["date"])
            if target < split:
                residuals[str(lead)].append(actuals[target][1] - forecast["demand_hours"])
    bands = {}
    for lead, values in residuals.items():
        if len(values) >= MIN_CALIBRATION_DAYS:
            deciles = quantiles(values, n=10, method="inclusive")
            bands[lead] = [deciles[0], deciles[-1]]
    return bands, {lead: len(values) for lead, values in residuals.items()}


def _evaluate(folds, actuals, capacity, bands):
    procedure_errors, room_hours_errors = [], []
    interval_count = covered_count = 0
    actual_positive = predicted_positive = true_positive = 0
    for day, appointments, predictions in folds:
        for forecast in daily_forecast(appointments, predictions, day, capacity, bands):
            actual_procedures, actual_hours = actuals[_date(forecast["date"])]
            procedure_errors.append(abs(actual_procedures - forecast["predicted_procedures"]))
            room_hours_errors.append(abs(actual_hours - forecast["demand_hours"]))
            if "lower_demand_hours" in forecast:
                interval_count += 1
                covered_count += forecast["lower_demand_hours"] <= actual_hours <= forecast["upper_demand_hours"]
            actually_over = actual_hours > forecast["available_hours"]
            predicted_over = forecast["demand_hours"] > forecast["available_hours"]
            actual_positive += actually_over
            predicted_positive += predicted_over
            true_positive += actually_over and predicted_over
    return {
        "origins": len(folds),
        "target_day_predictions": len(procedure_errors),
        "procedure_mae": fmean(procedure_errors) if procedure_errors else None,
        "room_hours_mae": fmean(room_hours_errors) if room_hours_errors else None,
        "interval_count": interval_count,
        "interval_covered_count": covered_count,
        "interval_coverage_rate": covered_count / interval_count if interval_count else None,
        "actual_over_capacity_count": actual_positive,
        "predicted_over_capacity_count": predicted_positive,
        "true_positive_over_capacity_count": true_positive,
    }


def run_backtest(args, capacity):
    if (args.snapshots is None) != (args.actuals is None):
        raise ValueError("Supply --snapshots and --actuals together for appointment mode")
    if args.start < MODEL_TRAINING_CUTOFF:
        raise ValueError(f"Forecast origins begin on or after the model cutoff {MODEL_TRAINING_CUTOFF}")
    if not args.start <= args.calibration_end < args.end:
        raise ValueError("--calibration-end must be on or after --start and before --end")
    paths = [path.resolve() for path in (args.actuals, args.report, args.calibration_output) if path is not None]
    if len(set(paths)) != len(paths):
        raise ValueError("Use separate paths for actuals, report, and calibration output")

    mode = "demo" if args.snapshots is None else "appointments"
    if mode == "demo":
        actuals, replay_start, replay_end, first_appointment = _demo_actuals(capacity.minutes)
    else:
        actuals = _read_actuals(args.actuals)
        snapshots, snapshot_times = _snapshot_archive(args.snapshots)

    candidates, skipped = [], []
    for day in _days(args.start, args.end):
        end = day + timedelta(days=HORIZON_DAYS)
        if mode == "appointments":
            appointments, reason = _snapshot_appointments(snapshots, snapshot_times, day, end, capacity)
        elif day < replay_start or end > replay_end:
            appointments, reason = None, "outside_replay_coverage"
        elif day <= first_appointment:
            appointments, reason = None, "no_prior_replay_appointments"
        else:
            appointments, reason = inputs.demo_appointments(REPLAY_PATH, day, end), None
        if reason is not None:
            skipped.append({"origin": day.isoformat(), "reason": reason})
            continue
        actuals_end = min(end, args.calibration_end) if day < args.calibration_end else end
        for target in _days(day, actuals_end):
            if target not in actuals:
                raise ValueError(f"Missing actuals for {target}, required by origin {day}")
        candidates.append((day, appointments))

    if not any(day >= args.calibration_end for day, _ in candidates):
        reasons = ", ".join(sorted({item["reason"] for item in skipped}))
        raise ValueError(f"No eligible forecast origins in the evaluation period ({reasons})")

    all_appointments = [row for _, appointments in candidates for row in appointments]
    predictions = []
    if all_appointments:
        with ProcedureScorer(MODEL_PATH, args.master) as scorer:
            predictions = scorer.predict(all_appointments)

    calibration_folds, evaluation_folds = [], []
    offset = 0
    for day, appointments in candidates:
        next_offset = offset + len(appointments)
        fold = (day, appointments, predictions[offset:next_offset])
        (calibration_folds if day < args.calibration_end else evaluation_folds).append(fold)
        offset = next_offset

    bands, samples = _calibrate(calibration_folds, actuals, args.calibration_end, capacity)
    calibration = {
        "mode": mode,
        "minutes_per_procedure": capacity.minutes,
        "timezone": capacity.timezone.key,
        "run_time": capacity.run_time.isoformat(),
        "calibration_end": args.calibration_end.isoformat(),
        "bands": bands,
    }
    report = {
        "mode": mode,
        "start": args.start.isoformat(),
        "end": args.end.isoformat(),
        "skipped_origins": skipped,
        "calibration": {
            **calibration,
            "origins": len(calibration_folds),
            "nominal_coverage": 0.8,
            "minimum_days_per_lead": MIN_CALIBRATION_DAYS,
            "samples_by_lead": samples,
        },
        "evaluation": _evaluate(evaluation_folds, actuals, capacity, bands),
    }
    atomic_json(args.report, report)
    if args.calibration_output is not None:
        atomic_json(args.calibration_output, calibration)
    return report

"""Validate point-in-time appointment snapshots and prepare demo schedules."""

import csv
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from itertools import chain
from math import isfinite
from pathlib import Path


METADATA_COLUMNS = ("snapshot_at", "coverage_start", "coverage_end")
TEXT_COLUMNS = ("appointment_id", "gender", "encounter_type", "detailed_type_code")
COUNT_COLUMNS = (
    "age",
    "known_condition_count",
    "previous_encounter_count",
    "last_encounter_procedures",
    "last_encounter_medications",
    "has_previous_completed_encounter",
)
AVERAGE_COLUMNS = ("avg_previous_procedures", "avg_previous_medications")
APPOINTMENT_COLUMNS = ("visit_date", *TEXT_COLUMNS, *COUNT_COLUMNS, *AVERAGE_COLUMNS)
CSV_COLUMNS = (*METADATA_COLUMNS, *APPOINTMENT_COLUMNS)

# Illustrative appointment profiles using categories present in the trained model.
# The demo borrows only the volume pattern from historical appointments.
DEMO_PROFILES = (
    ("female", "162673000", 46, 3, 10, 1.5, 0.6, 2, 0),
    ("male", "185345009", 24, 0, 2, 0.5, 0, 1, 0),
    ("female", "410620009", 8, 1, 6, 1.2, 0.3, 1, 0),
    ("female", "424619006", 31, 4, 29, 2.8, 1.7, 4, 2),
)


def _records(file):
    reader = csv.DictReader(file, strict=True)
    try:
        header = reader.fieldnames or []
        if len(header) != len(CSV_COLUMNS) or set(header) != set(CSV_COLUMNS):
            raise ValueError("Appointment CSV columns do not match the snapshot schema.")
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"Appointment CSV row {reader.line_num} has the wrong number of fields.")
            yield reader.line_num, {key: value.strip() for key, value in row.items()}
    except csv.Error as error:
        raise ValueError(f"Appointment CSV is malformed at line {reader.line_num}.") from error


def _first_record(records):
    try:
        return next(records)
    except StopIteration as error:
        raise ValueError("Appointment CSV is missing a snapshot record.") from error


def _parse_date(value, field, line):
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"Appointment CSV row {line} requires an ISO date in {field}.") from None
    if parsed.isoformat() != value:
        raise ValueError(f"Appointment CSV row {line} requires YYYY-MM-DD in {field}.")
    return parsed


def _metadata(row, line):
    try:
        timestamp_text = row["snapshot_at"]
        if timestamp_text.endswith("Z"):
            timestamp_text = timestamp_text[:-1] + "+00:00"
        timestamp = datetime.fromisoformat(timestamp_text)
    except ValueError:
        raise ValueError(f"Appointment CSV row {line} has an invalid snapshot_at.") from None
    if timestamp.utcoffset() is None:
        raise ValueError(f"Appointment CSV row {line} requires a timezone offset in snapshot_at.")
    coverage_start = _parse_date(row["coverage_start"], "coverage_start", line)
    coverage_end = _parse_date(row["coverage_end"], "coverage_end", line)
    if coverage_start >= coverage_end:
        raise ValueError(f"Appointment CSV row {line} has an empty or reversed coverage range.")
    return timestamp, coverage_start, coverage_end


def read_snapshot_time(path: Path) -> datetime:
    """Read the first record's timestamp for selecting an archived snapshot."""
    with path.open(encoding="utf-8-sig", newline="") as file:
        line, row = _first_record(_records(file))
        return _metadata(row, line)[0]


def _number(value, field, line, convert):
    try:
        parsed = convert(value)
        if not isfinite(parsed) or parsed < 0:
            raise ValueError
    except (ValueError, OverflowError):
        raise ValueError(f"Appointment CSV row {line} requires a nonnegative number in {field}.") from None
    return parsed


def _appointment(row, line):
    if any(not row[field] for field in TEXT_COLUMNS):
        raise ValueError(f"Appointment CSV row {line} has a blank appointment or model category.")
    if row["encounter_type"] != "AMB":
        raise ValueError(f"Appointment CSV row {line} requires outpatient encounter_type AMB.")
    appointment = {field: row[field] for field in TEXT_COLUMNS}
    appointment["visit_date"] = _parse_date(row["visit_date"], "visit_date", line)
    for field in COUNT_COLUMNS:
        appointment[field] = _number(row[field], field, line, int)
    for field in AVERAGE_COLUMNS:
        appointment[field] = _number(row[field], field, line, float)
    if appointment["has_previous_completed_encounter"] not in (0, 1):
        raise ValueError(f"Appointment CSV row {line} requires a 0 or 1 in has_previous_completed_encounter.")
    return appointment


def load_appointments(
    path: Path, as_of: datetime, start: date, end: date, max_age_hours: float
) -> tuple[list[dict], datetime]:
    """Return eligible appointments and the timestamp of a complete snapshot."""
    if as_of.utcoffset() is None:
        raise ValueError("Forecast time requires a timezone offset.")
    if start >= end or not isfinite(max_age_hours) or max_age_hours <= 0:
        raise ValueError("Forecast requires a valid date range and positive snapshot age limit.")

    with path.open(encoding="utf-8-sig", newline="") as file:
        records = _records(file)
        first = _first_record(records)
        line, row = first
        snapshot = _metadata(row, line)
        timestamp, coverage_start, coverage_end = snapshot
        age_hours = (as_of.astimezone(timezone.utc) - timestamp.astimezone(timezone.utc)).total_seconds() / 3600
        if age_hours < 0:
            raise ValueError("Appointment snapshot was generated after the forecast time.")
        if age_hours > max_age_hours:
            raise ValueError("Appointment snapshot is older than the configured age limit.")
        if coverage_start > start or coverage_end < end:
            raise ValueError("Appointment snapshot does not cover the full forecast period.")

        if not any(row[column] for column in APPOINTMENT_COLUMNS):
            if next(records, None) is not None:
                raise ValueError("An empty schedule marker must be the only snapshot record.")
            return [], timestamp

        appointments = []
        seen = set()
        for line, row in chain((first,), records):
            if _metadata(row, line) != snapshot:
                raise ValueError(f"Appointment CSV row {line} has inconsistent snapshot metadata.")
            appointment = _appointment(row, line)
            appointment_id = appointment["appointment_id"]
            if appointment_id in seen:
                raise ValueError(f"Appointment CSV row {line} has a duplicate appointment_id.")
            seen.add(appointment_id)
            visit_date = appointment["visit_date"]
            if not coverage_start <= visit_date < coverage_end:
                raise ValueError(f"Appointment CSV row {line} falls outside the snapshot coverage.")
            if start <= visit_date < end:
                appointments.append(appointment)

    return appointments, timestamp


def demo_appointments(path: Path, start: date, end: date) -> list[dict]:
    """Make reproducible demo inputs from prior outpatient volume patterns."""
    if start >= end:
        raise ValueError("Demo forecast requires a valid date range.")
    with path.open(encoding="utf-8") as file:
        timeline = json.load(file)
    prior_days = Counter()
    for appointment in timeline["appointments"]:
        day = date.fromisoformat(appointment["day"])
        if day < start and appointment["encounter_type"] == "AMB":
            prior_days[day] += 1
    if not prior_days:
        raise ValueError("Demo timeline has no outpatient appointments before the forecast period.")

    # Replay a weekday profile from the final four available weeks.
    history_end = max(prior_days)
    recent_counts = [[] for _ in range(7)]
    for days_ago in range(28):
        day = history_end - timedelta(days=days_ago)
        recent_counts[day.weekday()].append(prior_days[day])

    schedule = []
    for offset in range((end - start).days):
        day = start + timedelta(days=offset)
        week_start = day - timedelta(days=day.weekday())
        reference_week = week_start.toordinal() // 7 % 4
        for position in range(recent_counts[day.weekday()][reference_week]):
            profile = DEMO_PROFILES[(day.toordinal() + position) % len(DEMO_PROFILES)]
            gender, code, age, conditions, previous, avg_procedures, avg_medications, procedures, medications = profile
            schedule.append(
                {
                    "appointment_id": f"demo-{day.isoformat()}-{position + 1}",
                    "visit_date": day,
                    "encounter_type": "AMB",
                    "gender": gender,
                    "detailed_type_code": code,
                    "age": age,
                    "known_condition_count": conditions,
                    "previous_encounter_count": previous,
                    "avg_previous_procedures": avg_procedures,
                    "avg_previous_medications": avg_medications,
                    "last_encounter_procedures": procedures,
                    "last_encounter_medications": medications,
                    "has_previous_completed_encounter": int(previous > 0),
                }
            )
    return schedule

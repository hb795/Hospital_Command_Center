import json
import math
import os
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parent.parent
MODEL_PATH = ROOT / "data/processed/models/procedures"
REPLAY_PATH = ROOT / "data/processed/dashboard/command_center.json"
MODEL_TRAINING_CUTOFF = date(2019, 9, 2)
HORIZON_DAYS = 7


def number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be finite and nonnegative")
    return float(value)


@dataclass(frozen=True)
class Capacity:
    name: str
    timezone: ZoneInfo
    run_time: time
    max_snapshot_age_hours: float
    minutes: float
    weekday_hours: tuple[float, ...]
    overrides: dict[date, float]
    simulated: bool

    def available(self, day):
        return self.overrides.get(day, self.weekday_hours[day.weekday()])


def read_capacity(path):
    with path.open(encoding="utf-8") as file:
        data = json.load(file)
    name = data["resource_name"]
    run_time = time.fromisoformat(data["run_time"])
    hours = tuple(number(value, "available hours") for value in data["available_hours_by_weekday"])
    overrides = {
        date.fromisoformat(day): number(value, "available hours override")
        for day, value in data["available_hours_overrides"].items()
    }
    minutes = number(data["minutes_per_procedure"], "minutes per procedure")
    max_age = number(data["max_snapshot_age_hours"], "maximum snapshot age")
    simulated = data["capacity_is_simulated"]
    if not isinstance(name, str) or not name.strip() or not isinstance(simulated, bool):
        raise ValueError("Set a resource name and capacity_is_simulated boolean")
    if run_time.tzinfo is not None or len(hours) != 7 or minutes == 0 or max_age == 0:
        raise ValueError("Set a local run time, seven weekday hours, positive minutes and positive snapshot age")
    return Capacity(name, ZoneInfo(data["timezone"]), run_time, max_age, minutes, hours, overrides, simulated)


def daily_forecast(appointments, predictions, start, capacity, bands=None):
    counts = Counter(row["visit_date"] for row in appointments)
    totals = Counter()
    for row, prediction in zip(appointments, predictions, strict=True):
        totals[row["visit_date"]] += number(prediction, "procedure prediction")

    days = []
    for lead in range(HORIZON_DAYS):
        day = start + timedelta(days=lead)
        demand = totals[day] * capacity.minutes / 60
        available = capacity.available(day)
        result = {
            "date": day.isoformat(),
            "appointments": counts[day],
            "predicted_procedures": totals[day],
            "demand_hours": demand,
            "available_hours": available,
            "gap_hours": demand - available,
        }
        if bands and str(lead) in bands:
            lower, upper = bands[str(lead)]
            result["lower_demand_hours"] = max(0, demand + lower)
            result["upper_demand_hours"] = max(0, demand + upper)
        days.append(result)
    return days


def read_calibration(path, mode, capacity, as_of):
    if path is None:
        return None
    with path.open(encoding="utf-8") as file:
        calibration = json.load(file)
    if (
        calibration["mode"] != mode
        or calibration["minutes_per_procedure"] != capacity.minutes
        or calibration["timezone"] != capacity.timezone.key
        or calibration["run_time"] != capacity.run_time.isoformat()
        or date.fromisoformat(calibration["calibration_end"]) > as_of.date()
    ):
        raise ValueError("Calibration must match the forecast mode, timing, and resource assumptions")
    bands = calibration["bands"]
    for lead, (lower, upper) in bands.items():
        if lead not in {str(i) for i in range(HORIZON_DAYS)} or not (
            math.isfinite(lower) and math.isfinite(upper) and lower <= upper
        ):
            raise ValueError("Invalid calibration band")
    return bands


def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(data, file, allow_nan=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def origin(day: date, capacity: Capacity) -> datetime:
    return datetime.combine(day, capacity.run_time, capacity.timezone)

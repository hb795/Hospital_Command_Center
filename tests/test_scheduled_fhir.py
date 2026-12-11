"""Exercise the scheduled ETL with local PySpark, Java, and synthetic FHIR data."""

import csv
import json
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pyarrow import parquet

from capacity_forecast.__main__ import run_once
from capacity_forecast.forecast import HORIZON_DAYS, ROOT, read_capacity
from capacity_forecast.inputs import CSV_COLUMNS
from capacity_forecast.scheduled_etl import refresh_fhir


PATIENT = {"reference": "Patient/patient-1"}


def encounter(encounter_id, day):
    return {
        "id": encounter_id,
        "status": "finished",
        "subject": PATIENT,
        "class": {"code": "AMB"},
        "type": [{"coding": [{"code": "162673000", "display": "General examination"}]}],
        "period": {"start": f"{day}T10:00:00Z", "end": f"{day}T11:00:00Z"},
    }


def write_fhir_history(raw):
    raw.append_shard("Patient", [{"id": "patient-1", "gender": "female", "birthDate": "1970-01-01"}])
    raw.append_shard("Encounter", [encounter("visit-1", "2020-01-01"), encounter("visit-2", "2020-01-06")])
    raw.append_shard("Condition", [
        {"id": "known", "subject": PATIENT, "recordedDate": "2019-12-30T00:00:00Z"},
        {"id": "late", "subject": PATIENT, "recordedDate": "2020-01-07T00:00:00Z"},
    ])
    for resource, time_field, nested in [
        ("Procedure", "performedPeriod", True),
        ("MedicationRequest", "authoredOn", False),
    ]:
        events = []
        for index, (visit, stamp) in enumerate([
            ("visit-1", "2020-01-01T10:15:00Z"),
            ("visit-1", "2020-01-07T10:15:00Z"),
            ("visit-2", "2020-01-06T10:15:00Z"),
        ], start=1):
            events.append({
                "id": f"{resource.lower()}-{index}",
                "subject": PATIENT,
                "encounter": {"reference": f"Encounter/{visit}"},
                time_field: {"start": stamp} if nested else stamp,
            })
        raw.append_shard(resource, events)


class RawExport:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir()

    def append_shard(self, resource, rows):
        index = len(list(self.directory.glob(f"{resource}-*.ndjson")))
        with (self.directory / f"{resource}-{index}.ndjson").open("x", encoding="utf-8") as file:
            for row in rows:
                file.write(json.dumps({"resourceType": resource, **row}) + "\n")


class ScheduledFhirIntegrationTest(unittest.TestCase):
    def test_refresh_publishes_complete_snapshot_and_preserves_last_success(self):
        capacity = read_capacity(ROOT / "capacity_forecast/capacity.json")
        now = datetime.now(capacity.timezone)
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "SPARK_LOCAL_IP": "127.0.0.1",
            "PYSPARK_PYTHON": sys.executable,
        }):
            root = Path(directory)
            raw = RawExport(root / "raw")
            write_fhir_history(raw)
            appointments = root / "appointments.csv"
            with appointments.open("w", newline="", encoding="utf-8") as file:
                writer = csv.DictWriter(file, fieldnames=CSV_COLUMNS)
                writer.writeheader()
                writer.writerow({
                    "snapshot_at": now.isoformat(),
                    "coverage_start": now.date() - timedelta(days=1),
                    "coverage_end": now.date() + timedelta(days=HORIZON_DAYS + 1),
                    "appointment_id": "sample-appointment",
                    "visit_date": now.date(),
                    "age": 58,
                    "gender": "female",
                    "encounter_type": "AMB",
                    "detailed_type_code": "162673000",
                    "known_condition_count": 1,
                    "previous_encounter_count": 1,
                    "avg_previous_procedures": 1,
                    "avg_previous_medications": 1,
                    "last_encounter_procedures": 1,
                    "last_encounter_medications": 1,
                    "has_previous_completed_encounter": 1,
                })

            args = SimpleNamespace(
                fhir_input=str(raw.directory),
                etl_output=root / "etl",
                appointments=appointments,
                output=root / "forecast.json",
                calibration=None,
                master="local[2]",
            )
            latest = args.etl_output / "latest.json"

            self.assertTrue(run_once(args, capacity))
            forecast = json.loads(args.output.read_text())
            self.assertEqual(forecast["mode"], "appointments")
            self.assertEqual(forecast["days"][0]["appointments"], 1)
            first = args.etl_output / json.loads(latest.read_text())["snapshot"]
            visits = self.read_visits(first)
            events = parquet.read_table(first / "clinical_events").to_pylist()

            self.assertEqual(set(visits), {"visit-1", "visit-2"})
            self.assertEqual(len(events), 6)
            self.assertEqual({event["event_type"] for event in events}, {"procedure", "medication"})
            self.assertEqual(visits["visit-1"]["procedures"], 2)
            self.assertEqual(visits["visit-1"]["medications"], 2)
            self.assertEqual(visits["visit-2"]["known_condition_count"], 1)
            self.assertEqual(visits["visit-2"]["previous_encounter_count"], 1)
            self.assertEqual(visits["visit-2"]["last_encounter_procedures"], 1)
            self.assertEqual(visits["visit-2"]["last_encounter_medications"], 1)

            raw.append_shard("Encounter", [encounter("visit-3", "2020-01-10")])
            self.assertTrue(run_once(args, capacity))
            successful_latest = latest.read_bytes()
            successful_forecast = args.output.read_bytes()
            second = args.etl_output / json.loads(successful_latest)["snapshot"]

            self.assertNotEqual(first, second)
            visits = self.read_visits(second)
            self.assertEqual(set(visits), {"visit-1", "visit-2", "visit-3"})
            self.assertEqual(visits["visit-3"]["known_condition_count"], 2)
            self.assertEqual(visits["visit-3"]["previous_encounter_count"], 2)
            self.assertEqual(visits["visit-3"]["procedures"], 0)
            self.assertEqual(visits["visit-3"]["medications"], 0)

            (raw.directory / "MedicationRequest-0.ndjson").unlink()
            with self.assertLogs("capacity_forecast", level="ERROR"):
                self.assertFalse(run_once(args, capacity))

            self.assertEqual(latest.read_bytes(), successful_latest)
            self.assertEqual(args.output.read_bytes(), successful_forecast)
            self.assertIn("visit-3", self.read_visits(second))

    @staticmethod
    def read_visits(snapshot):
        records = parquet.read_table(snapshot / "encounter_features").to_pylist()
        return {row["encounter_id"]: row for row in records}


class FhirSnapshotPublicationTest(unittest.TestCase):
    def test_failure_writing_second_table_leaves_published_snapshot_intact(self):
        with TemporaryDirectory() as directory:
            output = Path(directory)
            previous = output / "snapshots" / "previous"
            previous.mkdir(parents=True)
            latest = output / "latest.json"
            latest.write_text('{"snapshot": "snapshots/previous"}\n')
            old_pointer = latest.read_bytes()
            encounters = Mock()
            encounters.write.parquet.side_effect = lambda path: Path(path).mkdir()
            events = Mock()
            events.write.parquet.side_effect = OSError("second write failed")

            with patch("Processing.fhir_etl.prepare_fhir", return_value=(encounters, events)):
                with self.assertRaisesRegex(OSError, "second write failed"):
                    refresh_fhir(None, "unused", output)

            self.assertEqual(latest.read_bytes(), old_pointer)
            self.assertEqual(list(previous.parent.iterdir()), [previous])


if __name__ == "__main__":
    unittest.main()

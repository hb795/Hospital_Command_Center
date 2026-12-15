"""Publish a consistent pair of analytical Parquet tables from raw FHIR."""

import fcntl
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .forecast import atomic_json


def refresh_fhir(spark, raw_path: str | Path, output: Path) -> Path:
    from Processing.fhir_etl import prepare_fhir

    output = output.resolve()
    snapshots = output / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    with (output / ".refresh.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("A FHIR refresh is already in progress") from error

        encounter_features, clinical_events = prepare_fhir(spark, str(raw_path))
        version = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
        destination = snapshots / version
        with tempfile.TemporaryDirectory(prefix=".incomplete-", dir=snapshots) as directory:
            staging = Path(directory)
            encounter_features.write.parquet(str(staging / "encounter_features"))
            clinical_events.write.parquet(str(staging / "clinical_events"))
            staging.rename(destination)
            try:
                atomic_json(output / "latest.json", {
                    "schema_version": 1,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "snapshot": destination.relative_to(output).as_posix(),
                })
            except OSError:
                shutil.rmtree(destination, ignore_errors=True)
                raise
    return destination

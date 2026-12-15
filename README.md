# Hospital Command Center

The capacity view forecasts seven calendar days of demand for one outpatient
procedure room. The daily job scores scheduled outpatient visits with the saved
PySpark procedure model, converts predicted procedure counts to room hours, and
compares demand with configured availability. The dashboard shows the estimate
and shortage for each day. The historical event replay is available in its own
view.

## Run the demo

```sh
docker compose up --build
```

Open [the dashboard](http://localhost:8501). The scheduler runs on startup and
then daily at 06:00 America/New_York. Keep the services running for scheduled
updates. The default forecast uses simulated appointments and room capacity,
identified in the capacity view. The demo borrows calendar-day volumes from
synthetic historical visits and scores simulated appointment profiles.

For a local run, use Python 3.11+ and Java 17+ with `JAVA_HOME` configured.

```sh
python -m venv .venv
source .venv/bin/activate
pip install pyspark==4.3.0 -r Dashboard/requirements.txt
python -m capacity_forecast run
streamlit run Dashboard/command_center_app.py
```

Use `python -m capacity_forecast schedule` for automatic local updates. It runs
alongside Streamlit. A failed update retries twice at five-minute intervals.
The last valid forecast stays visible with a failure or staleness notice. A
successful run publishes automatically, and the open capacity view checks for
updates every minute. Local forecast files live under `data/runtime/`.

## Schedule the raw FHIR ETL

Point the daily job at a complete Synthea bulk FHIR export. The job reads all
`Patient-*.ndjson`, `Encounter-*.ndjson`, `Condition-*.ndjson`,
`Procedure-*.ndjson`, and `MedicationRequest-*.ndjson` shards in that directory
or S3A prefix. Publish the export before the scheduled run and keep its shards
stable during the run. Use unique resource IDs across shards. The patient and
encounter exports must contain records. The other three resource exports may
be empty if there is no activity to report.

```sh
python -m capacity_forecast run --fhir-input data/capacity_input/fhir
python -m capacity_forecast schedule --fhir-input data/capacity_input/fhir
```

Set `HCC_FHIR_INPUT` to use the same configuration with Compose. Use
`/input/fhir` for a local export under `data/capacity_input/fhir`, or an
`s3a://bucket/prefix` URI with read access configured for the Spark process.
S3 input adds the Hadoop AWS connector at startup. In the default demo, the
FHIR refresh is skipped until a raw source is configured.

The job runs the same PySpark transform as `Processing/processing.ipynb`.
It writes `encounter_features` and `clinical_events` to a versioned Parquet
snapshot under `data/fhir_output/`. Set `--etl-output` or `HCC_ETL_OUTPUT` to
choose a different local output directory. `latest.json` contains the relative
`snapshot` path to the two tables. The pointer only changes after both writes
succeed, so an ETL failure leaves the previous snapshot available. Compose
keeps the analytical tables in a separate volume from the dashboard.

After a successful refresh, the job runs the existing capacity forecast on
its appointment inputs. The four historical workload analyses continue to
use their prepared forecasts and replay timeline. Point the original modeling
notebooks at the appropriate snapshot to regenerate analytical results when
needed.

## Connect an appointment export

Publish a complete CSV snapshot before the scheduled run. Replace the file
atomically after writing the export. The ingestion layer validates the schema,
snapshot timestamp, coverage and appointment IDs before scoring. It accepts
only outpatient (`AMB`) rows. With a configured input path, an invalid or missing
file leaves the latest published forecast in place.

The CSV requires these columns in any order:

```text
snapshot_at,coverage_start,coverage_end,appointment_id,visit_date,encounter_type,gender,detailed_type_code,age,known_condition_count,previous_encounter_count,avg_previous_procedures,avg_previous_medications,last_encounter_procedures,last_encounter_medications,has_previous_completed_encounter
```

- `snapshot_at` is the instant the source exported the schedule, in ISO 8601
  with a UTC offset. Use the same timestamp and coverage on every row. A snapshot
  can be at most 26 hours old by default.
- `coverage_start`, `coverage_end`, and `visit_date` use local `YYYY-MM-DD` dates.
  Coverage includes its start and excludes its end. It must include all seven
  forecast dates, starting with the local date of the run. For an empty schedule,
  supply a single row with the three metadata fields and leave the appointment
  fields blank.
- Include booked appointments and features available at the snapshot time.
  Each appointment ID can appear once. Use the encounter detail code expected by
  the saved model. The flag `has_previous_completed_encounter` is `0` or `1`.

Set `HCC_APPOINTMENTS_CSV` to the snapshot path. With Compose, place the export
under `data/capacity_input/` and set `HCC_APPOINTMENTS_CSV=/input/appointments.csv`
in the environment or `.env`. The dashboard receives the aggregate forecast
volume only. The local input and output directories are Git-ignored.

Copy `capacity_forecast/capacity.json` to configure the run time, minutes per
procedure, and available room hours. Weekday hours run Monday through Sunday.
Use `available_hours_overrides` for date-specific availability and
`capacity_is_simulated` to identify assumed resource figures. Set `HCC_CONFIG`
to your copy and restart the scheduler. With Compose, put the copy in
`data/capacity_input/` and use its `/input/` path. Modeled hours describe demand
for the selected room. The forecast uses a single average procedure duration.

## Backtest

```sh
python -m capacity_forecast backtest \
  --start 2021-10-01 --end 2021-12-01 --calibration-end 2021-11-01 \
  --report data/runtime/backtest.json \
  --calibration-output data/runtime/calibration.json
```

This command exercises the backtest using the synthetic replay for observed
procedure totals and modeled room hours. To evaluate actual operations, pass
`--snapshots PATH` with a directory of archived appointment CSVs and
`--actuals PATH` with daily `date,actual_procedures,actual_room_hours` records.
Provide actuals through the end of the last seven-day forecast. Archive each
snapshot when it is exported so the evaluator can select only data available at
each forecast time.

The report includes procedure and room-hour errors, empirical demand-band
coverage, and historical detection of days with demand above capacity. It
calibrates bands on target dates before `--calibration-end` and evaluates on
forecasts made from that date onward. Use `HCC_CALIBRATION` to publish the
optional nominal 80% demand bands with matching forecast mode, schedule and
room-hour assumptions. The report measures observed coverage separately.
Synthetic backtest results describe the demo scenario.

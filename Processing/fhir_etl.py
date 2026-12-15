"""Prepare encounter features and clinical events from bulk FHIR NDJSON."""

from pathlib import Path

from pyspark.sql import DataFrame, SparkSession, functions as F
from pyspark.sql.window import Window


_RESOURCE_SCHEMAS = {
    "Patient": "gender STRING, birthDate STRING",
    "Encounter": (
        "subject STRUCT<reference: STRING>, "
        "`class` STRUCT<code: STRING>, "
        "`type` ARRAY<STRUCT<coding: ARRAY<STRUCT<code: STRING, display: STRING>>>>, "
        "period STRUCT<start: STRING, end: STRING>"
    ),
    "Condition": "subject STRUCT<reference: STRING>, recordedDate STRING",
    "Procedure": "encounter STRUCT<reference: STRING>, performedPeriod STRUCT<start: STRING>",
    "MedicationRequest": "encounter STRUCT<reference: STRING>, authoredOn STRING",
}


def _read_resource(spark: SparkSession, root: str, resource: str) -> DataFrame:
    schema = f"id STRING, resourceType STRING, {_RESOURCE_SCHEMAS[resource]}"
    pattern = f"{resource}-*.ndjson"
    records = (
        spark.read.schema(schema)
        .option("mode", "FAILFAST")
        .option("pathGlobFilter", pattern)
        .json(root or "/")
    )
    if not records.inputFiles():
        raise ValueError(f"FHIR export is missing {pattern}")
    if resource in ("Patient", "Encounter") and records.isEmpty():
        raise ValueError(f"FHIR export contains no {resource} records")

    # Enforce one source record per ID so joins cannot multiply encounter rows.
    identity_errors = (
        records.groupBy("id")
        .agg(
            F.count("*").alias("record_count"),
            F.max(F.col("resourceType").isNotNull() & (F.col("resourceType") != resource)).alias("wrong_type"),
        )
        .filter(
            F.col("id").isNull()
            | F.col("id").rlike(r"^\s*$")
            | (F.col("record_count") > 1)
            | F.col("wrong_type")
        )
    )
    if identity_errors.limit(1).count():
        raise ValueError(f"{resource} contains a missing or duplicate ID or a mismatched resource type")
    return records


def prepare_fhir(spark: SparkSession, raw_path: str | Path) -> tuple[DataFrame, DataFrame]:
    """Build the original modeling tables from a complete Synthea bulk export.

    Every resource must have at least one matching input file. The three
    clinical resource exports may be empty. The caller owns the session
    and is responsible for writing both tables after this transformation.
    """
    root = str(raw_path).rstrip("/")
    if not root and str(raw_path) != "/":
        raise ValueError("A directory of FHIR NDJSON files is required")

    patients = _read_resource(spark, root, "Patient")
    encounters = _read_resource(spark, root, "Encounter")
    conditions = _read_resource(spark, root, "Condition")
    procedures = _read_resource(spark, root, "Procedure")
    medications = _read_resource(spark, root, "MedicationRequest")

    # Encounter type and coding arrays may be absent or empty.
    detailed_type = F.get(F.get(F.col("type"), 0).getField("coding"), 0)

    patient_data = patients.select(
        F.col("id").alias("patient_id"),
        "gender",
        F.to_date("birthDate").alias("birth_date"),
    )

    encounter_data = encounters.select(
        F.col("id").alias("encounter_id"),
        F.regexp_extract("subject.reference", r"([^/]+)$", 1).alias("patient_id"),
        F.col("class.code").alias("encounter_type"),
        detailed_type.getField("code").alias("detailed_type_code"),
        detailed_type.getField("display").alias("detailed_type"),
        F.to_timestamp("period.start").alias("encounter_start"),
        F.to_timestamp("period.end").alias("encounter_end"),
    )

    condition_data = conditions.select(
        F.col("id").alias("condition_id"),
        F.regexp_extract("subject.reference", r"([^/]+)$", 1).alias("patient_id"),
        F.to_timestamp("recordedDate").alias("condition_time"),
    )

    procedure_data = procedures.select(
        F.col("id").alias("procedure_id"),
        F.regexp_extract("encounter.reference", r"([^/]+)$", 1).alias("encounter_id"),
        F.to_timestamp("performedPeriod.start").alias("event_time"),
    )

    medication_data = medications.select(
        F.col("id").alias("medication_id"),
        F.regexp_extract("encounter.reference", r"([^/]+)$", 1).alias("encounter_id"),
        F.to_timestamp("authoredOn").alias("event_time"),
    )

    procedure_counts = procedure_data.groupBy("encounter_id").agg(
        F.countDistinct("procedure_id").alias("procedures")
    )

    medication_counts = medication_data.groupBy("encounter_id").agg(
        F.countDistinct("medication_id").alias("medications")
    )

    encounter_workload = (
        encounter_data
        .join(patient_data, "patient_id", "left")
        .join(procedure_counts, "encounter_id", "left")
        .join(medication_counts, "encounter_id", "left")
        .fillna(0, subset=["procedures", "medications"])
        .withColumn("age", F.floor(F.months_between("encounter_start", "birth_date") / 12))
        .withColumn("encounter_year", F.year("encounter_start"))
    )

    condition_counts = (
        encounter_data.alias("visit")
        .join(
            condition_data.alias("condition"),
            (F.col("visit.patient_id") == F.col("condition.patient_id"))
            & (F.col("condition.condition_time") < F.col("visit.encounter_start")),
            "left",
        )
        .groupBy("visit.encounter_id")
        .agg(F.countDistinct("condition.condition_id").alias("known_condition_count"))
    )

    previous_visits = (
        encounter_data.alias("current")
        .join(
            encounter_data.alias("previous"),
            (F.col("current.patient_id") == F.col("previous.patient_id"))
            & (F.col("previous.encounter_end") < F.col("current.encounter_start")),
            "inner",
        )
        .select(
            F.col("current.encounter_id").alias("encounter_id"),
            F.col("current.encounter_start").alias("prediction_time"),
            F.col("previous.encounter_id").alias("previous_encounter_id"),
            F.col("previous.encounter_end").alias("previous_encounter_end"),
        )
    )

    previous_procedures = (
        previous_visits.alias("visit")
        .join(
            procedure_data.alias("event"),
            (F.col("visit.previous_encounter_id") == F.col("event.encounter_id"))
            & (F.col("event.event_time") < F.col("visit.prediction_time")),
            "left",
        )
        .groupBy("visit.encounter_id", "visit.previous_encounter_id")
        .agg(F.countDistinct("event.procedure_id").alias("previous_procedures"))
    )

    previous_medications = (
        previous_visits.alias("visit")
        .join(
            medication_data.alias("event"),
            (F.col("visit.previous_encounter_id") == F.col("event.encounter_id"))
            & (F.col("event.event_time") < F.col("visit.prediction_time")),
            "left",
        )
        .groupBy("visit.encounter_id", "visit.previous_encounter_id")
        .agg(F.countDistinct("event.medication_id").alias("previous_medications"))
    )

    previous_workload = (
        previous_visits
        .join(previous_procedures, ["encounter_id", "previous_encounter_id"])
        .join(previous_medications, ["encounter_id", "previous_encounter_id"])
    )

    history_summary = previous_workload.groupBy("encounter_id").agg(
        F.countDistinct("previous_encounter_id").alias("previous_encounter_count"),
        F.avg("previous_procedures").alias("avg_previous_procedures"),
        F.avg("previous_medications").alias("avg_previous_medications"),
    )

    last_visit_window = Window.partitionBy("encounter_id").orderBy(
        F.desc("previous_encounter_end"), F.desc("previous_encounter_id")
    )

    last_visit = (
        previous_workload
        .withColumn("rank", F.row_number().over(last_visit_window))
        .filter(F.col("rank") == 1)
        .select(
            "encounter_id",
            F.col("previous_procedures").alias("last_encounter_procedures"),
            F.col("previous_medications").alias("last_encounter_medications"),
        )
    )

    feature_data = (
        encounter_workload
        .join(condition_counts, "encounter_id", "left")
        .join(history_summary, "encounter_id", "left")
        .join(last_visit, "encounter_id", "left")
        .fillna(0, subset=[
            "known_condition_count",
            "previous_encounter_count",
            "avg_previous_procedures",
            "avg_previous_medications",
            "last_encounter_procedures",
            "last_encounter_medications",
        ])
        .withColumn(
            "has_previous_completed_encounter",
            F.when(F.col("previous_encounter_count") > 0, 1).otherwise(0),
        )
        .select(
            "encounter_id", "patient_id", "encounter_start", "encounter_end",
            "encounter_year", "age", "gender", "encounter_type",
            "detailed_type_code", "detailed_type", "known_condition_count",
            "previous_encounter_count", "avg_previous_procedures",
            "avg_previous_medications", "last_encounter_procedures",
            "last_encounter_medications", "has_previous_completed_encounter",
            "procedures", "medications",
        )
    )

    clinical_events = (
        procedure_data.select(
            "encounter_id", F.col("procedure_id").alias("event_id"),
            F.lit("procedure").alias("event_type"), "event_time",
        )
        .unionByName(
            medication_data.select(
                "encounter_id", F.col("medication_id").alias("event_id"),
                F.lit("medication").alias("event_type"), "event_time",
            )
        )
    )

    return feature_data, clinical_events

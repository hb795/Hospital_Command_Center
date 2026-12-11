"""Score scheduled visits with the saved Spark procedure-workload model."""

from __future__ import annotations

import os
import sys
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING

from .forecast import MODEL_PATH

if TYPE_CHECKING:
    from pyspark.ml import PipelineModel
    from pyspark.sql import SparkSession


DEFAULT_SPARK_MASTER = "local[2]"

_CATEGORICAL_FEATURES = ("gender", "encounter_type", "detailed_type_code")
_NUMERIC_FEATURES = (
    "age",
    "known_condition_count",
    "previous_encounter_count",
    "avg_previous_procedures",
    "avg_previous_medications",
    "last_encounter_procedures",
    "last_encounter_medications",
    "has_previous_completed_encounter",
)
_SCHEMA = ", ".join(
    ["_row_index long"]
    + [f"{feature} string" for feature in _CATEGORICAL_FEATURES]
    + [f"{feature} double" for feature in _NUMERIC_FEATURES]
)


def start_spark(master: str, *, s3a: bool = False) -> SparkSession:
    from pyspark.sql import SparkSession

    if master == "local" or master.startswith("local["):
        os.environ.setdefault("PYSPARK_PYTHON", sys.executable)

    builder = (
        SparkSession.builder.master(master)
        .appName("HospitalCommandCenterDailyPipeline")
        .config("spark.sql.session.timeZone", "UTC")
    )
    if s3a:
        builder = builder.config("spark.jars.packages", "org.apache.hadoop:hadoop-aws:3.5.0")
    return builder.getOrCreate()


class ProcedureScorer:
    """Load the procedure model once, with a new or shared Spark session."""

    def __init__(
        self, model_path: Path = MODEL_PATH, master: str = DEFAULT_SPARK_MASTER,
        *, spark: SparkSession | None = None,
    ) -> None:
        self._model_path = Path(model_path)
        self._master = master
        self._shared_spark = spark
        self._spark: SparkSession | None = None
        self._model: PipelineModel | None = None

    def __enter__(self) -> ProcedureScorer:
        from pyspark.ml import PipelineModel

        self._spark = self._shared_spark if self._shared_spark is not None else start_spark(self._master)
        try:
            self._model = PipelineModel.load(str(self._model_path.resolve()))
        except BaseException:
            self._stop()
            raise
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self._stop()

    def _stop(self) -> None:
        spark = self._spark
        self._spark = None
        self._model = None
        if spark is not None and self._shared_spark is None:
            spark.stop()

    def predict(self, rows: list[dict]) -> list[float]:
        """Return one nonnegative procedure prediction per input row, in order."""
        if not rows:
            return []
        if self._spark is None or self._model is None:
            raise RuntimeError("Use ProcedureScorer as a context manager before scoring.")

        # An appointment can appear in more than one backtest fold.
        inputs = [
            (
                index,
                *(row[feature] for feature in _CATEGORICAL_FEATURES),
                *(float(row[feature]) for feature in _NUMERIC_FEATURES),
            )
            for index, row in enumerate(rows)
        ]
        frame = self._spark.createDataFrame(inputs, schema=_SCHEMA)
        scored = self._model.transform(frame).select("_row_index", "prediction")
        results = scored.orderBy("_row_index").collect()
        if len(results) != len(rows):
            raise ValueError("The procedure model did not return one prediction per input row.")

        predictions = []
        for result in results:
            prediction = result.prediction
            if prediction is None or not isfinite(prediction):
                raise ValueError(f"Invalid procedure prediction at input row {result._row_index + 1}.")
            predictions.append(max(0.0, float(prediction)))
        return predictions

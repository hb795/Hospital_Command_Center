FROM python:3.12-slim-bookworm AS base
WORKDIR /app
ENV PYTHONUNBUFFERED=1

FROM base AS scheduler
RUN apt-get update && apt-get install -y --no-install-recommends openjdk-17-jre-headless tzdata \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pyspark==4.3.0
ENV SPARK_LOCAL_IP=127.0.0.1
COPY capacity_forecast capacity_forecast
COPY Processing/fhir_etl.py Processing/fhir_etl.py
COPY data/processed/models/procedures data/processed/models/procedures
COPY data/processed/dashboard/command_center.json data/processed/dashboard/command_center.json
CMD ["python", "-m", "capacity_forecast", "schedule"]

FROM base AS dashboard
COPY Dashboard/requirements.txt Dashboard/requirements.txt
RUN pip install --no-cache-dir -r Dashboard/requirements.txt
COPY Dashboard/*.py Dashboard/
COPY data/processed/dashboard/command_center.json data/processed/dashboard/command_center.json
CMD ["streamlit", "run", "Dashboard/command_center_app.py", "--server.address=0.0.0.0"]

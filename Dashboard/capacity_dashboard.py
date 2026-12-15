"""Display the aggregate seven-day outpatient procedure room forecast."""

import json
import math
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FORECAST = Path("data/runtime/capacity_forecast.json")
STALE_AFTER = timedelta(hours=26)
DAY_FIELDS = ("appointments", "predicted_procedures", "demand_hours", "available_hours", "gap_hours")
BAND_FIELDS = ("lower_demand_hours", "upper_demand_hours")


def parse_timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("Timestamp requires a UTC offset")
    return parsed


def read_forecast(path):
    forecast = json.loads(path.read_text(encoding="utf-8"))
    if forecast["schema_version"] != 1 or forecast["mode"] not in ("demo", "appointments"):
        raise ValueError("Unsupported capacity forecast")
    forecast["timezone"] = ZoneInfo(forecast["timezone"])
    for field in ("generated_at", "as_of"):
        forecast[field] = parse_timestamp(forecast[field])
    if forecast.get("input_updated_at") is not None:
        forecast["input_updated_at"] = parse_timestamp(forecast["input_updated_at"])
    if not isinstance(forecast["resource_name"], str) or not forecast["resource_name"].strip():
        raise ValueError("A resource name is required")
    minutes = forecast["minutes_per_procedure"]
    if type(minutes) not in (int, float) or not math.isfinite(minutes) or minutes <= 0:
        raise ValueError("Minutes per procedure must be positive")

    dates = [date.fromisoformat(day["date"]) for day in forecast["days"]]
    if len(dates) != 7 or any(current - previous != timedelta(days=1) for previous, current in zip(dates, dates[1:])):
        raise ValueError("A forecast must contain seven consecutive dates")
    for day in forecast["days"]:
        if type(day["appointments"]) is not int:
            raise ValueError("Appointments must be a whole number")
        for field in DAY_FIELDS:
            value = day[field]
            if type(value) not in (int, float) or not math.isfinite(value) or (field != "gap_hours" and value < 0):
                raise ValueError("Invalid daily forecast value")

    days = pd.DataFrame(forecast["days"], columns=DAY_FIELDS)
    days.insert(0, "date", dates)
    days["shortage_hours"] = days["gap_hours"].clip(lower=0)
    bands = [tuple(day.get(field) for field in BAND_FIELDS) for day in forecast["days"]]
    if all(
        all(type(bound) in (int, float) and math.isfinite(bound) for bound in (lower, upper))
        and 0 <= lower <= upper for lower, upper in bands
    ):
        days[list(BAND_FIELDS)] = bands
    return forecast, days


def read_status(path):
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
        if status["state"] not in ("ok", "failed"):
            raise ValueError("Unknown forecast refresh status")
        status["attempted_at"] = parse_timestamp(status["attempted_at"])
        return status
    except FileNotFoundError:
        return None


def format_timestamp(timestamp, tz):
    return timestamp.astimezone(tz).strftime("%b %d, %Y at %I:%M %p %Z")


def capacity_chart(days):
    chart = go.Figure()
    if "lower_demand_hours" in days:
        for field, visible in zip(BAND_FIELDS, (False, True)):
            chart.add_scatter(
                x=days["date"], y=days[field], name="Nominal 80% demand range", mode="lines",
                line=dict(width=0), fill="tonexty" if visible else None, fillcolor="rgba(217, 119, 6, 0.18)",
                showlegend=visible, hoverinfo="skip",
            )
    for column, label, color in (
        ("demand_hours", "Forecast demand", "#d97706"),
        ("available_hours", "Available room hours", "#0284c7"),
    ):
        chart.add_bar(
            x=days["date"], y=days[column], name=label, marker_color=color,
            hovertemplate="%{x|%a, %b %d}<br>%{y:.1f} hours",
        )
    chart.update_xaxes(tickmode="array", tickvals=days["date"], tickformat="%a<br>%b %d")
    chart.update_yaxes(title_text="Room hours", rangemode="tozero")
    chart.update_layout(barmode="group", height=340, margin=dict(l=0, r=0, t=5, b=0), legend=dict(orientation="h"))
    return chart


@st.fragment(run_every=60)
def render_capacity_dashboard():
    st.header("Outpatient Capacity Forecast")
    path = REPO_ROOT / Path(os.environ.get("HCC_FORECAST_OUTPUT") or DEFAULT_FORECAST).expanduser()
    status = None
    try:
        status = read_status(path.with_name(f"{path.name}.status.json"))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        st.warning("Forecast refresh status is unavailable.")

    try:
        forecast, days = read_forecast(path)
    except FileNotFoundError:
        if status and status["state"] == "failed":
            st.error("The latest forecast refresh failed. No forecast is available yet.")
        else:
            st.info("The first scheduled forecast is pending.")
        return
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        st.error("The capacity forecast could not be read. Check again after the next scheduled refresh.")
        return

    generated = forecast["generated_at"]
    tz = forecast["timezone"]
    if datetime.now(timezone.utc) - generated > STALE_AFTER:
        st.warning("This forecast is more than 26 hours old. Room demand and availability may have changed.")
    if status and status["state"] == "failed" and status["attempted_at"] >= generated:
        attempted = format_timestamp(status["attempted_at"], tz)
        st.warning(f"The forecast refresh attempted on {attempted} failed. Showing the latest available forecast.")

    st.subheader(forecast["resource_name"])
    st.caption(f"Forecast as of {format_timestamp(forecast['as_of'], tz)} · Generated {format_timestamp(generated, tz)}")
    if forecast["mode"] == "demo":
        assumptions = "simulated appointments and room hours" if forecast.get("capacity_is_simulated") else "simulated appointments"
        st.info(f"Demo forecast based on {assumptions}.")
    elif forecast.get("input_updated_at") is not None:
        st.caption(f"Appointment feed updated {format_timestamp(forecast['input_updated_at'], tz)}.")
    if forecast["mode"] == "appointments" and forecast.get("capacity_is_simulated"):
        st.warning("Room availability in this forecast uses simulated hours.")
    first_day, last_day = days["date"].iloc[[0, -1]]
    st.markdown(f"**{first_day:%b %d, %Y} to {last_day:%b %d, %Y}**")
    demand, available, shortage = st.columns(3)
    demand.metric("Forecast demand", f"{days['demand_hours'].sum():.1f} h")
    available.metric("Available room hours", f"{days['available_hours'].sum():.1f} h")
    shortage.metric("Estimated shortage", f"{days['shortage_hours'].sum():.1f} h")

    st.plotly_chart(capacity_chart(days), config={"displayModeBar": False})
    daily = pd.DataFrame({
        "Date": days["date"].map(lambda day: day.strftime("%a, %b %d")),
        "Appointments": days["appointments"],
        "Forecast procedures": days["predicted_procedures"],
        "Demand (h)": days["demand_hours"],
        "Available (h)": days["available_hours"],
        "Shortage (h)": days["shortage_hours"],
    })
    if "lower_demand_hours" in days:
        daily["Nominal 80% demand range (h)"] = [
            f"{lower:.1f}–{upper:.1f}" for lower, upper in zip(days["lower_demand_hours"], days["upper_demand_hours"])
        ]
    st.dataframe(daily, hide_index=True, column_config={
        column: st.column_config.NumberColumn(format="%.1f")
        for column in ("Forecast procedures", "Demand (h)", "Available (h)", "Shortage (h)")
    })
    st.caption(
        f"Demand assumes {forecast['minutes_per_procedure']:g} minutes of room time per procedure. "
        "Available hours use the configured daily capacity. Estimated shortage adds up the hours above capacity on each day."
    )

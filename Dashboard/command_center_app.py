"""Show the outpatient capacity forecast and the historical timeline replay."""

import json
import time
from datetime import timedelta
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from capacity_dashboard import render_capacity_dashboard

DATA_FILE = Path(__file__).parent.parent / "data" / "processed" / "dashboard" / "command_center.json"
SECONDS_PER_EVENT = 2   # how often a new event appears while playing
ICON = {"Normal": "🟢", "Unusually High": "🔴", "Unusually Low": "🔵"}
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

st.set_page_config(page_title="Hospital Command Center", layout="wide")
st.title("Hospital Command Center")
view = st.radio("View", ("Capacity Forecast", "Historical Replay"), horizontal=True, label_visibility="collapsed")
if view == "Capacity Forecast":
    if st.session_state.get("playing"):
        st.session_state.playing = False
    render_capacity_dashboard()
    st.stop()


def short_date(day):
    return f"{day:%a, %b} {day.day}"   # for example "Mon, Feb 1"

def visit_name(visit_type):
    name = visit_type.replace(" (procedure)", "")
    return name.replace("Administration of vaccine to produce active immunity", "Vaccination")

# ---------- 1. Load the data (only once) ----------

@st.cache_data
def load_data():
    with open(DATA_FILE) as file:
        data = json.load(file)

    appointments = pd.DataFrame(data["appointments"])
    for column in ["start", "end", "day", "week_start", "month_start"]:
        appointments[column] = pd.to_datetime(appointments[column])
    appointments["patient"] = appointments["patient_id"].str[:5]
    appointments["visit"] = appointments["detailed_type"].map(visit_name)

    events = pd.DataFrame(data["events"])   # already sorted by time
    events["time"] = pd.to_datetime(events["time"])

    weeks = pd.DataFrame(data["weeks"])
    weeks["week_start"] = pd.to_datetime(weeks["week_start"])
    weeks["complete_at"] = pd.to_datetime(weeks["complete_at"])

    months = pd.DataFrame(data["months"])
    months["month_start"] = pd.to_datetime(months["month_start"])

    return data, appointments, events, weeks, months

data, appointments, events, weeks, months = load_data()
replay_start = pd.Timestamp(data["simulation_start"])
week_starts = list(weeks["week_start"])

# ---------- 2. The replay: show one more event each time ----------

def go_to_day(day):
    # Jump to midnight at the start of a day, with every earlier event already shown.
    st.session_state.day = day
    st.session_state.week = day - timedelta(days=day.weekday())   # Monday of that week
    st.session_state.clock = day
    st.session_state.shown = int((events["time"] < day).sum())     # how many events are shown
    st.session_state.playing = False

if "clock" not in st.session_state:
    go_to_day(replay_start)
elif "day" not in st.session_state:
    # Restore the selectors after Streamlit removes their state on the forecast view.
    day = st.session_state.clock.normalize()
    st.session_state.day = day
    st.session_state.week = day - timedelta(days=day.weekday())

def events_left_today():
    # True if the selected day still has events that are not shown yet.
    next_index = st.session_state.shown
    end_of_day = st.session_state.day + timedelta(days=1)
    return next_index < len(events) and events["time"][next_index] < end_of_day

if st.session_state.playing and events_left_today():
    # Show the next event of the day.
    next_index = st.session_state.shown
    st.session_state.shown += 1
    st.session_state.clock = events["time"][next_index]

if not events_left_today():
    st.session_state.playing = False   # all of today's events are shown: stop here

clock = st.session_state.clock

# ---------- 3. Each patient's status, from the events shown so far ----------

happened = events.iloc[:st.session_state.shown]

def count_events(kind):
    # How many events of this kind each appointment has had so far.
    return happened[happened["type"] == kind]["encounter_id"].value_counts()

patients = appointments.copy()
patients["arrived"] = patients["encounter_id"].isin(count_events("arrival").index)
patients["completed"] = patients["encounter_id"].isin(count_events("completion").index)
patients["procedures_so_far"] = patients["encounter_id"].map(count_events("procedure")).fillna(0).astype(int)
patients["medications_so_far"] = patients["encounter_id"].map(count_events("medication")).fillna(0).astype(int)

today = patients[patients["day"] == clock.normalize()]
week_start = clock.normalize() - timedelta(days=clock.weekday())
this_week = patients[patients["week_start"] == week_start]

# ---------- 4. Controls ----------

def week_label(week):
    return f"Week of {short_date(week)}, {week.year}"

def day_label(day):
    count = (appointments["day"] == day).sum()
    label = f"{short_date(day)} · {count} appt" if count == 1 else f"{short_date(day)} · {count} appts"
    for checked_week in weeks[weeks["complete_at"].dt.normalize() == day]["week_start"]:
        label += f" · ✓ checks week of {checked_week:%b} {checked_week.day}"
    return label

def picked_week():
    go_to_day(st.session_state.week)

def picked_day():
    go_to_day(st.session_state.day)

def play_or_pause():
    st.session_state.playing = not st.session_state.playing

with st.container(border=True):
    st.subheader(f"{clock:%A, %B} {clock.day}, {clock.year} · {clock:%H:%M}")
    week_column, day_column, button_column = st.columns([0.3, 0.45, 0.25])
    week_column.selectbox("Week", week_starts, key="week", format_func=week_label, on_change=picked_week)
    days = [st.session_state.week + timedelta(days=i) for i in range(7)]
    day_column.selectbox("Day", days, key="day", format_func=day_label, on_change=picked_day)
    button_column.write("")
    if not events_left_today():
        button_column.button("✓ All events shown", disabled=True)   # pick another day to play more
    else:
        button_column.button("❚❚ Pause" if st.session_state.playing else "▶ Play day", type="primary", on_click=play_or_pause)

# ---------- 5. Today's operations (with live activity) and today's patients ----------

MESSAGES = {
    "arrival": "Patient {patient} arrived ({visit})",
    "procedure": "Procedure for {patient}",
    "medication": "Medication request for {patient}",
    "completion": "Visit completed for {patient}",
}

def workload_text(row, actual, predicted):
    # "actual of ~predicted", shown once the patient has arrived (for example "0 of ~0.6")
    if not row["arrived"]:
        return "–"
    return f"{row[actual]} of ~{row[predicted]:.1f}"

def status_text(row):
    if row["completed"]:
        return "🟢 Completed"
    if row["arrived"]:
        return "🔵 Arrived"
    return "⚪ Scheduled"

left, right = st.columns([0.45, 0.55])

with left.container(border=True, height=480):
    st.markdown("**TODAY'S OPERATIONS**")
    counts = st.columns(3)
    counts[0].metric("Scheduled", len(today))
    counts[1].metric("Arrived", int(today["arrived"].sum()))
    counts[2].metric("Completed", int(today["completed"].sum()))

    st.markdown("**Live activity**")
    todays_events = happened[happened["time"] >= clock.normalize()]
    todays_events = todays_events.merge(appointments[["encounter_id", "patient", "visit"]], on="encounter_id")
    if len(todays_events) == 0:
        st.caption("Nothing yet today. Press Play to start the day.")
    else:
        activity = pd.DataFrame({
            "Time": todays_events["time"].dt.strftime("%H:%M"),
            "Activity": [MESSAGES[row["type"]].format(patient=row["patient"], visit=row["visit"]) for _, row in todays_events.iterrows()],
        })
        # Oldest first, like a log. Only the latest 5 rows fit, so the newest row is always visible.
        if len(activity) > 5:
            st.caption(f"Showing the latest 5 of {len(activity)} events today.")
        st.dataframe(activity.tail(5), hide_index=True)

with right.container(border=True, height=480):
    st.markdown("**TODAY'S PATIENTS** (workload shows actual so far of ~predicted)")
    if len(today) == 0:
        st.write("No appointments today.")
    else:
        st.dataframe(pd.DataFrame({
            "Time": today["start"].dt.strftime("%H:%M"),
            "Patient": today["patient"],
            "Visit type": today["visit"],
            "Procedures": [workload_text(row, "procedures_so_far", "predicted_procedures") for _, row in today.iterrows()],
            "Medication requests": [workload_text(row, "medications_so_far", "predicted_medications") for _, row in today.iterrows()],
            "Status": [status_text(row) for _, row in today.iterrows()],
        }), hide_index=True)

# ---------- 6. This week and the anomaly check ----------

def week_chart():
    # Predicted vs actual for each day of the week. Actual bars fill in as days are played.
    days = [week_start + timedelta(days=i) for i in range(7)]
    chart = go.Figure()
    for kind, label, colors in [("procedures", "Procedures", ("#cbd5e1", "#f59e0b")),
                                ("medications", "Medication requests", ("#94a3b8", "#0ea5e9"))]:
        predicted = [this_week[this_week["day"] == day][f"predicted_{kind}"].sum() for day in days]
        actual = [this_week[this_week["day"] == day][f"{kind}_so_far"].sum() if day <= clock else None for day in days]
        chart.add_trace(go.Bar(name=f"{label}: predicted", x=DAY_NAMES, y=predicted, marker_color=colors[0]))
        chart.add_trace(go.Bar(name=f"{label}: actual", x=DAY_NAMES, y=actual, marker_color=colors[1]))
    chart.update_layout(barmode="group", height=360, margin=dict(t=10, b=10), legend=dict(orientation="h", y=-0.15))
    return chart

def result_card(column, week, label, kind, status_column, limits):
    # A card split in half: the week's actual count next to the predicted count.
    actual = week[f"actual_{kind}"]
    forecast = week[f"predicted_{kind}"]
    status = week[status_column]
    arrow_color = {"Normal": "off", "Unusually High": "inverse", "Unusually Low": "normal"}[status]   # red = unusual
    card = column.container(border=True)
    card.markdown(f"**{label}**")
    actual_half, predicted_half = card.columns(2)
    actual_half.metric("Actual", actual, delta=f"{actual - forecast:+.1f}", delta_color=arrow_color)
    predicted_half.metric("Predicted", f"{forecast:.1f}")
    column.markdown(f"{ICON[status]} {status}")
    column.caption(f"Normal range: {limits['lower_threshold']:+.1f} to {limits['upper_threshold']:+.1f} from predicted.")

def main_causes(week, label, kind, status):
    # For an unusual result: the 3 visits furthest from their prediction.
    if status == "Normal":
        return
    visits = appointments[appointments["week_start"] == week["week_start"]].copy()
    visits["difference"] = visits[kind] - visits[f"predicted_{kind}"]
    visits = visits.sort_values("difference", ascending=(status == "Unusually Low")).head(3)
    st.markdown(f"**Main causes of {status.lower()} {label.lower()}**")
    st.dataframe(pd.DataFrame({
        "Visit": visits["visit"],
        "Day": visits["start"].map(short_date),
        "Actual": visits[kind],
        "Predicted": visits[f"predicted_{kind}"].round(1),
    }), hide_index=True)

left, right = st.columns([0.55, 0.45])

with left.container(border=True):
    st.markdown(f"**THIS WEEK** (week of {short_date(week_start)}): predicted vs actual by day")
    st.plotly_chart(week_chart())

with right.container(border=True):
    st.markdown("**WEEKLY ANOMALY CHECK**")
    ended = weeks["week_start"] + timedelta(days=7) <= clock
    for waiting_week in weeks[ended & (weeks["complete_at"] > clock)]["week_start"]:
        st.caption(f"Week of {short_date(waiting_week)} has ended. It will be checked once its last care records come in.")

    done = weeks[weeks["complete_at"] <= clock]
    if len(done) == 0:
        st.write("No completed weeks yet.")
    else:
        week = done.iloc[-1]   # the latest completed week
        st.markdown(f"Week of **{short_date(week['week_start'])}**")
        procedures_card, medications_card = st.columns(2)
        result_card(procedures_card, week, "Procedures", "procedures", "procedure_status", data["thresholds"]["procedures"])
        result_card(medications_card, week, "Medication requests", "medications", "medication_status", data["thresholds"]["medications"])
        main_causes(week, "Procedures", "procedures", week["procedure_status"])
        main_causes(week, "Medication requests", "medications", week["medication_status"])

# ---------- 7. Monthly medication requests: a seasonal graph ----------

def actual_so_far(month):
    if month["upcoming"] or month["month_start"] > clock:
        return None                                    # not started yet
    if month["month_start"] < replay_start:
        return month["actual_medications"]             # before the replay: full count
    return patients[patients["month_start"] == month["month_start"]]["medications_so_far"].sum()

def month_row(year, month_number):
    # The row of the months table for one month, or None if it is not in the data.
    rows = months[months["month_start"] == pd.Timestamp(year, month_number, 1)]
    return rows.iloc[0] if len(rows) > 0 else None

def seasonal_chart(next_month):
    # Two lines across Jan to Dec: last year (= this year's forecast) and this year's actual so far.
    last_year, this_year = [], []
    for month_number in range(1, 13):
        last = month_row(clock.year - 1, month_number)
        this = month_row(clock.year, month_number)
        last_year.append(last["actual_medications"] if last is not None else None)
        this_year.append(actual_so_far(this) if this is not None else None)

    chart = go.Figure()
    chart.add_trace(go.Scatter(x=MONTH_NAMES, y=last_year, name=f"Last year, {clock.year - 1} (forecast)",
                               mode="lines+markers", line=dict(color="#94a3b8", dash="dash", width=2)))
    chart.add_trace(go.Scatter(x=MONTH_NAMES, y=this_year, name=f"This year, {clock.year} (actual)",
                               mode="lines+markers", line=dict(color="#f59e0b", width=3)))
    if next_month is not None and next_month["month_start"].year == clock.year:   # in December, next month is next year
        forecast = next_month["seasonal_naive_medications"]
        chart.add_trace(go.Scatter(x=[next_month["month_start"].strftime("%b")], y=[forecast], name="Next month's forecast",
                                   mode="markers+text", text=[f"Next: {forecast:.0f}"], textposition="top center",
                                   marker=dict(symbol="star", size=16, color="#f59e0b")))
    chart.update_yaxes(rangemode="tozero")
    chart.update_layout(height=340, margin=dict(t=10, b=10), legend=dict(orientation="h", y=-0.15))
    return chart

with st.container(border=True):
    st.markdown("**MONTHLY MEDICATION REQUESTS** (seasonal naive: each month's forecast is the same month last year)")
    position = months.index[months["month_start"] == clock.to_period("M").to_timestamp()][0]
    this_month = months.loc[position]
    next_month = months.loc[position + 1] if position + 1 < len(months) else None
    text = f"{this_month['label']}: forecast **{this_month['seasonal_naive_medications']:.0f}**, actual so far **{actual_so_far(this_month)}**"
    if next_month is not None:
        text += f" · Next month, {next_month['label']}: forecast **{next_month['seasonal_naive_medications']:.0f}**"
    st.markdown(text)
    st.plotly_chart(seasonal_chart(next_month))
    st.caption("Requests repeat each year because patients come back for their yearly check-up in the same month, "
               "with a similar list of medications. So the same month last year is a good forecast.")

# ---------- 8. Keep playing: wait, then show the next event ----------

if st.session_state.playing:
    time.sleep(SECONDS_PER_EVENT)
    st.rerun()

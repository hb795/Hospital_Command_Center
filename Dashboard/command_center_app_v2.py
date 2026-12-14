"""Independent, English-language dashboard with explicit replay and reporting periods."""

import json
from html import escape
import time
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

DATA_FILE = Path(__file__).parent.parent / "data" / "processed" / "dashboard" / "command_center.json"
SECONDS_PER_EVENT = 2   # how often a new event appears while playing

st.set_page_config(page_title="Hospital Command Center", layout="wide")
st.markdown(Path(__file__).with_name('dashboard_v2.css').read_text(), unsafe_allow_html=True)

def style_chart(fig):
    fig.update_layout(template='plotly_dark', paper_bgcolor='rgba(0,0,0,0)',
                      plot_bgcolor='rgba(0,0,0,0)', font=dict(family='Arial, sans-serif', color='#b9ccdf', size=14),
                      hoverlabel=dict(bgcolor='#12263b', font_color='#edf7ff', font_family='Arial, sans-serif'))
    fig.update_xaxes(showgrid=False, linecolor='#2a4055', tickfont=dict(size=13))
    fig.update_yaxes(gridcolor='#203247', zerolinecolor='#304b62')
    return fig


def section_header(title, dates=''):
    date_tag = f'<span class="section-date">{escape(dates)}</span>' if dates else ''
    st.markdown(f'<div class="section-heading"><h2>{escape(title)}</h2>{date_tag}</div>', unsafe_allow_html=True)

def date_range(start, end):
    return f'{start:%Y/%m/%d} – {end:%Y/%m/%d}'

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
START = pd.Timestamp(data['simulation_start'])
END = pd.Timestamp(data['simulation_end'])
BLUE, GRAY = '#38bdf8', '#94a3b8'
WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
STATUS = {'Normal': 'Within expected range', 'Unusually High': 'Above expected range', 'Unusually Low': 'Below expected range'}
# Reporting cohorts follow appointment dates, even when care is recorded later.
last_event = events.groupby('encounter_id')['time'].max()
appointments['last_record'] = appointments['encounter_id'].map(last_event)

def reset_day():
    day = pd.Timestamp(st.session_state.selected_day)
    st.session_state.clock = day
    st.session_state.shown = int((events['time'] < day).sum())
    st.session_state.playing = False

def day_end():
    return pd.Timestamp(st.session_state.selected_day) + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)

def advance():
    index = st.session_state.shown
    if index < len(events) and events.iloc[index]['time'] <= day_end():
        st.session_state.clock = events.iloc[index]['time']
        st.session_state.shown += 1
    else:
        finish_day()

def finish_day():
    st.session_state.clock = day_end()
    st.session_state.shown = int((events['time'] <= day_end()).sum())
    st.session_state.playing = False

def toggle_play():
    st.session_state.playing = not st.session_state.playing

def change_view():
    if st.session_state.view_mode == 'End-of-day overview':
        finish_day()
    else:
        reset_day()

if 'selected_day' not in st.session_state:
    st.session_state.selected_day = appointments['day'].min().date()
if st.session_state.get('view_mode') not in ['End-of-day overview', 'Event replay']:
    st.session_state.view_mode = 'End-of-day overview'
    finish_day()

brand, date_control, mode_control = st.columns([2.4, 1, 1.5], vertical_alignment='center')
with brand:
    st.markdown("""<div class="command-hero">
<h1>Hospital Command Center</h1><span class="command-badge">HISTORICAL DEMO · 2021/02 — 2022/07</span></div>""", unsafe_allow_html=True)
with date_control:
    st.date_input('Reporting date', min_value=START.date(), max_value=(END - pd.Timedelta(days=1)).date(),
                  key='selected_day', on_change=change_view)
with mode_control:
    st.radio('View', ['End-of-day overview', 'Event replay'], key='view_mode', horizontal=True, on_change=change_view)
with st.container():
    if st.session_state.view_mode == 'Event replay':
        with st.expander('Replay controls', expanded=True):
            controls = st.columns(4)
            controls[0].button('Pause' if st.session_state.playing else '▶ Play', on_click=toggle_play,
                               disabled=st.session_state.clock >= day_end(), width='stretch')
            controls[1].button('Next event', on_click=advance,
                               disabled=st.session_state.clock >= day_end() or st.session_state.playing, width='stretch')
            controls[2].button('Skip to day end', on_click=finish_day, width='stretch')
            controls[3].button('Restart day', on_click=reset_day, width='stretch')

if st.session_state.playing:
    advance()
clock = st.session_state.clock
selected = pd.Timestamp(st.session_state.selected_day)
happened = events.iloc[:st.session_state.shown]
patients = appointments.copy()
for kind, column in [('arrival', 'arrived'), ('completion', 'completed')]:
    patients[column] = patients['encounter_id'].isin(happened.loc[happened['type'] == kind, 'encounter_id'])
for kind in ['procedure', 'medication']:
    counts = happened.loc[happened['type'] == kind, 'encounter_id'].value_counts()
    patients[f'{kind}s_so_far'] = patients['encounter_id'].map(counts).fillna(0).astype(int)
today = patients[patients['day'] == selected]
week_start = selected - pd.Timedelta(days=selected.weekday())
this_week = patients[patients['week_start'] == week_start]
ended_day = clock >= day_end()
today_events = events[(events['time'] >= selected) & (events['time'] <= day_end())]
shown_today = happened[happened['time'] >= selected]
phase = 'Day replay complete' if ended_day else ('Not started' if len(shown_today) == 0 else 'Replay in progress')
if st.session_state.view_mode == 'Event replay':
    st.caption(f'Replay time {clock:%Y-%m-%d %H:%M} · {phase} · {len(shown_today)} / {len(today_events)} events shown')
    st.progress(len(shown_today) / len(today_events) if len(today_events) else (1.0 if ended_day else 0.0))


cols = st.columns(4)
cols[0].metric('Scheduled visits', len(today))
cols[1].metric('Not yet arrived', int((~today['arrived']).sum()))
cols[2].metric('Active visits', int((today['arrived'] & ~today['completed']).sum()))
cols[3].metric('Completed visits', int(today['completed'].sum()))

left_column, main_column, right_column = st.columns([1.05, 1.8, 1.05], gap='medium')
with left_column:
    with st.container(border=True):
        section_header('Patient roster', f'{selected:%Y/%m/%d}')
        if today.empty:
            st.info('No appointments today.')
        else:
            with st.container(height=min(305, max(100, len(today) * 82)), border=False):
                for row in today.itertuples():
                    status = 'Completed' if row.completed else 'Arrived' if row.arrived else 'Scheduled'
                    st.markdown(f"""<div class="patient-row"><div class="patient-time">{row.start:%H:%M}</div>
        <div class="patient-description"><strong>{escape(row.visit)}</strong><span>Patient {escape(row.patient)}</span></div>
        <span class="patient-status {status.lower()}">{status}</span></div>""", unsafe_allow_html=True)
            with st.expander('Visit details & forecasts'):
                st.dataframe(pd.DataFrame({
                    'Time': today['start'].dt.strftime('%H:%M'),
                    'Patient ID': today['patient'],
                    'Visit type': today['visit'],
                    'Status': ['Completed' if r.completed else 'Arrived' if r.arrived else 'Scheduled' for r in today.itertuples()],
                    'Procedures · Actual': today['procedures_so_far'],
                    'Procedures · Forecast': today['predicted_procedures'].round(1),
                    'Requests · Actual': today['medications_so_far'],
                    'Requests · Forecast': today['predicted_medications'].round(1),
                }), hide_index=True, width="stretch")
    with st.container(border=True):
        section_header('Recent activity', f'{len(shown_today)} events today')
        if shown_today.empty:
            st.write('No events recorded yet.')
        else:
            log = shown_today.merge(appointments[['encounter_id', 'patient']], on='encounter_id', how='left').tail(6)
            names = {'arrival': 'Arrived', 'procedure': 'Procedure recorded', 'medication': 'Medication requested', 'completion': 'Visit completed'}
            for row in log.iloc[::-1].itertuples():
                st.markdown(f"""<div class="activity-row"><span>{row.time:%H:%M}</span><div>{names[row.type]}<small>Patient {escape(row.patient)}</small></div></div>""", unsafe_allow_html=True)

def complete_at(rows, period_end):
    last = rows['last_record'].max()
    return max(period_end, last) if pd.notna(last) else period_end

def daily_chart(kind, title):
    days = [week_start + pd.Timedelta(days=i) for i in range(7)]
    labels, predictions, actuals, states = [], [], [], []
    for day in days:
        cohort = this_week[this_week['day'] == day]
        end = day + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)
        closed = clock >= complete_at(cohort, end)
        state = 'Complete' if closed else 'Upcoming' if day > clock else 'In progress'
        labels.append(f'{WEEKDAYS[day.weekday()]}<br>{day:%m/%d}')
        predictions.append(cohort[f'predicted_{kind}'].sum())
        actuals.append(int(cohort[f'{kind}_so_far'].sum()) if day <= clock else None)
        states.append(state)
    fig = go.Figure()
    fig.add_bar(name='Full-day forecast', x=labels, y=predictions, marker_color=GRAY,
                hovertemplate='%{x}<br>Full-day forecast: %{y:.1f}<extra></extra>')
    fig.add_bar(name='Actual to date', x=labels, y=actuals, marker_color=BLUE,
                marker_pattern_shape=['' if s == 'Complete' else '/' for s in states],
                text=[str(n) if n is not None else '' for n in actuals], textposition='outside',
                hovertemplate='%{x}<br>Actual to date: %{y}<extra></extra>')
    for label, state in zip(labels, states):
        upcoming = state == 'Upcoming'
        fig.add_annotation(x=label, y=-0.33, xref='x', yref='paper', text=state,
                           showarrow=False, yanchor='top',
                           font=dict(family='Arial, sans-serif', size=11,
                                     color='#dfc28a' if upcoming else '#73cada' if state == 'In progress' else '#98aebe'),
                           bgcolor='#2a261e' if upcoming else 'rgba(0,0,0,0)',
                           bordercolor='#655439' if upcoming else 'rgba(0,0,0,0)',
                           borderwidth=1 if upcoming else 0, borderpad=3)
    fig.update_layout(barmode='group', height=330, margin=dict(t=30, b=100, l=10, r=10),
                      legend=dict(orientation='h', y=1.18), yaxis_title=title)
    fig.update_yaxes(rangemode='tozero')
    return style_chart(fig)

with main_column:
    with st.container(border=True):
        section_header('Weekly workload', date_range(week_start, week_start + pd.Timedelta(days=6)))
        procedure_tab, medication_tab = st.tabs(['Procedures', 'Medication requests'])
        with procedure_tab:
            st.plotly_chart(daily_chart('procedures', 'Procedures'), width='stretch', theme=None)
        with medication_tab:
            st.plotly_chart(daily_chart('medications', 'Medication requests'), width='stretch', theme=None)
with right_column:
    with st.container(border=True):
        done = weeks[weeks['complete_at'] <= clock]
        if done.empty:
            section_header('Completed week')
            st.info('No completed week available yet.')
        else:
            week = done.iloc[-1]
            week_end = week['week_start'] + pd.Timedelta(days=6)
            section_header('Completed week', date_range(week['week_start'], week_end))
            for kind, label, status_key in [('procedures', 'Procedures', 'procedure_status'),
                                            ('medications', 'Medication requests', 'medication_status')]:
                with st.container():
                    actual, predicted = week[f'actual_{kind}'], week[f'predicted_{kind}']
                    status = week[status_key]
                    badge_class = {'Normal': 'normal', 'Unusually High': 'high', 'Unusually Low': 'low'}[status]
                    badge_text = {'Normal': 'Within range', 'Unusually High': 'Above range', 'Unusually Low': 'Below range'}[status]
                    st.markdown(f"""<div class="review-card">
        <div class="review-heading">{label}</div>
        <span class="review-status {badge_class}">{badge_text}</span>
        <div class="review-values">
        <div><span class="review-label">Actual</span><strong>{actual:.0f}</strong></div>
        <div><span class="review-label">Forecast</span><strong>{predicted:.1f}</strong></div>
        <div><span class="review-label">Difference</span><strong>{actual - predicted:+.1f}</strong></div>
        </div></div>""", unsafe_allow_html=True)
                    if status != 'Normal':
                        with st.expander('Visits contributing the largest differences'):
                            visits = appointments[appointments['week_start'] == week['week_start']].copy()
                            visits['Difference'] = visits[kind] - visits[f'predicted_{kind}']
                            visits = visits.sort_values('Difference', ascending=status == 'Unusually Low').head(3)
                            st.dataframe(visits[['visit', kind, f'predicted_{kind}', 'Difference']].rename(columns={
                                'visit': 'Visit type', kind: 'Actual', f'predicted_{kind}': 'Forecast'}).round(1), hide_index=True)

with right_column:
    with st.container(border=True):
        section_header('Monthly requests', f'{selected:%Y/%m}')
        month_start = selected.to_period('M').to_timestamp()
        current = months[months['month_start'] == month_start].iloc[0]
        next_rows = months[months['month_start'] == month_start + pd.offsets.MonthBegin(1)]
        current_actual = int(patients.loc[patients['month_start'] == month_start, 'medications_so_far'].sum())
        next_card = ''
        if not next_rows.empty:
            following = next_rows.iloc[0]
            next_card = f"""<div class="demand-cell demand-next">
        <div class="demand-label">Next month forecast</div>
        <div class="demand-number">{following['seasonal_naive_medications']:.0f}<span>requests</span></div>
        <div class="demand-context"><span class="demand-date">{date_range(following['month_start'], following['month_start'] + pd.offsets.MonthEnd(0))}</span><span>Full month</span></div>
        </div>"""
        st.markdown(f"""<div class="demand-panel">
        <div class="demand-cell demand-primary">
        <div class="demand-label">Recorded this month</div>
        <div class="demand-number">{current_actual}<span>requests</span></div>
        <div class="demand-context"><span class="demand-date">{date_range(month_start, clock)}</span><span>Recorded through {clock:%H:%M}</span></div>
        </div>
        <div class="demand-cell demand-estimate">
        <div class="demand-label">This month forecast</div>
        <div class="demand-number">{current['seasonal_naive_medications']:.0f}<span>requests</span></div>
        <div class="demand-context"><span class="demand-date">{date_range(month_start, month_start + pd.offsets.MonthEnd(0))}</span><span>Full month</span></div>
        </div>{next_card}</div>""", unsafe_allow_html=True)

# Exclude incomplete months from the historical comparison, including late records.
history = months[(months['month_start'] < month_start) & (~months['upcoming'])].copy()
history = history[history.apply(lambda row: row['month_start'] < START or clock >= complete_at(
    patients[patients['month_start'] == row['month_start']], row['month_start'] + pd.offsets.MonthBegin(1)), axis=1)]
history = history.tail(12)
with main_column:
    with st.container(border=True):
        section_header('Medication trend')
        if history.empty:
            st.write('No complete months are available for comparison yet.')
        else:
            fig = go.Figure()
            for column, label, color, dash in [('seasonal_naive_medications', 'Forecast', GRAY, 'dash'),
                                                ('actual_medications', 'Actual', BLUE, 'solid')]:
                fig.add_scatter(x=history['month_start'].dt.strftime('%Y-%m'), y=history[column],
                                name=label, mode='lines+markers', line=dict(color=color, dash=dash),
                                hovertemplate='%{x}<br>%{y:.0f} requests<extra>%{fullData.name}</extra>')
            fig.update_layout(height=270, margin=dict(t=30, b=10, l=10, r=10),
                              legend=dict(orientation='h', y=1.18), yaxis_title='Medication request count')
            fig.update_yaxes(rangemode='tozero')
            st.plotly_chart(style_chart(fig), width="stretch", theme=None)

with st.expander('About the data & how to read this dashboard'):
    st.markdown('**Daily visits**')
    st.write('Actuals count procedures and medication request records, not doses. Forecasts estimate the full visit, so decimals are expected. End-of-day overview includes records received by 23:59; Event replay reveals one event every 2 seconds.')
    st.markdown('**Weekly charts**')
    st.write('Gray bars show full-day forecasts; blue bars show actuals. Striped bars are incomplete. Compare final totals only on days marked Complete, when the day has ended and all related records have arrived.')
    st.markdown('**Weekly review**')
    st.write('Difference = actual − forecast. Status compares the difference against the expected range. This flags workload, not quality of care. Contribution rankings do not establish a cause.')
    for target, label in [('procedures', 'Procedures'), ('medications', 'Medication requests')]:
        limits = data['thresholds'][target]
        st.write(f"{label}: expected difference {limits['lower_threshold']:+.1f} to {limits['upper_threshold']:+.1f}.")
    st.markdown('**Monthly demand & source data**')
    st.write('This page reads a prepared dataset, not a live hospital feed. Models are not retrained here. Selecting a date includes all events recorded before it.')
    st.write('Workload belongs to the visit start date, including late procedure and medication records. Event logs use recording time. Future actuals are blank; started periods with no records show zero.')
    st.write('Monthly totals count medication requests, not doses or procurement quantities. Monthly forecasts use the same month last year; daily forecasts use the visit-level model. The methods are different.')
    st.write('The current month is incomplete, so month-to-date actuals cannot be compared with a full-month forecast to judge accuracy. The historical chart excludes the current month and includes only completed months with all records received.')

if st.session_state.playing:
    time.sleep(SECONDS_PER_EVENT)
    st.rerun()

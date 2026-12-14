#!/bin/sh
# Launch the English dashboard with a consistent font, including canvas tables.
set -eu
DASHBOARD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "$DASHBOARD_DIR/../.venv/bin/python" -m streamlit run "$DASHBOARD_DIR/command_center_app_v2.py" \
  --server.headless true --server.address 127.0.0.1 --server.port 8502 \
  --browser.gatherUsageStats false --theme.base dark \
  --theme.font 'Arial, sans-serif' --theme.headingFont 'Arial, sans-serif'

"""Testaufbau: Dashboard mit 3 s statt 2 min. Beim Import startet dashboard.py sich selbst, deshalb
den ersten Import ohne Streamlit-Kontext; danach main() wie im Betrieb einmal je Lauf."""

import sys

import streamlit.runtime.scriptrunner as runner

if "rmv_monitor.dashboard" not in sys.modules:
    real = runner.get_script_run_ctx
    runner.get_script_run_ctx = lambda *a, **k: None
    try:
        import rmv_monitor.dashboard  # noqa: F401 - nur laden, nicht starten
    finally:
        runner.get_script_run_ctx = real
from rmv_monitor import dashboard

dashboard.REFRESH_CHOICES["2 min"] = 3
dashboard.main()

"""Dashboard im Netz: Basispfad hinter dem Reverse-Proxy (Traefik) und Gesundheitsprüfung.

RMV_MONITOR_BASE_PATH (z. B. „rmv-monitor“) lässt Streamlit unter https://server/rmv-monitor/ laufen.
Ohne Angabe läuft es wie bisher unter „/“. Gesundheitsprüfung im Container: python -m rmv_monitor.web
"""

from __future__ import annotations

import logging
import os
import re
import sys
import urllib.request

log = logging.getLogger(__name__)

PORT = 8501
_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")


def base_path() -> str:
    """Basispfad ohne führenden/abschließenden Schrägstrich; leer = Wurzel."""
    raw = os.environ.get("RMV_MONITOR_BASE_PATH", "").strip().strip("/")
    if raw and not all(_SEGMENT.fullmatch(part) for part in raw.split("/")):
        raise ValueError(f"RMV_MONITOR_BASE_PATH ungültig: {raw!r} (erlaubt: A-Z a-z 0-9 _ - und /)")
    return raw


def health_url() -> str:
    path = base_path()
    return f"http://127.0.0.1:{PORT}/{path + '/' if path else ''}_stcore/health"


def streamlit_args() -> list[str]:
    args = [
        "--server.address=0.0.0.0",
        f"--server.port={PORT}",
        "--server.headless=true",
        "--browser.gatherUsageStats=false",
        "--client.toolbarMode=viewer",
    ]
    if path := base_path():
        args.append(f"--server.baseUrlPath={path}")
    return args


def check_health() -> int:
    try:
        with urllib.request.urlopen(health_url(), timeout=5) as resp:  # noqa: S310 (feste lokale Adresse)
            return 0 if resp.status == 200 else 1
    except Exception as exc:
        log.warning("Dashboard nicht gesund: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(check_health())

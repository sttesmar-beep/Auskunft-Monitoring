"""Nachricht in einen Teams-Kanal (Workflows-Webhook, „Post to a channel when a webhook request is received“).

Die Webhook-Adresse ist ein Geheimnis (wer sie kennt, kann in den Kanal schreiben): nur in monitor.env
(`TEAMS_WEBHOOK_URL`), nie in Datenbank, Dashboard oder Protokoll. Versand nur über https, Standardbibliothek.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

MAX_LINES = 60  # Karten sind auf ca. 28 KB begrenzt; Alarme sind kurz, Lagebericht wird notfalls gekürzt

Opener = Callable[..., Any]

REASON_MAX = 200  # Zeichen der Begründung aus der Antwort, damit Log und Dashboard lesbar bleiben
_SIG = re.compile(r"sig=[^&\s'\"]*")


def _reason(exc: urllib.error.HTTPError) -> str:
    """Begründung aus der Antwort (Workflows: {"error": {"code", "message"}}), einzeilig und gekürzt."""
    try:
        raw = exc.read(64_000).decode("utf-8", errors="replace")
    except Exception:  # Antworttext ist nur Zusatzinfo; fehlt er, bleibt es beim Status
        return ""
    try:
        err = json.loads(raw).get("error")
        text = f"{err.get('code', '')}: {err.get('message', '')}" if isinstance(err, dict) else str(err)
    except (ValueError, AttributeError):
        text = raw
    text = " ".join(text.split())
    return text[:REASON_MAX] + ("…" if len(text) > REASON_MAX else "")


def card(title: str, body: str) -> dict[str, Any]:
    """Adaptive Card: Titel fett, jede Textzeile ein eigener Block (Teams bricht sonst Zeilen nicht um)."""
    lines = [line for line in body.splitlines() if line.strip()]
    if len(lines) > MAX_LINES:
        lines = [*lines[:MAX_LINES], f"… gekürzt ({len(lines) - MAX_LINES} Zeilen), Details im Dashboard"]
    blocks: list[dict[str, Any]] = [
        {"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True}
    ]
    blocks += [{"type": "TextBlock", "text": line, "wrap": True, "spacing": "None"} for line in lines]
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": {
                    "$schema": "https://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": blocks,
                },
            }
        ],
    }


def send_teams(url: str, title: str, body: str, opener: Opener = urllib.request.urlopen) -> None:
    if not url.startswith("https://"):
        raise ValueError("Teams-Webhook muss mit https:// beginnen")
    data = json.dumps(card(title, body), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 - nur https (oben geprüft)
        url, data=data, method="POST", headers={"Content-Type": "application/json"}
    )
    try:
        with opener(req, timeout=30) as resp:
            status = resp.getcode()
    except Exception as exc:  # Meldung ohne die geheime Adresse weitergeben (auch nicht als Ursache)
        text = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, urllib.error.HTTPError) and (reason := _reason(exc)):
            text += f" – {reason}"
        raise OSError(_SIG.sub("sig=(geheim)", text.replace(url, "(Webhook-Adresse)"))) from None
    if not 200 <= status < 300:
        raise OSError(f"Teams antwortet mit HTTP {status}")
    log.info("Teams-Nachricht gesendet: %s", title)

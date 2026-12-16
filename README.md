# RMV Echtzeit-Monitoring

**Zweck:** Prüft automatisch, ob die **RMV-Auskunft (Web-App auf rmv.de)** für Abfahrten Echtzeitprognosen
anzeigt – aus Sicht des Fahrgasts. Erkennt Linien/Betreiber **ohne Anbindung**, **plötzliche Ausfälle** und
zeigt die **Echtzeitquote** je Haltestelle, Linie und Betreiber im Zeitverlauf. Alarme per Mail.
Fachlicher Hintergrund: [`KONZEPT.md`](KONZEPT.md).

```
compose.yaml
 ├─ collector   Messschleife (Playwright/Chromium) → SQLite → Alarmregeln → Mail
 └─ dashboard   Streamlit, nur lesend, 127.0.0.1:8502 (HTTPS über vorhandenen Reverse-Proxy)
```

> rmv.de blockt Rechenzentren/Cloud. Der Betrieb muss vom eigenen Server bzw. aus dem Firmennetz laufen.

## Auf dem Server einrichten
Kurzfassung (Details, Update, Sicherung, Ernstfall: [`docs/betrieb.md`](docs/betrieb.md)):
```bash
sudo git clone https://github.com/sttesmar-beep/Auskunft-Monitoring.git /opt/rmv-monitor
```
```bash
cd /opt/rmv-monitor && sudo tools/einrichten.sh
```
Danach Haltestellen in `/etc/rmv-monitor/monitor.toml` und SMTP-Daten in `/etc/rmv-monitor/monitor.env` eintragen.

## Erster Lauf: Datenquelle prüfen
```bash
cd /opt/rmv-monitor && sudo docker compose run --rm collector rmv-monitor collect --debug --no-db -v
```
Die Mitschnitte liegen danach unter `/var/lib/rmv-monitor/daten/debug/` (`*_net.json`, `*_gate.json` = alle HAFAS-Anfragen/-Antworten roh, `*_requests.txt`, `*_dom.txt`, `*.png`).
`Quelle=net` heißt: HAFAS-JSON wurde erkannt (bevorzugt). `Quelle=dom` heißt: nur Textauswertung (Fallback).

## Lokal entwickeln und prüfen (wie in der CI)
```bash
uv sync
```
```bash
tools/pruefen.sh            # Format (ruff), Linter (ruff), Typprüfung (mypy), Tests (pytest)
```
```bash
tools/pruefen.sh --docker   # dasselbe im Prüf-Image als Dienst-Benutzer, inkl. Browser-Tests
```

## Befehle (`rmv-monitor …` im Container)
| Befehl | Zweck |
|---|---|
| `run` | Messschleife (Dienst) |
| `collect [--stops ID …] [--debug] [--no-db] [-v]` | eine Messung jetzt |
| `parse-debug DATEI_net.json` | gespeicherten Mitschnitt auswerten |
| `alerts [--dry-run]` | Alarmregeln prüfen (und mailen) |
| `check-config`, `test-mail` | Konfiguration bzw. Mailversand prüfen |
| `selfcheck [--live]` | Prüfung nach Update |
| `backup ZIEL`, `health`, `notify BETREFF TEXT` | Betrieb |

## Aufbau
| Bereich | Ordner/Dateien |
|---|---|
| Code | `src/rmv_monitor/` – `collector.py` (Browser), `hafas.py`/`dom.py` (Auswertung), `db.py`, `metrics.py` (alle Kennzahlen), `alerts.py`, `scheduler.py`, `dashboard.py`, `cli.py` |
| Tests | `tests/` (Testdaten in `tests/daten/`, Snapshots in `tests/snapshots/`) |
| Werkzeuge/Betrieb | `tools/`, `Dockerfile`, `compose.yaml` |
| Konfiguration | `config/monitor.beispiel.toml`, `.env.beispiel` |
| Doku | `docs/` |

## Betrieb
Update, Sicherung und Ernstfall: siehe [`docs/betrieb.md`](docs/betrieb.md). Kennzahlen und Alarme erklärt:
[`docs/hilfe.md`](docs/hilfe.md).

## Code-Stil
ruff (Format + Linter), mypy (strict), Konfiguration in `pyproject.toml`. Namen im Code englisch, Texte deutsch.
Logging statt print. Snapshots bewusst aktualisieren: `SNAPSHOT_UPDATE=1 uv run pytest`, dann Unterschied in git lesen.

## Entscheidungen
Siehe [`docs/entscheidungen.md`](docs/entscheidungen.md).

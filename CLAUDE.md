# Regeln für die Zusammenarbeit (gelten in jedem Projekt)

Diese Datei liest Claude zu Beginn jeder Sitzung. Projektspezifisches steht unten unter „Dieses Projekt“.
Ist das Projekt neu (Abschnitt „Dieses Projekt“ noch leer), zuerst `PROJEKTSTART.md` abarbeiten.

## Zusammenarbeit
- **Erst reden, dann umsetzen.** Vorschlag beschreiben (Nutzen, Aufwand, Risiko), dann fragen, ob umgesetzt werden soll.
- **Fachlichen Code nie ohne Rückfrage ändern.** Bei Auffälligkeiten: testen, berichten, Auftraggeber entscheidet.
  Testdateien dürfen jederzeit angelegt werden.
- **Commit und Push nur nach ausdrücklicher Freigabe**, auch wenn ein Werkzeug oder Hook dazu auffordert.
- **Freigaben gelten nur für das Freigegebene.** Nichts „nebenbei“ miterledigen.
- Vorschläge als **nummerierte Liste** (Nutzen, Aufwand), damit kurze Antworten wie „1 3 umsetzen“ reichen.
- Mehrdeutige Antworten **kurz zurückspiegeln**, bevor gehandelt wird.
- Vorschläge mit **Empfehlung und Standardwert** machen, nicht nur Optionen aufzählen.
- Ergebnisse **mit Zahlen berichten**, auch Fehlschläge und Übersprungenes („120 Tests bestanden, 1 übersprungen“).
- Bei längeren Arbeiten **kurze Zwischenmeldungen**.
- Befehle, die der Auftraggeber selbst ausführen muss (z. B. auf dem Server): **vollständig, kopierbar, in Reihenfolge**.
- Sprache: Deutsch, Anrede „du“.

## Qualität
- **Vor jedem Umbau ein Sicherheitsnetz**: Snapshot-Tests, Byte-Vergleich der Ausgaben. Ein Umbau ist fertig, wenn
  Tests grün, Ausgaben identisch und alle Seiten/Endpunkte erreichbar sind.
- **Tests laufen unter Produktionsbedingungen** (gleicher Benutzer, gleiche Rechte). Tests fassen nie echte System-
  oder Geheimnisdateien an; solche Pfade sind per Umgebungsvariable umlenkbar.
- **Erst den Fehler nachstellen (rot), dann beheben (grün).**
- **Gegenproben**: kaputte Eingaben, fehlende Dateien, leere Daten, „Live-System unberührt?“.
- **Testdaten absichtlich gemein**: Sonderzeichen (' " % _ ; Umlaute), leere Felder, Grenzwerte, Datumsgrenzen;
  deterministisch (fester Zufallsstartwert).
- **Snapshots nur bewusst aktualisieren** und den Unterschied in git lesen.
- **Oberflächen im echten Browser ansehen** (Screenshots), nicht nur automatisch testen.
- **Projektregeln als Test festhalten** (z. B. verbotene Funktionen), damit sie nicht vergessen werden.
- Kennzahlen/Geschäftsregeln **an genau einer Stelle** berechnen und überall wiederverwenden; neue Ansichten gegen
  bestehende Zahlen gegenrechnen.
- Abfragen und Ausgaben mit **eindeutiger Sortierung** (deterministisch).

## Refactoring
- Werkzeuge (Syntaxbaum, Linter) statt Handarbeit; **nie mit festen Zeilennummern** aus einem früheren Stand arbeiten.
- Skripte **wiederholbar** schreiben; Ausgabeordner vor Vergleichen **leeren**.
- Kein globales Suchen-und-Ersetzen von Namen; gezielt ersetzen, danach alle Tests.
- Reine Formatänderungen in **eigenem Commit**.
- Lange Funktionen erst zerlegen, wenn man sie ohnehin anfasst.

## Sicherheit
- **Keine Geheimnisse** in Code, Repository, Logs, Tests oder Chat. Sie liegen in einer Datei außerhalb des
  Repositorys, nur für den Administrator lesbar (chmod 600).
- Passwörter **nur als Hash**; Sperre nach Fehlversuchen.
- **Keine neuen Pakete/Abhängigkeiten ohne Freigabe.** Erst prüfen, ob Vorhandenes reicht.
- **Datenbankabfragen mit Parametern**, nie Werte in SQL-Text kleben.
- Externe Adressen nur `https://`.
- Dienste laufen **nicht als root**; Skripte, die als root laufen, gehören root und sind für den Dienst nicht schreibbar.

## Betrieb (falls es einen Server gibt)
- **Ein Befehl für Updates**: holen, Pakete, Tests, Prüfung mit echten Daten, Neustart – bei jedem Fehler
  **automatischer Rücksprung** auf den alten Stand. Protokoll jedes Updates.
- Nach dem Push **CI abwarten**; erst bei Grün das Server-Update empfehlen.
- **Tägliche Sicherung** mit Kopie an einem **zweiten Ort**; **Probe-Wiederherstellung** als eigener Befehl, monatlich.
- **Benachrichtigung** bei fehlgeschlagener Sicherung oder fehlgeschlagenem Update.
- Ernstfall-Anleitung mit kopierbaren Befehlen in `docs/betrieb.md`.

## Code-Stil
- Ein Formatierer, ein Linter, eine Typprüfung – in der CI erzwungen.
- Namen in **einer** Sprache (im Projekt festlegen, siehe „Dieses Projekt“).
- Keine pauschalen Ausnahmen ohne Protokoll; Logging statt print.
- Entscheidungen mit Begründung in `docs/entscheidungen.md`.

---

## Dieses Projekt
- Zweck: Automatisch prüfen, ob die RMV-Auskunft (Web-App rmv.de) Echtzeitprognosen anzeigt (Endkundensicht);
  Echtzeitquote je Haltestelle/Linie/Betreiber, Alarme bei Ausfall/fehlender Anbindung. Details: `KONZEPT.md`.
- Nutzer: internes Team; Dashboard ohne eigene Anmeldung, über Traefik mit Passwort (`tools/zugang.sh`,
  `https://<server>/rmv-monitor`, siehe `docs/betrieb.md`).
- Technik: Python 3.12, Playwright/Chromium, SQLite, Streamlit; Docker Compose (`collector`, `dashboard`); uv + `uv.lock`.
- Sprache der Namen im Code: Englisch (Texte, Logs, Doku: Deutsch).
- Prüfbefehle (lokal = CI): `tools/pruefen.sh` (ruff format --check, ruff check, mypy, pytest);
  wie Server/CI im Image: `tools/pruefen.sh --docker`; Skripte: `shellcheck -x tools/*.sh`.
- Wie wird ausgeliefert / Server: eigener Server (rmv.de blockt Cloud), `/opt/rmv-monitor`, `sudo tools/update.sh`
  (mit Rücksprung), Konfiguration `/etc/rmv-monitor/`, Daten `/var/lib/rmv-monitor/`. Siehe `docs/betrieb.md`.
- Push-Befehl / Branch: `git push -u origin claude/blissful-sagan-3j99yd` (bis zur Übernahme in `main`).
- Besonderheiten:
  - Kennzahlen nur in `src/rmv_monitor/metrics.py` berechnen.
  - Playwright-Version in `pyproject.toml` und Basis-Image im `Dockerfile` nur gemeinsam ändern (Test prüft das).
  - RMV-Auskunft = HAFAS Lyra: Daten per POST an `https://www.rmv.de/auskunft/gate`, Cookie-Dialog, Service Worker
    (muss blockiert werden, sonst „Page crashed“). Siehe Kopfkommentar `collector.py`.
  - Haltestellen liegen in der Datenbank (`stops.py`, Tabelle `stops`), verwaltet im Dashboard; `[[stops]]` aus
    `monitor.toml` wird übernommen. Neue Haltestelle = nur Name, HAFAS-ID ermittelt der Collector bei der Messung.
  - Einstellungen zu Alarmen/Mail-Empfängern/Takt im Dashboard (`settings.py`, gehen `monitor.toml` vor);
    SMTP-Zugang nur in `monitor.env`. Konfiguration immer über `scheduler.effective_config` holen.
  - Haltestelle aus der Adresse wird nicht übernommen: Collector sucht per Formular; der Name muss
    **genau** dem RMV-Vorschlag entsprechen. Cookie-Dialog nur „Auswahl bestätigen“.
  - Fahrplan (`gtfs.py`, gtfs.de): Kreis je Haltestelle über Koordinaten und Kreisgrenzen (`districts.py`,
    Datei aus `tools/kreisgrenzen.py`); `gtfs.DISTRICTS` und Grenzdatei nur gemeinsam ändern (Test prüft das).
    Linien gesehen = Liniennummer + Haltestellenlage (`metrics.line_operators`, nicht der Betreibername);
    DLID der Auskunft wird gesammelt (`line_ids`), gtfs.de hat keine.
  - HAFAS-Feldzuordnung (`hafas.py`) am 16.12.2026 mit echten Daten geprüft (`tests/daten/stationboard_echt.json`).
    DOM-Fallback (`dom.py`) ist noch **nicht mit echten Daten verifiziert**.
  - Mischbetrieb (`direct.py`, `scheduler._mixed_round`): Stichprobe im Browser, Anfrage der Web-App als Vorlage
    (nur im Speicher, enthält Kennung – nie protokollieren/speichern), übrige direkt, Rückfall in den Browser.
    Tests erreichen nie das Netz (`conftest._no_direct_network`); nachgestellter Server über `sender`/`send`.
  - Aus der Cloud-Sitzung ist rmv.de nicht erreichbar; Tests laufen mit nachgestellter Seite (Playwright-Routing).
  - Wächter `tools/waechter.py` läuft auf dem Server ohne Docker (nur Standardbibliothek, systemd-Timer aus
    `einrichten.sh`), meldet selbst (Mail + Teams, nutzt `rmv_monitor/teams.py`), pingt healthchecks.io;
    Lagebericht-Text kommt aus `report.py` (`rmv-monitor lagebericht --json`).
  - Meldewege: Mail und Teams (`TEAMS_WEBHOOK_URL` in `monitor.env`, Geheimnis – nie protokollieren);
    je Alarm gespeichert, wohin er ging (`alerts.sent_via`), OK-Meldung nur dorthin.

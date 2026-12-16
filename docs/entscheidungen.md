# Entscheidungen

Warum etwas so gebaut ist. Neueste oben. Je Eintrag: Datum · Entscheidung · Begründung · verworfene Alternative.

| Datum | Entscheidung | Begründung | Verworfen |
|---|---|---|---|
| 2026-12-16 | HAFAS-Antworten an `/auskunft/gate` und `mgate` erkennen, ausgewertet nach Inhalt (`svcResL`) | Serverlauf zeigte: RMV-Auskunft (HAFAS Lyra) nutzt `/auskunft/gate`, nicht `mgate` wie im Konzept angenommen | nur URL-Filter `mgate` |
| 2026-12-16 | Service Worker im Collector blockieren; Bilder, Schriften, Medien, Kartenkacheln, Werbebanner (`rmv.trm.digital`) und Matomo nicht laden; bei Absturz einmal neu versuchen | Service Worker der Web-App nutzt die Badge-Schnittstelle, Headless-Chromium beendet die Seite („Page crashed“); Ballast kostet auf dem 1-Kern-Server Zeit und belastet rmv.de | `--disable-gpu` (war nicht die Ursache), mehr Speicher |
| 2026-12-16 | Cookie-Dialog der RMV-Auskunft mit „Auswahl bestätigen“ (nur erforderliche Cookies), danach Tafel neu laden | Dialog blockiert sonst die Tafel (erster Serverlauf: 0 Abfahrten); keine Webanalyse, damit automatische Abrufe die RMV-Statistik nicht verfälschen | „Alle bestätigen“ (anfangs Rückfall; seit Serverlauf 3 nie, siehe unten) |
| 2026-12-16 | Update mit Image-Tags `kandidat` → `latest`, alter Stand als `vorher` | Rücksprung ohne Neubau in Sekunden | Neubau des alten Stands beim Rücksprung (langsam, kann selbst scheitern) |
| 2026-12-16 | uv-Installation im Image per PyPI statt `COPY --from=ghcr.io/astral-sh/uv` | gleiche Quelle wie alle Pakete; ghcr-Blobs in manchen Netzen gesperrt | uv-Image von ghcr |
| 2026-12-16 | Konfiguration als TOML in `/etc/rmv-monitor/monitor.toml`, je Takt neu gelesen | Haltestellen ohne Neustart und ohne Codeänderung pflegbar; stdlib `tomllib`, kein neues Paket | YAML (zusätzliches Paket), Umgebungsvariablen (für Listen unhandlich) |
| 2026-12-16 | Zeiten in der DB als UTC-Text `YYYY-MM-DDTHH:MM:SSZ` | sortier-/vergleichbar, eindeutig bei Zeitumstellung | lokale Zeit (doppelte Stunde im Oktober) |
| 2026-12-16 | Kennzahlen nur in `metrics.py` | Dashboard und Alarme rechnen identisch; Gegenrechnung im Test | Berechnung im Dashboard (pandas) |
| 2026-12-16 | Namen im Code englisch, Oberfläche/Doku deutsch | passt zu Feldnamen im Konzept und HAFAS | deutsche Namen im Code |
| 2026-12-16 | Alarmkanal Mail (SMTP, Zugangsdaten in `/etc/rmv-monitor/monitor.env`) | Vorgabe Auftraggeber | Teams (später als Webhook ergänzbar) |
| 2026-12-16 | Datenbank SQLite (WAL) in `/var/lib/rmv-monitor/daten` | Datenmenge klein, ein Schreiber, keine Extra-Dienste; Sicherung über Backup-API | Postgres-Container (mehr Betrieb) |
| 2026-12-16 | Dashboard als eigenständige Streamlit-App (eigener Container) | Vorgabe Auftraggeber „erstmal eigenständig“; unabhängig von der RBL-App | Seite in der bestehenden RBL-App |
| 2026-12-16 | Hosting: Docker Compose auf dem eigenen Server, Dashboard nur auf 127.0.0.1, HTTPS über vorhandenen Reverse-Proxy | rmv.de blockt Cloud; Proxy existiert bereits | Cloud-Hosting (geblockt) |
| 2026-12-16 | Technik: Python 3.12, Playwright (Chromium) im offiziellen Playwright-Image, Streamlit, uv mit Lock-Datei | Prototyp und RBL-App sind Python/Streamlit; Image bringt passenden Browser mit | Selenium; reines HTTP (prüft nicht die Endkundenoberfläche) |
| 2026-12-16 | Anmeldung: keine eigene im Dashboard (vorerst) | nur intern erreichbar; **offen**: Schutz über Reverse-Proxy (z. B. Basic Auth/SSO) klären | Streamlit-eigene Anmeldung |
| 2026-12-16 | Cookie-Dialog: ausschließlich „Auswahl bestätigen“; „Alle …“-Knöpfe werden nie geklickt (Test in `test_projektregeln.py`) | Serverlauf 3 klickte „Alle bestätigen“, weil es vor „Auswahl bestätigen“ sichtbar war | „Alle bestätigen“ als Rückfall |
| 2026-12-16 | Kommt keine Tafel aus der Adresse, sucht der Collector wie ein Fahrgast (Name eintippen, Vorschlag mit **genau** dem konfigurierten Namen wählen, „SUCHEN“) | Neue RMV-Auskunft übernimmt `#!P\|SQ!H\|…` nicht ins Formular (Screenshot Serverlauf 3); genaue Namensprüfung verhindert Messung an falscher Haltestelle | ersten Vorschlag nehmen (Risiko falsche Haltestelle); HAFAS direkt abfragen (keine Endkundensicht) |
| 2026-12-16 | Hauptfrage „Kommt an der Haltestelle überhaupt Echtzeit an?“: Ampel je Haltestelle und Alarm „Keine Echtzeit an Haltestelle“ (ganze Tafel, 3 Messungen); Sammelmeldung bei allen Haltestellen | Auftraggeber: Monitoring des Echtzeitsystems im Hintergrund über mehrere Haltestellen, keine Statistik | Quote mit Schwelle (Gießen liegt dauerhaft bei ~75 %) |
| 2026-12-16 | Alarm „Quote niedrig“ standardmäßig aus | Schwelle 85 % hätte bei normalem Betrieb (~75 %) dauernd gemeldet | Schwelle senken |

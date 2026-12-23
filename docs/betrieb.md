# Betrieb

Alle Befehle als root bzw. mit `sudo`, im Programmordner `/opt/rmv-monitor`.

## Übersicht
| Was | Wo |
|---|---|
| Programmordner | `/opt/rmv-monitor` (Git-Klon) |
| Dienste | Docker Compose, Projekt `rmv-monitor`: `collector`, `dashboard`; Container laufen als `pwuser` (uid 1001), Neustart automatisch |
| Dashboard | `http://127.0.0.1:8502` – von außen nur über den Reverse-Proxy (HTTPS) |
| Konfiguration | `/etc/rmv-monitor/monitor.toml` (Takt, Schwellen, Haltestellen zur Übernahme; wirkt ab nächstem Takt) |
| Geheimnisse | `/etc/rmv-monitor/monitor.env` (chmod 600: SMTP, `TEAMS_WEBHOOK_URL`, `HEALTHCHECK_URL`) |
| Daten | `/var/lib/rmv-monitor/daten/monitor.sqlite` (gehört uid 1001) |
| Sicherungen | lokal: `/var/lib/rmv-monitor/sicherungen/` · zweiter Ort: `ZWEITER_ORT` in `/etc/rmv-monitor/sicherung.conf` |
| Protokolle | Update: `/var/log/rmv-monitor/update.log` · Sicherung: `/var/log/rmv-monitor/sicherung.log` · Dienste: `docker compose logs` |
| Zeitpläne | systemd: `rmv-monitor-sicherung.timer` (täglich 02:40), `rmv-monitor-probe.timer` (monatlich am 1., 03:20), `rmv-monitor-waechter.timer` (alle 15 min), `rmv-monitor-lagebericht.timer` (täglich 06:30) |
| Wächter | `tools/waechter.py` (Python des Servers, ohne Docker): Zustand `/var/lib/rmv-monitor/waechter.json`, Protokoll `journalctl -u rmv-monitor-waechter` |

## Ersteinrichtung
Voraussetzung: Docker mit Compose-Plugin.
```bash
sudo git clone https://github.com/sttesmar-beep/Auskunft-Monitoring.git /opt/rmv-monitor
```
```bash
cd /opt/rmv-monitor
```
Solange der Stand noch nicht in `main` ist, den Arbeits-Branch auschecken:
```bash
sudo git checkout claude/blissful-sagan-3j99yd
```
```bash
sudo tools/einrichten.sh
```
Haltestellen am einfachsten im Dashboard auf der Seite „Haltestellen“ (Seitenleiste links) anlegen (nur Name). Optional in der
Datei (wird ins Dashboard übernommen; Takt, Schwellen usw. nur hier):
```bash
sudo nano /etc/rmv-monitor/monitor.toml
```
SMTP-Zugang eintragen (Server, Benutzer, Passwort; Empfänger gehen auch im Dashboard):
```bash
sudo nano /etc/rmv-monitor/monitor.env
```
```bash
sudo docker compose up -d --force-recreate
```
```bash
sudo docker compose run --rm collector rmv-monitor test-mail
```
Zweiten Sicherungsort eintragen (Ordner, z. B. NAS-Mount, oder `benutzer@host:/pfad` für rsync):
```bash
sudo nano /etc/rmv-monitor/sicherung.conf
```
Reverse-Proxy: Ziel `http://127.0.0.1:8502`, WebSockets weiterleiten (Streamlit braucht sie). Beispiel nginx:
```
location / {
    proxy_pass http://127.0.0.1:8502;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
}
```

## Zustand prüfen
```bash
cd /opt/rmv-monitor && sudo docker compose ps
```
```bash
sudo docker compose logs --tail 50 collector
```
```bash
sudo docker compose exec collector rmv-monitor selfcheck
```
```bash
sudo docker compose exec collector rmv-monitor alerts --dry-run
```
```bash
cat /var/lib/rmv-monitor/sicherungen/letzter-status
```

## Dashboard von außen (Traefik, HTTPS, Passwort)
Adresse: `https://srv1454264.hstgr.cloud/rmv-monitor` – der Browser fragt nach Benutzer und Passwort.
Traefik (läuft bereits auf dem Server) leitet weiter, prüft das Passwort (bcrypt-Hash) und bremst
Rateversuche je IP-Adresse. Die Einstellungen stehen nur auf dem Server in
`/etc/rmv-monitor/compose.override.yaml` (chmod 600, enthält den Hash, nie ins Repository).

Einrichten oder Passwort ändern (fragt das Passwort verdeckt ab, mindestens 12 Zeichen):
```bash
cd /opt/rmv-monitor && sudo tools/zugang.sh team srv1454264.hstgr.cloud
```
Übernehmen:
```bash
cd /opt/rmv-monitor && sudo tools/update.sh
```
Ohne Traefik (z. B. zur Fehlersuche) per SSH-Tunnel vom eigenen Rechner, dann `http://localhost:8502/rmv-monitor/`:
```bash
ssh -L 8502:127.0.0.1:8502 root@187.124.22.36
```
**Wichtig:** `tools/update.sh` und `tools/einrichten.sh` nehmen die Zusatzdatei automatisch mit.
Wer Container von Hand startet, muss sie angeben, sonst ist das Dashboard nicht mehr über Traefik erreichbar:
```bash
cd /opt/rmv-monitor && sudo docker compose -f compose.yaml -f /etc/rmv-monitor/compose.override.yaml up -d
```
Zugang wieder abschalten (Dashboard nur noch per SSH-Tunnel):
```bash
sudo rm /etc/rmv-monitor/compose.override.yaml && cd /opt/rmv-monitor && sudo docker compose up -d
```

## Bürobildschirm (Monitor-Adresse)
Adresse als Startseite des Bildschirms (Seitenleiste eingeklappt, Aktualisierung immer an, Standard alle 2 min):
```
https://<server>/rmv-monitor?seite=uebersicht&monitor=1
```
Statt `uebersicht` auch `betreiber-wabe` oder `itcs`. Die Seite wird nicht neu geladen, sondern neu berechnet
(Filter bleiben); oben steht „Stand HH:MM · aktualisiert alle 2 min“. Benutzer und Passwort fragt der Browser
einmal ab und merkt sie sich – **nicht** in die Adresse schreiben (`https://name:passwort@…` landet im Verlauf).
Vollbild: F11, dauerhaft z. B. `chromium --kiosk "<Adresse>"`. Nach einem Server-Update verbindet sich die Seite
selbst neu (kurz „Connecting…“).

## Mischbetrieb: Stichprobe im Browser, übrige direkt
Seit 23.12.2026 Standard (`schedule.direct_query = true`, `browser_sample = 5`; im Dashboard unter „Alarme &
Benachrichtigung“ → „Messbetrieb“). Ablauf je Runde:
1. Stichprobe (reihum) und neue Haltestellen im Browser; dabei wird die Anfrage der Web-App als **Vorlage**
   aufgehoben – nur im Speicher des Collectors, nie in Datei, Datenbank oder Protokoll (enthält die Kennung der
   Web-App).
2. Prüfung: dieselbe Haltestelle selbst gebaut direkt abfragen; gleiche Tafel (bis auf 2 Fahrten am Rand)?
3. Alle übrigen direkt, nacheinander mit `pause_between_stops_s`. Einzelne Fehlschläge misst der Browser nach;
   nach 3 Fehlschlägen in Folge, bei einer abweichenden Tafel oder ohne Vorlage misst die Runde den Rest im
   Browser („Rückfall“). Zeigt die Stichprobe im Browser nichts, gilt die zuletzt geprüfte Vorlage bis 24 h weiter.

Jede Runde steht in der Tabelle `cycles` (Art, Stichprobe, direkt, Rückfall-Grund; 30 Tage) und in der Kachel
„Messrunde“; im Protokoll: `Messung: 82/82 Haltestellen ok, … 5 im Browser (Stichprobe), 77/77 direkt`. Rückfall
im Protokoll suchen:
```bash
cd /opt/rmv-monitor && sudo docker compose logs --since 2h collector 2>&1 | grep -E "Messung:|Direktabfrage"
```
Zurück auf „nur Browser“: im Dashboard umstellen oder in `/etc/rmv-monitor/monitor.toml` unter `[schedule]`
`direct_query = false` (Dashboard geht vor). Nach der Umstellung kann der Messtakt wieder auf 10 min.

## Messung beschleunigen (Wartezeiten, Pause, gleichzeitige Abfragen)
Jede Haltestelle wird in einer **frischen Browsersitzung** gemessen (mit eigenem Cookie-Dialog). Eine gemeinsame
Sitzung je Runde wurde am 17.12.2026 ausprobiert und zurückgenommen: Auf der echten Seite brach ab der zweiten
Haltestelle die Suche ab (0 Abfahrten, „Erfassung gestört“). Je Haltestelle steht die Dauer der Schritte im
Protokoll („Zeiten: Laden … · Cookie … · Suche … · Tafel … · Nachlauf …“). Die Wartezeiten stehen in `/etc/rmv-monitor/monitor.toml`, Abschnitt
`[collector]`; eine ältere Datei enthält noch `settle_s = 3` und `direct_wait_s = 3`. Auf die neuen Werte stellen
(Sicherung `monitor.toml.bak` wird angelegt):
```bash
sudo sed -i.bak -E 's/^settle_s = [0-9.]+/settle_s = 1/; s/^direct_wait_s = [0-9.]+/direct_wait_s = 0/' /etc/rmv-monitor/monitor.toml
```
```bash
grep -E '^(settle_s|direct_wait_s)' /etc/rmv-monitor/monitor.toml
```
Wirkt beim nächsten Takt (spätestens nach dem Update). Zeiten der letzten Messungen ansehen:
```bash
cd /opt/rmv-monitor && sudo docker compose logs --tail 200 collector | grep 'Zeiten:'
```
Zurück auf die alten Werte, falls Messungen danach öfter scheitern:
```bash
sudo cp /etc/rmv-monitor/monitor.toml.bak /etc/rmv-monitor/monitor.toml
```

**Pause zwischen zwei Haltestellen:** Standard jetzt 2 s (vorher 5 s). Eine ältere `monitor.toml` enthält noch
`pause_between_stops_s = 5`; auf 2 s stellen:
```bash
sudo sed -i -E 's/^pause_between_stops_s *= *[0-9.]+/pause_between_stops_s = 2/' /etc/rmv-monitor/monitor.toml
```
```bash
grep pause_between_stops_s /etc/rmv-monitor/monitor.toml
```

**Gleichzeitige Abfragen:** Im Dashboard unter Alarme & Einstellungen → Messbetrieb → „Gleichzeitige Abfragen“
(1 = nacheinander, Standard; 2 = versetzt gleichzeitig). Bei 2 misst ein zweiter Browser mit; Browserstart, Laden
und Cookie-Dialog macht immer nur einer (Startsperre), Suche, Warten und Pause laufen gleichzeitig. Braucht etwa
300 MB mehr Arbeitsspeicher; mehr als 2 ist bei einem Prozessorkern nicht vorgesehen. Gilt ab der nächsten Runde.
Dauer der Runden ansehen (Zeile „Messung: … s (2 gleichzeitig)“):
```bash
cd /opt/rmv-monitor && sudo docker compose logs --tail 300 collector | grep 'Messung:'
```
Prozessorlast während einer Runde (eine Minute, alle 5 s):
```bash
for i in $(seq 12); do sudo docker stats --no-stream --format '{{.CPUPerc}}' rmv-monitor-collector-1; sleep 5; done
```
Scheitern danach mehr Messungen (Zeitüberschreitung, „Erfassung gestört“), im Dashboard wieder auf 1 stellen.

## Machbarkeitsprobe: Abfrage ohne Browser
Prüft, ob die Anfrage, die die RMV-Web-App an `…/auskunft/gate` schickt, auch ohne Browser dieselbe Tafel liefert
(Grundlage für einen sparsameren Collector). Misst **eine** Haltestelle im Browser, wiederholt deren Anfrage
**genau einmal** direkt (HTTPS) und vergleicht beide Tafeln je Fahrt. Speichert nichts; läuft neben der Messung.
```bash
cd /opt/rmv-monitor && sudo docker compose exec -T collector rmv-monitor direktprobe
```
Andere Haltestelle: `… rmv-monitor direktprobe --haltestelle "Frankfurt (Main) Hauptbahnhof"` (genauer Name
oder HAFAS-ID). Im Protokoll stehen nur die **Namen** von Feldern, Kopfzeilen und Cookies, nie ihre Werte
(Kennung der Web-App, Sitzung) – die Ausgabe darf weitergegeben werden. Ergebnis in der letzten Zeile:
- „dieselbe Tafel – Mischbetrieb machbar“ (Exit 0): gleiche Fahrten, Echtzeit und Ausfälle; eine inzwischen
  geänderte Prognose zählt nicht als Unterschied.
- „andere Tafel“, „abgelehnt (HTTP …)“, „ohne Tafel (Fehlercode)“, „keine Antwort“ (Exit 1): direkte Abfrage so
  nicht nutzbar bzw. Unterschiede ansehen.

## Fahrplan für die Abdeckungsquote
Die Seite „Abdeckung“, Reiter **„RMV-Gebiet“**, braucht als Grundgesamtheit den Soll-Fahrplan (DELFI, frei über
gtfs.de, ganz Deutschland, einige hundert MB). Der Befehl lädt ihn, zählt die Abfahrten im RMV-Gebiet an einem
Werktag (von den nächsten 8 Mittwochen der mit den meisten Fahrten, damit Ferien und Feiertage nicht zählen) je Fahrplan-Betreiber, Linie und Kreis, speichert nur diese Zahlen und löscht die
Datei wieder. Läuft der Befehl in einen Fehler (z. B. unbekanntes Format), bleibt der alte Stand erhalten.
Den Kreis einer Haltestelle bestimmt er über die Koordinaten und die mitgelieferten Kreisgrenzen
(gtfs.de hat keine amtlichen Haltestellen-IDs); Dauer etwa 1 Minute, Arbeitsspeicher gut 100 MB.

Freien Platz prüfen (mindestens 1 GB frei):
```bash
df -h /var/lib/rmv-monitor
```
Einlesen (einmal jetzt, danach monatlich; läuft einige Minuten mit niedriger Priorität neben der Messung):
```bash
cd /opt/rmv-monitor && sudo docker compose run --rm collector nice -n 19 rmv-monitor fahrplan
```
Erfolg: letzte Zeile „Fahrplan übernommen: Stichtag …, … von … Haltestellen im RMV-Gebiet …, … Abfahrten, …
Fahrplan-Betreiber, … Linien“ (Probe am 21.12.2026: 30715 von 693902 Haltestellen, 889465 Abfahrten, 67
Betreiber, 1140 Linien). Bricht er mit „Nur … von … Haltestellen mit Kreisschlüssel … oder Koordinaten“ ab, hat
die Datei ein anderes Format als erwartet – Ausgabe an die Entwicklung geben. Monatlich automatisch (am 2. des Monats um 03:17, Protokoll in
`/var/log/rmv-monitor-fahrplan.log`):
```bash
echo '17 3 2 * * root cd /opt/rmv-monitor && docker compose run --rm collector nice -n 19 rmv-monitor fahrplan >> /var/log/rmv-monitor-fahrplan.log 2>&1' | sudo tee /etc/cron.d/rmv-monitor-fahrplan
```
Nach dem Update auf Schema 9 (Linien über Haltestellen wiederfinden) den Fahrplan **einmal neu einlesen**
(Befehl oben); bis dahin zeigt die Seite einen Hinweis. Die Lage der Haltestellen sammelt der Collector ab der
nächsten Messrunde selbst.

Nach dem Update auf Schema 11 (Vorschläge neuer Haltestellen) den Fahrplan ebenfalls **einmal neu einlesen**:
erst dann kennt er die Namen der Fahrplan-Haltestellen (gut 18.000 im Gebiet) und die Abfahrten je Haltestelle
(Einlesen ca. 45 s); bis dahin zeigt
„Abdeckung“ → „Optimieren“ einen Hinweis.

Das Update auf Schema 12 legt einen Index über die Abfahrten an (`departures_run`, schnellere Seiten). Bei
30 Tagen Messdaten dauert das einmalig unter einer Minute (Probe: 1,3 Mio. Abfahrten in 0,6 s); das Update wartet darauf, Messung und Dashboard
starten danach normal.

Das Update auf Schema 13 legt die (leere) Tabelle `known_gaps` an („bekannt ohne Echtzeit“, Abdeckung →
Lücken); nichts weiter zu tun. Sie wird mit der täglichen Sicherung gesichert.

Das Update auf Schema 14 legt die Tabelle `daily_line_stats` an (Tageswerte je Linie für die Seite „Verlauf“).
Beim ersten Start nach 3 Uhr trägt der Collector sie für alle Tage nach, deren Messdaten noch vorhanden sind
(Probe: 0,6 s je Tag bei 80 Haltestellen; Protokoll „Tageswerte gespeichert: … Tage“). Wer nicht bis zur Nacht
warten will, startet den Collector nach 3 Uhr neu. Platz: etwa 0,1 MB je Tag, die Werte bleiben unbegrenzt.

Danach auf der Seite „Abdeckung“ → „RMV-Gebiet“ → „Fahrplan-Betreiber“ nachsehen, welche Betreiber „keine“
Zuordnung haben (Name im Fahrplan anders als in der Auskunft), und sie im Reiter „Zuordnung“ nachtragen.

Kreisgrenzen (`src/rmv_monitor/data/districts_rmv.json`, © GeoBasis-DE / BKG, dl-de/by-2-0) liegen im
Repository; neu erzeugen nur bei Gebietsreformen (Anleitung im Kopf von `tools/kreisgrenzen.py`).

## Update
Ein Befehl: holen → Sicherung → Tests im Prüf-Image (als Dienst-Benutzer) → Image bauen → Prüfung mit echten
Daten inkl. Live-Abruf einer Haltestelle → Umschalten → Gesundheitsprüfung → Aufräumen. Bei jedem Fehler automatischer
Rücksprung (Code und Image) und Mail. Nur nach grüner CI ausführen.
Aufräumen (nur nach Erfolg): Docker-Images ohne Namen (z. B. das vorletzte „vorher“) und Build-Zwischenspeicher
älter als 7 Tage. Benannte Images bleiben (`rmv-monitor:latest`, `rmv-monitor:vorher` für den Rücksprung, andere
Projekte). Schlägt das Aufräumen fehl, steht eine WARNUNG im Protokoll; das Update gilt trotzdem.
```bash
cd /opt/rmv-monitor && sudo tools/update.sh
```
Abnahmetest des Rücksprungs (schlägt absichtlich nach dem Umschalten fehl, alter Stand muss weiterlaufen):
```bash
sudo tools/update.sh --absichtlich-fehlschlagen
```
Hinweis: Ändert ein Update das Datenbankschema, kann der alte Stand die neue Datenbank ggf. nicht lesen.
Dann nach einem Rücksprung die Sicherung von direkt vor dem Update zurückspielen (siehe Ernstfall).
Schema 7 (12/2026): Tabellen für ausgeblendete Betreiber und ITCS-Zuordnung. Die ITCS-Liste liegt nur in der Datenbank (nicht im Repository), sie wird mit der täglichen Sicherung gesichert; nach dem Update einmal auf der Seite „Betreiber & ITCS verwalten“ einfügen.
Schema 6 (12/2026): Spalte für quittierte Alarme. Beispiel: Seit dem Löschen von Haltestellen hat die Datenbank Schema 4. Springt dieses Update nach dem
Umschalten zurück, meldet der alte Stand im Protokoll „Datenbank hat Schema 4, Programm kennt nur 3“.

## Wächter und Lagebericht
Der Wächter läuft alle 15 min auf dem Server selbst (nicht in Docker) und meldet direkt per SMTP und Teams
(Zugang aus `monitor.env`, Empfänger aus dem Dashboard bzw. `MAIL_TO`). Er meldet einmal, erinnert nach 24 h
und schickt „OK“, wenn behoben:
- Container `collector`/`dashboard` fehlt, läuft nicht oder ist „unhealthy“ (beim Collector heißt das meist:
  letzte Messung zu alt – Chromium startet nicht, rmv.de blockt, Programm hängt)
- Docker nicht erreichbar
- letzte Sicherung älter als 26 h oder fehlgeschlagen
- weniger als 20 % Speicher frei (Daten- und Systemplatte; Platz ansehen: `df -h /; sudo docker system df`)

Betreff: `[RMV-Monitor] ALARM: Server – …` bzw. `[RMV-Monitor] OK: Server – …`. Auch die Meldungen von
Sicherung, Probe-Wiederherstellung und Update gehen jetzt direkt vom Server (Rückfall: über das Image).

Täglich um 06:30 kommt der **Lagebericht** (Betreff `[RMV-Monitor] Lagebericht TT.MM.: alles in Ordnung` bzw.
`… N Punkte prüfen`). **Bleibt er aus, stimmt etwas mit dem Server oder dem Mailversand nicht.**

Jetzt prüfen bzw. Lagebericht jetzt senden:
```bash
sudo systemctl start rmv-monitor-waechter.service && journalctl -u rmv-monitor-waechter -n 20 --no-pager
```
```bash
sudo systemctl start rmv-monitor-lagebericht.service && journalctl -u rmv-monitor-lagebericht -n 20 --no-pager
```
Lagebericht nur ansehen (ohne Mail):
```bash
cd /opt/rmv-monitor && sudo docker compose exec -T collector rmv-monitor lagebericht
```
Gemeldete Server-Probleme vergessen (z. B. nach einer Wartung; nächster Lauf meldet Bestehendes neu):
```bash
sudo rm /var/lib/rmv-monitor/waechter.json
```

## Teams einrichten
Alarme, Server-Meldungen und Lagebericht gehen zusätzlich in einen Teams-Kanal (Mail bleibt). Welche
Alarmarten nach Teams gehen, steht im Dashboard auf der Seite „Alarme & Benachrichtigung“ (Spalte „per Teams“;
überwachte Linien je Linie unter „Überwachte Linien“).
Die OK-Meldung kommt immer genau dort, wo auch der Alarm ankam.

1. In Teams im gewünschten Kanal: „…“ (Weitere Optionen) → **Workflows** → Vorlage
   **„Post to a channel when a webhook request is received“** (deutsch: „Im Kanal posten, wenn eine
   Webhookanforderung empfangen wird“) → Team und Kanal wählen → **Workflow hinzufügen**.
2. Die angezeigte Adresse kopieren (beginnt mit `https://`). **Sie ist ein Geheimnis** – wer sie kennt, kann
   in den Kanal schreiben. Nicht in Chat, Ticket oder Dashboard einfügen.
3. Auf dem Server eintragen (Zeile `TEAMS_WEBHOOK_URL=…`):
```bash
sudo nano /etc/rmv-monitor/monitor.env
```
4. Container neu starten, damit sie die Adresse lesen, und Testnachricht senden:
```bash
cd /opt/rmv-monitor && sudo docker compose up -d --force-recreate
```
```bash
cd /opt/rmv-monitor && sudo docker compose exec -T collector rmv-monitor test-teams
```
Alternativ im Dashboard: „Testnachricht an Teams“ bzw. „Probealarm senden“ (geht an Mail und Teams).

Fällt ein Kanal aus, kommt die Meldung über den anderen; der Fehler steht im Protokoll
(`docker compose logs collector`), samt Begründung von Microsoft (z. B. `WorkflowTriggerIsNotEnabled`).
Eine neue Adresse (Workflow neu angelegt) einfach in `monitor.env` ersetzen und Schritt 4 wiederholen.

> **Wichtig:** Docker liest `monitor.env` nur beim **Anlegen** der Container. Nach jeder Änderung an
> `monitor.env` daher `sudo docker compose up -d --force-recreate` – ein `docker compose exec …` danach
> läuft sonst noch mit den alten Werten. Prüfen, welcher Workflow im Container eingetragen ist (zeigt nur die
> Workflow-Nummer, nicht die geheime Signatur):
```bash
cd /opt/rmv-monitor && sudo docker compose exec -T collector sh -c 'echo "$TEAMS_WEBHOOK_URL" | grep -o "workflows/[0-9a-f-]*"'
```

### Variante: erst nur an mich (Chat mit dem Flow-Bot)
Zum Ausprobieren gehen die Meldungen statt in einen Kanal in den eigenen Chat:
1. Teams → **Workflows** → Vorlage **„Webhookwarnungen an … (Sie) senden“** → Workflow hinzufügen,
   Adresse wie oben in `monitor.env` eintragen.
2. Workflow **bearbeiten**. Er hat eine Weiche („Attachments is null“) mit zwei Schritten „Post card in a
   chat or channel“ (Zweig „Wahr“ und Zweig „Falsch“ in „For each“). **Beide** so einstellen:
   - Posten als: **Flow bot**
   - Posten in: **Chat with Flow bot**
   - Empfänger: die eigene Adresse aus der Auswahlliste
3. Im Zweig **„Wahr“** zusätzlich im Feld „Adaptive Card“ über **fx** diesen Ausdruck eintragen (nimmt die
   Karte aus dem Anhang, sonst den ganzen Inhalt):
```
string(coalesce(triggerBody()?['attachments']?[0]?['content'], triggerBody()))
```
4. Speichern, dann Schritt 4 von oben (`--force-recreate`, `test-teams`).

### Fehlerbilder
Fehler **im** Workflow sieht man nicht auf dem Server (Teams antwortet sofort mit „202 angenommen“), sondern
in Teams unter Workflows → Workflow → **Ausführungsverlauf**.

| Meldung | Ursache | Lösung |
|---|---|---|
| Server: `HTTP Error 400 … WorkflowTriggerIsNotEnabled … state 'Deleted'` | Adresse gehört zu einem gelöschten Workflow, oder Container nach Änderung an `monitor.env` nicht neu angelegt | Aktuelle Adresse in `monitor.env`, dann `--force-recreate` |
| Verlauf: „Call made for a thread which is not a ChatThread“ | Schritt postet in „Group chat“ / Notizen-Chat | Posten als Flow bot, Posten in „Chat with Flow bot“ |
| Verlauf: „Invalid ThreadId“ | wie oben, meist im zweiten (noch nicht umgestellten) Schritt | **beide** Schritte umstellen |
| Verlauf: „Property 'type' must be 'AdaptiveCard'“ | Zweig „Wahr“ postet den ganzen Inhalt statt der Karte | Ausdruck aus Schritt 3 der Variante eintragen |

## Überwachung von außen (healthchecks.io)
Fällt der ganze Server aus (Strom, Netz, Festplatte), kann er selbst nichts mehr melden. Dafür meldet sich der
Wächter alle 15 min bei healthchecks.io; bleibt das Lebenszeichen aus oder meldet der Wächter ein Problem,
benachrichtigt healthchecks.io selbst (Mail, Teams, App).

1. Konto anlegen auf https://healthchecks.io (kostenlos bis 20 Prüfungen).
2. **Add Check** → Name „RMV-Monitor Server“ → Schedule: **Period 15 minutes, Grace 30 minutes**.
3. Unter **Integrations** Mail (und optional Teams) einrichten.
4. Die Ping-Adresse des Checks kopieren (`https://hc-ping.com/…`, ein Geheimnis) und auf dem Server als
   `HEALTHCHECK_URL=…` eintragen:
```bash
sudo nano /etc/rmv-monitor/monitor.env
```
5. Wächter einmal starten; bei healthchecks.io muss der Check auf „up“ (grün) springen:
```bash
sudo systemctl start rmv-monitor-waechter.service && journalctl -u rmv-monitor-waechter -n 20 --no-pager
```
Ohne Problem sendet der Wächter ein normales Lebenszeichen, mit Problem `…/fail` mit der Problemliste.

## Speicherplatz und alte Messdaten
Gespeichert wird jede gesehene Abfahrt (etwa 300 Byte). Bei rund 80 Haltestellen sind das grob **120 MB am Tag**
(gemessen 12/2026: 627 MB nach 5,2 Tagen).
Der Collector löscht deshalb jede Nacht ab 3 Uhr Messungen, die älter sind als „Messdaten aufbewahren“
(Dashboard, Alarme & Benachrichtigung → Messbetrieb; Standard **30 Tage**, mindestens 30, 0 = unbegrenzt). Die Datei wird dabei nicht kleiner, wächst aber nicht weiter
(bei 30 Tagen etwa 3,6 GB): SQLite nutzt den frei gewordenen Platz für neue Messungen. Die Zeiträume der Alarme
sind deshalb auf höchstens 28 Tage begrenzt.

Sicherungen: lokal werden Sicherungen älter als `BEHALTEN_TAGE` Tage gelöscht (Standard 7, in
`/etc/rmv-monitor/sicherung.conf`; diese Datei geht dem Standard vor). Auf 7 Tage umstellen:
```bash
sudo sed -i 's/^BEHALTEN_TAGE=.*/BEHALTEN_TAGE=7/' /etc/rmv-monitor/sicherung.conf
```

Belegten Platz ansehen:
```bash
sudo du -sh /var/lib/rmv-monitor/*
```
```bash
df -h /var/lib/rmv-monitor
```
Probelauf (zählt nur, was gelöscht würde):
```bash
cd /opt/rmv-monitor && sudo docker compose run --rm collector rmv-monitor aufraeumen --probelauf
```
Sofort löschen statt nachts (z. B. bei knappem Platz; `--tage` frei wählbar, mindestens 30):
```bash
cd /opt/rmv-monitor && sudo docker compose run --rm collector rmv-monitor aufraeumen --tage 30
```
Im Protokoll des Collectors steht nachts „Alte Messdaten gelöscht (vor …): … Messungen, … Abfahrten“.

Vorher speichert der Collector die **Tageswerte** (Tabelle `daily_stats`, Schema 10: je Tag, Haltestelle und
Betreiber Fahrten, mit Echtzeit, Ausfälle; wenige KB am Tag). Daraus kommen „Verlauf“ und Trendpfeil im Dashboard;
sie bleiben beim Löschen erhalten. Beim ersten Lauf nach dem Update werden alle vorhandenen Tage nachgetragen
(Protokoll „Tageswerte gespeichert: N Tage (… bis …)“), danach jede Nacht der Vortag. Bis dahin zeigt das
Dashboard „Noch keine Tageswerte“ und keinen Trendpfeil.

## Sicherung
Sofort sichern:
```bash
sudo /opt/rmv-monitor/tools/sicherung.sh
```
Zeitplan prüfen:
```bash
systemctl list-timers 'rmv-monitor-*'
```

## Sicherung prüfen (monatlich, läuft auch automatisch)
Neueste Sicherung in einen Testordner entpacken, Datenbank prüfen, Dashboard damit starten, aufräumen –
ohne den Betrieb anzufassen:
```bash
sudo /opt/rmv-monitor/tools/probe-wiederherstellung.sh
```

## Ernstfall: Wiederherstellen
1. Sicherung zuerst prüfen (Dateiname anpassen):
   ```bash
   sudo /opt/rmv-monitor/tools/probe-wiederherstellung.sh /var/lib/rmv-monitor/sicherungen/rmv-monitor-JJJJMMTT-HHMMSS.tar.gz
   ```
2. Heutigen Stand trotzdem sichern:
   ```bash
   sudo /opt/rmv-monitor/tools/sicherung.sh
   ```
3. Dienste anhalten:
   ```bash
   cd /opt/rmv-monitor && sudo docker compose down
   ```
4. Daten zurückspielen:
   ```bash
   sudo rm -f /var/lib/rmv-monitor/daten/monitor.sqlite /var/lib/rmv-monitor/daten/monitor.sqlite-wal /var/lib/rmv-monitor/daten/monitor.sqlite-shm
   ```
   ```bash
   sudo tar -C /var/lib/rmv-monitor/daten -xzf /var/lib/rmv-monitor/sicherungen/rmv-monitor-JJJJMMTT-HHMMSS.tar.gz monitor.sqlite
   ```
5. Rechte setzen, prüfen, starten:
   ```bash
   sudo chown -R 1001:1001 /var/lib/rmv-monitor/daten
   ```
   ```bash
   sudo docker compose run --rm collector rmv-monitor selfcheck
   ```
   ```bash
   sudo docker compose up -d
   ```

Neuer Server: Docker installieren, Ersteinrichtung wie oben, dann `monitor.toml` aus der Sicherung
(`tar -xzf … monitor.toml`) nach `/etc/rmv-monitor/` und `monitor.env` neu anlegen (chmod 600), danach Schritte 3–5.

## Netz mit eigenem Proxy / TLS-Prüfung
Wenn `docker build` keine Pakete laden kann, lassen sich Dockerfile und Build-Argumente umlenken, z. B.:
```bash
sudo RMV_MONITOR_BUILD_ARGS="--build-arg HTTPS_PROXY=http://proxy:3128" tools/update.sh
```

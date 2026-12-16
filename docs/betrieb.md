# Betrieb

Alle Befehle als root bzw. mit `sudo`, im Programmordner `/opt/rmv-monitor`.

## Übersicht
| Was | Wo |
|---|---|
| Programmordner | `/opt/rmv-monitor` (Git-Klon) |
| Dienste | Docker Compose, Projekt `rmv-monitor`: `collector`, `dashboard`; Container laufen als `pwuser` (uid 1001), Neustart automatisch |
| Dashboard | `http://127.0.0.1:8502` – von außen nur über den Reverse-Proxy (HTTPS) |
| Konfiguration | `/etc/rmv-monitor/monitor.toml` (Takt, Schwellen, Haltestellen zur Übernahme; wirkt ab nächstem Takt) |
| Geheimnisse | `/etc/rmv-monitor/monitor.env` (chmod 600, SMTP) |
| Daten | `/var/lib/rmv-monitor/daten/monitor.sqlite` (gehört uid 1001) |
| Sicherungen | lokal: `/var/lib/rmv-monitor/sicherungen/` · zweiter Ort: `ZWEITER_ORT` in `/etc/rmv-monitor/sicherung.conf` |
| Protokolle | Update: `/var/log/rmv-monitor/update.log` · Sicherung: `/var/log/rmv-monitor/sicherung.log` · Dienste: `docker compose logs` |
| Zeitpläne | systemd: `rmv-monitor-sicherung.timer` (täglich 02:40), `rmv-monitor-probe.timer` (monatlich am 1., 03:20) |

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
Haltestellen am einfachsten im Dashboard unter „Haltestellen verwalten“ anlegen (nur Name). Optional in der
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

## Update
Ein Befehl: holen → Sicherung → Tests im Prüf-Image (als Dienst-Benutzer) → Image bauen → Prüfung mit echten
Daten inkl. Live-Abruf einer Haltestelle → Umschalten → Gesundheitsprüfung. Bei jedem Fehler automatischer Rücksprung
(Code und Image) und Mail. Nur nach grüner CI ausführen.
```bash
cd /opt/rmv-monitor && sudo tools/update.sh
```
Abnahmetest des Rücksprungs (schlägt absichtlich nach dem Umschalten fehl, alter Stand muss weiterlaufen):
```bash
sudo tools/update.sh --absichtlich-fehlschlagen
```
Hinweis: Ändert ein Update das Datenbankschema, kann der alte Stand die neue Datenbank ggf. nicht lesen.
Dann nach einem Rücksprung die Sicherung von direkt vor dem Update zurückspielen (siehe Ernstfall).
Beispiel: Seit den Einstellungen im Dashboard hat die Datenbank Schema 3. Springt dieses Update nach dem
Umschalten zurück, meldet der alte Stand im Protokoll „Datenbank hat Schema 3, Programm kennt nur 2“.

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

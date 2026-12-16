#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR
# Einmalige Einrichtung auf dem Server (als root, im Repository-Ordner, z. B. /opt/rmv-monitor):
#   sudo tools/einrichten.sh
# Wiederholbar: vorhandene Konfiguration und Daten bleiben unverändert.
set -Eeuo pipefail
source "$(dirname "$0")/gemeinsam.sh"

[[ $EUID -eq 0 ]] || { echo "Bitte als root ausführen (sudo)."; exit 1; }
command -v docker >/dev/null || { echo "Docker fehlt."; exit 1; }
docker compose version >/dev/null || { echo "Docker-Compose-Plugin fehlt."; exit 1; }

log "Ordner und Rechte"
install -d -m 755 -o root -g root "$ETC_DIR"
install -d -m 750 -o "$SERVICE_UID" -g "$SERVICE_UID" "$DATA_DIR"
install -d -m 700 -o root -g root "$BACKUP_DIR"
install -d -m 750 -o root -g root "$LOG_DIR"
chown -R "$SERVICE_UID:$SERVICE_UID" "$DATA_DIR"

if [[ ! -f "$ETC_DIR/monitor.toml" ]]; then
  install -m 644 -o root -g root "$REPO_DIR/config/monitor.beispiel.toml" "$ETC_DIR/monitor.toml"
  log "Konfiguration angelegt: $ETC_DIR/monitor.toml (Haltestellen eintragen!)"
fi
if [[ ! -f "$ETC_DIR/monitor.env" ]]; then
  install -m 600 -o root -g root "$REPO_DIR/.env.beispiel" "$ETC_DIR/monitor.env"
  log "Geheimnis-Datei angelegt: $ETC_DIR/monitor.env (SMTP-Daten eintragen, chmod 600)"
fi
chmod 600 "$ETC_DIR/monitor.env"
if [[ ! -f "$ETC_DIR/sicherung.conf" ]]; then
  cat > "$ETC_DIR/sicherung.conf" <<'CONF'
# Zweiter Ort für Sicherungen: Ordner (z. B. NAS-Mount) oder rsync-Ziel "benutzer@host:/pfad"
ZWEITER_ORT=""
# Sicherungen älter als N Tage werden gelöscht (lokal)
BEHALTEN_TAGE=14
CONF
  chmod 600 "$ETC_DIR/sicherung.conf"
  log "Sicherungs-Einstellungen angelegt: $ETC_DIR/sicherung.conf"
fi

log "Image bauen"
bauen --target runtime --build-arg GIT_REV="$(git -C "$REPO_DIR" rev-parse --short HEAD)" \
  -t rmv-monitor:latest "$REPO_DIR"

if [[ -d /run/systemd/system && -z "${RMV_MONITOR_OHNE_SYSTEMD:-}" ]]; then
log "Zeitpläne (systemd): tägliche Sicherung 02:40, monatliche Probe-Wiederherstellung"
cat > /etc/systemd/system/rmv-monitor-sicherung.service <<UNIT
[Unit]
Description=RMV-Monitor Sicherung
[Service]
Type=oneshot
ExecStart=$REPO_DIR/tools/sicherung.sh
UNIT
cat > /etc/systemd/system/rmv-monitor-sicherung.timer <<'UNIT'
[Unit]
Description=RMV-Monitor Sicherung täglich
[Timer]
OnCalendar=*-*-* 02:40
Persistent=true
[Install]
WantedBy=timers.target
UNIT
cat > /etc/systemd/system/rmv-monitor-probe.service <<UNIT
[Unit]
Description=RMV-Monitor Probe-Wiederherstellung
[Service]
Type=oneshot
ExecStart=$REPO_DIR/tools/probe-wiederherstellung.sh
UNIT
cat > /etc/systemd/system/rmv-monitor-probe.timer <<'UNIT'
[Unit]
Description=RMV-Monitor Probe-Wiederherstellung monatlich
[Timer]
OnCalendar=*-*-01 03:20
Persistent=true
[Install]
WantedBy=timers.target
UNIT
log "Zeitpläne (systemd): Wächter alle 15 min, Lagebericht täglich 06:30"
waechter_env="Environment=RMV_MONITOR_ETC_DIR=$ETC_DIR RMV_MONITOR_VAR_DIR=$VAR_DIR RMV_MONITOR_REPO_DIR=$REPO_DIR"
cat > /etc/systemd/system/rmv-monitor-waechter.service <<UNIT
[Unit]
Description=RMV-Monitor Wächter (Container, Sicherung, Speicher)
[Service]
Type=oneshot
$waechter_env
ExecStart=/usr/bin/python3 $REPO_DIR/tools/waechter.py pruefen
UNIT
cat > /etc/systemd/system/rmv-monitor-waechter.timer <<'UNIT'
[Unit]
Description=RMV-Monitor Wächter alle 15 Minuten
[Timer]
OnCalendar=*:0/15
Persistent=true
[Install]
WantedBy=timers.target
UNIT
cat > /etc/systemd/system/rmv-monitor-lagebericht.service <<UNIT
[Unit]
Description=RMV-Monitor Lagebericht
[Service]
Type=oneshot
$waechter_env
ExecStart=/usr/bin/python3 $REPO_DIR/tools/waechter.py lagebericht
UNIT
cat > /etc/systemd/system/rmv-monitor-lagebericht.timer <<'UNIT'
[Unit]
Description=RMV-Monitor Lagebericht täglich
[Timer]
OnCalendar=*-*-* 06:30 Europe/Berlin
Persistent=true
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now rmv-monitor-sicherung.timer rmv-monitor-probe.timer \
  rmv-monitor-waechter.timer rmv-monitor-lagebericht.timer
else
  log "WARNUNG: kein systemd – Zeitpläne für Sicherung/Probe/Wächter/Lagebericht nicht eingerichtet"
fi

log "Dienste starten"
compose up -d
compose ps
log "Fertig. Nächste Schritte: siehe docs/betrieb.md"

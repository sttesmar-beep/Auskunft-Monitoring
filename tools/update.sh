#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR
# Ein Befehl für Updates (als root im Repository-Ordner):   sudo tools/update.sh
# Ablauf: holen → Sicherung → Tests im Prüf-Image als Dienst-Benutzer → Image bauen → Prüfung mit echten Daten
#         → Umschalten → Gesundheitsprüfung. Bei jedem Fehler automatischer Rücksprung auf den alten Stand.
# Optionen:  --branch NAME (Standard: aktueller Branch)
#            --absichtlich-fehlschlagen   (Abnahme: Rücksprung testen)
#            --ohne-live                  (Prüfung ohne Live-Abruf bei rmv.de)
set -Eeuo pipefail
source "$(dirname "$0")/gemeinsam.sh"
cd "$REPO_DIR"

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
FEHLSCHLAGEN=0
LIVE="--live"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --branch) BRANCH="$2"; shift 2 ;;
    --absichtlich-fehlschlagen) FEHLSCHLAGEN=1; shift ;;
    --ohne-live) LIVE=""; shift ;;
    *) echo "Unbekannte Option: $1"; exit 2 ;;
  esac
done

mkdir -p "$LOG_DIR"
exec 9>/run/lock/rmv-monitor-update.lock
flock -n 9 || { echo "Ein Update läuft bereits."; exit 1; }
exec > >(tee -a "$LOG_DIR/update.log") 2>&1

alt_rev="$(git rev-parse HEAD)"
umgeschaltet=0

ruecksprung() {
  log "FEHLER in Zeile $1 – Rücksprung auf $alt_rev"
  trap - ERR
  set +e
  git reset -q --hard "$alt_rev"
  if [[ $umgeschaltet -eq 1 ]] && docker image inspect rmv-monitor:vorher >/dev/null 2>&1; then
    docker tag rmv-monitor:vorher rmv-monitor:latest
    compose up -d
  fi
  melden "Update fehlgeschlagen" "Update auf $(hostname) fehlgeschlagen, alter Stand $alt_rev läuft weiter. Protokoll: $LOG_DIR/update.log"
  log "Rücksprung abgeschlossen, alter Stand läuft"
  exit 1
}
trap 'ruecksprung $LINENO' ERR

log "=== Update startet (Branch $BRANCH, Stand $alt_rev)"
git fetch -q origin "$BRANCH"
git merge -q --ff-only "origin/$BRANCH"
neu_rev="$(git rev-parse HEAD)"
log "Neuer Stand: $neu_rev"

log "Sicherung vor dem Update"
"$REPO_DIR/tools/sicherung.sh"

log "Tests im Prüf-Image (als Dienst-Benutzer)"
bauen -q --target test -t rmv-monitor:test .
docker run --rm --shm-size=512m rmv-monitor:test

log "Laufzeit-Image bauen"
bauen -q --target runtime --build-arg GIT_REV="$(git rev-parse --short HEAD)" -t rmv-monitor:kandidat .

log "Prüfung mit echten Daten und echter Konfiguration ${LIVE:+(inkl. Live-Abruf)}"
docker run --rm --shm-size=512m --env-file "$RMV_MONITOR_ENV_FILE" -v "$DATA_DIR:/data" \
  -v "$RMV_MONITOR_CONFIG_FILE:/config/monitor.toml:ro" rmv-monitor:kandidat rmv-monitor selfcheck $LIVE

log "Umschalten"
if docker image inspect rmv-monitor:latest >/dev/null 2>&1; then docker tag rmv-monitor:latest rmv-monitor:vorher; fi
docker tag rmv-monitor:kandidat rmv-monitor:latest
umgeschaltet=1
compose up -d

log "Gesundheitsprüfung"
[[ $FEHLSCHLAGEN -eq 0 ]] || { log "Absichtlicher Fehlschlag (Abnahmetest)"; false; }
gesund=0
for _ in $(seq 1 30); do
  dash="$(docker inspect -f '{{.State.Health.Status}}' "$(compose ps -q dashboard)" 2>/dev/null || echo fehlt)"
  coll="$(docker inspect -f '{{.State.Status}}/{{.RestartCount}}' "$(compose ps -q collector)" 2>/dev/null || echo fehlt)"
  if [[ "$dash" == healthy && "$coll" == running/0 ]]; then gesund=1; break; fi
  sleep 5
done
[[ $gesund -eq 1 ]] || { log "Dienste nicht gesund: dashboard=$dash collector=$coll"; false; }
compose exec -T collector rmv-monitor selfcheck

log "Aufräumen"
docker_aufraeumen

log "=== Update erfolgreich: $alt_rev → $neu_rev"

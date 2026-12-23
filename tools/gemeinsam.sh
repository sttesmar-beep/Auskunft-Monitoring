# shellcheck shell=bash disable=SC2034
# Gemeinsame Einstellungen für die Betriebsskripte (wird per "source" geladen).
# Alle Pfade per Umgebungsvariable umlenkbar (für Tests).
REPO_DIR="${RMV_MONITOR_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
ETC_DIR="${RMV_MONITOR_ETC_DIR:-/etc/rmv-monitor}"
VAR_DIR="${RMV_MONITOR_VAR_DIR:-/var/lib/rmv-monitor}"
LOG_DIR="${RMV_MONITOR_LOG_DIR:-/var/log/rmv-monitor}"
DATA_DIR="$VAR_DIR/daten"
BACKUP_DIR="$VAR_DIR/sicherungen"
SERVICE_UID=1001   # pwuser im Image
export RMV_MONITOR_DATA_DIR="$DATA_DIR"
export RMV_MONITOR_CONFIG_FILE="$ETC_DIR/monitor.toml"
export RMV_MONITOR_ENV_FILE="$ETC_DIR/monitor.env"

# Sicherungs-Einstellungen (ZWEITER_ORT, BEHALTEN_TAGE)
BEHALTEN_TAGE=7
ZWEITER_ORT=""
# shellcheck disable=SC1091
[[ -f "$ETC_DIR/sicherung.conf" ]] && source "$ETC_DIR/sicherung.conf"

# Image bauen. Für Netze mit eigenem Proxy/TLS-Prüfung umlenkbar:
#   RMV_MONITOR_DOCKERFILE=…  RMV_MONITOR_BUILD_ARGS="--build-arg HTTPS_PROXY=…"
bauen() {
  # shellcheck disable=SC2086  # BUILD_ARGS bewusst aufgeteilt
  docker build -f "${RMV_MONITOR_DOCKERFILE:-$REPO_DIR/Dockerfile}" ${RMV_MONITOR_BUILD_ARGS:-} "$@"
}

# Zusatzdatei auf dem Server (Traefik-Anbindung, Passwort-Hash): nur dort, nie im Repository
OVERRIDE_FILE="$ETC_DIR/compose.override.yaml"
compose() {
  local files=(-f "$REPO_DIR/compose.yaml")
  [[ -f "$OVERRIDE_FILE" ]] && files+=(-f "$OVERRIDE_FILE")
  docker compose --project-directory "$REPO_DIR" "${files[@]}" "$@"
}

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }

# Betriebsmeldung per Mail: direkt vom Server (tools/waechter.py, ohne Docker), notfalls über das Image.
# Ohne Mail-Einrichtung nur Protokoll.
melden() {
  local betreff="$1" text="$2"
  python3 "$REPO_DIR/tools/waechter.py" melden "$betreff" "$text" >/dev/null 2>&1 && return 0
  compose run --rm --no-deps -T collector rmv-monitor notify "$betreff" "$text" >/dev/null 2>&1 \
    || log "WARNUNG: Meldung konnte nicht gesendet werden: $betreff"
}

# Nach einem erfolgreichen Update: Images ohne Namen (z. B. das vorletzte „vorher“, alte Prüf-Images) und
# Build-Zwischenspeicher älter als 7 Tage entfernen. Benannte Images bleiben (latest, vorher für den Rücksprung,
# Images anderer Projekte). Ein Fehler hier bricht nichts ab: Der neue Stand läuft zu diesem Zeitpunkt schon.
docker_aufraeumen() {
  if docker image prune -f >/dev/null && docker builder prune -f --filter until=168h >/dev/null; then
    log "Docker aufgeräumt (Images ohne Namen, Build-Zwischenspeicher > 7 Tage), frei: $(df -h --output=avail / | tail -n 1 | tr -d ' ')"
  else
    log "WARNUNG: Aufräumen von Docker fehlgeschlagen (Update trotzdem erfolgreich)"
  fi
}

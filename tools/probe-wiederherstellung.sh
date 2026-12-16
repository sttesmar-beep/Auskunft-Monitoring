#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR
# Probe-Wiederherstellung, ohne den Betrieb anzufassen: neueste (oder angegebene) Sicherung in einen
# Testordner entpacken, Datenbank prüfen, Dashboard damit starten, aufräumen.
#   sudo tools/probe-wiederherstellung.sh [sicherung.tar.gz]
set -Eeuo pipefail
source "$(dirname "$0")/gemeinsam.sh"

mkdir -p "$LOG_DIR"
exec > >(tee -a "$LOG_DIR/sicherung.log") 2>&1

datei="${1:-$(find "$BACKUP_DIR" -maxdepth 1 -name "rmv-monitor-*.tar.gz" -printf "%T@ %p\n" 2>/dev/null | sort -rn | head -1 | cut -d" " -f2-)}"
[[ -n "$datei" && -f "$datei" ]] || { log "FEHLER: keine Sicherung gefunden"; exit 1; }

test_dir="$(mktemp -d /tmp/rmv-probe.XXXXXX)"
name="rmv-monitor-probe-$$"
aufraeumen() { docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$test_dir"; }
fehler() {
  log "FEHLER: Probe-Wiederherstellung von $datei fehlgeschlagen"
  melden "Probe-Wiederherstellung fehlgeschlagen" "Sicherung $datei ließ sich nicht wiederherstellen."
  aufraeumen
  exit 1
}
trap fehler ERR

log "Probe-Wiederherstellung: $datei"
tar -C "$test_dir" -xzf "$datei"
chown -R "$SERVICE_UID:$SERVICE_UID" "$test_dir"
chmod 755 "$test_dir"
run_probe() {
  docker run --rm -v "$test_dir:/data" -v "$test_dir/monitor.toml:/config/monitor.toml:ro" rmv-monitor:latest "$@"
}
run_probe rmv-monitor selfcheck

docker run -d --name "$name" -v "$test_dir:/data" -v "$test_dir/monitor.toml:/config/monitor.toml:ro" \
  rmv-monitor:latest rmv-monitor-dashboard >/dev/null
for _ in $(seq 1 30); do
  if docker exec "$name" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=3)" 2>/dev/null; then
    log "Dashboard mit wiederhergestellten Daten gestartet"
    aufraeumen
    log "Probe-Wiederherstellung OK"
    exit 0
  fi
  sleep 2
done
log "Dashboard startete nicht"
false

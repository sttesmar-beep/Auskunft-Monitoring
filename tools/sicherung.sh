#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR
# Sicherung: konsistente Kopie der Datenbank + Konfiguration (ohne Geheimnisse) als .tar.gz,
# Kopie an den zweiten Ort, alte Stände aufräumen. Als root:  sudo tools/sicherung.sh
set -Eeuo pipefail
source "$(dirname "$0")/gemeinsam.sh"

mkdir -p "$LOG_DIR"
exec > >(tee -a "$LOG_DIR/sicherung.log") 2>&1

fehler() {
  log "FEHLER: Sicherung fehlgeschlagen (Zeile $1)"
  echo "FEHLER $(date -Is)" > "$BACKUP_DIR/letzter-status"
  melden "Sicherung fehlgeschlagen" "Sicherung auf $(hostname) fehlgeschlagen. Protokoll: $LOG_DIR/sicherung.log"
  exit 1
}
trap 'fehler $LINENO' ERR

stamp="$(date +%Y%m%d-%H%M%S)"
tmp="$DATA_DIR/.sicherung"
log "Sicherung $stamp startet"
rm -rf "$tmp"
install -d -m 750 -o "$SERVICE_UID" -g "$SERVICE_UID" "$tmp"
compose run --rm --no-deps -T collector rmv-monitor backup /data/.sicherung/monitor.sqlite
cp "$ETC_DIR/monitor.toml" "$tmp/monitor.toml"
ziel="$BACKUP_DIR/rmv-monitor-$stamp.tar.gz"
tar -C "$tmp" -czf "$ziel.teil" monitor.sqlite monitor.toml
mv "$ziel.teil" "$ziel"
chmod 600 "$ziel"
rm -rf "$tmp"
log "Lokal: $ziel ($(du -h "$ziel" | cut -f1))"

if [[ -n "$ZWEITER_ORT" ]]; then
  if [[ "$ZWEITER_ORT" == *:* ]]; then
    rsync -a "$ziel" "$ZWEITER_ORT/"
  else
    [[ -d "$ZWEITER_ORT" ]] || { log "Zweiter Ort fehlt: $ZWEITER_ORT"; false; }
    cp "$ziel" "$ZWEITER_ORT/"
  fi
  log "Zweiter Ort: $ZWEITER_ORT"
else
  log "WARNUNG: kein zweiter Ort eingerichtet ($ETC_DIR/sicherung.conf)"
fi

find "$BACKUP_DIR" -maxdepth 1 -name 'rmv-monitor-*.tar.gz' -mtime +"$BEHALTEN_TAGE" -print -delete
echo "OK $(date -Is) $ziel" > "$BACKUP_DIR/letzter-status"
log "Sicherung fertig"

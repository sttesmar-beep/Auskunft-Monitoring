#!/usr/bin/env bash
# Dashboard über Traefik mit HTTPS und Passwort erreichbar machen:
#   https://SERVERNAME/rmv-monitor  (Anmeldefenster des Browsers)
# Schreibt /etc/rmv-monitor/compose.override.yaml (chmod 600, nur root) mit Benutzer und bcrypt-Hash.
# Das Passwort wird verdeckt abgefragt; Passwort und Hash erscheinen nie auf dem Bildschirm.
# Erneut aufrufen = Passwort ändern (Datei wird neu geschrieben).
#
# Aufruf:  sudo tools/zugang.sh BENUTZER SERVERNAME
# Beispiel: sudo tools/zugang.sh team srv1454264.hstgr.cloud
# Danach:  sudo tools/update.sh   (oder nur das Dashboard neu starten, siehe docs/betrieb.md)
set -Eeuo pipefail
# shellcheck source-path=SCRIPTDIR
source "$(dirname "${BASH_SOURCE[0]}")/gemeinsam.sh"

BASE_PATH="rmv-monitor"
# Hash-Erzeugung: htpasswd aus dem offiziellen Apache-Image (kein Paket auf dem Server nötig).
# Für Tests umlenkbar.
HTPASSWD="${RMV_MONITOR_HTPASSWD:-docker run --rm -i httpd:2.4-alpine htpasswd}"

fehler() { echo "FEHLER: $*" >&2; exit 1; }

[[ $# -eq 2 ]] || fehler "Aufruf: sudo tools/zugang.sh BENUTZER SERVERNAME (z. B. team srv1454264.hstgr.cloud)"
user="$1"
host="$2"
[[ "$user" =~ ^[A-Za-z0-9._-]{1,32}$ ]] || fehler "Benutzername nur aus A-Z a-z 0-9 . _ - (höchstens 32 Zeichen)"
[[ "$host" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$ ]] || fehler "Servername ungültig: $host"

read -r -s -p "Neues Passwort für $user: " pw1 || true
echo >&2
read -r -s -p "Passwort wiederholen: " pw2 || true
echo >&2
[[ "$pw1" == "$pw2" ]] || fehler "Die Passwörter stimmen nicht überein."
(( ${#pw1} >= 12 )) || fehler "Das Passwort muss mindestens 12 Zeichen haben."

# Passwort nur über stdin weitergeben (nicht als Argument: wäre in der Prozessliste sichtbar)
# bcrypt Stufe 10: Traefik prüft bei jeder Anfrage, höhere Stufen bremsen den Seitenaufbau spürbar
# shellcheck disable=SC2086  # HTPASSWD bewusst aufgeteilt (Befehl mit Argumenten)
entry="$(printf '%s\n' "$pw1" | $HTPASSWD -niB -C 10 "$user" | tr -d '\r\n')"
unset pw1 pw2
[[ "$entry" == "$user:\$2"* ]] || fehler "Hash konnte nicht erzeugt werden."
entry="${entry//\$/\$\$}"   # Compose: \$ als \$\$ schreiben

umask 077
tmp="$(mktemp "$ETC_DIR/.compose.override.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
cat > "$tmp" <<EOF
# Erzeugt von tools/zugang.sh – enthält einen Passwort-Hash: nur root lesbar, nie ins Repository.
# Dashboard: https://$host/$BASE_PATH (Traefik, HTTPS, Passwort, Bremse gegen Passwort-Raten)
services:
  dashboard:
    environment:
      RMV_MONITOR_BASE_PATH: $BASE_PATH
    labels:
      traefik.enable: "true"
      traefik.http.routers.rmv-monitor.entrypoints: websecure
      traefik.http.routers.rmv-monitor.rule: Host(\`$host\`) && PathPrefix(\`/$BASE_PATH\`)
      traefik.http.routers.rmv-monitor.tls.certresolver: letsencrypt
      traefik.http.routers.rmv-monitor.middlewares: rmv-monitor-bremse,rmv-monitor-auth
      traefik.http.middlewares.rmv-monitor-auth.basicauth.realm: RMV-Monitor
      traefik.http.middlewares.rmv-monitor-auth.basicauth.users: "$entry"
      # Bremse je IP-Adresse: im Mittel 20 Anfragen/s, Polster 400 (erster Seitenaufbau lädt ~150 Dateien)
      traefik.http.middlewares.rmv-monitor-bremse.ratelimit.average: "20"
      traefik.http.middlewares.rmv-monitor-bremse.ratelimit.period: 1s
      traefik.http.middlewares.rmv-monitor-bremse.ratelimit.burst: "400"
      traefik.http.services.rmv-monitor.loadbalancer.server.port: "8501"
EOF
chmod 600 "$tmp"
if [[ $EUID -eq 0 ]]; then chown root:root "$tmp"; fi
mv -f "$tmp" "$OVERRIDE_FILE"
trap - EXIT
log "Zugang für $user gespeichert: $OVERRIDE_FILE"
log "Jetzt übernehmen: sudo tools/update.sh   – danach https://$host/$BASE_PATH öffnen"

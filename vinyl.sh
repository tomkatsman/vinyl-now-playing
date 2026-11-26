#!/usr/bin/env bash
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_MAIN="$APP_DIR/src/main.py"
PID=$(pgrep -f "$APP_MAIN" | head -1)

case "$1" in
  restart)  [ -n "$PID" ] && kill -USR1 "$PID" && echo "Restarted (PID $PID)" || echo "Not running" ;;
  skip)     [ -n "$PID" ] && kill -USR2 "$PID" && echo "Skipped (PID $PID)" || echo "Not running" ;;
  prev)     [ -n "$PID" ] && echo "prev" > /tmp/vinyl_cmd && echo "Vorige track (PID $PID)" || echo "Not running" ;;
  reload)   [ -n "$PID" ] && echo "reload" > /tmp/vinyl_cmd && echo "Discogs collectie wordt herladen (PID $PID)" || echo "Not running" ;;
  stop)     sudo systemctl stop vinyl && echo "Stopped" ;;
  reboot)   sudo systemctl restart vinyl && echo "Herstart voltooid" ;;
  start)    sudo systemctl start vinyl && echo "Started" ;;
  status)   echo "Service: $(systemctl is-active vinyl) (autostart: $(systemctl is-enabled vinyl 2>/dev/null))"
            [ -n "$PID" ] && echo "Running (PID $PID)" || echo "Not running" ;;
  log)      tail -f ~/vinyl.log ;;
  install-service)
    sudo cp "$APP_DIR/systemd/vinyl.service" /etc/systemd/system/vinyl.service
    sudo systemctl daemon-reload
    sudo systemctl enable vinyl
    echo "Service geïnstalleerd en ingeschakeld bij opstarten"
    ;;
  help|*)
    echo "Vinyl Now Playing — beschikbare commando's:"
    echo "  start    Start de herkenning op de achtergrond"
    echo "  stop     Stop de herkenning"
    echo "  reboot   Stop en herstart de herkenning"
    echo "  restart  Reset herkenning zonder herstart (SIGUSR1)"
    echo "  skip     Sla huidige track over"
    echo "  prev     Ga terug naar vorige track"
    echo "  status   Toon of het proces actief is"
    echo "  install-service  Installeer/update de autostart-service"
    echo "  log      Volg het live logbestand"
    echo "  reload   Haal Discogs collectie opnieuw op"
    echo "  help     Toon dit overzicht"
    ;;
esac

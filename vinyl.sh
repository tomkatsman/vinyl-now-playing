#!/usr/bin/env bash
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_MAIN="$APP_DIR/src/main.py"
PID=$(pgrep -f "$APP_MAIN" | head -1)

case "$1" in
  restart)  [ -n "$PID" ] && kill -USR1 "$PID" && echo "Restarted (PID $PID)" || echo "Not running" ;;
  skip)     [ -n "$PID" ] && kill -USR2 "$PID" && echo "Skipped (PID $PID)" || echo "Not running" ;;
  prev)     [ -n "$PID" ] && echo "prev" > /tmp/vinyl_cmd && echo "Vorige track (PID $PID)" || echo "Not running" ;;
  reload)   [ -n "$PID" ] && echo "reload" > /tmp/vinyl_cmd && echo "Discogs collectie wordt herladen (PID $PID)" || echo "Not running" ;;
  stop)     [ -n "$PID" ] && kill "$PID" && echo "Stopped (PID $PID)" || echo "Not running" ;;
  reboot)
    [ -n "$PID" ] && kill "$PID" || true
    for i in $(seq 1 10); do pgrep -f "$APP_MAIN" > /dev/null || break; sleep 1; done
    pkill -9 -f "$APP_MAIN" 2>/dev/null || true
    cd "$(dirname "$0")" && nohup bash start_vinyl.sh > ~/vinyl.log 2>&1 &
    echo "Herstart voltooid"
    ;;
  start)    cd "$(dirname "$0")" && nohup bash start_vinyl.sh > ~/vinyl.log 2>&1 & echo "Started" ;;
  status)   [ -n "$PID" ] && echo "Running (PID $PID)" || echo "Not running" ;;
  log)      tail -f ~/vinyl.log ;;
  help|*)
    echo "Vinyl Now Playing — beschikbare commando's:"
    echo "  start    Start de herkenning op de achtergrond"
    echo "  stop     Stop de herkenning"
    echo "  reboot   Stop en herstart de herkenning"
    echo "  restart  Reset herkenning zonder herstart (SIGUSR1)"
    echo "  skip     Sla huidige track over"
    echo "  prev     Ga terug naar vorige track"
    echo "  status   Toon of het proces actief is"
    echo "  log      Volg het live logbestand"
    echo "  reload   Haal Discogs collectie opnieuw op"
    echo "  help     Toon dit overzicht"
    ;;
esac

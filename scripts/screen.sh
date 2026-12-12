#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  Gestione di bot e sito in screen, senza mai creare doppioni
#
#  bash scripts/screen.sh start      avvia bot e sito (solo se non già attivi)
#  bash scripts/screen.sh stop       ferma entrambi
#  bash scripts/screen.sh restart    riavvia entrambi
#  bash scripts/screen.sh status     mostra cosa è attivo
#  bash scripts/screen.sh log bot    si collega alla screen del bot (uscita: Ctrl+A poi D)
#
#  Si può limitare a uno solo:  bash scripts/screen.sh restart bot   |   ... web
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

POETRY=$(command -v poetry || echo "$HOME/.local/bin/poetry")
declare -A NAME=([bot]=smdown_bot [web]=smdown_web)
declare -A CMD=([bot]="$POETRY run python3 run.py" [web]="$POETRY run gunicorn -c gunicorn.conf.py run_api:app")

pid_of() {  # PID dell'istanza che tiene il lock (o vuoto)
  "$POETRY" run python3 -c "from core.singleton import running_pid; p=running_pid('$1'); print(p or '')" 2>/dev/null
}
screens() { screen -ls 2>/dev/null | grep -oE "[0-9]+\.${NAME[$1]}\b" ; }

start() {
  local pid; pid=$(pid_of "$1")
  if [ -n "$pid" ]; then echo "✅ $1 già attivo (PID $pid) — non ne avvio un altro"; return; fi
  # chiude eventuali screen rimaste vuote con lo stesso nome
  for s in $(screens "$1"); do screen -S "$s" -X quit; done
  screen -dmS "${NAME[$1]}" bash -c "${CMD[$1]}; echo; echo '⏹ terminato, premi invio'; read"
  sleep 4
  pid=$(pid_of "$1")
  if [ -n "$pid" ]; then echo "🚀 $1 avviato (PID $pid, screen ${NAME[$1]})"
  else echo "❌ $1 non è partito: guarda il log con  bash scripts/screen.sh log $1"; fi
}

stop() {
  local pid; pid=$(pid_of "$1")
  [ -n "$pid" ] && kill "$pid" 2>/dev/null
  for i in $(seq 1 20); do [ -z "$(pid_of "$1")" ] && break; sleep 0.5; done
  [ -n "$(pid_of "$1")" ] && kill -9 "$(pid_of "$1")" 2>/dev/null
  for s in $(screens "$1"); do screen -S "$s" -X quit; done
  echo "⏹ $1 fermato"
}

status() {
  local pid; pid=$(pid_of "$1")
  local n; n=$(screens "$1" | wc -l)
  if [ -n "$pid" ]; then echo "🟢 $1: attivo (PID $pid) · screen: $n"
  else echo "⚪ $1: fermo · screen: $n"; fi
  [ "$n" -gt 1 ] && echo "   ⚠️  $n screen con lo stesso nome: 'bash scripts/screen.sh restart $1' le riordina"
}

ACTION=${1:-status}; shift || true
TARGETS=("$@"); [ ${#TARGETS[@]} -eq 0 ] && TARGETS=(bot web)
case "$ACTION" in
  start)   for t in "${TARGETS[@]}"; do start "$t"; done ;;
  stop)    for t in "${TARGETS[@]}"; do stop "$t"; done ;;
  restart) for t in "${TARGETS[@]}"; do stop "$t"; start "$t"; done ;;
  status)  for t in "${TARGETS[@]}"; do status "$t"; done ;;
  log)     screen -r "${NAME[${TARGETS[0]}]}" ;;
  *) sed -n '2,13p' "$0"; exit 1 ;;
esac

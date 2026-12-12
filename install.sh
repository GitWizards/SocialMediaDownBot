#!/usr/bin/env bash
# Installazione / aggiornamento in un colpo solo:  bash install.sh
set -euo pipefail
cd "$(dirname "$0")"

echo "▶ Social Media Downloader v$(cat VERSION)"

command -v ffmpeg >/dev/null || echo "⚠️  ffmpeg non trovato: installalo con 'sudo apt install ffmpeg'"

command -v poetry >/dev/null || { echo "❌ Poetry non trovato: https://python-poetry.org/docs/#installation"; exit 1; }
echo "▶ Poetry $(poetry --version | grep -oE '[0-9]+(\.[0-9]+)+')"

# ambiente virtuale in ./.venv (vedi poetry.toml): percorsi stabili per systemd
poetry config virtualenvs.in-project true --local
echo "▶ Installo le dipendenze (poetry.lock)…"
poetry install --no-root --only main --no-interaction

if [ ! -f .env ]; then
  cp .env.example .env
  # recupera token e admin dal vecchio config.py, se presente
  if [ -f config.py ]; then
    TOKEN=$(poetry run python -c "import config;print(getattr(config,'TOKEN',''))" 2>/dev/null || true)
    ADMIN=$(poetry run python -c "import config;print(getattr(config,'administrator_id',''))" 2>/dev/null || true)
    sed -i "s|^BOT_TOKEN=.*|BOT_TOKEN=${TOKEN}|; s|^ADMIN_ID=.*|ADMIN_ID=${ADMIN}|" .env
  fi
  echo "✅ Creato .env — imposta ADMIN_PASSWORD prima di aprire il gestionale"
fi

echo "▶ Migrazione database…"
poetry run python -c "from core import db; db.migrate(); print('   database ok')"

echo
echo "Avvio:"
echo "  bot:  poetry run python run.py"
echo "  web:  poetry run gunicorn -c gunicorn.conf.py run_api:app"
echo "Servizi systemd pronti in deploy/ (copia in /etc/systemd/system e adatta il percorso)."
echo "Pulizia file residui della v1:  bash cleanup.sh"

#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  cleanup.sh — elimina i file residui delle versioni precedenti
#
#  Uso:   bash cleanup.sh          mostra cosa verrà eliminato e chiede conferma
#         bash cleanup.sh -n       prova a vuoto (non tocca nulla)
#         bash cleanup.sh -y       nessuna conferma (utile negli script di deploy)
#
#  Non tocca MAI: database.db, .env, cert/, cache/ (avatar), .git/, .venv/
#  I vecchi file di dati v1 (già importati nel database) non vengono cancellati
#  ma archiviati in backups/v1-data-AAAAMMGG.tar.gz
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail
cd "$(dirname "$0")"

DRY=0; YES=0
for arg in "$@"; do
  case "$arg" in
    -n|--dry-run) DRY=1 ;;
    -y|--yes)     YES=1 ;;
    -h|--help)    sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "Opzione sconosciuta: $arg"; exit 1 ;;
  esac
done

[ -f VERSION ] && [ -f run.py ] || { echo "❌ Esegui lo script dalla cartella del progetto"; exit 1; }
echo "🧹 Pulizia SocialMediaDownBot v$(cat VERSION)"

PY=python3
if [ -x .venv/bin/python ]; then PY=.venv/bin/python
elif command -v poetry >/dev/null && poetry env info -p >/dev/null 2>&1; then PY="$(poetry env info -p)/bin/python"; fi

# ── 1. Codice e file obsoleti della v1 ──────────────────────────────────────
OBSOLETE=(
  bluesky_module facebook_module instagram_module pinterest_module threads_module
  tiktok_module tumblr_module twitter_module youtube_module resizer_module aiotiktok
  link_test.py clean_csv.py config-dist.py requirements.txt notification_language.csv
  templates/icon templates/index.html templates/gestionale.html templates/stats.html templates/login.html
  cache_dir filelist.txt file.mp4 temp_folder/test.sh dist diagnosi.txt
)
TO_DELETE=()
for f in "${OBSOLETE[@]}"; do [ -e "$f" ] && TO_DELETE+=("$f"); done

# cache Python, file temporanei vecchi, PNG/MP4 lasciati nella root dalla v1
while IFS= read -r -d '' f; do TO_DELETE+=("$f"); done < <(
  find . \( -path ./.git -o -path ./.venv \) -prune -o \
       \( -name __pycache__ -o -name .pytest_cache \) -type d -print0 2>/dev/null)
while IFS= read -r -d '' f; do TO_DELETE+=("$f"); done < <(
  find . -maxdepth 1 -type f \( -name '*.mp4' -o -name '*.png' -o -name '*.ts' \) -print0 2>/dev/null)
if [ -d temp_folder ]; then
  while IFS= read -r -d '' f; do TO_DELETE+=("$f"); done < <(
    find temp_folder -type f -mmin +120 -print0 2>/dev/null)
fi

# rimuove duplicati ("./file" e "file") ed elementi già inclusi in una cartella da eliminare
if [ ${#TO_DELETE[@]} -gt 0 ]; then
  mapfile -t TO_DELETE < <(printf '%s\n' "${TO_DELETE[@]#./}" | sort -u | awk '
    { for (i = 1; i <= n; i++) if (index($0, keep[i] "/") == 1) next; keep[++n] = $0; print }')
fi

# ── 2. Dati v1 già importati nel database → archivio ────────────────────────
LEGACY_DATA=(backup.csv status_chatid.csv user_ban_bot.txt rotation_state.json notification.csv)
TO_ARCHIVE=()
DB_OK=0
if [ -f database.db ]; then
  # assicura che la migrazione sia stata eseguita prima di archiviare
  if $PY -c "from core import db; db.migrate()" 2>/dev/null; then
    V=$($PY -c "import sqlite3;print(sqlite3.connect('database.db').execute('PRAGMA user_version').fetchone()[0])" 2>/dev/null || echo 0)
    [ "${V:-0}" -ge 2 ] && DB_OK=1
  fi
fi
if [ "$DB_OK" = 1 ]; then
  for f in "${LEGACY_DATA[@]}"; do [ -f "$f" ] && TO_ARCHIVE+=("$f"); done
  # config.py serve solo se manca il token nel .env
  if [ -f config.py ] && [ -f .env ] && grep -qE '^BOT_TOKEN=.+' .env; then TO_ARCHIVE+=("config.py"); fi
elif ls "${LEGACY_DATA[@]}" >/dev/null 2>&1; then
  echo "ℹ️  Database non ancora migrato: i vecchi file di dati vengono lasciati dove sono."
fi

# ── Riepilogo ───────────────────────────────────────────────────────────────
if [ ${#TO_DELETE[@]} -eq 0 ] && [ ${#TO_ARCHIVE[@]} -eq 0 ]; then
  echo "✅ Niente da pulire."
  exit 0
fi
if [ ${#TO_DELETE[@]} -gt 0 ]; then
  echo; echo "Da eliminare (${#TO_DELETE[@]}):"
  printf '  🗑  %s\n' "${TO_DELETE[@]}"
fi
if [ ${#TO_ARCHIVE[@]} -gt 0 ]; then
  echo; echo "Da archiviare in backups/ e poi rimuovere (già importati nel database):"
  printf '  📦 %s\n' "${TO_ARCHIVE[@]}"
fi
echo

if [ "$DRY" = 1 ]; then echo "Prova a vuoto: nessun file modificato."; exit 0; fi
if [ "$YES" = 0 ]; then
  read -r -p "Procedo? [s/N] " ans
  [[ "$ans" =~ ^[sSyY]$ ]] || { echo "Annullato."; exit 0; }
fi

if [ ${#TO_ARCHIVE[@]} -gt 0 ]; then
  mkdir -p backups
  ARCHIVE="backups/v1-data-$(date +%Y%m%d-%H%M%S).tar.gz"
  tar -czf "$ARCHIVE" "${TO_ARCHIVE[@]}"
  rm -f "${TO_ARCHIVE[@]}"
  echo "📦 Archiviati in $ARCHIVE"
fi
if [ ${#TO_DELETE[@]} -gt 0 ]; then
  rm -rf -- "${TO_DELETE[@]}"
  echo "🗑  Eliminati ${#TO_DELETE[@]} elementi"
fi
echo "✅ Pulizia completata"

#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  verifica.sh — i file sul server sono aggiornati rispetto al rilascio?
#
#  bash scripts/verifica.sh             confronta con MANIFEST.sha256 (arriva con ogni zip)
#                                       e crea verifica-<data>.zip da mandare a Claude
#  bash scripts/verifica.sh --manifest  rigenera MANIFEST.sha256 (solo per chi prepara lo zip)
#
#  Nello zip finiscono SOLO impronte (sha256) e informazioni tecniche:
#  niente .env, token, database, certificati, foto o dati degli utenti.
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
[ -f VERSION ] && [ -f run.py ] || { echo "❌ Esegui lo script dalla cartella del progetto"; exit 1; }

# File del progetto: esclusi segreti, dati, cache e ambienti (stessa regola per manifest e server)
list_files() {
  find . \
    \( -path ./.git -o -path ./.venv -o -path ./temp_folder -o -path ./cache -o -path ./cert \
       -o -path ./backups -o -path ./dist -o -name __pycache__ -o -name .pytest_cache -o -name .ruff_cache \) -prune \
    -o -type f \
    ! -name '.env' ! -name '*.db' ! -name '*.db-wal' ! -name '*.db-shm' ! -name '*.db-journal' \
    ! -name '*.pyc' ! -name '*.lock' ! -name '*.log' ! -name '*.csv' ! -name 'nohup.out' \
    ! -name 'user_ban_bot.txt' ! -name 'rotation_state.json' ! -name 'MANIFEST.sha256' \
    ! -name 'verifica-*.zip' ! -path './config.py' \
    -print | sed 's|^\./||' | LC_ALL=C sort
}
# poetry.lock è escluso da '*.lock' insieme a .bot.lock/.web.lock: lo rimettiamo
hash_all() { { list_files; [ -f poetry.lock ] && echo poetry.lock; } | LC_ALL=C sort -u | while IFS= read -r f; do sha256sum "$f"; done; }

if [ "${1:-}" = "--manifest" ]; then
  hash_all > MANIFEST.sha256
  echo "✅ MANIFEST.sha256 rigenerato: $(wc -l < MANIFEST.sha256) file · v$(cat VERSION)"
  exit 0
fi

STAMP=$(date +%Y%m%d-%H%M)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
OUT="verifica-$STAMP.zip"

echo "🔎 Verifica file · progetto v$(cat VERSION)"
hash_all > "$WORK/server.sha256"

# ── Confronto con il manifest del rilascio ──────────────────────────────────
{
  echo "Verifica del $(date '+%d/%m/%Y %H:%M') · host $(hostname) · VERSION $(cat VERSION)"
  echo
  if [ -f MANIFEST.sha256 ]; then
    awk '{print $2}' MANIFEST.sha256 | LC_ALL=C sort > "$WORK/m.list"
    awk '{print $2}' "$WORK/server.sha256" | LC_ALL=C sort > "$WORK/s.list"
    MISSING=$(LC_ALL=C comm -23 "$WORK/m.list" "$WORK/s.list")
    EXTRA=$(LC_ALL=C comm -13 "$WORK/m.list" "$WORK/s.list")
    CHANGED=$(LC_ALL=C join -j 2 <(LC_ALL=C sort -k2 MANIFEST.sha256) <(LC_ALL=C sort -k2 "$WORK/server.sha256") \
              | awk '$2 != $3 {print $1}')
    echo "Rilascio atteso: $(wc -l < MANIFEST.sha256) file"
    echo "  ❌ mancanti:    $(printf '%s' "$MISSING" | grep -c . )"
    echo "  ✏️  diversi:     $(printf '%s' "$CHANGED" | grep -c . )"
    echo "  ➕ in più:      $(printf '%s' "$EXTRA"   | grep -c . )  (residui di versioni vecchie → bash cleanup.sh)"
    [ -n "$MISSING" ] && { echo; echo "── Mancanti"; echo "$MISSING"; }
    [ -n "$CHANGED" ] && { echo; echo "── Diversi dal rilascio"; echo "$CHANGED"; }
    [ -n "$EXTRA" ]   && { echo; echo "── In più"; echo "$EXTRA"; }
    [ -z "$MISSING$CHANGED" ] && { echo; echo "✅ Tutti i file del rilascio sono presenti e identici."; }
  else
    echo "⚠️  MANIFEST.sha256 assente: zip caricato prima della v2.12.1. Le impronte servono comunque a Claude."
  fi
} > "$WORK/report.txt"

# ── Informazioni tecniche (nessun dato personale) ───────────────────────────
PY=python3
[ -x .venv/bin/python ] && PY=.venv/bin/python
{
  echo "VERSION: $(cat VERSION)"
  echo "Python:  $($PY --version 2>&1)"
  echo "Poetry:  $(poetry --version 2>/dev/null || echo 'non trovato')"
  echo "ffmpeg:  $(ffmpeg -hide_banner -version 2>/dev/null | head -1 || echo 'non trovato')"
  [ -f database.db ] && echo "DB schema: $($PY -c "import sqlite3;print(sqlite3.connect('file:database.db?mode=ro',uri=True).execute('pragma user_version').fetchone()[0])" 2>&1)"
  [ -f .env ] && echo ".env: presente ($(grep -cE '^[A-Z_]+=' .env) variabili, valori non inclusi)"
  echo "Disco:   $(df -h . | awk 'NR==2{print $4" liberi su "$2}')"
  echo
  echo "── screen attive"; screen -ls 2>/dev/null | grep -E 'smdown|\.' || echo "nessuna"
  echo
  echo "── pacchetti Python"; $PY -m pip freeze 2>/dev/null | grep -iE 'telegram|flask|gunicorn|yt-dlp|instaloader|orjson|pillow|requests|apscheduler' || echo "n/d"
} > "$WORK/info.txt"

[ -f MANIFEST.sha256 ] && cp MANIFEST.sha256 "$WORK/manifest-rilascio.sha256"

if command -v zip >/dev/null; then
  (cd "$WORK" && zip -q -r - server.sha256 report.txt info.txt $( [ -f "$WORK/manifest-rilascio.sha256" ] && echo manifest-rilascio.sha256 )) > "$OUT"
else
  $PY - "$WORK" "$OUT" <<'PY'
import sys, zipfile, pathlib
src, out = pathlib.Path(sys.argv[1]), sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("server.sha256", "report.txt", "info.txt", "manifest-rilascio.sha256"):
        if (src / f).exists():
            z.write(src / f, f)
PY
fi

cat "$WORK/report.txt" | head -40
echo
echo "📦 Creato $OUT — mandalo a Claude per il confronto."

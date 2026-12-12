#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  Diagnostica del server per SocialMediaDownBot
#  Uso:  bash scripts/diagnose.sh | tee diagnosi.txt
#  Non legge .env, token o password: il risultato si può condividere.
# ─────────────────────────────────────────────────────────────────────────────
cd "$(dirname "$0")/.." || exit 1
h() { printf '\n\033[1m══ %s ══\033[0m\n' "$1"; }
has() { command -v "$1" >/dev/null 2>&1; }

h "Sistema"
. /etc/os-release 2>/dev/null && echo "OS: $PRETTY_NAME"
echo "Kernel: $(uname -r)  ·  Arch: $(uname -m)  ·  Uptime: $(uptime -p 2>/dev/null)"
has systemd-detect-virt && echo "Virtualizzazione: $(systemd-detect-virt 2>/dev/null)"

h "Processore"
lscpu 2>/dev/null | grep -E "^(Model name|CPU\(s\)|Thread|Core|Socket|CPU max MHz|Flags)" | sed 's/\(Flags:.\{0,0\}\).*\(avx2\|avx512f\).*/\1 … \2 …/' | cut -c1-120
echo "Carico (1/5/15 min): $(cut -d' ' -f1-3 /proc/loadavg)"

h "Memoria e disco"
free -h
df -h --output=source,size,used,avail,pcent,target -x tmpfs -x devtmpfs 2>/dev/null
echo "Cartella progetto: $(du -sh . 2>/dev/null | cut -f1)  ·  temp_folder: $(du -sh temp_folder 2>/dev/null | cut -f1)  ·  database: $(du -ch database.db* 2>/dev/null | tail -1 | cut -f1)"

h "Schede video"
has lspci && lspci -nn | grep -Ei "vga|3d|display" || echo "lspci non disponibile (sudo apt install pciutils)"
ls -l /dev/dri 2>/dev/null || echo "/dev/dri assente (nessun driver DRM/VAAPI)"
for n in /dev/dri/renderD*; do
  [ -e "$n" ] || continue
  v=$(cat "/sys/class/drm/$(basename "$n")/device/vendor" 2>/dev/null)
  d=$(basename "$(readlink -f "/sys/class/drm/$(basename "$n")/device/driver" 2>/dev/null)")
  echo "$n → vendor $v ($( [ "$v" = 0x8086 ] && echo Intel || ([ "$v" = 0x10de ] && echo NVIDIA) || echo altro)), driver $d"
done
echo "Moduli caricati: $(lsmod 2>/dev/null | awk '{print $1}' | grep -E '^(i915|nvidia|nvidia_drm|nouveau|amdgpu)$' | tr '\n' ' ')"
id -nG | grep -qw render && echo "Utente nel gruppo render: sì" || echo "Utente nel gruppo render: NO (sudo usermod -aG render $(whoami))"
echo "Gruppi utente $(whoami): $(id -nG)"
if has nvidia-smi; then
  nvidia-smi --query-gpu=name,driver_version,memory.total,utilization.gpu,encoder.stats.sessionCount --format=csv
else echo "nvidia-smi: non presente"; fi
if has vainfo; then
  for n in /dev/dri/renderD*; do [ -e "$n" ] && echo "-- vainfo $n" && vainfo --display drm --device "$n" 2>&1 | grep -Ei "driver version|va_openDriver|H264.*EncSlice|HEVC.*EncSlice" | head -6; done
else echo "vainfo: non presente (sudo apt install vainfo)"; fi

h "ffmpeg"
FFS=$(for c in "$(command -v ffmpeg)" /usr/bin/ffmpeg /usr/local/bin/ffmpeg; do [ -x "$c" ] && readlink -f "$c"; done | awk '!seen[$0]++')
[ -z "$FFS" ] && echo "ffmpeg NON installato (sudo apt install ffmpeg)"
for FF in $FFS; do
  echo; echo "▶ $FF — $($FF -hide_banner -version | head -1 | cut -c1-60)"
  echo "  librerie: $($FF -hide_banner -buildconf 2>/dev/null | grep -oE -- "--enable-(libx264|libx265|nvenc|cuda[a-z-]*|vaapi|libmfx|libvpl|gpl)" | sort -u | tr '\n' ' ')"
  echo "  hwaccel:  $($FF -hide_banner -hwaccels 2>/dev/null | tail -n +2 | tr '\n' ' ')"
  for spec in "libx264|" "h264_vaapi|,format=nv12,hwupload" "h264_qsv|,format=nv12" "h264_nvenc|"; do
    enc=${spec%%|*}; vf=${spec#*|}; pre=()
    if [ "$enc" = h264_vaapi ]; then
      dev=${VAAPI_DEVICE:-}
      [ -z "$dev" ] && for n in /dev/dri/renderD*; do [ "$(cat /sys/class/drm/$(basename "$n")/device/vendor 2>/dev/null)" = 0x8086 ] && dev=$n; done
      pre=(-vaapi_device "${dev:-/dev/dri/renderD128}")
    fi
    start=$(date +%s%N)
    if err=$($FF -hide_banner -nostdin -loglevel error "${pre[@]}" -f lavfi -i testsrc2=size=1920x1080:rate=30 -t 2 \
              -vf "setsar=1$vf" -c:v "$enc" -f null - 2>&1); then
      printf '   ✅ %-11s %s ms (60 frame 1080p)\n' "$enc" "$(( ($(date +%s%N) - start) / 1000000 ))"
    else
      printf '   ❌ %-11s %s\n' "$enc" "$(echo "$err" | tail -2 | tr '\n' ' ' | cut -c1-140)"
    fi
  done
done
has ffprobe || echo "ffprobe NON installato"

h "Ultimi video elaborati (temp_folder)"
ls -t temp_folder/*.mp4 2>/dev/null | head -3 | while read -r f; do
  echo "$f ($(du -h "$f" | cut -f1))"
  ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,profile,width,height,pix_fmt,sample_aspect_ratio,r_frame_rate:stream_side_data=rotation \
    -of default=nw=1 "$f" 2>/dev/null | tr '\n' ' '; echo
done
[ -z "$(ls temp_folder/*.mp4 2>/dev/null)" ] && echo "nessun video presente"

h "Python e progetto"
echo "Versione progetto: $(cat VERSION 2>/dev/null)"
python3 --version
has poetry && poetry --version && (poetry env info -p 2>/dev/null | sed 's/^/venv: /')
[ -x .venv/bin/python ] && .venv/bin/python - <<'PY' 2>/dev/null
import importlib.metadata as m
for p in ("python-telegram-bot", "flask", "yt-dlp", "requests", "gunicorn", "orjson"):
    try: print(f"  {p}: {m.version(p)}")
    except Exception: print(f"  {p}: non installato")
PY
[ -f .env ] && echo ".env presente (contenuto non mostrato)" || echo ".env MANCANTE"
[ -f cert/fullchain.pem ] && has openssl && echo "Certificato SSL scade: $(openssl x509 -enddate -noout -in cert/fullchain.pem | cut -d= -f2)"

h "Processi del bot / sito"
ps -eo pid,etime,%cpu,%mem,cmd | grep -E "run\.py|run_api|gunicorn" | grep -v grep || echo "nessun processo trovato"
has systemctl && systemctl list-units --type=service --no-pager 2>/dev/null | grep -Ei "smdown|socialmedia|telegram" || true
has ss && echo "Porte in ascolto:" && ss -ltnp 2>/dev/null | grep -E ":(3636|443|80) " || true

h "Fine"
echo "Mandami il file diagnosi.txt"

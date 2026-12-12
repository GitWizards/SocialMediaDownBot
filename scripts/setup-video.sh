#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  Prepara il server per convertire i video con la GPU Intel (Quick Sync via VAAPI)
#  Pensato per: Debian 12 · i7-4790K (HD 4600, Haswell) · GeForce GT 1030
#  Uso:  bash scripts/setup-video.sh      (chiede la password di sudo)
#
#  - installa l'ffmpeg di Debian (/usr/bin/ffmpeg, con libx264 e VAAPI) accanto a quello
#    compilato in /usr/local/bin, che resta intatto per gli altri progetti
#  - installa il driver VAAPI per Haswell con la codifica H.264 (i965 "shaders", non-free)
#  - aggiunge l'utente al gruppo "render" per usare /dev/dri senza root
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

echo "▶ Aggiorno l'elenco dei pacchetti…"
sudo apt-get update -qq

DRIVER=i965-va-driver-shaders
if ! apt-cache show "$DRIVER" >/dev/null 2>&1; then
  echo "⚠️  $DRIVER non trovato: serve il componente 'non-free' di Debian."
  echo "    Aggiungi 'non-free' alle righe di /etc/apt/sources.list (o a 'Components:' in"
  echo "    /etc/apt/sources.list.d/debian.sources), poi 'sudo apt update' e rilancia lo script."
  echo "    Per ora installo i965-va-driver (senza codifica H.264 su Haswell)."
  DRIVER=i965-va-driver
fi

echo "▶ Installo ffmpeg (Debian), $DRIVER, vainfo, intel-gpu-tools…"
sudo apt-get install -y ffmpeg "$DRIVER" vainfo intel-gpu-tools

if ! id -nG "$USER" | grep -qw render; then
  sudo usermod -aG render "$USER"
  echo "✅ Utente $USER aggiunto al gruppo render (vale dal prossimo login / riavvio delle screen)"
fi

echo; echo "▶ Verifica"
INTEL=""
for n in /dev/dri/renderD*; do
  [ "$(cat "/sys/class/drm/$(basename "$n")/device/vendor" 2>/dev/null)" = 0x8086 ] && INTEL=$n
done
if [ -z "$INTEL" ]; then
  echo "❌ Nessun nodo /dev/dri della GPU Intel."
  echo "   Nel BIOS abilita la grafica integrata insieme alla scheda dedicata"
  echo "   (di solito 'iGPU Multi-Monitor' = Enabled), poi riavvia."
  lsmod | grep -q '^i915' || echo "   Il modulo i915 non è caricato: prova 'sudo modprobe i915'."
  exit 1
fi
echo "GPU Intel: $INTEL"
sg render -c "vainfo --display drm --device $INTEL 2>&1 | grep -E 'Driver version|H264.*EncSlice'" || true
if sg render -c "/usr/bin/ffmpeg -hide_banner -loglevel error -vaapi_device $INTEL -f lavfi -i testsrc2=size=1920x1080:rate=30 -t 2 -vf 'format=nv12,hwupload' -c:v h264_vaapi -f null -"; then
  echo "✅ Codifica H.264 con la GPU Intel funzionante"
else
  echo "❌ La GPU Intel non codifica ancora: il bot userà il processore (libx264). Mandami l'output di scripts/diagnose.sh"
fi
echo
echo "Riavvia il bot: nel log comparirà 'Codifica video: h264_vaapi (GPU via VAAPI) · /usr/bin/ffmpeg'."

"""Tipi e utility comuni a tutti i downloader."""
from __future__ import annotations

import functools
import logging
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, NamedTuple, Union
from urllib.parse import urlsplit

from core.config import PUBLIC_BASE_URL, TEMP_DIR
from core.platforms import clean_url  # noqa: F401 — riesportato per i downloader

log = logging.getLogger("downloaders")

MediaUrl = Union[str, list[str], None]

# Tipi restituiti (invariati rispetto alla v1 per compatibilità)
URL, ALBUM, MEDIA, TEXT, ERROR, MP4 = "url", "album", "media", "text", "error", "mp4"

ALBUM_MAX = 4   # fino a 4 elementi → album foto/video; oltre → inviati come file


class Result(NamedTuple):
    """È una tupla: `url, caption, kind = result` continua a funzionare."""
    url: MediaUrl
    caption: str | None
    kind: str

    @property
    def ok(self) -> bool:
        return self.kind not in (ERROR,) and (self.url is not None or self.kind == TEXT)


# Motivi "dell'utente": il link non è scaricabile per sua natura. Non sono guasti del bot,
# quindi non finiscono nel registro errori e all'utente si spiega il perché.
REASONS = ("private", "unavailable", "story", "live", "nopost")


def error(reason: str | None = None) -> Result:
    """Nessun media. Con un motivo (vedi REASONS) l'utente riceve una spiegazione precisa."""
    return Result(None, f"!{reason}" if reason in REASONS else None, ERROR)


def reason_of(result) -> str | None:
    """Motivo di un Result d'errore ('private', 'story'…) oppure None."""
    try:
        cap = result[1]
        return cap[1:] if result[2] == ERROR and isinstance(cap, str) and cap[1:] in REASONS and cap[0] == "!" else None
    except (IndexError, TypeError):
        return None


_GONE = ("unavailable", "no longer available", "has been removed", "been deleted", "does not exist", "not exist",
         "account has been terminated", "404", "removed by", "video not available", "page isn't available")
_PRIVATE = ("private", "login required", "log in", "sign in", "requires authentication", "members-only",
            "age-restricted", "confirm your age", "not authorized", "only available for registered")


def classify(message: str) -> str | None:
    """Da un messaggio d'errore (yt-dlp, HTTP…) al motivo per l'utente, se riconoscibile."""
    m = (message or "").lower()
    if any(x in m for x in _PRIVATE):
        return "private"
    if any(x in m for x in _GONE):
        return "unavailable"
    return None


def from_links(links: list[str], caption: str | None) -> Result:
    """Sceglie il tipo in base al numero di elementi (logica comune a tutti i moduli)."""
    links = [u for u in dict.fromkeys(links) if u]          # dedup mantenendo l'ordine
    if not links:
        return Result(None, caption, TEXT) if caption else error()
    if len(links) == 1:
        return Result(links[0], caption, URL)
    return Result(links, caption, ALBUM if len(links) <= ALBUM_MAX else MEDIA)


_IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".avif")


def is_image(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return path.endswith(_IMAGE_EXT) or any(f"@{e[1:]}" in url.lower() for e in _IMAGE_EXT) \
        or "format=jpg" in url or "/image/" in path


def is_gif(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".gif")


_VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm", ".m3u8", ".mkv")


def magic_kind(head: bytes) -> str | None:
    """Tipo dai primi byte del file: 'photo' | 'animation' | 'video' | None."""
    if head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n" or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
        return "photo"
    if head[4:12] in (b"ftypheic", b"ftypheix", b"ftypavif", b"ftypmif1"):
        return "photo"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "animation"
    if head[4:8] == b"ftyp" or head[:4] == b"\x1aE\xdf\xa3" or head[:7] == b"#EXTM3U":
        return "video"
    return None


@functools.lru_cache(maxsize=512)
def sniff_kind(url: str) -> str:
    """
    Foto o video? Prima dall'URL; se l'URL non lo dice (link proxy senza estensione, es. Threads/Instagram
    tramite threadsdown.to) si leggono Content-Type e i primi byte, senza scaricare tutto.
    """
    if is_gif(url):
        return "animation"
    if is_image(url):
        return "photo"
    if urlsplit(url).path.lower().endswith(_VIDEO_EXT):
        return "video"
    try:
        from core.http import session
        with session().get(url, stream=True, timeout=10, headers={"Range": "bytes=0-63"}) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            head = next(r.iter_content(64), b"")
        kind = magic_kind(head)
        if kind:
            return kind
        if ctype.startswith("image/"):
            return "animation" if "gif" in ctype else "photo"
    except Exception as exc:  # noqa: BLE001 — nel dubbio resta video, come prima
        log.debug("Tipo non rilevato %s: %s", url[:80], exc)
    return "video"


# ─── File locali (video rielaborati con ffmpeg) ─────────────────────────────

_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def temp_path(name: str, ext: str = "mp4") -> Path:
    return TEMP_DIR / f"{_SAFE.sub('_', name)[:80]}.{ext}"


def public_url(path: Path) -> str:
    return f"{PUBLIC_BASE_URL}/temp_folder/{path.name}"


def local_path(url: str | None) -> Path | None:
    """Se l'URL punta a un file in temp_folder del nostro server, restituisce il path locale."""
    if not isinstance(url, str) or "/temp_folder/" not in url:
        return None
    path = TEMP_DIR / Path(urlsplit(url).path).name
    return path if path.exists() else None


# ─── Avanzamento verso il bot (download %, conversione %, coda) ──────────────
# Il bot imposta una callback nel contesto prima di chiamare i downloader (asyncio.to_thread
# copia il contesto nel thread): qualsiasi funzione può riferire a che punto è.

PROGRESS: ContextVar[Callable[[str, float | None], None] | None] = ContextVar("progress", default=None)

# Solo verifica (stato servizi, ricontrollo errori, test dal gestionale): basta sapere che il servizio
# restituisce il media. Nessun download completo, nessuna conversione ffmpeg.
CHECK_ONLY: ContextVar[bool] = ContextVar("check_only", default=False)


def check_download(url: str):
    """download() in modalità solo verifica (veloce, non tocca la CPU con ffmpeg)."""
    from . import download          # import locale: evita il ciclo base ↔ __init__
    from core import errors
    token = CHECK_ONLY.set(True)
    quiet = errors.MUTED.set(True)      # un ricontrollo non è un nuovo errore: il registro non va gonfiato
    try:
        return download(url)
    finally:
        errors.MUTED.reset(quiet)
        CHECK_ONLY.reset(token)


def report(stage: str, pct: float | None = None) -> None:
    cb = PROGRESS.get()
    if cb:
        try:
            cb(stage, pct)
        except Exception:  # noqa: BLE001 — l'avanzamento non deve mai rompere il download
            pass


_SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get("FFMPEG_JOBS", "2"))))


@contextmanager
def encode_slot():
    """Al massimo FFMPEG_JOBS conversioni insieme: le altre aspettano in coda (e il bot lo dice)."""
    if not _SLOTS.acquire(blocking=False):
        report("queue")
        _SLOTS.acquire()
    try:
        yield
    finally:
        _SLOTS.release()


def stream_to_file(response, path: Path, limit: int | None = None, stage: str = "download") -> int:
    """Salva una risposta requests in streaming riferendo la percentuale. Ritorna i byte scritti."""
    total = int(response.headers.get("Content-Length") or 0)
    done, last = 0, -1
    with path.open("wb") as f:
        for chunk in response.iter_content(1 << 20):
            done += len(chunk)
            if limit and done > limit:
                raise OverflowError
            f.write(chunk)
            if total:
                pct = int(done * 100 / total)
                if pct != last:
                    report(stage, pct)
                    last = pct
    return done


def _run_with_progress(cmd: list[str], timeout: int, stage: str, total: float) -> tuple[int, str]:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        for line in proc.stdout:            # -progress pipe:1 → righe "chiave=valore"
            if line.startswith("out_time_us="):
                try:
                    report(stage, min(99.0, int(line.split("=", 1)[1]) / 1e6 / total * 100))
                except ValueError:
                    pass
        err = proc.stderr.read()
        return proc.wait(), err
    finally:
        timer.cancel()


def ffmpeg(*args: str, timeout: int = 180, quiet: bool = False, binary: str | None = None,
           stage: str | None = None, total: float | None = None) -> bool:
    """Esegue ffmpeg. True se è andato a buon fine; in caso di errore registra il messaggio reale."""
    if stage and total and PROGRESS.get():
        cmd = [binary or ffmpeg_bin(), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
               "-progress", "pipe:1", "-nostats", *args]
        try:
            code, err = _run_with_progress(cmd, timeout, stage, total)
        except OSError as exc:
            log.warning("ffmpeg non eseguibile: %s", exc)
            return False
        if code != 0 and not quiet:
            log.warning("ffmpeg fallito (codice %s): %s", code, " | ".join(err.strip().splitlines()[-4:]) or "—")
        return code == 0
    try:
        subprocess.run(
            [binary or ffmpeg_bin(), "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *args],
            check=True, timeout=timeout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        return True
    except subprocess.CalledProcessError as exc:
        if not quiet:
            err = (exc.stderr or b"").decode(errors="replace").strip().splitlines()
            log.warning("ffmpeg fallito (codice %s): %s", exc.returncode, " | ".join(err[-4:]) or "nessun dettaglio")
        return False
    except (subprocess.SubprocessError, OSError) as exc:
        if not quiet:
            log.warning("ffmpeg non eseguibile: %s", exc)
        return False


# ─── Compatibilità video (iOS / Telegram) ───────────────────────────────────

def probe(path: Path) -> dict:
    """Info sul primo stream video: width/height (già ruotati), duration, codec, pix_fmt, sar, rotation."""
    import json
    try:
        out = subprocess.run(
            [ffprobe_bin(), "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,width,height,pix_fmt,sample_aspect_ratio,duration:"
             "stream_side_data=rotation:stream_tags=rotate:format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30, check=True).stdout
        data = json.loads(out)
    except (subprocess.SubprocessError, OSError, ValueError):
        return {}
    s = (data.get("streams") or [{}])[0]
    rotation = 0
    for sd in s.get("side_data_list") or []:
        if "rotation" in sd:
            rotation = int(float(sd["rotation"]))
    rotation = rotation or int(float((s.get("tags") or {}).get("rotate", 0) or 0))
    w, h = int(s.get("width") or 0), int(s.get("height") or 0)
    sar = s.get("sample_aspect_ratio") or "1:1"
    try:
        num, den = (int(x) for x in sar.split(":"))
        if num and den and num != den:
            w = round(w * num / den)          # dimensioni di visualizzazione reali
    except ValueError:
        pass
    if abs(rotation) % 180 == 90:
        w, h = h, w
    duration = float(s.get("duration") or (data.get("format") or {}).get("duration") or 0)
    return {"codec": s.get("codec_name", ""), "pix_fmt": s.get("pix_fmt", ""), "sar": sar,
            "rotation": rotation, "width": w, "height": h, "duration": int(round(duration))}


def needs_transcode(info: dict) -> bool:
    """iOS/Telegram vogliono H.264 yuv420p, pixel quadrati e niente rotazione nei metadati."""
    return (info.get("codec") != "h264" or info.get("pix_fmt") not in ("yuv420p", "yuvj420p")
            or info.get("sar") not in ("1:1", "0:1", "N/A", "") or info.get("rotation", 0) != 0)


# ─── Codifica H.264: scheda video se disponibile, processore come riserva ───

# pixel quadrati senza perdere risoluzione (allarga, non stringe) + dimensioni pari
_SCALE = "scale=trunc(if(gte(sar\\,1)\\,iw*sar\\,iw)/2)*2:trunc(if(gte(sar\\,1)\\,ih\\,ih/sar)/2)*2,setsar=1"


def _vaapi_device() -> str:
    """Nodo render da usare per VAAPI: VAAPI_DEVICE dal .env, altrimenti la GPU Intel, altrimenti il primo."""
    forced = os.environ.get("VAAPI_DEVICE", "").strip()
    if forced:
        return forced
    nodes = sorted(Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").exists() else []
    for node in nodes:
        try:
            vendor = (Path("/sys/class/drm") / node.name / "device" / "vendor").read_text().strip()
        except OSError:
            continue
        if vendor == "0x8086":          # Intel: Quick Sync tramite VAAPI
            return str(node)
    return str(nodes[0]) if nodes else "/dev/dri/renderD128"


def _encoders_spec() -> dict[str, tuple[list[str], str, list[str]]]:
    dev = _vaapi_device()
    # nome → (argomenti prima dell'input, filtro aggiuntivo, argomenti dell'encoder)
    return {
        "h264_vaapi": (["-vaapi_device", dev], ",format=nv12,hwupload",
                       ["-c:v", "h264_vaapi", "-qp", "23", "-profile:v", "high"]),                   # Intel / AMD
        "h264_qsv": ([], ",format=nv12", ["-c:v", "h264_qsv", "-global_quality", "23", "-profile:v", "high"]),
        "h264_nvenc": ([], "", ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "23", "-b:v", "0",
                                "-profile:v", "high", "-pix_fmt", "yuv420p"]),                      # NVIDIA (non GT 1030)
        "libx264": ([], "", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                             "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p"]),         # processore
    }


LABELS = {"h264_vaapi": "GPU via VAAPI", "h264_qsv": "GPU Intel QSV", "h264_nvenc": "GPU NVIDIA",
          "libx264": "processore"}

_working: list[tuple[str, str]] | None = None      # [(binario ffmpeg, encoder)]
_bins: dict[str, str] = {}
_enc_lock = threading.Lock()


def _candidates() -> list[str]:
    """Binari ffmpeg da provare: FFMPEG_BIN, quello nel PATH, /usr/bin (Debian), /usr/local/bin (compilato)."""
    import shutil
    out = []
    for c in (os.environ.get("FFMPEG_BIN", "").strip(), shutil.which("ffmpeg"), "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if c and Path(c).exists() and os.path.realpath(c) not in {os.path.realpath(x) for x in out}:
            out.append(c)
    return out or ["ffmpeg"]


def _test_encoder(binary: str, name: str) -> bool:
    pre, vf, enc = _encoders_spec()[name]
    return ffmpeg(*pre, "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", "0.5",
                  "-vf", "setsar=1" + vf, *enc, "-f", "null", "-", timeout=30, quiet=True, binary=binary)


def encoders() -> list[tuple[str, str]]:
    """
    Combinazioni (ffmpeg, encoder) funzionanti, in ordine di preferenza: prima la scheda video,
    poi il processore. Provate una volta sola. FFMPEG_ENCODER nel .env forza un encoder.
    """
    global _working
    with _enc_lock:
        if _working is None:
            forced = os.environ.get("FFMPEG_ENCODER", "auto").strip()
            order = [forced] if forced in LABELS else ["h264_vaapi", "h264_qsv", "h264_nvenc"]
            if "libx264" not in order:
                order.append("libx264")
            bins = _candidates()
            _working = [(b, e) for e in order for b in bins if _test_encoder(b, e)]
            log.info("Encoder video: %s", ", ".join(f"{e} [{b}]" for b, e in _working) or "nessuno (solo remux)")
        return _working


def ffmpeg_bin() -> str:
    if "ffmpeg" not in _bins:
        found = _working[0][0] if _working else None
        _bins["ffmpeg"] = found or os.environ.get("FFMPEG_BIN", "").strip() or "ffmpeg"
    return _bins["ffmpeg"]


def ffprobe_bin() -> str:
    forced = os.environ.get("FFPROBE_BIN", "").strip()
    if forced:
        return forced
    sibling = Path(ffmpeg_bin()).with_name("ffprobe")
    return str(sibling) if sibling.exists() else "ffprobe"


def encoder_label() -> str:
    found = encoders()
    if not found:
        return "nessuno (solo remux)"
    binary, name = found[0]
    return f"{name} ({LABELS[name]}) · {binary}"


def make_compatible(src: Path, dst: Path) -> bool:
    """
    Produce un MP4 riproducibile ovunque. Se il video è già H.264 standard fa solo un remux
    veloce (faststart); altrimenti lo ricodifica in H.264 con la scheda video, e se fallisce
    prova l'encoder successivo fino al processore.
    """
    info = probe(src)
    remux = ["-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy",
             "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst)]
    if info and not needs_transcode(info):
        return ffmpeg(*remux)
    spec = _encoders_spec()
    with encode_slot():
        for binary, name in encoders():
            pre, vf, enc = spec[name]
            t0 = time.monotonic()
            report("convert", 0)
            if ffmpeg(*pre, "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-vf", _SCALE + vf, *enc,
                      "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                      "-metadata:s:v:0", "rotate=0", str(dst), timeout=600, binary=binary,
                      stage="convert", total=info.get("duration") or None):
                log.info("Video convertito con %s in %.1f s (%s → h264)", name, time.monotonic() - t0, info.get("codec"))
                return True
    log.warning("Conversione impossibile con tutti gli encoder: invio il video originale rimuxato")
    return ffmpeg(*remux, binary=encoders()[0][0] if encoders() else None)


# ─── Video troppo grandi: compressione mirata e fotogramma di anteprima ────

def _bitrate_args(name: str, kbps: int) -> list[str]:
    b, mx, buf = f"{kbps}k", f"{int(kbps * 1.3)}k", f"{kbps * 2}k"
    return {
        "h264_vaapi": ["-c:v", "h264_vaapi", "-b:v", b, "-maxrate", mx, "-profile:v", "high"],
        "h264_qsv": ["-c:v", "h264_qsv", "-b:v", b, "-maxrate", mx, "-profile:v", "high"],
        "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-b:v", b, "-maxrate", mx,
                       "-profile:v", "high", "-pix_fmt", "yuv420p"],
        "libx264": ["-c:v", "libx264", "-preset", "veryfast", "-b:v", b, "-maxrate", mx, "-bufsize", buf,
                    "-profile:v", "high", "-pix_fmt", "yuv420p"],
    }[name]


def shrink(src: Path, dst: Path, max_bytes: int, info: dict | None = None) -> bool:
    """
    Comprime il video per farlo stare sotto max_bytes: bitrate calcolato sulla durata,
    risoluzione ridotta in proporzione (lato corto max 1080/720/540/480).
    False se servirebbe una qualità troppo bassa (meglio mandare il link).
    """
    info = info or probe(src)
    duration = max(1, info.get("duration") or 0)
    w, h = info.get("width") or 0, info.get("height") or 0
    audio_k = 96
    for attempt, factor in enumerate((0.90, 0.75)):
        total_k = int(max_bytes * 8 / 1000 / duration * factor)
        video_k = total_k - audio_k
        if video_k < 300:                      # sotto questa soglia il video diventa illeggibile
            return False
        short = 1080 if video_k > 4000 else 720 if video_k > 1800 else 540 if video_k > 900 else 480
        vf = "setsar=1"
        if w and h and min(w, h) > short:
            f = short / min(w, h)
            vf = f"scale={int(w * f) // 2 * 2}:{int(h * f) // 2 * 2},setsar=1"
        spec = _encoders_spec()
        for binary, name in encoders():
            pre, extra, _ = spec[name]
            t0 = time.monotonic()
            with encode_slot():
                report("compress", 0)
                ok = ffmpeg(*pre, "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf + extra,
                            *_bitrate_args(name, video_k), "-c:a", "aac", "-b:a", f"{audio_k}k", "-ac", "2",
                            "-movflags", "+faststart", "-metadata:s:v:0", "rotate=0", str(dst),
                            timeout=1800, binary=binary, stage="compress", total=duration)
            if ok:
                size = dst.stat().st_size
                log.info("Compresso con %s in %.0f s: %.1f → %.1f MB (%d kbps, lato corto %d)",
                         name, time.monotonic() - t0, src.stat().st_size / 1e6, size / 1e6, video_k, short)
                if size <= max_bytes:
                    return True
                break                           # troppo grande: riprova con bitrate più basso
    dst.unlink(missing_ok=True)
    return False


def extract_frame(src: Path, dst: Path, at: float | None = None) -> bool:
    """Salva un fotogramma JPEG (di default al 15% della durata, evita i frame neri iniziali)."""
    if at is None:
        at = max(0.0, (probe(src).get("duration") or 0) * 0.15)
    return ffmpeg("-ss", f"{at:.2f}", "-i", str(src), "-frames:v", "1", "-vf", "scale=-2:720",
                  "-q:v", "3", str(dst), timeout=60)

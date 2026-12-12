"""
Immagine "teaser" per i video troppo grandi per Telegram: fotogramma del video con sfondo
sfocato, pulsante play, durata, peso e invito a guardarlo. Serve a incuriosire chi la vede.
"""
from __future__ import annotations

from pathlib import Path

try:  # Pillow è opzionale: senza, il bot usa il fotogramma semplice o solo il testo
    from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
    AVAILABLE = True
except ImportError:  # pragma: no cover
    AVAILABLE = False

from .config import ROOT

W, H = 1280, 720
FONTS = ROOT / "static" / "fonts"
ICON = ROOT / "static" / "img" / "icon-192.png"


def _font(name: str, size: int):
    try:
        return ImageFont.truetype(str(FONTS / name), size)
    except OSError:
        return ImageFont.load_default(size=size)


def _hex(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def fmt_duration(sec: int) -> str:
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def make_teaser(out: Path, frame: Path | None, cta: str, duration: int = 0, size_mb: float = 0,
                platform_name: str = "", platform_color: str = "#6d4aff") -> Path:
    if not AVAILABLE:
        raise ImportError("Pillow non installato: esegui 'poetry install --no-root --only main'")
    # ── sfondo: fotogramma sfocato e scurito, oppure gradiente del social ──
    if frame and frame.exists():
        src = Image.open(frame).convert("RGB")
        bg = ImageOps.fit(src, (W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(28))
        bg = Image.blend(bg, Image.new("RGB", (W, H), (0, 0, 0)), 0.45)
        canvas = bg.convert("RGBA")
        fg = ImageOps.contain(src, (W - 80, H - 40), Image.LANCZOS)            # fotogramma nitido
        mask = Image.new("L", fg.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, *fg.size), radius=26, fill=255)
        shadow = Image.new("RGBA", (fg.width + 60, fg.height + 60), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle((30, 40, fg.width + 30, fg.height + 40), radius=30, fill=(0, 0, 0, 150))
        shadow = shadow.filter(ImageFilter.GaussianBlur(18))
        x, y = (W - fg.width) // 2, (H - fg.height) // 2
        canvas.alpha_composite(shadow, (x - 30, y - 30))
        canvas.paste(fg, (x, y), mask)
    else:
        a, b = _hex(platform_color), (20, 16, 40)
        canvas = Image.new("RGBA", (W, H))
        d = ImageDraw.Draw(canvas)
        for i in range(H):
            t = i / H
            d.line((0, i, W, i), fill=tuple(int(a[k] * (1 - t) * .8 + b[k] * (t + .2)) for k in range(3)))

    # ── velo in basso per leggere il testo ──
    veil = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    vd = ImageDraw.Draw(veil)
    for i in range(300):
        vd.line((0, H - 300 + i, W, H - 300 + i), fill=(0, 0, 0, int(215 * (i / 300) ** 1.4)))
    canvas = Image.alpha_composite(canvas, veil)
    d = ImageDraw.Draw(canvas)

    # ── pulsante play ──
    cx, cy, r = W // 2, H // 2 - 20, 70
    ring = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse((cx - r - 14, cy - r - 14, cx + r + 14, cy + r + 14), fill=(255, 255, 255, 70))
    canvas = Image.alpha_composite(canvas, ring)
    d = ImageDraw.Draw(canvas)
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 255, 255, 245))
    d.polygon([(cx - 22, cy - 34), (cx - 22, cy + 34), (cx + 38, cy)], fill=(15, 15, 18))

    # ── etichetta social in alto a sinistra ──
    if platform_name:
        f = _font("Inter-SemiBold.otf", 28)
        tw = d.textlength(platform_name, font=f)
        d.rounded_rectangle((36, 32, 36 + tw + 64, 82), radius=25, fill=(0, 0, 0, 150))
        d.ellipse((54, 47, 74, 67), fill=_hex(platform_color))
        d.text((84, 40), platform_name, font=f, fill="white")

    # ── durata in alto a destra ──
    if duration:
        f = _font("Inter-Bold.otf", 30)
        txt = fmt_duration(duration)
        tw = d.textlength(txt, font=f)
        d.rounded_rectangle((W - tw - 76, 32, W - 36, 82), radius=25, fill=(0, 0, 0, 170))
        d.text((W - tw - 56, 38), txt, font=f, fill="white")

    # ── invito e dettagli in basso ──
    d.text((48, H - 132), cta, font=_font("Inter-Bold.otf", 50), fill="white")
    details = " · ".join(x for x in (fmt_duration(duration) if duration else "", f"{size_mb:.0f} MB" if size_mb else "") if x)
    if details:
        d.text((50, H - 66), details, font=_font("Inter-SemiBold.otf", 28), fill=(225, 225, 232))

    # ── marchio in basso a destra ──
    try:
        icon = Image.open(ICON).convert("RGBA").resize((64, 64), Image.LANCZOS)
        canvas.alpha_composite(icon, (W - 64 - 40, H - 64 - 36))
    except OSError:
        pass

    canvas.convert("RGB").save(out, "JPEG", quality=88, optimize=True)
    return out

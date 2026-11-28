"""
Key image rendering. Composes a background colour, an optional icon, and an
optional text label into a square key image. Used both to push JPEGs to the
device and to draw the live preview in the GUI.
"""
from __future__ import annotations

import io
import logging
import os
from functools import lru_cache

log = logging.getLogger(__name__)

from PIL import Image, ImageDraw, ImageFont, ImageEnhance

# Cover the common layouts: Debian/Ubuntu (truetype/…), Fedora
# (dejavu/…, liberation-fonts/…), Arch (TTF/…). Missing all of them silently
# degrades to Pillow's tiny bitmap font.
_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/liberation-fonts/LiberationSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
]


@lru_cache(maxsize=64)
def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _hex(color: str, fallback=(16, 16, 32)):
    try:
        c = color.lstrip("#")
        if len(c) == 3:
            c = "".join(ch * 2 for ch in c)
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, IndexError):
        return fallback


def render_key(
    size: int,
    label: str = "",
    icon_path: str = "",
    bg_color: str = "#101020",
    text_color: str = "#ffffff",
    pressed: bool = False,
    label_pos: str = "bottom",
) -> Image.Image:
    """Return an RGB PIL image (size x size), upright (no device rotation yet).
    If pressed, brighten the whole key as a simple press flash.
    label_pos "top" swaps the icon/label stacking; it only matters when both
    an icon and a label are drawn."""
    from . import assets
    icon_path = assets.resolve_icon(icon_path)
    label_top = label_pos == "top"
    img = Image.new("RGB", (size, size), _hex(bg_color))

    # Whether an icon was actually PAINTED — not merely configured. The text
    # layout below shrinks the font and bottom-aligns it to make room for an
    # icon; keying that off the path meant a deleted or undecodable icon left
    # the label small and jammed against the bottom edge of an empty key.
    drew_icon = False
    if icon_path and os.path.exists(icon_path):
        try:
            icon = Image.open(icon_path).convert("RGBA")
            pad = int(size * 0.08)
            box = size - 2 * pad
            # If there's also a label, leave room for it.
            if label:
                box = int(box * 0.72)
            icon.thumbnail((box, box), Image.Resampling.LANCZOS)
            x = (size - icon.width) // 2
            if not label:
                y = (size - icon.height) // 2
            elif label_top:
                y = size - pad - icon.height
            else:
                y = pad
            img.paste(icon, (x, y), icon)
            drew_icon = True
        except Exception as e:
            # Broad on purpose: a bad icon must degrade to a bare-background
            # key, never break the whole frame render. UnidentifiedImageError
            # and truncated files raise OSError, but a valid-but-huge image
            # trips Pillow's DecompressionBombError, which is NOT an OSError.
            # But SAY so — a silently blank key (e.g. an SVG, which Pillow
            # cannot decode) was indistinguishable from a missing icon.
            log.warning("icon %s could not be decoded: %s", icon_path, e)

    if label:
        # Pillow's textlength() REFUSES multiline text (ValueError), and a
        # newline reaches here easily: Qt's QLineEdit keeps '\n' on paste, and
        # an imported or hand-edited config can carry one. That raised through
        # every GUI render path into MainWindow.__init__, so once such a label
        # was saved the window could never open again. Fold newlines into
        # spaces and let _wrap lay the label out for the key.
        label = " ".join(label.split())
    if label:
        draw = ImageDraw.Draw(img)
        base_fs = max(10, int(size * (0.20 if drew_icon else 0.24)))
        max_w = size - 6
        # Shrink the font a little so a short label like "Bright +" stays on one
        # line (matching the other keys) before we fall back to wrapping.
        fs = base_fs
        min_fs = max(8, int(base_fs * 0.6))
        while fs > min_fs and draw.textlength(label, font=_font(fs)) > max_w:
            fs -= 1
        font = _font(fs)
        lines = _wrap(draw, label, font, max_w)
        line_h = fs + 2
        total_h = line_h * len(lines)
        if not drew_icon:
            y0 = (size - total_h) // 2
        elif label_top:
            y0 = 0
        else:
            y0 = size - total_h
        y0 = max(0, min(y0, size - total_h))
        tcol = _hex(text_color, (255, 255, 255))
        for i, line in enumerate(lines):
            bb = draw.textbbox((0, 0), line, font=font)
            w = bb[2] - bb[0]
            x = int((size - w) // 2 - bb[0])
            y = y0 + i * line_h
            # subtle shadow for legibility over icons/backgrounds
            draw.text((x + 1, y + 1), line, font=font, fill=(0, 0, 0))
            draw.text((x, y), line, font=font, fill=tcol)

    if pressed:
        # Simple press feedback: flash the whole key brighter.
        img = ImageEnhance.Brightness(img.convert("RGB")).enhance(1.6)
    return img


def _wrap(draw, text, font, max_w):
    words = text.split()
    if not words:
        return [text]
    lines, cur = [], words[0]
    for w in words[1:]:
        trial = cur + " " + w
        if draw.textbbox((0, 0), trial, font=font)[2] <= max_w:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines[:3]


def pil_to_qimage(image: Image.Image):
    """Convert a PIL image to a QImage (deep copy so it owns its buffer)."""
    from PyQt6.QtGui import QImage
    im = image.convert("RGBA")
    data = im.tobytes("raw", "RGBA")
    qimg = QImage(data, im.width, im.height, QImage.Format.Format_RGBA8888)
    return qimg.copy()


def to_device_jpeg(image: Image.Image, rotation: int = 0,
                   flip=(False, False), quality: int = 90) -> bytes:
    """Apply device orientation and return JPEG bytes ready for the transport."""
    if rotation:
        image = image.rotate(rotation)
    if flip[0]:
        image = image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if flip[1]:
        image = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()

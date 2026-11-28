"""
Key image rendering. Composes a background colour, an optional icon, and an
optional text label into a square key image. Used both to push JPEGs to the
device and to draw the live preview in the GUI.
"""
from __future__ import annotations

import io
import logging
import os
import re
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


# The text fonts above have no emoji glyphs, so emoji runs are drawn with a
# colour emoji font instead. Noto Color Emoji is a CBDT bitmap font that
# FreeType will only load at its native strike size, so emoji are rendered at
# _EMOJI_STRIKE px and scaled down to the label's font size.
_EMOJI_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",        # Debian/Ubuntu
    "/usr/share/fonts/google-noto-emoji/NotoColorEmoji.ttf",    # Fedora
    "/usr/share/fonts/google-noto-color-emoji-fonts/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto/NotoColorEmoji.ttf",                 # Arch
    "/usr/share/fonts/TTF/NotoColorEmoji.ttf",
]
_EMOJI_STRIKE = 109


@lru_cache(maxsize=1)
def _emoji_font() -> ImageFont.FreeTypeFont | None:
    for path in _EMOJI_FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, _EMOJI_STRIKE)
            except OSError:
                continue
    return None


# Pictographs plus the joiners/modifiers that glue multi-codepoint emoji
# (ZWJ families, skin tones, flags, keycaps, tag sequences) into one cluster,
# so the shaper sees the whole sequence and draws a single glyph.
_EMOJI_RUN = re.compile(
    "(?:[#*0-9]\uFE0F?\u20E3"
    "|[\u00A9\u00AE\u203C\u2049\u2122\u2139\u2194-\u21AA\u231A-\u23FF"
    "\u24C2\u25AA-\u27BF\u2934\u2935\u2B05-\u2B55\u3030\u303D\u3297\u3299"
    "\U0001F000-\U0001FAFF]"
    "[\uFE0F\u200D\U0001F3FB-\U0001F3FF\U000E0020-\U000E007F"
    "\u2194-\u2B55\U0001F000-\U0001FAFF]*)+"
)


def _runs(text: str) -> list[tuple[str, bool]]:
    """Split text into (chunk, is_emoji) runs. Without an emoji font every
    chunk is plain text, which keeps the old tofu rendering rather than
    dropping characters."""
    if _emoji_font() is None:
        return [(text, False)]
    out, pos = [], 0
    for m in _EMOJI_RUN.finditer(text):
        if m.start() > pos:
            out.append((text[pos:m.start()], False))
        out.append((m.group(), True))
        pos = m.end()
    if pos < len(text):
        out.append((text[pos:], False))
    return out


@lru_cache(maxsize=256)
def _emoji_image(run: str, fs: int) -> Image.Image:
    """The emoji run rendered in colour and scaled to line height fs."""
    efont = _emoji_font()
    assert efont is not None
    w = max(1, int(efont.getlength(run)))
    canvas = Image.new("RGBA", (w, _EMOJI_STRIKE * 5 // 4), (0, 0, 0, 0))
    ImageDraw.Draw(canvas).text((0, 0), run, font=efont, embedded_color=True)
    bbox = canvas.getbbox()
    if bbox is None:
        return Image.new("RGBA", (1, fs), (0, 0, 0, 0))
    scale = fs / _EMOJI_STRIKE
    canvas = canvas.crop((0, 0, w, bbox[3]))
    return canvas.resize((max(1, round(w * scale)), max(1, round(bbox[3] * scale))),
                         Image.Resampling.LANCZOS)


def _is_single_emoji(text: str) -> bool:
    """True if text is one emoji cluster (ZWJ sequences, flags and skin tones
    included). The shaper merges a cluster into one glyph, so a run whose
    advance is about one glyph wide holds exactly one emoji."""
    runs = _runs(text)
    if len(runs) != 1 or not runs[0][1]:
        return False
    efont = _emoji_font()
    assert efont is not None
    return efont.getlength(text) <= efont.getlength("\U0001F600") * 1.2


def _text_width(draw, text: str, font, fs: int) -> float:
    width = 0.0
    for chunk, is_emoji in _runs(text):
        if is_emoji:
            width += _emoji_image(chunk, fs).width
        else:
            width += draw.textlength(chunk, font=font)
    return width


def _text_bbox(draw, text: str, font, fs: int) -> tuple[float, float, float, float]:
    """(left, top, right, bottom) of text drawn at the origin, emoji included."""
    runs = _runs(text)
    if len(runs) == 1 and not runs[0][1]:
        return draw.textbbox((0, 0), text, font=font)
    left = None
    top, bottom = float(fs), 0.0
    x = 0.0
    for chunk, is_emoji in runs:
        if is_emoji:
            em = _emoji_image(chunk, fs)
            if left is None:
                left = x
            top = min(top, 0)
            bottom = max(bottom, em.height)
            x += em.width
        else:
            bb = draw.textbbox((x, 0), chunk, font=font)
            if left is None:
                left = bb[0]
            top, bottom = min(top, bb[1]), max(bottom, bb[3])
            x += draw.textlength(chunk, font=font)
    return (left or 0.0, top, x, bottom)


def _draw_line(img, draw, xy, text, font, fs, fill, shadow=(0, 0, 0)):
    x, y = xy
    for chunk, is_emoji in _runs(text):
        if is_emoji:
            em = _emoji_image(chunk, fs)
            alpha = em.getchannel("A")
            img.paste(shadow, (round(x) + 1, y + 1, round(x) + 1 + em.width,
                               y + 1 + em.height), alpha)
            img.paste(em, (round(x), y), em)
            x += em.width
        else:
            draw.text((x + 1, y + 1), chunk, font=font, fill=shadow)
            draw.text((x, y), chunk, font=font, fill=fill)
            x += draw.textlength(chunk, font=font)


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
) -> Image.Image:
    """Return an RGB PIL image (size x size), upright (no device rotation yet).
    If pressed, brighten the whole key as a simple press flash."""
    from . import assets
    icon_path = assets.resolve_icon(icon_path)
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
            # If there's also a label, leave room at the bottom.
            if label:
                box = int(box * 0.72)
            icon.thumbnail((box, box), Image.Resampling.LANCZOS)
            x = (size - icon.width) // 2
            y = pad if label else (size - icon.height) // 2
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
    if label and not drew_icon and _is_single_emoji(label):
        # A lone emoji with no icon stands in for the icon: fill the key.
        pad = int(size * 0.08)
        em = _emoji_image(label, _EMOJI_STRIKE)
        em = em.crop(em.getbbox())
        em.thumbnail((size - 2 * pad, size - 2 * pad), Image.Resampling.LANCZOS)
        img.paste(em, ((size - em.width) // 2, (size - em.height) // 2), em)
        label = ""
    if label:
        draw = ImageDraw.Draw(img)
        base_fs = max(10, int(size * (0.20 if drew_icon else 0.24)))
        max_w = size - 6
        # Shrink the font a little so a short label like "Bright +" stays on one
        # line (matching the other keys) before we fall back to wrapping.
        fs = base_fs
        min_fs = max(8, int(base_fs * 0.6))
        while fs > min_fs and _text_width(draw, label, _font(fs), fs) > max_w:
            fs -= 1
        font = _font(fs)
        lines = _wrap(draw, label, font, max_w)
        line_h = fs + 2
        total_h = line_h * len(lines)
        y0 = (size - total_h) if drew_icon else (size - total_h) // 2
        y0 = max(0, min(y0, size - total_h))
        tcol = _hex(text_color, (255, 255, 255))
        for i, line in enumerate(lines):
            bb = _text_bbox(draw, line, font, fs)
            w = bb[2] - bb[0]
            x = int((size - w) // 2 - bb[0])
            y = y0 + i * line_h
            # The shadow keeps labels legible over icons and light backgrounds.
            _draw_line(img, draw, (x, y), line, font, fs, tcol)

    if pressed:
        # Simple press feedback: flash the whole key brighter.
        img = ImageEnhance.Brightness(img.convert("RGB")).enhance(1.6)
    return img


def _wrap(draw, text, font, max_w):
    fs = getattr(font, "size", 11)
    words = text.split()
    if not words:
        return [text]
    lines, cur = [], words[0]
    for w in words[1:]:
        trial = cur + " " + w
        if _text_bbox(draw, trial, font, fs)[2] <= max_w:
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

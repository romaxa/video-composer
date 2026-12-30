"""Draw one small, independent RGBA overlay. Pillow is optional until render time."""

from __future__ import annotations

import unicodedata
from pathlib import Path

# All measurements use a 2160 px short edge so curves and type downsample together.
_EDGE = 2160
_MAC = Path("/System/Library/Fonts")
_LINUX = Path("/usr/share/fonts/truetype")
_SANS = (_MAC / "Avenir Next.ttc", 2)
_BOLD = (_LINUX / "dejavu/DejaVuSans-Bold.ttf", 0)
_SERIF = (_MAC / "Supplemental/Georgia.ttf", 0)
_FACES = {
    "minimal": (_SANS, _BOLD),
    "cinematic": (_SERIF, (_LINUX / "dejavu/DejaVuSerif.ttf", 0)),
    "playful": ((_MAC / "Avenir Next.ttc", 0), _BOLD),
    "travel": (_SANS, _BOLD),
}
# Title size, corner radius, background, detail color.
_STYLES = {
    "minimal": (83, 30, "#0c131dd6", "#d7e0ed"),
    "cinematic": (101, 23, "#0e1420dd", "#f3cf90"),
    "playful": (100, 101, "#292044de", "#ffdb83"),
    "travel": (92, 35, "#072429dd", "#89e6cf"),
}


def _face(kind, size, text):
    from PIL import ImageFont

    # Test the actual glyph masks. A missing character will otherwise often
    # produce an apparently successful render containing tiny empty boxes.
    options = (*_FACES[kind], _SANS, _BOLD, (_MAC / "Supplemental/Arial Unicode.ttf", 0),
               (_LINUX / "wqy/wqy-zenhei.ttc", 0))
    for path, index in dict.fromkeys(options):
        if not path.is_file():
            continue
        try:
            font = ImageFont.truetype(str(path), size, index=index)
        except OSError:
            continue
        missing = bytes(font.getmask("\U0010ffff"))
        if all(bytes(font.getmask(c)) != missing for c in set(text) if not c.isspace()):
            return font
    raise ValueError("No installed title font covers this text. Install DejaVu Sans or edit the cue.")


def _icon(emoji):
    from PIL import Image, ImageDraw, ImageFont

    glyph = emoji.removesuffix("\ufe0f")
    if len(glyph) != 1:
        raise ValueError("Choose one supported emoji per cue")
    # Color fonts have fixed bitmap strikes. Load a native strike first.
    for path, size in ((_MAC / "Apple Color Emoji.ttc", 160),
                       (_LINUX / "noto/NotoColorEmoji.ttf", 109)):
        if not path.is_file():
            continue
        try:
            font = ImageFont.truetype(str(path), size)
            left, top, right, bottom = font.getbbox(glyph)
            if right <= left or bottom <= top:
                continue
            icon = Image.new("RGBA", (right - left, bottom - top))
            check = icon.copy()
            # A real bitmap ignores the ink, even if the artwork itself is
            # grayscale. A monochrome fallback outline changes with the ink.
            for canvas, fill in ((icon, "white"), (check, "black")):
                ImageDraw.Draw(canvas).text((-left, -top), glyph, fill=fill, font=font, embedded_color=True)
        except OSError:
            continue
        if icon.getbbox() and icon == check:
            return icon.crop(icon.getbbox())
    raise ValueError("Cannot render this emoji in color. Install Apple Color Emoji or Noto Color Emoji.")


def _lines(font, text, limit):
    """Keep short labels on one line and balance a long label at a word boundary."""
    def measure(line):
        x, y, r, b = font.getbbox(line)
        return line, x, y, r - x, b - y

    full = measure(text)
    if full[3] <= limit:
        return [full]
    breaks = [i for i, ch in enumerate(text) if ch == " "] or [len(text) // 2]
    pairs = ((measure(text[:i]), measure(text[i:].lstrip())) for i in breaks)
    return min(pairs, key=lambda pair: max(line[3] for line in pair))


def _paint_icon(tile, icon, x, size):
    from PIL import Image

    scale = size / max(icon.size)
    icon = icon.resize(tuple(max(1, round(n * scale)) for n in icon.size), Image.Resampling.LANCZOS)
    tile.alpha_composite(icon, (x + (size - icon.width) // 2, (tile.height - icon.height) // 2))


def render_tile(path: Path, width: int, height: int, title: str, emoji: str, style: str,
                subtitle: str = "") -> None:
    """Write a cropped, transparent tile sized for the full video frame."""
    try:
        from PIL import Image, ImageDraw, ImageOps
    except ImportError:
        raise ValueError("Rendering annotations requires Pillow 9.2 or newer") from None
    if style not in _STYLES or min(width, height) < 2:
        raise ValueError("Invalid annotation style or video dimensions")
    title, subtitle = (unicodedata.normalize("NFC", " ".join(t.split())) for t in (title, subtitle))
    if not (title or emoji) or len(title) > 56 or len(subtitle) > 70:
        raise ValueError("Choose an emoji or a short title and subtitle")
    icon = _icon(emoji) if emoji else None
    scale = min(width, height) / _EDGE
    if not title:
        tile = Image.new("RGBA", (270, 270))
        _paint_icon(tile, icon, 10, 250)
    else:
        size, radius, bg, accent = _STYLES[style]
        pad = 55 if style != "playful" else 74
        badge = 140 if subtitle or style == "playful" else 116
        rule = style in ("cinematic", "travel")
        inset = pad + (badge + 42 if icon else 0)
        limit = int(width * .80 / scale) - pad - inset
        rows = []
        for text, face, px, ink in ((subtitle, "minimal", 54, accent), (title, style, size, "#fffdf6")):
            if text:
                font = _face(face, px, text)
                rows.extend((font, ink, line) for line in _lines(font, text, limit))
        text_width = max(line[3] for _, _, line in rows)
        text_height = sum(line[4] for _, _, line in rows) + 24 * (len(rows) - 1)
        box_height = max(text_height + 94, badge + 56 if icon else 0)
        tile = Image.new("RGBA", (inset + text_width + pad, box_height))
        draw = ImageDraw.Draw(tile)
        draw.rounded_rectangle((0, 0, tile.width - 1, tile.height - 1), radius=radius, fill=bg)
        if rule:
            draw.rounded_rectangle((20, 38, 27, box_height - 39), radius=4, fill=accent)
        if icon:
            _paint_icon(tile, icon, pad, badge)
        y = (box_height - text_height) // 2
        for font, ink, (line, left, top, _, h) in rows:
            draw.text((inset - left, y - top), line, font=font, fill=ink)
            y += h + 24
    # Keep one clear pixel beyond the antialiased edge, even on small exports.
    border = 1 if min(width, height) >= 12 else 0
    scale = min(scale, (int(width * .86) - 2 * border) / tile.width,
                (int(height * .35) - 2 * border) / tile.height)
    target = tuple(max(1, round(n * scale)) for n in tile.size)
    output = tile.resize(target, Image.Resampling.LANCZOS)
    ImageOps.expand(output, border=border).save(path, format="PNG")

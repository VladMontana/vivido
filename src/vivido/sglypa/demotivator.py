from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/timesbd.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        if Path(path).exists():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default(size=size)


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    words = text.split()
    if not words:
        return []

    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines[:4]


def create_demotivator(image_bytes: bytes, title: str, subtitle: str = "") -> bytes:
    """Генерирует классический демотиватор в формате JPEG."""
    with Image.open(BytesIO(image_bytes)) as src:
        img = src.convert("RGB")

    # Масштабируем картинку в удобный диапазон для демотиватора
    max_w, max_h = 680, 520
    if img.width < 360:
        scale = 360 / img.width
        img = img.resize((360, max(1, int(img.height * scale))), Image.Resampling.LANCZOS)
    img.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)

    side_pad = 54
    top_pad = 44
    frame_gap = 6
    frame_border = 2

    canvas_w = img.width + (side_pad + frame_gap + frame_border) * 2
    text_max_w = canvas_w - 48

    title_font = _load_font(34)
    sub_font = _load_font(22)

    scratch_draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    title_lines = _wrap_text(scratch_draw, title.strip(), title_font, text_max_w)
    sub_lines = _wrap_text(scratch_draw, subtitle.strip(), sub_font, text_max_w) if subtitle else []

    title_line_h = 42
    sub_line_h = 28
    text_block_h = (
        28
        + len(title_lines) * title_line_h
        + (10 + len(sub_lines) * sub_line_h if sub_lines else 0)
        + 36
    )

    frame_total_h = img.height + (frame_gap + frame_border) * 2
    canvas_h = top_pad + frame_total_h + text_block_h

    canvas = Image.new("RGB", (canvas_w, canvas_h), (0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    outer_x1 = side_pad
    outer_y1 = top_pad
    outer_x2 = canvas_w - side_pad - 1
    outer_y2 = top_pad + frame_total_h - 1
    draw.rectangle([outer_x1, outer_y1, outer_x2, outer_y2], outline=(255, 255, 255), width=frame_border)

    img_x = outer_x1 + frame_border + frame_gap
    img_y = outer_y1 + frame_border + frame_gap
    canvas.paste(img, (img_x, img_y))

    y = outer_y2 + 26
    for line in title_lines:
        w = draw.textlength(line, font=title_font)
        draw.text(((canvas_w - w) / 2, y), line, fill=(255, 255, 255), font=title_font)
        y += title_line_h

    if sub_lines:
        y += 8
        for line in sub_lines:
            w = draw.textlength(line, font=sub_font)
            draw.text(((canvas_w - w) / 2, y), line, fill=(210, 210, 210), font=sub_font)
            y += sub_line_h

    out = BytesIO()
    canvas.save(out, format="JPEG", quality=90)
    return out.getvalue()

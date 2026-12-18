import colorsys
import functools
import hashlib
from PIL import Image, ImageDraw, ImageFont
from io import BytesIO
import requests
import logging
from . import image

logger = logging.getLogger(__name__)


# Fonts to try when the preferred font cannot draw all of the text.
FALLBACK_FONTS = (
    "Helvetica", "FreeSans", "Arial", "DejaVuSans",
    # Large Unicode coverage, e.g. CJK
    "Arial Unicode", "Hiragino Sans GB", "NotoSansCJK-Regular", "msyh", "arialuni",
)


def make_cover(title, author, width=1200, height=1600, fontname="Helvetica", fontsize=40, bgcolor=None, textcolor=(255, 255, 255), wrapat=None):
    """Make a cover with the title and author.

    fontsize is for a cover 600 pixels wide, and changes with the width.
    The text gets smaller until it fits. wrapat is a maximum number of
    characters on a line. With no bgcolor, the color comes from the title
    and author, so that covers are different but stay the same each time.
    """
    if bgcolor is None:
        bgcolor = _color_for(title + author)
    img = Image.new("RGB", (width, height), bgcolor)
    draw = ImageDraw.Draw(img)

    scale = width / 600
    margin = width * 0.08
    max_width = width - 2 * margin

    _draw_fitted(draw, title, fontname, fontsize * scale, textcolor, wrapat,
                 max_width, max_height=height * 0.5, center=(width / 2, height * 0.38))
    _draw_fitted(draw, author, fontname, fontsize * scale * 0.7, textcolor, wrapat,
                 max_width, max_height=height * 0.15, center=(width / 2, height * 0.82))

    output = BytesIO()
    img.save(output, "PNG")
    output.name = 'cover.png'
    # writing left the cursor at the end of the file, so reset it
    output.seek(0)
    return output


def _color_for(text):
    # A dark color, so that light text is easy to read.
    digest = hashlib.sha256(text.encode('utf-8')).digest()
    r, g, b = colorsys.hls_to_rgb(digest[0] / 255, 0.28, 0.55)
    return (int(r * 255), int(g * 255), int(b * 255))


def _draw_fitted(draw, text, fontname, size, fill, wrapat, max_width, max_height, center):
    min_size = max(10, size / 4)
    while True:
        font = _font_for(text, fontname, size)
        wrapped = _wrap(text, font, max_width, wrapat)
        left, top, right, bottom = draw.multiline_textbbox((0, 0), wrapped, font=font, align='center')
        if (right - left <= max_width and bottom - top <= max_height) or size <= min_size:
            break
        size *= 0.9
    x = center[0] - (left + right) / 2
    y = center[1] - (top + bottom) / 2
    draw.multiline_text(
        (x, y), wrapped, font=font, fill=fill, align='center',
        stroke_width=max(1, round(size / 30)), stroke_fill=(0, 0, 0),
    )


@functools.cache
def _font_for(text, preferred, size):
    """Return the first font that can draw all of text."""
    first = None
    for name in (preferred, *FALLBACK_FONTS):
        try:
            font = ImageFont.truetype(name, size=size)
        except OSError:
            continue
        if first is None:
            first = font
        if _can_draw(font, text):
            return font
    if first is None:
        logger.warning("Found no TrueType fonts for the cover")
        return ImageFont.load_default(size=size)
    return first


def _can_draw(font, text):
    # A missing glyph draws as the same "notdef" box as an unassigned code point.
    notdef = bytes(font.getmask('\U0010ffff'))
    return all(c.isspace() or bytes(font.getmask(c)) != notdef for c in set(text))


def _wrap(text, font, max_width, wrapat=None):
    lines = []
    for word in text.split():
        # A word wider than the line (such as CJK text, which has no spaces) breaks at any character.
        while font.getlength(word) > max_width or (wrapat and len(word) > wrapat):
            cut = len(word) - 1
            while cut > 1 and (font.getlength(word[:cut]) > max_width or (wrapat and cut > wrapat)):
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        candidate = f'{lines[-1]} {word}' if lines else word
        if lines and font.getlength(candidate) <= max_width and not (wrapat and len(candidate) > wrapat):
            lines[-1] = candidate
        else:
            lines.append(word)
    return '\n'.join(lines)


def make_cover_from_url(url, title, author, **cover_options):
    try:
        logger.info("Downloading cover from " + url)
        img = requests.Session().get(url)
        cover = BytesIO(img.content)

        imgformat = Image.open(cover).format
        # The `Image.open` read a few bytes from the stream to work out the
        # format, so reset it:
        cover.seek(0)

        if imgformat != "PNG":
            cover = image._convert_to_new_format(cover, "PNG")
    except Exception as e:
        logger.info("Encountered an error downloading cover: " + str(e))
        cover = make_cover(title, author, **cover_options)

    return cover


if __name__ == '__main__':
    f = make_cover('Test of a Title which is quite long and will require multiple lines', 'Some Dude')
    with open('output.png', 'wb') as out:
        out.write(f.read())

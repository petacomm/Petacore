"""The shareable project card.

Takes the numbers from `stats` and lays them out as a poster people can post
— the same idea as a Strava activity card. Everything is generated as SVG
text, so no drawing library is required; the app rasterises it to PNG with
whatever the toolkit already provides.

Three shapes are offered:

    story    1080 x 1920   9:16, for stories and reels
    square   1080 x 1080   1:1, for feeds
    wide     1920 x 1080   16:9, for slides and READMEs
"""

import html
import os

from . import stats

SIZES = {
    "story": (1080, 1920),
    "square": (1080, 1080),
    "wide": (1920, 1080),
}

# Brand colours, used by the Overview page inside the app.
LANGUAGE_COLOURS = {
    "Python": "#3572A5", "JavaScript": "#f1e05a", "TypeScript": "#3178c6",
    "HTML": "#e34c26", "CSS": "#563d7c", "C": "#555555", "C++": "#f34b7d",
    "C#": "#178600", "Java": "#b07219", "Rust": "#dea584", "Go": "#00ADD8",
    "PHP": "#4F5D95", "Ruby": "#701516", "Swift": "#F05138",
    "Kotlin": "#A97BFF", "Lua": "#000080", "Shell": "#89e051",
    "SQL": "#e38c00", "JSON": "#a0a0a0", "YAML": "#cb171e",
    "TOML": "#9c4221", "XML": "#0060ac", "Markdown": "#083fa1",
    "Vala": "#a56de2", "Dart": "#00B4AB", "R": "#198CE7", "Perl": "#0298c3",
    "Elixir": "#6e4a7e", "Haskell": "#5e5086", "Scala": "#c22d40",
}
FALLBACK_COLOURS = ["#8ab4f8", "#f28b82", "#fdd663", "#81c995", "#c58af9",
                    "#78d9ec", "#ffa26b"]

# The card itself uses a flat palette of its own instead: some brand colours
# are nearly as dark as the card, and would vanish on a phone screen.
BAR_COLOURS = ["#9341cf", "#ffffff", "#9a9a9a", "#626262"]

FONT = "Ubuntu, Ubuntu Sans, sans-serif"

BG = "#1a1a1a"
TEXT = "#ffffff"
DIM = "#b5b5b5"
LINE = "#474747"           # the thin lines between sections
TRACK = "#303030"          # what is left of the bar: every other language


def colour_for(language, index):
    """Brand colour, for the in-app language list."""
    return LANGUAGE_COLOURS.get(
        language, FALLBACK_COLOURS[index % len(FALLBACK_COLOURS)])


def format_percent(value):
    """Small shares would round to a misleading '0%', so keep a decimal
    until the number is genuinely a whole percent."""
    if value >= 10 or value == int(value):
        return f"{value:.0f}%"
    if value >= 1:
        return f"{value:.1f}%"
    return f"{value:.1f}%" if value >= 0.1 else "<0.1%"


def bar_colour(index):
    """Card palette, in order of language share."""
    return BAR_COLOURS[index % len(BAR_COLOURS)]


def _esc(text):
    return html.escape(str(text), quote=True)


def _inline_icon(path, x, y, size):
    """Drop another SVG file into the card at (x, y).

    The file's own markup is embedded rather than linked, because external
    references are not resolved by every rasteriser — inlining makes the card
    render identically everywhere.
    """
    import re as _re
    try:
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()
    except OSError:
        return ""
    match = _re.search(r"<svg[^>]*>(.*)</svg>", source, _re.S)
    if not match:
        return ""
    inner = match.group(1)

    # Editors leave their own namespaced markup behind (sodipodi:namedview,
    # inkscape:*). Renderers such as rsvg refuse to parse a document that
    # uses a prefix it was never told about, so strip all of it.
    inner = _re.sub(r"<(sodipodi|inkscape|dc|cc|rdf):[^>]*>.*?"
                    r"</\1:[^>]*>", "", inner, flags=_re.S)
    inner = _re.sub(r"<(sodipodi|inkscape|dc|cc|rdf):[^>]*/?>", "", inner)
    inner = _re.sub(r"<metadata\b.*?</metadata>", "", inner, flags=_re.S)
    inner = _re.sub(r'\s(sodipodi|inkscape):[\w-]+="[^"]*"', "", inner)
    # any other undeclared prefix would abort parsing, so drop those too
    inner = _re.sub(r'\s(?!xlink:)[a-zA-Z][\w-]*:[\w-]+="[^"]*"', "", inner)

    box = _re.search(r'viewBox="([\d.\-\s]+)"', source)
    if box:
        numbers = [float(v) for v in box.group(1).split()]
        native = max(numbers[2], numbers[3]) if len(numbers) == 4 else 24.0
    else:
        native = 24.0
    scale = size / native
    return (f'<g transform="translate({x},{y}) scale({scale:.4f})">'
            f'{inner}</g>')


def _icon_path(folder, name):
    here = os.path.dirname(os.path.abspath(__file__))
    candidate = os.path.join(here, folder, name + ".svg")
    return candidate if os.path.isfile(candidate) else None


def _text_width(text, size):
    """Roughly how wide a line of light Ubuntu is. Nothing here can measure
    text, so this errs on the wide side: a line that is a little short looks
    fine, one that runs off the card does not."""
    total = 0.0
    for char in str(text):
        if ord(char) >= 0x2E80:                # Chinese and its neighbours
            total += 1.0
        elif "\u0600" <= char <= "\u06ff":     # Arabic runs wide in places
            total += 0.75
        elif char in "ilj.,:;|!'()[] \u202f":
            total += 0.30
        elif char in "mwMW@%":
            total += 0.88
        elif char.isupper():
            total += 0.68
        else:
            total += 0.56
    return total * size


def _wrap(text, size, width):
    """Break on spaces so that no line is wider than `width`."""
    lines = []
    for word in str(text).split():
        if lines and _text_width(f"{lines[-1]} {word}", size) <= width:
            lines[-1] += f" {word}"
        else:
            lines.append(word)
    return lines or [""]


def _title(name, size, width, max_lines):
    """The project's name as lines, and the size they fit at. A long name
    goes onto a second line before it is made any smaller."""
    while size > 20:
        lines = _wrap(name, size, width)
        if len(lines) <= max_lines and all(
                _text_width(line, size) <= width for line in lines):
            break
        size -= 4
    return lines[:max_lines], size


class _Canvas:
    """Collects the card's parts. Everything is placed from the leading
    edge, and the whole card mirrors itself for Arabic."""

    def __init__(self, width, height, mirrored):
        self.width, self.height = width, height
        self.mirrored = mirrored
        self.parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" '
            f'xmlns:xlink="http://www.w3.org/1999/xlink" '
            f'width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}">',
            f'<rect width="{width}" height="{height}" fill="{BG}"/>']

    def _left(self, x, width):
        return self.width - x - width if self.mirrored else x

    def rect(self, x, y, width, height, fill):
        self.parts.append(
            f'<rect x="{self._left(x, width):.1f}" y="{y:.1f}" '
            f'width="{width:.1f}" height="{height:.1f}" fill="{fill}"/>')

    def text(self, x, y, text, size, fill=TEXT, end=False, light=False):
        """`y` is the baseline. `end` sets the text against `x` from the
        other side, for a column of numbers."""
        text = str(text)
        if any("\u0600" <= char <= "\u06ff" for char in text):
            # read the line from the right, or "161.5 KB" and "Made with
            # Petacore" come out with their words swapped
            text = f"\u2067{text}\u2069"
        self.parts.append(
            f'<text x="{self._left(x, 0):.1f}" y="{y:.1f}" fill="{fill}" '
            f'font-family="{FONT}" font-size="{size}" '
            f'font-weight="{300 if light else 400}" '
            f'text-anchor="{"end" if end != self.mirrored else "start"}">'
            f'{_esc(text)}</text>')

    def png(self, path, x, y, size):
        """A bitmap, embedded: a rasteriser may not follow a link."""
        import base64
        try:
            with open(path, "rb") as f:
                encoded = base64.b64encode(f.read()).decode("ascii")
        except OSError:
            return False
        self.parts.append(
            f'<image x="{self._left(x, size):.1f}" y="{y:.1f}" '
            f'width="{size}" height="{size}" '
            f'xlink:href="data:image/png;base64,{encoded}"/>')
        return True

    def svg(self):
        return "\n".join(self.parts + ["</svg>"])


def _draw_figures(canvas, figures, x, y, width, value_size, label_size):
    """Numbers side by side, each with its name underneath. Returns the
    height used."""
    column = width / len(figures)
    # one size for all of them, small enough for the longest
    widest = max(_text_width(value, value_size) for value, _label in figures)
    value_size = int(min(value_size, value_size * (column - 40) / widest))
    label_size = int(min(label_size, min(
        label_size * (column - 40) / _text_width(label, label_size)
        for _value, label in figures)))
    for index, (value, label) in enumerate(figures):
        left = x + column * index
        canvas.text(left, y + value_size * 0.76, value, value_size,
                    light=True)
        canvas.text(left, y + value_size * 0.76 + label_size * 1.75, label,
                    label_size, DIM)
    return value_size * 0.76 + label_size * 2.0


def _draw_languages(canvas, languages, x, y, width, bar, size, columns):
    """The bar, then a row for each language. Returns the height used."""
    canvas.rect(x, y, width, bar, TRACK)
    cursor = x
    for index, item in enumerate(languages):
        part = min(width * item["percent"] / 100.0, x + width - cursor)
        if part > 0:
            canvas.rect(cursor, y, part, bar, bar_colour(index))
            cursor += part
    top = y + bar + size * 0.7
    row, gap = size * 2.3, size * 2.0
    column = (width - gap * (columns - 1)) / columns
    for index, item in enumerate(languages):
        left = x + (column + gap) * (index % columns)
        line = top + row * (index // columns)
        base = line + row / 2 + size * 0.35
        canvas.rect(left, base - size * 0.68, size * 0.66, size * 0.66,
                    bar_colour(index))
        canvas.text(left + size * 1.25, base, item["language"], size)
        canvas.text(left + column, base, format_percent(item["percent"]),
                    size, DIM, end=True)
        if index + columns < len(languages):
            canvas.rect(left, line + row, column, 2, TRACK)
    rows = -(-len(languages) // columns)
    return bar + size * 0.7 + row * rows


def build_svg(project_name: str, data: dict, shape: str = "story") -> str:
    """Compose the card. `data` is the dict returned by stats.analyse().

    A designer's template in card-templates/ wins over the built-in layout,
    which is the Overview page's: light type, thin lines, one accent. Each
    part reports the height it took and the next one starts below it, so
    nothing can land on top of anything else.
    """
    custom = render_template(shape, project_name, data)
    if custom:
        return custom

    from .i18n import is_rtl, translator as _
    from .util import human_size
    width, height = SIZES.get(shape, SIZES["story"])
    canvas = _Canvas(width, height, is_rtl())
    languages = data.get("languages", [])[:4]
    lines = (f'{data.get("lines", 0):,}'.replace(",", "\u202f"),
             _("stat_lines"))
    rest = [(stats.human_count(data.get("characters", 0)), _("stat_chars")),
            (f'{data.get("files", 0):,}'.replace(",", "\u202f"),
             _("stat_files"))]
    size = (human_size(data.get("bytes", 0)), _("stat_size"))

    if shape == "wide":
        _wide(canvas, project_name, [lines] + rest, languages)
    elif shape == "square":
        _square(canvas, project_name, [lines] + rest, languages)
    else:
        _story(canvas, project_name, lines, rest + [size], languages)
    return canvas.svg()


def _footer(canvas, x, baseline, size):
    from .i18n import translator as _
    mark = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "brand-icons", "petacore.png")
    side = int(size * 1.9)
    if canvas.png(mark, x, baseline - size * 0.35 - side / 2, side):
        x += side + size * 0.6
    canvas.text(x, baseline, _("card_made_with"), size, DIM)


def _story(canvas, name, lines, rest, languages):
    """9:16. The apps that show a story lay their own buttons over its top
    and bottom, so what matters stays between the two."""
    from .i18n import translator as _
    x, inner = 96, canvas.width - 192
    title, title_size = _title(name, 136, inner, 3)
    hero = min(230, int(230 * inner / max(1, _text_width(lines[0], 230))))
    # what is drawn, without the space between: it decides that space
    used = (title_size * (0.92 + 1.1 * (len(title) - 1))
            + hero * 0.76 + 70 + 126
            + (72 + 28 + 25 + 83 * len(languages) if languages else 0))
    top, bottom = 220, 1710
    gap = max(48, min(100, (bottom - top - used) / (4.8 if languages else 2.8)))
    y = top

    y += title_size * 0.76
    for index, line in enumerate(title):
        if index:
            y += title_size * 1.1
        canvas.text(x, y, line, title_size, light=True)
    y += title_size * 0.16 + gap         # past the tails of g, p and y
    canvas.rect(x, y, inner, 2, LINE)
    y += gap

    canvas.text(x - hero * 0.05, y + hero * 0.76, lines[0], hero, light=True)
    canvas.text(x, y + hero * 0.76 + 66, lines[1], 40, DIM)
    y += hero * 0.76 + 70 + gap * 0.8
    y += _draw_figures(canvas, rest, x, y, inner, 76, 34)

    if languages:
        y += gap
        canvas.rect(x, y, inner, 2, LINE)
        y += gap
        canvas.text(x, y + 30, _("language_mix"), 40)
        y += 72
        _draw_languages(canvas, languages, x, y, inner, 28, 36, 1)
    _footer(canvas, x, 1800, 34)


def _square(canvas, name, figures, languages):
    x, inner = 80, canvas.width - 160
    title, title_size = _title(name, 116, inner, 2)
    y = 88 + title_size * 0.76
    for index, line in enumerate(title):
        if index:
            y += title_size * 1.1
        canvas.text(x, y, line, title_size, light=True)
    y += 62
    canvas.rect(x, y, inner, 2, LINE)
    y += 54
    y += _draw_figures(canvas, figures, x, y, inner, 88, 32)
    if languages:
        y += 54
        canvas.rect(x, y, inner, 2, LINE)
        y += 58
        _draw_languages(canvas, languages, x, y, inner, 24, 32, 2)
    _footer(canvas, x, 1000, 28)


def _wide(canvas, name, figures, languages):
    """16:9: the name in a narrow column, the numbers in a wide one."""
    x, aside = 110, 600
    title, title_size = _title(name, 128, aside, 4)
    y = 150 + title_size * 0.76
    for index, line in enumerate(title):
        canvas.text(x, y + title_size * 1.1 * index, line, title_size,
                    light=True)
    _footer(canvas, x, 946, 32)

    left = x + aside + 90
    inner = canvas.width - x - left
    y = 150
    y += _draw_figures(canvas, figures, left, y, inner, 112, 36)
    if languages:
        y += 70
        canvas.rect(left, y, inner, 2, LINE)
        y += 74
        _draw_languages(canvas, languages, left, y, inner, 28, 38, 1)


# --------------------------------------------------------------------------- #
# Custom templates
#
# A designer can drop their own SVG into card-templates/ and Petacore fills
# it in, instead of drawing the built-in layout. See the README in that
# folder: text placeholders like {{LINES}}, bar segments with id="bar1",
# and icon slots with id="icon1".
# --------------------------------------------------------------------------- #
TEMPLATE_DIR = "card-templates"


def template_path(shape: str):
    here = os.path.dirname(os.path.abspath(__file__))
    candidate = os.path.join(here, TEMPLATE_DIR, f"{shape}.svg")
    return candidate if os.path.isfile(candidate) else None


def _placeholders(project_name: str, data: dict):
    languages = data.get("languages", [])
    values = {
        "PROJECT": project_name,
        "LINES": stats.human_count(data.get("lines", 0)),
        "CHARS": stats.human_count(data.get("characters", 0)),
        "FILES": str(data.get("files", 0)),
        "PLATFORM": data.get("platform", ""),
    }
    for index in range(1, 5):
        item = languages[index - 1] if index <= len(languages) else None
        values[f"LANG{index}"] = item["language"] if item else ""
        values[f"PCT{index}"] = f'{item["percent"]:.0f}%' if item else ""
    return values


def _fill_text(svg: str, values: dict) -> str:
    """Replace {{TOKEN}} placeholders, tolerating the way editors split a
    string across several <tspan> runs."""
    import re as _re
    for token, value in values.items():
        svg = svg.replace("{{%s}}" % token, _esc(value))
    # a placeholder broken up by markup, e.g. {{LI<tspan>NES}}
    def repair(match):
        raw = _re.sub(r"<[^>]+>", "", match.group(0))
        token = raw.strip("{} ")
        return _esc(values.get(token, ""))
    return _re.sub(r"\{\{[^{}]*?\}\}", repair, svg, flags=_re.S)


def _fill_bars(svg: str, data: dict) -> str:
    """Re-proportion elements named bar1..bar4 to the language shares,
    keeping the total width the designer chose."""
    import re as _re
    languages = data.get("languages", [])[:4]
    total_percent = sum(item["percent"] for item in languages) or 1

    bars = []
    for index in range(1, 5):
        match = _re.search(
            r'<rect[^>]*id="bar%d"[^>]*/?>' % index, svg)
        if not match:
            continue
        tag = match.group(0)
        x = _re.search(r'\bx="([-\d.]+)"', tag)
        w = _re.search(r'\bwidth="([-\d.]+)"', tag)
        if not (x and w):
            continue
        bars.append((index, tag, float(x.group(1)), float(w.group(1))))
    if not bars:
        return svg

    start = min(item[2] for item in bars)
    span = max(item[2] + item[3] for item in bars) - start

    cursor = start
    for position, (index, tag, _x, _w) in enumerate(bars):
        if index <= len(languages):
            share = languages[index - 1]["percent"] / total_percent
            width = span * share
            if index == len(languages):        # last one closes the bar
                width = start + span - cursor
        else:
            width = 0.0
        new_tag = _re.sub(r'\bx="[-\d.]+"', 'x="%.2f"' % cursor, tag)
        new_tag = _re.sub(r'\bwidth="[-\d.]+"',
                          'width="%.2f"' % max(0.0, width), new_tag)
        svg = svg.replace(tag, new_tag, 1)
        cursor += width
    return svg


def _fill_icons(svg: str, data: dict) -> str:
    """Drop the language logo into any placeholder named icon1..icon4."""
    import re as _re
    languages = data.get("languages", [])[:4]
    for index in range(1, 5):
        match = _re.search(r'<rect[^>]*id="icon%d"[^>]*/?>' % index, svg)
        if not match:
            continue
        tag = match.group(0)
        if index > len(languages):
            svg = svg.replace(tag, "", 1)
            continue
        x = _re.search(r'\bx="([-\d.]+)"', tag)
        y = _re.search(r'\by="([-\d.]+)"', tag)
        w = _re.search(r'\bwidth="([-\d.]+)"', tag)
        h = _re.search(r'\bheight="([-\d.]+)"', tag)
        if not (x and y and w):
            continue
        size = min(float(w.group(1)),
                   float(h.group(1)) if h else float(w.group(1)))
        name = languages[index - 1]["language"].lower()
        name = name.replace("+", "p").replace("#", "sharp")
        icon = _icon_path("filetype-icons", name)
        replacement = (_inline_icon(icon, float(x.group(1)),
                                    float(y.group(1)), size)
                       if icon else "")
        svg = svg.replace(tag, replacement, 1)
    return svg


def render_template(shape: str, project_name: str, data: dict):
    """Fill the designer's template, or None when there isn't one."""
    path = template_path(shape)
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            svg = f.read()
    except OSError:
        return None
    svg = _fill_text(svg, _placeholders(project_name, data))
    svg = _fill_bars(svg, data)
    svg = _fill_icons(svg, data)
    return svg


def write_svg(path: str, project_name: str, data: dict,
              shape: str = "story") -> str:
    svg = build_svg(project_name, data, shape)
    with open(path, "w", encoding="utf-8") as f:
        f.write(svg)
    return path


# --------------------------------------------------------------------------- #
# PNG output
# --------------------------------------------------------------------------- #
class PngUnavailable(Exception):
    """Raised when nothing on this system can rasterise SVG. The SVG that was
    written instead is carried as the exception's argument."""

    @property
    def svg_path(self):
        return self.args[0] if self.args else ""

def _render_with_gdkpixbuf(svg: str, path: str, width: int,
                           height: int) -> bool:
    try:
        import gi
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf, Gio
    except Exception:
        return False
    try:
        stream = Gio.MemoryInputStream.new_from_bytes(
            GLibBytes(svg.encode("utf-8")))
        pixbuf = GdkPixbuf.Pixbuf.new_from_stream_at_scale(
            stream, width, height, True, None)
        return bool(pixbuf.savev(path, "png", [], []))
    except Exception:
        return False


def GLibBytes(data):
    from gi.repository import GLib
    return GLib.Bytes.new(data)


def _render_with_rsvg(svg: str, path: str, width: int, height: int) -> bool:
    """librsvg through its GObject bindings — present on most GNOME systems
    even when the old gdk-pixbuf SVG loader is not."""
    try:
        import gi
        gi.require_version("Rsvg", "2.0")
        import cairo
        from gi.repository import Rsvg
    except Exception:
        return False
    try:
        handle = Rsvg.Handle.new_from_data(svg.encode("utf-8"))
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        context = cairo.Context(surface)
        try:                       # librsvg 2.46+
            rect = Rsvg.Rectangle()
            rect.x, rect.y = 0, 0
            rect.width, rect.height = width, height
            handle.render_document(context, rect)
        except AttributeError:     # older API
            handle.render_cairo(context)
        surface.write_to_png(path)
        return os.path.isfile(path)
    except Exception:
        return False


def _render_with_tool(svg_path: str, path: str, width: int,
                      height: int) -> bool:
    """Whichever command-line converter the system happens to have."""
    import shutil
    import subprocess

    candidates = []
    if shutil.which("rsvg-convert"):
        candidates.append(["rsvg-convert", "-w", str(width), "-h",
                           str(height), "-o", path, svg_path])
    if shutil.which("inkscape"):
        candidates.append(["inkscape", svg_path, "--export-type=png",
                           f"--export-filename={path}",
                           f"--export-width={width}"])
    if shutil.which("magick"):
        candidates.append(["magick", "-background", "none", "-density", "150",
                           svg_path, "-resize", f"{width}x{height}", path])
    elif shutil.which("convert"):
        candidates.append(["convert", "-background", "none", "-density", "150",
                           svg_path, "-resize", f"{width}x{height}", path])

    for cmd in candidates:
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=180)
            if proc.returncode == 0 and os.path.isfile(path) \
                    and os.path.getsize(path) > 0:
                return True
        except Exception:
            continue
    return False


def _render_with_cairosvg(svg: str, path: str, width: int,
                          height: int) -> bool:
    try:
        import cairosvg
        cairosvg.svg2png(bytestring=svg.encode("utf-8"), write_to=path,
                         output_width=width, output_height=height)
        return os.path.isfile(path)
    except Exception:
        return False


def write_png(path: str, project_name: str, data: dict,
              shape: str = "story") -> str:
    """Render the card straight to PNG.

    Several rasterisers are tried in turn so this works on a plain GNOME
    box, a plain KDE one, or anything in between. The SVG is kept next to
    the PNG only if nothing could rasterise it, so the user is never left
    empty-handed.
    """
    import tempfile

    # A file chooser will happily hand back a name with no extension, and a
    # PNG called "mycard" is awkward to share — so make sure it ends in .png.
    if not path.lower().endswith(".png"):
        path = path + ".png"

    width, height = SIZES.get(shape, SIZES["story"])
    svg = build_svg(project_name, data, shape)

    for renderer in (_render_with_rsvg,
                     _render_with_gdkpixbuf, _render_with_cairosvg):
        if renderer(svg, path, width, height):
            return path

    with tempfile.NamedTemporaryFile("w", suffix=".svg", delete=False,
                                     encoding="utf-8") as f:
        f.write(svg)
        svg_path = f.name
    try:
        if _render_with_tool(svg_path, path, width, height):
            return path
    finally:
        try:
            os.remove(svg_path)
        except OSError:
            pass

    # Nothing on this system can turn SVG into PNG. Keep the artwork by
    # writing the SVG, but say so plainly instead of pretending it worked.
    fallback = os.path.splitext(path)[0] + ".svg"
    with open(fallback, "w", encoding="utf-8") as f:
        f.write(svg)
    raise PngUnavailable(fallback)

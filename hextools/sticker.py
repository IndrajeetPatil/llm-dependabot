#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "matplotlib>=3.11",
#     "pillow>=12",
#     "pyfonts>=1.4",
#     "resvg-py>=0.5",
# ]
#
# [tool.uv]
# exclude-newer = "2026-12-18T00:00:00Z"
# ///
"""Render the llm-dependabot hex sticker to ``docs/images/logo.png``.

The layout reproduces what R's ``hexSticker::sticker()`` drew (ggplot2 with
showtext), so every constant below is one of its arguments or defaults:
a 43.9 x 50.8 mm canvas at 600 dpi, a hexagon of radius 1 centred on (1, 1)
in data units, and text sized in ggplot2 millimetres. The same sticker, centred
on a transparent square, becomes the app icon and the documentation favicon.
"""

import math
from io import BytesIO
from pathlib import Path

import matplotlib as mpl
import matplotlib.pyplot as plt
from matplotlib.font_manager import findfont, get_font
from matplotlib.ft2font import LoadFlags
from matplotlib.patches import PathPatch, RegularPolygon
from matplotlib.path import Path as GlyphPath
from matplotlib.textpath import text_to_path
from matplotlib.transforms import Affine2D
from PIL import Image
from pyfonts import load_font, load_google_font
from resvg_py import svg_to_bytes
lazy from matplotlib.font_manager import FontProperties

HERE = Path(__file__).parent
ROOT = HERE.parent
OUTPUT = ROOT / "docs" / "images" / "logo.png"
APP_ICON = ROOT / "app" / "icon.png"
FAVICON = ROOT / "docs" / "images" / "favicon.ico"
ALLER_URL = (
    "https://raw.githubusercontent.com/GuangchuangYu/hexSticker/"
    "579314eed7e94335ef1c2393038985bee4186527/inst/fonts/Aller/Aller_Rg.ttf"
)

DPI = 600
WIDTH, HEIGHT = 43.9 / 25.4, 50.8 / 25.4  # inches
GG_PT = 72.27 / 25.4  # ggplot2's points per millimetre
# hexSticker's 1.2 mm border, as R line widths (1/96 inch) in points.
BORDER = 1.2 * GG_PT * 72 / 96
# Axis limits extend 1.068 radii from the centre (hexSticker's theme).
MARGIN = 1.02 + 1.2 * 0.04
# A plot.margin of -0.2 lines (14.4 pt each) pushes the panel past the left
# and bottom edges of the canvas, so the sticker sits slightly off-centre.
BLEED = 0.2 * 14.4 / 72
PANEL_HEIGHT = HEIGHT + BLEED
PANEL_WIDTH = PANEL_HEIGHT * math.sqrt(3) / 2
PX_PER_UNIT = PANEL_HEIGHT * DPI / (2 * MARGIN)


def label(
    text: str,
    font: FontProperties,
    size: float,
    xy: tuple[float, float],
    angle: float = 0,
) -> GlyphPath:
    """Return unkerned glyph outlines for *text*, centred on *xy*.

    showtext renders a ggplot2 ``size`` in millimetres at 96 dpi, advances
    each glyph by its hinted (whole-pixel) width, and centres the string on its
    ink box horizontally and on the height of "M" vertically. Drawing outlines
    rather than text keeps matplotlib's own hinting and alignment out of the
    result. The path is in data units, rotated by *angle* degrees around *xy*.
    """
    em_px = size * GG_PT * 96 / 72
    ft = get_font(findfont(font))
    ft.set_size(em_px, 72)
    glyphs = [ft.load_char(ord(c), LoadFlags.NO_AUTOHINT) for c in text]
    advances = [glyph.horiAdvance // 64 for glyph in glyphs]
    ink_left = glyphs[0].horiBearingX / 64
    ink_right = sum(advances[:-1]) + (glyphs[-1].horiBearingX + glyphs[-1].width) / 64
    cap_height = ft.load_char(ord("M"), LoadFlags.NO_SCALE).bbox[3] / ft.units_per_EM
    scale = text_to_path.FONT_SCALE / em_px  # path units per pixel
    pen, outlines = 0, []
    for char, advance in zip(text, advances, strict=True):
        verts, codes = text_to_path.get_text_path(font, char)
        shift = Affine2D().translate(pen * scale, 0)
        outlines.append(shift.transform_path(GlyphPath(verts, codes)))
        pen += advance
    to_data = (
        Affine2D()
        .translate(-(ink_left + ink_right) / 2 * scale, -cap_height / 2 * em_px * scale)
        .scale(1 / scale / PX_PER_UNIT)
        .rotate_deg(angle)
        .translate(*xy)
    )
    return to_data.transform_path(GlyphPath.make_compound_path(*outlines))


def hexagon(facecolor: str, edgecolor: str, zorder: float = 1) -> RegularPolygon:
    """Return hexSticker's pointy-top hexagon of radius 1 around (1, 1)."""
    return RegularPolygon(
        (1, 1),
        6,
        radius=1,
        facecolor=facecolor,
        edgecolor=edgecolor,
        linewidth=BORDER,
        joinstyle="round",
        zorder=zorder,
    )


def main() -> None:
    """Draw the sticker and save it as a transparent PNG."""
    mpl.use("agg")
    fig = plt.figure(figsize=(WIDTH, HEIGHT), dpi=DPI)
    left = (WIDTH - BLEED - PANEL_WIDTH) / 2
    ax = fig.add_axes((
        left / WIDTH,
        -BLEED / HEIGHT,
        PANEL_WIDTH / WIDTH,
        PANEL_HEIGHT / HEIGHT,
    ))
    ax.set_xlim(1 - math.sqrt(3) / 2 * MARGIN, 1 + math.sqrt(3) / 2 * MARGIN)
    ax.set_ylim(1 - MARGIN, 1 + MARGIN)
    ax.set_axis_off()

    ax.add_patch(hexagon("white", "none"))
    # Rasterise the artwork at 2x its CSS size, as magick does at 192 dpi, and
    # fit it into a 1.3 x 0.9-unit box centred on (1, 0.83).
    png = svg_to_bytes(svg_path=str(HERE / "data.svg"), zoom=2)
    image = plt.imread(BytesIO(png))
    width = min(1.3, 0.9 * image.shape[1] / image.shape[0])
    height = width * image.shape[0] / image.shape[1]
    ax.imshow(
        image,
        extent=(1 - width / 2, 1 + width / 2, 0.83 - height / 2, 0.83 + height / 2),
        aspect="auto",
        zorder=1.5,
    )
    ax.add_patch(hexagon("none", "#14584d", zorder=2))

    title = label("llm-dependabot", load_google_font("Rubik"), 26, (1, 1.42))
    ax.add_patch(PathPatch(title, color="#201d18", linewidth=0))
    # Centre the URL on the lower-right edge, inset from the border by
    # hexSticker's default URL distance.
    edge = math.pi / 6
    inset = 0.08 * math.cos(edge)
    xy = (1 + math.sqrt(3) / 4 - inset * math.sin(edge), 0.25 + inset * math.cos(edge))
    url = label(
        "www.indrapatil.com/llm-dependabot",
        load_font(ALLER_URL),
        6,
        xy,
        angle=30,
    )
    ax.add_patch(PathPatch(url, color="#BEBEBE", linewidth=0))  # R's "grey"
    fig.savefig(OUTPUT, dpi=DPI, transparent=True)

    # The LLM Dependabot app icon (shown in System Settings > Full Disk Access)
    # and the documentation site's favicon: the same sticker, centred on a
    # transparent 1200 px square and scaled down. Bilinear resampling comes
    # closest to what magick's image_resize() did.
    with Image.open(OUTPUT) as logo:
        square = Image.new("RGBA", (1200, 1200))
        square.paste(logo, ((1200 - logo.width) // 2, (1200 - logo.height) // 2))
    square.resize((1024, 1024), Image.Resampling.BILINEAR).save(APP_ICON)
    favicon = square.resize((48, 48), Image.Resampling.BILINEAR)
    favicon.save(FAVICON, sizes=[(48, 48)], bitmap_format="bmp")


if __name__ == "__main__":
    main()

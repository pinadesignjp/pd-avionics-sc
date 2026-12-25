"""Draws the app header wordmark ("pd | avionics") into bridge/wordmark-<scale>.png.

The app window can't load a font file, so the header shows a picture of the name instead. Run this again after
changing the name, the colours or the size:  python tools/make_wordmark.py   (needs Pillow; not needed by the app)
Font: Oxanium Medium (SIL Open Font License, tools/fonts/OFL-Oxanium.txt).
"""
import os
from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "..", "bridge")
FONT = os.path.join(HERE, "fonts", "Oxanium-Medium.ttf")
BG = "#07090a"                      # the app's background (bridge/app.py BG)
PARTS = [("pd", "#63d6ff"), ("|", "#4b5a50"), ("avionics", "#e6efe8")]
SIZE = 24                           # px at 100 % Windows scaling
GAP = 0.18                          # space each side of the pipe, in em
SCALES = (100, 125, 150, 200)


def draw(scale):
    px = round(SIZE * scale / 100)
    font = ImageFont.truetype(FONT, px)
    gap = round(px * GAP)
    widths = [font.getlength(t) for t, _ in PARTS]
    w = int(sum(widths) + 2 * gap) + 2
    ascent, descent = font.getmetrics()
    img = Image.new("RGB", (w, ascent + descent), BG)
    d = ImageDraw.Draw(img)
    x = 1
    for (text, colour), tw in zip(PARTS, widths):
        d.text((x, ascent), text, font=font, fill=colour, anchor="ls")
        x += tw + (gap if text in ("pd", "|") else 0)
    box = Image.eval(img.convert("L"), lambda v: 255 if v > 12 else 0).getbbox()   # trim to the ink, keep the baseline
    img = img.crop((0, max(0, box[1] - 1), w, ascent + descent))
    path = os.path.join(OUT, f"wordmark-{scale}.png")
    img.save(path)
    print(path, img.size)


if __name__ == "__main__":
    for s in SCALES:
        draw(s)

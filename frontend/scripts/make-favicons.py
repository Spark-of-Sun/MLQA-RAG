#!/usr/bin/env python3
"""Make the browser tab and app icons from the Cyte mark, replacing the supplied Onekami icon set.

Sources: public/cyte-mark.png (made by scripts/make-cyte-mark.py, transparent background) and
images/onekami-product.png (the Cyte product tile). frontend/images keeps the original Onekami files unchanged.

Output, in frontend/public/:
  favicon.ico, favicon-16x16.png, favicon-32x32.png   the mark on a transparent square (browser tab)
  apple-touch-icon.png                                the mark on the app's paper colour (iOS fills transparency black)
  android-chrome-192x192.png, android-chrome-512x512.png   the product tile, centred on a transparent square

Run from frontend/:  python3 scripts/make-favicons.py   (needs Pillow)
"""

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "public"
MARK = OUT / "cyte-mark.png"
TILE = ROOT / "images" / "onekami-product.png"
PAPER = (251, 250, 247, 255)  # #fbfaf7, the manifest's theme and background colour


def squared(img: Image.Image, size: int, *, fill: float = 1.0, bg=(0, 0, 0, 0)) -> Image.Image:
    """`img` scaled to `fill` of a `size` square, centred, aspect ratio kept."""
    img = img.convert("RGBA")
    box = round(size * fill)
    scale = box / max(img.size)
    fitted = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    canvas = Image.new("RGBA", (size, size), bg)
    canvas.alpha_composite(fitted, ((size - fitted.width) // 2, (size - fitted.height) // 2))
    return canvas


def main() -> None:
    mark = Image.open(MARK)
    tile = Image.open(TILE)
    # Tabs: the mark fills the square; at 16 px every pixel counts.
    tab = squared(mark, 256)
    tab.save(OUT / "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)])
    for s in (16, 32):
        squared(mark, s).save(OUT / f"favicon-{s}x{s}.png", optimize=True)
    squared(mark, 180, fill=0.8, bg=PAPER).save(OUT / "apple-touch-icon.png", optimize=True)
    for s in (192, 512):
        squared(tile, s).save(OUT / f"android-chrome-{s}x{s}.png", optimize=True)
    print("wrote favicon.ico, favicon-16x16.png, favicon-32x32.png, apple-touch-icon.png, android-chrome-*.png")


if __name__ == "__main__":
    main()

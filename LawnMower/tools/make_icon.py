"""Draws Lawn Mower's icon (a flat lawn mower on a strip of grass) into assets/.

  python tools/make_icon.py
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance

ASSETS = Path(__file__).resolve().parent.parent / "assets"
S = 1024  # drawn large, then scaled down for smooth edges

GRASS, GRASS_DARK = (62, 207, 142), (36, 150, 100)
BODY, BODY_DARK = (155, 123, 255), (112, 84, 214)
WHEEL, HUB, HANDLE = (34, 37, 46), (200, 204, 214), (52, 56, 68)


def draw() -> Image.Image:
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    # handle: up and back from the deck, with a grip
    d.line([(690, 560), (905, 150)], fill=HANDLE, width=64)
    d.line([(830, 140), (975, 215)], fill=HANDLE, width=70)
    # grass blades behind the mower
    for i, x in enumerate(range(20, S, 74)):
        h = 170 + (i * 53) % 90
        col = GRASS if i % 2 else GRASS_DARK
        d.polygon([(x, 960), (x + 36, 960 - h), (x + 72, 960)], fill=col)
    # deck and engine cover
    d.rounded_rectangle([110, 520, 860, 790], radius=90, fill=BODY)
    d.rounded_rectangle([110, 700, 860, 790], radius=40, fill=BODY_DARK)
    d.rounded_rectangle([300, 400, 640, 560], radius=70, fill=BODY_DARK)
    d.rounded_rectangle([340, 430, 600, 530], radius=50, fill=BODY)
    # wheels
    for cx in (260, 720):
        d.ellipse([cx - 135, 690, cx + 135, 960], fill=WHEEL)
        d.ellipse([cx - 55, 770, cx + 55, 880], fill=HUB)
    # a strip of cut grass in front
    d.rounded_rectangle([0, 950, S, S], radius=30, fill=GRASS_DARK)
    return im


def draw_tray() -> Image.Image:
    """The tray icon is shown at 16-24 px, often on a dark taskbar: just the mower, filling the
    square, with a light rim so the dark handle and wheels don't vanish."""
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    RIM = (235, 238, 245)
    # handle (rim first, then the handle on top)
    d.line([(700, 520), (930, 90)], fill=RIM, width=150)
    d.line([(830, 80), (1000, 165)], fill=RIM, width=150)
    d.line([(700, 520), (930, 90)], fill=HANDLE, width=90)
    d.line([(830, 80), (1000, 165)], fill=HANDLE, width=95)
    # deck and engine cover
    d.rounded_rectangle([20, 430, 900, 800], radius=120, fill=RIM)
    d.rounded_rectangle([50, 460, 870, 770], radius=100, fill=BODY)
    d.rounded_rectangle([50, 650, 870, 770], radius=50, fill=BODY_DARK)
    d.rounded_rectangle([250, 300, 650, 490], radius=80, fill=RIM)
    d.rounded_rectangle([280, 330, 620, 480], radius=70, fill=BODY_DARK)
    # wheels, big enough to read at 16 px
    for cx in (230, 690):
        d.ellipse([cx - 190, 630, cx + 190, 1010], fill=RIM)
        d.ellipse([cx - 160, 660, cx + 160, 980], fill=WHEEL)
        d.ellipse([cx - 62, 758, cx + 62, 882], fill=HUB)
    return im


def main() -> None:
    ASSETS.mkdir(exist_ok=True)
    big = draw()
    big.resize((256, 256), Image.LANCZOS).save(ASSETS / "icon.png")
    sizes = [(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)]
    big.resize((256, 256), Image.LANCZOS).save(ASSETS / "lawnmower.ico", sizes=sizes)
    tray = draw_tray().resize((64, 64), Image.LANCZOS)
    tray.save(ASSETS / "tray.png")
    grey = ImageEnhance.Color(tray).enhance(0.0)
    ImageEnhance.Brightness(grey).enhance(0.75).save(ASSETS / "tray-paused.png")
    print("Wrote", ", ".join(p.name for p in sorted(ASSETS.iterdir())))


if __name__ == "__main__":
    main()

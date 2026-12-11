"""Rebuild the compass sprite from the original 38 px minimap capture."""
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "raw_apbm/assets/special_kibo_minimap.png"
OUTPUT = ROOT / "ap_map_overlay/static/assets/special_kibo_compass.png"

# Pixel-edge coordinates on the original capture. Trace the ears, three glints
# and the gold foot separately from the landscape and the chevron below it.
OUTLINE = (
    (8.1, 1.6), (9.1, .3), (10.9, .1), (12.0, 1.3), (13.1, 2.2),
    (14.5, 3.0), (15.6, 4.2), (16.4, 5.1), (18.4, 5.6), (20.1, 4.7),
    (21.0, 4.2), (22.7, 4.1), (24.0, 3.4), (25.6, 1.6), (26.6, .1),
    (28.0, .2), (28.7, 1.5), (28.4, 2.7), (29.8, 3.8), (29.7, 4.8),
    (28.1, 5.2), (27.4, 6.2), (26.4, 7.3), (26.1, 8.2), (27.5, 9.2),
    (28.3, 10.5), (27.9, 11.4), (26.9, 11.6), (25.7, 10.9), (25.2, 10.0),
    (24.8, 11.5), (23.8, 12.7), (22.8, 13.7), (21.1, 15.1), (21.0, 17.1),
    (21.4, 19.2), (21.9, 21.8), (21.5, 23.9), (21.8, 25.5), (21.8, 27.1),
    (20.8, 28.0), (20.3, 29.6), (19.4, 31.0), (17.2, 31.6), (15.4, 32.1),
    (11.4, 32.5), (9.7, 31.5), (8.2, 30.4), (7.0, 29.0), (6.5, 28.2),
    (5.0, 27.6), (3.8, 27.5), (3.1, 28.5), (2.2, 28.6), (2.0, 27.3),
    (.7, 26.5), (.5, 25.5), (1.5, 24.5), (2.0, 23.5), (2.1, 22.4),
    (3.1, 21.6), (4.2, 21.4), (4.7, 20.5), (4.6, 18.1), (4.9, 16.4),
    (5.8, 15.1), (6.7, 14.0), (7.5, 13.2), (7.7, 11.0), (7.2, 9.9),
    (7.1, 7.6), (7.3, 5.7), (7.6, 3.9),
)


def build_icon():
    source = Image.open(SOURCE).convert("RGB")
    if source.size != (38, 38):
        raise ValueError("The native capture changed; retrace its pixel-edge silhouette.")
    scale = 8
    size = (source.width * scale, source.height * scale)
    matte = Image.new("L", size)
    ImageDraw.Draw(matte).polygon([(round(x*scale), round(y*scale)) for x, y in OUTLINE], fill=255)
    colors = source.resize(size, Image.Resampling.LANCZOS)
    # Extrapolate interior colour into the subpixel contour to remove baked-in
    # olive terrain. Keep the cyan belly and gold glints intact inside the matte.
    core = matte.filter(ImageFilter.MinFilter(11))
    blurred = core.filter(ImageFilter.GaussianBlur(6))
    weight = np.maximum(np.asarray(blurred, dtype=np.float32), 1)
    inner = Image.new("RGB", size)
    inner.paste(colors, mask=core)
    rgb = np.asarray(inner.filter(ImageFilter.GaussianBlur(6))) * (255.0 / weight[:, :, None])
    edge_color = Image.fromarray(np.uint8(np.clip(rgb, 0, 255)))
    colors = Image.composite(colors, edge_color, core.filter(ImageFilter.GaussianBlur(3)))
    colors.putalpha(matte)
    sprite = ImageOps.expand(colors.crop(matte.getbbox()), 2 * scale)
    sprite.resize((round(sprite.width/2), round(sprite.height/2)), Image.Resampling.LANCZOS).save(OUTPUT)


if __name__ == "__main__":
    build_icon()

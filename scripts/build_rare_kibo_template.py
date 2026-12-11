"""Extract the egg (without its altitude chevron) from the 330 × 282 HUD capture."""
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tests/fixtures/real_minimap_rare_kibo_edge.jpg"
OUTPUT = ROOT / "ap_map_overlay/static/assets/rare_kibo_egg_template.png"
CROP = (57, 104, 86, 138)
# Pixel-edge coordinates traced around the outer shell on the original JPEG.
OUTLINE = (
    (70, 105.6), (72.6, 105.1), (75, 105.8), (78, 108), (80.3, 110.9),
    (82.4, 114.9), (83.7, 119.6), (84.5, 124.1), (84.3, 127.7),
    (83.1, 130.5), (81, 133.3), (78.5, 135.1), (75.1, 136.7),
    (70.3, 137), (66.8, 136.2), (63.7, 134.6), (61.1, 132.3),
    (59.4, 129.3), (58.5, 126), (58.5, 122), (59.3, 117.8),
    (60.8, 113.9), (63, 110.5), (65.7, 107.9), (68, 106.2),
)


def build_template() -> Image.Image:
    with Image.open(SOURCE) as source:
        if source.size != (330, 282):
            raise ValueError("The HUD capture dimensions changed; check the shell contour.")
        rgb = np.asarray(source.convert("RGB").crop(CROP))
    h, w = rgb.shape[:2]
    matte = Image.new("L", (w * 8, h * 8))
    contour = [(round((x - CROP[0]) * 8), round((y - CROP[1]) * 8)) for x, y in OUTLINE]
    ImageDraw.Draw(matte).polygon(contour, fill=255)
    alpha = np.asarray(matte.resize((w, h), Image.Resampling.LANCZOS)).copy()
    alpha[alpha < 8] = 0
    # Only the antialiased rim has baked-in terrain. Extend shell colour from
    # its nearest opaque interior without blurring the gold silhouette.
    core = cv2.erode(np.uint8(alpha >= 240), np.ones((3, 3), np.uint8)).astype(np.float32)
    weight = cv2.GaussianBlur(core, (7, 7), 1.4)
    rim = cv2.GaussianBlur(rgb * core[:, :, None], (7, 7), 1.4) / np.maximum(weight[:, :, None], 1e-6)
    colors = np.where(core[:, :, None] > 0, rgb, np.clip(rim, 0, 255).round()).astype(np.uint8)
    colors[alpha == 0] = 0
    return Image.fromarray(np.dstack((colors, alpha)))


if __name__ == "__main__":
    build_template().save(OUTPUT)

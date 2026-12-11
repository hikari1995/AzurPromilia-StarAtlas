"""Named habitat sprites shared by the D3D11 atlas and the Qt map overlay."""
from functools import lru_cache
import math

from PyQt5.QtCore import QPointF, Qt
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPainterPath, QPen, QRadialGradient

from .database import KIBO_PIXEL_DIR, RAW_APBM_DIR


@lru_cache(maxsize=180)
def _icon(url: str) -> QImage:
    if url.startswith("/static/assets/kibo_pixels/"):
        path = KIBO_PIXEL_DIR / url.rsplit("/", 1)[1]
    else:
        path = RAW_APBM_DIR / "maps/poi/icons" / url.removeprefix("/assets/icon/")
    return QImage(str(path))


@lru_cache(maxsize=768)
def habitat_sprite(url: str, name: str, radius: int, font_px: int, status: str, hovered: bool):
    """Bake the caption with the sprite, so collision placement moves them as a pair."""
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(font_px)
    font.setWeight(QFont.DemiBold)
    metrics = QFontMetrics(font)
    width = max(2 * radius, metrics.horizontalAdvance(name)) + 8
    cx, cy = width // 2, radius + 2
    feet = cy + radius
    image = QImage(width, feet + metrics.height() + 6, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setOpacity(.60 if status == "done" and not hovered else 1)
    painter.save()
    painter.translate(cx, feet - 1)
    painter.scale(1, .28)
    shadow = QRadialGradient(QPointF(0, 0), radius)
    shadow.setColorAt(0, QColor(7, 22, 25, 180))
    shadow.setColorAt(1, QColor(7, 22, 25, 0))
    painter.setBrush(shadow)
    painter.setPen(Qt.NoPen)
    painter.drawEllipse(QPointF(0, 0), radius, radius)
    painter.restore()

    sprite = _icon(url).scaled(2 * radius, 2 * radius, Qt.KeepAspectRatio, Qt.FastTransformation)
    painter.drawImage(cx - sprite.width() // 2, feet - sprite.height(), sprite)
    if status == "done":
        painter.setBrush(QColor("#68e5b5"))
        painter.setPen(QPen(QColor("#17342e"), 1))
        painter.drawEllipse(QPointF(cx + radius * .7, feet - 3), 3, 3)
    caption = QPainterPath()
    caption.addText(cx - metrics.horizontalAdvance(name) / 2, feet + 2 + metrics.ascent(), font, name)
    painter.setOpacity(1)
    painter.strokePath(caption, QPen(QColor(7, 18, 21, 235), 2.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.fillPath(caption, QColor("#c5ffe9" if hovered else "#f3faf6"))
    painter.end()
    return image, cx, cy


def place_habitat(occupied_cells, x, y, width, height, ax, ay, cell_w, cell_h, bounds):
    """Reserve a world-anchored footprint on a pan-plan rebuild. Return the screen offset."""
    left_edge, top_edge, right_edge, bottom_edge = bounds
    on_map = left_edge <= x <= right_edge and top_edge <= y <= bottom_edge

    def claim(dx, dy):
        left, top = x + dx - ax, y + dy - ay
        if on_map:
            left = max(left_edge, min(right_edge - width, left))
            top = max(top_edge, min(bottom_edge - height, top))
        cols = range(math.floor(left / cell_w), math.floor((left + width) / cell_w) + 1)
        rows = range(math.floor(top / cell_h), math.floor((top + height) / cell_h) + 1)
        if any((c, r) in occupied_cells for c in cols for r in rows):
            return None
        occupied_cells.update((c, r) for c in cols for r in rows)
        return left + ax - x, top + ay - y

    offset = claim(0, 0)
    if offset is not None:
        return offset
    for ring in range(1, 9):
        dx, dy = ring * (width // 2 + 2), ring * (height // 2 + 2)
        for ox, oy in ((dx, 0), (-dx, 0), (0, dy), (0, -dy), (dx, dy), (-dx, dy), (dx, -dy), (-dx, -dy)):
            offset = claim(ox, oy)
            if offset is not None:
                return offset
    return 0, 0

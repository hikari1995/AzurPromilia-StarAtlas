"""Named habitat sprites shared by the D3D11 atlas and the Qt map overlay."""
from functools import lru_cache
import math

from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPainterPath, QPen, QRadialGradient

from .database import COLLECT_ICON_DIR, KIBO_PIXEL_DIR, RAW_APBM_DIR


@lru_cache(maxsize=256)
def _icon(url: str) -> QImage:
    if url.startswith("/static/assets/kibo_pixels/"):
        path = KIBO_PIXEL_DIR / url.rsplit("/", 1)[1]
    elif url.startswith("/static/assets/collect_icons/"):
        path = COLLECT_ICON_DIR / url.rsplit("/", 1)[1]
    else:
        path = RAW_APBM_DIR / "maps/poi/icons" / url.removeprefix("/assets/icon/")
    return QImage(str(path))


@lru_cache(maxsize=768)
def habitat_sprite(url: str, name: str, radius: int, font_px: int, status: str, hovered: bool):
    """Bake the caption with the sprite, so collision placement moves them as a pair."""
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(font_px)
    font.setWeight(QFont.Weight.DemiBold)
    metrics = QFontMetrics(font)
    width = max(2 * radius, metrics.horizontalAdvance(name)) + 8
    cx, cy = width // 2, radius + 2
    feet = cy + radius
    image = QImage(width, feet + metrics.height() + 6, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setOpacity(.60 if status == "done" and not hovered else 1)
    painter.save()
    painter.translate(cx, feet - 1)
    painter.scale(1, .28)
    shadow = QRadialGradient(QPointF(0, 0), radius)
    shadow.setColorAt(0, QColor(7, 22, 25, 180))
    shadow.setColorAt(1, QColor(7, 22, 25, 0))
    painter.setBrush(shadow)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(QPointF(0, 0), radius, radius)
    painter.restore()

    smooth = not url.startswith("/static/assets/kibo_pixels/")
    sprite = _icon(url).scaled(
        2 * radius, 2 * radius, Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation if smooth else Qt.TransformationMode.FastTransformation,
    )
    painter.drawImage(cx - sprite.width() // 2, feet - sprite.height(), sprite)
    if status == "done":
        painter.setBrush(QColor("#68e5b5"))
        painter.setPen(QPen(QColor("#17342e"), 1))
        painter.drawEllipse(QPointF(cx + radius * .7, feet - 3), 3, 3)
    caption = QPainterPath()
    caption.addText(cx - metrics.horizontalAdvance(name) / 2, feet + 2 + metrics.ascent(), font, name)
    painter.setOpacity(1)
    painter.strokePath(caption, QPen(QColor(7, 18, 21, 235), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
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


COLLECT_ZONE_COLORS: dict[str, tuple[int, int, int]] = {
    "花卉": (244, 198, 92),
    "野果": (244, 126, 138),
    "作物": (122, 214, 136),
    "药草": (88, 218, 192),
    "矿石": (104, 196, 255),
    "石材": (182, 200, 214),
    "木材": (218, 168, 114),
    "灌木": (132, 196, 118),
}


def build_collect_zones(pois: list[dict], max_dist_m: float = 60.0) -> list[dict]:
    """Cluster collect POIs of the same item within max_dist_m (world meters) into dense zones."""
    by_name: dict[str, list[dict]] = {}
    for poi in pois:
        if poi.get("collect_file"):
            by_name.setdefault(poi["name"], []).append(poi)
    zones: list[dict] = []
    max_sq = max_dist_m * max_dist_m
    for name, items in by_name.items():
        n = len(items)
        visited = [False] * n
        for i in range(n):
            if visited[i]:
                continue
            visited[i] = True
            stack = [i]
            comp: list[dict] = []
            while stack:
                u = stack.pop()
                p = items[u]
                comp.append(p)
                ux, uz = p["wx"], p["wz"]
                for v in range(n):
                    if not visited[v]:
                        dx = ux - items[v]["wx"]
                        dz = uz - items[v]["wz"]
                        if dx * dx + dz * dz <= max_sq:
                            visited[v] = True
                            stack.append(v)
            cx = sum(p["npx"] for p in comp) / len(comp)
            cy = sum(p["npy"] for p in comp) / len(comp)
            rad_native = max((math.hypot(p["npx"] - cx, p["npy"] - cy) for p in comp), default=0.0)
            zones.append({
                "name": name,
                "cat": comp[0].get("collect_cat", "其他"),
                "icon_url": comp[0]["icon_url"],
                "count": len(comp),
                "done_count": sum(1 for p in comp if p.get("status") == "done"),
                "cx": cx,
                "cy": cy,
                "radius_native": rad_native,
                "members": comp,
            })
    return zones


@lru_cache(maxsize=512)
def collect_zone_sprite(url: str, name: str, count: int, cat: str, ring_r: int, icon_r: int, font_px: int):
    """Bake a soft ecological zone halo + authentic collect icon + '名称 ×N' pill for D3D11/Qt overlays."""
    r, g, b = COLLECT_ZONE_COLORS.get(cat, (136, 196, 120))
    ring_r = max(26, min(108, int(ring_r)))
    caption_text = f"{name} ×{count}" if count > 1 else name
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(font_px)
    font.setWeight(QFont.Weight.DemiBold)
    metrics = QFontMetrics(font)
    text_w = metrics.horizontalAdvance(caption_text)
    half_w = max(ring_r + 6, text_w // 2 + 12, icon_r + 6)
    cx = half_w
    cy = ring_r + 6
    bottom = max(cy + ring_r + 6, cy + icon_r + metrics.height() + 12)
    image = QImage(half_w * 2, bottom, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    # Soft ecological zone halo + dashed boundary
    fill_grad = QRadialGradient(QPointF(cx, cy), ring_r)
    fill_grad.setColorAt(0.0, QColor(r, g, b, 52))
    fill_grad.setColorAt(0.75, QColor(r, g, b, 34))
    fill_grad.setColorAt(1.0, QColor(r, g, b, 14))
    painter.setBrush(fill_grad)
    dash_pen = QPen(QColor(r, g, b, 190), 1.6, Qt.PenStyle.DashLine)
    dash_pen.setDashPattern([4, 3])
    painter.setPen(dash_pen)
    painter.drawEllipse(QPointF(cx, cy), ring_r, ring_r)

    # Dark medallion behind center icon for crisp contrast on any terrain
    med_r = icon_r + 3
    painter.setBrush(QColor(11, 25, 29, 212))
    painter.setPen(QPen(QColor(r, g, b, 215), 1.4))
    painter.drawEllipse(QPointF(cx, cy), med_r, med_r)

    sprite = _icon(url).scaled(
        2 * icon_r, 2 * icon_r, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
    )
    painter.drawImage(cx - sprite.width() // 2, cy - sprite.height() // 2, sprite)

    # Caption halo text below icon
    cap_y = cy + med_r + 3 + metrics.ascent()
    caption = QPainterPath()
    caption.addText(cx - text_w / 2, cap_y, font, caption_text)
    painter.strokePath(caption, QPen(QColor(7, 18, 21, 240), 2.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.fillPath(caption, QColor(243, 250, 246))
    painter.end()
    return image, cx, cy

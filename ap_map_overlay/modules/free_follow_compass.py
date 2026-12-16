"""Optional route guidance, compass placement and a short-lived rare Kibo alert."""
from __future__ import annotations

from functools import lru_cache
import math

from ..feature_modules import is_enabled


def follow_mode(db) -> str:
    mode = getattr(db, "gps_follow_mode", "strict")
    if mode in ("relaxed", "free") and is_enabled("free_follow_compass"):
        return mode
    return "strict"


def free_checkpoint(state, wx, wz, radius):
    """Prefer the first remaining station within reach, without requiring a missed one."""
    for idx in range(state.active_idx, len(state.waypoints)):
        wp = state.waypoints[idx]
        if math.hypot(wp.world_x - wx, wp.world_z - wz) <= radius:
            return idx
    return None


def reference_segments(points, px, py, scale, cx, cy, radius, clip):
    """Include completed legs and crossings where neither endpoint is in the disc."""
    segments = []
    ax = (points[0].native_px - px) * scale
    ay = (points[0].native_py - py) * scale
    prev_seg = getattr(points[0], "segment_id", 0)
    use_segments = is_enabled("route_segments")
    for i in range(1, len(points)):
        wp = points[i]
        bx, by = (wp.native_px - px) * scale, (wp.native_py - py) * scale
        cur_seg = getattr(wp, "segment_id", 0)
        if (not use_segments or cur_seg == prev_seg) and not (
                min(ax, bx) > radius or max(ax, bx) < -radius or
                min(ay, by) > radius or max(ay, by) < -radius):
            seg = clip(ax, ay, bx, by, radius)
            if seg:
                x0, y0, x1, y1 = seg
                segments.append((cx+x0, cy+y0, cx+x1, cy+y1))
        ax, ay, prev_seg = bx, by, cur_seg
    return segments


def compass_layout(db) -> tuple[float, int]:
    if not is_enabled("free_follow_compass"):
        return 1., 0
    return getattr(db, "star_compass_radius_scale", 1.), getattr(db, "star_compass_offset_y", 0)


def direction_text(angle, distance):
    directions = ("正前方", "右前方", "右侧", "右后方", "正后方", "左后方", "左侧", "左前方")
    sector = math.floor((angle + 22.5) / 45) % 8
    return f"{directions[sector]} · 约 {distance:.0f}m"


class CenterAlert:
    """Render-clock lifetime. A held detection must not restart the alert on every frame."""
    HOLD = 2.4
    FADE = .4

    def __init__(self):
        self.reset()

    def reset(self):
        self.context = None
        self.present = False
        self.text = ""
        self.fade_at = -math.inf
        self.edge_frame = None
        self.opacity = 0.
        self.state = None

    def sample(self, snap, db, now):
        if not (getattr(db, "kibo_center_alert_enabled", False) and is_enabled("free_follow_compass")
                and db.overlay_enabled and db.star_compass_enabled and db.special_kibo_radar_enabled
                and snap.mode == "overworld" and snap.window_found):
            if self.context is not None:
                self.reset()
            return None
        context = (db.profile_revision, db.compass_revision, snap.window_hwnd, snap.active_area_id)
        if context != self.context:
            self.reset()
            self.context = context
        compass = snap.star_compass
        target = compass.kibo if snap.player_known and compass.active and compass.radar_locked else None
        if (target is not None and math.isfinite(target.angle_deg) and math.isfinite(target.distance_m)
                and target.distance_m >= 0 and target.opacity > 0):
            # Different targets can be confirmed inside the 15 s sound cooldown.
            if not self.present or self.edge_frame != compass.kibo_acquired_frame:
                self.fade_at = now + self.HOLD
                self.edge_frame = compass.kibo_acquired_frame
            self.present = True
            self.text = direction_text(target.angle_deg, target.distance_m)
            self.opacity = min(1., target.opacity)
        elif self.present:
            self.present = False
            self.fade_at = min(self.fade_at, now)
        t = max(0., min(1., (self.fade_at + self.FADE - now) / self.FADE))
        alpha = self.opacity * t*t*(3 - 2*t)
        self.state = (self.text, alpha) if alpha > 0 else None
        return self.state


@lru_cache(maxsize=64)
def _alert_image(text, font_px):
    from PyQt6.QtCore import QRectF, Qt
    from PyQt6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPen
    from ..star_compass_render import _icon

    unit = font_px / 17
    w, h = round(228 * unit), round(50 * unit)
    image = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    p = QPainter(image)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    gradient = QLinearGradient(0, 0, w, 0)
    gradient.setColorAt(0, QColor(61, 45, 85, 234))
    gradient.setColorAt(.45, QColor(24, 29, 46, 226))
    gradient.setColorAt(1, QColor(28, 24, 43, 206))
    p.setBrush(gradient)
    p.setPen(QPen(QColor(255, 215, 122, 215), 1.4 * unit))
    p.drawRoundedRect(QRectF(2, 2, w-4, h-4), h/2, h/2)
    icon = _icon(round(38 * unit))
    p.drawImage(round(30 * unit - icon.width()/2), round((h-icon.height())/2), icon)
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(font_px)
    font.setWeight(QFont.Weight.DemiBold)
    p.setFont(font)
    p.setPen(QColor("#FFE59F"))
    p.drawText(QRectF(44 * unit, 0, w - 56 * unit, h), Qt.AlignmentFlag.AlignCenter, text)
    p.end()
    return image


def alert_sprite(state, w, h):
    text, opacity = state
    image = _alert_image(text, max(13, min(26, round(17 * h / 1080))))
    return image, round((w - image.width()) / 2), round(h * .14 - image.height() / 2), opacity

"""D3D11 map projection from per-window WGC or foreground Win10 DXGI frames.

The foreground big map shares a swapchain frame with its markers. A background
target keeps updating vision while the transparent overlay follows its Z-order.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import math
from pathlib import Path
import sys
import threading
import time
from typing import Any
import webbrowser

import numpy as np
import win32api
import win32con
import win32gui

from PyQt6.QtCore import QCoreApplication, QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
)

from . import diagnostics
from .d3d11_compositor import (
    current_client,
    D3D11GpuEngine,
    GWL_EXSTYLE,
    HWND_TOPMOST,
    LWA_ALPHA,
    SWP_FRAMECHANGED,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    SW_HIDE,
    WDA_EXCLUDEFROMCAPTURE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_NOREDIRECTIONBITMAP,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    WS_POPUP,
)
from .app_meta import OVERLAY_TITLE
from .database import FILTER_GROUPS, GROUP_META, MapDatabase, RAW_APBM_DIR
from .feature_modules import is_enabled
from .gps_router import GpsNavigator
from .hotkeys import ForegroundHotkeys, run_hotkey
from .kibo_render import build_collect_zones, collect_zone_sprite, habitat_sprite, place_habitat
from .modules.quiet_hud import should_hide_passive_hud
from .modules import sweep_footprint
from .modules import free_follow_compass as follow
from .raw_input_atw import WM_INPUT
from .star_compass import StarCompassState
from .star_compass_render import COMPASS_FRAME_S, _StarCompassSmoother, compass_sprites
from .vision_engine import VisionEngine, VisionSnapshot, detect_minimap_player_heading

ICONS_DIR = RAW_APBM_DIR / "maps" / "poi" / "icons"

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONDBLCLK = 0x0206
WM_KEYDOWN = 0x0100
WM_SETCURSOR = 0x0020
WM_NCHITTEST = 0x0084
WM_ERASEBKGND = 0x0014
WM_DESTROY = 0x0002
CS_DBLCLKS = 0x0008
HTTRANSPARENT = -1
HTCLIENT = 1
PM_REMOVE = 0x0001
VK_ESCAPE = 0x1B
IDC_ARROW = 32512
IDC_CROSS = 32515
IDC_HAND = 32649

WNDPROC_TYPE = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


log = logging.getLogger(__name__)


_NATIVE_GETWINVER = getattr(sys, "getwindowsversion", None)


def real_windows_build() -> int:
    return diagnostics.real_windows_build()


def is_win11_or_newer() -> bool:
    if _NATIVE_GETWINVER is not None and sys.getwindowsversion is not _NATIVE_GETWINVER:
        return int(sys.getwindowsversion().build) >= 22000
    return real_windows_build() >= 22000


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC_TYPE),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


def _hex_to_rgb_float(hex_col: str) -> tuple[float, float, float]:
    s = hex_col.lstrip("#")
    if len(s) != 6:
        return (0.90, 0.72, 0.36)
    return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)


def _append_disc_sprite(rows, sprite, x, y, cx, cy, radius, clip_x):
    """Use one atlas quad in the interior. Crop the few rim sprites to exact disc scanlines."""
    u0, v0, u1, v1, width, height = sprite
    left, top = x - width * 0.5, y - height * 0.5
    if math.hypot(abs(x - cx) + width * 0.5, abs(y - cy) + height * 0.5) <= radius:
        rows.append([left, top, width, height, u0, v0, u1, v1, 1.0, clip_x, 0.0, 0.0])
        return
    for row in range(math.ceil(top - 0.5), math.ceil(top + height - 0.5)):
        dy = row + 0.5 - cy
        if abs(dy) >= radius:
            continue
        span = math.sqrt((radius - dy) * (radius + dy))
        lo, hi = max(left, cx - span), min(left + width, cx + span)
        if hi > lo:
            v = v0 + row - top
            rows.append([lo, row, hi - lo, 1.0, u0 + lo - left, v, u0 + hi - left, v + 1,
                         1.0, clip_x, 0.0, 0.0])


class GpuSpriteBaker:
    """Thread-safe pure-QImage sprite factory feeding `GpuSpriteAtlas` (zero QPixmap GUI-thread affinity!)."""

    def __init__(self, atlas: Any) -> None:
        self.atlas = atlas
        self._raw_images: dict[str, QImage] = {}
        self._marker_anchors: dict[tuple[Any, ...], tuple[float, float, float, float, int, int, float, float]] = {}
        self._cluster_anchors: dict[tuple[str, int, int], tuple[float, float, float, float, int, int, float]] = {}
        self._label_cache: dict[tuple[str, str, int, bool], tuple[float, float, float, float, int, int]] = {}

    def clear_on_atlas_reset(self) -> None:
        if len(self.atlas.entries) == 0:
            self._marker_anchors.clear()
            self._cluster_anchors.clear()
            self._label_cache.clear()

    def _get_icon_image(self, icon_rel: str) -> QImage | None:
        if not icon_rel:
            return None
        if icon_rel not in self._raw_images:
            p = ICONS_DIR / icon_rel
            img = QImage(str(p)) if p.is_file() else QImage()
            self._raw_images[icon_rel] = img
        img = self._raw_images[icon_rel]
        return img if not img.isNull() else None

    def get_marker(
        self, icon_rel: str, group_id: str, tier: str, status: str, r_int: int, is_hov: bool
    ) -> tuple[float, float, float, float, int, int, float, float]:
        """Return (u0, v0, u1, v1, w, h, anchor_x, anchor_y)."""
        self.clear_on_atlas_reset()
        key = ("mk", icon_rel, group_id, tier, status, r_int, is_hov)
        hit = self._marker_anchors.get(key)
        if hit is not None and key in self.atlas.entries:
            return hit

        is_boss = group_id == "boss" or tier in ("boss_god", "boss_normal")
        is_chest = group_id == "chest"
        is_done = status == "done"
        is_ver_undone = status == "verified_undone"

        rf = float(r_int) * (1.26 if is_boss else 1.0)
        pin_drop = 0.0 if is_boss else max(2.8, rf * 0.30)
        margin = max(7, int(math.ceil(rf * 0.48)))
        half_w = int(math.ceil(rf + margin))
        top_h = int(math.ceil(rf + margin))
        bot_h = int(math.ceil(rf + pin_drop + margin + 2))
        w_px = half_w * 2
        h_px = top_h + bot_h

        img = QImage(w_px, h_px, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0)
        sp = QPainter(img)
        sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        sp.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        cx = float(half_w)
        cy = float(top_h)
        anchor_x = cx
        anchor_y = cy + (pin_drop * 0.45 if pin_drop > 0 else 0.0)

        if is_done and not is_hov:
            sp.setOpacity(0.36)

        grad = QRadialGradient(QPointF(cx, cy + rf * 0.25 + pin_drop * 0.35), rf * 1.28)
        grad.setColorAt(0.0, QColor(5, 10, 15, 130 if not is_done else 75))
        grad.setColorAt(0.68, QColor(5, 10, 15, 52 if not is_done else 25))
        grad.setColorAt(1.0, QColor(5, 10, 15, 0))
        sp.setPen(Qt.PenStyle.NoPen)
        sp.setBrush(QBrush(grad))
        sp.drawEllipse(QPointF(cx, cy + rf * 0.22), rf * 1.24, rf * 1.18)

        if is_ver_undone:
            sp.setBrush(Qt.BrushStyle.NoBrush)
            sp.setPen(QPen(QColor(245, 198, 98, 230), 1.8))
            sp.drawEllipse(QPointF(cx, cy), rf + 4.2, rf + 4.2)
            sp.setPen(QPen(QColor(245, 198, 98, 95), 1.0))
            sp.drawEllipse(QPointF(cx, cy), rf + 7.0, rf + 7.0)

        grp_col = QColor(GROUP_META.get(group_id, {}).get("color", "#5EC2F2"))

        if is_boss:
            bg_im = self._get_icon_image("game/mapnode_boss_sjbg.png")
            if bg_im is not None:
                sp.drawImage(QRectF(cx - rf, cy - rf, rf * 2.0, rf * 2.0), bg_im)
            else:
                sp.setBrush(QBrush(QColor(54, 24, 20, 238)))
                sp.drawEllipse(QPointF(cx, cy), rf, rf)

            port_im = self._get_icon_image(icon_rel)
            if port_im is not None and icon_rel not in ("game/mapnode_boss_02.png", "game/mapnode_godboss_02.png"):
                sp.save()
                clip_c = QPainterPath()
                clip_c.addEllipse(QPointF(cx, cy), rf * 0.88, rf * 0.88)
                sp.setClipPath(clip_c)
                pr = rf * 0.96
                sp.drawImage(QRectF(cx - pr, cy - pr, pr * 2.0, pr * 2.0), port_im)
                sp.restore()

            frame_rel = "game/mapnode_godboss_02.png" if tier == "boss_god" else "game/mapnode_boss_02.png"
            frame_im = self._get_icon_image(frame_rel)
            if frame_im is not None:
                fr = rf * 1.18
                sp.drawImage(QRectF(cx - fr, cy - fr, fr * 2.0, fr * 2.0), frame_im)
            if is_hov:
                sp.setBrush(Qt.BrushStyle.NoBrush)
                sp.setPen(QPen(QColor(255, 224, 150, 220), 1.8))
                sp.drawEllipse(QPointF(cx, cy), rf * 1.10, rf * 1.10)

        elif is_chest:
            ring_col = (
                QColor("#3CC896")
                if is_done
                else QColor("#F0C362")
                if tier == "gold"
                else QColor("#9CD2F5")
                if tier == "silver"
                else QColor(198, 212, 226, 175)
            )
            if pin_drop > 0:
                tip = QPolygonF([
                    QPointF(cx - rf * 0.30, cy + rf * 0.84),
                    QPointF(cx + rf * 0.30, cy + rf * 0.84),
                    QPointF(cx, cy + rf + pin_drop),
                ])
                sp.setPen(Qt.PenStyle.NoPen)
                sp.setBrush(QBrush(QColor(22, 30, 38, 240)))
                sp.drawPolygon(tip)

            box_im = self._get_icon_image("game/mapnode_box.png") or self._get_icon_image(icon_rel)
            if tier == "gold" and not is_done:
                sp.setBrush(Qt.BrushStyle.NoBrush)
                sp.setPen(QPen(QColor(240, 195, 98, 95), 2.8))
                sp.drawEllipse(QPointF(cx, cy), rf + 1.8, rf + 1.8)

            if box_im is not None:
                br = rf * 1.06
                sp.drawImage(QRectF(cx - br, cy - br, br * 2.0, br * 2.0), box_im)
                sp.setBrush(Qt.BrushStyle.NoBrush)
                sp.setPen(QPen(ring_col, 2.0 if tier in ("gold", "silver") else 1.35))
                sp.drawEllipse(QPointF(cx, cy), rf * 0.95, rf * 0.95)
            else:
                sp.setBrush(QBrush(QColor(18, 27, 36, 236)))
                sp.setPen(QPen(ring_col, 1.8))
                sp.drawEllipse(QPointF(cx, cy), rf, rf)

        else:
            ring_col = (
                QColor("#3CC896")
                if is_done
                else QColor("#F5C662")
                if is_ver_undone
                else grp_col
            )
            if pin_drop > 0:
                tip = QPolygonF([
                    QPointF(cx - rf * 0.32, cy + rf * 0.82),
                    QPointF(cx + rf * 0.32, cy + rf * 0.82),
                    QPointF(cx, cy + rf + pin_drop),
                ])
                sp.setPen(Qt.PenStyle.NoPen)
                sp.setBrush(QBrush(QColor(20, 29, 38, 238)))
                sp.drawPolygon(tip)

            sp.setBrush(QBrush(QColor(20, 29, 38, 236)))
            sp.setPen(QPen(QColor(10, 16, 22, 220), 1.4))
            sp.drawEllipse(QPointF(cx, cy), rf + 0.6, rf + 0.6)

            rc = QColor(ring_col)
            rc.setAlpha(235 if (is_hov or is_ver_undone) else 195)
            sp.setBrush(Qt.BrushStyle.NoBrush)
            sp.setPen(QPen(rc, 1.65 if not is_hov else 2.1))
            sp.drawEllipse(QPointF(cx, cy), rf - 0.5, rf - 0.5)

            im = self._get_icon_image(icon_rel)
            if im is not None:
                ir = rf * 0.76
                sp.drawImage(QRectF(cx - ir, cy - ir, ir * 2.0, ir * 2.0), im)
            else:
                sp.setPen(Qt.PenStyle.NoPen)
                sp.setBrush(QBrush(rc))
                sp.drawEllipse(QPointF(cx, cy), rf * 0.38, rf * 0.38)

        if is_done:
            sp.setOpacity(0.92 if is_hov else 0.82)
            br = max(4.2, rf * 0.40)
            bx, by = cx + rf * 0.62, cy + rf * 0.58
            sp.setPen(QPen(QColor(10, 18, 24, 230), 1.1))
            sp.setBrush(QBrush(QColor(46, 188, 138, 245)))
            sp.drawEllipse(QPointF(bx, by), br, br)
            chk = QPainterPath()
            chk.moveTo(bx - br * 0.45, by + br * 0.02)
            chk.lineTo(bx - br * 0.10, by + br * 0.38)
            chk.lineTo(bx + br * 0.48, by - br * 0.34)
            sp.setBrush(Qt.BrushStyle.NoBrush)
            sp.setPen(QPen(QColor(245, 255, 250, 250), max(1.3, br * 0.32), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            sp.drawPath(chk)

        sp.end()
        u0, v0, u1, v1, uw, uh = self.atlas.ensure_qimage(key, img)
        res = (u0, v0, u1, v1, uw, uh, anchor_x, anchor_y)
        self._marker_anchors[key] = res
        return res

    def get_cluster(self, group_id: str, count: int, r_int: int) -> tuple[float, float, float, float, int, int, float]:
        self.clear_on_atlas_reset()
        cap_cnt = min(count, 99)
        key = ("cl", group_id, cap_cnt, r_int)
        hit = self._cluster_anchors.get(key)
        if hit is not None and key in self.atlas.entries:
            return hit

        rf = float(r_int) * 1.12
        half = int(math.ceil(rf + 6))
        sz = half * 2
        img = QImage(sz, sz, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0)
        sp = QPainter(img)
        sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        c_center = float(half)
        grp_col = QColor(GROUP_META.get(group_id, {}).get("color", "#5EC2F2"))

        grad = QRadialGradient(QPointF(c_center, c_center + 2.0), rf * 1.22)
        grad.setColorAt(0.0, QColor(5, 10, 15, 140))
        grad.setColorAt(1.0, QColor(5, 10, 15, 0))
        sp.setPen(Qt.PenStyle.NoPen)
        sp.setBrush(QBrush(grad))
        sp.drawEllipse(QPointF(c_center, c_center + 2.0), rf * 1.2, rf * 1.2)

        sp.setBrush(QBrush(QColor(18, 26, 34, 232)))
        sp.setPen(QPen(grp_col, 1.8))
        sp.drawEllipse(QPointF(c_center, c_center), rf, rf)

        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(max(9, int(round(rf * 0.88))))
        font.setWeight(QFont.Weight.DemiBold)
        sp.setFont(font)
        sp.setPen(QColor(238, 245, 252, 245))
        sp.drawText(QRectF(0, 0, sz, sz), Qt.AlignmentFlag.AlignCenter, f"×{cap_cnt}")
        sp.end()

        u0, v0, u1, v1, uw, uh = self.atlas.ensure_qimage(key, img)
        res = (u0, v0, u1, v1, uw, uh, c_center)
        self._cluster_anchors[key] = res
        return res

    def get_label(self, text: str, style_kind: str, font_px: int, pill_card: bool = False) -> tuple[float, float, float, float, int, int]:
        self.clear_on_atlas_reset()
        key = ("lb", text, style_kind, font_px, pill_card)
        hit = self._label_cache.get(key)
        if hit is not None and key in self.atlas.entries:
            return hit

        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(font_px)
        font.setWeight(QFont.Weight.DemiBold)
        fm = QFontMetricsF(font)
        tw = math.ceil(fm.horizontalAdvance(text))
        th = math.ceil(fm.height())

        fg = (
            QColor("#6CF7D2")
            if style_kind in ("gps_active", "gps_rim")
            else QColor("#FFE29A")
            if style_kind in ("verified_undone", "gold")
            else QColor("#FFD4C8")
            if style_kind == "boss_god"
            else QColor("#F3E6D8")
            if style_kind == "boss_normal"
            else QColor(238, 244, 250, 246)
        )

        if pill_card:
            pad_x, pad_y = (6, 2) if style_kind == "gps_rim" else (8, 4)
            w_px = tw + pad_x * 2 + 4
            h_px = th + pad_y * 2 + 4
            img = QImage(w_px, h_px, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            lp = QPainter(img)
            lp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            lp.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            lp.setFont(font)
            box = QRectF(1.5, 1.5, w_px - 3.0, h_px - 3.0)
            bd_col = QColor(74, 242, 194, 155) if style_kind in ("gps_active", "gps_rim") else QColor(240, 198, 108, 130)
            lp.setPen(QPen(bd_col, 1.0))
            lp.setBrush(QBrush(QColor(10, 18, 25, 224)))
            lp.drawRoundedRect(box, 6.0, 6.0)
            lp.setPen(fg)
            lp.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
            lp.end()
        else:
            pad = 5
            w_px = tw + pad * 2
            h_px = th + pad * 2
            img = QImage(w_px, h_px, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            lp = QPainter(img)
            lp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            lp.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            lp.setFont(font)
            base_rc = QRectF(pad, pad, tw, th)

            lp.setPen(QColor(5, 10, 15, 115))
            for ox, oy in ((-1.7, 0.0), (1.7, 0.0), (0.0, -1.7), (0.0, 1.7)):
                lp.drawText(base_rc.translated(ox, oy + 0.6), Qt.AlignmentFlag.AlignCenter, text)
            lp.setPen(QColor(6, 11, 16, 228))
            for ox, oy in (
                (-1.1, 0.0), (1.1, 0.0), (0.0, -1.1), (0.0, 1.1),
                (-0.85, -0.85), (0.85, -0.85), (-0.85, 0.85), (0.85, 0.85),
            ):
                lp.drawText(base_rc.translated(ox, oy), Qt.AlignmentFlag.AlignCenter, text)
            lp.setPen(fg)
            lp.drawText(base_rc, Qt.AlignmentFlag.AlignCenter, text)
            lp.end()

        entry = self.atlas.ensure_qimage(key, img)
        self._label_cache[key] = entry
        return entry

    def bake_custom_pill(self, cache_key: Any, qimg: QImage) -> tuple[float, float, float, float, int, int]:
        self.clear_on_atlas_reset()
        return self.atlas.ensure_qimage(cache_key, qimg)

    def get_gps_crosshair(self, r_int: int) -> tuple[float, float, float, float, int, int, float]:
        """Crisp mint-cyan reticle ring locked onto the real local 165Hz OS cursor during F6 drawing."""
        self.clear_on_atlas_reset()
        key = ("gps_reticle", r_int)
        if key in self.atlas.entries:
            u0, v0, u1, v1, uw, uh = self.atlas.entries[key]
            return (u0, v0, u1, v1, uw, uh, uw * 0.5)
        rf = float(r_int)
        half = int(math.ceil(rf + 8))
        sz = half * 2
        c = float(half)
        img = QImage(sz, sz, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(8, 15, 22, 210), 3.2))
        p.drawEllipse(QPointF(c, c), rf, rf)
        p.setPen(QPen(QColor(82, 245, 198, 245), 1.7))
        p.drawEllipse(QPointF(c, c), rf, rf)
        for dx, dy in ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0)):
            p.setPen(QPen(QColor(8, 15, 22, 210), 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(c + dx * (rf - 3.5), c + dy * (rf - 3.5)), QPointF(c + dx * (rf + 4.5), c + dy * (rf + 4.5)))
            p.setPen(QPen(QColor(245, 198, 98, 240), 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(c + dx * (rf - 3.5), c + dy * (rf - 3.5)), QPointF(c + dx * (rf + 4.5), c + dy * (rf + 4.5)))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(82, 245, 198, 250)))
        p.drawEllipse(QPointF(c, c), 2.1, 2.1)
        p.end()
        u0, v0, u1, v1, uw, uh = self.atlas.ensure_qimage(key, img)
        return (u0, v0, u1, v1, uw, uh, c)

    def get_minimap_marker(self, kind: str, number: int, radius: int):
        key = (kind, number, radius)
        if key in self.atlas.entries:
            return self.atlas.entries[key]
        half = math.ceil(radius * 1.3) + 1 if kind == "lane_exit_marker" else radius + 2
        img = QImage(half * 2, half * 2, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        center = QPointF(half, half)
        if kind == "lane_exit_marker":
            halo = QRadialGradient(center, radius * 1.3)
            halo.setColorAt(0.62, QColor(255, 177, 61, 110))
            halo.setColorAt(1.0, QColor(255, 177, 61, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(halo))
            p.drawEllipse(center, halo.radius(), halo.radius())
            p.setPen(QPen(QColor(255, 209, 102, 250), max(1.2, radius * 0.18)))
            p.setBrush(QColor(55, 33, 15, 215))
            p.drawEllipse(center, radius * 0.9, radius * 0.9)
            p.setPen(QPen(QColor(245, 185, 88, 225), max(0.85, radius * 0.11)))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(center, radius * 0.55, radius * 0.55)
            tip = radius * 0.39
            diamond = QPolygonF([QPointF(half, half - tip), QPointF(half + tip, half),
                                 QPointF(half, half + tip), QPointF(half - tip, half)])
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 247, 212))
            p.drawPolygon(diamond)
        elif kind == "lane_exit_rim":
            p.setPen(QPen(QColor(61, 35, 14, 235), max(1.0, radius * 0.28)))
            p.setBrush(QColor(255, 209, 102, 250))
            p.drawEllipse(center, radius * 0.85, radius * 0.85)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 247, 212))
            p.drawEllipse(center, radius * 0.35, radius * 0.35)
        else:
            ghost = kind == "minimap_ghost"
            p.setPen(QPen(QColor(178, 221, 214, 134) if ghost else QColor(139, 216, 250, 212),
                          max(0.85, radius * 0.15)))
            p.setBrush(QColor(35, 66, 69, 61) if ghost else QColor(21, 62, 83, 143))
            p.drawEllipse(center, radius, radius)
            font = QFont("Microsoft YaHei UI")
            font.setWeight(QFont.Weight.DemiBold)
            digits = str(number)
            font.setPixelSize(max(6, round(min(1.24, 2.65 / len(digits)) * radius)))
            p.setFont(font)
            p.setPen(QColor(215, 239, 233, 183) if ghost else QColor(220, 246, 255, 231))
            p.drawText(QRectF(img.rect()), Qt.AlignmentFlag.AlignCenter, digits)
        p.end()
        return self.atlas.ensure_qimage(key, img)

    def get_gps_waypoint_badge(
        self, index_1based: int, state: str, r_int: int
    ) -> tuple[float, float, float, float, int, int, float]:
        """Bake numbered GPS checkpoint medallion ('active' | 'pending' | 'done' | 'minimap_target')."""
        self.clear_on_atlas_reset()
        cap_idx = max(1, min(99, int(index_1based)))
        key = ("gps_wp", cap_idx, state, r_int)
        if key in self.atlas.entries:
            u0, v0, u1, v1, uw, uh = self.atlas.entries[key]
            return (u0, v0, u1, v1, uw, uh, uw * 0.5)

        rf = float(r_int)
        pad = max(6, int(math.ceil(rf * 0.62)))
        half = int(math.ceil(rf + pad))
        sz = half * 2
        c = float(half)

        img = QImage(sz, sz, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        if state == "done":
            p.setOpacity(0.55)
            p.setPen(QPen(QColor(60, 200, 150, 180), 1.4))
            p.setBrush(QBrush(QColor(12, 22, 28, 210)))
            p.drawEllipse(QPointF(c, c), rf * 0.78, rf * 0.78)
            chk = QPainterPath()
            chk.moveTo(c - rf * 0.34, c + rf * 0.02)
            chk.lineTo(c - rf * 0.08, c + rf * 0.28)
            chk.lineTo(c + rf * 0.36, c - rf * 0.26)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(108, 247, 210, 240), max(1.4, rf * 0.22), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(chk)
        elif state == "minimap_target":
            # Crisp radar bullseye ring inside top-left Overworld minimap
            grad = QRadialGradient(QPointF(c, c), rf * 1.45)
            grad.setColorAt(0.0, QColor(74, 242, 194, 95))
            grad.setColorAt(1.0, QColor(74, 242, 194, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(grad))
            p.drawEllipse(QPointF(c, c), rf * 1.45, rf * 1.45)

            p.setBrush(QBrush(QColor(10, 20, 26, 228)))
            p.setPen(QPen(QColor(82, 245, 198, 250), 2.0))
            p.drawEllipse(QPointF(c, c), rf, rf)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(245, 198, 98, 215), 1.15))
            p.drawEllipse(QPointF(c, c), rf + 2.6, rf + 2.6)

            font = QFont("Microsoft YaHei UI")
            font.setPixelSize(max(8, int(round(rf * 1.05))))
            font.setWeight(QFont.Weight.Bold)
            p.setFont(font)
            p.setPen(QColor(245, 255, 252, 252))
            p.drawText(QRectF(0, 0, sz, sz), Qt.AlignmentFlag.AlignCenter, str(cap_idx))
        else:
            is_act = state == "active"
            grad = QRadialGradient(QPointF(c, c + 1.5), rf * 1.42)
            grad.setColorAt(0.0, QColor(60, 224, 176, 115) if is_act else QColor(5, 10, 15, 135))
            grad.setColorAt(1.0, QColor(5, 10, 15, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(grad))
            p.drawEllipse(QPointF(c, c + 1.5), rf * 1.42, rf * 1.42)

            if is_act:
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(245, 198, 98, 225), 1.7))
                p.drawEllipse(QPointF(c, c), rf + 3.4, rf + 3.4)

            p.setBrush(QBrush(QColor(12, 26, 32, 242) if is_act else QColor(14, 23, 31, 232)))
            p.setPen(QPen(QColor(82, 245, 198, 250) if is_act else QColor(94, 194, 242, 210), 2.1 if is_act else 1.6))
            p.drawEllipse(QPointF(c, c), rf, rf)

            font = QFont("Microsoft YaHei UI")
            font.setPixelSize(max(9, int(round(rf * 1.04))))
            font.setWeight(QFont.Weight.Bold)
            p.setFont(font)
            p.setPen(QColor(246, 255, 252, 252) if is_act else QColor(220, 238, 248, 242))
            p.drawText(QRectF(0, 0, sz, sz), Qt.AlignmentFlag.AlignCenter, str(cap_idx))

        p.end()
        u0, v0, u1, v1, uw, uh = self.atlas.ensure_qimage(key, img)
        return (u0, v0, u1, v1, uw, uh, c)


class D3D11FrameLockedOverlay:
    """Dedicated 165Hz RTX 3080 Direct3D 11 + DirectComposition Single-SwapChain Frame-Locked Overlay."""

    def __init__(
        self,
        db: MapDatabase,
        engine: VisionEngine,
        web_port: int = 18765,
        gps: GpsNavigator | None = None,
        *,
        allow_capture: bool = False,
    ) -> None:
        self.db = db
        self.engine = engine
        self._compass_smoother = _StarCompassSmoother()
        self._center_alert = follow.CenterAlert()
        self._overworld_base = None
        self.gps = gps if gps is not None else engine.gps
        self.web_port = web_port
        self.allow_capture = bool(allow_capture)
        self._win11 = is_win11_or_newer()
        self._window_capture = self._win11 or self.allow_capture
        self.interactive = False
        self.gps_draw_mode = False
        self._want_interactive: bool | None = None
        self._want_gps_draw: bool | None = None
        self._interactive_lock = threading.Lock()
        self._hotkey_last_mono: dict[str, float] = {}
        self._custom_keys = ForegroundHotkeys()
        self._poll_key_down: dict[int, bool] = {0x75: False, 0x77: False, 0x78: False}

        self._running = False
        self._ready_evt = threading.Event()
        self.init_error: str | None = None
        self.gpu_adapter_name: str = ""
        self.gpu_vram_mb: int = 0
        self.gpu_present_ms: float = 0.0
        self.gpu_fps_ema: float = 0.0
        self._last_present_mono = 0.
        self.wgc_info: dict[str, Any] = {"available": False, "borderless": False, "target_hwnd": 0, "last_hr": 0}

        self._hwnd: int = 0
        self._last_target_hwnd: int = 0
        self._wda_excluded: bool = False
        self._wda_runtime_switches: int = 0
        self._visible: bool = False
        self._cur_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._last_present_inst: int = 0
        self._last_present_blit: bool = False
        self._last_swp_err: int = 0
        self._mouse_xy: tuple[float, float] = (-100.0, -100.0)
        self._hovered_poi: dict[str, Any] | None = None
        self._rendered_pois: list[tuple[float, float, float, dict[str, Any]]] = []
        self._gps_waypoint_hitboxes: list[tuple[float, float, float, int]] = []
        self._toolbar_hitboxes: list[tuple[tuple[float, float, float, float], str, str]] = []
        self._route_np_cache: dict[int, list[tuple[tuple[float, float, float], np.ndarray]]] = {}
        self._pan_plan_cache: tuple[Any, float, float, float, float, list[Any], list[Any]] | None = None
        self._prev_build_scale: float = 0.0
        self._zoom_labels_latched: bool = False
        self._ui_dirty: bool = True

        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        try:
            self._dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
            self._dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
            self._dwm.DwmGetWindowAttribute.restype = ctypes.c_long
        except OSError:
            self._dwm = None
        self._u32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        self._u32.SetWindowPos.restype = wintypes.BOOL
        self._u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self._u32.ShowWindow.restype = wintypes.BOOL
        self._u32.SetLayeredWindowAttributes.argtypes = [
            wintypes.HWND, wintypes.COLORREF, ctypes.c_ubyte, wintypes.DWORD,
        ]
        self._u32.SetLayeredWindowAttributes.restype = wintypes.BOOL
        self._u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        self._u32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        self._u32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
        self._u32.LoadCursorW.restype = wintypes.HANDLE
        self._u32.SetCursor.argtypes = [wintypes.HANDLE]
        self._u32.SetCursor.restype = wintypes.HANDLE
        self._u32.ClipCursor.argtypes = [ctypes.c_void_p]
        self._u32.ClipCursor.restype = wintypes.BOOL
        self._u32.GetForegroundWindow.argtypes = []
        self._u32.GetForegroundWindow.restype = wintypes.HWND
        self._u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self._u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self._u32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        self._u32.AttachThreadInput.restype = wintypes.BOOL
        self._u32.BringWindowToTop.argtypes = [wintypes.HWND]
        self._u32.BringWindowToTop.restype = wintypes.BOOL
        self._u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self._u32.SetForegroundWindow.restype = wintypes.BOOL
        self._u32.SetFocus.argtypes = [wintypes.HWND]
        self._u32.SetFocus.restype = wintypes.HWND
        self._u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self._u32.GetAsyncKeyState.restype = ctypes.c_short
        self._u32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        self._u32.RegisterHotKey.restype = wintypes.BOOL
        self._u32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        self._u32.UnregisterHotKey.restype = wintypes.BOOL
        self._k32.GetCurrentThreadId.argtypes = []
        self._k32.GetCurrentThreadId.restype = wintypes.DWORD

        self._cur_arrow = self._u32.LoadCursorW(None, wintypes.LPCWSTR(IDC_ARROW))
        self._cur_cross = self._u32.LoadCursorW(None, wintypes.LPCWSTR(IDC_CROSS))
        self._cur_hand = self._u32.LoadCursorW(None, wintypes.LPCWSTR(IDC_HAND))
        self._wndproc_ref = WNDPROC_TYPE(self._wnd_proc)
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if self._running:
            return True
        self._running = True
        self._ready_evt.clear()
        self._thread = threading.Thread(target=self._gpu_thread_main, name="APD3D11FrameLockedThread", daemon=True)
        self._thread.start()
        if not self._ready_evt.wait(timeout=6.0):
            self._running = False
            self.init_error = "显卡初始化超时"
            log.error("D3D11 初始化超时")
        if self.init_error is None and QCoreApplication.instance() is not None:
            # run_overlay.register_hotkeys installs a second, legacy Ctrl+Alt+Z
            # on this Qt thread after start() returns. Only ForegroundHotkeys
            # should own that chord. Release the legacy registration on its thread.
            QTimer.singleShot(0, lambda: self._u32.UnregisterHotKey(None, 0xA103))
        return self.init_error is None

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.5)

    def request_set_interactive(self, desired: bool | None = None, *, source: str = "api") -> bool:
        now = time.perf_counter()
        with self._interactive_lock:
            if desired is None and (now - self._hotkey_last_mono.get("interactive", 0.0)) < 0.26:
                return self.interactive
            current = self.interactive if self._want_interactive is None else self._want_interactive
            target = (not current) if desired is None else bool(desired)
            target = target and self.db.overlay_enabled and self.db.overlay_bigmap_enabled
            if desired is None:
                self._hotkey_last_mono["interactive"] = now
            self._want_interactive = target
            self._ui_dirty = True
            log.info("切换交互筛选模式 source=%s -> %s", source, target)
            return target

    def request_set_gps_draw(self, desired: bool | None = None, *, source: str = "api") -> bool:
        now = time.perf_counter()
        with self._interactive_lock:
            if desired is None and (now - self._hotkey_last_mono.get("gps_draw", 0.0)) < 0.26:
                return self.gps_draw_mode
            current = self.gps_draw_mode if self._want_gps_draw is None else self._want_gps_draw
            target = (not current) if desired is None else bool(desired)
            target = target and self.db.overlay_enabled and self.db.overlay_bigmap_enabled
            if desired is None:
                self._hotkey_last_mono["gps_draw"] = now
            self._want_gps_draw = target
            self._ui_dirty = True
            log.info("切换 GPS 画线模式 source=%s -> %s", source, target)
            return target

    def _poll_foreground_hotkeys(self) -> None:
        """Hardware-level fallback edge detection for F6 / F8 / F9 when target game or overlay is active.
        Works even if another app stole RegisterHotKey or a game hook swallowed WM_HOTKEY;
        260ms debounce in request_set_* guarantees zero double-toggle alongside WM_HOTKEY.
        """
        self._custom_keys.dispatch(self.db, self.engine, self.gps, self._u32.GetAsyncKeyState,
                                   self._u32, self._hwnd)
        for vk, action in ((0x75, "gps_draw"), (0x77, "interactive"), (0x78, "web")):
            down = (int(self._u32.GetAsyncKeyState(vk)) & 0x8000) != 0
            was_down = self._poll_key_down.get(vk, False)
            self._poll_key_down[vk] = down
            if down and not was_down:
                if action == "gps_draw":
                    self.request_set_gps_draw(None, source="async_poll:F6")
                elif action == "interactive":
                    self.request_set_interactive(None, source="async_poll:F8")
                elif action == "web":
                    now = time.perf_counter()
                    if (now - self._hotkey_last_mono.get("web", 0.0)) >= 0.45:
                        self._hotkey_last_mono["web"] = now
                        self.open_companion_web()

    def undo_last_auto(self, *, from_hotkey: bool = True) -> None:
        # A message queued by the old Qt registration can outlive focus or a rebind.
        if from_hotkey and (
            not self.db.overlay_enabled or self.db.hotkey_undo_mark != "Ctrl+Alt+Z"
            or self.engine.capture.last_hwnd != self._last_target_hwnd
            or not self.engine.capture.binding_current()
            or not current_client(self._last_target_hwnd, self._cur_rect, self._hwnd)
        ):
            return
        try:
            run_hotkey("hotkey_undo_mark", self.db, self.engine, self.gps)
        except OSError:
            self.engine.push_toast("撤销失败", "无法保存进度", kind="info")
        self._ui_dirty = True

    def open_companion_web(self) -> None:
        webbrowser.open(f"http://127.0.0.1:{self.web_port}/")

    # -------------------------------------------------------------------------
    # Native Win32 Window & Input Handling (Click-Through vs F8 Interactive)
    # -------------------------------------------------------------------------
    def _wnd_proc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == win32con.WM_HOTKEY:
            binding = self._custom_keys.native.get(wparam)
            if (binding and self.db.overlay_enabled and self._custom_keys.names == self.db.hotkey_bindings()
                    and binding[1:] == (lparam & 0xFFFF, (lparam >> 16) & 0xFFFF)
                    and self.engine.capture.last_hwnd == self._last_target_hwnd
                    and self.engine.capture.binding_current()
                    and current_client(self._last_target_hwnd, self._cur_rect, self._hwnd)):
                self._custom_keys.trigger(binding[0], self.db, self.engine, self.gps)
                self._ui_dirty = True
            return 0
        if msg == WM_INPUT:
            self.engine.atw.handle_wm_input(int(lparam))
            self._u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            self._u32.DefWindowProcW.restype = ctypes.c_ssize_t
            return int(self._u32.DefWindowProcW(hwnd, msg, wparam, lparam))
        if msg == WM_ERASEBKGND:
            return 1
        any_input = self.interactive or self.gps_draw_mode
        if any_input and self._u32.GetForegroundWindow() not in (self._hwnd, self._last_target_hwnd):
            any_input = False
        if msg == WM_NCHITTEST:
            if not any_input:
                return HTTRANSPARENT
            return HTCLIENT
        if msg == WM_SETCURSOR and any_input and (lparam & 0xFFFF) == HTCLIENT:
            if self._hovered_poi is not None:
                self._u32.SetCursor(self._cur_hand)
            elif self.gps_draw_mode:
                self._u32.SetCursor(self._cur_cross)
            else:
                self._u32.SetCursor(self._cur_arrow)
            return 1
        if msg == WM_KEYDOWN and any_input:
            vk = int(wparam) & 0xFF
            if any(self._u32.GetAsyncKeyState(m) & 0x8000 for m in (0x10, 0x11, 0x12)):
                return 0
            if vk in (VK_ESCAPE, ord("M")):
                self.request_set_interactive(False)
                self.request_set_gps_draw(False)
                return 0
            if vk == ord("R"):
                self._trigger_gps_restart()
                return 0
            if vk == ord("N"):
                self._trigger_gps_new_route()
                return 0
            if vk == 0x09:  # VK_TAB cycles independent saved GPS routes
                self._trigger_gps_switch_route()
                return 0
        if msg == WM_MOUSEMOVE and any_input:
            mx = float(ctypes.c_short(lparam & 0xFFFF).value)
            my = float(ctypes.c_short((lparam >> 16) & 0xFFFF).value)
            if self._mouse_xy != (mx, my):
                self._mouse_xy = (mx, my)
                if self.gps_draw_mode:
                    self._ui_dirty = True
            if self._update_hover(mx, my):
                self._ui_dirty = True
            return 0
        if msg in (WM_LBUTTONDOWN, WM_LBUTTONDBLCLK) and any_input:
            mx = float(ctypes.c_short(lparam & 0xFFFF).value)
            my = float(ctypes.c_short((lparam >> 16) & 0xFFFF).value)
            self._handle_left_click(mx, my)
            return 0
        if msg in (WM_RBUTTONDOWN, WM_RBUTTONDBLCLK) and any_input and self.gps_draw_mode:
            self._handle_right_click()
            return 0
        self._u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self._u32.DefWindowProcW.restype = ctypes.c_ssize_t
        return int(self._u32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _create_dcomp_hwnd(self) -> int:
        self._k32.GetModuleHandleW.restype = wintypes.HMODULE
        self._k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        hinst = self._k32.GetModuleHandleW(None)
        cls_name = f"APD3D11GpuOverlay_{id(self)}"

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = CS_DBLCLKS
        wc.lpfnWndProc = self._wndproc_ref
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = hinst
        wc.hIcon = None
        wc.hCursor = self._u32.LoadCursorW(None, wintypes.LPCWSTR(32512))
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = cls_name
        wc.hIconSm = None

        self._u32.RegisterClassExW(ctypes.byref(wc))

        ex_style = (
            WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
            | WS_EX_NOREDIRECTIONBITMAP
            | WS_EX_LAYERED
            | WS_EX_TRANSPARENT
        )
        self._u32.CreateWindowExW.restype = wintypes.HWND
        self._u32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        hwnd = self._u32.CreateWindowExW(
            ex_style, cls_name, OVERLAY_TITLE, WS_POPUP,
            0, 0, 1920, 1080, None, None, hinst, None
        )
        if not hwnd:
            raise RuntimeError(f"CreateWindowExW failed: err={ctypes.get_last_error()}")

        # A separate HWND is already excluded from window capture. On Win10
        # desktop duplication needs the affinity set once before it starts.
        self._u32.SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, 255, LWA_ALPHA)
        self._wda_excluded = not self._window_capture and bool(
            self._u32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE)
        )
        self.engine.atw.register_hwnd(int(hwnd))
        return int(hwnd)

    def _force_focus_window(self, hwnd_to_focus: int) -> None:
        if not hwnd_to_focus or not win32gui.IsWindow(hwnd_to_focus):
            return
        try:
            fg = int(self._u32.GetForegroundWindow() or 0)
            if fg == hwnd_to_focus or fg not in (self._last_target_hwnd, self._hwnd) or not fg:
                return
            self._u32.ClipCursor(None)
            fg_tid = int(self._u32.GetWindowThreadProcessId(wintypes.HWND(fg), None)) if fg else 0
            my_tid = int(self._k32.GetCurrentThreadId())
            attached = False
            if fg_tid and fg_tid != my_tid:
                attached = bool(self._u32.AttachThreadInput(fg_tid, my_tid, 1))
            try:
                self._u32.BringWindowToTop(wintypes.HWND(hwnd_to_focus))
                self._u32.SetForegroundWindow(wintypes.HWND(hwnd_to_focus))
                if hwnd_to_focus == self._hwnd:
                    self._u32.SetFocus(wintypes.HWND(hwnd_to_focus))
            finally:
                if attached:
                    self._u32.AttachThreadInput(fg_tid, my_tid, 0)
        except Exception:
            pass

    def _apply_win32_passthrough(self, passthrough: bool, return_focus_hwnd: int = 0) -> None:
        if not self._hwnd:
            return
        self._u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        self._u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        self._u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        self._u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]

        was_overlay_fg = int(self._u32.GetForegroundWindow() or 0) == self._hwnd
        ex = int(self._u32.GetWindowLongPtrW(wintypes.HWND(self._hwnd), GWL_EXSTYLE))
        ex |= (WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOREDIRECTIONBITMAP)
        if passthrough:
            ex |= (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)
            self._u32.SetWindowLongPtrW(wintypes.HWND(self._hwnd), GWL_EXSTYLE, ex)
            self._u32.SetWindowPos(
                wintypes.HWND(self._hwnd), None, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED | win32con.SWP_NOZORDER
            )
            if was_overlay_fg and return_focus_hwnd:
                self._force_focus_window(return_focus_hwnd)
        else:
            # Remove BOTH WS_EX_TRANSPARENT and WS_EX_NOACTIVATE, then take foreground focus so the game
            # immediately releases SDL2 Relative Mouse Capture (unlocks center-pinned cursor & blocks WM_INPUT click-through!)
            ex &= ~(WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)
            self._u32.SetWindowLongPtrW(wintypes.HWND(self._hwnd), GWL_EXSTYLE, ex)
            self._u32.SetWindowPos(
                wintypes.HWND(self._hwnd), None, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED | win32con.SWP_NOZORDER
            )
            self._force_focus_window(self._hwnd)
            self._u32.ClipCursor(None)
            pt_c = wintypes.POINT()
            if self._u32.GetCursorPos(ctypes.byref(pt_c)):
                self._mouse_xy = (float(pt_c.x - self._cur_rect[0]), float(pt_c.y - self._cur_rect[1]))

    def _pump_messages(self) -> None:
        msg = wintypes.MSG()
        while self._u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            self._u32.TranslateMessage(ctypes.byref(msg))
            self._u32.DispatchMessageW(ctypes.byref(msg))

    def _update_hover(self, mx: float, my: float) -> bool:
        old_id = self._hovered_poi["id"] if self._hovered_poi is not None else None
        best = None
        best_d = 999.0
        for sx, sy, r, poi in reversed(self._rendered_pois):
            d = math.hypot(sx - mx, sy - my)
            if d <= r + 4.5 and d < best_d:
                best = poi
                best_d = d
        self._hovered_poi = best
        new_id = best["id"] if best is not None else None
        return old_id != new_id

    def _trigger_gps_restart(self) -> None:
        if self.gps is not None and self.gps.restart_route():
            gs = self.gps.get_snapshot()
            self.engine.push_toast(
                f"已从 #1 起点重启 · {gs.route_name}",
                f"共 {len(gs.waypoints)} 站领航线已重新激活",
                kind="gps_step",
            )
            self._ui_dirty = True

    def _trigger_gps_new_route(self) -> None:
        if self.gps is not None:
            gs = self.gps.start_new_route()
            self.engine.push_toast(
                f"已新开独立路线 · {gs.route_name}",
                "旧路线已独立保留（点路线按钮或按 Tab 随时切回）",
                kind="gps_step",
            )
            self._ui_dirty = True

    def _trigger_gps_switch_route(self) -> None:
        if self.gps is not None and self.gps.switch_route(1):
            gs = self.gps.get_snapshot()
            st_txt = "已跑完·点重跑再出发" if gs.completed else f"第 {gs.active_idx + 1}/{len(gs.waypoints)} 站"
            self.engine.push_toast(
                f"已切换至 · {gs.route_name}",
                f"共 {len(gs.waypoints)} 站（{st_txt}）",
                kind="gps_step",
            )
            self._ui_dirty = True

    def _handle_left_click(self, mx: float, my: float) -> None:
        for (rx, ry, rw, rh), kind, payload in self._toolbar_hitboxes:
            if rx <= mx <= rx + rw and ry <= my <= ry + rh:
                if kind == "group":
                    groups = set(self.db.active_groups)
                    if payload in groups:
                        groups.remove(payload)
                    else:
                        groups.add(payload)
                    self.db.update_filters(active_groups=sorted(groups))
                elif kind == "routes":
                    self.db.update_filters(show_routes=not self.db.show_routes)
                elif kind == "hide_done":
                    self.db.update_filters(hide_done=not self.db.hide_done)
                elif kind == "undo":
                    self.undo_last_auto(from_hotkey=False)
                elif kind == "gps_draw":
                    self.request_set_gps_draw(None)
                elif kind == "gps_restart":
                    self._trigger_gps_restart()
                elif kind == "gps_new":
                    self._trigger_gps_new_route()
                elif kind == "gps_switch":
                    self._trigger_gps_switch_route()
                elif kind == "gps_undo":
                    if self.gps is not None:
                        self.gps.pop_last_waypoint()
                elif kind == "gps_clear":
                    if self.gps is not None:
                        self.gps.delete_current_route()
                elif kind == "web":
                    self.open_companion_web()
                elif kind == "passthrough":
                    self.request_set_interactive(False)
                    self.request_set_gps_draw(False)
                self._ui_dirty = True
                return

        # Direct click on any existing GPS numbered badge (#1, #2, ...) jumps / restarts directly from that checkpoint!
        if self.gps is not None and self._gps_waypoint_hitboxes:
            for wx_s, wy_s, wr_s, wp_idx in reversed(self._gps_waypoint_hitboxes):
                if math.hypot(wx_s - mx, wy_s - my) <= wr_s:
                    if wp_idx == 0:
                        self._trigger_gps_restart()
                    elif self.gps.set_active_index(wp_idx):
                        gs = self.gps.get_snapshot()
                        wp_lbl = gs.waypoints[wp_idx].label or f"检查点 {wp_idx + 1}"
                        self.engine.push_toast(
                            f"已跳转领航至 #{wp_idx + 1}",
                            f"{gs.route_name} · {wp_lbl}",
                            kind="gps_step",
                        )
                        self._ui_dirty = True
                    return

        if self.gps_draw_mode and self.gps is not None:
            snap = self.engine.get_snapshot()
            if snap.mode == "big_map" and snap.big_map_view is not None:
                bv = snap.big_map_view
                previous = self.gps.get_snapshot()
                if (previous.segment_break_pending and previous.area_id != bv.area_id and is_enabled("route_segments")):
                    self.engine.push_toast("请返回当前路线所在地图", "在同一地图中添加传送分段", kind="gps_step")
                    return
                npx, npy = bv.viewport_to_native(mx, my)
                self._update_hover(mx, my)
                hit = self._hovered_poi
                habitat = self.db.poi_by_id.get(hit["id"]) if hit and hit.get("display_species") else None
                if habitat and habitat.area_id == bv.area_id and not self.db.is_done(habitat.id):
                    # A decluttered sprite can sit beyond the snap radius of its real coordinate.
                    self.gps.add_waypoint_world(bv.area_id, habitat.world_x, habitat.world_z,
                                                label=habitat.name, poi_id=habitat.id, fork_if_completed=True)
                else:
                    self.gps.add_waypoint_native(bv.area_id, npx, npy, snap_poi_radius_px=28.0 * bv.scale,
                                                 visible_only=True, fork_if_completed=True)
                if previous.completed and self.gps.get_snapshot().route_id != previous.route_id:
                    gs_new = self.gps.get_snapshot()
                    self.engine.push_toast(
                        f"已开启独立新线 · {gs_new.route_name}",
                        "上一条完赛路线已独立保存（点路线胶囊或按 Tab 可切回）",
                        kind="gps_step",
                    )
                self._ui_dirty = True
                return

        if self.interactive:
            self._update_hover(mx, my)
            if self._hovered_poi is not None:
                self.db.toggle_done(self._hovered_poi["id"])
                self._ui_dirty = True

    def _handle_right_click(self) -> None:
        if self.gps_draw_mode and self.gps is not None:
            removed = self.gps.pop_last_waypoint()
            if removed is not None:
                self._ui_dirty = True

    # -------------------------------------------------------------------------
    # GPU Instance Matrix Construction (Routes + Arrows + Markers + UI Pills)
    # -------------------------------------------------------------------------
    @staticmethod
    def _is_under_corner_hud_chrome(sx: float, sy: float, w: float, h: float) -> bool:
        if sx < w * 0.145 and sy < h * 0.088:
            return True
        if sx > w * 0.855 and sy < h * 0.088:
            return True
        if sx < w * 0.155 and sy > h * 0.905:
            return True
        if sx > w * 0.805 and sy > h * 0.905:
            return True
        return False

    def build_gpu_instances(
        self, baker: GpuSpriteBaker, snap: VisionSnapshot, w: float, h: float, *, use_atw: bool = False,
        _base_only: bool = False,
    ) -> np.ndarray | None:
        ui_scale = max(0.80, min(1.55, h / 1080.0))
        rows: list[list[float]] = []
        self._rendered_pois.clear()
        self._gps_waypoint_hitboxes.clear()
        self._toolbar_hitboxes.clear()
        if not self.db.overlay_enabled or (snap.mode == "big_map" and not self.db.overlay_bigmap_enabled):
            return None

        if snap.mode == "big_map" and snap.big_map_view is not None:
            view = snap.big_map_view
            aid = view.area_id
            if use_atw:
                live_left, live_top, scale = self.engine.atw.reproject_for_vsync(
                    snap, time.perf_counter(), interactive=(self.interactive or self.gps_draw_mode)
                )
            else:
                live_left = view.left
                live_top = view.top
                scale = view.scale
            inv_scale = 1.0 / max(0.05, scale)
            right_limit = (w * 0.705) if view.right_panel_occluded else (w + 64.0)

            pad_scr = 48.0 * ui_scale
            min_nx = live_left - pad_scr * scale
            max_nx = live_left + (w + pad_scr) * scale
            min_ny = live_top - pad_scr * scale
            max_ny = live_top + (h + pad_scr) * scale

            fog, discoveries = sweep_footprint.map_layer(
                self.db, aid, live_left, live_top, inv_scale, right_limit, h, ui_scale)
            if fog:
                image, x, y, width, height = fog
                uv = baker.atlas.ensure_dynamic_qimage(("sweep_footprint",), image)
                rows.append([x, y, width, height, *uv[:4], 1., right_limit, 0., 0.])

            # 1. SDF Dual-Stroke Anti-Aliased Routes + Equidistant Arrowheads
            if self.db.show_routes and self.db.routes_by_area.get(aid):
                np_strokes = self._route_np_cache.get(aid)
                if np_strokes is None:
                    np_strokes = []
                    for rt in self.db.routes_by_area.get(aid, []):
                        for st in rt.get("strokes", []):
                            pts = st.get("points_native", [])
                            if len(pts) >= 2:
                                np_strokes.append((_hex_to_rgb_float(st.get("color", "#E5B85C")), np.asarray(pts, dtype=np.float32)))
                    self._route_np_cache[aid] = np_strokes

                arrow_step_px = 76.0 * ui_scale
                outer_hw = 2.25 * ui_scale
                inner_hw = 1.20 * ui_scale
                arrow_sz = 4.6 * ui_scale
                arrow_rows: list[list[float]] = []

                for (cr, cg, cb), arr_pts in np_strokes:
                    if (
                        float(arr_pts[:, 0].max()) < min_nx
                        or float(arr_pts[:, 0].min()) > max_nx
                        or float(arr_pts[:, 1].max()) < min_ny
                        or float(arr_pts[:, 1].min()) > max_ny
                    ):
                        continue
                    p0 = arr_pts[:-1]
                    p1 = arr_pts[1:]
                    seg_vis = ~(
                        ((p0[:, 0] < min_nx) & (p1[:, 0] < min_nx))
                        | ((p0[:, 0] > max_nx) & (p1[:, 0] > max_nx))
                        | ((p0[:, 1] < min_ny) & (p1[:, 1] < min_ny))
                        | ((p0[:, 1] > max_ny) & (p1[:, 1] > max_ny))
                    )
                    vis_idx = np.flatnonzero(seg_vis)
                    if len(vis_idx) == 0:
                        continue

                    sx0_all = (p0[vis_idx, 0] - live_left) * inv_scale
                    sy0_all = (p0[vis_idx, 1] - live_top) * inv_scale
                    sx1_all = (p1[vis_idx, 0] - live_left) * inv_scale
                    sy1_all = (p1[vis_idx, 1] - live_top) * inv_scale
                    acc_len = arrow_step_px * 0.45

                    for k in range(len(vis_idx)):
                        sx1, sy1 = float(sx0_all[k]), float(sy0_all[k])
                        sx2, sy2 = float(sx1_all[k]), float(sy1_all[k])
                        rows.append([sx1, sy1, sx2, sy2, cr, cg, cb, outer_hw, 1.0, right_limit, 1.0, inner_hw])

                        seg_len = math.hypot(sx2 - sx1, sy2 - sy1)
                        if seg_len >= 1e-3:
                            ux, uy = (sx2 - sx1) / seg_len, (sy2 - sy1) / seg_len
                            rem = seg_len
                            cur_x, cur_y = sx1, sy1
                            while acc_len + rem >= arrow_step_px:
                                need = arrow_step_px - acc_len
                                ax = cur_x + ux * need
                                ay = cur_y + uy * need
                                if 0.0 <= ax <= right_limit and 0.0 <= ay <= h:
                                    arrow_rows.append([ax, ay, ux, uy, 0.98, 0.94, 0.83, arrow_sz, 1.0, right_limit, 2.0, 0.0])
                                cur_x, cur_y = ax, ay
                                rem -= need
                                acc_len = 0.0
                            acc_len += rem
                rows.extend(arrow_rows)

            # 2. Vectorized POI Culling + Scale-Aware Pan-Plan Cache + Subpixel GPU Instanced Atlas Sprites
            hov_id = self._hovered_poi["id"] if (self.interactive and self._hovered_poi is not None) else None
            is_scale_steady = self._prev_build_scale > 0.0 and (
                abs(scale - self._prev_build_scale) / max(0.05, self._prev_build_scale) < 0.0025
            )
            self._prev_build_scale = scale
            plan_moat_px = (240.0 * ui_scale) if is_scale_steady else pad_scr
            plan_key = (aid, self.db.state_version, hov_id, round(ui_scale, 3), round(w), round(h),
                        view.right_panel_occluded, baker.atlas.epoch)

            cached_cls: list[tuple[float, float, float, float, int, int, float, float, float]] | None = None
            cached_sng: list[tuple[float, float, float, float, int, int, float, float, float, float, float, dict[str, Any], tuple[float, float, float, float, int, int] | None, int]] | None = None

            if self._pan_plan_cache is not None:
                pk, pl, pt_c, psc, pm, c_cls, c_sng = self._pan_plan_cache
                if pk == plan_key and abs(scale - psc) / max(0.05, psc) < 0.0025:
                    if abs(live_left - pl) * inv_scale <= (pm - pad_scr) and abs(live_top - pt_c) * inv_scale <= (pm - pad_scr):
                        cached_cls = c_cls
                        cached_sng = c_sng

            if cached_cls is None or cached_sng is None:
                _, pois, npx_arr, npy_arr = self.db.query_visible_pois_indexed(aid)
                cached_cls = []
                cached_sng = []
                if len(pois) > 0:
                    q_min_nx = live_left - plan_moat_px * scale
                    q_max_nx = live_left + (w + plan_moat_px) * scale
                    q_min_ny = live_top - plan_moat_px * scale
                    q_max_ny = live_top + (h + plan_moat_px) * scale
                    vis_mask = (npx_arr >= q_min_nx) & (npx_arr <= q_max_nx) & (npy_arr >= q_min_ny) & (npy_arr <= q_max_ny)
                    vis_indices = np.flatnonzero(vis_mask)

                    if len(vis_indices) > 0:
                        base_r = max(6.8, min(14.6, 13.8 * (inv_scale ** 0.38))) * ui_scale
                        base_r_int = max(7, int(round(base_r)))
                        hov_r_int = base_r_int + max(2, int(round(2.5 * ui_scale)))
                        font_px = max(10, round(11.5 * ui_scale))
                        has_search = bool(self.db.search_query)
                        if self._zoom_labels_latched:
                            if inv_scale < 1.21:
                                self._zoom_labels_latched = False
                        elif inv_scale >= 1.29:
                            self._zoom_labels_latched = True
                        zoom_detail_labels = self._zoom_labels_latched

                        vis_core_cnt = int(
                            np.count_nonzero(
                                (npx_arr[vis_indices] >= min_nx)
                                & (npx_arr[vis_indices] <= max_nx)
                                & (npy_arr[vis_indices] >= min_ny)
                                & (npy_arr[vis_indices] <= max_ny)
                            )
                        )
                        enable_lod_cluster = (inv_scale < 0.44 or vis_core_cnt > 340) and not has_search
                        cluster_cell_native = (34.0 * ui_scale) * scale if enable_lod_cluster else 0.0

                        singles_raw: list[tuple[int, dict[str, Any], float, float]] = []
                        clusters: dict[tuple[str, int, int], list[tuple[float, float, dict[str, Any]]]] = {}

                        collect_zone_mode = getattr(self.db, "collect_display_mode", "points") == "zones"
                        zone_multi_ids: set[str] = set()
                        collect_zones_vis: list[dict[str, Any]] = []
                        if collect_zone_mode and vis_indices.size > 0:
                            vis_collects = [pois[int(i)] for i in vis_indices if pois[int(i)].get("collect_file")]
                            if vis_collects:
                                for z in build_collect_zones(vis_collects, max_dist_m=60.0):
                                    if z["count"] >= 2:
                                        collect_zones_vis.append(z)
                                        for m in z["members"]:
                                            zone_multi_ids.add(m["id"])

                        for idx_raw in vis_indices:
                            poi = pois[int(idx_raw)]
                            if zone_multi_ids and poi["id"] in zone_multi_ids:
                                continue
                            nx = float(npx_arr[idx_raw])
                            ny = float(npy_arr[idx_raw])
                            is_priority = (
                                poi["group_id"] == "boss"
                                or (poi.get("display_species") and (poi["species_filtered"] or inv_scale >= 0.44))
                                or poi["status"] == "verified_undone"
                                or (hov_id is not None and poi["id"] == hov_id)
                            )
                            if enable_lod_cluster and not is_priority:
                                gx = int(math.floor(nx / cluster_cell_native))
                                gy = int(math.floor(ny / cluster_cell_native))
                                clusters.setdefault((poi["group_id"], gx, gy), []).append((nx, ny, poi))
                            else:
                                rank = (
                                    3
                                    if (hov_id is not None and poi["id"] == hov_id)
                                    else 2
                                    if (poi["group_id"] == "boss" or poi["status"] == "verified_undone")
                                    else 0
                                    if poi["status"] == "done"
                                    else 1
                                )
                                singles_raw.append((rank, poi, nx, ny))

                        for (gid, _, _), members in clusters.items():
                            if len(members) == 1:
                                nx, ny, poi = members[0]
                                singles_raw.append((0 if poi["status"] == "done" else 1, poi, nx, ny))
                            else:
                                avg_nx = sum(m[0] for m in members) / len(members)
                                avg_ny = sum(m[1] for m in members) / len(members)
                                u0, v0, u1, v1, cw, ch, c_half = baker.get_cluster(gid, len(members), base_r_int)
                                cached_cls.append((u0, v0, u1, v1, cw, ch, c_half, avg_nx, avg_ny))

                        singles_raw.sort(key=lambda it: it[0])

                        occupied_cells: set[tuple[int, int]] = set()
                        cell_w, cell_h = max(20, round(28 * ui_scale)), max(14, round(18 * ui_scale))
                        if "capturable_kibo" in self.db.active_groups or has_search:
                            cell_w = cell_h = 8
                        origin_x, origin_y = live_left * inv_scale, live_top * inv_scale
                        bounds = origin_x, origin_y, origin_x + min(w, right_limit), origin_y + h

                        for z in collect_zones_vis:
                            ring_r = max(28, min(104, round(z["radius_native"] * inv_scale + 16)))
                            icon_r = max(13, round(base_r_int * 1.25))
                            zargs = (z["icon_url"], z["name"], z["count"], z["cat"], ring_r, icon_r, max(11, font_px))
                            zimg, zax, zay = collect_zone_sprite(*zargs)
                            zu0, zv0, zu1, zv1, zsw, zsh = baker.atlas.ensure_qimage(("collect_zone", *zargs), zimg)
                            cached_sng.append((zu0, zv0, zu1, zv1, zsw, zsh, zax, zay,
                                               z["cx"], z["cy"], icon_r, z["members"][0], None, 0))

                        for _, poi, nx, ny in singles_raw:
                            is_hov = (hov_id is not None) and (poi["id"] == hov_id)
                            r_int = hov_r_int if is_hov else base_r_int
                            if poi.get("display_species"):
                                radius = max(14, round(base_r_int * 1.35))
                                args = (poi["icon_url"], poi["display_species"], radius, max(11, font_px),
                                        poi["status"], is_hov)
                                image, ax, ay = habitat_sprite(*args)
                                u0, v0, u1, v1, sw, sh = baker.atlas.ensure_qimage(("habitat", *args), image)
                                dx, dy = place_habitat(occupied_cells, nx * inv_scale, ny * inv_scale,
                                                       sw, sh, ax, ay, cell_w, cell_h, bounds)
                                cached_sng.append((u0, v0, u1, v1, sw, sh, ax, ay, nx + dx * scale,
                                                   ny + dy * scale, radius, poi, None, 0))
                                continue
                            hit_r = float(r_int) * (1.25 if poi["group_id"] == "boss" else 1.0)
                            u0, v0, u1, v1, sw, sh, ax_off, ay_off = baker.get_marker(
                                poi["icon"], poi["group_id"], poi["tier"], poi["status"], r_int, is_hov
                            )
                            want_label = is_hov or (
                                poi["status"] != "done"
                                and (
                                    has_search
                                    or poi["group_id"] == "boss"
                                    or poi["status"] == "verified_undone"
                                    or (zoom_detail_labels and poi["group_id"] in ("kibo_puzzle", "challenge", "sidequest"))
                                )
                            )
                            lbl_entry: tuple[float, float, float, float, int, int] | None = None
                            y_pad = 0
                            if want_label:
                                txt = f"{poi['name']} · {poi['subtitle']}" if (is_hov and poi["subtitle"]) else poi["name"]
                                style_kind = "verified_undone" if poi["status"] == "verified_undone" else poi["tier"]
                                cand_lbl = baker.get_label(txt, style_kind, font_px, pill_card=is_hov)
                                lw, lh = cand_lbl[4], cand_lbl[5]
                                y_pad = (int(round(r_int * 1.32)) + 3) if poi["group_id"] == "boss" else (r_int + 4)
                                wx_scr = nx * inv_scale - lw * 0.5
                                wy_scr = ny * inv_scale + y_pad
                                c0, c1 = int(math.floor(wx_scr / cell_w)), int(math.floor((wx_scr + lw) / cell_w))
                                r0, r1 = int(math.floor(wy_scr / cell_h)), int(math.floor((wy_scr + lh) / cell_h))
                                can_place = is_hov or all(
                                    (cx_i, ry_i) not in occupied_cells
                                    for cx_i in range(c0, c1 + 1)
                                    for ry_i in range(r0, r1 + 1)
                                )
                                if can_place:
                                    for cx_i in range(c0, c1 + 1):
                                        for ry_i in range(r0, r1 + 1):
                                            occupied_cells.add((cx_i, ry_i))
                                    lbl_entry = cand_lbl

                            cached_sng.append((u0, v0, u1, v1, sw, sh, ax_off, ay_off, nx, ny, hit_r, poi, lbl_entry, y_pad))

                self._pan_plan_cache = (plan_key, live_left, live_top, scale, plan_moat_px, cached_cls, cached_sng)

            subpx = view.is_moving
            rec_hits = self.interactive or self.gps_draw_mode

            for u0, v0, u1, v1, cw, ch, c_half, avg_nx, avg_ny in cached_cls:
                if min_nx <= avg_nx <= max_nx and min_ny <= avg_ny <= max_ny:
                    sx = (avg_nx - live_left) * inv_scale
                    sy = (avg_ny - live_top) * inv_scale
                    dx = (sx - c_half) if subpx else round(sx - c_half)
                    dy = (sy - c_half) if subpx else round(sy - c_half)
                    rows.append([dx, dy, float(cw), float(ch), u0, v0, u1, v1, 1.0, right_limit, 0.0, 0.0])

            leader_start = len(rows)
            leaders = []
            for u0, v0, u1, v1, sw, sh, ax_off, ay_off, nx, ny, hit_r, poi, lbl_entry, y_pad in cached_sng:
                if nx < min_nx or nx > max_nx or ny < min_ny or ny > max_ny:
                    continue
                sx = (nx - live_left) * inv_scale
                if sx > right_limit + 24.0:
                    continue
                sy = (ny - live_top) * inv_scale
                under_corner = self._is_under_corner_hud_chrome(sx, sy, w, h)

                if rec_hits and not under_corner and 0.0 <= sx <= right_limit and 0.0 <= sy <= h:
                    self._rendered_pois.append((sx, sy, hit_r, poi))

                habitat = bool(poi.get("display_species"))
                if habitat and (abs(nx - poi["npx"]) > 1 or abs(ny - poi["npy"]) > 1):
                    origin_x = (poi["npx"] - live_left) * inv_scale
                    origin_y = (poi["npy"] - live_top) * inv_scale
                    op_l = .28 if under_corner else .88
                    leaders.append([origin_x, origin_y, sx, sy, .06, .15, .15, 2.4, op_l * .85, right_limit, 1.0, .65])
                    leaders.append([origin_x, origin_y, sx, sy, .68, .89, .80, 1.15, op_l, right_limit, 1.0, .55])
                    leaders.append([origin_x, origin_y, origin_x + .1, origin_y, .06, .15, .15, 6.2, op_l * .9, right_limit, 1.0, .65])
                    leaders.append([origin_x, origin_y, origin_x + .1, origin_y, .78, .95, .88, 3.8, op_l, right_limit, 1.0, .55])
                dx = (sx - ax_off) if subpx and not habitat else round(sx - ax_off)
                dy = (sy - ay_off) if subpx and not habitat else round(sy - ay_off)
                op = 0.28 if under_corner else 1.0
                rows.append([dx, dy, float(sw), float(sh), u0, v0, u1, v1, op, right_limit, 0.0, 0.0])
                if under_corner or lbl_entry is None:
                    continue

                lu0, lv0, lu1, lv1, lw, lh = lbl_entry
                lx = (sx - lw * 0.5) if subpx else round(sx - lw * 0.5)
                ly = (sy + y_pad) if subpx else round(sy + y_pad)
                rows.append([lx, ly, float(lw), float(lh), lu0, lv0, lu1, lv1, 1.0, right_limit, 0.0, 0.0])
            rows[leader_start:leader_start] = leaders

            for image, x, y in discoveries:
                u0, v0, u1, v1, sw, sh = baker.atlas.ensure_qimage(("sweep_kibo", image.width()), image)
                rows.append([x, y, sw, sh, u0, v0, u1, v1, 1., right_limit, 0., 0.])

            # 2.5 Active GPS Multi-Checkpoint Path & Numbered Beacons on Big Map (shares exact live_left/live_top/inv_scale!)
            self._append_bigmap_gps_instances(
                baker, snap, view, live_left, live_top, inv_scale, w, h, ui_scale, right_limit, rows
            )

            # 3. Top whisper open badge (auto-fades in 2.4s), F6 GPS Draw Bar, or F8 Interactive Filter Capsule
            self._append_top_capsule_instances(baker, snap, w, ui_scale, rows)

        elif snap.mode == "overworld":
            if not _base_only:
                self._center_alert.sample(snap, self.db, time.perf_counter())
                rows.extend(self._compass_rows(baker, snap.star_compass, w, h))
            if self.db.overlay_minimap_gps_enabled:
                self._append_overworld_minimap_gps_instances(baker, snap, w, h, ui_scale, rows)
                self._append_overworld_indicator(baker, snap, w, h, ui_scale, rows)
            if self.interactive:
                self._append_top_capsule_instances(baker, snap, w, ui_scale, rows)
        elif self.interactive or self.gps_draw_mode:
            self._append_top_capsule_instances(baker, snap, w, ui_scale, rows)

        if snap.recent_toasts and (self.interactive or self.gps_draw_mode or not should_hide_passive_hud(self.db)):
            self._append_toast_instances(baker, list(snap.recent_toasts), w, ui_scale, rows)

        # Render live mint-cyan reticle ring around the REAL local 165Hz mouse cursor during F6 GPS drawing
        # so the player never confuses it with the frozen remote video-stream cursor arrow!
        if self.gps_draw_mode:
            mx_c, my_c = self._mouse_xy
            if 0.0 <= mx_c <= w and 0.0 <= my_c <= h:
                u0, v0, u1, v1, rw, rh, rc = baker.get_gps_crosshair(max(11, round(13.0 * ui_scale)))
                rows.append([round(mx_c - rc), round(my_c - rc), float(rw), float(rh), u0, v0, u1, v1, 0.96, w + 64.0, 0.0, 0.0])

        if not rows:
            return None
        return np.asarray(rows, dtype=np.float32)

    def _append_bigmap_gps_instances(
        self,
        baker: GpuSpriteBaker,
        snap: VisionSnapshot,
        view: Any,
        live_left: float,
        live_top: float,
        inv_scale: float,
        w: float,
        h: float,
        ui_scale: float,
        right_limit: float,
        rows: list[list[float]],
    ) -> None:
        if self.gps is None:
            return
        gs = self.gps.get_snapshot()
        if gs.area_id != view.area_id or len(gs.waypoints) == 0:
            return

        wps = gs.waypoints
        segmented = gs.segmented
        if segmented:
            from .modules.route_segments import RGB
        act_idx = len(wps) if gs.completed else min(gs.active_idx, len(wps) - 1)

        scr_pts = [((wp.npx - live_left) * inv_scale, (wp.npy - live_top) * inv_scale) for wp in wps]
        arrow_step = 70.0 * ui_scale
        outer_hw = 2.65 * ui_scale
        inner_hw = 1.45 * ui_scale
        arrow_sz = 5.0 * ui_scale
        arrow_rows: list[list[float]] = []

        # Live lead segment from player's current position -> active target checkpoint
        if (not gs.completed and snap.player_known and snap.active_area_id == view.area_id
                and act_idx < len(scr_pts) and not gs.waiting_for_transfer(snap.player_wx, snap.player_wz)):
            px_s = (snap.player_npx - live_left) * inv_scale
            py_s = (snap.player_npy - live_top) * inv_scale
            tx_s, ty_s = scr_pts[act_idx]
            rows.append([px_s, py_s, tx_s, ty_s, 0.30, 0.95, 0.75, outer_hw, 0.96, right_limit, 1.0, inner_hw])
            seg_l = math.hypot(tx_s - px_s, ty_s - py_s)
            if seg_l >= 24.0 * ui_scale:
                ux, uy = (tx_s - px_s) / seg_l, (ty_s - py_s) / seg_l
                d_cur = min(seg_l * 0.5, 42.0 * ui_scale)
                while d_cur < seg_l - 18.0 * ui_scale:
                    ax, ay = px_s + ux * d_cur, py_s + uy * d_cur
                    if 0.0 <= ax <= right_limit and 0.0 <= ay <= h:
                        arrow_rows.append([ax, ay, ux, uy, 0.45, 0.98, 0.82, arrow_sz, 0.98, right_limit, 2.0, 0.0])
                    d_cur += arrow_step

        # Segments between checkpoints 1 -> 2 -> 3 ...
        for i in range(len(scr_pts) - 1):
            if not gs.connected(i):
                continue
            x0, y0 = scr_pts[i]
            x1, y1 = scr_pts[i + 1]
            is_past = i < act_idx
            color = RGB[wps[i].segment_id % len(RGB)] if segmented else None
            if is_past:
                past_op = 0.56 if gs.completed else 0.38
                rows.append([x0, y0, x1, y1, *(color or (0.36, 0.76, 0.92)), 1.95 * ui_scale,
                             past_op, right_limit, 1.0, 1.05 * ui_scale])
            else:
                is_immediate = i == act_idx
                cr, cg, cb = color or ((0.30, 0.95, 0.75) if is_immediate else (0.37, 0.76, 0.95))
                op = 0.96 if is_immediate else 0.78
                rows.append([x0, y0, x1, y1, cr, cg, cb, outer_hw, op, right_limit, 1.0, inner_hw])
                seg_l = math.hypot(x1 - x0, y1 - y0)
                if seg_l >= 28.0 * ui_scale:
                    ux, uy = (x1 - x0) / seg_l, (y1 - y0) / seg_l
                    d_cur = min(seg_l * 0.5, 38.0 * ui_scale)
                    while d_cur < seg_l - 18.0 * ui_scale:
                        ax, ay = x0 + ux * d_cur, y0 + uy * d_cur
                        if 0.0 <= ax <= right_limit and 0.0 <= ay <= h:
                            arrow_rows.append([ax, ay, ux, uy, cr, cg, cb, arrow_sz, op, right_limit, 2.0, 0.0])
                        d_cur += arrow_step

        rows.extend(arrow_rows)

        # Numbered checkpoint medallions
        r_wp = max(9, round(10.5 * ui_scale))
        font_px = max(10, round(11.5 * ui_scale))
        subpx = view.is_moving
        for idx, (sx, sy) in enumerate(scr_pts):
            if sx < -48.0 or sx > right_limit + 24.0 or sy < -48.0 or sy > h + 48.0:
                continue
            if (self.interactive or self.gps_draw_mode) and 0.0 <= sx <= right_limit and 0.0 <= sy <= h:
                self._gps_waypoint_hitboxes.append((sx, sy, float(r_wp) + 6.0 * ui_scale, idx))
            st = "done" if idx < act_idx else ("active" if idx == act_idx and not gs.completed else "pending")
            u0, v0, u1, v1, bw, bh, half_c = baker.get_gps_waypoint_badge(idx + 1, st, r_wp + (2 if st == "active" else 0))
            dx = (sx - half_c) if subpx else round(sx - half_c)
            dy = (sy - half_c) if subpx else round(sy - half_c)
            rows.append([dx, dy, float(bw), float(bh), u0, v0, u1, v1, 1.0, right_limit, 0.0, 0.0])

            if st == "active":
                wp = wps[idx]
                dist_str = ""
                if snap.player_known and snap.active_area_id == view.area_id:
                    dm = math.hypot(wp.wx - snap.player_wx, wp.wz - snap.player_wz)
                    dist_str = f" · {dm:.0f}m"
                wp_title = wp.label or f"检查点 {idx + 1}"
                lbl_txt = f"#{idx + 1} {wp_title}{dist_str}"
                lu0, lv0, lu1, lv1, lw, lh = baker.get_label(lbl_txt, "gps_active", font_px, pill_card=True)
                lx = (sx - lw * 0.5) if subpx else round(sx - lw * 0.5)
                ly = (sy - half_c - lh - 2.0) if subpx else round(sy - half_c - lh - 2.0)
                rows.append([lx, ly, float(lw), float(lh), lu0, lv0, lu1, lv1, 1.0, right_limit, 0.0, 0.0])
            elif gs.completed and idx == 0:
                use_pill = bool(self.interactive or self.gps_draw_mode)
                start_txt = "↺ #1 起点 · 点此重跑" if use_pill else "#1 起点"
                lu0, lv0, lu1, lv1, lw, lh = baker.get_label(start_txt, "gold", max(9, font_px - 1), pill_card=use_pill)
                lx = (sx - lw * 0.5) if subpx else round(sx - lw * 0.5)
                ly = (sy - half_c - lh - 2.0) if subpx else round(sy - half_c - lh - 2.0)
                rows.append([lx, ly, float(lw), float(lh), lu0, lv0, lu1, lv1, 0.95 if use_pill else 0.86, right_limit, 0.0, 0.0])

    def _sample_hud(self, snap, now):
        return (self._compass_smoother.sample(snap, self.db, now),
                self._center_alert.sample(snap, self.db, now))

    def _compass_rows(self, baker, state, w, h):
        for sprite in compass_sprites(state, w, h, *follow.compass_layout(self.db)):
            u0, v0, u1, v1, sw, sh = baker.atlas.ensure_qimage(("star_compass", sprite.image.cacheKey()), sprite.image)
            yield [sprite.cx, sprite.cy, sw, sh, u0, v0, u1, v1, sprite.opacity, w, 3.0, math.radians(sprite.rotation)]
        if self._center_alert.state:
            image, x, y, alpha = follow.alert_sprite(self._center_alert.state, w, h)
            uv = baker.atlas.ensure_dynamic_qimage(("center_alert", image.width()), image)
            yield [x, y, image.width(), image.height(), *uv[:4], alpha, w, 0., 0.]

    def _live_instances(self, baker, snap, w, h, *, rebuild):
        if snap.mode != "overworld":
            return self.build_gpu_instances(baker, snap, w, h)
        if rebuild:
            self._overworld_base = self.build_gpu_instances(baker, snap, w, h, _base_only=True)
        rows = list(self._compass_rows(baker, self._compass_smoother.state, w, h))
        if not rows:
            return self._overworld_base
        arcs = np.asarray(rows, np.float32)
        return arcs if self._overworld_base is None else np.concatenate((arcs, self._overworld_base))

    def _append_overworld_minimap_gps_instances(
        self,
        baker: GpuSpriteBaker,
        snap: VisionSnapshot,
        w: float,
        h: float,
        ui_scale: float,
        rows: list[list[float]],
    ) -> None:
        if self.gps is None or not snap.player_known:
            return
        mm_u = snap.minimap_ui_scale if snap.minimap_ui_scale > 0 else min(w / 1920.0, h / 1080.0)
        mm_px_nat = (snap.mm_1080_px_per_native * mm_u) if snap.mm_1080_px_per_native > 0 else None
        mm_ctr = (snap.minimap_cx, snap.minimap_cy) if (snap.minimap_cx > 0 and snap.minimap_cy > 0) else None
        ov = self.gps.compute_minimap_overlay(
            snap.active_area_id,
            snap.player_wx,
            snap.player_wz,
            int(round(w)),
            int(round(h)),
            mm_px_per_native=mm_px_nat,
            minimap_center=mm_ctr,
            minimap_scale=mm_u,
            player_heading_deg=snap.player_heading_deg,
        )
        if ov is None:
            return

        cx, cy = float(ov["cx"]), float(ov["cy"])
        radius, no_clip = ov["r_clip"], w + 64.0
        if "free_segments" in ov:
            for ax, ay, bx, by in ov["free_segments"]:
                rows.append([ax, ay, bx, by, .29, .95, .81, 2.0 * mm_u, .88, no_clip, 1., 1.12 * mm_u])
            if ov["in_disc"]:
                sprite = baker.get_gps_waypoint_badge(ov["active_index"], "minimap_target",
                                                      max(7, round(8 * ui_scale)))
                _append_disc_sprite(rows, sprite[:6], ov["tx_clip"], ov["ty_clip"], cx, cy, radius, no_clip)
            return

        def marks(kind, size):
            for number, x, y in ov[kind]:
                sprite = baker.get_minimap_marker(kind, number, max(5, round(size * ui_scale)))
                _append_disc_sprite(rows, sprite, x, y, cx, cy, radius, no_clip)

        marks("minimap_ghost", 6.0)
        color = None
        if "segment_id" in ov and is_enabled("route_segments"):
            from .modules.route_segments import RGB
            color = RGB[ov["segment_id"] % len(RGB)]
            if ov["transferring"]:
                label = f"传送至下段起点 #{ov['active_index']}"
                u0, v0, u1, v1, lw, lh = baker.get_label(label, "gps_rim", max(9, round(11 * ui_scale)), pill_card=True)
                rows.append([round(cx - lw / 2), round(cy + radius * .5), lw, lh, u0, v0, u1, v1, .96, no_clip, 0.0, 0.0])
                return
        lane_alpha = self.db.minimap_lane_opacity
        for ax, ay, bx, by in ov["lane_dashes"]:
            rows.append([ax, ay, bx, by, *(color or (0.40, 0.96, 0.82)), 1.18 * mm_u,
                         lane_alpha, no_clip, 1.0, 0.70 * mm_u])
        if ov["lane_exit_marker"] is not None:
            sprite = baker.get_minimap_marker("lane_exit_marker", 0, max(4, round(7.5 * ui_scale)))
            _append_disc_sprite(rows, sprite, *ov["lane_exit_marker"], cx, cy, radius, no_clip)
        if not ov["has_target"]:
            return
        tx, ty = float(ov["tx_clip"]), float(ov["ty_clip"])
        dx_u, dy_u = float(ov["dir_x"]), float(ov["dir_y"])
        in_disc = bool(ov["in_disc"])
        wp_num = int(ov["active_index"])
        dist_m = float(ov["dist_m"])

        # 1. Optional next-turn preview segment (WP[1] -> WP[2]) clipped analytically inside minimap disc
        nxt_seg = ov.get("next_segment")
        if nxt_seg is not None:
            nx0, ny0, nx1, ny1 = nxt_seg
            rows.append([
                float(nx0), float(ny0), float(nx1), float(ny1),
                *(color or (0.37, 0.76, 0.95)), 1.85 * ui_scale,
                0.68, no_clip, 1.0, 0.95 * ui_scale,
            ])
        marks("minimap_upcoming", 6.5)

        # 2. Primary GPS guide line from player minimap chevron rim to Checkpoint #1
        vec_len = math.hypot(tx - cx, ty - cy)
        start_pad = min(vec_len * 0.35, 6.5 * ui_scale)
        sx0 = cx + dx_u * start_pad
        sy0 = cy + dy_u * start_pad
        if vec_len >= 4.0:
            rows.append([
                sx0, sy0, tx, ty,
                *(color or (0.30, 0.95, 0.75)), 2.40 * ui_scale,
                0.95, no_clip, 1.0, 1.32 * ui_scale,
            ])

        # 3. Rim directional arrowhead (when outside radar disc) OR pinned target ring badge (when inside disc)
        if in_disc:
            r_t = max(7, round(8.0 * ui_scale))
            u0, v0, u1, v1, bw, bh, hc = baker.get_gps_waypoint_badge(wp_num, "minimap_target", r_t)
            rows.append([round(tx - hc), round(ty - hc), float(bw), float(bh), u0, v0, u1, v1, 0.98, no_clip, 0.0, 0.0])
        else:
            arrow_sz = 5.5 * ui_scale
            rows.append([tx, ty, dx_u, dy_u, 0.45, 0.98, 0.82, arrow_sz, 0.98, no_clip, 2.0, 0.0])
            # Compact distance micro-tag tucked slightly inward from the rim arrow
            tag_txt = f"#{wp_num} {dist_m:.0f}m"
            lu0, lv0, lu1, lv1, lw, lh = baker.get_label(tag_txt, "gps_rim", max(9, round(10.0 * ui_scale)), pill_card=True)
            inward = 18.0 * ui_scale
            lx = round(tx - dx_u * inward - lw * 0.5)
            ly = round(ty - dy_u * inward - lh * 0.5)
            rows.append([float(lx), float(ly), float(lw), float(lh), lu0, lv0, lu1, lv1, 0.92, no_clip, 0.0, 0.0])

        if ov["lane_exit_rim"] is not None:
            rx, ry = ov["lane_exit_rim"]
            dot_radius = max(3, round(4.5 * ui_scale))
            # Keep the whole dot just inside the rim, visible over a same-bearing GPS arrow.
            inset = max(0.0, 1.0 - dot_radius / radius)
            sprite = baker.get_minimap_marker("lane_exit_rim", 0, dot_radius)
            _append_disc_sprite(rows, sprite, cx + (rx - cx) * inset, cy + (ry - cy) * inset,
                                cx, cy, radius, no_clip)

    def _append_overworld_indicator(
        self, baker: GpuSpriteBaker, snap: VisionSnapshot, w: float, h: float, ui_scale: float, rows: list[list[float]]
    ) -> None:
        if should_hide_passive_hud(self.db):
            return
        gps_snap = self.gps.get_snapshot() if self.gps is not None else None
        has_active_gps = bool(
            gps_snap is not None
            and gps_snap.active
            and snap.player_known
            and gps_snap.area_id == snap.active_area_id
        )
        if not has_active_gps and not (
            self.db.auto_verify_kibo_puzzle or self.db.auto_verify_chest_wumi or self.db.auto_verify_astraxiom
        ):
            return

        if has_active_gps and gps_snap is not None:
            act_i = min(gps_snap.active_idx, len(gps_snap.waypoints) - 1)
            wp = gps_snap.waypoints[act_i]
            wp_lbl = wp.label or f"检查点 {act_i + 1}"
            dm = math.hypot(wp.wx - snap.player_wx, wp.wz - snap.player_wz)
            rem_txt = f" · 总余 {gps_snap.remaining_m:.0f}m" if len(gps_snap.waypoints) - gps_snap.active_idx > 1 else ""
            label = f"GPS #{gps_snap.active_idx + 1}/{len(gps_snap.waypoints)} · {wp_lbl} {dm:.0f}m{rem_txt}"
            if gps_snap.waiting_for_transfer(snap.player_wx, snap.player_wz):
                label = f"GPS · 传送至下段起点 #{act_i + 1}{rem_txt}"
        elif snap.player_known:
            label = f"{OVERLAY_TITLE} · {snap.active_area_name}"
        elif gps_snap is not None and gps_snap.active:
            label = f"GPS #{gps_snap.active_idx + 1}/{len(gps_snap.waypoints)} · 正在锁定小地图地形…"
        else:
            label = f"{OVERLAY_TITLE} · 正在锁定小地图地形…"

        key = ("ow_pill", label, round(ui_scale, 2), snap.player_known, has_active_gps)
        if key not in baker.atlas.entries:
            font = QFont("Microsoft YaHei UI")
            font.setPixelSize(round(10.5 * ui_scale))
            if has_active_gps:
                font.setWeight(QFont.Weight.DemiBold)
            fm = QFontMetricsF(font)
            tw = math.ceil(fm.horizontalAdvance(label))
            bw = tw + round(24 * ui_scale)
            bh = round(20 * ui_scale)
            img = QImage(bw, bh, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            p = QPainter(img)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setFont(font)
            box = QRectF(0.5, 0.5, bw - 1.0, bh - 1.0)
            bd_c = QColor(74, 242, 194, 110) if has_active_gps else QColor(220, 234, 246, 28)
            p.setPen(QPen(bd_c, 1.0))
            p.setBrush(QBrush(QColor(10, 19, 25, 195 if has_active_gps else 142)))
            p.drawRoundedRect(box, 9.5 * ui_scale, 9.5 * ui_scale)
            dot_c = QColor("#4AF2C2") if has_active_gps else (QColor("#3CC896") if snap.player_known else QColor("#8FA3B5"))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(dot_c))
            p.drawEllipse(QPointF(9.5 * ui_scale, bh * 0.5), 3.2 * ui_scale, 3.2 * ui_scale)
            p.setPen(QColor(238, 252, 248, 246) if has_active_gps else QColor(225, 236, 245, 210))
            p.drawText(QRectF(16.5 * ui_scale, 0, tw + 4, bh), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, label)
            p.end()
            u0, v0, u1, v1, pw, ph = baker.bake_custom_pill(key, img)
        else:
            u0, v0, u1, v1, pw, ph = baker.atlas.entries[key]

        # Place micro-pill in the clean HUD-free space immediately right of the '?' minimap button (works on 16:9, 16:10 & 21:9!)
        if snap.minimap_cx > 0 and snap.minimap_cy > 0 and snap.minimap_ui_scale > 0:
            px = round(snap.minimap_cx + 104.5 * snap.minimap_ui_scale)
            py = round(snap.minimap_cy - 89.5 * snap.minimap_ui_scale)
        else:
            u_min = min(w / 1920.0, h / 1080.0)
            px = round(250.0 * u_min)
            py = round(34.0 * u_min)
        rows.append([float(px), float(py), float(pw), float(ph), u0, v0, u1, v1, 1.0, w + 64.0, 0.0, 0.0])

    def _append_top_capsule_instances(
        self, baker: GpuSpriteBaker, snap: VisionSnapshot, w: float, ui_scale: float, rows: list[list[float]]
    ) -> None:
        if not (self.interactive or self.gps_draw_mode) and should_hide_passive_hud(self.db):
            return
        gs_cur = self.gps.get_snapshot() if self.gps is not None else None
        gps_cnt = len(gs_cur.waypoints) if gs_cur is not None else 0
        gps_done = bool(gs_cur.completed) if gs_cur is not None else False
        gps_api = gs_cur.to_api_dict() if gs_cur is not None else {}
        r_name = str(gps_api.get("route_name") or "路线 1")
        r_slot_i = int(gps_api.get("route_slot_index") or 1)
        r_slot_n = int(gps_api.get("route_slot_count") or 1)

        if not self.interactive and not self.gps_draw_mode:
            if snap.big_map_open_mono <= 0.0:
                return
            age = time.perf_counter() - snap.big_map_open_mono
            if age >= 2.4:
                return
            alpha = 1.0 if age < 1.5 else max(0.0, (2.4 - age) / 0.9)
            hint = f"{OVERLAY_TITLE} · {snap.active_area_name}（F6 快捷画线 · F9 网页地图画线更清晰 · F8 筛选）"
            key = ("open_whisper", hint, round(ui_scale, 2))
            if key not in baker.atlas.entries:
                font = QFont("Microsoft YaHei UI")
                font.setPixelSize(round(11.5 * ui_scale))
                font.setWeight(QFont.Weight.Medium)
                fm = QFontMetricsF(font)
                tw = math.ceil(fm.horizontalAdvance(hint))
                bw = tw + round(26 * ui_scale)
                bh = round(26 * ui_scale)
                img = QImage(bw, bh, QImage.Format.Format_ARGB32_Premultiplied)
                img.fill(0)
                p = QPainter(img)
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                p.setFont(font)
                rc = QRectF(1.0, 1.0, bw - 2.0, bh - 2.0)
                p.setPen(QPen(QColor(225, 238, 248, 36), 1.0))
                p.setBrush(QBrush(QColor(12, 19, 26, 178)))
                p.drawRoundedRect(rc, bh * 0.48, bh * 0.48)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(QColor("#3CC896")))
                p.drawEllipse(QPointF(11.0 * ui_scale, bh * 0.5), 3.0 * ui_scale, 3.0 * ui_scale)
                p.setPen(QColor(226, 236, 245, 235))
                p.drawText(QRectF(18.5 * ui_scale, 0, tw + 4, bh), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, hint)
                p.end()
                u0, v0, u1, v1, pw, ph = baker.bake_custom_pill(key, img)
            else:
                u0, v0, u1, v1, pw, ph = baker.atlas.entries[key]
            bx = round((w - pw) * 0.5)
            by = round(14 * ui_scale)
            rows.append([float(bx), float(by), float(pw), float(ph), u0, v0, u1, v1, alpha, w + 64.0, 0.0, 0.0])
            return

        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(round(11.5 * ui_scale))
        font.setWeight(QFont.Weight.DemiBold)
        fm = QFontMetricsF(font)
        btn_h = round(23 * ui_scale)
        gap = round(5 * ui_scale)
        pad_x = round(10 * ui_scale)

        # Compact F6 GPS Route-Drawing Bar when user toggled F6 directly without opening full F8 filter bar
        if self.gps_draw_mode and not self.interactive:
            chips: list[tuple[str, str, str, bool, str]] = []
            if r_slot_n >= 2:
                st_tag = "已跑完" if gps_done else f"{gps_cnt}站"
                chips.append((f"⇄ {r_name} ({r_slot_i}/{r_slot_n}·{st_tag})", "gps_switch", "", True, "#5EC2F2"))
            else:
                st_tag = f"{gps_cnt}站·已跑完" if gps_done else (f"{gps_cnt}站·左键加点/点#1重跑" if gps_cnt else "空白·左键点图设#1起点")
                chips.append((f"{r_name} ({st_tag})", "gps_draw", "", True, "#4AF2C2"))

            if gps_cnt > 0:
                chips.append(("↺ 重跑本线(R)", "gps_restart", "", gps_done, "#E5B85C"))
                chips.append(("＋ 新开路线(N)", "gps_new", "", False, "#4AF2C2"))
                chips.append(("退一步", "gps_undo", "", False, "#5EC2F2"))
                chips.append(("删本线" if r_slot_n >= 2 else "清空", "gps_clear", "", False, "#E86A58"))
            chips.append(("完成(F6)", "gps_draw", "", True, "#E5B85C"))
        else:
            quick_groups = [
                ("kibo_puzzle", "奇波解谜"),
                ("chest", "宝箱"),
                ("daily_chest", "每日宝箱"),
                ("astraxiom", "星律"),
                ("wumi", "乌咪"),
                ("egg", "奇波蛋"),
                ("boss", "首领"),
                ("challenge", "机关挑战"),
                ("capturable_kibo", "可抓奇波"),
            ]
            chips = []
            for gid, glabel in quick_groups:
                on = gid in self.db.active_groups
                col = GROUP_META.get(gid, {}).get("color", "#5EC2F2")
                chips.append((glabel, "group", gid, on, col))
            chips.append((f"画GPS(F6){f'·{gps_cnt}' if gps_cnt else ''}", "gps_draw", "", self.gps_draw_mode, "#4AF2C2"))
            if r_slot_n >= 2:
                chips.append((f"⇄ 路线{r_slot_i}/{r_slot_n}", "gps_switch", "", False, "#5EC2F2"))
            if gps_cnt > 0:
                chips.append(("↺ 重跑", "gps_restart", "", gps_done, "#E5B85C"))
                chips.append(("＋新线", "gps_new", "", False, "#4AF2C2"))
                chips.append(("删本线" if r_slot_n >= 2 else "清空GPS", "gps_clear", "", False, "#E86A58"))
            chips.append(("路线", "routes", "", self.db.show_routes, "#E5B85C"))
            chips.append(("隐已拿", "hide_done", "", self.db.hide_done, "#3CC896"))
            chips.append(("撤销核销", "undo", "", False, "#F0C362"))
            chips.append(("星图台(F9)", "web", "", False, "#5EC2F2"))
            chips.append(("完成(F8)", "passthrough", "", True, "#E5B85C"))

        chip_widths = [math.ceil(fm.horizontalAdvance(lbl)) + round(16 * ui_scale) for lbl, *_ in chips]
        bar_w = pad_x * 2 + sum(chip_widths) + gap * (len(chips) - 1)
        bar_h = round(34 * ui_scale)
        bar_x = round((w - bar_w) * 0.5)
        bar_y = round(13 * ui_scale)

        key = (
            "f8_bar_v43",
            self.interactive,
            self.gps_draw_mode,
            r_name,
            r_slot_i,
            r_slot_n,
            gps_cnt,
            gps_done,
            tuple(sorted(self.db.active_groups)),
            self.db.show_routes,
            self.db.hide_done,
            round(ui_scale, 2),
        )
        if key not in baker.atlas.entries:
            img = QImage(bar_w, bar_h, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            p = QPainter(img)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setFont(font)
            p.setPen(QPen(QColor(225, 238, 250, 42), 1.0))
            p.setBrush(QBrush(QColor(11, 18, 24, 224)))
            p.drawRoundedRect(QRectF(0.5, 0.5, bar_w - 1.0, bar_h - 1.0), bar_h * 0.48, bar_h * 0.48)

            cx = float(pad_x)
            cy = (bar_h - btn_h) * 0.5
            for idx_c, (lbl, _, _, on, col_hex) in enumerate(chips):
                cw = float(chip_widths[idx_c])
                rc = QRectF(cx, cy, cw, float(btn_h))
                c = QColor(col_hex)
                if on:
                    bg = QColor(c.red(), c.green(), c.blue(), 58)
                    bd = QColor(c.red(), c.green(), c.blue(), 178)
                    fg = QColor(242, 247, 252, 250)
                else:
                    bg = QColor(22, 33, 44, 155)
                    bd = QColor(220, 235, 248, 26)
                    fg = QColor(156, 173, 189, 218)
                p.setPen(QPen(bd, 1.0))
                p.setBrush(QBrush(bg))
                p.drawRoundedRect(rc, btn_h * 0.46, btn_h * 0.46)
                p.setPen(fg)
                p.drawText(rc, Qt.AlignmentFlag.AlignCenter, lbl)
                cx += cw + gap
            p.end()
            u0, v0, u1, v1, pw, ph = baker.bake_custom_pill(key, img)
        else:
            u0, v0, u1, v1, pw, ph = baker.atlas.entries[key]

        cx_hit = float(bar_x + pad_x)
        cy_hit = float(bar_y) + (bar_h - btn_h) * 0.5
        for idx_c, (_, kind, payload, _, _) in enumerate(chips):
            cw = float(chip_widths[idx_c])
            self._toolbar_hitboxes.append(((cx_hit, cy_hit, cw, float(btn_h)), kind, payload))
            cx_hit += cw + gap

        rows.append([float(bar_x), float(bar_y), float(pw), float(ph), u0, v0, u1, v1, 1.0, w + 64.0, 0.0, 0.0])

    def _append_toast_instances(
        self, baker: GpuSpriteBaker, toasts: list[dict[str, Any]], w: float, ui_scale: float, rows: list[list[float]]
    ) -> None:
        now = time.time()
        y_cur = 56.0 * ui_scale
        for t in reversed(toasts[-3:]):
            age = now - float(t.get("ts", now))
            if age > 5.0:
                continue
            fade = min(1.0, max(0.0, (5.0 - age) / 0.7)) if age > 4.3 else 1.0
            kind = t.get("kind", "auto_done")
            prefix = "✓ " if kind in ("auto_done", "gps_done") else "➤ " if kind == "gps_step" else "↺ " if kind == "undo" else "· "
            line = f"{prefix}{t.get('title', '')} · {t.get('detail', '')}"
            key = ("toast", line, kind, round(ui_scale, 2))
            if key not in baker.atlas.entries:
                font = QFont("Microsoft YaHei UI")
                font.setPixelSize(round(11.5 * ui_scale))
                font.setWeight(QFont.Weight.Medium)
                fm = QFontMetricsF(font)
                tw = math.ceil(fm.horizontalAdvance(line))
                bw = tw + round(24 * ui_scale)
                bh = round(28 * ui_scale)
                img = QImage(bw, bh, QImage.Format.Format_ARGB32_Premultiplied)
                img.fill(0)
                p = QPainter(img)
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                p.setFont(font)
                accent = (
                    QColor("#4AF2C2")
                    if kind in ("gps_step", "gps_done")
                    else QColor("#3CC896")
                    if kind == "auto_done"
                    else QColor("#E5B85C")
                    if kind == "undo"
                    else QColor("#5EC2F2")
                )
                bd = QColor(accent.red(), accent.green(), accent.blue(), 125)
                rc = QRectF(1.0, 1.0, bw - 2.0, bh - 2.0)
                p.setPen(QPen(bd, 1.0))
                p.setBrush(QBrush(QColor(11, 18, 25, 224)))
                p.drawRoundedRect(rc, bh * 0.48, bh * 0.48)
                p.setPen(QColor(235, 243, 250, 245))
                p.drawText(rc, Qt.AlignmentFlag.AlignCenter, line)
                p.end()
                u0, v0, u1, v1, pw, ph = baker.bake_custom_pill(key, img)
            else:
                u0, v0, u1, v1, pw, ph = baker.atlas.entries[key]

            bx = w - pw - 20.0 * ui_scale
            rows.append([round(bx), round(y_cur), float(pw), float(ph), u0, v0, u1, v1, fade, w + 64.0, 0.0, 0.0])
            y_cur += ph + 6.0 * ui_scale

    # -------------------------------------------------------------------------
    # Dedicated 165Hz RTX 3080 GPU Loop
    # -------------------------------------------------------------------------
    def _extract_target_viewport_rect(
        self, target_hwnd: int
    ) -> tuple[tuple[int, int, int, int], bool, tuple[int, int]] | None:
        try:
            if not win32gui.IsWindow(target_hwnd) or not win32gui.IsWindowVisible(target_hwnd) or win32gui.IsIconic(target_hwnd):
                return None
            crect = win32gui.GetClientRect(target_hwnd)
            cw, ch = crect[2] - crect[0], crect[3] - crect[1]
            if cw < 640 or ch < 360:
                return None
            sx, sy = win32gui.ClientToScreen(target_hwnd, (0, 0))
            self.engine.capture.client_rect = (sx, sy, cw, ch)
            fg = win32gui.GetForegroundWindow()
            is_fg = (fg == target_hwnd) or (fg == self._hwnd)
            if self.db.capture_mode == "manual" and target_hwnd != self.engine.capture.last_hwnd:
                return None

            # Preserve full native client rect (16:9, 16:10 e.g. 2560x1600, 21:9 ultrawide):
            # Azur Promilia renders full-bleed native UI anchored to top-left without letterbox black bars;
            # cropping 16:10 to 16:9 previously sliced off the top 80px of the overworld minimap!
            return (sx, sy, cw, ch), is_fg, (0, 0)
        except Exception:
            return None

    def _sync_gps_editing(self, enabled: bool) -> None:
        if self.gps is not None and is_enabled("route_editing"):
            self.gps.set_editing_mode(enabled, source="overlay")

    def _apply_input_requests(self, foreground: bool) -> bool:
        """Consume queued F6/F8 requests on the HWND thread, including on focus loss."""
        if not foreground:
            self._custom_keys.release(self._u32)
            for vk in self._poll_key_down:
                self._poll_key_down[vk] = False

        old_modes = self.interactive, self.gps_draw_mode
        with self._interactive_lock:
            if foreground and self.db.overlay_enabled and self.db.overlay_bigmap_enabled:
                if self._want_interactive is not None:
                    self.interactive = self._want_interactive
                if self._want_gps_draw is not None:
                    self.gps_draw_mode = self._want_gps_draw
            else:
                self.interactive = self.gps_draw_mode = False
            self._want_interactive = self._want_gps_draw = None

        new_modes = self.interactive, self.gps_draw_mode
        if new_modes[1] != old_modes[1]:
            self._sync_gps_editing(self.gps_draw_mode)
        if new_modes != old_modes:
            self._hovered_poi = None
            self._ui_dirty = True
        if any(old_modes) == any(new_modes):
            return False
        self._apply_win32_passthrough(not any(new_modes), return_focus_hwnd=self._last_target_hwnd if foreground else 0)
        return True

    def _first_visible_above(self, target_hwnd: int, *, skip_overlay: bool = False) -> int:
        cur = win32gui.GetWindow(target_hwnd, win32con.GW_HWNDPREV)
        steps = 0
        while cur and steps < 256:
            if cur == self._hwnd:
                if not skip_overlay:
                    return cur
            elif not (win32gui.IsWindow(cur) and not win32gui.IsWindowVisible(cur)):
                return cur
            cur = win32gui.GetWindow(cur, win32con.GW_HWNDPREV)
            steps += 1
        return 0

    def _place_background_overlay(self, target_hwnd: int) -> bool:
        """Insert immediately above the target, in its own topmost/non-topmost band."""
        flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | win32con.SWP_NOOWNERZORDER
        try:
            target_topmost = bool(win32gui.GetWindowLong(target_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
            overlay_topmost = bool(win32gui.GetWindowLong(self._hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
            if overlay_topmost != target_topmost:
                band = win32con.HWND_TOPMOST if target_topmost else win32con.HWND_NOTOPMOST
                win32gui.SetWindowPos(self._hwnd, band, 0, 0, 0, 0, flags)
            above = win32gui.GetWindow(target_hwnd, win32con.GW_HWNDPREV)
            if above == self._hwnd:
                return True
            if above and win32gui.IsWindow(above) and not win32gui.IsWindowVisible(above):
                if self._first_visible_above(above) == self._hwnd:
                    return True
            if not above:
                above = win32con.HWND_TOPMOST if target_topmost else win32con.HWND_TOP
            elif not target_topmost and win32gui.GetWindowLong(above, GWL_EXSTYLE) & WS_EX_TOPMOST:
                # Inserting after a topmost HWND could promote us across the band boundary.
                above = win32con.HWND_TOP
            win32gui.SetWindowPos(self._hwnd, above, 0, 0, 0, 0, flags)
            return self._first_visible_above(target_hwnd) == self._hwnd
        except win32gui.error:
            return False

    def _set_overlay_visible(self, visible: bool, *, topmost: bool = False, reset_surface: bool = False) -> None:
        if visible == self._visible and not (visible and topmost):
            return
        hwnd = wintypes.HWND(self._hwnd)
        if visible:
            if topmost:
                swp_flags = (
                    SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE
                    | win32con.SWP_SHOWWINDOW | win32con.SWP_NOOWNERZORDER
                )
                is_real = False
                try:
                    is_real = bool(self._hwnd and win32gui.IsWindow(self._hwnd))
                    if (reset_surface and getattr(self, "_win11", False) and self._visible and is_real
                            and not (win32gui.GetWindowLong(self._hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)):
                        # Refresh frame without hiding the HWND first; hiding before a non-activating
                        # topmost promote on Win10/11 can drop the overlay behind a foreground game.
                        swp_flags |= SWP_FRAMECHANGED
                except win32gui.error:
                    pass
                # Foreground activation must raise above fullscreen/topmost game & streaming windows atomically.
                ctypes.set_last_error(0)
                self._visible = bool(self._u32.SetWindowPos(
                    hwnd, HWND_TOPMOST, 0, 0, 0, 0, swp_flags
                ))
                self._last_swp_err = 0 if self._visible else int(ctypes.get_last_error() or 0)
                if self._visible and is_real:
                    try:
                        ex = win32gui.GetWindowLong(self._hwnd, GWL_EXSTYLE)
                        if isinstance(ex, int) and not (ex & WS_EX_TOPMOST):
                            self._u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
                            self._u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
                            self._u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
                            self._u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
                            ex_ptr = self._u32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
                            if isinstance(ex_ptr, int) and not (ex_ptr & WS_EX_TOPMOST):
                                ctypes.set_last_error(0)
                                self._u32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex_ptr | WS_EX_TOPMOST)
                                ok2 = bool(self._u32.SetWindowPos(
                                    hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                    SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE
                                    | win32con.SWP_SHOWWINDOW | SWP_FRAMECHANGED | win32con.SWP_NOOWNERZORDER
                                ))
                                self._visible = ok2
                                self._last_swp_err = 0 if ok2 else int(ctypes.get_last_error() or 0)
                    except win32gui.error:
                        pass
            else:
                # Background show preserves the verified Z-order directly above the unfocused game.
                self._visible = bool(self._u32.SetWindowPos(
                    hwnd, None, 0, 0, 0, 0, SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE
                    | win32con.SWP_NOZORDER | win32con.SWP_SHOWWINDOW
                ))
        else:
            self._u32.ShowWindow(hwnd, SW_HIDE)
            self._visible = False
        self._ui_dirty = True

    def _raise_overlay_non_activating(self, target_hwnd: int) -> None:
        """Last-resort non-activating raise above a foreground target without stealing game focus."""
        self._place_background_overlay(target_hwnd)
        hwnd = wintypes.HWND(self._hwnd)
        self._u32.SetWindowPos(
            hwnd, wintypes.HWND(0), 0, 0, 0, 0,
            SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE
            | win32con.SWP_SHOWWINDOW | win32con.SWP_NOOWNERZORDER,
        )
        try:
            if self._needs_foreground_raise(target_hwnd):
                self._u32.BringWindowToTop(hwnd)
        except Exception:
            pass

    def _needs_foreground_raise(self, target_hwnd: int) -> bool:
        try:
            target_top = bool(win32gui.GetWindowLong(target_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
            overlay_top = bool(win32gui.GetWindowLong(self._hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
            if target_top and not overlay_top:
                return True
            cur = win32gui.GetWindow(target_hwnd, win32con.GW_HWNDNEXT)
            steps = 0
            while cur and steps < 256:
                if cur == self._hwnd:
                    return True
                cur = win32gui.GetWindow(cur, win32con.GW_HWNDNEXT)
                steps += 1
            return False
        except win32gui.error:
            return False

    def _is_target_fullscreen(self, target_hwnd: int) -> bool:
        try:
            wr = win32gui.GetWindowRect(target_hwnd)
            mon = win32api.MonitorFromWindow(target_hwnd, win32con.MONITOR_DEFAULTTONEAREST)
            ml, mt, mr, mb = win32api.GetMonitorInfo(mon)["Monitor"]
            return wr[0] <= ml + 2 and wr[1] <= mt + 2 and wr[2] >= mr - 2 and wr[3] >= mb - 2
        except Exception:
            return True

    def _target_needs_topmost(self, target_hwnd: int) -> bool:
        if not self._win11:
            return True
        try:
            return bool(win32gui.GetWindowLong(target_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
        except Exception:
            return True

    def _probe_overlay_window_state(self, target_hwnd: int) -> dict[str, Any]:
        info: dict[str, Any] = {
            "win_vis": None, "above": None, "ov_top": None, "tg_top": None,
            "tg_fs": None, "fg": "unknown", "cloaked": -1, "ov_rect": None,
        }
        try:
            if self._hwnd:
                info["win_vis"] = bool(win32gui.IsWindowVisible(self._hwnd))
                info["ov_top"] = bool(win32gui.GetWindowLong(self._hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
                info["ov_rect"] = tuple(int(v) for v in win32gui.GetWindowRect(self._hwnd))
                if getattr(self, "_dwm", None) is not None:
                    cloaked = wintypes.DWORD(0)
                    hr = self._dwm.DwmGetWindowAttribute(
                        wintypes.HWND(self._hwnd), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
                    )
                    info["cloaked"] = int(cloaked.value) if hr == 0 else f"0x{hr & 0xFFFFFFFF:08X}"
            if target_hwnd:
                info["tg_top"] = bool(win32gui.GetWindowLong(target_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
                info["tg_fs"] = self._is_target_fullscreen(target_hwnd)
                if self._hwnd:
                    info["above"] = not self._needs_foreground_raise(target_hwnd)
                fg = int(win32gui.GetForegroundWindow() or 0)
                if fg == target_hwnd:
                    info["fg"] = "target"
                elif self._hwnd and fg == self._hwnd:
                    info["fg"] = "overlay"
                else:
                    info["fg"] = "other"
        except Exception:
            pass
        return info

    def _log_capture_status(self, status: tuple[str, bool, bool, str], target_hwnd: int) -> None:
        probe = self._probe_overlay_window_state(target_hwnd)
        log.info(
            "投影采集 %s foreground=%s visible=%s place=%s wda=%s present=0x%08X "
            "win_vis=%s above=%s ov_top=%s tg_top=%s tg_fs=%s fg=%s cloaked=%s swp_err=%d inst=%d blit=%s ov_rect=%s",
            *status, self._wda_excluded, self.wgc_info["present_hr"] & 0xFFFFFFFF,
            probe["win_vis"], probe["above"], probe["ov_top"], probe["tg_top"],
            probe["tg_fs"], probe["fg"], probe["cloaked"], int(getattr(self, "_last_swp_err", 0)),
            self._last_present_inst, self._last_present_blit, probe["ov_rect"],
        )

    def _present(self, gpu: D3D11GpuEngine, lock_blit: bool, instances: np.ndarray | None) -> None:
        self._last_present_inst = (
            int(len(instances)) if hasattr(instances, "__len__") else (0 if instances is None else 1)
        )
        self._last_present_blit = bool(lock_blit)
        start = time.perf_counter()
        hr = gpu.present_frame(lock_blit, instances)
        self.gpu_present_ms = round((time.perf_counter() - start) * 1000, 2)
        interval = start - self._last_present_mono
        if 0 < interval <= .5:
            fps = min(240., 1. / interval)
            self.gpu_fps_ema = round(.85*self.gpu_fps_ema + .15*fps if self.gpu_fps_ema else fps, 1)
        self._last_present_mono = start
        if hr != self.wgc_info.get("present_hr"):
            log.log(logging.WARNING if hr < 0 else logging.DEBUG,
                    "Present=0x%08X mode=%s foreground=%s visible=%s wda=%s inst=%d blit=%s",
                    hr & 0xFFFFFFFF, self.wgc_info["mode"], self.wgc_info["foreground"],
                    self._visible, self._wda_excluded, self._last_present_inst, self._last_present_blit)
            self.wgc_info["present_hr"] = hr

    def _gpu_thread_main(self) -> None:
        gpu: D3D11GpuEngine | None = None
        try:
            self._hwnd = self._create_dcomp_hwnd()
            # Only duplicate the desktop when the HWND was successfully excluded.
            gpu = D3D11GpuEngine(desktop_duplication=self._wda_excluded)
            self.gpu_adapter_name = gpu.adapter_name
            self.gpu_vram_mb = gpu.vram_mb
            wgc = None
            if self._window_capture:
                try:
                    wgc = gpu.wgc
                except (OSError, AttributeError) as exc:
                    log.warning("WGC 初始化失败，改用 PrintWindow (%s)", type(exc).__name__)
            gpu.bind_hwnd(self._hwnd, 1920, 1080)
            self.wgc_info = {
                "mode": "standby", "foreground": False, "overlay_visible": False, "target_hwnd": 0,
                "win11": self._win11, "allow_capture": self.allow_capture,
                "wda_excluded": self._wda_excluded, "wda_runtime_switches": self._wda_runtime_switches,
                "available": bool(wgc and wgc.available), "borderless": False, "pool_size": (0, 0),
                "last_hr": "0x0", "dupl_ready": gpu.dupl_available, "dupl": dict(gpu.dupl_stats),
                "fallback_frames": 0,
            }
            self._present(gpu, False, None)
            baker = GpuSpriteBaker(gpu.atlas)
            log.info("投影初始化 win11=%s WGC=%s DXGI=%s WDA=%s adapter=%s", self._win11,
                     self.wgc_info["available"], gpu.dupl_available, self._wda_excluded,
                     self.gpu_adapter_name)
        except Exception as exc:
            log.exception("D3D11 投影初始化失败")
            self.init_error = str(exc)
            if self._hwnd:
                self._u32.DestroyWindow(wintypes.HWND(self._hwnd))
                self._hwnd = 0
            if gpu is not None:
                gpu.close()
            self._ready_evt.set()
            return

        self._ready_evt.set()
        last_state_ver = last_gps_ver = -1
        last_mode = "idle"
        last_overworld_probe_ts = last_anim_present_mono = 0.0
        was_locked_blit = False
        was_foreground = None
        dupl_ever_ok = bool(gpu.dupl_available)
        dupl_unavail_streak = 0
        capture_status = None
        next_status_log = 0.0
        fg_topmost_sticky = False
        next_fg_retry_mono = 0.0
        next_vision_mono = 0.
        last_compass = (StarCompassState(), None)
        last_base_key = None
        last_overworld_instances = None
        session = diagnostics.current()

        try:
            while self._running:
                t_loop0 = time.perf_counter()
                self._pump_messages()
                found = self.engine.capture.find_target_window() if self.db.overlay_enabled else None
                if found and self._last_target_hwnd and found[0] != self._last_target_hwnd:
                    # No pose, locked texture or input state may cross target bindings.
                    if wgc is not None:
                        wgc.stop_session()
                    self._present(gpu, False, None)
                    self.engine.set_capture_idle()
                    self._apply_input_requests(False)
                    was_locked_blit, last_mode, was_foreground = False, "idle", None
                if found:
                    self._last_target_hwnd = found[0]
                vp_info = self._extract_target_viewport_rect(found[0]) if found else None
                if vp_info and vp_info[1]:
                    self._poll_foreground_hotkeys()
                    if self._apply_input_requests(True):
                        vp_info = self._extract_target_viewport_rect(found[0])
                if not vp_info or not vp_info[1]:
                    self._apply_input_requests(False)

                if found is None or vp_info is None:
                    self._compass_smoother.update(StarCompassState(), t_loop0)
                    self._center_alert.reset()
                    if self._visible or was_locked_blit:
                        self._present(gpu, False, None)
                        self._set_overlay_visible(False)
                    if wgc is not None and wgc.target_hwnd:
                        wgc.stop_session()
                    self.wgc_info.update(mode="idle", foreground=False, overlay_visible=False,
                                         target_hwnd=0, pool_size=(0, 0), borderless=False)
                    if session and session.window[0]:
                        session.binding(0, None)
                    self.engine.set_capture_idle()
                    was_locked_blit, last_mode, was_foreground = False, "idle", None
                    time.sleep(0.035)
                    continue

                target_hwnd, target_title = found
                vp_rect, is_fg, _ = vp_info
                vx, vy, vw, vh = vp_rect
                if session:
                    session.binding(target_hwnd, self.engine.capture.client_rect)

                focus_changed = is_fg != was_foreground
                if focus_changed and not is_fg:
                    self._set_overlay_visible(False)
                if focus_changed or vp_rect != self._cur_rect:
                    if was_locked_blit:
                        self._present(gpu, False, None)
                        was_locked_blit = False
                    self._ui_dirty = True
                was_foreground = is_fg
                aligned = True
                if vp_rect != self._cur_rect:
                    aligned = bool(self._u32.SetWindowPos(
                        wintypes.HWND(self._hwnd), None, vx, vy, vw, vh,
                        SWP_NOACTIVATE | win32con.SWP_NOZORDER
                    ))
                    if aligned:
                        self._cur_rect = vp_rect
                        gpu.resize_swapchain(vw, vh)

                place_mode = "bg_sameband"
                if is_fg:
                    if self._target_needs_topmost(target_hwnd):
                        need_raise = focus_changed or not self._visible or (
                            t_loop0 >= next_fg_retry_mono and self._needs_foreground_raise(target_hwnd)
                        )
                        if aligned and need_raise:
                            self._set_overlay_visible(True, topmost=True, reset_surface=focus_changed)
                            if self._visible and self._needs_foreground_raise(target_hwnd):
                                self._raise_overlay_non_activating(target_hwnd)
                                next_fg_retry_mono = t_loop0 + 0.25
                            else:
                                next_fg_retry_mono = 0.0
                            gpu.commit_composition()
                        elif not aligned:
                            self._set_overlay_visible(False)
                        place_mode = "fg_topmost"
                    else:
                        if focus_changed:
                            fg_topmost_sticky = False
                            next_fg_retry_mono = 0.0
                        if not aligned:
                            self._set_overlay_visible(False)
                            fg_topmost_sticky = False
                            place_mode = "fg_unaligned"
                        elif fg_topmost_sticky:
                            # Already promoted above this foreground target; do NOT demote back to NOTOPMOST
                            # on the next frame (which previously caused a 165Hz demote/promote fight).
                            need_retry = not self._visible or (
                                t_loop0 >= next_fg_retry_mono and self._needs_foreground_raise(target_hwnd)
                            )
                            if need_retry:
                                self._set_overlay_visible(True, topmost=True, reset_surface=False)
                                if self._visible and self._needs_foreground_raise(target_hwnd):
                                    self._raise_overlay_non_activating(target_hwnd)
                                    next_fg_retry_mono = t_loop0 + 0.25
                                else:
                                    next_fg_retry_mono = 0.0
                                gpu.commit_composition()
                            place_mode = "fg_topmost_fallback"
                        else:
                            # Foreground same-band placement: only require being above the target,
                            # not strictly adjacent (IME/system helper windows may sit in between).
                            need_place = focus_changed or not self._visible or self._needs_foreground_raise(target_hwnd)
                            if need_place:
                                self._place_background_overlay(target_hwnd)
                                if self._needs_foreground_raise(target_hwnd):
                                    self._u32.SetWindowPos(
                                        wintypes.HWND(self._hwnd), wintypes.HWND(0), 0, 0, 0, 0,
                                        SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE
                                        | win32con.SWP_SHOWWINDOW | win32con.SWP_NOOWNERZORDER,
                                    )
                            if not self._needs_foreground_raise(target_hwnd):
                                was_vis = self._visible
                                self._set_overlay_visible(True, topmost=False)
                                if focus_changed or not was_vis:
                                    gpu.commit_composition()
                                place_mode = "fg_sameband"
                            else:
                                self._set_overlay_visible(True, topmost=True, reset_surface=focus_changed)
                                if self._visible and self._needs_foreground_raise(target_hwnd):
                                    self._raise_overlay_non_activating(target_hwnd)
                                    next_fg_retry_mono = t_loop0 + 0.25
                                else:
                                    next_fg_retry_mono = 0.0
                                gpu.commit_composition()
                                fg_topmost_sticky = True
                                place_mode = "fg_topmost_fallback"
                else:
                    fg_topmost_sticky = False
                    aligned = aligned and self._place_background_overlay(target_hwnd)
                    was_vis = self._visible
                    self._set_overlay_visible(aligned)
                    if aligned and (focus_changed or not was_vis):
                        gpu.commit_composition()
                    place_mode = "bg_sameband"

                t_cap0 = time.perf_counter()
                acq = "unavailable"
                cap_tag = "window_printwindow"
                cpu_capture = None
                # Fill the intervals between vision samples with render-only
                # frames. These use cached GPS rows and never acquire or run CV.
                render_only = (last_mode == "overworld" and self._compass_smoother.moving
                               and t_loop0 < next_vision_mono and not self._ui_dirty and self._visible)
                if render_only:
                    acq, cap_tag = "timeout", self.wgc_info["mode"]
                elif wgc is not None:
                    try:
                        acq = wgc.acquire_window_viewport(target_hwnd, vp_rect)
                    except OSError:
                        acq = "unavailable"
                    if acq in ("new_frame", "timeout"):
                        cap_tag = "wgc_vram_borderless" if wgc.borderless else "wgc_window"
                    elif wgc.target_hwnd:
                        wgc.stop_session()
                elif is_fg and self._wda_excluded:
                    acq = gpu.acquire_duplication_viewport(
                        vp_rect, timeout_ms=1 if self._compass_smoother.moving else 8, target_hwnd=target_hwnd)
                    cap_tag = "dxgi_dupl_borderless"
                    if acq == "unavailable":
                        dupl_unavail_streak += 1
                        if dupl_ever_ok or dupl_unavail_streak < 15:
                            cap_tag = "dxgi_recovering"
                        else:
                            cap_tag = "window_printwindow"
                    elif acq != "stale":
                        dupl_ever_ok, dupl_unavail_streak = True, 0

                if cap_tag == "window_printwindow" and not render_only:
                    cpu_capture = self.engine.capture.capture_viewport(window_only=True)
                    if cpu_capture is not None:
                        if cpu_capture[2] == target_hwnd and cpu_capture[1] == vp_rect:
                            acq = "new_frame"
                        else:
                            acq = "stale"

                self.wgc_info.update(
                    mode=cap_tag, foreground=is_fg, overlay_visible=self._visible, target_hwnd=target_hwnd,
                    place_mode=place_mode,
                    dupl_ready=gpu.dupl_available, dupl=dict(gpu.dupl_stats),
                    borderless=bool(wgc and wgc.borderless), pool_size=wgc.pool_size if wgc else (0, 0),
                    last_hr=f"0x{wgc.last_hr & 0xFFFFFFFF:08X}" if wgc else gpu.dupl_stats["last_hr"],
                )
                status = (cap_tag, is_fg, self._visible, place_mode)
                should_log_status = status != capture_status and t_loop0 >= next_status_log

                # A blocking capture can span a rebind, resize or focus change.
                if (acq == "stale" or not self.engine.capture.binding_current()
                        or not current_client(target_hwnd, vp_rect, self._hwnd, require_foreground=is_fg)):
                    self._present(gpu, False, None)
                    was_locked_blit = False
                    last_overworld_instances = None
                    last_base_key = None
                    if should_log_status:
                        capture_status = status
                        next_status_log = t_loop0 + 1.0
                        self._log_capture_status(status, target_hwnd)
                    continue

                cur_gps_ver = self.gps.gps_version if self.gps is not None else 0
                if was_locked_blit and not self.db.overlay_bigmap_enabled:
                    self._present(gpu, False, None)
                    was_locked_blit = False
                if acq == "new_frame":
                    if cpu_capture is None:
                        now_wall = time.time()
                        want_probes = (last_mode == "overworld") and ((now_wall - last_overworld_probe_ts) >= 0.26)
                        if want_probes:
                            last_overworld_probe_ts = now_wall
                        used_fast_mm = (last_mode == "big_map") and (not want_probes)
                        sub_gray, mm_bgra, probes = gpu.gpu_downsample_and_read_minimap(
                            read_overworld_probes=want_probes,
                            big_map_fast_hint=used_fast_mm,
                        )
                        # If player just closed Big Map on this frame, fetch full 282x262 minimap ROI in 0.07ms so frame #1 GPS locks!
                        if used_fast_mm and detect_minimap_player_heading(mm_bgra, full_size=(vw, vh)) is not None:
                            mm_bgra, probes = gpu.gpu_read_full_minimap_roi(read_overworld_probes=True)
                            want_probes = True
                            last_overworld_probe_ts = now_wall
                        cap_ms = (time.perf_counter() - t_cap0) * 1000.0

                        pt = wintypes.POINT()
                        self._u32.GetCursorPos(ctypes.byref(pt))
                        snap = self.engine.process_gpu_frame(
                            sub_gray,
                            mm_bgra,
                            probes=probes if want_probes else None,
                            screen_rect=vp_rect,
                            hwnd=target_hwnd,
                            title=target_title,
                            cursor_xy=(int(pt.x), int(pt.y)),
                            capture_mono=t_cap0,
                            capture_ms=cap_ms,
                            capture_method=cap_tag,
                        )
                    else:
                        vp_frame, srect, thwnd, ttitle, cxy, cmono, cms, method = cpu_capture
                        snap = self.engine.process_frame(
                            vp_frame, screen_rect=srect, hwnd=thwnd, title=ttitle, cursor_xy=cxy,
                            capture_mono=cmono, capture_ms=cms, capture_method=method,
                        )
                        self.wgc_info["fallback_frames"] += 1

                    if last_mode == "big_map" and snap.mode != "big_map" and (self.interactive or self.gps_draw_mode):
                        self.interactive = self.gps_draw_mode = False
                        self._sync_gps_editing(False)
                        self._hovered_poi = None
                        self._apply_win32_passthrough(True, return_focus_hwnd=target_hwnd if is_fg else 0)

                    force_present = self._ui_dirty or last_mode != snap.mode or was_locked_blit
                    last_mode = snap.mode
                    last_state_ver = self.db.state_version
                    last_gps_ver = cur_gps_ver
                    self._ui_dirty = False
                    t_p0 = time.perf_counter()
                    compass = self._sample_hud(snap, t_p0)
                    base_key = None
                    if snap.mode == "overworld":
                        base_key = (snap.active_area_id, snap.player_known, snap.player_wx, snap.player_wz,
                                    snap.player_heading_deg, snap.minimap_cx, snap.minimap_cy, snap.minimap_ui_scale,
                                    snap.mm_1080_px_per_native, last_state_ver, cur_gps_ver,
                                    self.gps.lane_exit_marker if self.gps is not None else None, bool(snap.recent_toasts))
                    rebuild = (base_key is None or base_key != last_base_key or force_present
                               or bool(snap.recent_toasts) or self.interactive or self.gps_draw_mode)
                    # The recording mode exposes an overlay-only layer to recorders.
                    lock_blit = (self._visible and is_fg and not self.allow_capture and self.db.overlay_enabled
                                 and self.db.overlay_bigmap_enabled and snap.mode == "big_map"
                                 and snap.big_map_view is not None)
                    if self._visible and (rebuild or compass != last_compass):
                        if lock_blit and cpu_capture is not None:
                            # PrintWindow returns the same native BGRA pixels just processed by vision.
                            gpu.upload_cpu_bgra_to_viewport(cpu_capture[0])
                        inst = self._live_instances(baker, snap, float(vw), float(vh), rebuild=rebuild)
                        if (snap.mode != "overworld" or force_present
                                or not np.array_equal(inst, last_overworld_instances)):
                            self._present(gpu, lock_blit, inst)
                            last_anim_present_mono = t_p0
                        last_overworld_instances = inst if snap.mode == "overworld" else None
                        last_compass, last_base_key = compass, base_key
                    was_locked_blit = lock_blit
                    if should_log_status:
                        capture_status = status
                        next_status_log = t_loop0 + 1.0
                        self._log_capture_status(status, target_hwnd)

                    if snap.mode != "big_map":
                        if snap.mode == "overworld":
                            gps_act = bool(self.gps is not None and self.gps.get_snapshot().active)
                            target_dt = 0.016 if gps_act else 0.024
                            next_vision_mono = t_loop0 + target_dt
                            if self._compass_smoother.moving:
                                target_dt = min(target_dt, COMPASS_FRAME_S)
                        else:
                            target_dt = 0.024
                        rem_dt = target_dt - (time.perf_counter() - t_loop0)
                        if rem_dt > 0.001:
                            time.sleep(rem_dt)
                    elif cpu_capture is not None:
                        time.sleep(0.008)

                elif acq == "timeout":
                    now_t = time.perf_counter()
                    snap = self.engine.get_snapshot()
                    compass = self._sample_hud(snap, now_t)
                    open_age = (now_t - snap.big_map_open_mono) if snap.big_map_open_mono > 0 else 99.0
                    animating = bool(snap.recent_toasts) or (
                        snap.mode == "big_map" and not (self.interactive or self.gps_draw_mode) and open_age <= 2.5
                    )
                    need_anim_tick = animating and ((now_t - last_anim_present_mono) >= 0.016)
                    rebuild = (self._ui_dirty or self.db.state_version != last_state_ver
                               or cur_gps_ver != last_gps_ver or need_anim_tick)
                    compass_tick = compass != last_compass and now_t - last_anim_present_mono >= COMPASS_FRAME_S
                    if rebuild or compass_tick:
                        last_state_ver = self.db.state_version
                        last_gps_ver = cur_gps_ver
                        self._ui_dirty = False
                        if self._visible and snap.window_hwnd == target_hwnd and snap.viewport_screen_rect == vp_rect:
                            lock_blit = (is_fg and was_locked_blit and self.db.overlay_enabled
                                         and self.db.overlay_bigmap_enabled and snap.mode == "big_map"
                                         and snap.big_map_view is not None)
                            inst = self._live_instances(baker, snap, float(vw), float(vh), rebuild=rebuild)
                            self._present(gpu, lock_blit, inst)
                            last_overworld_instances = inst if snap.mode == "overworld" else None
                            last_compass = compass
                            was_locked_blit = lock_blit
                        elif self._visible:
                            self._present(gpu, False, None)
                            was_locked_blit = False
                        last_anim_present_mono = now_t
                    if render_only:
                        # Sleep to the earlier deadline without adding a second
                        # capture timeout to a six-millisecond render interval.
                        delay = min(next_vision_mono, last_anim_present_mono + COMPASS_FRAME_S) - time.perf_counter()
                        if delay > 0:
                            time.sleep(delay)
                    elif wgc is not None and not (rebuild or compass_tick):
                        # WGC polls without blocking. DXGI already waited for VSync.
                        time.sleep(0.0015)
                    if should_log_status:
                        capture_status = status
                        next_status_log = t_loop0 + 1.0
                        self._log_capture_status(status, target_hwnd)
                else:
                    if was_locked_blit and (cap_tag == "window_printwindow" or dupl_unavail_streak >= 25):
                        self._present(gpu, False, None)
                        was_locked_blit = False
                    time.sleep(0.008 if cap_tag == "window_printwindow" else 0.004)
        finally:
            try:
                self._sync_gps_editing(False)
                if self._hwnd:
                    self._custom_keys.release(self._u32)
                    self._u32.DestroyWindow(wintypes.HWND(self._hwnd))
            finally:
                self._hwnd = 0
                gpu.close()

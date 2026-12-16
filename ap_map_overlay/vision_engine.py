"""Desktop real-time vision engine for Azur Promilia:
1. Full-screen 'M' Big Map 3-DOF registration:
   - Box-filtered anti-aliased subsampling with exact pixel-center geometry (zero SIFT-to-track handoff jump).
   - Forward-backward PyrLK coarse motion prediction + 16-anchor NCC peak-margin matching + 3-round screen-space Huber IRLS.
   - Focal-point-preserving Hysteresis Deadzone Lock (0.000 px stationary jitter) + adaptive 1-Euro Filter (120+ FPS silky drag/zoom).
   - Automatic right-side native game detail drawer occlusion detection for seamless HUD clipping.
2. Overworld Minimap localization & calibrated 246x246 tri-state auto-verification with global 1-to-1 blob assignment & undo suppression.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import ctypes
from ctypes import wintypes
import logging
import math
import os
import threading
import time
from typing import Any, Callable

import cv2
import numpy as np
import win32gui
import win32process
import win32ui

from . import diagnostics
from .database import AreaAtlas, MapDatabase, PoiEntry, RAW_APBM_DIR
from .app_meta import APP_NAME, OVERLAY_TITLE
from .gps_router import GpsNavigator
from .star_compass import StarCompass, StarCompassState
from .modules import sweep_footprint
from .raw_input_atw import AsyncTimewarpEngine

log = logging.getLogger(__name__)

# Prevent OpenCV 24-thread spinlock overhead on <2ms micro-kernels
cv2.setNumThreads(1)


def _terrain_bandpass(gray_f32: np.ndarray) -> np.ndarray:
    smooth = cv2.GaussianBlur(gray_f32, (0, 0), 1.4)
    detail = smooth - cv2.GaussianBlur(smooth, (0, 0), 5.0)
    denom = np.sqrt(cv2.GaussianBlur(detail * detail, (0, 0), 7.0) + 1.0)
    return np.clip(detail / denom, -2.0, 2.0)


def _build_minimap_chevrons() -> np.ndarray:
    angles = np.radians(np.arange(0, 360, 2))[:, None, None]
    dy, dx = np.mgrid[-9:10, -9:10]
    forward = dx * np.sin(angles) - dy * np.cos(angles)
    side = np.abs(dx * np.cos(angles) + dy * np.sin(angles))
    return (forward <= 8.0 - 2.2 * side) & (forward >= -1.1 - 0.75 * side)


def _build_bigmap_arrow_shapes() -> np.ndarray:
    angles = np.deg2rad(np.arange(360))
    dy, dx = np.mgrid[-19:20, -19:20]
    along = np.sin(angles)[:, None, None] * dx - np.cos(angles)[:, None, None] * dy
    across = np.abs(np.cos(angles)[:, None, None] * dx + np.sin(angles)[:, None, None] * dy)
    return (along <= 16.0 - 2.12 * across) & (along >= -2.2 - 0.64 * across) & (across <= 11.7)


_MINIMAP_CHEVRONS = _build_minimap_chevrons()
_BIGMAP_ARROWS = _build_bigmap_arrow_shapes()


def _probe_minimap_arrow_at(
    frame_bgr: np.ndarray,
    cx_est: float,
    cy_est: float,
    u_scale: float,
    *,
    min_iou: float = 0.56,
) -> tuple[float, float, float, float] | None:
    """Check one candidate 37*u_scale square around (cx_est, cy_est); returns (heading_deg, cx, cy, u_scale)."""
    half = 18.5 * u_scale
    x0, x1 = round(cx_est - half), round(cx_est + half)
    y0, y1 = round(cy_est - half), round(cy_est + half)
    if x0 < 0 or y0 < 0 or y1 > frame_bgr.shape[0] or x1 > frame_bgr.shape[1] or (x1 - x0) < 12 or (y1 - y0) < 12:
        return None
    crop = frame_bgr[y0:y1, x0:x1, :3]
    if crop.size == 0:
        return None
    hsv = cv2.cvtColor(cv2.resize(crop, (37, 37), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2HSV)
    ink = cv2.inRange(hsv, (8, 76, 203), (29, 255, 255))
    _, labels, stats, centers = cv2.connectedComponentsWithStats(ink)
    candidates = [
        i
        for i in range(1, len(stats))
        if 26 <= stats[i, 4] <= 95 and math.dist(centers[i], (18.0, 18.0)) < 4.5
    ]
    if len(candidates) != 1:
        return None
    idx = candidates[0]
    cx, cy = np.rint(centers[idx]).astype(int)
    if cx < 9 or cy < 9 or cx + 10 > 37 or cy + 10 > 37:
        return None
    body = labels[cy - 9 : cy + 10, cx - 9 : cx + 10] == idx
    inter = (_MINIMAP_CHEVRONS & body).sum(axis=(1, 2))
    scores = inter / (_MINIMAP_CHEVRONS.sum(axis=(1, 2)) + body.sum() - inter + 1e-6)
    for j in range(1, len(stats)):
        if stats[j, 4] <= 7 and 3.0 <= math.dist(centers[idx], centers[j]) <= 7.5:
            dx, dy = centers[idx] - centers[j]
            bearing = math.degrees(math.atan2(dx, -dy))
            scores = scores + 0.10 * np.cos(np.radians(np.arange(0, 360, 2) - bearing))
    best = int(scores.argmax())
    if float(scores[best]) < min_iou:
        return None
    real_cx = x0 + (float(centers[idx][0]) + 0.5) * ((x1 - x0) / 37.0)
    real_cy = y0 + (float(centers[idx][1]) + 0.5) * ((y1 - y0) / 37.0)
    return float(2 * best), real_cx, real_cy, float(u_scale)


def _wide_search_minimap_arrow(
    frame_bgr: np.ndarray,
    full_w: int,
    full_h: int,
    u_scale: float,
) -> tuple[float, float, float, float] | None:
    """Fallback top-left search for non-16:9 aspect ratios (16:10 / 21:9 / custom HUD margins)."""
    u_min = min(full_w / 1920.0, full_h / 1080.0)
    u_max = max(full_w / 1920.0, full_h / 1080.0)
    pad_x = max(0.0, (full_w - full_h * (16.0 / 9.0)) * 0.5)
    rx0 = max(0, round(45.0 * u_min))
    ry0 = max(0, round(40.0 * u_min))
    rx1 = min(frame_bgr.shape[1], round(pad_x + 260.0 * u_max))
    ry1 = min(frame_bgr.shape[0], round(240.0 * u_max))
    if rx1 - rx0 < 40 or ry1 - ry0 < 40:
        return None
    roi = frame_bgr[ry0:ry1, rx0:rx1, :3]
    rw = max(24, round((rx1 - rx0) / max(0.25, u_scale)))
    rh = max(24, round((ry1 - ry0) / max(0.25, u_scale)))
    scaled = cv2.resize(roi, (rw, rh), interpolation=cv2.INTER_AREA if u_scale >= 1.0 else cv2.INTER_LINEAR)
    hsv = cv2.cvtColor(scaled, cv2.COLOR_BGR2HSV)
    ink = cv2.inRange(hsv, (8, 76, 203), (29, 255, 255))
    _, labels, stats, centers = cv2.connectedComponentsWithStats(ink)
    hits: list[tuple[float, float, float, float]] = []
    for i in range(1, len(stats)):
        if not (24 <= stats[i, 4] <= 105):
            continue
        cx, cy = np.rint(centers[i]).astype(int)
        if cx < 9 or cy < 9 or cx + 10 > rw or cy + 10 > rh:
            continue
        body = labels[cy - 9 : cy + 10, cx - 9 : cx + 10] == i
        inter = (_MINIMAP_CHEVRONS & body).sum(axis=(1, 2))
        scores = inter / (_MINIMAP_CHEVRONS.sum(axis=(1, 2)) + body.sum() - inter + 1e-6)
        best = int(scores.argmax())
        sc = float(scores[best])
        if sc < 0.62:
            continue
        real_cx = rx0 + (float(centers[i][0]) + 0.5) * ((rx1 - rx0) / float(rw))
        real_cy = ry0 + (float(centers[i][1]) + 0.5) * ((ry1 - ry0) / float(rh))
        # Confirm via exact centered probe at the discovered coordinates
        refined = _probe_minimap_arrow_at(frame_bgr, real_cx, real_cy, u_scale, min_iou=0.60)
        if refined is not None:
            hits.append(refined)
    return hits[0] if len(hits) == 1 else None


def locate_minimap_player_arrow(
    frame_bgr: np.ndarray,
    full_size: tuple[int, int] | None = None,
    *,
    hint: tuple[float, float, float] | None = None,
) -> tuple[float, float, float, float] | None:
    """Locate the overworld minimap gold chevron across 16:9, 16:10, 21:9 & ultrawide resolutions.
    Returns (heading_deg, cx, cy, ui_scale) in viewport pixel coordinates, or None.
    """
    if full_size is not None:
        w, h = full_size
    else:
        h, w = frame_bgr.shape[:2]
    if h < 200 or w < 320:
        return None

    ratio = w / float(h)
    u_w = w / 1920.0
    u_h = h / 1080.0
    if abs(ratio - (16.0 / 9.0)) <= 0.025:
        return _probe_minimap_arrow_at(frame_bgr, 145.5 * u_w, 123.5 * u_h, u_h)

    # Non-16:9 (16:10 laptops like 2560x1600, 21:9 ultrawide like 3440x1440, etc.)
    u_min = min(u_w, u_h)
    candidates: list[tuple[float, float, float]] = []
    if hint is not None:
        candidates.append(hint)
    # 1. Equal-aspect top-left anchor (Unity/UE Expand/Match-Min: standard on 16:10 & 21:9)
    candidates.append((145.5 * u_min, 123.5 * u_min, u_min))
    # 2. Height-matched top-left anchor
    candidates.append((145.5 * u_h, 123.5 * u_h, u_h))
    # 3. Independent X/Y stretched anchor
    candidates.append((145.5 * u_w, 123.5 * u_h, u_min))
    # 4. Ultrawide 16:9 centered HUD safe-zone anchor
    if ratio > (16.0 / 9.0) + 0.025:
        pad_x = (w - h * (16.0 / 9.0)) * 0.5
        candidates.append((pad_x + 145.5 * u_h, 123.5 * u_h, u_h))

    seen: list[tuple[float, float, float]] = []
    for cx_e, cy_e, us in candidates:
        if any(abs(cx_e - scx) < 2.0 and abs(cy_e - scy) < 2.0 and abs(us - su) < 0.02 for scx, scy, su in seen):
            continue
        seen.append((cx_e, cy_e, us))
        res = _probe_minimap_arrow_at(frame_bgr, cx_e, cy_e, us)
        if res is not None:
            return res

    # 5. Broad top-left fallback scan (handles custom HUD margins or other non-standard scaling)
    for us in (u_min, u_h) if abs(u_min - u_h) > 0.02 else (u_min,):
        found = _wide_search_minimap_arrow(frame_bgr, w, h, us)
        if found is not None:
            return found
    return None


def detect_minimap_player_heading(
    frame_bgr: np.ndarray, full_size: tuple[int, int] | None = None
) -> float | None:
    """Return player heading (0..360 deg) if and only if the overworld minimap gold chevron is visible."""
    res = locate_minimap_player_arrow(frame_bgr, full_size=full_size)
    return res[0] if res is not None else None


def detect_bigmap_player_arrow(frame_bgr: np.ndarray) -> tuple[float, float, float] | None:
    """Locate player's gold arrow on the open 'M' big map: returns (screen_x, screen_y, yaw_deg)."""
    h, w = frame_bgr.shape[:2]
    unit = h / 1080.0
    hsv = cv2.cvtColor(frame_bgr[:, :, :3], cv2.COLOR_BGR2HSV)
    gold = cv2.inRange(hsv, (12, 55, 234), (28, 255, 255))
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(gold)
    angles = np.deg2rad(np.arange(360))
    dark = cv2.erode(hsv[:, :, 2], np.ones((3, 3), np.uint8))
    candidates: list[tuple[float, float, float]] = []

    for index in range(1, count):
        _, _, bw, bh, area = stats[index]
        if not (140 * unit**2 <= area <= 325 * unit**2 and 16 * unit <= min(bw, bh) <= max(bw, bh) <= 37 * unit):
            continue
        cx, cy = centroids[index]
        radius = round(19 * unit)
        x, y = round(cx), round(cy)
        if min(x, y) < radius or x + radius >= w or y + radius >= h:
            continue
        block = labels[y - radius : y + radius + 1, x - radius : x + radius + 1]
        comp = cv2.resize(np.uint8(block == index), (39, 39), interpolation=cv2.INTER_NEAREST).astype(bool)
        inter = (_BIGMAP_ARROWS & comp).sum(axis=(1, 2))
        scores = inter / (_BIGMAP_ARROWS.sum(axis=(1, 2)) + comp.sum() - inter + 1e-6)
        tail_x = np.clip(np.rint(cx - 10 * unit * np.sin(angles)).astype(int), 0, w - 1)
        tail_y = np.clip(np.rint(cy + 10 * unit * np.cos(angles)).astype(int), 0, h - 1)
        scores[dark[tail_y, tail_x] > 195] = 0
        yaw = int(scores.argmax())
        if float(scores[yaw]) < 0.58:
            continue
        theta = math.radians(yaw)
        sx = round(cx - 10 * unit * math.sin(theta))
        sy = round(cy + 10 * unit * math.cos(theta))
        r = max(2, round(5 * unit))
        if min(sx, sy) < r or sx + r >= w or sy + r >= h:
            continue
        tail = hsv[sy - r : sy + r + 1, sx - r : sx + r + 1]
        if not np.any(tail[:, :, 2] < 172):
            continue
        px = cx + 0.5 - unit * (math.sin(theta) + 0.34 * math.cos(theta))
        py = cy + 0.5 + unit * (math.cos(theta) - 0.34 * math.sin(theta))
        candidates.append((float(px), float(py), float(yaw)))
    return candidates[0] if len(candidates) == 1 else None


@dataclass(frozen=True, slots=True)
class BigMapView:
    area_id: int
    area_name: str
    scale: float  # Native map pixels per 16:9 viewport pixel
    left: float   # Native map pixel X at viewport X=0
    top: float    # Native map pixel Y at viewport Y=0
    inliers: int
    residual_px: float
    is_moving: bool = False
    right_panel_occluded: bool = False

    def viewport_to_native(self, vx: float, vy: float) -> tuple[float, float]:
        return self.left + vx * self.scale, self.top + vy * self.scale

    def native_to_viewport(self, npx: float, npy: float) -> tuple[float, float]:
        return (npx - self.left) / self.scale, (npy - self.top) / self.scale


@dataclass(frozen=True, slots=True)
class VisionSnapshot:
    frame_id: int = 0
    timestamp: float = 0.0
    capture_mono: float = 0.0
    capture_ms: float = 0.0
    track_ms: float = 0.0
    capture_method: str = "none"
    window_found: bool = False
    window_title: str = ""
    window_hwnd: int = 0
    viewport_screen_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
    mode: str = "idle"  # "idle" | "overworld" | "big_map"
    active_area_id: int = 100000
    active_area_name: str = "新芽山谷"
    player_known: bool = False
    player_wx: float = 0.0
    player_wz: float = 0.0
    player_npx: float = 4096.0
    player_npy: float = 4096.0
    player_z7x: float = 4096.0
    player_z7y: float = 4096.0
    player_heading_deg: float = 0.0
    minimap_confidence: float = 0.0
    mm_1080_px_per_native: float = 0.0
    minimap_cx: float = 0.0
    minimap_cy: float = 0.0
    minimap_ui_scale: float = 0.0
    big_map_view: BigMapView | None = None
    big_map_open_mono: float = 0.0
    capture_cursor_xy: tuple[int, int] = (0, 0)
    big_map_hold_frame: bool = False
    recent_toasts: tuple[dict[str, Any], ...] = ()
    nearby_candidates: tuple[dict[str, Any], ...] = ()
    star_compass: StarCompassState = StarCompassState()


class _OneEuroScalar:
    """Casiez et al. (CHI 2012) adaptive low-pass filter: jitter-free when slow, zero-lag when fast."""

    __slots__ = ("min_cutoff", "beta", "d_cutoff", "_x", "_dx", "_initialized")

    def __init__(self, min_cutoff: float = 2.4, beta: float = 0.55, d_cutoff: float = 1.2) -> None:
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self._x = 0.0
        self._dx = 0.0
        self._initialized = False

    def reset(self, value: float = 0.0) -> None:
        self._x = value
        self._dx = 0.0
        self._initialized = True

    @staticmethod
    def _alpha(cutoff: float, dt: float) -> float:
        tau = 1.0 / (2.0 * math.pi * max(1e-4, cutoff))
        return 1.0 / (1.0 + tau / max(1e-4, dt))

    def step(self, value: float, dt: float) -> float:
        if not self._initialized:
            self.reset(value)
            return value
        raw_dx = (value - self._x) / dt
        a_d = self._alpha(self.d_cutoff, dt)
        self._dx = a_d * raw_dx + (1.0 - a_d) * self._dx
        cutoff = self.min_cutoff + self.beta * abs(self._dx)
        a = self._alpha(cutoff, dt)
        self._x = a * value + (1.0 - a) * self._x
        return self._x


def max_screen_corner_delta_px(va: BigMapView, vb: BigMapView, vw: float, vh: float) -> float:
    """Maximum Euclidean screen-pixel displacement between two views across center and 4 inset corners."""
    if va.left == vb.left and va.top == vb.top and va.scale == vb.scale:
        return 0.0
    max_d = 0.0
    for u, v in ((0.5, 0.5), (0.10, 0.10), (0.90, 0.10), (0.10, 0.90), (0.90, 0.90)):
        sx = u * vw
        sy = v * vh
        nx, ny = va.viewport_to_native(sx, sy)
        bx, by = vb.native_to_viewport(nx, ny)
        d = math.hypot(bx - sx, by - sy)
        if d > max_d:
            max_d = d
    return max_d


class _BigMapPoseStabilizer:
    """Subpixel Zero-Staircase + Anti-HEVC-Noise Deadzone Lock:
    - Stationary (LOCKED): 0.0000 px rock-solid hold against capture noise & animated UI pulses (<0.85 px),
      while unlocking early (~0.62 px) on 3 consecutive monotonic same-direction micro-drag steps!
    - Moving (MOVING): 0.0 ms phase-lag 1:1 subpixel pass-through; never re-latches mid-drag (requires 10 frames <0.24 px span).
    """

    UNLOCK_DELTA_PX = 0.85
    UNLOCK_TREND_PX = 0.62
    UNLOCK_SCALE_REL = 0.0045
    RELATCH_STEP_PX = 0.14
    RELATCH_SPAN_PX = 0.24
    RELATCH_WINDOW = 10

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._locked: bool = True
        self._lock_view: BigMapView | None = None
        self._disp_view: BigMapView | None = None
        self._last_vp: tuple[int, int] = (0, 0)
        self._last_mono: float = 0.0
        self._raw_hist: list[BigMapView] = []

    def update(self, raw: BigMapView, vw: int, vh: int, mono_now: float) -> BigMapView:
        vp = (vw, vh)
        if (
            self._lock_view is None
            or self._disp_view is None
            or raw.area_id != self._disp_view.area_id
            or vp != self._last_vp
            or (mono_now - self._last_mono) > 0.65
        ):
            locked_init = replace(raw, is_moving=False)
            self._locked = True
            self._lock_view = locked_init
            self._disp_view = locked_init
            self._last_vp = vp
            self._last_mono = mono_now
            self._raw_hist = [raw]
            return locked_init

        self._last_mono = mono_now
        fw, fh = float(vw), float(vh)

        self._raw_hist.append(raw)
        if len(self._raw_hist) > self.RELATCH_WINDOW:
            self._raw_hist.pop(0)

        if self._locked:
            drift_px = max_screen_corner_delta_px(raw, self._lock_view, fw, fh)
            scale_rel = abs(math.log(max(1e-4, raw.scale) / max(1e-4, self._lock_view.scale)))
            trend_unlock = False
            if drift_px >= self.UNLOCK_TREND_PX and len(self._raw_hist) >= 3:
                v_a, v_b, v_c = self._raw_hist[-3], self._raw_hist[-2], self._raw_hist[-1]
                inv_sc = 1.0 / max(1e-4, self._lock_view.scale)
                dx1, dy1 = (v_b.left - v_a.left) * inv_sc, (v_b.top - v_a.top) * inv_sc
                dx2, dy2 = (v_c.left - v_b.left) * inv_sc, (v_c.top - v_b.top) * inv_sc
                s1, s2 = math.hypot(dx1, dy1), math.hypot(dx2, dy2)
                if s1 >= 0.14 and s2 >= 0.14 and (dx1 * dx2 + dy1 * dy2) / (s1 * s2) >= 0.82:
                    d_a = max_screen_corner_delta_px(v_a, self._lock_view, fw, fh)
                    d_b = max_screen_corner_delta_px(v_b, self._lock_view, fw, fh)
                    if drift_px > d_b > d_a:
                        trend_unlock = True

            if drift_px < self.UNLOCK_DELTA_PX and scale_rel < self.UNLOCK_SCALE_REL and not trend_unlock:
                if raw.right_panel_occluded != self._lock_view.right_panel_occluded:
                    self._lock_view = replace(self._lock_view, right_panel_occluded=raw.right_panel_occluded)
                self._disp_view = self._lock_view
                return self._lock_view
            self._locked = False

        # ZERO-LAG 1:1 DIRECT PASS-THROUGH WHILE MOVING (eliminates all low-pass filter rubber-band trail!)
        moving_view = replace(raw, is_moving=True)

        if len(self._raw_hist) >= self.RELATCH_WINDOW:
            max_step = max(
                max_screen_corner_delta_px(self._raw_hist[i], self._raw_hist[i - 1], fw, fh)
                for i in range(1, len(self._raw_hist))
            )
            total_span = max_screen_corner_delta_px(self._raw_hist[-1], self._raw_hist[0], fw, fh)
            if max_step < self.RELATCH_STEP_PX and total_span < self.RELATCH_SPAN_PX:
                latched = replace(raw, is_moving=False)
                self._locked = True
                self._lock_view = latched
                self._disp_view = latched
                return latched

        self._disp_view = moving_view
        return moving_view


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _PersistentDIBBuffer:
    """Zero-copy persistent 32-bit Top-Down Win32 DIBSection mapped directly into a NumPy BGRA view.
    Eliminates 25.8 MB per-frame GetBitmapBits + BGR copy overhead at 2560x1440!
    """

    def __init__(self) -> None:
        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        self._g32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self._u32.GetDC.argtypes = [wintypes.HWND]
        self._u32.GetDC.restype = wintypes.HDC
        self._u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self._u32.ReleaseDC.restype = ctypes.c_int
        self._g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self._g32.CreateCompatibleDC.restype = wintypes.HDC
        self._g32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(_BITMAPINFOHEADER),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        self._g32.CreateDIBSection.restype = wintypes.HBITMAP
        self._g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self._g32.SelectObject.restype = wintypes.HGDIOBJ
        self._g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self._g32.DeleteObject.restype = wintypes.BOOL
        self._g32.DeleteDC.argtypes = [wintypes.HDC]
        self._g32.DeleteDC.restype = wintypes.BOOL
        self._g32.BitBlt.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        self._g32.BitBlt.restype = wintypes.BOOL

        self.w: int = 0
        self.h: int = 0
        self.mem_dc: Any = None
        self.hbmp: Any = None
        self.old_obj: Any = None
        self.arr: np.ndarray | None = None

    def ensure(self, w: int, h: int) -> tuple[Any, np.ndarray] | None:
        if self.arr is not None and self.w == w and self.h == h and self.mem_dc:
            return self.mem_dc, self.arr
        self.release()
        ref_dc = self._u32.GetDC(None)
        if not ref_dc:
            return None
        try:
            mdc = self._g32.CreateCompatibleDC(ref_dc)
            if not mdc:
                return None
            bmi = _BITMAPINFOHEADER(ctypes.sizeof(_BITMAPINFOHEADER), w, -h, 1, 32, 0, w * h * 4, 0, 0, 0, 0)
            bits = ctypes.c_void_p()
            hbmp = self._g32.CreateDIBSection(ref_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
            if not hbmp or not bits.value:
                self._g32.DeleteDC(mdc)
                return None
            old = self._g32.SelectObject(mdc, hbmp)
            buf_type = ctypes.c_uint8 * (h * w * 4)
            arr = np.ctypeslib.as_array(buf_type.from_address(bits.value)).reshape((h, w, 4))
            self.w, self.h = w, h
            self.mem_dc = mdc
            self.hbmp = hbmp
            self.old_obj = old
            self.arr = arr
            return mdc, arr
        finally:
            self._u32.ReleaseDC(None, ref_dc)

    def release(self) -> None:
        if self.mem_dc and self.old_obj:
            try:
                self._g32.SelectObject(self.mem_dc, self.old_obj)
            except Exception:
                pass
        if self.hbmp:
            try:
                self._g32.DeleteObject(self.hbmp)
            except Exception:
                pass
        if self.mem_dc:
            try:
                self._g32.DeleteDC(self.mem_dc)
            except Exception:
                pass
        self.w = self.h = 0
        self.mem_dc = self.hbmp = self.old_obj = None
        self.arr = None


class DesktopGameWindowCapture:
    """Zero-copy persistent DIBSection amphibious capture engine (~1.4ms screen BitBlt + PrintWindow fallback)."""

    BROWSER_CLASSES = ("chrome_widgetwin_", "mozillawindowclass", "applicationframewindow")

    def __init__(self, db: MapDatabase | None = None) -> None:
        self.db = db
        self._binding = None
        self._manual_hwnd = self._manual_pid = 0
        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        self._u32.GetDC.argtypes = [wintypes.HWND]
        self._u32.GetDC.restype = wintypes.HDC
        self._u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self._u32.ReleaseDC.restype = ctypes.c_int
        self._u32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        self._u32.PrintWindow.restype = wintypes.BOOL
        self._dib_screen = _PersistentDIBBuffer()
        self._dib_pw = _PersistentDIBBuffer()
        self.client_rect = None
        self.last_hwnd: int = 0
        self.last_title: str = ""
        self._last_enum_mono: float = 0.0
        self._letterbox_active: bool = False

    @classmethod
    def match_priority(cls, class_name: str, title: str) -> int | None:
        name, text = class_name.casefold(), title.casefold()
        if any(browser in name for browser in cls.BROWSER_CLASSES):
            return None
        if any(word in text or word in name for word in ("moonlight", "parsec", "sunshine")):
            return 1 if os.environ.get("AP_DEV_ALLOW_STREAM") == "1" else None
        if name == "unitywndclass" and any(game in text for game in ("蓝色星原", "azurpromilia", "azur promilia")):
            return 0
        return None

    @staticmethod
    def _candidate(hwnd, *, include_minimized: bool = False):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return None
            minimized = bool(win32gui.IsIconic(hwnd))
            if minimized and not include_minimized:
                return None
            title = win32gui.GetWindowText(hwnd) or ""
            cls = win32gui.GetClassName(hwnd) or ""
            if (not title.strip() or not cls or title in (APP_NAME, OVERLAY_TITLE)
                    or cls.casefold() in {"progman", "workerw", "shell_traywnd", "shell_secondarytraywnd",
                                          "dv2controlhost", "windows.ui.core.corewindow"}
                    or win32gui.GetWindowLong(hwnd, -20) & 0x20):  # WS_EX_TRANSPARENT
                return None
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            if not pid or pid == os.getpid():
                return None
            if minimized:
                rc = win32gui.GetWindowPlacement(hwnd)[4]
                w, h = rc[2] - rc[0], rc[3] - rc[1]
            else:
                x0, y0, x1, y1 = win32gui.GetClientRect(hwnd)
                w, h = x1 - x0, y1 - y0
            if w < 640 or h < 360:
                return None
            return {"hwnd": int(hwnd), "title": title, "class_name": cls, "pid": pid,
                    "width": w, "height": h, "minimized": minimized}
        except Exception:
            return None  # A top-level window may disappear during enumeration.

    @classmethod
    def list_candidate_windows(cls, *, include_minimized: bool = False) -> list[dict]:
        result = []
        def visit(hwnd, _):
            item = cls._candidate(hwnd, include_minimized=include_minimized)
            if item:
                result.append(item)
            return True
        try:
            win32gui.EnumWindows(visit, None)
        except Exception:
            log.debug("窗口枚举中断", exc_info=True)
        if include_minimized:
            def _rank(item: dict) -> tuple[int, int]:
                hay = f"{item['title']} {item['class_name']}".casefold()
                likely = any(k in hay for k in ("parsec", "moonlight", "sunshine", "蓝色星原", "azur", "云游戏", "chrome", "edge"))
                return (0 if likely else 1, 1 if item.get("minimized") else 0)
            result.sort(key=_rank)
        return result

    @classmethod
    def capture_foreground_candidate(cls) -> dict | None:
        try:
            fg = win32gui.GetForegroundWindow()
            return cls._candidate(fg, include_minimized=False) if fg else None
        except Exception:
            return None

    def _manual_target(self, title, cls, hwnd, now):
        # The selected HWND wins over lookalikes, even while it is minimized. Only
        # a fresh session without an HWND may bind by a unique exact title/class.
        if not self._manual_hwnd:
            if hwnd:
                self._manual_hwnd = hwnd
            else:
                if now - self._last_enum_mono < .6:
                    return None
                self._last_enum_mono = now
                matches = [w for w in self.list_candidate_windows()
                           if w["class_name"] == cls and w["title"] == title]
                if len(matches) != 1:
                    return None
                self._manual_hwnd = matches[0]["hwnd"]
        item = self._candidate(self._manual_hwnd)
        if (not item or item["class_name"] != cls
                or (self._manual_pid and item["pid"] != self._manual_pid)
                or (not self._manual_pid and item["title"] != title)):
            self.last_hwnd, self.last_title, self.client_rect = 0, "", None
            return None
        self._manual_pid = item["pid"]
        self.last_hwnd, self.last_title = item["hwnd"], item["title"]
        return self.last_hwnd, self.last_title

    def binding_current(self) -> bool:
        return self.db is None or self._binding == self.db.capture_binding()

    def find_target_window(self) -> tuple[int, str] | None:
        now_mono = time.perf_counter()
        if self.db is not None:
            binding = self.db.capture_binding()
            if self._binding != binding:
                self._binding = binding
                self._manual_hwnd = self._manual_pid = self.last_hwnd = 0
                self.last_title, self.client_rect = "", None
                self._last_enum_mono, self._letterbox_active = -1.0, False
            mode, title, cls, hwnd, _ = binding
            if mode == "manual":
                return self._manual_target(title, cls, hwnd, now_mono)
        if (
            self.last_hwnd
            and (now_mono - self._last_enum_mono) < 0.60
            and win32gui.IsWindow(self.last_hwnd)
            and win32gui.IsWindowVisible(self.last_hwnd)
            and not win32gui.IsIconic(self.last_hwnd)
        ):
            return self.last_hwnd, self.last_title

        self._last_enum_mono = now_mono
        matches: list[tuple[int, int, str]] = []

        def _cb(hwnd: int, _: Any) -> None:
            if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
                return
            title = win32gui.GetWindowText(hwnd) or ""
            if not title:
                return
            priority = self.match_priority(win32gui.GetClassName(hwnd) or "", title)
            if priority is None:
                return
            try:
                rect = win32gui.GetClientRect(hwnd)
            except Exception:
                return
            cw, ch = rect[2] - rect[0], rect[3] - rect[1]
            if cw < 640 or ch < 360:
                return

            matches.append((priority, hwnd, title))

        try:
            win32gui.EnumWindows(_cb, None)
        except Exception:
            return None
        if not matches:
            self.last_hwnd = 0
            self.last_title = ""
            return None
        matches.sort(key=lambda item: item[0])
        _, hwnd, title = matches[0]
        self.last_hwnd = hwnd
        self.last_title = title
        return hwnd, title

    def _grab_via_screen_bitblt(self, sx: int, sy: int, cw: int, ch: int) -> np.ndarray | None:
        """~1.4ms zero-copy persistent DIBSection BitBlt (0 Python heap allocations!)."""
        ensured = self._dib_screen.ensure(cw, ch)
        if ensured is None:
            return None
        mdc, arr = ensured
        screen_dc = self._u32.GetDC(None)
        if not screen_dc:
            return None
        try:
            ok = self._dib_screen._g32.BitBlt(mdc, 0, 0, cw, ch, screen_dc, sx, sy, 0x00CC0020)
            if not ok:
                return None
            return arr if int(arr[::24, ::24, 1].max()) > 4 else None
        finally:
            self._u32.ReleaseDC(None, screen_dc)

    def capture_viewport(
        self, *, window_only: bool = False,
    ) -> tuple[np.ndarray, tuple[int, int, int, int], int, str, tuple[int, int], float, float, str] | None:
        """Capture the client. Window-only capture uses its own surface at native client geometry."""
        t_start = time.perf_counter()
        found = self.find_target_window()
        if not found:
            return None
        hwnd, title = found
        try:
            pt = wintypes.POINT()
            self._u32.GetCursorPos(ctypes.byref(pt))
            cursor_xy = (int(pt.x), int(pt.y))

            crect = win32gui.GetClientRect(hwnd)
            cw, ch = crect[2] - crect[0], crect[3] - crect[1]
            if cw < 640 or ch < 360:
                return None
            sx, sy = win32gui.ClientToScreen(hwnd, (0, 0))
            self.client_rect = (sx, sy, cw, ch)
            client_frame: np.ndarray | None = None
            method = "none"
            cap_mono = t_start

            if not window_only:
                fg = win32gui.GetForegroundWindow()
                if fg == hwnd or (fg and win32gui.GetWindowText(fg) == OVERLAY_TITLE):
                    client_frame = self._grab_via_screen_bitblt(sx, sy, cw, ch)
                    if client_frame is not None:
                        cap_mono = time.perf_counter()
                        method = "dib_bitblt"

            if client_frame is None:
                wrect = win32gui.GetWindowRect(hwnd)
                ww, wh = wrect[2] - wrect[0], wrect[3] - wrect[1]
                if ww >= 640 and wh >= 360:
                    off_x = max(0, sx - wrect[0])
                    off_y = max(0, sy - wrect[1])
                    ensured_pw = self._dib_pw.ensure(ww, wh)
                    if ensured_pw is not None:
                        pw_dc, pw_arr = ensured_pw
                        # Some GPU windows report success without painting any pixels.
                        pw_arr.fill(0)
                        ok = self._u32.PrintWindow(wintypes.HWND(hwnd), pw_dc, 2)
                        if ok:
                            cap_mono = time.perf_counter()
                            crop = pw_arr[off_y : off_y + ch, off_x : off_x + cw]
                            if crop.shape[:2] == (ch, cw) and float(crop[::16, ::16, 1].std()) > 2.5:
                                client_frame = crop
                                method = "dib_printwindow"

            if client_frame is None or client_frame.size == 0:
                return None

            if not self.binding_current() or win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):
                return None
            if window_only or (self.db and self.db.capture_mode == "manual"):
                vp_frame, (vx, vy, vw, vh) = client_frame, (0, 0, cw, ch)
            else:
                vp_frame, (vx, vy, vw, vh) = self._extract_16_9_viewport(client_frame)
            cap_ms = (time.perf_counter() - t_start) * 1000.0
            return vp_frame, (sx + vx, sy + vy, vw, vh), hwnd, title, cursor_xy, cap_mono, cap_ms, method
        except Exception:
            return None

    def _extract_16_9_viewport(self, client_bgr: np.ndarray) -> tuple[np.ndarray, tuple[int, int, int, int]]:
        """Strip 16:10 or 21:9 black bars with brightness hysteresis so video noise never toggles viewport geometry."""
        ch, cw = client_bgr.shape[:2]
        target_ratio = 16.0 / 9.0
        cur_ratio = cw / float(ch)
        if abs(cur_ratio - target_ratio) <= 0.025:
            self._letterbox_active = False
            return client_bgr, (0, 0, cw, ch)

        thresh = 18.5 if self._letterbox_active else 13.5
        if cur_ratio < target_ratio:
            vh = round(cw * 9.0 / 16.0)
            pad = (ch - vh) // 2
            if pad > 4:
                top_bar = client_bgr[: max(2, pad - 2), ::4, :]
                bot_bar = client_bgr[ch - max(2, pad - 2) :, ::4, :]
                if float(top_bar.mean()) < thresh and float(bot_bar.mean()) < thresh:
                    self._letterbox_active = True
                    return client_bgr[pad : pad + vh, :, :], (0, pad, cw, vh)
        else:
            vw = round(ch * 16.0 / 9.0)
            pad = (cw - vw) // 2
            if pad > 4:
                left_bar = client_bgr[::4, : max(2, pad - 2), :]
                right_bar = client_bgr[::4, cw - max(2, pad - 2) :, :]
                if float(left_bar.mean()) < thresh and float(right_bar.mean()) < thresh:
                    self._letterbox_active = True
                    return client_bgr[:, pad : pad + vw, :], (pad, 0, vw, ch)

        self._letterbox_active = False
        return client_bgr, (0, 0, cw, ch)


MoonlightWindowCapture = DesktopGameWindowCapture


class VisionEngine:
    """Coordinates Big-Map 3-DOF alignment, Minimap tracking, and tri-state auto-verification."""

    _MM_GY, _MM_GX = np.mgrid[-68:69, -68:69].astype(np.float32)
    _MM_R2 = _MM_GX**2 + _MM_GY**2
    _MM_MASK = ((_MM_R2 < 67**2) & (_MM_R2 > 21**2)).astype(np.uint8)

    _MM246_GY, _MM246_GX = np.mgrid[0:246, 0:246].astype(np.float32)
    _MM246_R = np.hypot(_MM246_GX - 123.0, _MM246_GY - 123.0)
    _MM246_DISK_MASK = ((_MM246_R >= 25.0) & (_MM246_R <= 114.5)).astype(np.uint8)

    # 9-anchor high-speed grid (6 core left/center anchors + 3 right-column game detail drawer sensors)
    _ANCHOR_GRID_UV = (
        (0.18, 0.22), (0.46, 0.22), (0.78, 0.22),
        (0.18, 0.50), (0.46, 0.50), (0.78, 0.50),
        (0.18, 0.78), (0.46, 0.78), (0.78, 0.78),
    )

    # 12-anchor dense zoom-in grid (adds 3 inner-core structural anchors when zoomed into <1.02 scale close-ups!)
    _ANCHOR_GRID_UV_ZOOM = (
        (0.18, 0.22), (0.46, 0.22), (0.78, 0.22),
        (0.32, 0.36), (0.60, 0.36),
        (0.18, 0.50), (0.46, 0.50), (0.78, 0.50),
        (0.32, 0.64),
        (0.18, 0.78), (0.46, 0.78), (0.78, 0.78),
    )

    def __init__(self, db: MapDatabase, gps: GpsNavigator | None = None, *,
                 on_special_kibo: Callable[[], None] | None = None) -> None:
        self.db = db
        self.gps = gps
        self._compass = StarCompass()
        self._compass_received_mono = time.perf_counter()
        self._on_special_kibo = on_special_kibo
        self.capture = DesktopGameWindowCapture(db)
        self._profile_revision = db.profile_revision
        self.atw = AsyncTimewarpEngine()
        self._lock = threading.RLock()
        self._frame_seq: int = 0
        self._snapshot = VisionSnapshot(frame_id=0, timestamp=time.time())

        self._reported = self._snapshot
        self._diagnostic_error_times = {}
        self._sift = cv2.SIFT_create(nfeatures=6500, contrastThreshold=0.016, enable_precise_upscale=True)
        self._query_sift = cv2.SIFT_create(nfeatures=1200, contrastThreshold=0.018, enable_precise_upscale=False)
        self._atlas_sift: dict[int, tuple[np.ndarray, cv2.FlannBasedMatcher]] = {}
        self._atlas_gray: dict[int, np.ndarray] = {}
        self._atlas_gray_hd: dict[int, np.ndarray] = {}
        self._atlas_bgr: dict[int, np.ndarray] = {}
        self._atlas_terrain: dict[int, np.ndarray] = {}
        self._atlas_terrain_cold: dict[int, tuple[np.ndarray, float]] = {}
        self._atlas_ratio: dict[int, float] = {}
        self._atlas_ratio_hd: dict[int, float] = {}
        self._coincident_poi_ids: set[str] = set()
        self._init_atlases()

        # Big-Map tracking & zero-jitter stabilization state
        self._prev_sub_gray: np.ndarray | None = None
        self._prev_sub_scale_xy: tuple[float, float] = (4.0, 4.0)
        self._prev_raw_bigmap_view: BigMapView | None = None
        self._stabilizer = _BigMapPoseStabilizer()
        self._last_bigmap_cap_mono: float = 0.0
        self._bigmap_frame_count: int = 0
        self._bigmap_open_mono: float = 0.0
        self._bigmap_lost_since_mono: float = 0.0
        self._right_drawer_streak: int = 0
        self._right_drawer_open: bool = False
        self._last_sift_probe_mono: float = 0.0
        self._last_static_recheck_mono: float = 0.0
        self.on_frame_updated: Any = None

        # Overworld minimap tracking & anti-dropout coast-hold state
        self._mm_area_id: int | None = None
        self._mm_wx: float = 0.0
        self._mm_wz: float = 0.0
        self._mm_scale: float | None = None
        self._mm_last_fix_mono: float = 0.0
        self._mm_vel_wx: float = 0.0
        self._mm_vel_wz: float = 0.0
        self._last_mm_wide_mono: float = 0.0
        self._last_mm_cold_mono: float = 0.0
        self._cold_scale_cursor: int = 0
        self._last_bigmap_hint: tuple[int, float, float, float] | None = None
        self._cold_candidate: tuple[int, float, float, float] | None = None
        self._mm_geom_hint: tuple[float, float, float] | None = None
        self._mm_geom_res: tuple[int, int] = (0, 0)

        # Auto-verification observation state & undo suppression set
        self._obs_state: dict[str, dict[str, Any]] = {}
        self._undo_suppressed_pois: set[str] = set()
        self._last_ver_pos: tuple[int, float, float, float] | None = None  # (area_id, wx, wz, ts)
        self._toasts: list[dict[str, Any]] = []

        self._running = False
        self._thread: threading.Thread | None = None

    def _init_atlases(self) -> None:
        cv2.setNumThreads(4)
        try:
            self._init_atlases_impl()
        finally:
            cv2.setNumThreads(1)

        # Identify exact-coincident auto-verify POI pairs (<1.5m apart) so quiet-pass never mis-attributes them
        for plist in self.db.auto_verify_pois_by_area.values():
            n = len(plist)
            for i in range(n):
                pi = plist[i]
                for j in range(i + 1, n):
                    pj = plist[j]
                    if math.hypot(pi.world_x - pj.world_x, pi.world_z - pj.world_z) < 1.5:
                        self._coincident_poi_ids.add(pi.id)
                        self._coincident_poi_ids.add(pj.id)

    def _init_atlases_impl(self) -> None:
        for aid, area in self.db.areas.items():
            if not area.native_ref_path.exists():
                continue
            bgr = cv2.imdecode(np.fromfile(area.native_ref_path, dtype=np.uint8), cv2.IMREAD_COLOR)
            if bgr is None:
                continue
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            self._atlas_bgr[aid] = bgr
            self._atlas_gray[aid] = gray
            self._atlas_terrain[aid] = _terrain_bandpass(gray.astype(np.float32))
            self._atlas_ratio[aid] = gray.shape[1] / float(area.projection.width)
            if aid == 200000:
                g512 = cv2.resize(gray, (512, 512), interpolation=cv2.INTER_AREA).astype(np.float32)
                self._atlas_terrain_cold[aid] = (_terrain_bandpass(g512), 512.0 / float(area.projection.width))
            else:
                self._atlas_terrain_cold[aid] = (self._atlas_terrain[aid], self._atlas_ratio[aid])

            # Load high-resolution 4096x4096 (2048x2048 for area 200000) Mipmap Level-0 atlas for zoomed-in close-ups
            # (`scale < 1.02`), eliminating 9x9 low-res blur loss-of-lock & flicker when player zooms into max detail!
            hd_gray: np.ndarray | None = None
            if aid == 200000:
                nat_200 = RAW_APBM_DIR / "maps" / "native" / "tex_minimap_200000.webp"
                if nat_200.is_file():
                    hd_gray = cv2.imdecode(np.fromfile(nat_200, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
                elif area.hd_d2_path and area.hd_d2_path.is_file():
                    full_d2 = cv2.imdecode(np.fromfile(area.hd_d2_path, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
                    if full_d2 is not None and full_d2.shape == (4096, 4096):
                        hd_gray = full_d2[1536:2560, 1536:2560].copy()
            elif area.hd_d2_path and area.hd_d2_path.is_file():
                hd_gray = cv2.imdecode(np.fromfile(area.hd_d2_path, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)

            if hd_gray is not None and hd_gray.shape[1] > gray.shape[1]:
                self._atlas_gray_hd[aid] = hd_gray
                self._atlas_ratio_hd[aid] = hd_gray.shape[1] / float(area.projection.width)

            kps, desc = self._sift.detectAndCompute(gray, None)
            if desc is not None and len(kps) >= 20:
                pts = np.float32([kp.pt for kp in kps])
                dims = np.array([area.projection.width, area.projection.height], dtype=np.float32)
                pts_native = pts.reshape(-1, 2) * dims / np.array(
                    [gray.shape[1], gray.shape[0]], dtype=np.float32
                )
                matcher = cv2.FlannBasedMatcher({"algorithm": 1, "trees": 4}, {"checks": 48})
                matcher.add([desc])
                matcher.train()
                self._atlas_sift[aid] = (pts_native, matcher)

    def _sync_profile(self) -> None:
        if self._profile_revision != self.db.profile_revision:
            self._obs_state.clear()
            self._undo_suppressed_pois.clear()
            self._last_ver_pos = None
            self._toasts.clear()
            self._profile_revision = self.db.profile_revision

    def notify_undo(self, poi_id: str) -> None:
        """Suppress immediate re-verification of an undone POI until the player leaves its minimap radius."""
        with self._lock:
            self._sync_profile()
            if poi_id:
                self._undo_suppressed_pois.add(poi_id)
                self._obs_state.pop(poi_id, None)

    def start_background_loop(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="DesktopVisionLoop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def _configure_compass(self, snap: VisionSnapshot) -> bool:
        return self._compass.configure(snap, self.db.overlay_enabled and self.db.star_compass_enabled,
                                       self.db.special_kibo_radar_enabled, self.db.profile_revision,
                                       self.db.compass_revision)

    def _observe_compass(self, source: np.ndarray, now: float) -> None:
        # Called once under the frame/profile locks, never by a paint or a poll.
        snap = self._snapshot
        if not self._configure_compass(snap):
            if sweep_footprint.active(self.db):
                self.db.footprint_tracker.observe(snap, self.db.sweep_footprint_radius_m, None, now)
            return
        radar = self.db.special_kibo_radar_enabled
        recent_fix = self._compass.radar.has_recent_fix(snap, now)
        gps_active = self.gps and self.db.overlay_minimap_gps_enabled and self.gps.get_snapshot().active
        disk = None
        if recent_fix or gps_active:
            cx, cy, unit = snap.minimap_cx, snap.minimap_cy, snap.minimap_ui_scale
            r = 92 * unit
            h, w = source.shape[:2]
            # A truncated GPU ROI cannot be stretched into a valid circular minimap.
            if r > 0 and 0 <= round(cx-r) < round(cx+r) <= w and 0 <= round(cy-r) < round(cy+r) <= h:
                disk = self._extract_minimap_full_246(source, mm_geom=(cx, cy, unit))
        edge = self._compass.observe(snap, disk, now, radar_enabled=radar)
        if sweep_footprint.active(self.db):
            self.db.footprint_tracker.observe(snap, self.db.sweep_footprint_radius_m,
                                              self._compass.radar if radar else None, now)
        self._compass_received_mono = time.perf_counter()
        if edge and self._on_special_kibo is not None:
            self._on_special_kibo()

    def get_snapshot(self) -> VisionSnapshot:
        with self._lock:
            self._sync_profile()
            now = time.time()
            active_toasts = [dict(t) for t in self._toasts if now - t["ts"] <= 4.5]
            self._toasts = active_toasts
            snap = self._snapshot
            compass = StarCompassState()
            if snap.mode == "overworld":
                with self.db.profile_access():
                    if self._configure_compass(snap):
                        gps_snap = (self.gps.get_snapshot()
                                    if self.gps is not None and self.db.overlay_minimap_gps_enabled else None)
                        target = gps_snap.target if gps_snap is not None else None
                        waypoint_index = (gps_snap.active_idx + 1) if (gps_snap is not None and target is not None) else None
                        # Age the last captured observation even when WGC/DXGI times out.
                        elapsed = time.perf_counter() - self._compass_received_mono
                        compass = self._compass.snapshot(
                            snap, target, self.db.areas[snap.active_area_id].projection.scale,
                            now=self._compass.last_observation + elapsed,
                            waypoint_index=waypoint_index,
                        )
            elif self._compass.context is not None:
                self._compass.reset()
            return replace(snap, recent_toasts=tuple(active_toasts), star_compass=compass)

    def push_toast(self, title: str, detail: str, kind: str = "auto_done") -> None:
        with self._lock:
            self._sync_profile()
            now = time.time()
            self._toasts.append({
                "id": f"{now:.3f}_{len(self._toasts)}",
                "ts": now,
                "title": title,
                "detail": detail,
                "kind": kind,
            })
        self._emit_frame_updated()

    def _emit_frame_updated(self) -> None:
        cb = self.on_frame_updated
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def _reset_bigmap_state(self) -> None:
        self._prev_sub_gray = None
        self._prev_raw_bigmap_view = None
        self._last_coarse_pan_view: BigMapView | None = None
        self._stabilizer.reset()
        self.atw.reset()
        self._last_bigmap_cap_mono = 0.0
        self._bigmap_frame_count = 0
        self._bigmap_open_mono = 0.0
        self._bigmap_lost_since_mono = 0.0
        self._right_drawer_streak = 0
        self._right_drawer_open = False

    def set_capture_idle(self) -> None:
        with self._lock:
            if not self._snapshot.window_found and self._snapshot.mode == "idle":
                return
            self._reset_bigmap_state()
            self._compass.reset()
            self._obs_state.clear()
            self._last_ver_pos = self._last_bigmap_hint = self._cold_candidate = None
            self._mm_last_fix_mono = 0.0
            self._mm_area_id = self._mm_geom_hint = None
            self._frame_seq += 1
            self._snapshot = VisionSnapshot(frame_id=self._frame_seq, timestamp=time.time())
        self._report_frame(self._snapshot)
        self._emit_frame_updated()

    def _report_frame(self, snap, map_image=None, minimap_source=None):
        session = diagnostics.current()
        if session is None:
            return snap
        old = self._reported
        self._reported = snap
        rect = (self.capture.client_rect or snap.viewport_screen_rect) if snap.window_found else None
        session.binding(snap.window_hwnd, rect)
        if (old.mode == "big_map") != (snap.mode == "big_map"):
            log.info("大地图%s", "显示" if snap.mode == "big_map" else "隐藏")
        if old.mode != snap.mode or old.player_known != snap.player_known or (
                (old.minimap_confidence > 0) != (snap.minimap_confidence > 0)):
            def gps_status(frame):
                if frame.mode != "overworld" or not frame.player_known:
                    return "待定位"
                return "已定位" if frame.minimap_confidence > 0 else "短时续航"
            if gps_status(old) != gps_status(snap):
                log.info("GPS %s", gps_status(snap))
        if map_image is not None and (session.verbose or session.attach_crops):
            try:
                session.sample(snap, map_image, minimap_source, client_rect=rect)
            except Exception as error:
                self._report_error("识别诊断采样", error)
        return snap

    def _report_error(self, stage, error):
        now = time.monotonic()
        if now >= self._diagnostic_error_times.get(stage, 0):
            self._diagnostic_error_times[stage] = now + 10
            log.warning("%s失败 (%s)", stage, type(error).__name__)

    def _loop(self) -> None:
        next_deadline = time.perf_counter()
        while self._running:
            t0 = time.perf_counter()
            self.db.poll_daily_reset()
            try:
                cap = self.capture.capture_viewport() if self.db.overlay_enabled else None
                if cap is None:
                    # PrintWindow can produce no pixels for a still-bound background window.
                    target = self.capture.find_target_window() if self.db.overlay_enabled else None
                    if target is None or target[0] != self._snapshot.window_hwnd:
                        self.set_capture_idle()
            except Exception as error:
                self._report_error("窗口捕获", error)
                cap = None

            if cap is None:
                time.sleep(0.30)
                next_deadline = time.perf_counter()
                continue

            vp_frame, screen_rect, hwnd, title, cursor_xy, cap_mono, cap_ms, cap_method = cap
            if self._snapshot.window_hwnd and self._snapshot.window_hwnd != hwnd:
                self.set_capture_idle()
            prev_snap = self.get_snapshot()
            try:
                new_snap = self.process_frame(
                    vp_frame,
                    screen_rect=screen_rect,
                    hwnd=hwnd,
                    title=title,
                    cursor_xy=cursor_xy,
                    capture_mono=cap_mono,
                    capture_ms=cap_ms,
                    capture_method=cap_method,
                )
            except Exception as error:
                self._report_error("视觉匹配", error)
                time.sleep(0.05)
                next_deadline = time.perf_counter()
                continue

            if self._should_notify_ui(prev_snap, new_snap):
                self._emit_frame_updated()

            # 250 Hz ultra-fast tracking ceiling in Big Map (~4ms pacing); gentle 7 Hz in overworld
            target_dt = 0.004 if new_snap.mode == "big_map" else 0.140
            next_deadline = max(t0 + target_dt, next_deadline + target_dt)
            rem = next_deadline - time.perf_counter()
            if rem > 0.0005:
                time.sleep(rem)

    @staticmethod
    def _should_notify_ui(prev: VisionSnapshot, curr: VisionSnapshot) -> bool:
        if (
            prev.window_found != curr.window_found
            or prev.mode != curr.mode
            or prev.viewport_screen_rect != curr.viewport_screen_rect
            or prev.active_area_id != curr.active_area_id
            or len(prev.recent_toasts) != len(curr.recent_toasts)
        ):
            return True
        if curr.mode == "big_map":
            va, vb = prev.big_map_view, curr.big_map_view
            if (va is None) != (vb is None):
                return True
            if va is not None and vb is not None:
                if (
                    va.is_moving != vb.is_moving
                    or va.right_panel_occluded != vb.right_panel_occluded
                    or abs(va.left - vb.left) > 0.015
                    or abs(va.top - vb.top) > 0.015
                    or abs(va.scale - vb.scale) > 1e-5
                ):
                    return True
            # Periodically refresh during opening 2.8s so the subtle native open badge can fade out smoothly
            if (time.perf_counter() - curr.big_map_open_mono) <= 3.0:
                return True
            return False
        if curr.mode == "overworld":
            return (
                prev.player_known != curr.player_known
                or prev.star_compass != curr.star_compass
                or abs(prev.player_wx - curr.player_wx) > 0.15
                or abs(prev.player_wz - curr.player_wz) > 0.15
            )
        return False

    def _compute_mm_1080_px_per_native(self, aid: int) -> float:
        area = self.db.areas[aid]
        ratio = self._atlas_ratio.get(aid, 1.0)
        sc_1080 = self._mm_scale if self._mm_scale is not None else (0.58 * area.projection.scale * ratio)
        return round(float(ratio) / max(1e-4, float(sc_1080)), 5)

    def _advance_gps_and_emit_toast(self, aid: int, wx: float, wz: float) -> None:
        if self.gps is None or not self.db.overlay_enabled or not self.db.overlay_minimap_gps_enabled:
            return
        done_ids = set(self.db.done_map.keys())
        ev = self.gps.update_player_position(aid, wx, wz, done_poi_ids=done_ids)
        if ev is None:
            return
        if ev.get("event") == "route_completed":
            log.info("GPS 路线已完成")
            self.push_toast(
                "GPS 领航终点已抵达",
                f"已完成全部 {ev.get('total_waypoints', 0)} 个检查点路线",
                kind="gps_done",
            )
        elif ev.get("event") == "waypoint_reached":
            log.info("GPS 已切换至下一航点")
            r_idx = int(ev.get("reached_index", 0)) + 1
            nxt_lbl = ev.get("next_label") or f"检查点 #{r_idx + 1}"
            nxt_dist = ev.get("next_dist_m")
            dist_txt = f" · 距下一站 {nxt_dist:.0f}m" if isinstance(nxt_dist, (int, float)) else ""
            self.push_toast(
                f"已到达检查点 #{r_idx}",
                f"自动切换领航线至：{nxt_lbl}{dist_txt}",
                kind="gps_step",
            )

    def process_gpu_frame(
        self,
        sub_gray: np.ndarray,
        mm_bgra: np.ndarray,
        *,
        probes: dict[str, np.ndarray] | None = None,
        screen_rect: tuple[int, int, int, int] = (0, 0, 2560, 1440),
        hwnd: int = 0,
        title: str = "蓝色星原",
        cursor_xy: tuple[int, int] = (0, 0),
        capture_mono: float | None = None,
        capture_ms: float = 0.0,
        capture_method: str = "dxgi_dupl_gpu",
    ) -> VisionSnapshot:
        """Zero-full-readback RTX 3080 GPU fast-path consuming 640x360 HLSL-downsampled gray + tiny minimap ROI."""
        now = time.time()
        t_track0 = time.perf_counter()
        mono_now = t_track0 if capture_mono is None else capture_mono
        _, _, vw, vh = screen_rect
        vw = max(64, (vw // 4) * 4)
        vh = max(64, (vh // 4) * 4)
        full_sz = (vw, vh)

        if self._mm_geom_res != full_sz:
            self._mm_geom_hint = None
            self._mm_geom_res = full_sz
        mm_arrow = locate_minimap_player_arrow(mm_bgra, full_size=full_sz, hint=self._mm_geom_hint)
        if mm_arrow is not None:
            heading, mm_cx, mm_cy, mm_u = mm_arrow
            self._mm_geom_hint = (mm_cx, mm_cy, mm_u)
            self._reset_bigmap_state()
            pos_res = self._track_overworld_minimap(
                mm_bgra, full_size=full_sz, mono_now=mono_now, mm_geom=(mm_cx, mm_cy, mm_u)
            )
            nearby_debug: list[dict[str, Any]] = []
            track_ms = (time.perf_counter() - t_track0) * 1000.0
            fixed_pos: tuple[int, float, float] | None = None
            with self._lock, self.db.profile_access():
                prev = self._snapshot
                self._frame_seq += 1
                if pos_res is not None:
                    aid, wx, wz, score = pos_res
                    fixed_pos = (aid, wx, wz)
                    area = self.db.areas[aid]
                    npx, npy = area.projection.world_to_pixel(wx, wz)
                    z7x = 3072.0 + npx if aid == 200000 else npx
                    z7y = 3072.0 + npy if aid == 200000 else npy
                    mm_px_nat = self._compute_mm_1080_px_per_native(aid)
                    nearby_debug = self._run_minimap_auto_verifier(
                        mm_bgra, aid, wx, wz, score, now, full_size=full_sz, probes=probes, mm_geom=(mm_cx, mm_cy, mm_u)
                    )
                    self._snapshot = VisionSnapshot(
                        frame_id=self._frame_seq,
                        timestamp=now,
                        capture_mono=mono_now,
                        capture_ms=round(capture_ms, 2),
                        track_ms=round(track_ms, 2),
                        capture_method=capture_method,
                        window_found=True,
                        window_title=title,
                        window_hwnd=hwnd,
                        viewport_screen_rect=screen_rect,
                        mode="overworld",
                        active_area_id=aid,
                        active_area_name=area.name,
                        player_known=True,
                        player_wx=round(wx, 2),
                        player_wz=round(wz, 2),
                        player_npx=round(npx, 2),
                        player_npy=round(npy, 2),
                        player_z7x=round(z7x, 2),
                        player_z7y=round(z7y, 2),
                        player_heading_deg=round(heading, 1),
                        minimap_confidence=round(score, 3),
                        mm_1080_px_per_native=mm_px_nat,
                        minimap_cx=round(mm_cx, 2),
                        minimap_cy=round(mm_cy, 2),
                        minimap_ui_scale=round(mm_u, 4),
                        big_map_view=None,
                        nearby_candidates=tuple(nearby_debug),
                    )
                else:
                    # Never run auto-verifier during featureless terrain coasting (0 false marks!)
                    self._obs_state.clear()
                    coast = self._coasted_overworld_pose(prev, mono_now)
                    if coast is not None:
                        c_aid, c_wx, c_wz, c_npx, c_npy, c_z7x, c_z7y = coast
                        self._snapshot = VisionSnapshot(
                            frame_id=self._frame_seq,
                            timestamp=now,
                            capture_mono=mono_now,
                            capture_ms=round(capture_ms, 2),
                            track_ms=round(track_ms, 2),
                            capture_method=capture_method,
                            window_found=True,
                            window_title=title,
                            window_hwnd=hwnd,
                            viewport_screen_rect=screen_rect,
                            mode="overworld",
                            active_area_id=c_aid,
                            active_area_name=self.db.areas[c_aid].name,
                            player_known=True,
                            player_wx=round(c_wx, 2),
                            player_wz=round(c_wz, 2),
                            player_npx=round(c_npx, 2),
                            player_npy=round(c_npy, 2),
                            player_z7x=round(c_z7x, 2),
                            player_z7y=round(c_z7y, 2),
                            player_heading_deg=round(heading, 1),
                            minimap_confidence=0.0,
                            mm_1080_px_per_native=self._compute_mm_1080_px_per_native(c_aid),
                            minimap_cx=round(mm_cx, 2),
                            minimap_cy=round(mm_cy, 2),
                            minimap_ui_scale=round(mm_u, 4),
                            big_map_view=None,
                        )
                    else:
                        prev_aid = self._preferred_overworld_area_id(prev)
                        self._snapshot = VisionSnapshot(
                            frame_id=self._frame_seq,
                            timestamp=now,
                            capture_mono=mono_now,
                            capture_ms=round(capture_ms, 2),
                            track_ms=round(track_ms, 2),
                            capture_method=capture_method,
                            window_found=True,
                            window_title=title,
                            window_hwnd=hwnd,
                            viewport_screen_rect=screen_rect,
                            mode="overworld",
                            active_area_id=prev_aid,
                            active_area_name=self.db.areas[prev_aid].name,
                            player_known=False,
                            player_wx=prev.player_wx,
                            player_wz=prev.player_wz,
                            player_npx=prev.player_npx,
                            player_npy=prev.player_npy,
                            player_z7x=prev.player_z7x,
                            player_z7y=prev.player_z7y,
                            player_heading_deg=round(heading, 1),
                            minimap_confidence=0.0,
                            mm_1080_px_per_native=prev.mm_1080_px_per_native,
                            minimap_cx=round(mm_cx, 2),
                            minimap_cy=round(mm_cy, 2),
                            minimap_ui_scale=round(mm_u, 4),
                            big_map_view=None,
                        )
                self._observe_compass(mm_bgra, mono_now)
            if fixed_pos is not None:
                self._advance_gps_and_emit_toast(fixed_pos[0], fixed_pos[1], fixed_pos[2])
            return self._report_frame(self.get_snapshot(), sub_gray, mm_bgra)

        raw_view = self._track_or_locate_big_map_from_subgray(sub_gray, (4.0, 4.0), vw, vh, mono_now, full_frame_bgr=None)
        if raw_view is not None:
            self._bigmap_lost_since_mono = 0.0
            if self._bigmap_open_mono <= 0.0:
                self._bigmap_open_mono = mono_now
            prev_view = self._snapshot.big_map_view if self._snapshot.mode == "big_map" else None
            stable_view = self._stabilizer.update(raw_view, vw, vh, mono_now)
            self.atw.on_vision_pose(self._last_bigmap_cap_mono, mono_now, prev_view, stable_view)
            self._last_bigmap_cap_mono = mono_now
            self._record_bigmap_hint(stable_view, vw, vh, mono_now)
            area = self.db.areas[stable_view.area_id]
            prev = self._snapshot
            track_ms = (time.perf_counter() - t_track0) * 1000.0
            with self._lock:
                self._frame_seq += 1
                self._snapshot = VisionSnapshot(
                    frame_id=self._frame_seq,
                    timestamp=now,
                    capture_mono=mono_now,
                    capture_ms=round(capture_ms, 2),
                    track_ms=round(track_ms, 2),
                    capture_method=capture_method,
                    window_found=True,
                    window_title=title,
                    window_hwnd=hwnd,
                    viewport_screen_rect=screen_rect,
                    mode="big_map",
                    active_area_id=stable_view.area_id,
                    active_area_name=area.name,
                    player_known=prev.player_known and (prev.active_area_id == stable_view.area_id),
                    player_wx=prev.player_wx,
                    player_wz=prev.player_wz,
                    player_npx=prev.player_npx,
                    player_npy=prev.player_npy,
                    player_z7x=prev.player_z7x,
                    player_z7y=prev.player_z7y,
                    player_heading_deg=prev.player_heading_deg,
                    minimap_confidence=prev.minimap_confidence,
                    mm_1080_px_per_native=prev.mm_1080_px_per_native,
                    big_map_view=stable_view,
                    big_map_open_mono=self._bigmap_open_mono,
                    capture_cursor_xy=cursor_xy,
                    big_map_hold_frame=False,
                )
            return self._report_frame(self.get_snapshot(), sub_gray, mm_bgra)

        # Anti-flicker drag hold (120ms / ~20 frames at 165Hz):
        # If player closed Big Map to Overworld, `detect_minimap_player_heading` ALREADY switched on frame #1 (<2ms)!
        # If `sub_gray` still looks like textured map terrain (not a black loading fade or flat menu) and Stage 2 anchors
        # lost lock briefly over fog/water during a violent flick, advance smoothly via Stage 1A coarse pan (if available)
        # without wiping `_prev_sub_gray` or stalling the 165Hz render thread on a 60ms synchronous SIFT!
        if self._snapshot.mode == "big_map" and self._snapshot.big_map_view is not None:
            cur_mean = float(sub_gray.mean())
            prev_mean = float(self._prev_sub_gray.mean()) if self._prev_sub_gray is not None else cur_mean
            cur_std = float(sub_gray.std())
            looks_like_scene_cut = abs(cur_mean - prev_mean) > 28.0 or cur_std < 8.5
            if not looks_like_scene_cut:
                if self._bigmap_lost_since_mono <= 0.0:
                    self._bigmap_lost_since_mono = mono_now
                # Hold up to 1.20s over low-texture water/cloud close-ups (closing Big Map to Overworld already switches on frame #1 <2ms!)
                if (mono_now - self._bigmap_lost_since_mono) <= 1.20:
                    coarse_v = getattr(self, "_last_coarse_pan_view", None)
                    hold_view = self._snapshot.big_map_view
                    if coarse_v is not None and coarse_v.area_id == hold_view.area_id:
                        hold_view = self._stabilizer.update(coarse_v, vw, vh, mono_now)
                        self._prev_sub_gray = sub_gray
                        self._prev_raw_bigmap_view = coarse_v
                    track_ms = (time.perf_counter() - t_track0) * 1000.0
                    with self._lock:
                        self._frame_seq += 1
                        self._snapshot = replace(
                            self._snapshot,
                            frame_id=self._frame_seq,
                            timestamp=now,
                            capture_mono=mono_now,
                            capture_ms=round(capture_ms, 2),
                            track_ms=round(track_ms, 2),
                            capture_method=capture_method,
                            viewport_screen_rect=screen_rect,
                            big_map_view=hold_view,
                            big_map_hold_frame=True,
                        )
                    return self._report_frame(self.get_snapshot(), sub_gray, mm_bgra)

        # Scene cut / menu / loading -> drop cleanly to idle transparent passthrough
        self._reset_bigmap_state()
        self._obs_state.clear()
        track_ms = (time.perf_counter() - t_track0) * 1000.0
        with self._lock:
            self._frame_seq += 1
            self._snapshot = replace(
                self._snapshot,
                frame_id=self._frame_seq,
                timestamp=now,
                capture_mono=mono_now,
                capture_ms=round(capture_ms, 2),
                track_ms=round(track_ms, 2),
                capture_method=capture_method,
                window_found=True,
                window_title=title,
                window_hwnd=hwnd,
                viewport_screen_rect=screen_rect,
                mode="idle",
                big_map_view=None,
                big_map_hold_frame=False,
            )
        return self._report_frame(self.get_snapshot(), sub_gray, mm_bgra)

    def process_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        screen_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
        hwnd: int = 0,
        title: str = "蓝色星原（测试）",
        cursor_xy: tuple[int, int] = (0, 0),
        capture_mono: float | None = None,
        capture_ms: float = 0.0,
        capture_method: str = "sim",
    ) -> VisionSnapshot:
        """Process a single 16:9 game viewport frame (3-ch BGR or 4-ch zero-copy BGRA) and return VisionSnapshot."""
        now = time.time()
        t_track0 = time.perf_counter()
        mono_now = t_track0 if capture_mono is None else capture_mono
        vh, vw = frame_bgr.shape[:2]

        # 0.08ms top-left corner minimap check guarantees instant 1st-frame switch when closing Big Map!
        if self._mm_geom_res != (vw, vh):
            self._mm_geom_hint = None
            self._mm_geom_res = (vw, vh)
        mm_arrow = locate_minimap_player_arrow(frame_bgr, hint=self._mm_geom_hint)

        if mm_arrow is not None:
            heading, mm_cx, mm_cy, mm_u = mm_arrow
            self._mm_geom_hint = (mm_cx, mm_cy, mm_u)
            # === MODE 1: OVERWORLD MINIMAP TRACKING & TRI-STATE AUTO-VERIFY ===
            self._reset_bigmap_state()
            pos_res = self._track_overworld_minimap(frame_bgr, mono_now=mono_now, mm_geom=(mm_cx, mm_cy, mm_u))
            nearby_debug: list[dict[str, Any]] = []
            fixed_pos_cpu: tuple[int, float, float] | None = None
            with self._lock, self.db.profile_access():
                prev = self._snapshot
                self._frame_seq += 1
                if pos_res is not None:
                    aid, wx, wz, score = pos_res
                    fixed_pos_cpu = (aid, wx, wz)
                    area = self.db.areas[aid]
                    npx, npy = area.projection.world_to_pixel(wx, wz)
                    z7x = 3072.0 + npx if aid == 200000 else npx
                    z7y = 3072.0 + npy if aid == 200000 else npy
                    mm_px_nat = self._compute_mm_1080_px_per_native(aid)
                    nearby_debug = self._run_minimap_auto_verifier(
                        frame_bgr, aid, wx, wz, score, now, mm_geom=(mm_cx, mm_cy, mm_u)
                    )
                    self._snapshot = VisionSnapshot(
                        frame_id=self._frame_seq,
                        timestamp=now,
                        window_found=True,
                        window_title=title,
                        window_hwnd=hwnd,
                        viewport_screen_rect=screen_rect,
                        mode="overworld",
                        active_area_id=aid,
                        active_area_name=area.name,
                        player_known=True,
                        player_wx=round(wx, 2),
                        player_wz=round(wz, 2),
                        player_npx=round(npx, 2),
                        player_npy=round(npy, 2),
                        player_z7x=round(z7x, 2),
                        player_z7y=round(z7y, 2),
                        player_heading_deg=round(heading, 1),
                        minimap_confidence=round(score, 3),
                        mm_1080_px_per_native=mm_px_nat,
                        minimap_cx=round(mm_cx, 2),
                        minimap_cy=round(mm_cy, 2),
                        minimap_ui_scale=round(mm_u, 4),
                        big_map_view=None,
                        nearby_candidates=tuple(nearby_debug),
                    )
                else:
                    # Minimap terrain temporarily lost -> clear observation streaks so stale counts never carry over!
                    self._obs_state.clear()
                    coast = self._coasted_overworld_pose(prev, mono_now)
                    if coast is not None:
                        c_aid, c_wx, c_wz, c_npx, c_npy, c_z7x, c_z7y = coast
                        self._snapshot = VisionSnapshot(
                            frame_id=self._frame_seq,
                            timestamp=now,
                            window_found=True,
                            window_title=title,
                            window_hwnd=hwnd,
                            viewport_screen_rect=screen_rect,
                            mode="overworld",
                            active_area_id=c_aid,
                            active_area_name=self.db.areas[c_aid].name,
                            player_known=True,
                            player_wx=round(c_wx, 2),
                            player_wz=round(c_wz, 2),
                            player_npx=round(c_npx, 2),
                            player_npy=round(c_npy, 2),
                            player_z7x=round(c_z7x, 2),
                            player_z7y=round(c_z7y, 2),
                            player_heading_deg=round(heading, 1),
                            minimap_confidence=0.0,
                            mm_1080_px_per_native=self._compute_mm_1080_px_per_native(c_aid),
                            minimap_cx=round(mm_cx, 2),
                            minimap_cy=round(mm_cy, 2),
                            minimap_ui_scale=round(mm_u, 4),
                            big_map_view=None,
                        )
                    else:
                        prev_aid = self._preferred_overworld_area_id(prev)
                        self._snapshot = VisionSnapshot(
                            frame_id=self._frame_seq,
                            timestamp=now,
                            window_found=True,
                            window_title=title,
                            window_hwnd=hwnd,
                            viewport_screen_rect=screen_rect,
                            mode="overworld",
                            active_area_id=prev_aid,
                            active_area_name=self.db.areas[prev_aid].name,
                            player_known=False,
                            player_wx=prev.player_wx,
                            player_wz=prev.player_wz,
                            player_npx=prev.player_npx,
                            player_npy=prev.player_npy,
                            player_z7x=prev.player_z7x,
                            player_z7y=prev.player_z7y,
                            player_heading_deg=round(heading, 1),
                            minimap_confidence=0.0,
                            mm_1080_px_per_native=prev.mm_1080_px_per_native,
                            minimap_cx=round(mm_cx, 2),
                            minimap_cy=round(mm_cy, 2),
                            minimap_ui_scale=round(mm_u, 4),
                            big_map_view=None,
                        )
                self._observe_compass(frame_bgr, mono_now)
            if fixed_pos_cpu is not None:
                self._advance_gps_and_emit_toast(fixed_pos_cpu[0], fixed_pos_cpu[1], fixed_pos_cpu[2])
            return self._report_frame(self.get_snapshot(), frame_bgr, frame_bgr)

        # === MODE 2: CHECK / TRACK FULL-SCREEN 'M' BIG MAP ===
        raw_view = self._track_or_locate_big_map(frame_bgr, mono_now)
        if raw_view is not None:
            self._bigmap_lost_since_mono = 0.0
            if self._bigmap_open_mono <= 0.0:
                self._bigmap_open_mono = mono_now
            prev_view = self._snapshot.big_map_view if self._snapshot.mode == "big_map" else None
            stable_view = self._stabilizer.update(raw_view, vw, vh, mono_now)
            self.atw.on_vision_pose(self._last_bigmap_cap_mono, mono_now, prev_view, stable_view)
            self._last_bigmap_cap_mono = mono_now
            self._record_bigmap_hint(stable_view, vw, vh, mono_now)
            area = self.db.areas[stable_view.area_id]

            prev = self._snapshot
            p_known = prev.player_known and (prev.active_area_id == stable_view.area_id)
            p_wx, p_wz = prev.player_wx, prev.player_wz
            p_npx, p_npy = prev.player_npx, prev.player_npy
            p_z7x, p_z7y = prev.player_z7x, prev.player_z7y
            p_yaw = prev.player_heading_deg

            arrow = None
            if self._bigmap_frame_count == 1 or (not stable_view.is_moving and self._bigmap_frame_count % 64 == 0):
                if vw >= 1600:
                    half_w, half_h = vw // 2, vh // 2
                    sub_bgr = cv2.resize(frame_bgr[:, :, :3], (half_w, half_h), interpolation=cv2.INTER_AREA)
                    ar_sub = detect_bigmap_player_arrow(sub_bgr)
                    if ar_sub is not None:
                        arrow = (ar_sub[0] * (vw / float(half_w)), ar_sub[1] * (vh / float(half_h)), ar_sub[2])
                else:
                    arrow = detect_bigmap_player_arrow(frame_bgr[:, :, :3])

            if arrow is not None:
                ax, ay, ayaw = arrow
                npx, npy = stable_view.viewport_to_native(ax, ay)
                if 0 <= npx < area.projection.width and 0 <= npy < area.projection.height:
                    wx, wz = area.projection.pixel_to_world(npx, npy)
                    p_known = True
                    p_wx, p_wz = wx, wz
                    p_npx, p_npy = npx, npy
                    p_z7x = 3072.0 + npx if stable_view.area_id == 200000 else npx
                    p_z7y = 3072.0 + npy if stable_view.area_id == 200000 else npy
                    p_yaw = (ayaw - area.projection.rotation_deg) % 360.0
                    self._mm_area_id = stable_view.area_id
                    self._mm_wx = wx
                    self._mm_wz = wz

            track_ms = (time.perf_counter() - t_track0) * 1000.0
            with self._lock:
                self._frame_seq += 1
                self._snapshot = VisionSnapshot(
                    frame_id=self._frame_seq,
                    timestamp=now,
                    capture_mono=mono_now,
                    capture_ms=round(capture_ms, 2),
                    track_ms=round(track_ms, 2),
                    capture_method=capture_method,
                    window_found=True,
                    window_title=title,
                    window_hwnd=hwnd,
                    viewport_screen_rect=screen_rect,
                    mode="big_map",
                    active_area_id=stable_view.area_id,
                    active_area_name=area.name,
                    player_known=p_known,
                    player_wx=round(p_wx, 2),
                    player_wz=round(p_wz, 2),
                    player_npx=round(p_npx, 2),
                    player_npy=round(p_npy, 2),
                    player_z7x=round(p_z7x, 2),
                    player_z7y=round(p_z7y, 2),
                    player_heading_deg=round(p_yaw, 1),
                    minimap_confidence=1.0 if arrow else 0.0,
                    mm_1080_px_per_native=prev.mm_1080_px_per_native,
                    big_map_view=stable_view,
                    big_map_open_mono=self._bigmap_open_mono,
                    capture_cursor_xy=cursor_xy,
                )
            return self._report_frame(self.get_snapshot(), frame_bgr, frame_bgr)

        # Short 110ms grace hold when already in big_map and NOT returning to overworld (prevents 1-frame flicker)
        if self._snapshot.mode == "big_map" and self._snapshot.big_map_view is not None:
            if self._bigmap_lost_since_mono <= 0.0:
                self._bigmap_lost_since_mono = mono_now
            if (mono_now - self._bigmap_lost_since_mono) <= 0.11:
                with self._lock:
                    self._frame_seq += 1
                    self._snapshot = replace(
                        self._snapshot,
                        frame_id=self._frame_seq,
                        timestamp=now,
                        big_map_hold_frame=True,
                        viewport_screen_rect=screen_rect,
                    )
                return self._report_frame(self.get_snapshot(), frame_bgr, frame_bgr)

        # Neither overworld minimap nor big map (menus / dialog / loading / combat cutscene)
        self._reset_bigmap_state()
        self._obs_state.clear()
        with self._lock:
            self._frame_seq += 1
            self._snapshot = replace(
                self._snapshot,
                frame_id=self._frame_seq,
                timestamp=now,
                window_found=True,
                window_title=title,
                window_hwnd=hwnd,
                viewport_screen_rect=screen_rect,
                mode="idle",
                big_map_view=None,
            )
        return self._report_frame(self.get_snapshot(), frame_bgr, frame_bgr)

    # -------------------------------------------------------------------------
    # Big-Map 3-DOF Registration (Anti-Aliased INTER_AREA + Huber IRLS + Fast SIFT Open)
    # -------------------------------------------------------------------------
    @staticmethod
    def _anti_aliased_subsample_gray(frame_bgr: np.ndarray, step: int) -> tuple[np.ndarray, tuple[float, float]]:
        """~0.45ms symmetric diagonal 2-tap anti-aliased green-channel kernel.
        For step=4, averages (4u+1, 4v+1) and (4u+2, 4v+2) whose exact geometric centroid is (4u+1.5, 4v+1.5)
        = ((u + 0.5) * 4 - 0.5, (v + 0.5) * 4 - 0.5), suppressing X & Y Nyquist aliasing at 1/10th INTER_AREA cost.
        """
        h, w = frame_bgr.shape[:2]
        if step == 4:
            sh, sw = h // 4, w // 4
            h4, w4 = sh * 4, sw * 4
            g0 = np.ascontiguousarray(frame_bgr[1:h4:4, 1:w4:4, 1])
            g1 = np.ascontiguousarray(frame_bgr[2:h4:4, 2:w4:4, 1])
            return cv2.addWeighted(g0, 0.5, g1, 0.5, 0.0), (4.0, 4.0)
        sh, sw = h // 2, w // 2
        h2, w2 = sh * 2, sw * 2
        g0 = np.ascontiguousarray(frame_bgr[0:h2:2, 0:w2:2, 1])
        g1 = np.ascontiguousarray(frame_bgr[1:h2:2, 1:w2:2, 1])
        return cv2.addWeighted(g0, 0.5, g1, 0.5, 0.0), (2.0, 2.0)

    def _track_or_locate_big_map(self, frame_bgr: np.ndarray, mono_now: float) -> BigMapView | None:
        h, w = frame_bgr.shape[:2]
        step = 4 if w >= 1900 else 2
        sub_gray, scale_xy = self._anti_aliased_subsample_gray(frame_bgr, step)
        return self._track_or_locate_big_map_from_subgray(sub_gray, scale_xy, w, h, mono_now, full_frame_bgr=frame_bgr)

    def _track_or_locate_big_map_from_subgray(
        self,
        sub_gray: np.ndarray,
        scale_xy: tuple[float, float],
        w: int,
        h: int,
        mono_now: float,
        *,
        full_frame_bgr: np.ndarray | None = None,
    ) -> BigMapView | None:
        if (
            self._prev_sub_gray is not None
            and self._prev_raw_bigmap_view is not None
            and self._prev_sub_gray.shape == sub_gray.shape
            and self._prev_sub_scale_xy == scale_xy
        ):
            pv = self._prev_raw_bigmap_view
            sh, sw = sub_gray.shape
            y0, y1 = round(sh * 0.16), round(sh * 0.84)
            x0, x1 = round(sw * 0.12), round(sw * 0.88)
            diff_roi = cv2.absdiff(self._prev_sub_gray[y0:y1, x0:x1], sub_gray[y0:y1, x0:x1])
            mad = float(diff_roi.mean())

            # Tight SIMD stationary shortcut (zero micro-drag swallow, only skips truly static pixels!)
            if mad < 0.16 and int(cv2.countNonZero(cv2.subtract(diff_roi, 3))) < 14 and (mono_now - self._last_static_recheck_mono) < 0.45:
                self._bigmap_frame_count += 1
                self._last_coarse_pan_view = None
                return pv

            self._last_static_recheck_mono = mono_now
            self._last_coarse_pan_view = None
            tracked = self._direct_to_atlas_track(sub_gray, scale_xy, w, h, pv)
            if tracked is not None:
                self._prev_sub_gray = sub_gray
                self._prev_sub_scale_xy = scale_xy
                self._prev_raw_bigmap_view = tracked
                self._bigmap_frame_count += 1
                return tracked

            # CRITICAL: While actively locked in Big Map, DO NOT block the 165Hz render thread on a 60ms full-frame SIFT
            # or wipe `_prev_sub_gray` on a single lost frame! Defer cleanly to the 120ms outer drag-hold window;
            # if the player genuinely switched continents / menus, `_reset_bigmap_state()` clears `_prev_raw_bigmap_view`
            # after 120ms and re-enables clean SIFT acquisition.
            if full_frame_bgr is None:
                return None

        # Throttle cold SIFT probing when not in big map (80ms responsive open!)
        if self._prev_raw_bigmap_view is None and (mono_now - self._last_sift_probe_mono) < 0.080:
            return None
        self._last_sift_probe_mono = mono_now

        if full_frame_bgr is not None:
            target_w = min(w, 768)
            target_h = max(36, int(round(h * (target_w / float(w)))))
            cvt_code = cv2.COLOR_BGRA2GRAY if full_frame_bgr.shape[2] == 4 else cv2.COLOR_BGR2GRAY
            full_gray = cv2.cvtColor(full_frame_bgr, cvt_code)
            small_gray = (
                cv2.resize(full_gray, (target_w, target_h), interpolation=cv2.INTER_AREA)
                if target_w < w
                else full_gray
            )
            fx = target_w / float(w)
            fy = target_h / float(h)
        else:
            # Zero-copy GPU path: use GPU HLSL anti-aliased sub_gray directly (upscale slightly if <600px wide)
            sh, sw = sub_gray.shape
            if sw < 600:
                target_w = min(w, 768)
                target_h = max(36, int(round(h * (target_w / float(w)))))
                small_gray = cv2.resize(sub_gray, (target_w, target_h), interpolation=cv2.INTER_LINEAR)
                fx = target_w / float(w)
                fy = target_h / float(h)
            else:
                small_gray = sub_gray
                fx = sw / float(w)
                fy = sh / float(h)

        view = self._sift_locate_big_map(small_gray, fx, fy, w, h)
        if view is not None:
            self._prev_sub_gray = sub_gray
            self._prev_sub_scale_xy = scale_xy
            self._prev_raw_bigmap_view = view
            self._bigmap_frame_count = 1
            self._last_static_recheck_mono = mono_now
            # Refine initial SIFT pose immediately against reference atlas so frame 1 & frame 2 share identical basis!
            refined = self._direct_to_atlas_track(sub_gray, scale_xy, w, h, view)
            if refined is not None:
                self._prev_raw_bigmap_view = refined
                return refined
        else:
            self._prev_sub_gray = None
            self._prev_raw_bigmap_view = None
            self._bigmap_frame_count = 0
        return view

    def _direct_to_atlas_track(
        self,
        sub_gray: np.ndarray,
        scale_xy: tuple[float, float],
        full_w: int,
        full_h: int,
        pv: BigMapView,
        *,
        allow_fast_pan: bool = True,
        lock_scale: bool = False,
    ) -> BigMapView | None:
        # IPP sets up a frequency-domain kernel for these tiny search windows.
        # OpenCV's native SIMD path produces the same NCC peaks without that setup.
        use_ipp = cv2.ipp.useIPP()
        cv2.ipp.setUseIPP(False)
        try:
            return self._match_atlas_anchors(sub_gray, scale_xy, full_w, full_h, pv,
                                             allow_fast_pan=allow_fast_pan, lock_scale=lock_scale)
        finally:
            cv2.ipp.setUseIPP(use_ipp)

    def _match_atlas_anchors(
        self,
        sub_gray: np.ndarray,
        scale_xy: tuple[float, float],
        full_w: int,
        full_h: int,
        pv: BigMapView,
        *,
        allow_fast_pan: bool = True,
        lock_scale: bool = False,
    ) -> BigMapView | None:
        """Two-stage drift-free tracker:
        Stage 1A (0.06ms pure-pan fast path): Single center-left 57x41 NCC patch predicts pure drag offset (`±128` px/frame),
                  bypassing 1.9ms PyrLK and tightening Stage 2 search radius when scale is unchanged.
        Stage 1B (wheel-zoom / large flick fallback): Forward-backward sparse PyrLK predicts 3-DOF pan + zoom delta.
        Stage 2: Direct-to-Atlas 9-anchor subpixel NCC + 3-round screen-space Huber IRLS against canonical atlas.
        """
        prev = self._prev_sub_gray
        if prev is None:
            prev = sub_gray
        sh, sw = sub_gray.shape
        step_x, step_y = scale_xy

        pred_scale = pv.scale
        pred_left = pv.left
        pred_top = pv.top
        fast_pan_hit = False
        wing_zoom_hit = False

        # Stage 1A: Golden Center Pure-Pan Anchor + Wide-Baseline Wheel-Zoom Detector (~0.07ms):
        # - Primary center-left 45x33 patch (u=0.42, v=0.50) gives ultra-clean pure-pan prediction;
        # - Quick right-wing sensor (u=0.70, v=0.50) checks horizontal expansion: if |dx_R - dx_C| < 2.2 sub-px,
        #   confirms pure 2-DOF pan (`fast_pan_hit=True`); otherwise samples left-wing (u=0.18) across a 1330-px
        #   baseline to analytically solve arbitrary-pivot wheel-zoom `pred_scale` & `(pred_left, pred_top)`!
        if allow_fast_pan and prev is not sub_gray:
            def _match_sub_patch(u_norm_p: float, tw_p: int, th_p: int, pad_p: int) -> tuple[float, float, float, float, float] | None:
                px_c = round(sw * u_norm_p)
                py_c = round(sh * 0.50)
                if (
                    px_c - tw_p - pad_p < 2
                    or py_c - th_p - pad_p < 2
                    or px_c + tw_p + pad_p + 2 >= sw
                    or py_c + th_p + pad_p + 2 >= sh
                ):
                    return None
                tpl_p = prev[py_c - th_p : py_c + th_p + 1, px_c - tw_p : px_c + tw_p + 1]
                if cv2.meanStdDev(tpl_p)[1].item() < 5.5:
                    return None
                win_p = sub_gray[
                    py_c - th_p - pad_p : py_c + th_p + pad_p + 1,
                    px_c - tw_p - pad_p : px_c + tw_p + pad_p + 1,
                ]
                res_p = cv2.matchTemplate(win_p, tpl_p, cv2.TM_CCOEFF_NORMED)
                _, sc_p, _, (mx_p, my_p) = cv2.minMaxLoc(res_p)
                if sc_p < 0.74 or mx_p <= 0 or my_p <= 0 or mx_p >= 2 * pad_p or my_p >= 2 * pad_p:
                    return None
                dxs = float(mx_p - pad_p)
                dys = float(my_p - pad_p)
                for ax_i, (lo_p, hi_p) in enumerate(
                    ((res_p[my_p, mx_p - 1], res_p[my_p, mx_p + 1]), (res_p[my_p - 1, mx_p], res_p[my_p + 1, mx_p]))
                ):
                    lo_p, hi_p = float(lo_p), float(hi_p)
                    curv_p = 2.0 * sc_p - lo_p - hi_p
                    if curv_p > 1e-5:
                        d_p = max(-0.5, min(0.5, (hi_p - lo_p) / (2.0 * curv_p)))
                        if ax_i == 0:
                            dxs += d_p
                        else:
                            dys += d_p
                q0x = (px_c + 0.5) * step_x - 0.5
                q0y = (py_c + 0.5) * step_y - 0.5
                return (q0x, q0y, q0x + dxs * step_x, q0y + dys * step_y, float(sc_p))

            c_hit = _match_sub_patch(0.42, 22, 16, 24)
            r_hit = _match_sub_patch(0.70, 18, 14, 24)
            if c_hit is not None:
                c0x, c0y, c1x, c1y, c_sc = c_hit
                cdx, cdy = c1x - c0x, c1y - c0y
                is_pure_pan = True
                if r_hit is not None:
                    r0x, r0y, r1x, r1y, _ = r_hit
                    rdx, rdy = r1x - r0x, r1y - r0y
                    if abs(rdx - cdx) >= 8.8 or abs(rdy - cdy) >= 8.8:
                        is_pure_pan = False
                        l_hit = _match_sub_patch(0.18, 18, 14, 24)
                        pair_a = l_hit if l_hit is not None else c_hit
                        ax0, ay0, ax1, ay1, _ = pair_a
                        d0 = math.hypot(r0x - ax0, r0y - ay0)
                        d1 = math.hypot(r1x - ax1, r1y - ay1)
                        if d0 > 120.0 and d1 > 80.0 and abs((r1y - r0y) - (ay1 - ay0)) < 16.0:
                            rel_sp = abs(d1 - d0) / d0
                            if rel_sp <= 0.28:
                                cand_sc = pv.scale * (d0 / d1)
                                if 0.15 <= cand_sc <= 18.0:
                                    nax, nay = pv.left + ax0 * pv.scale, pv.top + ay0 * pv.scale
                                    nrx, nry = pv.left + r0x * pv.scale, pv.top + r0y * pv.scale
                                    pred_scale = cand_sc
                                    pred_left = 0.5 * (nax + nrx) - 0.5 * (ax1 + r1x) * cand_sc
                                    pred_top = 0.5 * (nay + nry) - 0.5 * (ay1 + r1y) * cand_sc
                                    wing_zoom_hit = True
                if is_pure_pan and c_sc >= 0.75:
                    pred_left = pv.left - cdx * pv.scale
                    pred_top = pv.top - cdy * pv.scale
                    fast_pan_hit = True

            # Stage 1A-Wide: Half-res 320x180 wide-throw predictor (±36 * 8 = ±288 screen px/frame = 47,520 px/s!)
            if not fast_pan_hit and not wing_zoom_hit and sw >= 480 and sh >= 270:
                hsh, hsw = sh // 2, sw // 2
                hpcx, hpcy = round(hsw * 0.42), round(hsh * 0.50)
                htw, hth, hpad = 13, 10, 36
                if htw+hpad <= hpcx < hsw-htw-hpad and hth+hpad <= hpcy < hsh-hth-hpad:
                    def diagonal_patch(frame, pad):
                        x, y = 2*(hpcx-htw-pad), 2*(hpcy-hth-pad)
                        width, height = 2*(2*(htw+pad)+1), 2*(2*(hth+pad)+1)
                        roi = frame[y:y+height, x:x+width]
                        return ((roi[::2, ::2].astype(np.uint16) + roi[1::2, 1::2]) >> 1).astype(np.uint8)

                    htpl = diagonal_patch(prev, 0)
                    if cv2.meanStdDev(htpl)[1].item() >= 5.5:
                        hwin = diagonal_patch(sub_gray, hpad)
                        hres = cv2.matchTemplate(hwin, htpl, cv2.TM_CCOEFF_NORMED)
                        _, hscore, _, (hmx, hmy) = cv2.minMaxLoc(hres)
                        if hscore >= 0.72 and 0 < hmx < 2 * hpad and 0 < hmy < 2 * hpad:
                            hdx = float(hmx - hpad)
                            hdy = float(hmy - hpad)
                            for ax_i, (lo_p, hi_p) in enumerate(
                                ((hres[hmy, hmx - 1], hres[hmy, hmx + 1]), (hres[hmy - 1, hmx], hres[hmy + 1, hmx]))
                            ):
                                lo_p, hi_p = float(lo_p), float(hi_p)
                                curv_p = 2.0 * hscore - lo_p - hi_p
                                if curv_p > 1e-5:
                                    d_p = max(-0.5, min(0.5, (hi_p - lo_p) / (2.0 * curv_p)))
                                    if ax_i == 0:
                                        hdx += d_p
                                    else:
                                        hdy += d_p
                            pred_left = pv.left - (hdx * 2.0 * step_x) * pv.scale
                            pred_top = pv.top - (hdy * 2.0 * step_y) * pv.scale
                            fast_pan_hit = True

            if fast_pan_hit or wing_zoom_hit:
                self._last_coarse_pan_view = BigMapView(
                    area_id=pv.area_id,
                    area_name=pv.area_name,
                    scale=pred_scale,
                    left=pred_left,
                    top=pred_top,
                    inliers=pv.inliers,
                    residual_px=pv.residual_px,
                    is_moving=True,
                    right_panel_occluded=pv.right_panel_occluded,
                )

        # Stage 1B: Full 3-DOF Sparse PyrLK Optical Flow (fallback only when neither wing pan nor wing zoom locked)
        if not fast_pan_hit and not wing_zoom_hit and not lock_scale:
            gx0, gx1 = round(sw * 0.12), round(sw * 0.78)
            gy0, gy1 = round(sh * 0.14), round(sh * 0.84)
            cw_cell = max(10, (gx1 - gx0) // 6)
            ch_cell = max(10, (gy1 - gy0) // 4)
            grad_x = cv2.absdiff(prev[gy0:gy1, gx0 + 1 : gx1 + 1], prev[gy0:gy1, gx0:gx1])
            grad_y = cv2.absdiff(prev[gy0 + 1 : gy1 + 1, gx0:gx1], prev[gy0:gy1, gx0:gx1])
            grad = cv2.addWeighted(grad_x, 0.5, grad_y, 0.5, 0.0)

            pts_list: list[list[float]] = []
            for r_idx in range(4):
                ry = r_idx * ch_cell
                for c_idx in range(6):
                    cx = c_idx * cw_cell
                    cell = grad[ry : ry + ch_cell - 3, cx : cx + cw_cell - 3]
                    if cell.size == 0:
                        continue
                    _, max_g, _, (mx, my) = cv2.minMaxLoc(cell)
                    if max_g >= 7:
                        pts_list.append([float(gx0 + cx + mx), float(gy0 + ry + my)])

            if len(pts_list) >= 8 and prev is not sub_gray:
                p0 = np.array(pts_list, dtype=np.float32).reshape(-1, 1, 2)
                p1, st_fwd, _ = cv2.calcOpticalFlowPyrLK(prev, sub_gray, p0, None, winSize=(17, 17), maxLevel=2)
                if p1 is not None and st_fwd is not None:
                    p0_back, st_bwd, _ = cv2.calcOpticalFlowPyrLK(sub_gray, prev, p1, None, winSize=(17, 17), maxLevel=2)
                    if p0_back is not None and st_bwd is not None:
                        fb_err = np.linalg.norm((p0 - p0_back).reshape(-1, 2), axis=1)
                        good = (st_fwd.ravel() == 1) & (st_bwd.ravel() == 1) & (fb_err < 0.85)
                        if int(good.sum()) >= 6:
                            p0_g = p0[good].reshape(-1, 2)
                            p1_g = p1[good].reshape(-1, 2)
                            q0 = np.column_stack(((p0_g[:, 0] + 0.5) * step_x - 0.5, (p0_g[:, 1] + 0.5) * step_y - 0.5))
                            q1 = np.column_stack(((p1_g[:, 0] + 0.5) * step_x - 0.5, (p1_g[:, 1] + 0.5) * step_y - 0.5))
                            native_q = np.column_stack((pv.left + q0[:, 0] * pv.scale, pv.top + q0[:, 1] * pv.scale))
                            sc_est, left_est, top_est, inl_cnt, med_err = self._fit_similarity_irls(
                                q1, native_q, np.ones(len(q1), dtype=np.float64), pv.scale, full_w, full_h
                            )
                            if inl_cnt >= 5 and med_err <= 4.2 and 0.15 <= sc_est <= 18.0:
                                pred_scale = sc_est
                                pred_left = left_est
                                pred_top = top_est

        # Stage 2: Direct-to-Atlas adaptive Mipmap (4096 HD when zoomed in <1.02, 1536 anti-aliased when zoomed out)
        aid = pv.area_id
        use_hd_mip = (pred_scale < 1.02) and (aid in self._atlas_gray_hd)
        atlas_g = self._atlas_gray_hd.get(aid) if use_hd_mip else self._atlas_gray.get(aid)
        if atlas_g is None:
            return None
        ratio = self._atlas_ratio_hd[aid] if use_hd_mip else self._atlas_ratio[aid]
        ah, aw = atlas_g.shape[:2]

        atlas_step_x = pred_scale * step_x * ratio
        atlas_step_y = pred_scale * step_y * ratio
        if not (0.08 <= 0.5 * (atlas_step_x + atlas_step_y) <= 13.5):
            return None

        if pred_scale < 0.62:
            patch_r = 18  # 37x37 deep-zoom structural patch
        elif pred_scale < 1.02:
            patch_r = 15  # 31x31 mid-zoom patch
        else:
            patch_r = 12  # 25x25 fast overview patch
        search_pad = 5 if (fast_pan_hit or lock_scale) else (10 if wing_zoom_hit else 9)
        anchor_grid = self._ANCHOR_GRID_UV_ZOOM if use_hd_mip else self._ANCHOR_GRID_UV
        win_r = patch_r + search_pad
        win_sz = 2 * win_r + 1
        m_aff = np.array([[atlas_step_x, 0.0, 0.0], [0.0, atlas_step_y, 0.0]], dtype=np.float32)

        screen_anchors: list[tuple[float, float]] = []
        native_matches: list[tuple[float, float]] = []
        conf_weights: list[float] = []
        left_zone_good = 0
        right_col_tested = 0
        right_col_good = 0

        for u_norm, v_norm in anchor_grid:
            is_right_col = u_norm >= 0.75
            su = int(round(u_norm * sw - 0.5))
            sv = int(round(v_norm * sh - 0.5))
            if su < patch_r + 2 or sv < patch_r + 2 or su + patch_r + 2 >= sw or sv + patch_r + 2 >= sh:
                continue
            tpl = sub_gray[sv - patch_r : sv + patch_r + 1, su - patch_r : su + patch_r + 1]
            tpl_std = cv2.meanStdDev(tpl)[1].item()

            scr_x = (su + 0.5) * step_x - 0.5
            scr_y = (sv + 0.5) * step_y - 0.5
            pred_npx = pred_left + scr_x * pred_scale
            pred_npy = pred_top + scr_y * pred_scale
            ax_c = pred_npx * ratio
            ay_c = pred_npy * ratio

            rx_span = win_r * atlas_step_x
            ry_span = win_r * atlas_step_y
            if ax_c < rx_span or ay_c < ry_span or ax_c + rx_span >= aw or ay_c + ry_span >= ah:
                continue

            ix0 = max(0, int(ax_c - rx_span) - 2)
            iy0 = max(0, int(ay_c - ry_span) - 2)
            ix1 = min(aw, int(ax_c + rx_span) + 4)
            iy1 = min(ah, int(ay_c + ry_span) + 4)
            m_aff[0, 2] = float((ax_c - ix0) - rx_span)
            m_aff[1, 2] = float((ay_c - iy0) - ry_span)
            atlas_win = cv2.warpAffine(
                atlas_g[iy0:iy1, ix0:ix1],
                m_aff,
                (win_sz, win_sz),
                flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
            )
            if is_right_col:
                center_atlas = atlas_win[search_pad : search_pad + 2 * patch_r + 1, search_pad : search_pad + 2 * patch_r + 1]
                if cv2.meanStdDev(center_atlas)[1].item() >= 7.5:
                    right_col_tested += 1

            if tpl_std < 5.8:
                continue

            res = cv2.matchTemplate(atlas_win, tpl, cv2.TM_CCOEFF_NORMED)
            _, score, _, (mx, my) = cv2.minMaxLoc(res)

            if is_right_col and score >= 0.42:
                right_col_good += 1

            # Reject weak peaks AND border-clamped peaks (prevents occluded UI blocks from pulling scale!)
            if score < 0.50 or mx <= 0 or my <= 0 or mx >= 2 * search_pad or my >= 2 * search_pad:
                continue

            # Peak prominence check: primary peak must stand clearly above non-local secondary peak
            res_masked = res.copy()
            res_masked[max(0, my - 3) : my + 4, max(0, mx - 3) : mx + 4] = -1.0
            second_peak = float(res_masked.max())
            margin = float(score) - second_peak
            if margin < 0.045:
                continue

            dx_sub = float(mx - search_pad)
            dy_sub = float(my - search_pad)
            for axis_idx, (lo, hi) in enumerate(
                ((res[my, mx - 1], res[my, mx + 1]), (res[my - 1, mx], res[my + 1, mx]))
            ):
                lo, hi = float(lo), float(hi)
                curv = 2.0 * score - lo - hi
                if curv > 1e-5:
                    delta = max(-0.5, min(0.5, (hi - lo) / (2.0 * curv)))
                    if axis_idx == 0:
                        dx_sub += delta
                    else:
                        dy_sub += delta

            matched_npx = pred_npx + dx_sub * pred_scale * step_x
            matched_npy = pred_npy + dy_sub * pred_scale * step_y
            screen_anchors.append((scr_x, scr_y))
            native_matches.append((matched_npx, matched_npy))
            conf_weights.append(float(score) * min(1.0, margin / 0.15) * min(1.0, tpl_std / 18.0))
            if not is_right_col:
                left_zone_good += 1

        if len(screen_anchors) < 4:
            if fast_pan_hit or wing_zoom_hit:
                return self._match_atlas_anchors(sub_gray, scale_xy, full_w, full_h, pv, allow_fast_pan=False)
            return None

        # Update dynamic right-side native detail drawer occlusion state (1-frame instant mask on unambiguous occlusion!)
        if left_zone_good >= 4 and right_col_tested >= 2 and right_col_good == 0:
            self._right_drawer_open = True
        elif right_col_good >= 2 or (right_col_tested == 1 and right_col_good == 1):
            self._right_drawer_open = False

        scr_arr = np.array(screen_anchors, dtype=np.float64)
        nat_arr = np.array(native_matches, dtype=np.float64)
        w_arr = np.array(conf_weights, dtype=np.float64)

        # Pure-pan 2-DOF scale lock: while dragging with constant zoom (`fast_pan_hit`), keep `pv.scale` exact
        # whenever fixed-scale residual <= 1.65px (eliminates 0.4% scale wobble AND hits 99% GPU POI layout cache!).
        # The moment the user scrolls the mouse wheel, fixed-scale residual exceeds 1.65px and seamlessly unlocks 3-DOF zoom!
        refined_scale = pred_scale
        refined_left = pred_left
        refined_top = pred_top
        inlier_count = 0
        med_res = 99.0

        if fast_pan_hit or lock_scale:
            offs = nat_arr - scr_arr * pv.scale
            med_off = np.median(offs, axis=0)
            res0 = np.linalg.norm((offs - med_off) / max(1e-4, pv.scale), axis=1)
            act0 = res0 <= 2.4
            if int(act0.sum()) >= 4 and float(np.median(res0[act0])) <= 1.65:
                for h_d, h_c in ((1.35, 3.2), (0.85, 2.2)):
                    r_px = np.linalg.norm((offs - med_off) / max(1e-4, pv.scale), axis=1)
                    act = r_px <= h_c
                    if int(act.sum()) < 4:
                        break
                    hw = np.where(act, w_arr * np.minimum(1.0, h_d / np.maximum(r_px, 1e-3)), 0.0)
                    hw_s = float(hw.sum())
                    if hw_s > 1e-6:
                        med_off = np.sum((hw / hw_s)[:, None] * offs, axis=0)
                r_fin = np.linalg.norm((offs - med_off) / max(1e-4, pv.scale), axis=1)
                inl_m = r_fin <= 2.2
                inl_c = int(inl_m.sum())
                if inl_c >= 4:
                    m_r = float(np.median(r_fin[inl_m]))
                    if m_r <= 1.65:
                        refined_scale = pv.scale
                        refined_left = float(med_off[0])
                        refined_top = float(med_off[1])
                        inlier_count = inl_c
                        med_res = m_r

        if inlier_count < 4:
            refined_scale, refined_left, refined_top, inlier_count, med_res = self._fit_similarity_irls(
                scr_arr, nat_arr, w_arr, pred_scale, full_w, full_h
            )
        if inlier_count < 4 or med_res > 2.6:
            if fast_pan_hit or wing_zoom_hit:
                return self._match_atlas_anchors(sub_gray, scale_xy, full_w, full_h, pv, allow_fast_pan=False)
            return None

        # Ensure visible map intersection still overlaps canonical area bounds (allows natural overscroll margin)
        area = self.db.areas[aid]
        vis_cx, vis_cy = refined_left + 0.5 * full_w * refined_scale, refined_top + 0.5 * full_h * refined_scale
        if not (
            -0.35 * area.projection.width <= vis_cx <= 1.35 * area.projection.width
            and -0.35 * area.projection.height <= vis_cy <= 1.35 * area.projection.height
        ):
            return None

        return BigMapView(
            area_id=aid,
            area_name=pv.area_name,
            scale=refined_scale,
            left=refined_left,
            top=refined_top,
            inliers=inlier_count,
            residual_px=med_res,
            right_panel_occluded=self._right_drawer_open,
        )

    @staticmethod
    def _fit_similarity_irls(
        scr_arr: np.ndarray,
        nat_arr: np.ndarray,
        conf_w: np.ndarray,
        init_scale: float,
        full_w: int,
        full_h: int,
    ) -> tuple[float, float, float, int, float]:
        """Pairwise-median Theil-Sen scale initialization + 3-round screen-space Huber IRLS.
        Simultaneously handles large sudden wheel-zoom steps (>15%/frame) AND rejects 28px+ UI-occluded outliers!
        """
        scale = float(init_scale)
        n_pts = len(scr_arr)
        if n_pts >= 5:
            # Breakdown-point-resistant pairwise distance ratios across well-separated point pairs
            ii, jj = np.triu_indices(n_pts, k=1)
            d_scr = np.linalg.norm(scr_arr[ii] - scr_arr[jj], axis=1)
            valid_pairs = d_scr >= 120.0
            if int(valid_pairs.sum()) >= 4:
                d_nat = np.linalg.norm(nat_arr[ii[valid_pairs]] - nat_arr[jj[valid_pairs]], axis=1)
                med_sc = float(np.median(d_nat / d_scr[valid_pairs]))
                if 0.65 * init_scale <= med_sc <= 1.52 * init_scale:
                    scale = med_sc

        init_off = np.median(nat_arr - scr_arr * scale, axis=0)
        left, top = float(init_off[0]), float(init_off[1])

        for huber_delta, hard_cut in ((3.5, 9.0), (1.35, 3.8), (0.90, 2.5)):
            pred_scr = (nat_arr - np.array([left, top])) / max(1e-4, scale)
            res_px = np.linalg.norm(pred_scr - scr_arr, axis=1)
            active = res_px <= hard_cut
            if int(active.sum()) < 4:
                break
            w = np.where(active, conf_w * np.minimum(1.0, huber_delta / np.maximum(res_px, 1e-3)), 0.0)
            w_sum = float(w.sum())
            if w_sum <= 1e-6:
                break

            w_col = (w / w_sum)[:, None]
            scr_mean = np.sum(w_col * scr_arr, axis=0)
            nat_mean = np.sum(w_col * nat_arr, axis=0)
            c_scr = scr_arr - scr_mean
            c_nat = nat_arr - nat_mean

            # Only refine scale when active inliers span sufficient 2D baseline across the screen
            act_scr = scr_arr[active]
            span_x = float(act_scr[:, 0].max() - act_scr[:, 0].min())
            span_y = float(act_scr[:, 1].max() - act_scr[:, 1].min())
            denom = float(np.sum(w[:, None] * (c_scr**2)))
            if int(active.sum()) >= 5 and denom > 250.0 and (span_x >= 0.22 * full_w or span_y >= 0.22 * full_h):
                cand_scale = float(np.sum(w[:, None] * c_scr * c_nat) / denom)
                if 0.68 * init_scale <= cand_scale <= 1.46 * init_scale:
                    scale = cand_scale

            left = float(nat_mean[0] - scr_mean[0] * scale)
            top = float(nat_mean[1] - scr_mean[1] * scale)

        final_scr = (nat_arr - np.array([left, top])) / max(1e-4, scale)
        final_res = np.linalg.norm(final_scr - scr_arr, axis=1)
        inliers_mask = final_res <= 2.2
        inlier_cnt = int(inliers_mask.sum())
        med_inlier_res = float(np.median(final_res[inliers_mask])) if inlier_cnt > 0 else float(np.median(final_res))
        return scale, left, top, inlier_cnt, med_inlier_res

    def _sift_locate_big_map(
        self, small_gray: np.ndarray, fx: float, fy: float, full_w: int, full_h: int
    ) -> BigMapView | None:
        cv2.setNumThreads(4)
        try:
            return self._sift_locate_big_map_impl(small_gray, fx, fy, full_w, full_h)
        finally:
            cv2.setNumThreads(1)

    def _sift_locate_big_map_impl(
        self, small_gray: np.ndarray, fx: float, fy: float, full_w: int, full_h: int
    ) -> BigMapView | None:
        sh, sw = small_gray.shape
        mask = np.zeros_like(small_gray)
        mask[round(sh * 0.08) : round(sh * 0.90), round(sw * 0.03) : round(sw * 0.93)] = 255
        kps, desc = self._query_sift.detectAndCompute(small_gray, mask)
        if desc is None or len(kps) < 16:
            return None
        query_pts_small = np.float32([kp.pt for kp in kps])
        inv_f = np.array([1.0 / fx, 1.0 / fy], dtype=np.float32)
        query_pts_full = (query_pts_small + 0.5) * inv_f - 0.5

        preferred_order = sorted(
            self._atlas_sift.keys(),
            key=lambda aid: (0 if aid == self._snapshot.active_area_id else 1, aid),
        )
        candidates: list[BigMapView] = []
        mean_f = 0.5 * (fx + fy)
        reproj_thresh_full = 1.85 / max(0.15, mean_f)

        for aid in preferred_order:
            atlas_pts, matcher = self._atlas_sift[aid]
            pairs = matcher.knnMatch(desc, k=2)
            matches = [m for m, n in pairs if m.distance < 0.74 * n.distance]
            unique = {
                tuple(atlas_pts[m.trainIdx]): query_pts_full[m.queryIdx]
                for m in sorted(matches, key=lambda m: m.distance, reverse=True)
            }
            if len(unique) < 9:
                continue
            src_full = np.float32(list(unique.values()))
            dst_nat = np.float32(list(unique.keys()))
            affine, inlier_mask = cv2.estimateAffinePartial2D(
                dst_nat, src_full, ransacReprojThreshold=reproj_thresh_full, maxIters=1500
            )
            if affine is None or inlier_mask is None:
                continue
            if affine[0, 0] <= 0 or abs(affine[1, 0]) > 0.016 * affine[0, 0]:
                continue
            keep = inlier_mask.ravel().astype(bool)
            src_k, dst_k = src_full[keep], dst_nat[keep]
            init_sc = 1.0 / max(1e-4, float(affine[0, 0]))
            min_req_inliers = 9 if init_sc < 0.75 else 12
            if len(src_k) < min_req_inliers or cv2.contourArea(cv2.convexHull(src_k)) < 0.010 * full_w * full_h:
                continue

            src64 = src_k.astype(np.float64)
            dst64 = dst_k.astype(np.float64)
            scale_full, left_full, top_full, inl_cnt, err_full = self._fit_similarity_irls(
                src64, dst64, np.ones(len(src64), dtype=np.float64), init_sc, full_w, full_h
            )
            max_allow_err = max(2.4, min(3.8, 1.55 / max(0.25, scale_full)))
            if inl_cnt < min_req_inliers or err_full > max_allow_err:
                continue
            area = self.db.areas[aid]
            candidates.append(
                BigMapView(
                    area_id=aid,
                    area_name=area.name,
                    scale=scale_full,
                    left=left_full,
                    top=top_full,
                    inliers=inl_cnt,
                    residual_px=err_full,
                )
            )
            if inl_cnt >= 60 and err_full < 1.1:
                break

        if not candidates:
            return None
        candidates.sort(key=lambda v: v.inliers, reverse=True)
        if len(candidates) > 1 and candidates[0].inliers < 1.65 * candidates[1].inliers:
            return None
        return candidates[0]

    # -------------------------------------------------------------------------
    # Overworld Minimap Localization (Local Tracking + Cold-Start Global Search)
    # -------------------------------------------------------------------------
    def _extract_minimap_137(
        self,
        frame_bgr: np.ndarray,
        full_size: tuple[int, int] | None = None,
        mm_geom: tuple[float, float, float] | None = None,
    ) -> np.ndarray | None:
        if mm_geom is not None:
            cx, cy, u = mm_geom
            half = 68.5 * u
            y0, y1 = max(0, round(cy - half)), min(frame_bgr.shape[0], round(cy + half))
            x0, x1 = max(0, round(cx - half)), min(frame_bgr.shape[1], round(cx + half))
        else:
            w, h = full_size if full_size is not None else (frame_bgr.shape[1], frame_bgr.shape[0])
            y0, y1 = round(55 * h / 1080), round(192 * h / 1080)
            x0, x1 = round(77 * w / 1920), round(214 * w / 1920)
        if y1 > frame_bgr.shape[0] or x1 > frame_bgr.shape[1] or (y1 - y0) < 40 or (x1 - x0) < 40:
            return None
        region = frame_bgr[y0:y1, x0:x1, :3]
        if region.size == 0:
            return None
        return cv2.resize(
            region, (137, 137), interpolation=cv2.INTER_AREA if region.shape[0] > 137 else cv2.INTER_LINEAR
        )

    def _extract_minimap_full_246(
        self,
        frame_bgr: np.ndarray,
        full_size: tuple[int, int] | None = None,
        mm_geom: tuple[float, float, float] | None = None,
    ) -> np.ndarray | None:
        """Extract the FULL minimap circle (r_1080=92px / r_1440=122.7px, ~52.5m radius) at crisp 246x246 resolution."""
        if mm_geom is not None:
            cx, cy, u = mm_geom
            r = 92.0 * u
        else:
            w, h = full_size if full_size is not None else (frame_bgr.shape[1], frame_bgr.shape[0])
            cy = 123.5 * h / 1080.0
            cx = 145.5 * w / 1920.0
            r = 92.0 * h / 1080.0
        y0, y1 = max(0, round(cy - r)), min(frame_bgr.shape[0], round(cy + r))
        x0, x1 = max(0, round(cx - r)), min(frame_bgr.shape[1], round(cx + r))
        region = frame_bgr[y0:y1, x0:x1, :3]
        if region.size == 0 or min(region.shape[:2]) < 60:
            return None
        interp = cv2.INTER_AREA if region.shape[0] > 246 else cv2.INTER_LINEAR
        return cv2.resize(region, (246, 246), interpolation=interp)

    def _record_bigmap_hint(self, view: BigMapView, vw: int, vh: int, mono_now: float) -> None:
        area = self.db.areas.get(view.area_id)
        if area is None:
            return
        cx_n, cy_n = view.viewport_to_native(vw * 0.5, vh * 0.5)
        cx_n = float(np.clip(cx_n, 0.0, area.projection.width - 1.0))
        cy_n = float(np.clip(cy_n, 0.0, area.projection.height - 1.0))
        wx, wz = area.projection.pixel_to_world(cx_n, cy_n)
        self._last_bigmap_hint = (view.area_id, float(wx), float(wz), mono_now)

    def _preferred_overworld_area_id(self, prev: VisionSnapshot) -> int:
        if self._mm_area_id in self.db.areas:
            return int(self._mm_area_id)
        if self.gps is not None:
            gs = self.gps.get_snapshot()
            if gs.area_id in self.db.areas:
                return int(gs.area_id)
        if self._last_bigmap_hint is not None and self._last_bigmap_hint[0] in self.db.areas:
            return int(self._last_bigmap_hint[0])
        return prev.active_area_id if prev.active_area_id in self.db.areas else 100000

    def _coasted_overworld_pose(
        self, prev: VisionSnapshot, mono_now: float
    ) -> tuple[int, float, float, float, float, float, float] | None:
        """Hold valid overworld GPS pose for up to 6.5s across featureless lakes / stone plazas / dense icon bursts
        while player's minimap gold chevron is still visible (`heading is not None`), preventing false '待命' dropouts!
        """
        if self._mm_area_id is None or self._mm_area_id not in self.db.areas or not prev.player_known:
            return None
        if self._mm_last_fix_mono <= 0.0:
            return None
        dt = mono_now - self._mm_last_fix_mono
        if not (0.0 <= dt <= 6.5):
            return None
        aid = int(self._mm_area_id)
        # Gentle damped velocity coasting during first 0.85s (capped <= 5.5m) so crossing bridges feels seamless
        eff_t = min(dt, 0.85) * 0.65
        dx = float(np.clip(self._mm_vel_wx * eff_t, -5.5, 5.5))
        dz = float(np.clip(self._mm_vel_wz * eff_t, -5.5, 5.5))
        wx = self._mm_wx + dx
        wz = self._mm_wz + dz
        npx, npy = self.db.areas[aid].projection.world_to_pixel(wx, wz)
        z7x = 3072.0 + npx if aid == 200000 else npx
        z7y = 3072.0 + npy if aid == 200000 else npy
        return aid, wx, wz, npx, npy, z7x, z7y

    def _commit_minimap_fix(
        self, aid: int, wx: float, wz: float, scale: float, score: float, mono_now: float
    ) -> tuple[int, float, float, float]:
        if self._mm_area_id == aid and self._mm_last_fix_mono > 0.0:
            dt = mono_now - self._mm_last_fix_mono
            if 0.01 <= dt <= 1.5:
                inst_vx = (wx - self._mm_wx) / dt
                inst_vz = (wz - self._mm_wz) / dt
                spd = math.hypot(inst_vx, inst_vz)
                if spd <= 22.0:
                    self._mm_vel_wx = 0.55 * self._mm_vel_wx + 0.45 * inst_vx
                    self._mm_vel_wz = 0.55 * self._mm_vel_wz + 0.45 * inst_vz
                else:
                    self._mm_vel_wx, self._mm_vel_wz = 0.0, 0.0
            elif dt > 1.5:
                self._mm_vel_wx, self._mm_vel_wz = 0.0, 0.0
        else:
            self._mm_vel_wx, self._mm_vel_wz = 0.0, 0.0
        self._mm_area_id = aid
        self._mm_wx = wx
        self._mm_wz = wz
        self._mm_scale = scale
        self._mm_last_fix_mono = mono_now
        self._cold_candidate = None
        return aid, wx, wz, score

    def _prepare_clean_minimap_query(self, mm_bgr: np.ndarray) -> np.ndarray | None:
        """Inpaint bright white POI icons & mint completion badges inside the 137x137 minimap ring before bandpass
        filtering so dense city/puzzle clusters (20+ POIs in Polis) never corrupt terrain correlation!
        """
        hsv = cv2.cvtColor(mm_bgr, cv2.COLOR_BGR2HSV)
        ring = (self._MM_R2 < 68**2) & (self._MM_R2 > 18**2)
        icon_mask = (
            (((hsv[:, :, 2] >= 198) & (hsv[:, :, 1] <= 56))
             | ((hsv[:, :, 0] >= 62) & (hsv[:, :, 0] <= 98) & (hsv[:, :, 1] >= 95) & (hsv[:, :, 2] >= 165)))
            & ring
        ).astype(np.uint8)
        gray_u8 = cv2.cvtColor(mm_bgr, cv2.COLOR_BGR2GRAY)
        icon_px = int(icon_mask.sum())
        max_safe_px = int(ring.sum() * 0.36)
        if 10 <= icon_px <= max_safe_px:
            dil = cv2.dilate(icon_mask, np.ones((3, 3), dtype=np.uint8), iterations=1)
            if int(dil.sum()) <= max_safe_px:
                gray_u8 = cv2.inpaint(gray_u8, dil, 3.0, cv2.INPAINT_TELEA)
        query = _terrain_bandpass(gray_u8.astype(np.float32))
        if float((query[self._MM_MASK != 0] ** 2).mean()) < 0.055:
            return None
        return query

    def _track_overworld_minimap(
        self,
        frame_bgr: np.ndarray,
        full_size: tuple[int, int] | None = None,
        *,
        mono_now: float | None = None,
        mm_geom: tuple[float, float, float] | None = None,
    ) -> tuple[int, float, float, float] | None:
        t_mono = time.perf_counter() if mono_now is None else mono_now
        mm_bgr = self._extract_minimap_137(frame_bgr, full_size=full_size, mm_geom=mm_geom)
        if mm_bgr is None:
            return None
        query = self._prepare_clean_minimap_query(mm_bgr)
        if query is None:
            return None

        if self._mm_area_id is not None and self._mm_area_id in self._atlas_gray:
            aid_cur = self._mm_area_id
            # Tier 1: Ultra-fast 1.5ms local step
            res = self._local_minimap_step(aid_cur, query, radius=28)
            if res is not None:
                score, scale, wx, wz = res
                return self._commit_minimap_fix(aid_cur, wx, wz, scale, score, t_mono)

            # Tier 2: Sprint / symmetric city street grid step (continuity prior relaxes secondary-peak margin near center)
            res_wide = self._local_minimap_step(aid_cur, query, radius=58, near_continuity=True)
            if res_wide is not None:
                score, scale, wx, wz = res_wide
                return self._commit_minimap_fix(aid_cur, wx, wz, scale, score, t_mono)

            # Tier 3: City zoom-scale change (0.75x..1.26x) & 65m wide local re-acquire (throttled, NEVER wipes _mm_area_id!)
            since_fix = (t_mono - self._mm_last_fix_mono) if self._mm_last_fix_mono > 0.0 else 0.0
            if since_fix <= 20.0 and (t_mono - self._last_mm_wide_mono) >= 0.14:
                self._last_mm_wide_mono = t_mono
                res_multi = self._local_minimap_step(aid_cur, query, radius=76, multi_scale=True)
                if res_multi is not None:
                    score, scale, wx, wz = res_multi
                    return self._commit_minimap_fix(aid_cur, wx, wz, scale, score, t_mono)

            # Tier 4: Long-range waypoint teleport (>70m) or cross-map teleport check without prematurely dropping Coast Hold
            if since_fix >= 0.95 and (t_mono - self._last_mm_cold_mono) >= 0.22:
                self._last_mm_cold_mono = t_mono
                saved_pose = (self._mm_area_id, self._mm_wx, self._mm_wz, self._mm_scale)
                cold_hit = self._cold_start_minimap_search(query, mono_now=t_mono)
                if cold_hit is not None:
                    return cold_hit
                self._mm_area_id, self._mm_wx, self._mm_wz, self._mm_scale = saved_pose
            elif since_fix > 20.0:
                self._mm_area_id = None
                self._mm_scale = None
            return None

        # Instant 2ms Big-Map handoff when closing 'M' Big Map directly into Overworld!
        if self._last_bigmap_hint is not None:
            h_aid, h_wx, h_wz, h_mono = self._last_bigmap_hint
            if h_aid in self._atlas_gray and (t_mono - h_mono) <= 25.0:
                self._mm_wx, self._mm_wz, self._mm_scale = h_wx, h_wz, None
                res_hint = self._local_minimap_step(h_aid, query, radius=64, multi_scale=True)
                if res_hint is not None and res_hint[0] >= 0.42:
                    score, scale, wx, wz = res_hint
                    return self._commit_minimap_fix(h_aid, wx, wz, scale, score, t_mono)

        return self._cold_start_minimap_search(query, mono_now=t_mono)

    def _local_minimap_step(
        self,
        area_id: int,
        query_terrain: np.ndarray,
        *,
        radius: int = 28,
        near_continuity: bool = False,
        multi_scale: bool = False,
    ) -> tuple[float, float, float, float] | None:
        area = self.db.areas[area_id]
        ref_gray = self._atlas_gray[area_id]
        ah, aw = ref_gray.shape[:2]
        ratio = self._atlas_ratio[area_id]
        default_scale = 0.58 * area.projection.scale * ratio
        if multi_scale:
            scales = [default_scale * m for m in (1.0, 0.83, 1.15, 0.74, 1.26)]
        elif self._mm_scale is not None:
            scales = [self._mm_scale] if abs(self._mm_scale - default_scale) < 1e-4 else [self._mm_scale, default_scale]
        else:
            scales = list(default_scale * np.geomspace(0.72, 1.38, 11))

        center = np.array(area.projection.world_to_pixel(self._mm_wx, self._mm_wz), dtype=np.float32) * ratio - 0.5
        if not (-60 <= center[0] <= aw + 60 and -60 <= center[1] <= ah + 60):
            return None

        r = 68 + radius
        yy, xx = np.mgrid[-r : r + 1, -r : r + 1].astype(np.float32)

        best: tuple[float, float, float, float] | None = None
        for sc in scales:
            scf = np.float32(sc)
            tile = cv2.remap(
                ref_gray,
                (xx * scf + center[0]).astype(np.float32),
                (yy * scf + center[1]).astype(np.float32),
                cv2.INTER_LINEAR,
            )
            scores = cv2.matchTemplate(
                _terrain_bandpass(tile.astype(np.float32)), query_terrain, cv2.TM_CCORR_NORMED, mask=self._MM_MASK
            )
            scores[~np.isfinite(scores)] = -1.0
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            dist_from_center = math.hypot(x - radius, y - radius)
            is_near = near_continuity and (dist_from_center <= 26.0)
            min_score = 0.33 if is_near else 0.37
            min_margin = 0.038 if is_near else 0.058
            if score < min_score or (best is not None and score <= best[0]):
                continue
            other = scores.copy()
            other[max(0, y - 6) : y + 7, max(0, x - 6) : x + 7] = -1.0
            if score - float(other.max()) < min_margin:
                continue
            shift = np.array([x - radius, y - radius], dtype=np.float64)
            if 0 < x < 2 * radius and 0 < y < 2 * radius:
                for axis, (lo, hi) in enumerate(
                    ((scores[y, x - 1], scores[y, x + 1]), (scores[y - 1, x], scores[y + 1, x]))
                ):
                    curv = 2.0 * score - lo - hi
                    if curv > 1e-5:
                        shift[axis] += float(np.clip((hi - lo) / (2.0 * curv), -0.5, 0.5))
            native_px = (center.astype(np.float64) + shift * float(sc) + 0.5) / ratio
            wx, wz = area.projection.pixel_to_world(float(native_px[0]), float(native_px[1]))
            best = (float(score), float(sc), float(wx), float(wz))
        return best

    def _cold_start_minimap_search(
        self, query_terrain: np.ndarray, *, mono_now: float | None = None
    ) -> tuple[int, float, float, float] | None:
        t_mono = time.perf_counter() if mono_now is None else mono_now
        prefer_aid = self._preferred_overworld_area_id(self._snapshot)
        area_order = [prefer_aid] + [a for a in (100000, 101000, 200000) if a != prefer_aid]

        # Probe standard scales every call + 1 rotating city-zoom scale so single-frame latency stays fast (~40-75ms vs 560ms!)
        extra_scales = (0.83, 0.74, 1.24)
        rot_sc = extra_scales[self._cold_scale_cursor % len(extra_scales)]
        self._cold_scale_cursor += 1
        scale_mults = (1.0, 1.12, rot_sc)

        saved_wx, saved_wz, saved_sc = self._mm_wx, self._mm_wz, self._mm_scale
        candidates_ranked: list[tuple[float, int, float, float, float]] = []
        try:
            for aid in area_order:
                if aid not in self._atlas_terrain_cold:
                    continue
                area = self.db.areas[aid]
                atlas_t, rm = self._atlas_terrain_cold[aid]
                base_sc = 0.58 * area.projection.scale * rm
                coarse_peaks: list[tuple[float, float, float, float]] = []
                for mult in scale_mults:
                    tpl_sz = max(24, int(round(137 * base_sc * mult)))
                    if tpl_sz >= atlas_t.shape[0] - 8:
                        continue
                    q_small = cv2.resize(query_terrain, (tpl_sz, tpl_sz), interpolation=cv2.INTER_AREA)
                    m_float = cv2.resize(self._MM_MASK.astype(np.float32), (tpl_sz, tpl_sz), interpolation=cv2.INTER_LINEAR)
                    valid = m_float > 0.5
                    if not np.any(valid):
                        continue
                    q_win = (q_small - float(q_small[valid].mean())) * m_float
                    scores = cv2.matchTemplate(atlas_t, q_win, cv2.TM_CCOEFF_NORMED)
                    scores[~np.isfinite(scores)] = -1.0
                    for _ in range(2):
                        _, vm, _, (mx, my) = cv2.minMaxLoc(scores)
                        cx_n = (mx + tpl_sz * 0.5) / rm
                        cy_n = (my + tpl_sz * 0.5) / rm
                        wxc, wzc = area.projection.pixel_to_world(cx_n, cy_n)
                        coarse_peaks.append((float(vm), mult, float(wxc), float(wzc)))
                        pad = max(8, tpl_sz // 2)
                        scores[max(0, my - pad) : my + pad + 1, max(0, mx - pad) : mx + pad + 1] = -1.0

                coarse_peaks.sort(key=lambda it: it[0], reverse=True)
                best_in_area: tuple[float, int, float, float, float] | None = None
                for _, mult, wxc, wzc in coarse_peaks[:2]:
                    self._mm_wx, self._mm_wz = wxc, wzc
                    self._mm_scale = 0.58 * area.projection.scale * self._atlas_ratio[aid] * mult
                    fine = self._local_minimap_step(aid, query_terrain, radius=24)
                    if fine is not None and (best_in_area is None or fine[0] > best_in_area[0]):
                        best_in_area = (fine[0], aid, fine[1], fine[2], fine[3])
                if best_in_area is not None:
                    candidates_ranked.append(best_in_area)
                    # Early exit when preferred area locks with unmistakable high confidence (>= 0.60)!
                    if aid == prefer_aid and best_in_area[0] >= 0.60:
                        break
        finally:
            self._mm_wx, self._mm_wz, self._mm_scale = saved_wx, saved_wz, saved_sc

        if not candidates_ranked:
            return None
        candidates_ranked.sort(key=lambda it: it[0], reverse=True)
        if len(candidates_ranked) >= 2 and (candidates_ranked[0][0] - candidates_ranked[1][0]) < 0.045:
            return None

        score, aid, sc, wx, wz = candidates_ranked[0]
        # High-confidence fine-verified match (>= 0.54) locks immediately on frame #1!
        if score >= 0.54:
            return self._commit_minimap_fix(aid, wx, wz, sc, score, t_mono)

        now = time.time()
        if self._cold_candidate is not None:
            c_aid, c_wx, c_wz, c_ts = self._cold_candidate
            if c_aid == aid and (now - c_ts) <= 3.5 and math.hypot(wx - c_wx, wz - c_wz) <= 28.0:
                return self._commit_minimap_fix(aid, wx, wz, sc, score, t_mono)
        self._cold_candidate = (aid, wx, wz, now)
        return None

    # -------------------------------------------------------------------------
    # Tri-State Minimap Auto-Verifier + On-Spot (<=7.5m) Stand-Still Chest/Wumi Empty Verifier
    # -------------------------------------------------------------------------
    _CHECKMARK_ONLY_CATS = frozenset({"challenge", "exploration_challenge", "puzzle_thunder", "playable"})
    _ON_SPOT_ONLY_CATS = frozenset({"chest", "wumi"})
    _OBS_MAX_GAP_SEC = 4.5

    @staticmethod
    def _is_safe_on_spot_empty_screen(
        frame_bgr: np.ndarray,
        *,
        probes: dict[str, np.ndarray] | None = None,
        full_h: int | None = None,
    ) -> bool:
        """Guardrail for <=7.5m on-spot chest/wumi empty auto-verification:
        1. Reject if top boss health bar is active (combat in progress -> camp chest may still be locked!).
        2. Reject if bright white '[F]' interaction keycap badge is popped up on middle-right screen (unopened chest right in front!).
        """
        if probes is not None and "boss_bar" in probes and "f_prompt" in probes:
            top_hp = probes["boss_bar"]
            f_zone = probes["f_prompt"][:, :, :3]
            h = full_h if full_h is not None else 1440
        else:
            h, w = frame_bgr.shape[:2]
            top_hp = frame_bgr[round(0.036 * h) : round(0.066 * h), round(0.38 * w) : round(0.62 * w)]
            f_zone = frame_bgr[round(0.45 * h) : round(0.64 * h), round(0.57 * w) : round(0.72 * w), :3]
        if top_hp.size > 0:
            b_c, g_c, r_c = top_hp[:, :, 0].astype(np.int16), top_hp[:, :, 1].astype(np.int16), top_hp[:, :, 2].astype(np.int16)
            red_ratio = float(np.count_nonzero((r_c >= 180) & (r_c - g_c >= 85) & (r_c - b_c >= 75))) / float(r_c.size)
            if red_ratio >= 0.14:
                return False

        # 2. Middle-right '[F] 开启 / 调查' interaction keycap prompt check (x in 0.57..0.72, y in 0.45..0.64)
        if f_zone.size > 0:
            fz_hsv = cv2.cvtColor(f_zone, cv2.COLOR_BGR2HSV)
            bright_key = ((fz_hsv[:, :, 2] >= 228) & (fz_hsv[:, :, 1] <= 28)).astype(np.uint8)
            num_k, _, k_stats, _ = cv2.connectedComponentsWithStats(bright_key)
            unit = h / 1080.0
            min_side = max(12, round(17 * unit))
            max_side = round(38 * unit)
            for ki in range(1, num_k):
                _, _, kw, kh, karea = k_stats[ki]
                # Square bright-white '[F]' keycap pill with high fill ratio
                if min_side <= kw <= max_side and min_side <= kh <= max_side and abs(kw - kh) <= max(4, round(6 * unit)):
                    fill = float(karea) / float(max(1, kw * kh))
                    if 0.45 <= fill <= 1.0:
                        return False
        return True

    def _extract_all_minimap_icon_blobs(self, mm_246_bgr: np.ndarray) -> list[dict[str, Any]]:
        """Extract all pure-white POI icon blobs across the entire 246x246 minimap disk once,
        and classify whether each icon carries a bottom-right mint-green '✓' badge.
        """
        hsv = cv2.cvtColor(mm_246_bgr, cv2.COLOR_BGR2HSV)
        white = ((hsv[:, :, 2] >= 200) & (hsv[:, :, 1] <= 54) & (self._MM246_DISK_MASK != 0)).astype(np.uint8)
        num, _, stats, cents = cv2.connectedComponentsWithStats(white)

        blobs: list[dict[str, Any]] = []
        for i in range(1, num):
            bx, by, bw, bh, area = stats[i]
            if area < 36 or bw < 6 or bh < 6 or bw > 48 or bh > 48:
                continue
            cx, cy = float(cents[i][0]), float(cents[i][1])
            r_disk = math.hypot(cx - 123.0, cy - 123.0)
            if not (25.0 <= r_disk <= 113.5):
                continue

            has_check = False
            gx0 = max(0, int(round(bx + bw * 0.28)))
            gy0 = max(0, int(round(by + bh * 0.36)))
            gx1 = min(246, int(round(bx + bw + 8)))
            gy1 = min(246, int(round(by + bh + 8)))
            br_hsv = hsv[gy0:gy1, gx0:gx1]
            if br_hsv.size > 0:
                check_stroke = (
                    (br_hsv[:, :, 0] >= 68)
                    & (br_hsv[:, :, 0] <= 86)
                    & (br_hsv[:, :, 1] >= 65)
                    & (br_hsv[:, :, 1] <= 175)
                    & (br_hsv[:, :, 2] >= 178)
                ).astype(np.uint8)
                dark_disc = ((br_hsv[:, :, 2] >= 65) & (br_hsv[:, :, 2] <= 122)).astype(np.uint8)
                disc_dilated = cv2.dilate(dark_disc, np.ones((5, 5), np.uint8))
                enclosed_check_px = int(np.count_nonzero(check_stroke & disc_dilated))
                disc_px = int(np.count_nonzero(dark_disc))
                if enclosed_check_px >= 6 and disc_px >= 18:
                    has_check = True

            blobs.append({
                "idx": len(blobs),
                "cx": cx,
                "cy": cy,
                "area": int(area),
                "has_check": has_check,
            })
        return blobs

    def _run_minimap_auto_verifier(
        self,
        frame_bgr: np.ndarray,
        area_id: int,
        player_wx: float,
        player_wz: float,
        loc_score: float,
        now: float,
        *,
        full_size: tuple[int, int] | None = None,
        probes: dict[str, np.ndarray] | None = None,
        mm_geom: tuple[float, float, float] | None = None,
    ) -> list[dict[str, Any]]:
        self._sync_profile()
        if loc_score < 0.43:
            self._obs_state.clear()
            self._last_ver_pos = None
            return []
        if not (self.db.auto_verify_kibo_puzzle or self.db.auto_verify_chest_wumi or self.db.auto_verify_astraxiom):
            return []

        # Compute real horizontal movement speed (m/s) to distinguish deliberate on-spot inspection vs sprinting/flying past!
        speed_mps = 0.0
        if self._last_ver_pos is not None:
            p_aid, prev_wx, prev_wz, prev_ts = self._last_ver_pos
            dt_pos = now - prev_ts
            if p_aid == area_id and 0.02 <= dt_pos <= 3.0:
                speed_mps = math.hypot(player_wx - prev_wx, player_wz - prev_wz) / dt_pos
        self._last_ver_pos = (area_id, player_wx, player_wz, now)
        is_standing_still = speed_mps <= 2.4
        fh = full_size[1] if full_size is not None else frame_bgr.shape[0]
        on_spot_screen_clear = (
            self._is_safe_on_spot_empty_screen(frame_bgr, probes=probes, full_h=fh) if is_standing_still else False
        )

        mm_246 = self._extract_minimap_full_246(frame_bgr, full_size=full_size, mm_geom=mm_geom)
        if mm_246 is None or area_id not in self._atlas_bgr:
            return []

        area = self.db.areas[area_id]
        ratio = self._atlas_ratio[area_id]
        sc_1080 = self._mm_scale if self._mm_scale is not None else (0.58 * area.projection.scale * ratio)
        sc_246 = sc_1080 * (184.0 / 246.0)
        p_npx, p_npy = area.projection.world_to_pixel(player_wx, player_wz)

        candidates = self.db.auto_verify_pois_by_area.get(area_id, [])

        # Release undo suppression once the player walks >58m away from the undone POI
        if self._undo_suppressed_pois:
            for pid in list(self._undo_suppressed_pois):
                p_obj = self.db.poi_by_id.get(pid)
                if p_obj is None or p_obj.area_id != area_id:
                    self._undo_suppressed_pois.discard(pid)
                elif math.hypot(p_obj.world_x - player_wx, p_obj.world_z - player_wz) > 58.0:
                    self._undo_suppressed_pois.discard(pid)

        nearby_projected: list[tuple[PoiEntry, float, float, float, float]] = []
        nearby_ids: set[str] = set()
        for poi in candidates:
            dist_m = math.hypot(poi.world_x - player_wx, poi.world_z - player_wz)
            if dist_m <= 54.0:
                u246 = 123.0 + (poi.native_px - p_npx) * ratio / sc_246
                v246 = 123.0 + (poi.native_py - p_npy) * ratio / sc_246
                r246 = math.hypot(u246 - 123.0, v246 - 123.0)
                nearby_projected.append((poi, dist_m, u246, v246, r246))
                nearby_ids.add(poi.id)

        # Reset streaks for POIs that have left the minimap vicinity so stale visits never accumulate
        for tracked_pid in list(self._obs_state.keys()):
            if tracked_pid not in nearby_ids:
                self._obs_state.pop(tracked_pid, None)

        # Global 1-to-1 greedy nearest-distance assignment between detected white blobs and nearby POIs
        blobs = self._extract_all_minimap_icon_blobs(mm_246)
        pairs: list[tuple[float, str, int]] = []
        for poi, _, u246, v246, _ in nearby_projected:
            for b in blobs:
                d = math.hypot(b["cx"] - u246, b["cy"] - v246)
                if d <= 19.5:
                    pairs.append((d, poi.id, b["idx"]))
        pairs.sort(key=lambda item: item[0])

        assigned_blob_for_poi: dict[str, dict[str, Any]] = {}
        used_blobs: set[int] = set()
        for d, pid, b_idx in pairs:
            if pid not in assigned_blob_for_poi and b_idx not in used_blobs:
                # Do not assign a single checkmark/icon simultaneously to exact-coincident sibling IDs unless unambiguous
                assigned_blob_for_poi[pid] = blobs[b_idx]
                used_blobs.add(b_idx)

        mm_hsv = cv2.cvtColor(mm_246, cv2.COLOR_BGR2HSV)
        nearby_report: list[dict[str, Any]] = []

        for poi, dist_m, u246, v246, r246 in nearby_projected:
            if poi.category == "astraxiom" and not self.db.auto_verify_astraxiom:
                continue
            if poi.category in self._ON_SPOT_ONLY_CATS and not self.db.auto_verify_chest_wumi:
                continue
            if poi.category not in ("astraxiom", *self._ON_SPOT_ONLY_CATS) and not self.db.auto_verify_kibo_puzzle:
                continue
            if self.db.is_done(poi.id):
                continue

            if poi.id in self._undo_suppressed_pois:
                nearby_report.append({
                    "id": poi.id,
                    "name": poi.name,
                    "category_label": poi.category_label,
                    "dist_m": round(dist_m, 1),
                    "u_mm": round(u246, 1),
                    "v_mm": round(v246, 1),
                    "quiet_hits": 0,
                    "alert_hits": 0,
                    "check_hits": 0,
                    "state": "undo_cooldown",
                })
                continue

            st = self._obs_state.setdefault(poi.id, {"quiet": 0, "alert": 0, "check": 0, "spot": 0, "last_ts": 0.0})
            if st["last_ts"] > 0.0 and (now - st["last_ts"]) > self._OBS_MAX_GAP_SEC:
                st["quiet"] = 0
                st["alert"] = 0
                st["check"] = 0
                st["spot"] = 0

            zone_state = "outer_ring"

            # Branch A: Close-range On-Spot Stand-Still Inspection (dist_m <= 7.5m)
            # Handles Chests & Wumi (which don't emit far minimap icons) AND inner-arrow blindspot (<8.8m) puzzles!
            if dist_m <= 7.5 and poi.category not in self._CHECKMARK_ONLY_CATS:
                if is_standing_still and on_spot_screen_clear:
                    zone_state = f"on_spot_inspecting({st['spot']}/3)"
                    if now - st["last_ts"] >= 0.32 or st["spot"] == 0:
                        st["spot"] += 1
                        st["last_ts"] = now
                        if st["spot"] >= 3:
                            rec = self.db.mark_done(poi.id, source="auto_minimap", distance_m=dist_m)
                            if rec is not None:
                                zone_state = "auto_marked_done_on_spot"
                                self.push_toast(
                                    f"已自动核销{poi.name}",
                                    f"脚下 {dist_m:.1f}m 停步确认已拿空（若在高低层按 {self.db.hotkey_undo_mark} 撤销）",
                                    kind="auto_done",
                                )
                else:
                    # Moving fast / in combat / '[F]' prompt active -> reset spot streak so sprinting never false-clears!
                    st["spot"] = 0
                    zone_state = "on_spot_moving_or_busy"

            # Branch B: Minimap 246x246 Annulus Tri-State Recognition (r246 in [20..111], ~8.6m .. 48.5m)
            elif 20.0 <= r246 <= 111.0 and 8.5 <= dist_m <= 48.5:
                st["spot"] = 0
                matched_blob = assigned_blob_for_poi.get(poi.id)
                if matched_blob is not None:
                    verdict = "done_checkmark" if matched_blob["has_check"] else "active_icon"
                else:
                    crowded_by_other = any(
                        math.hypot(b["cx"] - u246, b["cy"] - v246) < 16.0 for b in blobs
                    )
                    ix, iy = int(round(u246)), int(round(v246))
                    local_patch = mm_hsv[max(0, iy - 10) : min(246, iy + 11), max(0, ix - 10) : min(246, ix + 11)]
                    valid_teal_bg = (
                        local_patch.size > 0
                        and float(local_patch[:, :, 2].mean()) >= 28.0
                        and float(local_patch[:, :, 1].mean()) >= 35.0
                    )
                    if crowded_by_other or not valid_teal_bg or (poi.id in self._coincident_poi_ids):
                        verdict = "unknown"
                    else:
                        verdict = "quiet_terrain"

                if verdict == "done_checkmark" and poi.id not in self._coincident_poi_ids:
                    zone_state = f"checkmark_hit({st['check'] + 1}/2)"
                    if now - st["last_ts"] >= 0.20 or st["check"] == 0:
                        st["check"] += 1
                        st["alert"] = 0
                        st["quiet"] = 0
                        st["last_ts"] = now
                        if st["check"] >= 2:
                            rec = self.db.mark_done(poi.id, source="auto_minimap", distance_m=dist_m)
                            if rec is not None:
                                zone_state = "auto_marked_done_checkmark"
                                self.push_toast(
                                    f"识别到小地图 ✓ 已完成{poi.category_label}",
                                    f"{poi.name}（{dist_m:.0f}m 处检测到完成对勾 · {self.db.hotkey_undo_mark} 可撤销）",
                                    kind="auto_done",
                                )
                elif verdict == "active_icon":
                    zone_state = "active_icon_undone"
                    st["alert"] += 1
                    st["quiet"] = 0
                    st["check"] = 0
                    st["last_ts"] = now
                    if st["alert"] >= 2:
                        if self.db.mark_verified_undone(poi.id):
                            self.push_toast(
                                f"小地图发现未做{poi.category_label}",
                                f"{poi.name}（距离 {dist_m:.0f}m 亮出未做图标，已在大地图高亮锁定）",
                                kind="verified_undone",
                            )
                elif verdict == "quiet_terrain":
                    # Never far-clear Chest/Wumi or Checkmark-only Challenges on quiet minimap!
                    if (
                        poi.category not in self._CHECKMARK_ONLY_CATS
                        and poi.category not in self._ON_SPOT_ONLY_CATS
                        and r246 <= 99.0
                        and dist_m <= 43.0
                    ):
                        zone_state = f"quiet_observing({st['quiet']}/3)"
                        if now - st["last_ts"] >= 0.30:
                            st["quiet"] += 1
                            st["alert"] = 0
                            st["check"] = 0
                            st["last_ts"] = now
                            if st["quiet"] >= 3:
                                rec = self.db.mark_done(poi.id, source="auto_minimap", distance_m=dist_m)
                                if rec is not None:
                                    zone_state = "auto_marked_done_quiet"
                                    self.push_toast(
                                        f"已自动核销{poi.category_label}",
                                        f"{poi.name}（{dist_m:.0f}m 路过小地图无反应 · {self.db.hotkey_undo_mark} 可撤销）",
                                        kind="auto_done",
                                    )
                    else:
                        zone_state = "on_spot_or_checkmark_waiting"
                else:
                    zone_state = "ambiguous_hold"
            else:
                st["quiet"] = 0
                st["check"] = 0
                st["spot"] = 0

            nearby_report.append({
                "id": poi.id,
                "name": poi.name,
                "category_label": poi.category_label,
                "dist_m": round(dist_m, 1),
                "u_mm": round(u246, 1),
                "v_mm": round(v246, 1),
                "quiet_hits": st["quiet"],
                "alert_hits": st["alert"],
                "check_hits": st["check"],
                "state": zone_state,
            })

        nearby_report.sort(key=lambda item: item["dist_m"])
        return nearby_report[:8]

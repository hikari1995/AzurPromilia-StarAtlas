"""Native Win32 + PyQt6 1:1 physical-pixel map layer for Azur Promilia.

Key native-feel breakthroughs:
- Ignores cursor recentering when tracking map movement.
- Subpixel QRectF bilinear sprite blitting while moving + crisp half-pixel lock when stationary.
- Authentic 3-layer Azur Promilia boss emblems (mapnode_boss_sjbg + circular boss portrait + dragon ring),
  authentic game chest medallions (mapnode_box), and subtle teardrop pin-tips pointing to exact terrain coordinates.
- Halo-stroked floating map typography (zero ugly black-rectangle plaster boxes obscuring terrain!).
- Native-coordinate spatial LOD clustering at wide zoom + arc-length equidistant route arrowheads.
- Safe Native Game HUD Exclusion Clip Path (auto-masks top-left return bar, bottom HUD controls, and dynamically
  detected right-hand game detail drawer so markers tuck underneath game UI like a true engine canvas layer).
"""

from __future__ import annotations

from collections import OrderedDict
import ctypes
from ctypes import wintypes
import math
import threading
import time
import webbrowser
from typing import Any

import numpy as np
from PyQt6.QtCore import QAbstractNativeEventFilter, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QCursor,
    QFont,
    QFontMetricsF,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

from .app_meta import APP_NAME, OVERLAY_TITLE, STATIC_DIR
import win32con
import win32gui

from .database import GROUP_META, MapDatabase, RAW_APBM_DIR
from .feature_modules import is_enabled
from .hotkeys import ForegroundHotkeys, run_hotkey
from .kibo_render import build_collect_zones, collect_zone_sprite, habitat_sprite, place_habitat
from .modules.quiet_hud import should_hide_passive_hud
from .modules import sweep_footprint
from .modules import free_follow_compass as follow
from .raw_input_atw import WM_INPUT
from .star_compass_render import COMPASS_FRAME_S, _StarCompassSmoother, paint_star_compass
from .vision_engine import VisionEngine, VisionSnapshot

ICONS_DIR = RAW_APBM_DIR / "maps" / "poi" / "icons"
APP_ICON_PATH = STATIC_DIR / "assets" / "lumi_icon.png"

HOTKEY_TOGGLE_INTERACTIVE = 9101  # F8
HOTKEY_TOGGLE_ALT_M = 9102        # Alt+M
HOTKEY_OPEN_WEB = 9104            # F9

MOD_NOREPEAT = 0x4000
WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

QUICK_BAR_GROUPS = [
    "kibo_puzzle",
    "chest",
    "daily_chest",
    "astraxiom",
    "wumi",
    "egg",
    "boss",
    "challenge",
    "capturable_kibo",
]


class _HotkeyEventFilter(QAbstractNativeEventFilter):
    def __init__(self, hk_callback: Any, raw_input_callback: Any) -> None:
        super().__init__()
        self._hk_callback = hk_callback
        self._raw_input_callback = raw_input_callback

    def nativeEventFilter(self, event_type: Any, message: Any) -> tuple[bool, int]:
        if event_type in (
            b"windows_generic_MSG",
            "windows_generic_MSG",
            b"windows_dispatcher_MSG",
            "windows_dispatcher_MSG",
        ):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_INPUT:
                self._raw_input_callback(int(msg.lParam))
                return False, 0
            if msg.message == win32con.WM_HOTKEY:
                self._hk_callback(int(msg.wParam))
                return True, 0
        return False, 0


class MoonlightTransparentOverlay(QWidget):
    """Frameless topmost transparent canvas aligned to the game's 16:9 viewport."""

    frameReadySignal = pyqtSignal()
    interactiveRequestSignal = pyqtSignal(object, object)  # (desired: bool | None, reply_box: dict | None)

    def __init__(
        self,
        db: MapDatabase,
        engine: VisionEngine,
        web_port: int = 18765,
        *,
        register_hotkeys: bool = True,
        enable_tray: bool = True,
    ) -> None:
        super().__init__()
        self.db = db
        self.engine = engine
        self.web_port = web_port
        self.interactive = False
        self.gps_draw_mode = False
        self._draw_key_down = False
        self.exclude_from_capture = True
        self._capture_affinity_ok = False
        self._register_hotkeys_enabled = register_hotkeys
        self._custom_keys = ForegroundHotkeys()

        self._pixmaps: dict[str, QPixmap] = {}
        self._marker_sprites: OrderedDict[tuple[Any, ...], tuple[QPixmap, float, float]] = OrderedDict()
        self._cluster_sprites: OrderedDict[tuple[str, int, int], tuple[QPixmap, float]] = OrderedDict()
        self._label_sprites: OrderedDict[tuple[str, str, int, bool], QPixmap] = OrderedDict()
        self._top_pill_cache: tuple[str, float, QPixmap] | None = None
        self._route_np_cache: dict[int, list[tuple[str, np.ndarray]]] = {}
        self._pan_plan_cache: tuple[Any, float, float, float, float, list[Any], list[Any]] | None = None
        self._prev_paint_scale: float = 0.0

        self._last_paint_sig: tuple[Any, ...] | None = None
        self._compass_smoother = _StarCompassSmoother()
        self._center_alert = follow.CenterAlert()
        self._toolbar_hitboxes: list[tuple[QRectF, str, str]] = []
        self._rendered_pois: list[tuple[float, float, float, dict[str, Any]]] = []
        self._hovered_poi: dict[str, Any] | None = None
        self._paint_pending = False
        self._in_big_map = False
        self._last_atw_repaint_mono = 0.0

        self.setWindowTitle(OVERLAY_TITLE)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setMouseTracking(True)
        self.setGeometry(0, 0, 1920, 1080)

        self._u32 = ctypes.windll.user32
        self._hk_filter: _HotkeyEventFilter | None = None
        if self._register_hotkeys_enabled and QApplication.instance() is not None:
            self._hk_filter = _HotkeyEventFilter(self._on_global_hotkey, self._on_wm_input)
            QApplication.instance().installNativeEventFilter(self._hk_filter)

        self._tray: QSystemTrayIcon | None = None
        if enable_tray:
            self._init_tray()

        self.show()
        self._force_win32_show_noactivate()
        self._apply_click_through(True)
        self._apply_capture_affinity()
        if self._register_hotkeys_enabled:
            self._register_hotkeys()
            self.engine.atw.register_hwnd(int(self.winId()))

        self.frameReadySignal.connect(self._on_engine_frame_ready, Qt.ConnectionType.QueuedConnection)
        self.interactiveRequestSignal.connect(self._handle_interactive_request, Qt.ConnectionType.QueuedConnection)
        self.engine.on_frame_updated = self._notify_from_vision_thread

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._timer.start(16)

    def _notify_from_vision_thread(self) -> None:
        if not self._paint_pending:
            self._paint_pending = True
            self.frameReadySignal.emit()

    def _on_wm_input(self, lparam: int) -> None:
        """1000Hz USB HID Raw Mouse callback: immediately triggers 165Hz ATW warp paint on active map drag!"""
        moved = self.engine.atw.handle_wm_input(lparam)
        if moved and self._in_big_map and not self.interactive:
            now_m = time.perf_counter()
            if (now_m - self._last_atw_repaint_mono) >= 0.0055:  # Cap synchronous ATW warps to 180 FPS (5.5ms)
                self._last_atw_repaint_mono = now_m
                self.update()

    def _on_engine_frame_ready(self) -> None:
        self._paint_pending = False
        self._tick()

    def closeEvent(self, event: Any) -> None:
        if self._register_hotkeys_enabled:
            for hk_id in (HOTKEY_TOGGLE_INTERACTIVE, HOTKEY_TOGGLE_ALT_M, HOTKEY_OPEN_WEB):
                try:
                    self._u32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
        if self._hk_filter is not None and QApplication.instance() is not None:
            try:
                QApplication.instance().removeNativeEventFilter(self._hk_filter)
            except Exception:
                pass
        if self._tray is not None:
            self._tray.hide()
        super().closeEvent(event)

    def _init_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = (
            QIcon(str(APP_ICON_PATH))
            if APP_ICON_PATH.exists()
            else self.style().standardIcon(self.style().StandardPixmap.SP_TitleBarMenuButton)
        )
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip(APP_NAME)
        menu = QMenu()

        act_web = QAction("打开独立星图 (F9)", self)
        act_web.triggered.connect(self.open_companion_web)
        menu.addAction(act_web)

        self._act_inter = QAction("切换叠加层鼠标点选 / 穿透 (F8)", self)
        self._act_inter.triggered.connect(lambda: self.set_interactive(None))
        menu.addAction(self._act_inter)

        act_undo = QAction("撤销最近核销", self)
        act_undo.triggered.connect(self.undo_last_auto)
        menu.addAction(act_undo)

        self._act_capture = QAction("截屏隐身防自遮挡（已开启）", self)
        self._act_capture.setCheckable(True)
        self._act_capture.setChecked(True)
        self._act_capture.triggered.connect(self.toggle_capture_exclusion)
        menu.addAction(self._act_capture)

        menu.addSeparator()
        act_quit = QAction("退出点位投影层", self)
        act_quit.triggered.connect(QApplication.instance().quit)
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda reason: self.open_companion_web() if reason == QSystemTrayIcon.ActivationReason.DoubleClick else None
        )
        tray.show()
        self._tray = tray

    def _register_hotkeys(self) -> None:
        self._u32.RegisterHotKey(None, HOTKEY_TOGGLE_INTERACTIVE, MOD_NOREPEAT, win32con.VK_F8)
        self._u32.RegisterHotKey(None, HOTKEY_TOGGLE_ALT_M, win32con.MOD_ALT | MOD_NOREPEAT, ord("M"))
        self._u32.RegisterHotKey(None, HOTKEY_OPEN_WEB, MOD_NOREPEAT, win32con.VK_F9)

    def _poll_draw_key(self, snap, key_state) -> None:
        # Poll F6 only for the foreground map. Do not reserve it in other apps.
        down = (snap.mode == "big_map" and snap.big_map_view is not None and self.engine.gps is not None
                and self.db.overlay_bigmap_enabled and is_enabled("quiet_hud")
                and bool(key_state(win32con.VK_F6) & 0x8000))
        pressed = down and not self._draw_key_down
        self._draw_key_down = down
        if not pressed or any(key_state(vk) & 0x8000 for vk in (0x10, 0x11, 0x12, 0x5B, 0x5C)):
            return
        if self.gps_draw_mode:
            self.set_interactive(False, silent=True)
        else:
            self._toolbar_hitboxes.clear()
            self.gps_draw_mode = True
            self.set_interactive(True, silent=True)
            self.setCursor(Qt.CursorShape.CrossCursor)
            self.update()

    def _on_global_hotkey(self, hk_id: int) -> None:
        if hk_id in (HOTKEY_TOGGLE_INTERACTIVE, HOTKEY_TOGGLE_ALT_M):
            self.set_interactive(None)
        elif hk_id == HOTKEY_OPEN_WEB:
            self.open_companion_web()

    def open_companion_web(self) -> None:
        webbrowser.open(f"http://127.0.0.1:{self.web_port}/")

    def undo_last_auto(self) -> None:
        try:
            run_hotkey("hotkey_undo_mark", self.db, self.engine, self.engine.gps)
        except OSError:
            self.engine.push_toast("撤销失败", "无法保存进度", kind="info")

    def request_set_interactive(self, desired: bool | None = None) -> bool:
        """Thread-safe entrypoint callable from Uvicorn/FastAPI worker threads via Qt queued signal."""
        if threading.current_thread() is threading.main_thread():
            return self.set_interactive(desired)
        box: dict[str, Any] = {"event": threading.Event(), "result": self.interactive}
        self.interactiveRequestSignal.emit(desired, box)
        box["event"].wait(timeout=1.0)
        return bool(box["result"])

    def _handle_interactive_request(self, desired: Any, box: Any) -> None:
        res = self.set_interactive(desired if isinstance(desired, bool) else None)
        if isinstance(box, dict) and "event" in box:
            box["result"] = res
            box["event"].set()

    def toggle_interactive(self) -> bool:
        return self.set_interactive(None)

    def set_interactive(self, desired: bool | None = None, *, silent: bool = False) -> bool:
        new_val = (not self.interactive) if desired is None else bool(desired)
        if new_val == self.interactive:
            return self.interactive
        self.interactive = new_val
        self._apply_click_through(not self.interactive)
        if self.interactive:
            try:
                self._u32.ClipCursor(None)
            except Exception:
                pass
            self.setCursor(Qt.CursorShape.ArrowCursor)
        else:
            self._hovered_poi = None
            self.gps_draw_mode = False
        if not silent:
            state_str = "已开启鼠标点选（点击图标标完成 · 再按 F8 恢复穿透）" if self.interactive else "已恢复 100% 鼠标穿透"
            self.engine.push_toast("大地图点选模式", state_str, kind="mode")
        self.update()
        return self.interactive

    def _apply_capture_affinity(self) -> None:
        try:
            hwnd = int(self.winId())
            flag = WDA_EXCLUDEFROMCAPTURE if self.exclude_from_capture else WDA_NONE
            ok = bool(self._u32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), wintypes.DWORD(flag)))
            self._capture_affinity_ok = ok and self.exclude_from_capture
        except Exception:
            self._capture_affinity_ok = False

    def toggle_capture_exclusion(self) -> None:
        self.exclude_from_capture = not self.exclude_from_capture
        self._apply_capture_affinity()
        if hasattr(self, "_act_capture"):
            self._act_capture.setChecked(self.exclude_from_capture)

    def _force_win32_show_noactivate(self) -> None:
        """Override any inherited STARTUPINFO SW_HIDE flag so background launchers still display the overlay visibly."""
        try:
            hwnd = int(self.winId())
            self._u32.ShowWindow(wintypes.HWND(hwnd), 4)  # SW_SHOWNOACTIVATE = 4
        except Exception:
            pass

    def _apply_click_through(self, click_through: bool) -> None:
        hwnd = int(self.winId())
        ex = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        ex |= win32con.WS_EX_LAYERED | win32con.WS_EX_TOOLWINDOW
        if click_through:
            ex |= win32con.WS_EX_TRANSPARENT
        else:
            ex &= ~win32con.WS_EX_TRANSPARENT
        win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, ex)
        win32gui.SetWindowPos(
            hwnd,
            win32con.HWND_TOPMOST,
            0,
            0,
            0,
            0,
            win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE | win32con.SWP_FRAMECHANGED,
        )

    def _get_pixmap(self, icon_rel: str) -> QPixmap | None:
        if not icon_rel:
            return None
        if icon_rel not in self._pixmaps:
            p = ICONS_DIR / icon_rel
            self._pixmaps[icon_rel] = QPixmap(str(p)) if p.is_file() else QPixmap()
        pm = self._pixmaps[icon_rel]
        return pm if not pm.isNull() else None

    @staticmethod
    def _lru_put(cache: OrderedDict[Any, Any], key: Any, value: Any, max_items: int) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_items:
            cache.popitem(last=False)

    # -------------------------------------------------------------------------
    # Authentic Native Marker, Boss Portrait Emblem, Cluster & Halo-Text Baking
    # -------------------------------------------------------------------------
    def _get_marker_sprite(
        self,
        icon_rel: str,
        group_id: str,
        tier: str,
        status: str,
        r_int: int,
        is_hov: bool,
    ) -> tuple[QPixmap, float, float]:
        """Bake authentic Azur Promilia map marker into QPixmap.
        Returns (pixmap, anchor_offset_x, anchor_offset_y) so pin tip / center lands with 0.0px bias!
        """
        key = (icon_rel, group_id, tier, status, r_int, is_hov)
        cached = self._marker_sprites.get(key)
        if cached is not None:
            self._marker_sprites.move_to_end(key)
            return cached

        is_boss = tier in ("boss", "boss_god") or group_id == "boss"
        is_chest = group_id == "chest" and icon_rel == "game/mapnode_box.png"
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
        # For pin-style markers, slightly lift the disc so the teardrop tip points closer to the ground coordinate,
        # while keeping center-of-mass aligned for hit-testing and visual balance.
        cy = float(top_h)
        anchor_x = cx
        anchor_y = cy + (pin_drop * 0.45 if pin_drop > 0 else 0.0)

        if is_done and not is_hov:
            sp.setOpacity(0.36)

        # 1. Soft ground contact ambient shadow (makes icon sit IN the map terrain rather than float above it)
        grad = QRadialGradient(QPointF(cx, cy + rf * 0.25 + pin_drop * 0.35), rf * 1.28)
        grad.setColorAt(0.0, QColor(5, 10, 15, 130 if not is_done else 75))
        grad.setColorAt(0.68, QColor(5, 10, 15, 52 if not is_done else 25))
        grad.setColorAt(1.0, QColor(5, 10, 15, 0))
        sp.setPen(Qt.PenStyle.NoPen)
        sp.setBrush(QBrush(grad))
        sp.drawEllipse(QPointF(cx, cy + rf * 0.22), rf * 1.24, rf * 1.18)

        # 2. Radar-confirmed active puzzle double star-gold beacon ring
        if is_ver_undone:
            sp.setBrush(Qt.BrushStyle.NoBrush)
            sp.setPen(QPen(QColor(245, 198, 98, 230), 1.8))
            sp.drawEllipse(QPointF(cx, cy), rf + 4.2, rf + 4.2)
            sp.setPen(QPen(QColor(245, 198, 98, 95), 1.0))
            sp.drawEllipse(QPointF(cx, cy), rf + 7.0, rf + 7.0)

        grp_col = QColor(GROUP_META.get(group_id, {}).get("color", "#5EC2F2"))

        if is_boss:
            # === AUTHENTIC 3-LAYER AZUR PROMILIA WORLD BOSS MEDALLION ===
            bg_pm = self._get_pixmap("game/mapnode_boss_sjbg.png")
            if bg_pm is not None:
                sp.drawPixmap(QRectF(cx - rf, cy - rf, rf * 2.0, rf * 2.0), bg_pm, QRectF(bg_pm.rect()))
            else:
                sp.setBrush(QBrush(QColor(54, 24, 20, 238)))
                sp.drawEllipse(QPointF(cx, cy), rf, rf)

            port_pm = self._get_pixmap(icon_rel)
            if port_pm is not None and icon_rel not in ("game/mapnode_boss_02.png", "game/mapnode_godboss_02.png"):
                sp.save()
                clip_circle = QPainterPath()
                clip_circle.addEllipse(QPointF(cx, cy), rf * 0.88, rf * 0.88)
                sp.setClipPath(clip_circle)
                pr = rf * 0.96
                sp.drawPixmap(QRectF(cx - pr, cy - pr, pr * 2.0, pr * 2.0), port_pm, QRectF(port_pm.rect()))
                sp.restore()

            frame_rel = "game/mapnode_godboss_02.png" if tier == "boss_god" else "game/mapnode_boss_02.png"
            frame_pm = self._get_pixmap(frame_rel)
            if frame_pm is not None:
                fr = rf * 1.18
                sp.drawPixmap(QRectF(cx - fr, cy - fr, fr * 2.0, fr * 2.0), frame_pm, QRectF(frame_pm.rect()))
            if is_hov:
                sp.setBrush(Qt.BrushStyle.NoBrush)
                sp.setPen(QPen(QColor(255, 224, 150, 220), 1.8))
                sp.drawEllipse(QPointF(cx, cy), rf * 1.10, rf * 1.10)

        elif is_chest:
            # === AUTHENTIC GAME CHEST MEDALLION (mapnode_box.png) + TIER RIM & PIN TIP ===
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
                sp.setBrush(QBrush(ring_col))
                sp.drawPolygon(tip)

            pm = self._get_pixmap(icon_rel)
            if pm is not None:
                dr = rf * 1.08
                sp.drawPixmap(QRectF(cx - dr, cy - dr, dr * 2.0, dr * 2.0), pm, QRectF(pm.rect()))
            if tier in ("gold", "silver") or is_hov or is_done:
                sp.setBrush(Qt.BrushStyle.NoBrush)
                sp.setPen(QPen(ring_col, 1.85 if (tier == "gold" or is_hov) else 1.35))
                sp.drawEllipse(QPointF(cx, cy), rf * 0.98, rf * 0.98)

        else:
            # === REFINED NATIVE TEARDROP PIN DISC + HIGH-RES UNPACKED ICON ===
            ring_col = (
                QColor("#3CC896")
                if is_done
                else QColor("#F0C362")
                if tier == "gold"
                else grp_col
            )
            if pin_drop > 0:
                tip = QPolygonF([
                    QPointF(cx - rf * 0.32, cy + rf * 0.82),
                    QPointF(cx + rf * 0.32, cy + rf * 0.82),
                    QPointF(cx, cy + rf + pin_drop),
                ])
                sp.setPen(Qt.PenStyle.NoPen)
                sp.setBrush(QBrush(ring_col))
                sp.drawPolygon(tip)

            bg_col = QColor(24, 21, 16, 206) if tier == "gold" else QColor(14, 22, 30, 196)
            sp.setBrush(QBrush(bg_col))
            sp.setPen(QPen(ring_col, 1.75 if (tier == "gold" or is_hov) else 1.3))
            sp.drawEllipse(QPointF(cx, cy), rf, rf)

            # Subtle inner specular rim like native Unity UI medallions
            sp.setBrush(Qt.BrushStyle.NoBrush)
            sp.setPen(QPen(QColor(255, 255, 255, 34), 0.8))
            sp.drawEllipse(QPointF(cx, cy), max(2.0, rf - 1.5), max(2.0, rf - 1.5))

            pm = self._get_pixmap(icon_rel)
            if pm is not None and (r_int >= 6 or is_hov):
                ir = rf * 1.42
                sp.drawPixmap(QRectF(cx - ir * 0.5, cy - ir * 0.5, ir, ir), pm, QRectF(pm.rect()))

        # 3. Crisp native mint checkmark badge on completed markers
        if is_done:
            sp.setOpacity(0.96)
            cr = max(3.8, rf * 0.36)
            bx = cx + rf * 0.66
            by = cy + rf * 0.64
            sp.setPen(QPen(QColor(10, 20, 24, 230), 1.1))
            sp.setBrush(QBrush(QColor("#3CC896")))
            sp.drawEllipse(QPointF(bx, by), cr, cr)
            chk = QPainterPath()
            chk.moveTo(bx - cr * 0.42, by + cr * 0.02)
            chk.lineTo(bx - cr * 0.10, by + cr * 0.36)
            chk.lineTo(bx + cr * 0.46, by - cr * 0.32)
            sp.setPen(QPen(QColor(10, 24, 18), max(1.2, cr * 0.28), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            sp.setBrush(Qt.BrushStyle.NoBrush)
            sp.drawPath(chk)

        sp.end()
        baked = QPixmap.fromImage(img)
        res = (baked, anchor_x, anchor_y)
        self._lru_put(self._marker_sprites, key, res, max_items=1600)
        return res

    def _get_cluster_sprite(self, group_id: str, count: int, r_int: int) -> tuple[QPixmap, float]:
        """Bake clean spatial-LOD cluster badge ('×6') for wide overview zoom without clutter."""
        capped = min(99, count)
        key = (group_id, capped, r_int)
        cached = self._cluster_sprites.get(key)
        if cached is not None:
            self._cluster_sprites.move_to_end(key)
            return cached

        rf = float(r_int) * 1.18
        half = int(math.ceil(rf + 5))
        sz = half * 2
        img = QImage(sz, sz, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0)
        sp = QPainter(img)
        sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = cy = float(half)
        col = QColor(GROUP_META.get(group_id, {}).get("color", "#5EC2F2"))

        sp.setPen(Qt.PenStyle.NoPen)
        sp.setBrush(QBrush(QColor(6, 12, 18, 95)))
        sp.drawEllipse(QPointF(cx, cy + 1.5), rf + 2.0, rf + 2.0)

        sp.setBrush(QBrush(QColor(13, 22, 31, 222)))
        sp.setPen(QPen(col, 1.7))
        sp.drawEllipse(QPointF(cx, cy), rf, rf)

        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(max(9, round(rf * 0.86)))
        font.setWeight(QFont.Weight.DemiBold)
        sp.setFont(font)
        sp.setPen(QColor("#EDF3F8"))
        txt = f"×{capped}" if capped < 99 else "99+"
        sp.drawText(QRectF(0, 0, sz, sz), Qt.AlignmentFlag.AlignCenter, txt)
        sp.end()

        res = (QPixmap.fromImage(img), cx)
        self._lru_put(self._cluster_sprites, key, res, max_items=512)
        return res

    def _get_label_sprite(self, txt: str, style_kind: str, font_px: int, pill_card: bool) -> QPixmap:
        """Bake native halo-stroked map text (zero black plaster box!) or hover detail micro-card."""
        key = (txt, style_kind, font_px, pill_card)
        cached = self._label_sprites.get(key)
        if cached is not None:
            self._label_sprites.move_to_end(key)
            return cached

        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(font_px)
        font.setWeight(QFont.Weight.DemiBold if not pill_card else QFont.Weight.Medium)
        fm = QFontMetricsF(font)
        tw = math.ceil(fm.horizontalAdvance(txt))

        fg = (
            QColor("#F7D486")
            if style_kind in ("gold", "boss", "boss_god")
            else QColor("#7CE8BE")
            if style_kind == "verified_undone"
            else QColor("#F2F6FA")
        )

        if pill_card:
            pad_x = max(8, round(font_px * 0.65))
            bw = tw + pad_x * 2
            bh = round(font_px * 1.82)
            img = QImage(bw, bh, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            sp = QPainter(img)
            sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            sp.setFont(font)
            rect = QRectF(0.75, 0.75, bw - 1.5, bh - 1.5)
            sp.setPen(QPen(QColor(229, 184, 92, 130) if style_kind != "normal" else QColor(220, 234, 246, 55), 1.0))
            sp.setBrush(QBrush(QColor(11, 18, 25, 226)))
            sp.drawRoundedRect(rect, bh * 0.45, bh * 0.45)
            sp.setPen(fg)
            sp.drawText(rect, Qt.AlignmentFlag.AlignCenter, txt)
            sp.end()
        else:
            # Authentic game-engine 8-direction soft dark halo stroke directly over map terrain (NO rectangular box!)
            bw = tw + 10
            bh = round(font_px * 1.55) + 4
            img = QImage(bw, bh, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            sp = QPainter(img)
            sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            sp.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            sp.setFont(font)
            base_rect = QRectF(5.0, 2.0, float(tw), float(bh - 4))

            halo_outer = QColor(7, 12, 18, 165)
            sp.setPen(halo_outer)
            for ox, oy in ((-1.6, 0.0), (1.6, 0.0), (0.0, -1.6), (0.0, 1.6)):
                sp.drawText(base_rect.translated(ox, oy), Qt.AlignmentFlag.AlignCenter, txt)

            halo_inner = QColor(7, 12, 18, 235)
            sp.setPen(halo_inner)
            for ox, oy in ((-1.0, -1.0), (1.0, -1.0), (-1.0, 1.0), (1.0, 1.0), (0.0, 1.2)):
                sp.drawText(base_rect.translated(ox, oy), Qt.AlignmentFlag.AlignCenter, txt)

            sp.setPen(fg)
            sp.drawText(base_rect, Qt.AlignmentFlag.AlignCenter, txt)
            sp.end()

        baked = QPixmap.fromImage(img)
        self._lru_put(self._label_sprites, key, baked, max_items=2200)
        return baked

    # -------------------------------------------------------------------------
    # Event Loop Pacing, Auto Click-Through Safety & Dirty-Signature Guard
    # -------------------------------------------------------------------------
    def _tick(self) -> None:
        snap = self.engine.get_snapshot()
        now = time.perf_counter()
        compass = self._compass_smoother.sample(snap, self.db, now)
        alert = self._center_alert.sample(snap, self.db, now)
        if (self._register_hotkeys_enabled and snap.window_found and self.db.overlay_enabled
                and win32gui.GetForegroundWindow() in (snap.window_hwnd, int(self.winId()))):
            self._custom_keys.dispatch(self.db, self.engine, self.engine.gps, self._u32.GetAsyncKeyState)
            self._poll_draw_key(snap, self._u32.GetAsyncKeyState)
        else:
            self._custom_keys.held.clear()
            self._draw_key_down = False
        self._in_big_map = (snap.mode == "big_map" and snap.big_map_view is not None)
        if not snap.window_found:
            if self.interactive:
                self.set_interactive(False, silent=True)
            if self._timer.interval() != 120:
                self._timer.setInterval(120)
            if self.isVisible():
                self.hide()
            return

        # Safety auto-restore: if user closes 'M' Big Map back to overworld/combat while F8 interactive was left on,
        # immediately restore 100% mouse click-through so gameplay controls are NEVER blocked!
        draw_allowed = self.db.overlay_enabled and self.db.overlay_bigmap_enabled and self._in_big_map
        if self.interactive and (snap.mode != "big_map" or
                                 (self.gps_draw_mode and (not draw_allowed or not is_enabled("quiet_hud")))):
            self.set_interactive(False, silent=True)

        # Vision signals wake a settled compass. Only a transition needs a fast timer.
        want_interval = 5 if snap.mode == "big_map" else 60
        if alert:
            want_interval = 16
        if self._compass_smoother.moving:
            want_interval = round(1000 * COMPASS_FRAME_S)
        if self._timer.interval() != want_interval:
            self._timer.setInterval(want_interval)

        vx, vy, vw, vh = snap.viewport_screen_rect
        if vw >= 320 and vh >= 200:
            cur = self.geometry()
            if cur.x() != vx or cur.y() != vy or cur.width() != vw or cur.height() != vh:
                self.setGeometry(vx, vy, vw, vh)

        should_show = (
            snap.mode in ("big_map", "overworld")
            or bool(snap.recent_toasts)
            or self.interactive
        )
        if should_show and not self.isVisible():
            self.show()
            self._force_win32_show_noactivate()
            self._apply_click_through(not self.interactive)
            self._apply_capture_affinity()
        elif not should_show and self.isVisible():
            self.hide()
            return

        if self.interactive and snap.mode == "big_map":
            local_pt = self.mapFromGlobal(QCursor.pos())
            self._update_hover(float(local_pt.x()), float(local_pt.y()))

        bv = snap.big_map_view
        if bv is not None and not self.interactive:
            w_l, w_t, w_s = self.engine.atw.reproject_for_vsync(snap, time.perf_counter(), False)
            bv_sig: Any = (round(w_l, 2), round(w_t, 2), round(w_s, 5), bv.is_moving, bv.right_panel_occluded)
        else:
            bv_sig = (
                (round(bv.left, 2), round(bv.top, 2), round(bv.scale, 5), bv.is_moving, bv.right_panel_occluded)
                if bv is not None
                else None
            )
        hov_sig = self._hovered_poi["id"] if self._hovered_poi is not None else None
        toast_sig = len(snap.recent_toasts) + (int(time.time() * 12) if snap.recent_toasts else 0)
        open_age = (time.perf_counter() - snap.big_map_open_mono) if snap.big_map_open_mono > 0 else 99.0
        fade_sig = int(open_age * 15) if (snap.mode == "big_map" and not self.interactive and open_age <= 2.8) else 0

        gps = getattr(self.engine, "gps", None)
        gps_sig = gps.gps_version if (gps is not None and (self.gps_draw_mode or (bv is not None and is_enabled("route_segments")))) else None
        route_sig = None
        if self._free_follow_active(snap):
            route_sig = (self.engine.gps.gps_version, snap.active_area_id, snap.player_wx, snap.player_wz,
                         snap.minimap_cx, snap.minimap_cy, snap.minimap_ui_scale, snap.mm_1080_px_per_native)
        sig = (snap.mode, bv_sig, self.interactive, self.db.state_version, hov_sig, toast_sig, fade_sig,
               gps_sig, compass, alert, route_sig)
        if sig != self._last_paint_sig:
            self._last_paint_sig = sig
            self.update()

    def _update_hover(self, mx: float, my: float) -> None:
        best = None
        best_d = 999.0
        for sx, sy, r, poi in reversed(self._rendered_pois):
            d = math.hypot(sx - mx, sy - my)
            if d <= r + 4.5 and d < best_d:
                best = poi
                best_d = d
        self._hovered_poi = best

    def mousePressEvent(self, event: Any) -> None:
        if self.gps_draw_mode:
            snap = self.engine.get_snapshot()
            view = snap.big_map_view
            if snap.mode != "big_map" or view is None:
                return
            pt_draw = event.position()
            x, y = float(pt_draw.x()), float(pt_draw.y())
            if any(rect.contains(x, y) for rect, _, _ in self._toolbar_hitboxes):
                self.set_interactive(False, silent=True)
                return
            if view.right_panel_occluded and x >= self.width() * .705:
                return
            try:
                if event.button() == Qt.MouseButton.LeftButton:
                    self.engine.gps.add_waypoint_native(view.area_id, *view.viewport_to_native(x, y),
                                                        visible_only=True, fork_if_completed=True)
                elif event.button() == Qt.MouseButton.RightButton and self.engine.gps.get_snapshot().area_id == view.area_id:
                    self.engine.gps.pop_last_waypoint()
            except (OSError, ValueError):
                self.engine.push_toast("画线失败", "无法保存当前路线", kind="info")
            self.update()
            return
        if not self.interactive or event.button() != Qt.MouseButton.LeftButton:
            return
        pt = event.position()
        mx, my = float(pt.x()), float(pt.y())

        for rect, kind, payload in self._toolbar_hitboxes:
            if rect.contains(mx, my):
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
                    self.undo_last_auto()
                elif kind == "web":
                    self.open_companion_web()
                elif kind == "passthrough":
                    self.set_interactive(False)
                self.update()
                return

        self._update_hover(mx, my)
        if self._hovered_poi is not None:
            self.db.toggle_done(self._hovered_poi["id"])
            self.update()

    # -------------------------------------------------------------------------
    # Safe Native Game HUD Clip Mask & High-Clarity QPainter Rendering
    # -------------------------------------------------------------------------
    @staticmethod
    def _is_under_corner_hud_chrome(sx: float, sy: float, w: float, h: float) -> bool:
        """True if marker center sits directly under one of the game's small floating corner HUD buttons.
        Instead of slicing icons in half with a harsh rectangular hole over open terrain, markers under corner buttons
        fade softly as whole medallions and yield mouse hit-testing!
        """
        if sx < w * 0.095 and sy < h * 0.075:
            return True  # Top-left native back button
        if sx < w * 0.145 and sy > h * 0.905:
            return True  # Bottom-left exploration pill
        if sx > w * 0.925 and sy > h * 0.850:
            return True  # Bottom-right zoom slider
        return False

    def paintEvent(self, _: Any) -> None:
        snap = self.engine.get_snapshot()
        self._in_big_map = (snap.mode == "big_map" and snap.big_map_view is not None)
        if not snap.window_found:
            return

        p = QPainter(self)
        try:
            self._paint_overlay(p, snap)
        finally:
            # A callback may retain the painter. End it before Qt releases the
            # widget's backing store (also true for offscreen QWidget.render).
            p.end()

    def _paint_overlay(self, p: QPainter, snap: VisionSnapshot) -> None:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        w = float(self.width())
        h = float(self.height())
        ui_scale = max(0.85, min(1.55, h / 1080.0))

        self._rendered_pois.clear()
        self._toolbar_hitboxes.clear()

        if snap.mode == "big_map" and snap.big_map_view is not None:
            self._paint_big_map_layer(p, snap, w, h, ui_scale)
            self._paint_top_capsule_bar(p, snap, w, ui_scale)
        elif snap.mode == "overworld":
            self._paint_overworld_minimal_indicator(p, snap, ui_scale)
            if self._free_follow_active(snap):
                self._paint_free_route(p, snap, w, h)
            now = time.perf_counter()
            compass = self._compass_smoother.sample(snap, self.db, now)
            paint_star_compass(p, compass, w, h, *follow.compass_layout(self.db))
            alert = self._center_alert.sample(snap, self.db, now)
            if alert:
                image, x, y, alpha = follow.alert_sprite(alert, w, h)
                p.save()
                p.setOpacity(alpha)
                p.drawImage(x, y, image)
                p.restore()
            if self.interactive:
                self._paint_top_capsule_bar(p, snap, w, ui_scale)
        elif self.interactive:
            self._paint_top_capsule_bar(p, snap, w, ui_scale)

        if snap.recent_toasts and (self.interactive or not should_hide_passive_hud(self.db)):
            self._paint_toasts(p, list(snap.recent_toasts), w, ui_scale)

    def _free_follow_active(self, snap):
        return (snap.mode == "overworld" and snap.player_known and follow.follow_mode(self.db) == "free"
                and self.db.overlay_enabled and self.db.overlay_minimap_gps_enabled and self.engine.gps is not None)

    def _paint_free_route(self, p, snap, w, h):
        unit = snap.minimap_ui_scale or min(w / 1920., h / 1080.)
        ov = self.engine.gps.compute_minimap_overlay(
            snap.active_area_id, snap.player_wx, snap.player_wz, round(w), round(h),
            mm_px_per_native=snap.mm_1080_px_per_native * unit if snap.mm_1080_px_per_native > 0 else None,
            minimap_center=(snap.minimap_cx, snap.minimap_cy), minimap_scale=unit,
            player_heading_deg=snap.player_heading_deg)
        if not ov or "free_segments" not in ov:
            return
        p.save()
        clip = QPainterPath()
        clip.addEllipse(QPointF(ov["cx"], ov["cy"]), ov["r_clip"], ov["r_clip"])
        p.setClipPath(clip)
        for color, width in (("#142531", 4.), ("#4AF2CE", 2.2)):
            p.setPen(QPen(QColor(color), width * unit, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            for ax, ay, bx, by in ov["free_segments"]:
                p.drawLine(QPointF(ax, ay), QPointF(bx, by))
        if ov["in_disc"]:
            x, y, r = ov["tx_clip"], ov["ty_clip"], 9 * unit
            p.setBrush(QColor("#122831"))
            p.drawEllipse(QPointF(x, y), r, r)
            font = QFont("Segoe UI")
            font.setPixelSize(max(8, round(11 * unit)))
            p.setFont(font)
            p.drawText(QRectF(x-r, y-r, r*2, r*2), Qt.AlignmentFlag.AlignCenter, str(ov["active_index"]))
        p.restore()

    def _paint_overworld_minimal_indicator(self, p: QPainter, snap: VisionSnapshot, ui_scale: float) -> None:
        """Subtle translucent micro-pill below the minimap confirming v3.1 radar is live without obstructing gameplay."""
        if should_hide_passive_hud(self.db):
            return
        if not (self.db.auto_verify_kibo_puzzle or self.db.auto_verify_chest_wumi or self.db.auto_verify_astraxiom):
            return
        x = 78.0 * (self.width() / 1920.0)
        y = 199.0 * (self.height() / 1080.0)
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(round(10.5 * ui_scale))
        p.setFont(font)
        fm = QFontMetricsF(font)

        label = f"{OVERLAY_TITLE} · {snap.active_area_name}" if snap.player_known else f"{OVERLAY_TITLE} · ATW 待命"
        tw = fm.horizontalAdvance(label)
        box = QRectF(x, y, tw + 22 * ui_scale, 18 * ui_scale)
        p.setPen(QPen(QColor(220, 234, 246, 26), 1.0))
        p.setBrush(QBrush(QColor(11, 18, 24, 138)))
        p.drawRoundedRect(box, 9 * ui_scale, 9 * ui_scale)

        dot_c = QColor("#3CC896") if snap.player_known else QColor("#8FA3B5")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(dot_c))
        p.drawEllipse(QPointF(x + 9 * ui_scale, y + 9 * ui_scale), 3.0 * ui_scale, 3.0 * ui_scale)

        p.setPen(QColor(225, 236, 245, 205))
        p.drawText(
            QRectF(x + 16 * ui_scale, y, tw + 4, 18 * ui_scale),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            label,
        )

    @staticmethod
    def _paint_gps_segments(p, state, left, top, inv_scale, ui_scale):
        if not state.segmented:
            return
        from .modules.route_segments import COLORS
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        screen = [QPointF((wp.npx - left) * inv_scale, (wp.npy - top) * inv_scale) for wp in state.waypoints]
        for i, wp in enumerate(state.waypoints):
            if not state.connected(i):
                continue
            p.setPen(QPen(QColor(7, 13, 19, 210), 5.4 * ui_scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(screen[i], screen[i + 1])
            p.setPen(QPen(QColor(COLORS[wp.segment_id % len(COLORS)]), 2.9 * ui_scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(screen[i], screen[i + 1])
        p.setBrush(QColor(12, 24, 30))
        for i, wp in enumerate(state.waypoints):
            p.setPen(QPen(QColor(COLORS[wp.segment_id % len(COLORS)]), 2 * ui_scale))
            radius = (7 if i == state.active_idx else 4) * ui_scale
            p.drawEllipse(screen[i], radius, radius)
        p.restore()

    def _paint_big_map_layer(
        self, p: QPainter, snap: VisionSnapshot, w: float, h: float, ui_scale: float
    ) -> None:
        view = snap.big_map_view
        assert view is not None
        aid = view.area_id
        # === VR-GRADE 165Hz ASYNCHRONOUS TIMEWARP (ATW) JUST-IN-TIME REPROJECTION ===
        live_left, live_top, scale = self.engine.atw.reproject_for_vsync(
            snap, time.perf_counter(), self.interactive
        )
        inv_scale = 1.0 / max(0.05, scale)

        right_limit = (w * 0.705) if view.right_panel_occluded else w
        p.save()
        if view.right_panel_occluded:
            p.setClipRect(QRectF(0.0, 0.0, right_limit, h))

        pad_scr = 48.0 * ui_scale
        min_nx = live_left - pad_scr * scale
        max_nx = live_left + (w + pad_scr) * scale
        min_ny = live_top - pad_scr * scale
        max_ny = live_top + (h + pad_scr) * scale

        fog, discoveries = sweep_footprint.map_layer(
            self.db, aid, live_left, live_top, inv_scale, right_limit, h, ui_scale)
        if fog:
            image, x, y, width, height = fog
            p.drawImage(QRectF(x, y, width, height), image)

        # 1. Zero-allocation NumPy vectorized route culling & drawing (fast in BOTH zoom and 165Hz ATW pan!)
        if self.db.show_routes and self.db.routes_by_area.get(aid):
            np_strokes = self._route_np_cache.get(aid)
            if np_strokes is None:
                np_strokes = []
                for rt in self.db.routes_by_area.get(aid, []):
                    for st in rt.get("strokes", []):
                        pts = st.get("points_native", [])
                        if len(pts) >= 2:
                            np_strokes.append((st.get("color", "#E5B85C"), np.asarray(pts, dtype=np.float32)))
                self._route_np_cache[aid] = np_strokes

            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            arrow_step_px = 76.0 * ui_scale
            for col_hex, arr_pts in np_strokes:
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

                path = QPainterPath()
                vis_arrows: list[tuple[float, float, float]] = []
                acc_len = arrow_step_px * 0.45
                prev_seg = -2

                for k in range(len(vis_idx)):
                    seg_i = int(vis_idx[k])
                    sx1 = float(sx0_all[k])
                    sy1 = float(sy0_all[k])
                    sx2 = float(sx1_all[k])
                    sy2 = float(sy1_all[k])
                    if seg_i != prev_seg + 1:
                        path.moveTo(sx1, sy1)
                    path.lineTo(sx2, sy2)
                    prev_seg = seg_i

                    seg_len = math.hypot(sx2 - sx1, sy2 - sy1)
                    if seg_len >= 1e-3:
                        ang = math.atan2(sy2 - sy1, sx2 - sx1)
                        ux, uy = (sx2 - sx1) / seg_len, (sy2 - sy1) / seg_len
                        rem = seg_len
                        cur_x, cur_y = sx1, sy1
                        while acc_len + rem >= arrow_step_px:
                            need = arrow_step_px - acc_len
                            ax = cur_x + ux * need
                            ay = cur_y + uy * need
                            if 0.0 <= ax <= w and 0.0 <= ay <= h:
                                vis_arrows.append((ax, ay, ang))
                            cur_x, cur_y = ax, ay
                            rem -= need
                            acc_len = 0.0
                        acc_len += rem

                if path.elementCount() > 1:
                    c = QColor(col_hex)
                    c.setAlpha(220)
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(QColor(8, 14, 20, 165), 4.4 * ui_scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                    p.drawPath(path)
                    p.setPen(QPen(c, 2.3 * ui_scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                    p.drawPath(path)

                    if vis_arrows:
                        sz = 4.6 * ui_scale
                        p.setPen(QPen(QColor(8, 14, 20, 175), 1.0 * ui_scale))
                        p.setBrush(QBrush(QColor(250, 240, 210, 235)))
                        for mx, my, ang in vis_arrows:
                            ca, sa = math.cos(ang), math.sin(ang)
                            tri = QPolygonF([
                                QPointF(mx + sz * 1.1 * ca, my + sz * 1.1 * sa),
                                QPointF(mx - sz * 0.8 * ca + sz * 0.72 * sa, my - sz * 0.8 * sa - sz * 0.72 * ca),
                                QPointF(mx - sz * 0.8 * ca - sz * 0.72 * sa, my - sz * 0.8 * sa + sz * 0.72 * ca),
                            ])
                            p.drawPolygon(tri)

        # 2. Vectorized viewport culling + Scale-Aware Pan-Plan Cache (moat active ONLY during pure pan -> 0 zoom overhead!)
        hov_id = self._hovered_poi["id"] if self._hovered_poi is not None else None
        is_scale_steady = self._prev_paint_scale > 0.0 and (
            abs(scale - self._prev_paint_scale) / max(0.05, self._prev_paint_scale) < 0.0025
        )
        self._prev_paint_scale = scale
        plan_moat_px = (240.0 * ui_scale) if is_scale_steady else pad_scr
        plan_key = (aid, self.db.state_version, hov_id, round(ui_scale, 3), round(w), round(h), view.right_panel_occluded)

        cached_clusters: list[tuple[QPixmap, float, float, float]] | None = None
        cached_singles: list[tuple[QPixmap, float, float, float, float, float, dict[str, Any], QPixmap | None, float, int]] | None = None

        if self._pan_plan_cache is not None:
            p_key, p_left, p_top, p_scale, p_moat, c_cls, c_sng = self._pan_plan_cache
            if p_key == plan_key and abs(scale - p_scale) / max(0.05, p_scale) < 0.0025:
                if abs(live_left - p_left) * inv_scale <= (p_moat - pad_scr) and abs(live_top - p_top) * inv_scale <= (p_moat - pad_scr):
                    cached_clusters = c_cls
                    cached_singles = c_sng

        if cached_clusters is None or cached_singles is None:
            _, pois, npx_arr, npy_arr = self.db.query_visible_pois_indexed(aid)
            if len(pois) == 0 and not (discoveries or self.gps_draw_mode):
                p.restore()
                return

            q_min_nx = live_left - plan_moat_px * scale
            q_max_nx = live_left + (w + plan_moat_px) * scale
            q_min_ny = live_top - plan_moat_px * scale
            q_max_ny = live_top + (h + plan_moat_px) * scale

            vis_mask = (npx_arr >= q_min_nx) & (npx_arr <= q_max_nx) & (npy_arr >= q_min_ny) & (npy_arr <= q_max_ny)
            vis_indices = np.flatnonzero(vis_mask)

            base_r = max(6.8, min(14.6, 13.8 * (inv_scale ** 0.38))) * ui_scale
            base_r_int = max(7, int(round(base_r)))
            hov_r_int = base_r_int + max(2, int(round(2.5 * ui_scale)))
            font_px = max(10, round(11.5 * ui_scale))
            has_search = bool(self.db.search_query)
            zoom_detail_labels = inv_scale >= 1.26

            vis_core_cnt = int(
                np.count_nonzero(
                    (npx_arr[vis_indices] >= min_nx)
                    & (npx_arr[vis_indices] <= max_nx)
                    & (npy_arr[vis_indices] >= min_ny)
                    & (npy_arr[vis_indices] <= max_ny)
                )
            ) if len(vis_indices) else 0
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

            cached_clusters = []
            for (gid, _, _), members in clusters.items():
                if len(members) == 1:
                    nx, ny, poi = members[0]
                    singles_raw.append((0 if poi["status"] == "done" else 1, poi, nx, ny))
                else:
                    avg_nx = sum(m[0] for m in members) / len(members)
                    avg_ny = sum(m[1] for m in members) / len(members)
                    c_pm, c_half = self._get_cluster_sprite(gid, len(members), base_r_int)
                    cached_clusters.append((c_pm, c_half, avg_nx, avg_ny))

            singles_raw.sort(key=lambda it: it[0])

            # World-anchored label collision grid so halo labels NEVER flicker on/off during panning!
            occupied_cells: set[tuple[int, int]] = set()
            cell_w, cell_h = max(20, round(28 * ui_scale)), max(14, round(18 * ui_scale))
            if "capturable_kibo" in self.db.active_groups or has_search:
                cell_w = cell_h = 8
            origin_x, origin_y = live_left * inv_scale, live_top * inv_scale
            bounds = origin_x, origin_y, origin_x + right_limit, origin_y + h
            cached_singles = []

            for z in collect_zones_vis:
                ring_r = max(28, min(104, round(z["radius_native"] * inv_scale + 16)))
                icon_r = max(13, round(base_r_int * 1.25))
                zargs = (z["icon_url"], z["name"], z["count"], z["cat"], ring_r, icon_r, max(11, font_px))
                zkey = ("collect_zone", *zargs)
                if zkey not in self._marker_sprites:
                    zimg, zax, zay = collect_zone_sprite(*zargs)
                    self._lru_put(self._marker_sprites, zkey, (QPixmap.fromImage(zimg), zax, zay), 1600)
                zspr, zax, zay = self._marker_sprites[zkey]
                cached_singles.append((zspr, zax, zay, z["cx"], z["cy"], icon_r, z["members"][0], None, 0, 0))

            for _, poi, nx, ny in singles_raw:
                is_hov = (hov_id is not None) and (poi["id"] == hov_id)
                r_int = hov_r_int if is_hov else base_r_int
                if poi.get("display_species"):
                    radius = max(14, round(base_r_int * 1.35))
                    args = (poi["icon_url"], poi["display_species"], radius, max(11, font_px), poi["status"], is_hov)
                    key = ("habitat", *args)
                    if key not in self._marker_sprites:
                        image, ax, ay = habitat_sprite(*args)
                        self._lru_put(self._marker_sprites, key, (QPixmap.fromImage(image), ax, ay), 1600)
                    sprite, ax, ay = self._marker_sprites[key]
                    dx, dy = place_habitat(occupied_cells, nx * inv_scale, ny * inv_scale,
                                           sprite.width(), sprite.height(), ax, ay, cell_w, cell_h, bounds)
                    cached_singles.append((sprite, ax, ay, nx + dx * scale, ny + dy * scale,
                                           radius, poi, None, 0, 0))
                    continue
                hit_r = float(r_int) * (1.25 if poi["group_id"] == "boss" else 1.0)
                sprite, ax_off, ay_off = self._get_marker_sprite(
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
                lbl_pm: QPixmap | None = None
                lbl_half_w = 0.0
                y_pad = 0
                if want_label:
                    txt = f"{poi['name']} · {poi['subtitle']}" if (is_hov and poi["subtitle"]) else poi["name"]
                    style_kind = "verified_undone" if poi["status"] == "verified_undone" else poi["tier"]
                    cand_lbl = self._get_label_sprite(txt, style_kind, font_px, pill_card=is_hov)
                    lw = cand_lbl.width()
                    lh = cand_lbl.height()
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
                        lbl_pm = cand_lbl
                        lbl_half_w = lw * 0.5

                cached_singles.append((sprite, ax_off, ay_off, nx, ny, hit_r, poi, lbl_pm, lbl_half_w, y_pad))

            self._pan_plan_cache = (plan_key, live_left, live_top, scale, plan_moat_px, cached_clusters, cached_singles)

        # Ultra-fast 165Hz integer QPixmap blit loop
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        rec_hits = self.interactive

        for c_pm, c_half, avg_nx, avg_ny in cached_clusters:
            if min_nx <= avg_nx <= max_nx and min_ny <= avg_ny <= max_ny:
                sx = (avg_nx - live_left) * inv_scale
                sy = (avg_ny - live_top) * inv_scale
                p.drawPixmap(int(round(sx - c_half)), int(round(sy - c_half)), c_pm)

        if "capturable_kibo" in self.db.active_groups or self.db.search_query:
            for _, _, _, nx, ny, _, poi, _, _, _ in cached_singles:
                if poi.get("display_species") and (abs(nx - poi["npx"]) > 1 or abs(ny - poi["npy"]) > 1):
                    ox = (poi["npx"] - live_left) * inv_scale
                    oy = (poi["npy"] - live_top) * inv_scale
                    sx_l = (nx - live_left) * inv_scale
                    sy_l = (ny - live_top) * inv_scale
                    p.setPen(QPen(QColor(16, 38, 39, 210), 2.4))
                    p.drawLine(QPointF(ox, oy), QPointF(sx_l, sy_l))
                    p.setPen(QPen(QColor(173, 227, 207, 225), 1.15))
                    p.drawLine(QPointF(ox, oy), QPointF(sx_l, sy_l))
                    p.setPen(QPen(QColor(16, 38, 39, 225), 1.0))
                    p.setBrush(QColor(200, 243, 225, 240))
                    p.drawEllipse(QPointF(ox, oy), 2.3, 2.3)
        for sprite, ax_off, ay_off, nx, ny, hit_r, poi, lbl_pm, lbl_half_w, y_pad in cached_singles:
            if nx < min_nx or nx > max_nx or ny < min_ny or ny > max_ny:
                continue
            sx = (nx - live_left) * inv_scale
            if sx > right_limit + 24.0:
                continue
            sy = (ny - live_top) * inv_scale
            under_corner_btn = self._is_under_corner_hud_chrome(sx, sy, w, h)

            if rec_hits and not under_corner_btn and 0.0 <= sx <= right_limit and 0.0 <= sy <= h:
                self._rendered_pois.append((sx, sy, hit_r, poi))

            ix = int(round(sx - ax_off))
            iy = int(round(sy - ay_off))
            if under_corner_btn:
                p.setOpacity(0.28)
                p.drawPixmap(ix, iy, sprite)
                p.setOpacity(1.0)
                continue

            p.drawPixmap(ix, iy, sprite)
            if lbl_pm is not None:
                p.drawPixmap(int(round(sx - lbl_half_w)), int(round(sy + y_pad)), lbl_pm)

        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        for image, x, y in discoveries:
            p.drawImage(QPointF(x, y), image)
        gps = getattr(self.engine, "gps", None)
        if gps is not None:
            route = gps.get_snapshot()
            if route.area_id == aid:
                if is_enabled("route_segments") and route.segmented:
                    self._paint_gps_segments(p, route, live_left, live_top, inv_scale, ui_scale)
                elif self.gps_draw_mode:
                    p.setPen(QPen(QColor("#4AF2C2"), 2 * ui_scale))
                    last = None
                    for wp in route.waypoints:
                        pt = QPointF((wp.npx - live_left) * inv_scale, (wp.npy - live_top) * inv_scale)
                        if last is not None:
                            p.drawLine(last, pt)
                        p.drawEllipse(pt, 4 * ui_scale, 4 * ui_scale)
                        last = pt
        p.restore()

    def _paint_top_capsule_bar(
        self, p: QPainter, snap: VisionSnapshot, w: float, ui_scale: float
    ) -> None:
        """Auto-fading whisper badge on map open (vanishes after 2.4s for 100% pure native look);
        expands into sleek glass filter capsule only when F8 interactive mode is active.
        """
        if not self.interactive:
            if should_hide_passive_hud(self.db) or snap.big_map_open_mono <= 0.0:
                return
            age = time.perf_counter() - snap.big_map_open_mono
            if age >= 2.4:
                return
            alpha = 1.0 if age < 1.5 else max(0.0, (2.4 - age) / 0.9)
            hint = f"{snap.active_area_name} · 星图内嵌已同步（F8 筛选点选）"
            if self._top_pill_cache is not None and self._top_pill_cache[0] == hint and abs(self._top_pill_cache[1] - ui_scale) < 0.01:
                pm = self._top_pill_cache[2]
            else:
                font = QFont("Microsoft YaHei UI")
                font.setPixelSize(round(11.5 * ui_scale))
                font.setWeight(QFont.Weight.Medium)
                fm = QFontMetricsF(font)
                tw = math.ceil(fm.horizontalAdvance(hint))
                bh = round(25 * ui_scale)
                bw = tw + round(24 * ui_scale)
                qimg = QImage(bw + 2, bh + 2, QImage.Format.Format_ARGB32_Premultiplied)
                qimg.fill(0)
                sp = QPainter(qimg)
                sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                sp.setFont(font)
                r_box = QRectF(1.0, 1.0, float(bw), float(bh))
                sp.setPen(QPen(QColor(229, 184, 92, 65), 1.0))
                sp.setBrush(QBrush(QColor(11, 18, 25, 178)))
                sp.drawRoundedRect(r_box, bh * 0.5, bh * 0.5)
                sp.setPen(QColor("#D8E4EE"))
                sp.drawText(r_box, Qt.AlignmentFlag.AlignCenter, hint)
                sp.end()
                pm = QPixmap.fromImage(qimg)
                self._top_pill_cache = (hint, ui_scale, pm)
            p.save()
            p.setOpacity(alpha)
            p.drawPixmap(int(round((w - pm.width()) * 0.5)), int(round(14 * ui_scale)), pm)
            p.restore()
            return

        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(round(12 * ui_scale))
        font.setWeight(QFont.Weight.Medium)
        p.setFont(font)
        fm = QFontMetricsF(font)

        items: list[tuple[str, str, str, bool]] = []
        for gid in QUICK_BAR_GROUPS:
            meta = GROUP_META.get(gid)
            if meta:
                items.append(("group", gid, meta["label"], gid in self.db.active_groups))
        items.append(("routes", "routes", "路线", self.db.show_routes))
        items.append(("hide_done", "hide_done", "隐已拿", self.db.hide_done))
        items.append(("undo", "undo", "撤销核销", False))
        items.append(("web", "web", "星图台(F9)", False))
        items.append(("passthrough", "passthrough", "完成点选(F8)", True))

        if self.gps_draw_mode:
            count = len(self.engine.gps.get_snapshot().waypoints)
            items = [("passthrough", "", f"GPS · {count} 站　左键加站 · 右键撤回　完成画线 (F6)", True)]
        pad_x = 9.5 * ui_scale
        gap = 5.5 * ui_scale
        bh = 29 * ui_scale
        widths = [fm.horizontalAdvance(lbl) + pad_x * 2 for _, _, lbl, _ in items]
        total_w = sum(widths) + gap * (len(items) - 1) + 16 * ui_scale
        start_x = (w - total_w) * 0.5
        top_y = 14 * ui_scale

        outer = QRectF(start_x, top_y, total_w, bh + 10 * ui_scale)
        p.setPen(QPen(QColor(229, 184, 92, 115), 1.1))
        p.setBrush(QBrush(QColor(11, 18, 25, 228)))
        p.drawRoundedRect(outer, (bh + 10 * ui_scale) * 0.5, (bh + 10 * ui_scale) * 0.5)

        cx = start_x + 8 * ui_scale
        cy = top_y + 5 * ui_scale
        for (kind, payload, lbl, is_on), iw in zip(items, widths):
            r = QRectF(cx, cy, iw, bh)
            self._toolbar_hitboxes.append((r, kind, payload))
            if kind == "passthrough":
                p.setBrush(QBrush(QColor(229, 184, 92, 54)))
                p.setPen(QPen(QColor(229, 184, 92, 145), 1.0))
                txt_c = QColor("#F0C86E")
            elif is_on:
                p.setBrush(QBrush(QColor(60, 200, 150, 48)))
                p.setPen(QPen(QColor(60, 200, 150, 135), 1.0))
                txt_c = QColor("#EDF3F8")
            else:
                p.setBrush(QBrush(QColor(24, 38, 50, 150)))
                p.setPen(QPen(QColor(220, 234, 246, 28), 1.0))
                txt_c = QColor("#8FA3B5")
            p.drawRoundedRect(r, bh * 0.5, bh * 0.5)
            p.setPen(txt_c)
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, lbl)
            cx += iw + gap

    def _paint_toasts(self, p: QPainter, toasts: list[dict[str, Any]], w: float, ui_scale: float) -> None:
        font_t = QFont("Microsoft YaHei UI")
        font_t.setPixelSize(round(12 * ui_scale))
        font_t.setWeight(QFont.Weight.Medium)
        fm = QFontMetricsF(font_t)

        y = 58 * ui_scale
        now = time.time()
        for t in toasts[-3:]:
            age = now - t.get("ts", now)
            alpha = 1.0 if age < 3.2 else max(0.0, (4.4 - age) / 1.2)
            p.save()
            p.setOpacity(alpha)
            p.setFont(font_t)
            text = f"✓ {t['title']} · {t['detail']}" if t.get("kind") == "auto_done" else f"{t['title']} · {t['detail']}"
            tw = fm.horizontalAdvance(text)
            bw = tw + 24 * ui_scale
            bh = 30 * ui_scale
            rect = QRectF(w - bw - 22 * ui_scale, y, bw, bh)

            border_c = (
                QColor(229, 184, 92, 160)
                if t.get("kind") == "verified_undone"
                else QColor(60, 200, 150, 145)
            )
            p.setPen(QPen(border_c, 1.1))
            p.setBrush(QBrush(QColor(11, 18, 25, 224)))
            p.drawRoundedRect(rect, bh * 0.5, bh * 0.5)
            p.setPen(QColor("#EDF3F8"))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
            p.restore()
            y += bh + 7 * ui_scale

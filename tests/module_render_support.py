"""Shared offscreen surfaces. Only native placement needs stubbing on Qt's test platform."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"))

import numpy as np
from fastapi.testclient import TestClient
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from ap_map_overlay.control_hub_window import ControlHubWindow
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.d3d11_compositor import D3D11GpuEngine
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay, GpuSpriteBaker
from ap_map_overlay.qt_overlay import MoonlightTransparentOverlay
from ap_map_overlay.vision_engine import VisionEngine
from ap_map_overlay.web_server import create_web_app

_application = None


class ModuleTestCase(unittest.TestCase):
    def setUp(self):
        global _application
        # Do not destroy the Qt runtime between two offscreen suites.
        _application = self.app = QApplication.instance() or QApplication([])
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = MapDatabase(state_file=self.folder / "state.json")
        self.db.update_filters(active_groups=[], auto_check_update=False)
        self.gps = GpsNavigator(self.db, self.folder / "gps.json")
        with patch.object(VisionEngine, "_init_atlases"):
            self.engine = VisionEngine(self.db, self.gps)
        self.engine.atw.reproject_for_vsync = lambda s, *a: (
            s.big_map_view.left, s.big_map_view.top, s.big_map_view.scale)

    def client(self):
        return self.enterContext(TestClient(create_web_app(self.db, self.engine, gps=self.gps)))

    def hub(self):
        hub = ControlHubWindow(self.db, self.engine, self.gps, tray_enabled=False, show_startup_notes=False)
        self.addCleanup(hub.close)
        hub.show()
        self.app.processEvents()
        return hub

    def surfaces(self):
        self.enterContext(patch.multiple(MoonlightTransparentOverlay, _force_win32_show_noactivate=Mock(),
                                         _apply_click_through=Mock(), _apply_capture_affinity=Mock()))
        self.qt = MoonlightTransparentOverlay(self.db, self.engine, register_hotkeys=False, enable_tray=False)
        self.qt._timer.stop()
        self.addCleanup(self.qt.close)
        self.addCleanup(setattr, self.engine, "on_frame_updated", None)
        self.ctrl = D3D11FrameLockedOverlay(self.db, self.engine, gps=self.gps)
        self.gpu = D3D11GpuEngine(desktop_duplication=False)
        self.addCleanup(self.gpu.close)
        self.baker = GpuSpriteBaker(self.gpu.atlas)

    def render(self, snap, w=1920, h=1080):
        self.qt.resize(w, h)
        self.engine._snapshot = snap
        with patch.object(self.engine, "get_snapshot", return_value=snap):
            layer = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
            layer.fill(0)
            self.qt.render(layer)
        bits = layer.constBits()
        bits.setsize(layer.sizeInBytes())
        qt = np.frombuffer(bits, np.uint8).reshape(h, w, 4).copy()
        rows = self.ctrl.build_gpu_instances(self.baker, snap, w, h)
        gpu = self.gpu.render_offscreen_bgra(w, h, False, rows)
        return qt, gpu

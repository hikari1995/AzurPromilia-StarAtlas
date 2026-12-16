"""Shared test harness. Each test owns its navigator and private save directory."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"))

from fastapi.testclient import TestClient
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtWidgets import QApplication, QPushButton, QWidget

from ap_map_overlay.control_hub_window import ControlHubWindow
from ap_map_overlay.database import MapDatabase, MapProjection
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.web_server import create_web_app


class RouteTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gps-module-")))
        self.path = self.root / "gps_route.json"
        area = SimpleNamespace(area_id=1, projection=MapProjection(1000, 1000, 500, 500, 0, 0, 0))
        self.db = SimpleNamespace(areas={1: area}, pois_by_area={}, is_done=lambda _: False,
                                  minimap_lane_enabled=True)
        self.gps = GpsNavigator(self.db, self.path)
        self.engine = Mock()
        self.client = self.enterContext(TestClient(create_web_app(self.db, self.engine, gps=self.gps)))

    def add(self, x, y=500, **kwargs):
        return self.gps.add_waypoint_native(1, x, y, snap_poi_radius_px=0, **kwargs)

    def post(self, action, data=None, status=200):
        response = self.client.post("/api/gps/" + action, json=data)
        self.assertEqual(response.status_code, status, response.text)
        if status == 404:
            self.assertIn("未启用", response.json()["detail"])
        return response.json()

    def hub(self):
        self.enterContext(patch.dict(os.environ, {"AP_DISABLE_UPDATE_CHECK": "1"}))
        self.app = QApplication.instance() or QApplication([])
        for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["QT_QPA_FONTDIR"]) / name))
        db = MapDatabase(state_file=self.root / "progress.json")
        hub = ControlHubWindow(db, None, GpsNavigator(db, None), tray_enabled=False, show_startup_notes=False)
        self.addCleanup(hub.close)
        hub.select_tab(0)
        hub.show()
        self.app.processEvents()
        self.assertEqual((hub.width(), hub.height()), (1000, 660))
        page = hub.pages.currentWidget()
        for widget in page.findChildren(QWidget):
            if widget.isVisible():
                self.assertTrue(widget.parentWidget().rect().contains(widget.geometry()), widget.objectName())
        return hub, {b.text(): b for b in page.findChildren(QPushButton) if b.isVisible()}

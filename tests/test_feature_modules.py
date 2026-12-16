"""Tests for the pluggable feature module registry and 8-module isolation matrix."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.request import urlopen

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ap_map_overlay import feature_modules as fm
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.vision_engine import VisionSnapshot
from ap_map_overlay.web_server import create_web_app


ALL_MODULE_IDS = (
    "route_reverse",
    "route_editing",
    "route_segments",
    "detect_radius",
    "workshop_author_manage",
    "quiet_hud",
    "sweep_footprint",
    "free_follow_compass",
)


class FeatureModulesRegistryTests(unittest.TestCase):
    def test_defaults_and_catalog_cover_all_eight_modules(self):
        self.assertEqual(set(fm.MODULE_SPEC_BY_ID), set(ALL_MODULE_IDS))
        self.assertEqual(len(fm.module_catalog()), 8)
        for mod_id in ALL_MODULE_IDS:
            self.assertTrue(fm.is_enabled(mod_id))

    def test_env_and_override_isolation(self):
        with patch.dict(os.environ, {"AP_DISABLE_MODULES": "quiet_hud,sweep_footprint"}, clear=False):
            self.assertFalse(fm.is_enabled("quiet_hud"))
            self.assertFalse(fm.is_enabled("sweep_footprint"))
            self.assertTrue(fm.is_enabled("route_reverse"))
            with patch.dict(os.environ, {"AP_FEATURE_MODULES": "quiet_hud=1,route_reverse=0"}, clear=False):
                self.assertTrue(fm.is_enabled("quiet_hud"))
                self.assertFalse(fm.is_enabled("route_reverse"))
                with fm.override_modules(route_reverse=True, detect_radius=False):
                    self.assertTrue(fm.is_enabled("route_reverse"))
                    self.assertFalse(fm.is_enabled("detect_radius"))
                self.assertFalse(fm.is_enabled("route_reverse"))

    def test_unknown_module_raises(self):
        with self.assertRaises(KeyError):
            fm.is_enabled("nonexistent_module")
        with self.assertRaises(KeyError):
            with fm.override_modules(nonexistent_module=False):
                pass

    def test_all_eight_modules_toggle_independently_in_bootstrap_and_hub(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication, QWidget
        from ap_map_overlay.control_hub_window import ControlHubWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            db = MapDatabase(state_file=Path(td) / "progress.json")
            db.update_filters(auto_check_update=False)
            gps = GpsNavigator(db, Path(td) / "gps.json")
            engine = SimpleNamespace(get_snapshot=VisionSnapshot, gps=gps, footprint=None)
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            srv = uvicorn.Server(uvicorn.Config(create_web_app(db, engine, gps=gps), log_level="error", access_log=False))
            th = threading.Thread(target=srv.run, kwargs={"sockets": [sock]}, daemon=True)
            th.start()
            try:
                deadline = time.monotonic() + 8
                while not srv.started and th.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.02)

                combos = [
                    ("all_off", {m: False for m in ALL_MODULE_IDS}),
                    ("all_on", {m: True for m in ALL_MODULE_IDS}),
                    *[(f"only_{m}", {k: k == m for k in ALL_MODULE_IDS}) for m in ALL_MODULE_IDS],
                    *[(f"without_{m}", {k: k != m for k in ALL_MODULE_IDS}) for m in ALL_MODULE_IDS],
                ]
                for label, flags in combos:
                    with self.subTest(combo=label), fm.override_modules(**flags):
                        with urlopen(f"http://127.0.0.1:{port}/api/bootstrap", timeout=5) as r:
                            boot = json.load(r)
                        self.assertEqual(boot["feature_modules"], flags)
                        self.assertEqual(boot["detect_radius_config"]["enabled"], flags["detect_radius"])

                # Verify 1000x660 desktop ControlHub has zero clipped widgets under all_off, all_on, and each single-on.
                for label, flags in combos[:10]:
                    with self.subTest(hub_combo=label), fm.override_modules(**flags):
                        hub = ControlHubWindow(db, engine, gps, tray_enabled=False)
                        try:
                            hub.resize(1000, 660)
                            hub.show()
                            for tab_idx in range(hub.pages.count()):
                                hub.select_tab(tab_idx)
                                hub.refresh()
                                app.processEvents()
                                page = hub.pages.currentWidget()
                                for widget in page.findChildren(QWidget):
                                    if widget.isVisible() and widget.parentWidget() is not None:
                                        self.assertTrue(
                                            widget.parentWidget().rect().contains(widget.geometry()),
                                            f"{label} tab={tab_idx} overflow: {widget.objectName()} {widget.geometry()}",
                                        )
                        finally:
                            hub.close()
            finally:
                srv.should_exit = True
                th.join(5)
                sock.close()


if __name__ == "__main__":
    unittest.main()

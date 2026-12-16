"""Tests for independent pluggable module: detect_radius."""
from __future__ import annotations

import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from urllib.request import urlopen

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ap_map_overlay import feature_modules as fm
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.modules import detect_radius as mod
from ap_map_overlay.vision_engine import VisionSnapshot
from ap_map_overlay.web_server import create_web_app


class DetectRadiusModuleTests(unittest.TestCase):
    def test_clamp_and_presets(self):
        self.assertEqual(mod.clamp_detect_radius_m(10), 30.0)
        self.assertEqual(mod.clamp_detect_radius_m(100), 100.0)
        self.assertEqual(mod.clamp_detect_radius_m(250), 120.0)
        with self.assertRaises(ValueError):
            mod.clamp_detect_radius_m("100")
        with self.assertRaises(ValueError):
            mod.clamp_detect_radius_m(float("nan"))

        payload = mod.bootstrap_payload()
        self.assertTrue(payload["enabled"])
        self.assertEqual([p["label"] for p in payload["presets"]], ["50m", "80m", "100m"])

        with fm.override_modules(detect_radius=False):
            off = mod.bootstrap_payload()
            self.assertFalse(off["enabled"])
            self.assertAlmostEqual(off["default_m"], 49.3, places=1)
            self.assertNotIn("presets", off)

    def test_bootstrap_and_static_asset_served(self):
        with tempfile.TemporaryDirectory() as td:
            db = MapDatabase(state_file=Path(td) / "p.json")
            gps = GpsNavigator(db, Path(td) / "g.json")
            eng = SimpleNamespace(get_snapshot=VisionSnapshot, gps=gps)
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            srv = uvicorn.Server(uvicorn.Config(create_web_app(db, eng, gps=gps), log_level="error", access_log=False))
            th = threading.Thread(target=srv.run, kwargs={"sockets": [sock]}, daemon=True)
            th.start()
            try:
                deadline = time.monotonic() + 8
                while not srv.started and th.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.02)
                with urlopen(f"http://127.0.0.1:{port}/api/bootstrap", timeout=5) as r:
                    boot = json.load(r)
                self.assertTrue(boot["feature_modules"]["detect_radius"])
                self.assertTrue(boot["detect_radius_config"]["enabled"])
                with urlopen(f"http://127.0.0.1:{port}/static/modules/detect_radius.js", timeout=5) as r:
                    js_text = r.read().decode("utf-8")
                self.assertIn("XingtuDetectRadiusModule", js_text)
                with fm.override_modules(detect_radius=False):
                    with urlopen(f"http://127.0.0.1:{port}/api/bootstrap", timeout=5) as r:
                        boot_off = json.load(r)
                    self.assertFalse(boot_off["feature_modules"]["detect_radius"])
                    self.assertFalse(boot_off["detect_radius_config"]["enabled"])
            finally:
                srv.should_exit = True
                th.join(5)
                sock.close()


if __name__ == "__main__":
    unittest.main()

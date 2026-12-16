"""Sweep grid, real frame entry points, account isolation, API and raster checks."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

if __package__:
    from .module_render_support import ModuleTestCase
else:
    from module_render_support import ModuleTestCase
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.feature_modules import override_modules
from ap_map_overlay.star_compass import CENTER, DISK_SIZE
from ap_map_overlay.vision_engine import BigMapView, VisionSnapshot


AREA = 100000
OTHER = 101000


class SweepTests(ModuleTestCase):
    def test_web_snapshot_does_not_hold_up_capture_or_mix_versions(self):
        trip = self.db.footprint_tracker
        trip.record(AREA, 0, 0)
        reading, release = Event(), Event()
        grid = trip._grids[AREA]
        points = grid.points

        def slow_response(cells):
            reading.set()
            self.assertTrue(release.wait(5))
            return points(cells)

        with patch.object(grid, "points", slow_response), ThreadPoolExecutor(max_workers=2) as pool:
            response = pool.submit(trip.snapshot, AREA)
            try:
                self.assertTrue(reading.wait(2))
                self.assertTrue(pool.submit(trip.record, AREA, 500, 500).result(timeout=2))
                trip.record_kibo(AREA, 600, 700, 123.)
            finally:
                release.set()
            old = response.result()
        self.assertEqual((old["footprint_version"], len(old["cells"]), old["marks"]), (1, 1, []))
        self.assertEqual(trip.summary(AREA), {"footprint_version": 3, "footprint_cells": 2, "footprint_kibo_count": 1})

    def test_grid_concurrent_dedup_upgrade_partition_and_cap(self):
        trip = self.db.footprint_tracker
        scale = self.db.areas[AREA].projection.scale
        with ThreadPoolExecutor(max_workers=8) as pool:
            changes = list(pool.map(lambda i: trip.record(AREA, (i % 9) * scale, 0, 50), range(250)))
        self.assertEqual(sum(changes), 1)
        self.assertTrue(trip.record(AREA, 0, 0, 100))
        self.assertFalse(trip.record(AREA, 0, 0, 50))
        self.assertEqual(trip.snapshot(AREA)["cells"][0]["radius_m"], 100)
        self.assertTrue(trip.record(AREA, 11 * scale, 0, 50))
        self.assertTrue(trip.record(OTHER, 0, 0, 50))
        for bad in (-1, float("nan"), float("inf"), 99999):
            self.assertFalse(trip.record(AREA, bad, 0, 50))
        self.assertTrue(trip.record_kibo(AREA, 0, 0, 1))
        self.assertFalse(trip.record_kibo(AREA, 25 * scale, 0, 2))
        self.assertTrue(trip.record_kibo(OTHER, 0, 0, 3))
        for i in range(1, 62):
            self.assertTrue(trip.record_kibo(AREA, i * 26 * scale, 0, i))
        self.assertEqual(len(trip.snapshot(AREA)["marks"]), 60)
        self.assertEqual(trip.snapshot(AREA)["marks"][0]["ts"], 2)
        self.assertEqual(trip.summary(OTHER)["footprint_kibo_count"], 0)
        trip.clear(AREA)
        self.assertEqual(trip.summary(AREA)["footprint_cells"], 0)
        self.assertEqual(trip.summary(OTHER)["footprint_cells"], 1)

    def test_cpu_gpu_coast_and_confirmed_radar_without_sound_dependency(self):
        db, engine = self.db, self.engine
        trip = db.footprint_tracker
        raw = np.zeros((300, 320, 3), np.uint8)
        fix = (AREA, 0., 0., .45)
        proj = db.areas[AREA].projection
        wx, wz = proj.pixel_to_world(4200., 3900.)
        self.enterContext(patch("ap_map_overlay.vision_engine.locate_minimap_player_arrow",
                                return_value=(0., 145., 123., 1.)))
        track = self.enterContext(patch.object(engine, "_track_overworld_minimap", return_value=fix))
        self.enterContext(patch.object(engine, "_run_minimap_auto_verifier", return_value=[]))
        self.enterContext(patch.object(engine, "_coasted_overworld_pose",
                                       return_value=(AREA, wx, wz, 4200., 3900., 4200., 3900.)))
        icon = self.enterContext(patch.object(engine._compass.radar, "_find_icon",
                                               return_value=SimpleNamespace(center=(CENTER + 70, CENTER))))

        def frame(i):
            args = dict(screen_rect=(0, 0, 1920, 1080), capture_mono=100. + i / 30)
            if i % 2:
                return engine.process_frame(raw, **args)
            return engine.process_gpu_frame(raw[:, :, 0], raw, **args)

        db.update_filters(sweep_footprint_enabled=True)
        track.return_value = (AREA, wx, wz, .449)
        frame(0)
        self.assertEqual(trip.version, 0)
        track.return_value = fix
        frame(1)
        frame(2)
        self.assertEqual(trip.summary(AREA)["footprint_cells"], 1)
        self.assertFalse(trip.snapshot(AREA)["marks"])
        track.return_value = None
        snap = frame(3)
        self.assertTrue(snap.player_known)
        self.assertEqual(snap.minimap_confidence, 0)
        self.assertEqual(trip.version, 1)
        track.return_value = fix
        snap = frame(4)
        mark, = trip.snapshot(AREA)["marks"]
        self.assertAlmostEqual(mark["npx"], snap.player_npx + 70 * (184 / DISK_SIZE) / snap.mm_1080_px_per_native)
        self.assertAlmostEqual(mark["npy"], snap.player_npy)
        self.assertEqual(mark["ts"], snap.timestamp)
        self.assertFalse(snap.star_compass.sound_edge)
        frame(5)
        self.assertEqual(trip.version, 2)
        icon.return_value = SimpleNamespace(center=(CENTER - 70, CENTER))
        for i in range(6, 9):
            snap = frame(i)
        self.assertFalse(snap.star_compass.sound_edge)
        self.assertEqual(len(trip.snapshot(AREA)["marks"]), 2)
        db.update_filters(star_compass_enabled=False)
        track.return_value = (AREA, wx, wz, .7)
        frame(9)
        self.assertEqual(trip.summary(AREA)["footprint_cells"], 2)
        db.clear_footprint()
        with override_modules(sweep_footprint=False):
            frame(10)
            frame(11)
            self.assertFalse(trip.record(AREA, 0, 0))
            self.assertFalse(trip.record_kibo(AREA, 0, 0, 10.))
        db.update_filters(sweep_footprint_enabled=False)
        frame(12)
        self.assertEqual(trip.summary(AREA)["footprint_cells"], 0)

    def test_filters_live_api_profile_guard_and_clear(self):
        client, db = self.client(), self.db
        url = f"/api/footprint?area_id={AREA}"
        clear = "/api/footprint/clear"
        patch_data = {"sweep_footprint_enabled": True, "sweep_footprint_radius_m": 100}
        self.assertTrue(client.post("/api/filters", json=patch_data).is_success)
        self.assertEqual(client.post("/api/filters", json={"sweep_footprint_radius_m": 0}).status_code, 422)
        trip = db.footprint_tracker
        version = db.state_version
        trip.record(AREA, 600, 700, db.sweep_footprint_radius_m)
        trip.record_kibo(AREA, 800, 900, 1234.)
        live = client.get(f"/api/live?area_id={AREA}&known_version={version}").json()
        self.assertTrue(live["unchanged"])
        self.assertEqual((live["footprint_version"], live["footprint_cells"], live["footprint_kibo_count"]), (2, 1, 1))
        self.assertNotIn("cells", live)
        detail = client.get(url).json()
        self.assertEqual(detail["marks"][0]["ts"], 1234.)
        self.assertEqual(detail["cells"][0]["radius_m"], 100)
        self.assertEqual(client.get("/api/footprint?area_id=42").status_code, 404)
        with override_modules(sweep_footprint=False):
            self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(client.post(clear).status_code, 404)
            self.assertEqual(client.post("/api/filters", json=patch_data).status_code, 404)
            self.assertNotIn("footprint_version", client.get("/api/live").json())
            self.assertNotIn("sweep_footprint_enabled", self.hub().switches)
        db.create_profile("独立行程")
        self.assertFalse(db.sweep_footprint_enabled)
        self.assertFalse(client.get(url).json()["cells"])
        self.assertEqual(client.post(clear + "?profile_revision=0").status_code, 409)
        db.switch_profile("default")
        self.assertEqual(db.sweep_footprint_radius_m, 100.)
        self.assertEqual(len(client.get(url).json()["cells"]), 1)
        self.assertEqual(client.post(clear, headers={"sec-fetch-site": "cross-site"}).status_code, 403)
        self.assertTrue(client.post(clear).is_success)
        self.assertFalse(client.get(url).json()["cells"])
        self.assertFalse(client.get(url).json()["marks"])
        self.assertEqual(client.get("/api/live").json()["footprint_version"], 3)
        trip.record(AREA, 600, 700)
        hub = self.hub()
        self.assertEqual(hub.sweep_radius.currentData(), 100.)
        hub.clear_sweep.click()
        self.assertFalse(trip.snapshot(AREA)["cells"])
        other_db = MapDatabase(state_file=db.state_file)
        self.assertTrue(other_db.sweep_footprint_enabled)
        self.assertEqual(other_db.footprint_tracker.version, 0)
        db.create_profile("另一个开启的足迹")
        db.footprint_tracker.record(AREA, 500, 500)
        hub.clear_sweep.click()
        self.assertEqual(db.footprint_tracker.summary(AREA)["footprint_cells"], 1)

    def test_both_renderers_union_mask_marker_panel_clip_and_texture_reuse(self):
        db = self.db
        self.surfaces()
        view = BigMapView(AREA, "新芽山谷", 1., 2800., 3000., 10, .1)
        snap = VisionSnapshot(window_found=True, mode="big_map", big_map_view=view)
        trip = db.footprint_tracker
        trip.record(AREA, 3500, 3500)
        trip.record_kibo(AREA, 4300, 3600, 123.)
        for layer in self.render(snap):
            self.assertFalse(layer.any())
        db.update_filters(sweep_footprint_enabled=True)
        first = self.render(snap)
        for layer in first:
            self.assertTrue(40 < layer[500, 700, 3] < 65)
            self.assertGreater(layer[500, 700, 1], layer[500, 700, 2])
            self.assertGreater(layer[600, 1500, 2], 220)
        slot = self.gpu.atlas.entries[("sweep_footprint",)]
        for x in range(3550, 4500, 40):
            trip.record(AREA, x, 3500)
        for before, after in zip(first, self.render(snap)):
            self.assertEqual(before[500, 700, 3], after[500, 700, 3])
            self.assertGreater(after[500, 1200, 3], 35)
        self.assertEqual(self.gpu.atlas.entries[("sweep_footprint",)], slot)
        with patch.object(self.gpu.atlas, "_upload_image", side_effect=AssertionError("重复上传")):
            for layer in self.render(replace(snap, big_map_view=replace(view, right_panel_occluded=True))):
                self.assertFalse(layer[:, 1360:].any())
        with override_modules(sweep_footprint=False):
            for layer in self.render(snap):
                self.assertFalse(layer.any())
        db.clear_footprint()
        for layer in self.render(snap):
            self.assertFalse(layer.any())

"""v1.0.2 acceptance using local data, temporary saves and controlled Win32 observations."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timezone
import json
import math
import multiprocessing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np
import win32con
import win32gui

from ap_map_overlay.database import FILTER_GROUPS, MapDatabase, daily_reset_key
from ap_map_overlay.d3d11_compositor import current_client
from ap_map_overlay.gps_router import GpsNavigator, safe_native_points
from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay
from ap_map_overlay.hotkeys import DEFAULT_HOTKEYS, ForegroundHotkeys, normalize_hotkey, parse_hotkey, run_hotkey
from ap_map_overlay.vision_engine import DesktopGameWindowCapture, VisionSnapshot


def _window_fixture(conn):
    """Separate owner, non-activating, entirely offscreen. Never move or minimize user windows."""
    hwnd = win32gui.CreateWindowEx(win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE,
                                  "Static", "星图窗口回归测试", win32con.WS_POPUP,
                                  -24000, -24000, 900, 640, 0, 0, 0, None)
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        conn.send(hwnd)
        while conn.poll(15):
            cmd = conn.recv()
            if cmd == "close":
                return
            if cmd == "resize":
                win32gui.SetWindowPos(hwnd, 0, -24000, -24000, 1920, 1080,
                                      win32con.SWP_NOACTIVATE | win32con.SWP_NOZORDER)
            else:
                win32gui.ShowWindow(hwnd, win32con.SW_SHOWMINNOACTIVE if cmd == "minimize"
                                    else win32con.SW_SHOWNOACTIVATE)
            win32gui.PumpWaitingMessages()
            conn.send(True)
    finally:
        win32gui.DestroyWindow(hwnd)
        conn.close()


class TestNavigationUpdate(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="xingtu-v102-")))
        self.file = self.root / "progress.json"
        self.db = MapDatabase(state_file=self.file)
        self.gps = GpsNavigator(self.db, self.root / "gps.json")

    def test_chords_validation_hot_reload_and_held_key(self):
        self.assertEqual(normalize_hotkey(" shift+ ctrl +alt+e "), "Ctrl+Alt+Shift+E")
        for name, expected in (("Ctrl+Alt+Z", (3, 90)), ("F12", (0, 123)), ("Shift+1", (4, 49)),
                               ("Ctrl+PgUp", (2, 33)), ("Alt+F1", (1, 112)), ("Del", (0, 46))):
            self.assertEqual(parse_hotkey(name), expected)
        for bad in ("", " F8", "Shift+F6", "Ctrl+F9", "Alt+M", "F13", "Ctrl", "Ctrl+Ctrl+E", "Alt++A",
                    "Alt+Shift", "Meta+7", "E+A", "N", "Tab"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_hotkey(bad)
        db = self.db
        self.assertEqual({k: getattr(db, k) for k in DEFAULT_HOTKEYS}, DEFAULT_HOTKEYS)
        original = self.file.read_bytes()
        with self.assertRaises(ValueError):
            db.update_filters(hide_done=True, hotkey_skip_gps="Alt+E")
        self.assertEqual(self.file.read_bytes(), original)
        self.assertFalse(db.hide_done)
        keys = ForegroundHotkeys()
        def pressed(*vks):
            return keys.poll(db, lambda vk: 0x8000 if vk in vks else 0)
        self.assertEqual(pressed(18, 69), ("hotkey_mark_nearest",))
        self.assertEqual(pressed(18, 69), ())
        self.assertEqual(pressed(69), ())
        pressed()
        self.assertEqual(pressed(16, 18, 69), ())
        pressed()
        db.update_filters(hotkey_mark_nearest="Shift+2", hotkey_undo_mark="Ctrl+Y", hotkey_skip_gps="F12")
        self.assertEqual(pressed(18, 69), ())
        self.assertEqual(pressed(16, 50), ("hotkey_mark_nearest",))
        self.assertEqual(pressed(17, 89), ("hotkey_undo_mark",))
        self.assertEqual(pressed(123), ("hotkey_skip_gps",))
        self.assertEqual(MapDatabase(state_file=self.file).get_filter_state(), db.get_filter_state())

    def test_mark_nearest_uses_exact_distance_visible_group_area_and_shared_undo(self):
        db = self.db
        poi = next(p for p in db.pois_by_area[100000] if p.group_id == "chest")
        def sample(pid, x, **kwargs):
            p = replace(poi, id=pid, world_x=x, world_z=0, **kwargs)
            db.poi_by_id[pid] = p
            return p
        db.pois_by_area[100000] = [sample("outside", 30.00001), sample("boundary", 30),
                                   sample("off", 0, group_id="boss"), sample("done", 2), sample("nearest", 12)]
        db.pois_by_area[101000] = [sample("other", 0, area_id=101000)]
        db.update_filters(active_groups=["chest"])
        db.mark_done("done", source="auto_minimap")
        self.assertIsNone(db.mark_nearest(100000, math.nan, 0))
        rec = db.mark_nearest(100000, 0, 0)
        self.assertEqual((rec["poi_id"], rec["source"], rec["distance_m"]), ("nearest", "manual_hotkey", 12.0))
        self.assertEqual(db.mark_nearest(100000, 0, 0)["poi_id"], "boundary")
        self.assertIsNone(db.mark_nearest(100000, 0, 0))
        db.mark_done("outside", source="manual")
        restored = MapDatabase(state_file=self.file)
        self.assertEqual([restored.undo_last_auto()["poi_id"] for _ in range(3)], ["boundary", "nearest", "done"])
        self.assertIsNone(restored.undo_last_auto())
        self.assertEqual(set(restored.done_map), {"outside"})

    def test_foreground_polling_toasts_no_coasted_fix_or_double_activation(self):
        engine = Mock(gps=self.gps)
        ctrl = D3D11FrameLockedOverlay(self.db, engine)
        keys = set()
        ctrl._u32 = Mock()
        ctrl._u32.GetAsyncKeyState.side_effect = lambda vk: 0x8000 if vk in keys else 0
        poi = next(p for p in self.db.pois_by_area[100000] if p.group_id == "chest")
        snap = VisionSnapshot(mode="overworld", player_known=True, window_found=True, minimap_confidence=.81,
                              player_wx=poi.world_x, player_wz=poi.world_z)
        for invalid in (replace(snap, player_known=False), replace(snap, mode="big_map"),
                        replace(snap, minimap_confidence=0), replace(snap, capture_mono=1.0)):
            engine.get_snapshot.return_value = invalid
            self.assertIsNone(run_hotkey("hotkey_mark_nearest", self.db, engine, self.gps))
        self.assertFalse(self.db.done_map)
        engine.get_snapshot.return_value = snap
        self.db.update_filters(active_groups=["chest"])
        keys.update([18, ord("E")])
        ctrl._poll_foreground_hotkeys()
        ctrl._poll_foreground_hotkeys()
        self.assertEqual(len(self.db.auto_history), 1)
        self.assertIn("已核销", engine.push_toast.call_args.args[0])
        keys.clear()
        ctrl._poll_foreground_hotkeys()
        keys.update([17, 18, ord("Z")])
        ctrl._poll_foreground_hotkeys()
        engine.notify_undo.assert_called_once_with(poi.id)
        self.db.update_filters(active_groups=[])
        run_hotkey("hotkey_mark_nearest", self.db, engine, self.gps)
        self.assertIn("附近 30m", engine.push_toast.call_args.args[0])

    def test_skip_unstarted_last_restart_and_atomic_failure(self):
        nav, engine = self.gps, Mock()
        self.assertIsNone(nav.skip_current_waypoint())
        for x in (20, 40):
            nav.add_waypoint_world(100000, x, 10)
        first = nav.get_snapshot()
        with patch("ap_map_overlay.gps_router.os.replace", side_effect=OSError), self.assertRaises(OSError):
            nav.skip_current_waypoint()
        self.assertEqual(nav.get_snapshot(), first)
        self.assertEqual(run_hotkey("hotkey_skip_gps", self.db, engine, nav).active_idx, 1)
        self.assertIn("#2", engine.push_toast.call_args.args[0])
        self.assertTrue(run_hotkey("hotkey_skip_gps", self.db, engine, nav).completed)
        self.assertIn("本线完成", engine.push_toast.call_args.args[0])
        self.assertIsNone(nav.skip_current_waypoint())
        self.assertEqual(GpsNavigator(self.db, self.root / "gps.json").get_snapshot(), nav.get_snapshot())
        self.assertTrue(nav.restart_route())
        self.assertEqual(nav.get_snapshot().target, first.target)

    def test_real_boundaries_all_segments_all_budgets_and_known_outliers(self):
        db, checked, strokes = self.db, 0, 0
        for aid, routes in db.routes_by_area.items():
            offset = 3072 if aid == 200000 else 0
            polygon = np.asarray(db.areas[aid].boundary_z7, np.float32)
            for route in routes:
                for idx in [None, *range(len(route["strokes"]))]:
                    for budget in (60, 15):
                        nav = GpsNavigator(db, None)
                        state = nav.load_from_preset_route(aid, route, max_points=budget, stroke_index=idx)
                        for p in state.waypoints:
                            self.assertGreater(cv2.pointPolygonTest(polygon, (p.npx+offset, p.npy+offset), True), 0,
                                               (aid, route["name"], idx, p))
                        if idx is not None and budget == 60:
                            checked += len(state.waypoints)
                            strokes += 1
                            for a, b in zip(state.waypoints, state.waypoints[1:]):
                                self.assertGreater(math.dist((a.npx, a.npy), (b.npx, b.npy)), 1)
        self.assertEqual((strokes, checked), (43, 719))
        expected = json.loads((Path(__file__).parent / "fixtures/v102_route_audit.json").read_bytes())
        self.assertEqual(sum(len(r["corrections"]) for r in expected.values()), 5)
        for code, region in expected.items():
            area = next(a for a in db.areas.values() if a.area_key == code)
            contour = np.asarray(area.boundary_z7, np.float32)
            for change in region["corrections"]:
                route, = [r for r in db.routes_by_area[area.area_id] if r["name"].startswith(change["route"])]
                stroke, = [s for s in route["strokes"] if str(s["label"]) == change["segment"]]
                xy = stroke["points_z7"][change["vertex"]-1]
                self.assertLess(math.dist(xy, change["after"]), .01)
                self.assertGreaterEqual(cv2.pointPolygonTest(contour, tuple(xy), True), 18)
        for r, s, i, raw in [(0, 2, 23, (4538, 1340)), (0, 2, 24, (4780, 1340)), (1, 4, 11, (188, 6620))]:
            p = self.gps.load_preset_route(101000, r, s).waypoints[i]
            contour = np.asarray(db.areas[101000].boundary_z7, np.float32)
            self.assertLessEqual(cv2.pointPolygonTest(contour, raw, True), 0)
            self.assertGreaterEqual(cv2.pointPolygonTest(contour, (p.npx, p.npy), True), 18)

    def test_saved_preset_repaired_without_moving_freehand_or_merging_neighbors(self):
        db, nav = self.db, self.gps
        raw = [(4538, 1340), (4538.1, 1340)]
        a, b = safe_native_points(db.areas[101000], raw)
        self.assertGreaterEqual(math.dist(a, b), 24)
        nav.add_waypoint_native(101000, *raw[0], snap_poi_radius_px=0)
        nav.start_new_route("预设·弗利斯·完整扫图 · 第 3 条")
        nav.add_waypoint_native(101000, *raw[0], snap_poi_radius_px=0)
        out = GpsNavigator(db, self.root / "gps.json").get_snapshot()
        self.assertEqual(out.saved_routes[0].waypoints[0].npx, raw[0][0])
        self.assertNotEqual((out.target.npx, out.target.npy), raw[0])

    def test_daily_chests_real_ids_world_positions_and_two_opt(self):
        for aid, total in [(100000, 47), (101000, 50), (200000, 3)]:
            entries = {p.id: p for p in self.db.pois_by_area[aid] if p.category == "daily_chest"}
            self.assertEqual(len(entries), total)
            self.assertEqual({p.group_id for p in entries.values()}, {"daily_chest"})
            self.assertEqual(self.db.stats_summary(aid)["group_counts"]["daily_chest"]["total"], total)
            route, = [r for r in self.db.routes_by_area[aid] if r["name"] == "每日宝箱 · 扫图路线"]
            state = self.gps.load_from_preset_route(aid, route, stroke_index=0)
            self.assertEqual({p.poi_id for p in state.waypoints}, set(entries))
            for wp in state.waypoints:
                p = entries[wp.poi_id]
                self.assertAlmostEqual(wp.wx, p.world_x)
                self.assertAlmostEqual(wp.wz, p.world_z)
            xy = [(p.npx, p.npy) for p in state.waypoints]
            def length(pts):
                return sum(map(math.dist, pts, pts[1:]))
            original = length(xy)
            for i in range(total):
                for j in range(i+2, total+1):
                    self.assertGreaterEqual(length(xy[:i] + xy[i:j][::-1] + xy[j:]) + 1e-6, original)
        self.assertEqual([g["id"] for g in FILTER_GROUPS if "daily_chest" in g["categories"]], ["daily_chest"])

    def test_reset_cutoff_reload_hidden_account_and_only_daily_records(self):
        before = datetime(2026, 1, 1, 3, 59, 59)
        after = datetime(2025, 12, 31, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(daily_reset_key(before), "2025-12-31")
        self.assertEqual(daily_reset_key(after), "2026-01-01")
        db = self.db
        chest = next(p.id for p in db.poi_by_id.values() if p.category == "chest")
        daily, other = sorted(db._daily_ids)[:2]
        db.mark_done(chest, source="auto_minimap")
        db.mark_done(daily, source="manual_hotkey")
        db.mark_verified_undone(other)
        db.daily_chest_reset_key = daily_reset_key(before)
        self.assertFalse(db.check_daily_chest_reset(before))
        with patch.object(Path, "replace", side_effect=OSError), self.assertRaises(OSError):
            db.check_daily_chest_reset(after)
        self.assertTrue(db.is_done(daily))
        self.assertTrue(db.check_daily_chest_reset(after))
        self.assertFalse(db.check_daily_chest_reset(after))
        self.assertEqual(set(db.done_map), {chest})
        self.assertEqual([r["poi_id"] for r in db.auto_history], [chest])
        self.assertNotIn(other, db.verified_undone)
        db.mark_done(daily)
        self.assertEqual(db.reset_daily_chests(), 1)
        db.mark_done(daily)
        db.daily_chest_reset_key = "2000-01-01"
        db.create_profile("副号")
        db.mark_done(daily)
        db.daily_chest_reset_key = "2000-01-01"
        db.update_filters(hide_done=True)
        db = MapDatabase(state_file=self.file)
        self.assertFalse(db.is_done(daily))
        db.switch_profile("default")
        self.assertEqual(set(db.done_map), {chest})
        self.assertEqual(db.undo_last_auto()["poi_id"], chest)

    def test_legacy_progress_migration_and_profile_crud(self):
        pid, other = list(self.db.poi_by_id)[:2]
        self.db.mark_done(pid, source="auto_minimap")
        self.db.mark_verified_undone(other)
        old = json.loads(self.file.read_bytes())
        for k in ("profile_names", "inactive_profiles", "active_profile_id", "daily_chest_reset_key", *DEFAULT_HOTKEYS):
            old.pop(k)
        old["active_groups"] = ["explore_misc"]
        old["hotkey_mark_nearest"] = "F9"
        self.file.write_text(json.dumps(old), encoding="utf-8")
        with patch("ap_map_overlay.database.STATE_DIR", self.root):
            db = MapDatabase()
        self.assertEqual(db.state_file, self.file)
        self.assertEqual(db.list_profiles(), [{"name": "默认账号", "id": "default", "active": True}])
        self.assertEqual(db.active_groups, {"explore_misc", "daily_chest"})
        self.assertEqual(db.hotkey_mark_nearest, "Alt+E")
        self.assertEqual(db.done_map, old["done_map"])
        self.assertEqual(db.verified_undone, old["verified_undone"])
        self.assertEqual(db.auto_history, old["auto_history"])
        db.update_filters(hotkey_mark_nearest="Ctrl+1", hide_done=True)
        self.assertEqual(db.stats_summary()["total_done"], 1)
        second = db.create_profile("支线")
        self.assertFalse(db.hide_done)
        self.assertEqual(db.stats_summary()["total_done"], 0)
        self.assertFalse(db.verified_undone or db.auto_history)
        db.rename_profile(second, " 采集 ")
        db.mark_done(other)
        db = MapDatabase(state_file=self.file)
        self.assertEqual((db.active_profile_id, set(db.done_map)), (second, {other}))
        self.assertEqual(db.list_profiles()[-1]["name"], "采集")
        db.switch_profile("default")
        self.assertEqual(set(db.done_map), {pid})
        self.assertTrue(db.hide_done)
        self.assertEqual(db.hotkey_mark_nearest, "Ctrl+1")
        with self.assertRaises(ValueError):
            db.create_profile("采集")
        with self.assertRaises(ValueError):
            db.rename_profile(second, "  ")
        db.delete_profile("default")
        self.assertEqual(db.active_profile_id, second)
        self.assertEqual(set(db.done_map), {other})
        with self.assertRaises(ValueError):
            db.delete_profile(second)
        with self.assertRaises(ValueError):
            db.switch_profile("default")
        self.assertEqual(MapDatabase(state_file=self.file).list_profiles(), db.list_profiles())

    def test_bundle_roundtrip_overwrite_as_new_invalid_data_and_failed_replace(self):
        db = self.db
        identity = db.install_id
        pid, other = list(db.poi_by_id)[:2]
        db.mark_done(pid, source="manual_hotkey", distance_m=6.2)
        db.mark_verified_undone(other)
        db.update_filters(hide_done=True, hotkey_skip_gps="Ctrl+9", auto_check_update=False)
        expected = db.get_filter_state()
        path = db.export_profile_bundle(self.root / "账号.json")
        payload = json.loads(path.read_bytes())
        self.assertNotIn(identity, path.read_text(encoding="utf-8"))
        db.clear_all_progress()
        second = db.import_profile_bundle(path, as_new_profile=True)
        self.assertNotEqual(second, "default")
        self.assertEqual(db.get_filter_state(), expected)
        self.assertEqual(db.undo_last_auto()["poi_id"], pid)
        db.switch_profile("default")
        self.assertFalse(db.done_map)
        db.update_filters(hide_done=False)
        self.assertEqual(db.import_profile_bundle(path, as_new_profile=False), "default")
        self.assertEqual(db.get_filter_state(), expected)
        self.assertEqual(set(db.done_map), {pid})
        self.assertEqual(set(db.verified_undone), {other})
        self.assertEqual(db.install_id, identity)
        original, version, names = self.file.read_bytes(), db.state_version, db.list_profiles()
        for bad in (b"{", b"[]", b"\xff\xff", b'{"a":1,"a":2}', dict(payload, schema="unknown"),
                    dict(payload, version=True), dict(payload, version=99), dict(payload, progress=[]),
                    dict(payload, settings=dict(expected, hotkey_skip_gps="Alt+E")),
                    dict(payload, settings=dict(expected, active_groups=["xyz"])),
                    dict(payload, settings=dict(expected, hide_done="true")),
                    dict(payload, progress=dict(payload["progress"], done_map={pid: {}})),
                    dict(payload, progress=dict(payload["progress"], verified_undone={other: float("nan")})),
                    dict(payload, progress=dict(payload["progress"], auto_history=[{"poi_id": "bogus"}]))):
            target = self.root / "broken.json"
            target.write_bytes(bad if isinstance(bad, bytes) else json.dumps(bad).encode())
            for as_new in (True, False):
                with self.assertRaises(ValueError):
                    db.import_profile_bundle(target, as_new_profile=as_new)
                self.assertEqual((db.state_version, db.list_profiles()), (version, names))
                self.assertEqual(self.file.read_bytes(), original)
        with self.assertRaises(ValueError):
            db.export_profile_bundle(self.file)
        with patch.object(Path, "replace", side_effect=OSError("磁盘已满")):
            for call, args in [(db.create_profile, ("第三个",)), (db.switch_profile, (second,)),
                               (db.delete_profile, ("default",)), (db.import_profile_bundle, (path, False)),
                               (db.import_profile_bundle, (path, True)), (db.undo_last_auto, ())]:
                with self.assertRaises(OSError):
                    call(*args)
                self.assertEqual(self.file.read_bytes(), original)
                self.assertEqual((db.state_version, db.list_profiles()), (version, names))
                self.assertEqual(set(db.done_map), {pid})
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_concurrent_profiles_do_not_lose_other_accounts(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            ids = list(pool.map(self.db.create_profile, ("一号", "二号", "三号")))
        restored = MapDatabase(state_file=self.file)
        self.assertEqual({p["id"] for p in restored.list_profiles()}, {"default", *ids})
        self.assertEqual(sum(p["active"] for p in restored.list_profiles()), 1)

    def test_window_candidates_binding_minimize_ambiguous_restart_and_auto(self):
        windows = {1: ("Chrome_WidgetWin_1", "云游"), 2: ("Chrome_WidgetWin_1", "云游"),
                   3: ("SDL_app", "Moonlight"), 4: ("UnityWndClass", "蓝色星原"),
                   5: ("WorkerW", "desktop"), 6: ("QtWindow", "my hub"), 7: ("Overlay", "透明"),
                   8: ("Explorer", "minimized"), 9: ("Hidden", "hidden"), 10: ("Remote", "Parsec")}
        minimized = {8}
        pids = {6: os.getpid()}
        db = self.db
        cap = DesktopGameWindowCapture(db)
        with ExitStack() as stack:
            for name, fn in {
                "EnumWindows": lambda cb, arg: [cb(h, arg) for h in windows],
                "IsWindow": windows.__contains__, "IsWindowVisible": lambda h: h != 9,
                "IsIconic": minimized.__contains__, "GetClassName": lambda h: windows[h][0],
                "GetWindowText": lambda h: windows[h][1], "GetWindowLong": lambda h, n: 32 if h == 7 else 0,
                "GetClientRect": lambda h: (0, 0, 1920, 1080),
            }.items():
                stack.enter_context(patch("win32gui." + name, side_effect=fn))
            stack.enter_context(patch("win32process.GetWindowThreadProcessId", side_effect=lambda h: (1, pids.get(h, 101))))
            stack.enter_context(patch("win32gui.GetWindowPlacement", return_value=(0, 2, (0, 0), (0, 0), (0, 0, 1920, 1080))))
            self.assertEqual({w["hwnd"] for w in cap.list_candidate_windows()}, {1, 2, 3, 4, 10})
            with_min = cap.list_candidate_windows(include_minimized=True)
            self.assertEqual({w["hwnd"] for w in with_min}, {1, 2, 3, 4, 8, 10})
            self.assertTrue(next(w for w in with_min if w["hwnd"] == 8)["minimized"])
            with patch("win32gui.GetForegroundWindow", return_value=10):
                fg_item = cap.capture_foreground_candidate()
                self.assertIsNotNone(fg_item)
                self.assertEqual(fg_item["hwnd"], 10)
            self.assertEqual(cap.find_target_window()[0], 4)
            db.update_filters(capture_mode="manual", capture_target_title="云游",
                              capture_target_class="Chrome_WidgetWin_1", capture_target_hwnd=2)
            self.assertEqual(cap.find_target_window()[0], 2)
            minimized.add(2)
            self.assertIsNone(cap.find_target_window())
            minimized.remove(2)
            self.assertEqual(cap.find_target_window()[0], 2)
            reloaded = MapDatabase(state_file=self.file)
            self.assertEqual(reloaded.capture_target_hwnd, 0)
            self.assertEqual(reloaded.capture_mode, "manual")
            restarted = DesktopGameWindowCapture(reloaded)
            self.assertIsNone(restarted.find_target_window())
            del windows[1]
            restarted._last_enum_mono = -1
            self.assertEqual(restarted.find_target_window()[0], 2)
            windows[2] = ("Chrome_WidgetWin_1", "云游 · F11")
            self.assertEqual(cap.find_target_window(), (2, "云游 · F11"))
            pids[2] = 501
            self.assertIsNone(cap.find_target_window())
            db.update_filters(capture_mode="auto")
            self.assertEqual(cap.find_target_window()[0], 4)

    def test_real_win32_window_enumerate_resize_minimize_restore_and_close(self):
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=_window_fixture, args=(child,), daemon=True)
        proc.start()
        child.close()
        try:
            self.assertTrue(parent.poll(15))
            hwnd = parent.recv()
            cap = DesktopGameWindowCapture(self.db)
            def selected():
                return next((w for w in cap.list_candidate_windows() if w["hwnd"] == hwnd), None)
            item = selected()
            self.assertIsNotNone(item)
            self.assertEqual(item["pid"], proc.pid)
            self.assertEqual((item["width"], item["height"]), (900, 640))
            self.db.update_filters(capture_mode="manual", capture_target_hwnd=hwnd,
                                   capture_target_title=item["title"], capture_target_class=item["class_name"])
            self.assertEqual(cap.find_target_window()[0], hwnd)
            for cmd in ("resize", "minimize", "restore"):
                parent.send(cmd)
                self.assertTrue(parent.poll(5))
                self.assertTrue(parent.recv())
                if cmd == "minimize":
                    self.assertIsNone(cap.find_target_window())
                    self.assertIsNone(selected())
                else:
                    self.assertEqual(cap.find_target_window()[0], hwnd)
                    self.assertEqual((selected()["width"], selected()["height"]), (1920, 1080))
        finally:
            if proc.is_alive():
                parent.send("close")
            parent.close()
            proc.join(5)
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
        self.assertEqual(proc.exitcode, 0)
        self.assertIsNone(cap.find_target_window())

    def test_native_chords_rebind_fallback_and_reject_stale_messages(self):
        db, engine, nav = self.db, Mock(gps=self.gps), self.gps
        nav.add_waypoint_world(100000, 22, 10)
        ctrl = D3D11FrameLockedOverlay(db, engine)
        ctrl._hwnd, ctrl._last_target_hwnd = 23, 21
        engine.capture.last_hwnd = 21
        engine.capture.binding_current.return_value = True
        ctrl._u32 = u32 = Mock()
        u32.GetAsyncKeyState.return_value = 0
        u32.RegisterHotKey.side_effect = lambda h, i, mod, vk: vk != ord("Z")
        ctrl._poll_foreground_hotkeys()
        self.assertEqual(u32.RegisterHotKey.call_count, 3)
        self.assertEqual(ctrl._custom_keys.bindings, {(3, 90): "hotkey_undo_mark"})
        with patch("ap_map_overlay.gpu_overlay_controller.current_client", return_value=True) as valid:
            def send(vk):
                return ctrl._wnd_proc(23, win32con.WM_HOTKEY, 0xA212, (ord(vk) << 16) | 1)
            db.update_filters(hotkey_skip_gps="Alt+X")
            send("N")
            self.assertTrue(nav.get_snapshot().active)
            ctrl._poll_foreground_hotkeys()
            self.assertEqual(u32.UnregisterHotKey.call_count, 2)
            send("N")
            self.assertTrue(nav.get_snapshot().active)
            valid.return_value = False
            send("X")
            self.assertTrue(nav.get_snapshot().active)
            valid.return_value = True
            send("X")
            self.assertTrue(nav.get_snapshot().completed)
            ctrl._custom_keys.release(u32)
            self.assertFalse(ctrl._custom_keys.native)

    def test_manual_client_alignment_and_focus_without_grace_period(self):
        db = self.db
        db.update_filters(capture_mode="manual", capture_target_title="云游",
                          capture_target_class="Chrome_WidgetWin_1", capture_target_hwnd=21)
        engine = Mock(gps=self.gps)
        engine.capture.last_hwnd = 21
        ctrl = D3D11FrameLockedOverlay(db, engine)
        ctrl._focus_grace_until = math.inf
        ctrl._hwnd = 22
        rect = (-1920, 30, 1920, 1080)
        with patch("win32gui.IsWindow", return_value=True), patch("win32gui.IsWindowVisible", return_value=True), \
             patch("win32gui.IsIconic", return_value=False) as icon, \
             patch("win32gui.GetClientRect", return_value=(0, 0, 1920, 1080)) as size, \
             patch("win32gui.ClientToScreen", return_value=rect[:2]) as origin, \
             patch("win32gui.GetForegroundWindow", return_value=21) as fg:
            self.assertEqual(ctrl._extract_target_viewport_rect(21)[:2], (rect, True))
            self.assertIsNone(ctrl._extract_target_viewport_rect(23))
            self.assertTrue(current_client(21, rect, 22))
            fg.return_value = 23
            self.assertFalse(ctrl._extract_target_viewport_rect(21)[1])
            self.assertFalse(current_client(21, rect, 22))
            fg.return_value = 22
            self.assertTrue(current_client(21, rect, 22))
            size.return_value = (0, 0, 2560, 1440)
            origin.return_value = (0, 0)
            self.assertFalse(current_client(21, rect, 22))
            self.assertEqual(ctrl._extract_target_viewport_rect(21)[0], (0, 0, 2560, 1440))
            icon.return_value = True
            self.assertIsNone(ctrl._extract_target_viewport_rect(21))
            self.assertFalse(current_client(21, (0, 0, 2560, 1440), 22))

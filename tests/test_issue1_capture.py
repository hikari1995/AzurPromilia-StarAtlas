"""Issue #1 regressions for the native overlay loop, capture surfaces and Z-order."""
import ctypes
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, PropertyMock, call, patch

import numpy as np
import win32con
import win32gui

from ap_map_overlay import d3d11_compositor as d3d
from ap_map_overlay import gpu_overlay_controller as overlay
from ap_map_overlay.hotkeys import DEFAULT_HOTKEYS
from ap_map_overlay.vision_engine import DesktopGameWindowCapture, VisionEngine, VisionSnapshot


GAME, OVERLAY, BROWSER = 101, 102, 103
RECT = (-2560, 40, 2560, 1600)


class OverlayLoopTests(unittest.TestCase):
    def setUp(self):
        self.db = SimpleNamespace(capture_mode="manual", overlay_enabled=True, overlay_bigmap_enabled=True,
                                  state_version=1, hotkey_bindings=lambda: tuple(DEFAULT_HOTKEYS.values()))
        self.engine = Mock(gps=None)
        self.engine.capture.last_hwnd = GAME
        self.engine.capture.binding_current.return_value = True
        self.engine.capture.find_target_window.return_value = (GAME, "game")
        self.frame = np.broadcast_to(np.zeros(4, np.uint8), (RECT[3], RECT[2], 4))
        self.engine.capture.capture_viewport.return_value = (
            self.frame, RECT, GAME, "game", (12, 15), 1.5, 2.5, "dib_printwindow"
        )
        snap = VisionSnapshot(mode="big_map", window_found=True, window_hwnd=GAME, viewport_screen_rect=RECT,
                              big_map_view=Mock())
        self.engine.process_gpu_frame.return_value = self.engine.process_frame.return_value = snap
        self.engine.get_snapshot.return_value = snap
        self.gpu = Mock(dupl_available=True, dupl_stats={"last_hr": "0x0"})
        self.gpu.wgc.configure_mock(available=True, borderless=False, pool_size=RECT[2:], last_hr=0)
        self.gpu.wgc.acquire_window_viewport.return_value = "new_frame"
        self.gpu.acquire_duplication_viewport.return_value = "new_frame"
        self.gpu.gpu_downsample_and_read_minimap.return_value = (None, None, {})
        self.instances = object()
        self.index = -1
        self.presents = []
        self.states = []

        def present(lock_blit, instances):
            self.presents.append((self.index, lock_blit, instances))
            return 0x087A0001  # DXGI_STATUS_OCCLUDED is a real, nonzero success status.

        self.gpu.present_frame.side_effect = present

    def run_frames(self, build, foregrounds, *, record=False, can_place=True, enable_input=False, affinity_ok=True):
        """Run one actual loop iteration per foreground value. None models a minimized target."""
        with patch.object(overlay.sys, "getwindowsversion", return_value=SimpleNamespace(build=build)):
            ctrl = self.ctrl = overlay.D3D11FrameLockedOverlay(self.db, self.engine, allow_capture=record)
        ctrl._u32 = u32 = Mock()
        ctrl._k32 = Mock()
        ctrl._k32.GetModuleHandleW.return_value = 1
        u32.LoadCursorW.return_value = 0
        u32.CreateWindowExW.return_value = OVERLAY
        u32.SetWindowDisplayAffinity.return_value = affinity_ok
        u32.SetWindowPos.return_value = u32.RegisterHotKey.return_value = 1
        u32.GetAsyncKeyState.return_value = 0
        ctrl._apply_win32_passthrough = Mock()
        ctrl._place_background_overlay = Mock(return_value=can_place)
        ctrl.build_gpu_instances = Mock(return_value=self.instances)
        def create_gpu(*, desktop_duplication):
            self.gpu.dupl_available = desktop_duplication
            return self.gpu
        self.factory = self.enterContext(patch.object(overlay, "D3D11GpuEngine", side_effect=create_gpu))
        self.enterContext(patch.object(overlay, "detect_minimap_player_heading", return_value=None))
        self.enterContext(patch.object(overlay.time, "sleep"))
        self.enterContext(patch.object(overlay.diagnostics, "current", return_value=None))
        self.enterContext(patch.object(win32gui, "IsWindow", return_value=True))
        self.enterContext(patch.object(win32gui, "IsWindowVisible", return_value=True))
        self.enterContext(patch.object(win32gui, "IsIconic", side_effect=lambda _: foregrounds[self.index] is None))
        self.enterContext(patch.object(win32gui, "GetClientRect", return_value=(0, 0, *RECT[2:])))
        self.enterContext(patch.object(win32gui, "ClientToScreen", return_value=RECT[:2]))
        self.enterContext(patch.object(win32gui, "GetForegroundWindow",
                                      side_effect=lambda: GAME if foregrounds[self.index] else BROWSER))

        def record_state():
            self.states.append((dict(ctrl.wgc_info), ctrl.interactive, ctrl.gps_draw_mode, len(ctrl._custom_keys.native)))

        def pump():
            if self.index >= 0:
                record_state()
            self.index += 1
            if self.index == 0 and enable_input:
                ctrl.request_set_interactive(True)
                ctrl.request_set_gps_draw(True)
            if self.index == len(foregrounds) - 1:
                ctrl._running = False

        ctrl._pump_messages = pump
        ctrl._running = True
        ctrl._gpu_thread_main()
        # Cleanup releases all hotkeys, even if the last test frame was foreground.
        record_state()
        self.assertIsNone(ctrl.init_error)
        self.assertTrue(ctrl._ready_evt.is_set())
        self.gpu.close.assert_called_once_with()

    def test_build_cutoff(self):
        for build, expected in ((19045, False), (21999, False), (22000, True), (26300, True)):
            with self.subTest(build=build), patch.object(overlay.sys, "getwindowsversion",
                                                       return_value=SimpleNamespace(build=build)):
                self.assertIs(overlay.is_win11_or_newer(), expected)

    def test_win11_wgc_survives_focus_loss_and_nonborderless_session(self):
        self.run_frames(26300, [True, False, True], enable_input=True)
        self.factory.assert_called_once_with(desktop_duplication=False)
        self.ctrl._u32.SetWindowDisplayAffinity.assert_not_called()
        self.assertFalse(self.ctrl._wda_excluded)
        self.assertFalse(self.ctrl.wgc_info["dupl_ready"])
        self.assertEqual(self.gpu.wgc.acquire_window_viewport.call_args_list, [call(GAME, RECT)] * 3)
        self.gpu.wgc.stop_session.assert_not_called()
        self.gpu.acquire_duplication_viewport.assert_not_called()
        self.engine.capture.capture_viewport.assert_not_called()
        self.engine.set_capture_idle.assert_not_called()
        self.assertEqual(self.engine.process_gpu_frame.call_count, 3)
        self.assertEqual([i for _, i, inst in self.presents if inst is self.instances], [True, False, True])
        self.assertEqual([s[0]["mode"] for s in self.states], ["wgc_window"] * 3)
        self.assertEqual([s[0]["foreground"] for s in self.states], [True, False, True])
        self.assertTrue(all(s[0]["overlay_visible"] for s in self.states))
        self.assertEqual(self.ctrl.wgc_info["present_hr"], 0x087A0001)
        self.assertEqual(self.ctrl.wgc_info["wda_runtime_switches"], 0)

    def test_win11_timeout_preserves_session_unavailable_prints_even_in_foreground(self):
        self.gpu.wgc.acquire_window_viewport.side_effect = ["new_frame", "timeout", "unavailable", "new_frame"]
        self.run_frames(22000, [True, False, True, True])
        self.gpu.acquire_duplication_viewport.assert_not_called()
        self.engine.capture.capture_viewport.assert_called_once_with(window_only=True)
        self.assertEqual(self.engine.process_frame.call_args.kwargs["capture_method"], "dib_printwindow")
        self.assertIs(self.gpu.upload_cpu_bgra_to_viewport.call_args.args[0], self.frame)
        self.assertIn((1, False, None), self.presents)  # immediately clear the old locked image
        self.assertNotIn((1, True, self.instances), self.presents)
        self.assertEqual(self.states[2][0]["mode"], "window_printwindow")
        self.assertEqual(self.states[3][0]["fallback_frames"], 1)
        self.engine.set_capture_idle.assert_not_called()

    def test_win10_dxgi_then_background_printwindow_then_dxgi(self):
        # Default Win10 must not even initialize the lazy WinRT factories.
        with patch.object(type(self.gpu), "wgc", create=True, new_callable=PropertyMock,
                          side_effect=AssertionError("Win10 initialized WGC")):
            self.run_frames(19045, [True, False, True, True], enable_input=True)
        self.factory.assert_called_once_with(desktop_duplication=True)
        affinity = self.ctrl._u32.SetWindowDisplayAffinity
        self.assertEqual(affinity.call_count, 1)
        self.assertEqual((affinity.call_args.args[0].value, affinity.call_args.args[1]),
                         (OVERLAY, d3d.WDA_EXCLUDEFROMCAPTURE))
        self.assertTrue(self.ctrl._wda_excluded)
        self.gpu.wgc.acquire_window_viewport.assert_not_called()
        self.gpu.wgc.stop_session.assert_not_called()
        self.assertEqual(self.gpu.acquire_duplication_viewport.call_args_list,
                         [call(RECT, timeout_ms=8, target_hwnd=GAME)] * 3)
        self.engine.capture.capture_viewport.assert_called_once_with(window_only=True)
        self.gpu.upload_cpu_bgra_to_viewport.assert_not_called()
        self.engine.set_capture_idle.assert_not_called()
        self.assertEqual(self.engine.process_frame.call_args.kwargs["screen_rect"], RECT)
        self.assertEqual(self.states[0][1:], (True, True, 3))
        self.assertEqual(self.states[1][1:], (False, False, 0))
        self.assertEqual(self.states[2][1:], (False, False, 3))
        self.assertEqual(self.ctrl._apply_win32_passthrough.call_args_list,
                         [call(False, return_focus_hwnd=GAME), call(True, return_focus_hwnd=0)])
        self.ctrl._place_background_overlay.assert_called_once_with(GAME)
        self.assertEqual(self.ctrl._u32.UnregisterHotKey.call_count, 6)  # three on blur, three on shutdown
        self.assertEqual([s[0]["mode"] for s in self.states[:3]],
                         ["dxgi_dupl_borderless", "window_printwindow", "dxgi_dupl_borderless"])
        self.assertEqual([locked for _, locked, inst in self.presents if inst is self.instances],
                         [True, False, True, True])
        moves = [c.args for c in self.ctrl._u32.SetWindowPos.call_args_list]
        self.assertTrue(all(r[-1] & win32con.SWP_NOZORDER for r in moves if r[2:6] == RECT))
        self.assertEqual(sum(r[1] is d3d.HWND_TOPMOST for r in moves), 2)

    def test_record_mode_uses_window_capture_on_win10(self):
        self.gpu.wgc.acquire_window_viewport.side_effect = ["new_frame", "unavailable"]
        self.run_frames(19045, [True, False], record=True)
        self.factory.assert_called_once_with(desktop_duplication=False)
        self.ctrl._u32.SetWindowDisplayAffinity.assert_not_called()
        self.gpu.acquire_duplication_viewport.assert_not_called()
        self.assertEqual(self.gpu.wgc.acquire_window_viewport.call_count, 2)
        self.assertEqual([locked for _, locked, inst in self.presents if inst is self.instances], [False, False])
        self.engine.capture.capture_viewport.assert_called_once_with(window_only=True)
        self.engine.set_capture_idle.assert_not_called()

    def test_failed_win10_affinity_uses_only_printwindow(self):
        self.run_frames(19045, [True], affinity_ok=False)
        self.factory.assert_called_once_with(desktop_duplication=False)
        self.gpu.wgc.acquire_window_viewport.assert_not_called()
        self.gpu.acquire_duplication_viewport.assert_not_called()
        self.engine.capture.capture_viewport.assert_called_once_with(window_only=True)

    def test_missing_winrt_library_keeps_overlay_and_window_capture_running(self):
        with patch.object(type(self.gpu), "wgc", create=True, new_callable=PropertyMock,
                          side_effect=OSError("WGC unavailable")):
            self.run_frames(26300, [False])
        self.gpu.acquire_duplication_viewport.assert_not_called()
        self.engine.capture.capture_viewport.assert_called_once_with(window_only=True)
        self.assertTrue(self.ctrl.wgc_info["overlay_visible"])
        self.assertEqual(self.ctrl.wgc_info["mode"], "window_printwindow")

    def test_unsafe_z_order_hides_overlay_and_continues_tracking_until_minimized(self):
        self.run_frames(26300, [True, False, None], can_place=False)
        self.assertEqual(self.engine.process_gpu_frame.call_count, 2)
        self.assertEqual(self.gpu.wgc.acquire_window_viewport.call_count, 2)
        self.assertFalse(self.states[1][0]["overlay_visible"])
        self.assertFalse(any(i == 1 and inst is self.instances for i, _, inst in self.presents))
        self.assertEqual(self.states[2][0]["mode"], "idle")
        self.assertEqual(self.states[2][0]["target_hwnd"], 0)
        self.engine.set_capture_idle.assert_called_once_with()
        self.gpu.wgc.stop_session.assert_called_once_with()

    def test_win11_windowed_foreground_prefers_same_band_and_falls_back_to_topmost(self):
        # Non-fullscreen, non-topmost game on Win11 stays in the same Z-order band when foreground.
        with patch.object(overlay.D3D11FrameLockedOverlay, "_target_needs_topmost", return_value=False), \
             patch.object(overlay.D3D11FrameLockedOverlay, "_needs_foreground_raise", return_value=False):
            self.run_frames(26300, [False, True], can_place=True)
        self.assertEqual([s[0]["place_mode"] for s in self.states], ["bg_sameband", "fg_sameband"])
        moves = [c.args for c in self.ctrl._u32.SetWindowPos.call_args_list]
        self.assertEqual(sum(r[1] is d3d.HWND_TOPMOST for r in moves), 0)
        self.assertGreaterEqual(self.gpu.commit_composition.call_count, 2)

        # If same-band placement cannot stay above the foreground game, atomically promote to HWND_TOPMOST
        # and keep it sticky on subsequent foreground frames instead of demoting back to NOTOPMOST every frame.
        self.presents.clear()
        self.states.clear()
        self.index = -1
        self.gpu.close.reset_mock()
        self.gpu.commit_composition.reset_mock()
        # Frame 1: same-band fails (_needs_foreground_raise=True), promotes to topmost;
        # Frame 2+: already above (_needs_foreground_raise=False), stays sticky without re-demoting or re-promoting.
        raise_seq = [True, True, True, False, False]
        with patch.object(overlay.D3D11FrameLockedOverlay, "_target_needs_topmost", return_value=False), \
             patch.object(overlay.D3D11FrameLockedOverlay, "_needs_foreground_raise", side_effect=lambda _h: raise_seq.pop(0) if raise_seq else False):
            self.run_frames(26300, [True, True], can_place=False)
        self.assertEqual([s[0]["place_mode"] for s in self.states], ["fg_topmost_fallback", "fg_topmost_fallback"])
        moves = [c.args for c in self.ctrl._u32.SetWindowPos.call_args_list]
        self.assertEqual(sum(r[1] is d3d.HWND_TOPMOST for r in moves), 1)
        self.assertEqual(self.gpu.commit_composition.call_count, 1)

    def test_frame_from_rebound_window_is_discarded(self):
        self.gpu.wgc.acquire_window_viewport.return_value = "unavailable"
        frame = list(self.engine.capture.capture_viewport.return_value)
        frame[2] = BROWSER
        self.engine.capture.capture_viewport.return_value = tuple(frame)
        self.run_frames(26300, [False])
        self.engine.process_frame.assert_not_called()
        self.engine.set_capture_idle.assert_not_called()


class CapturePrimitiveTests(unittest.TestCase):
    def test_headless_empty_frame_preserves_fix_until_window_disappears(self):
        engine = VisionEngine.__new__(VisionEngine)
        engine.db = Mock(overlay_enabled=True)
        engine._snapshot = VisionSnapshot(window_found=True, window_hwnd=GAME)
        engine.capture = Mock()
        engine.capture.capture_viewport.return_value = None
        engine.capture.find_target_window.side_effect = [(GAME, "game"), None]
        engine.set_capture_idle = Mock()
        resets = []
        def tick(_):
            resets.append(engine.set_capture_idle.call_count)
            engine._running = len(resets) < 2
        engine._running = True
        with patch("ap_map_overlay.vision_engine.time.sleep", side_effect=tick):
            engine._loop()
        self.assertEqual(resets, [0, 1])

    def test_legacy_qt_undo_registration_is_released_and_queued_undo_ignores_browser(self):
        db, engine = Mock(hotkey_undo_mark="Ctrl+Alt+Z"), Mock(gps=None)
        ctrl = overlay.D3D11FrameLockedOverlay(db, engine)
        ctrl._u32, ctrl._ready_evt = Mock(), Mock()
        ctrl._hwnd, ctrl._last_target_hwnd = OVERLAY, GAME
        engine.capture.last_hwnd = GAME
        with patch.object(overlay.threading, "Thread"), patch.object(overlay, "QCoreApplication"), \
             patch.object(overlay, "QTimer") as timer:
            self.assertTrue(ctrl.start())
        delay, unregister = timer.singleShot.call_args.args
        self.assertEqual(delay, 0)
        unregister()
        ctrl._u32.UnregisterHotKey.assert_called_once_with(None, 0xA103)
        with patch.object(overlay, "current_client", return_value=False):
            ctrl.undo_last_auto()
        db.undo_last_auto.assert_not_called()
        db.hotkey_undo_mark = "Alt+U"
        ctrl._toolbar_hitboxes = [((0, 0, 30, 30), "undo", "")]
        with patch.object(overlay, "current_client", return_value=True), patch.object(overlay, "run_hotkey") as undo:
            ctrl.undo_last_auto()
            undo.assert_not_called()
            ctrl._handle_left_click(10, 10)
            undo.assert_called_once_with("hotkey_undo_mark", db, engine, None)

        ctrl._u32.GetForegroundWindow.return_value = BROWSER
        with patch.object(win32gui, "IsWindow", return_value=True):
            ctrl._force_focus_window(GAME)
        ctrl._u32.SetForegroundWindow.assert_not_called()
        ctrl._u32.ClipCursor.assert_not_called()

    def test_window_only_clears_dib_and_reads_native_client_without_screen_capture(self):
        cap = DesktopGameWindowCapture.__new__(DesktopGameWindowCapture)
        cap._u32, cap._dib_pw, cap._grab_via_screen_bitblt = Mock(), Mock(), Mock()
        cap.find_target_window = Mock(return_value=(GAME, "game"))
        cap.binding_current = Mock(return_value=True)
        for width, height, mode, foreground in ((800, 500, "manual", BROWSER), (840, 360, "auto", GAME)):
            with self.subTest(mode=mode, foreground=foreground):
                cap.db = SimpleNamespace(capture_mode=mode)
                dib = np.full((height + 18, width + 12, 4), 173, np.uint8)
                cap._dib_pw.ensure.return_value = (19, dib)
                paints = [True, False]
                cleared = []

                def print_window(hwnd, dc, flags):
                    cleared.append((hwnd.value, dc, flags, int(dib.max())))
                    if paints.pop(0):
                        dib[12:12+height, 5:5+width, 1] = np.arange(width) % 251
                    return True

                cap._u32.PrintWindow.side_effect = print_window
                with patch.object(win32gui, "GetClientRect", return_value=(0, 0, width, height)), \
                     patch.object(win32gui, "ClientToScreen", return_value=(-1920, 30)), \
                     patch.object(win32gui, "GetWindowRect", return_value=(-1925, 18, -1913+width, 36+height)), \
                     patch.object(win32gui, "IsIconic", return_value=False), \
                     patch.object(win32gui, "IsWindowVisible", return_value=True), \
                     patch.object(win32gui, "GetForegroundWindow", return_value=foreground):
                    captured = cap.capture_viewport(window_only=True)
                    self.assertIsNotNone(captured)
                    self.assertEqual((captured[0].shape, captured[1], captured[2], captured[-1]),
                                     ((height, width, 4), (-1920, 30, width, height), GAME, "dib_printwindow"))
                    np.testing.assert_array_equal(captured[0][0, :, 1], np.arange(width) % 251)
                    self.assertIsNone(cap.capture_viewport(window_only=True))
                self.assertEqual(cleared, [(GAME, 19, 2, 0)] * 2)
                cap._grab_via_screen_bitblt.assert_not_called()

    def test_background_z_order_demotes_and_checks_adjacency(self):
        ctrl = overlay.D3D11FrameLockedOverlay.__new__(overlay.D3D11FrameLockedOverlay)
        ctrl._hwnd = OVERLAY
        styles = {OVERLAY: win32con.WS_EX_TOPMOST, BROWSER: 0, GAME: 0}
        with patch.object(win32gui, "GetWindowLong", side_effect=lambda h, _: styles[h]), \
             patch.object(win32gui, "GetWindow", side_effect=[BROWSER, OVERLAY]), \
             patch.object(win32gui, "SetWindowPos") as position:
            self.assertTrue(ctrl._place_background_overlay(GAME))
        self.assertEqual([c.args[1] for c in position.call_args_list], [win32con.HWND_NOTOPMOST, BROWSER])
        self.assertTrue(all(c.args[-1] & win32con.SWP_NOACTIVATE for c in position.call_args_list))

        styles[OVERLAY], styles[BROWSER] = 0, win32con.WS_EX_TOPMOST
        with patch.object(win32gui, "GetWindowLong", side_effect=lambda h, _: styles[h]), \
             patch.object(win32gui, "GetWindow", side_effect=[BROWSER, BROWSER]), \
             patch.object(win32gui, "SetWindowPos") as position:
            self.assertFalse(ctrl._place_background_overlay(GAME))
        self.assertEqual(position.call_args.args[1], win32con.HWND_TOP)

    def test_show_preserves_real_background_window_order(self):
        # All three HWNDs belong to this test and stay offscreen and non-activating.
        flags = win32con.SWP_NOACTIVATE | win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
        style = win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE
        def window(name, ex_style):
            hwnd = win32gui.CreateWindowEx(ex_style, "Static", name, win32con.WS_POPUP,
                                          -24000, -24000, 800, 500, 0, 0, 0, None)
            self.addCleanup(win32gui.DestroyWindow, hwnd)
            return hwnd

        target = window("Issue 1 target", style)
        cover = window("Issue 1 cover", style)
        ctrl = overlay.D3D11FrameLockedOverlay.__new__(overlay.D3D11FrameLockedOverlay)
        ctrl._hwnd = window("Issue 1 overlay", style | win32con.WS_EX_TOPMOST)
        ctrl._u32 = ctypes.WinDLL("user32", use_last_error=True)
        ctrl._visible = False
        win32gui.SetWindowPos(cover, win32con.HWND_TOP, 0, 0, 0, 0, flags | win32con.SWP_SHOWWINDOW)
        win32gui.SetWindowPos(target, cover, 0, 0, 0, 0, flags | win32con.SWP_SHOWWINDOW)
        self.assertTrue(ctrl._place_background_overlay(target))
        ctrl._set_overlay_visible(True)
        self.assertTrue(win32gui.IsWindowVisible(ctrl._hwnd))
        self.assertEqual(win32gui.GetWindow(target, win32con.GW_HWNDPREV), ctrl._hwnd)
        # Windows attaches a hidden "Default IME" helper window to the thread, so walk visible/Z chain above overlay.
        cur = win32gui.GetWindow(ctrl._hwnd, win32con.GW_HWNDPREV)
        while cur and cur != cover and not win32gui.IsWindowVisible(cur):
            cur = win32gui.GetWindow(cur, win32con.GW_HWNDPREV)
        self.assertEqual(cur, cover)
        self.assertFalse(win32gui.GetWindowLong(ctrl._hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST)
        # Returning to a foreground fullscreen/topmost target after background demotion + hide must re-promote above it.
        ctrl._set_overlay_visible(False)
        win32gui.SetWindowPos(target, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
        win32gui.SetWindowPos(ctrl._hwnd, target, 0, 0, 0, 0, flags)
        self.assertTrue(ctrl._needs_foreground_raise(target))
        ctrl._set_overlay_visible(True, topmost=True)
        self.assertTrue(win32gui.IsWindowVisible(ctrl._hwnd))
        self.assertTrue(bool(win32gui.GetWindowLong(ctrl._hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST))
        self.assertFalse(ctrl._needs_foreground_raise(target))
        probe = ctrl._probe_overlay_window_state(target)
        self.assertTrue(probe["win_vis"])
        self.assertTrue(probe["above"])
        self.assertTrue(probe["ov_top"])
        self.assertTrue(probe["tg_top"])
        self.assertEqual(probe["ov_rect"], (-24000, -24000, -23200, -23500))

    def test_target_needs_topmost_distinguishes_windowed_fullscreen_and_win10(self):
        ctrl = overlay.D3D11FrameLockedOverlay.__new__(overlay.D3D11FrameLockedOverlay)
        ctrl._win11 = False
        self.assertTrue(ctrl._target_needs_topmost(GAME))

        ctrl._win11 = True
        with patch.object(win32gui, "GetWindowLong", return_value=0):
            self.assertFalse(ctrl._target_needs_topmost(GAME))

        with patch.object(win32gui, "GetWindowLong", return_value=win32con.WS_EX_TOPMOST):
            self.assertTrue(ctrl._target_needs_topmost(GAME))

        with patch.object(win32gui, "GetWindowLong", side_effect=win32gui.error(1400, "GetWindowLong", "invalid")):
            self.assertTrue(ctrl._target_needs_topmost(GAME))

    def test_place_background_ignores_hidden_helper_and_cross_band_promote_resets_surface(self):
        flags = win32con.SWP_NOACTIVATE | win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
        style = win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE
        target = win32gui.CreateWindowEx(style, "Static", "Issue1Target", win32con.WS_POPUP,
                                         -24000, -24000, 600, 400, 0, 0, 0, None)
        self.addCleanup(win32gui.DestroyWindow, target)
        helper = win32gui.CreateWindowEx(style, "Static", "HiddenOwnedHelper", win32con.WS_POPUP,
                                         -24000, -24000, 10, 10, target, 0, 0, None)
        self.addCleanup(win32gui.DestroyWindow, helper)
        ov = win32gui.CreateWindowEx(style, "Static", "Issue1Overlay", win32con.WS_POPUP,
                                     -24000, -24000, 600, 400, 0, 0, 0, None)
        self.addCleanup(win32gui.DestroyWindow, ov)
        win32gui.SetWindowPos(target, win32con.HWND_TOP, 0, 0, 0, 0, flags | win32con.SWP_SHOWWINDOW)
        win32gui.SetWindowPos(ov, win32con.HWND_TOP, 0, 0, 0, 0, flags | win32con.SWP_SHOWWINDOW)

        ctrl = overlay.D3D11FrameLockedOverlay.__new__(overlay.D3D11FrameLockedOverlay)
        ctrl._hwnd = ov
        ctrl._u32 = ctypes.WinDLL("user32", use_last_error=True)
        ctrl._visible = True
        ctrl._win11 = False
        self.assertTrue(ctrl._place_background_overlay(target))
        self.assertFalse(ctrl._needs_foreground_raise(target))

        # On Win10, promoting to HWND_TOPMOST must NOT hide the window first.
        with patch.object(ctrl._u32, "ShowWindow", wraps=ctrl._u32.ShowWindow) as show_win:
            ctrl._set_overlay_visible(True, topmost=True, reset_surface=True)
        show_win.assert_not_called()
        self.assertTrue(win32gui.IsWindowVisible(ov))
        self.assertTrue(bool(win32gui.GetWindowLong(ov, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST))

        # Demote back to non-topmost, then test Win11 reset_surface uses SWP_FRAMECHANGED without hiding first.
        win32gui.SetWindowPos(ov, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        ctrl._win11 = True
        with patch.object(ctrl._u32, "ShowWindow", wraps=ctrl._u32.ShowWindow) as show_win, \
             patch.object(ctrl._u32, "SetWindowPos", wraps=ctrl._u32.SetWindowPos) as set_pos:
            ctrl._set_overlay_visible(True, topmost=True, reset_surface=True)
        show_win.assert_not_called()
        self.assertTrue(bool(set_pos.call_args.args[-1] & d3d.SWP_FRAMECHANGED))
        self.assertTrue(win32gui.IsWindowVisible(ov))
        self.assertTrue(bool(win32gui.GetWindowLong(ov, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST))

        # If Windows silently drops WS_EX_TOPMOST on SetWindowPos, explicitly enforce ex-style + SWP_FRAMECHANGED.
        ctrl._win11 = False
        with patch.object(win32gui, "GetWindowLong", return_value=0), \
             patch.object(ctrl._u32, "SetWindowPos", return_value=1) as mock_swp, \
             patch.object(ctrl._u32, "GetWindowLongPtrW", return_value=0), \
             patch.object(ctrl._u32, "SetWindowLongPtrW") as mock_set_ex:
            ctrl._set_overlay_visible(True, topmost=True)
        mock_set_ex.assert_called_once()
        self.assertTrue(bool(mock_set_ex.call_args.args[2] & d3d.WS_EX_TOPMOST))
        self.assertEqual(mock_swp.call_count, 2)
        self.assertTrue(bool(mock_swp.call_args.args[-1] & d3d.SWP_FRAMECHANGED))

    def test_present_returns_signed_hresult(self):
        gpu = d3d.D3D11GpuEngine.__new__(d3d.D3D11GpuEngine)
        gpu.swapchain, gpu.rtv_backbuf = ctypes.c_void_p(), ctypes.c_void_p(1)
        self.assertLess(gpu.present_frame(False, None), 0)
        gpu.swapchain, gpu._sc_size = ctypes.c_void_p(2), (640, 360)
        gpu._render_into_rtv = Mock()
        for hr in (0, 0x087A0001, -2005270523):
            with self.subTest(hr=hr), patch.object(d3d, "_vfn", return_value=Mock(return_value=hr)) as vfn:
                self.assertEqual(gpu.present_frame(False, None), hr)
                self.assertEqual(vfn.call_args.args[1], 8)

    def test_window_only_gpu_cannot_create_a_duplication_session_on_retry(self):
        gpu = d3d.D3D11GpuEngine.__new__(d3d.D3D11GpuEngine)
        gpu._desktop_duplication_enabled = gpu._dupl_frame_held = False
        gpu.dupl, gpu.output1 = ctypes.c_void_p(), ctypes.c_void_p(1)
        with patch.object(d3d, "_vfn") as com:
            self.assertFalse(gpu._recreate_duplication(force=True))
            com.assert_not_called()

    def test_real_windows_build_defeats_appcompat_version_lie(self):
        # When sys.getwindowsversion is the real C builtin (not patched by a test),
        # is_win11_or_newer() must consult RtlGetVersion (real_windows_build) so Windows
        # PCA / AppCompat version-lie shims on an EXE path cannot force Win11 onto the Win10 WDA path.
        self.assertIs(overlay.sys.getwindowsversion, overlay._NATIVE_GETWINVER)
        real_b = overlay.diagnostics.real_windows_build()
        self.assertGreaterEqual(real_b, 10240)
        with patch.object(overlay.diagnostics, "real_windows_build", return_value=22000):
            self.assertTrue(overlay.is_win11_or_newer())
        with patch.object(overlay.diagnostics, "real_windows_build", return_value=19045):
            self.assertFalse(overlay.is_win11_or_newer())


if __name__ == "__main__":
    unittest.main()

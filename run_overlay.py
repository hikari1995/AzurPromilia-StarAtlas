"""Start the local desktop control hub, frame-locked overlay and offline atlas."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from functools import partial
import logging
import os
import socket
import subprocess
import sys
import threading
import webbrowser

from ap_map_overlay import diagnostics
from ap_map_overlay.app_meta import APP_NAME, state_dir
from ap_map_overlay.update_checker import schedule_headless_check


def ensure_admin(argv=None):
    """Return None when elevated, otherwise the exit code of this launcher."""
    shell = ctypes.windll.shell32
    if shell.IsUserAnAdmin():
        return None

    if getattr(sys, "frozen", False):
        arguments = list(sys.argv[1:] if argv is None else argv)
    elif argv is None and getattr(sys, "orig_argv", None):
        arguments = list(sys.orig_argv[1:])
    else:
        arguments = [os.path.abspath(__file__), *(sys.argv[1:] if argv is None else argv)]

    elevate = shell.ShellExecuteW
    elevate.argtypes = [
        wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int,
    ]
    elevate.restype = wintypes.HINSTANCE
    try:
        result = int(elevate(
            None, "runas", sys.executable,
            subprocess.list2cmdline(arguments), os.getcwd(), 1,
        ) or 0)
        if result > 32:
            return 0
        message = f"管理员权限请求未完成（错误码 {result}），请重新启动并确认 UAC 提示。"
    except OSError as error:
        message = f"管理员权限请求失败：{error}"
    if sys.stderr is not None:
        print(message, file=sys.stderr)
    else:
        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x30)
    return 1


def bind_local(port):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(128)
        return listener
    except OSError:
        listener.close()
        raise


def register_hotkeys(app, overlay):
    from PyQt5.QtCore import QAbstractNativeEventFilter
    import win32con
    log = logging.getLogger("ap_map_overlay.hotkeys")
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    u32.RegisterHotKey.restype = wintypes.BOOL
    u32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.UnregisterHotKey.restype = wintypes.BOOL
    entries = (
        ("F6", 0, win32con.VK_F6, partial(overlay.request_set_gps_draw, None, source="wm_hotkey:F6")),
        ("F8", 0, win32con.VK_F8, partial(overlay.request_set_interactive, None, source="wm_hotkey:F8")),
        ("Alt+M", win32con.MOD_ALT, ord("M"), partial(overlay.request_set_interactive, None, source="wm_hotkey:Alt+M")),
        ("Ctrl+Alt+Z", win32con.MOD_ALT | win32con.MOD_CONTROL, ord("Z"), overlay.undo_last_auto),
        ("F9", 0, win32con.VK_F9, overlay.open_companion_web),
    )
    handlers = {}
    registered_names = []
    failed_names = []
    for index, (name, modifiers, key, handler) in enumerate(entries, 0xA100):
        ctypes.set_last_error(0)
        if u32.RegisterHotKey(None, index, modifiers | 0x4000, key):
            handlers[index] = handler
            registered_names.append(name)
        else:
            err = ctypes.get_last_error()
            failed_names.append(f"{name}(err={err})")
    if registered_names:
        log.info("全局热键已注册: %s", ", ".join(registered_names))
    if failed_names:
        log.warning("部分全局热键注册被占用，已自动启用前台硬件按键兜底: %s", ", ".join(failed_names))

    class NativeFilter(QAbstractNativeEventFilter):
        def nativeEventFilter(self, event_type, message):
            if bytes(event_type) in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == win32con.WM_HOTKEY and msg.wParam in handlers:
                    handlers[msg.wParam]()
                    return True, 0
            return False, 0

    events = NativeFilter()
    app.installNativeEventFilter(events)
    app.aboutToQuit.connect(lambda: [u32.UnregisterHotKey(None, i) for i in handlers])
    return events


def main(argv=None):
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--debug", action="store_true", help="本次运行启用详细诊断日志")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--no-gui", "--headless-server", action="store_true", help="仅启动本地星图服务与视觉识别")
    parser.add_argument("--no-vision-loop", action="store_true", help="仅使用离线地图")
    parser.add_argument("--open-browser", action="store_true", help="同时打开独立星图")
    parser.add_argument("--record-demo", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--debug-record-exclusion", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--debug-gpu-full-frame", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not args.no_gui:
        elevation_result = ensure_admin(argv)
        if elevation_result is not None:
            return elevation_result
    session = diagnostics.initialize(debug=args.debug, gui=not args.no_gui)
    log = logging.getLogger("ap_map_overlay.startup")
    explicit_port = args.port is not None
    req_port = 18765 if args.port is None else args.port
    if not 1 <= req_port <= 65535:
        parser.error("端口必须在 1 至 65535 之间")
    args.port = req_port
    for stream in ("stdout", "stderr"):
        if getattr(sys, stream) is None:
            setattr(sys, stream, open(os.devnull, "w", encoding="utf-8"))

    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except AttributeError:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)

    try:
        is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        is_admin = False
    log.info("启动环境 %s admin=%s", session.summary(), is_admin)
    import uvicorn
    from ap_map_overlay.database import MapDatabase
    from ap_map_overlay.gps_router import GpsNavigator
    from ap_map_overlay.vision_engine import VisionEngine
    from ap_map_overlay.web_server import create_web_app
    qt = None
    if not args.no_gui:
        from PyQt5.QtCore import Qt
        from PyQt5.QtWidgets import QApplication, QMessageBox
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
        qt = QApplication([sys.argv[0]])
        qt.setApplicationName(APP_NAME)
    listener = None
    last_error = None
    candidate_ports = [args.port] if explicit_port else list(range(args.port, args.port + 11))
    for cand in candidate_ports:
        try:
            listener = bind_local(cand)
            session.port = args.port = cand
            log.info("本地服务监听 127.0.0.1:%d", cand)
            break
        except OSError as error:
            log.warning("本地端口 %d 绑定失败 (%s)", cand, error.errno)
            last_error = error
    if listener is None:
        message = f"无法启动本地星图服务（127.0.0.1:{args.port}）。请检查端口占用或使用 --port 指定其他端口。"
        if qt:
            QMessageBox.warning(None, APP_NAME, message)
        print(message, last_error, file=sys.stderr)
        return 1

    with listener:
        db = MapDatabase()
        gps = GpsNavigator(db, state_dir() / "gps_route.json")
        ctrl, gpu_status = {}, {}
        overlay = hub = None
        if qt:
            from ap_map_overlay.control_hub_window import ControlHubWindow
            hub = ControlHubWindow(db, None, gps, web_port=args.port, gpu_info=lambda: gpu_status)
            hub.show()
            qt.processEvents()
        engine = VisionEngine(db, gps=gps)
        if hub:
            hub.engine = engine
        if qt and not args.no_vision_loop:
            from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay
            overlay = D3D11FrameLockedOverlay(
                db, engine, web_port=args.port, gps=gps, allow_capture=args.record_demo,
                debug_record_exclusion=args.debug_record_exclusion,
                debug_gpu_full_frame=args.debug_gpu_full_frame
            )
            if overlay.start():
                ctrl.update(get_interactive=lambda: overlay.interactive, get_gps_draw=lambda: overlay.gps_draw_mode,
                            set_interactive=overlay.request_set_interactive, set_gps_draw=overlay.request_set_gps_draw,
                            gpu_active=lambda: True, gpu_adapter=lambda: overlay.gpu_adapter_name,
                            gpu_vram_mb=lambda: overlay.gpu_vram_mb, gpu_present_ms=lambda: overlay.gpu_present_ms,
                            gpu_fps=lambda: overlay.gpu_fps_ema, wgc_info=lambda: overlay.wgc_info)
                hub.gpu_info = lambda: {"fps": overlay.gpu_fps_ema}
                hub.hotkeys = register_hotkeys(qt, overlay)
            else:
                gpu_status["error"] = overlay.init_error
        elif not args.no_vision_loop:
            engine.start_background_loop()
        app = create_web_app(db, engine, gps=gps, overlay_ctrl=ctrl)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning"))
        thread = None
        headless_check = None
        try:
            if args.open_browser:
                webbrowser.open(f"http://127.0.0.1:{args.port}/")
            if qt:
                thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
                thread.start()
                return qt.exec_()
            headless_check = schedule_headless_check(db)
            server.run(sockets=[listener])
            return 0
        finally:
            if headless_check:
                headless_check.cancel()
            server.should_exit = True
            if thread:
                thread.join(5)
            if overlay:
                overlay.stop()
            engine.stop()
            log.info("领航台正常退出")


if __name__ == "__main__":
    sys.exit(main())

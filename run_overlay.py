"""Start the local desktop control hub, frame-locked overlay and offline atlas."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from functools import lru_cache, partial
import io
import json
import logging
import math
import os
from pathlib import Path
import socket
import struct
import sys
import threading
import wave
import webbrowser

from ap_map_overlay import diagnostics
from ap_map_overlay.app_meta import APP_NAME, QQ_GROUP, state_dir
from ap_map_overlay.update_checker import schedule_headless_check

UI_STARTUP_GUARD_NAME = "ui_startup_guard.json"
UI_GUARD_VERSION = 4
ACTIVE_INSTANCE_NAME = "active_instance.json"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\APStarAtlasOverlay_SingleInstance_v1"


def _enable_per_monitor_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            pass


def _active_instance_path() -> Path:
    return state_dir() / ACTIVE_INSTANCE_NAME


def _write_active_instance(port: int, mode: str) -> None:
    try:
        p = _active_instance_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"pid": os.getpid(), "port": int(port), "mode": str(mode)}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def _remove_active_instance() -> None:
    try:
        _active_instance_path().unlink(missing_ok=True)
    except OSError:
        pass


def _acquire_single_instance_mutex():
    """Return (mutex_handle, already_running) for normal desktop launches on Windows."""
    if sys.platform != "win32" or os.environ.get("AP_ALLOW_MULTI_INSTANCE", "").strip() == "1":
        return None, False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    ctypes.set_last_error(0)
    handle = k32.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX_NAME)
    if not handle:
        return None, False
    already = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    return handle, already


def _close_mutex_handle(handle) -> None:
    if handle and sys.platform == "win32":
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.CloseHandle(handle)
        except OSError:
            pass


def _activate_existing_instance(default_port: int = 18765) -> None:
    """Bring the running ControlHubWindow to foreground, or open the active web_hub page."""
    if sys.platform == "win32":
        try:
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            u32.EnumWindows.argtypes = [enum_proc_t, wintypes.LPARAM]
            u32.EnumWindows.restype = wintypes.BOOL
            u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            u32.GetWindowTextLengthW.restype = ctypes.c_int
            u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            u32.GetWindowTextW.restype = ctypes.c_int
            u32.IsWindowVisible.argtypes = [wintypes.HWND]
            u32.IsWindowVisible.restype = wintypes.BOOL
            u32.IsIconic.argtypes = [wintypes.HWND]
            u32.IsIconic.restype = wintypes.BOOL
            u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            u32.GetWindowLongW.restype = ctypes.c_long
            u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            u32.ShowWindow.restype = wintypes.BOOL
            u32.SetForegroundWindow.argtypes = [wintypes.HWND]
            u32.SetForegroundWindow.restype = wintypes.BOOL
            found = []

            @enum_proc_t
            def _visit(hwnd, _lparam):
                if not (u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd)):
                    return True
                length = u32.GetWindowTextLengthW(hwnd)
                if length <= 0 or length > 64:
                    return True
                buf = ctypes.create_unicode_buffer(length + 2)
                u32.GetWindowTextW(hwnd, buf, length + 1)
                if buf.value == APP_NAME:
                    exstyle = u32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
                    if not (exstyle & 0x00000020):  # Skip click-through overlay (WS_EX_TRANSPARENT)
                        found.append(hwnd)
                        return False
                return True

            u32.EnumWindows(_visit, 0)
            if found:
                target = found[0]
                u32.ShowWindow(target, 9 if u32.IsIconic(target) else 5)
                u32.SetForegroundWindow(target)
                return
        except Exception:
            pass

    port = int(default_port)
    mode = ""
    try:
        info = json.loads(_active_instance_path().read_text(encoding="utf-8"))
        if isinstance(info, dict) and int(info.get("port", 0) or 0) > 0:
            port = int(info["port"])
            mode = str(info.get("mode", ""))
    except (OSError, ValueError, TypeError):
        pass
    if mode == "web_hub":
        try:
            webbrowser.open(f"http://127.0.0.1:{port}/")
        except Exception:
            pass
    else:
        for cand in [port, *range(default_port, default_port + 5)]:
            try:
                with socket.create_connection(("127.0.0.1", cand), timeout=0.25):
                    webbrowser.open(f"http://127.0.0.1:{cand}/")
                    return
            except OSError:
                continue


def _ui_guard_path() -> Path:
    return state_dir() / UI_STARTUP_GUARD_NAME


def _load_ui_guard(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and int(data.get("guard_ver", 0) or 0) == UI_GUARD_VERSION:
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {"guard_ver": UI_GUARD_VERSION, "pending": False, "failures": 0,
            "compat_ui": False, "web_hub": False, "last_stage": ""}


def _save_ui_guard(path: Path, data: dict):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"guard_ver": UI_GUARD_VERSION, **data}, ensure_ascii=False).encode("utf-8")
        with open(path, "wb") as handle:
            handle.write(payload)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
    except OSError:
        pass


def _clear_ui_guard(path: Path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _resolve_ui_startup_mode(guard_path: Path, *, no_gui: bool = False,
                             force_compat: bool = False, force_web_hub: bool = False,
                             force_normal: bool = False, d3d9_crash: bool = False) -> dict:
    if no_gui:
        return {"mode": "headless", "compat_ui": False, "persist_compat": False,
                "failures": 0, "recovered_from_crash": False}
    if force_normal:
        _clear_ui_guard(guard_path)
        return {"mode": "gui", "compat_ui": False, "persist_compat": False,
                "failures": 0, "recovered_from_crash": False}
    if force_web_hub:
        return {"mode": "web_hub", "compat_ui": False, "persist_compat": False,
                "failures": 0, "recovered_from_crash": False}
    guard = _load_ui_guard(guard_path)
    failures = int(guard.get("failures", 0) or 0)
    saved_compat = bool(guard.get("compat_ui", False))
    saved_web_hub = bool(guard.get("web_hub", False))
    was_pending = bool(guard.get("pending", False))
    if was_pending:
        failures += 1
        # Known D3D9on12 / graphics-driver abort is immune to compat_ui: jump straight
        # to web_hub on the very first crash to avoid repeated aborts triggering Windows PCA shims.
        if d3d9_crash or failures >= 2:
            _save_ui_guard(guard_path, {
                "pending": False,
                "failures": failures,
                "compat_ui": False,
                "web_hub": True,
                "last_stage": "web_hub",
            })
            return {"mode": "web_hub", "compat_ui": False, "persist_compat": False,
                    "failures": failures, "recovered_from_crash": True}
        return {"mode": "gui", "compat_ui": True, "persist_compat": True,
                "failures": failures, "recovered_from_crash": True}
    if saved_web_hub and not force_compat:
        return {"mode": "web_hub", "compat_ui": False, "persist_compat": False,
                "failures": failures, "recovered_from_crash": False}
    env_web_hub = os.environ.get("AP_WEB_HUB", "").strip().lower() in ("1", "true", "yes")
    if env_web_hub and not force_compat:
        return {"mode": "web_hub", "compat_ui": False, "persist_compat": False,
                "failures": 0, "recovered_from_crash": False}
    env_compat = os.environ.get("AP_COMPAT_UI", "").strip().lower() in ("1", "true", "yes")
    use_compat = bool(force_compat or env_compat or saved_compat)
    return {"mode": "gui", "compat_ui": use_compat, "persist_compat": saved_compat,
            "failures": 0, "recovered_from_crash": False}


def _fatal_log_size(log_dir: Path) -> int:
    try:
        p = Path(log_dir) / "fatal_native.log"
        return p.stat().st_size if p.is_file() else 0
    except OSError:
        return 0


def _mark_ui_show_pending(guard_path: Path, *, failures: int, compat_ui: bool, fatal_log_offset: int = 0):
    _save_ui_guard(guard_path, {
        "pending": True,
        "failures": int(failures),
        "compat_ui": bool(compat_ui),
        "web_hub": False,
        "last_stage": "hub_show",
        "fatal_log_offset": max(0, int(fatal_log_offset)),
    })


def _mark_ui_show_succeeded(guard_path: Path, *, persist_compat: bool):
    if persist_compat:
        _save_ui_guard(guard_path, {
            "pending": False,
            "failures": 0,
            "compat_ui": True,
            "web_hub": False,
            "last_stage": "ok",
        })
    else:
        _clear_ui_guard(guard_path)


def _detect_d3d9_driver_crash(log_dir: Path, *, since_offset: int = 0) -> bool:
    """Detect the known Intel D3D9on12 (igd12um* + Direct3DCreate9) crash signature in fatal_native.log."""
    try:
        native = Path(log_dir) / "fatal_native.log"
        if not native.is_file():
            return False
        size = native.stat().st_size
        start = max(0, int(since_offset))
        if size <= start:
            return False
        read_from = max(start, size - 24576)
        with open(native, "rb") as handle:
            if read_from > 0:
                handle.seek(read_from)
            tail = handle.read().decode("utf-8", errors="ignore").lower()
        return ("direct3dcreate9" in tail) and any(
            token in tail for token in ("d3d9on12", "igd12um", "igdum", "igd9")
        )
    except OSError:
        return False


def _create_web_hub_tray(qt, port: int, guard_path: Path, db=None):
    """Pure Win32 tray icon & native popup menu for web_hub mode (zero QWidget / zero d3d9.dll)."""
    from PyQt6.QtCore import QMetaObject, Qt
    from ap_map_overlay import app_meta, update_checker
    from ap_map_overlay.win32_tray import Win32TrayIcon

    web_url = f"http://127.0.0.1:{port}/"
    update_url = f"http://127.0.0.1:{port}/?update=1"
    workshop_url = f"http://127.0.0.1:{port}/?tab=workshop"
    ico_path = app_meta.STATIC_DIR / "assets" / "lumi_icon.ico"

    def _update_label() -> str:
        info = update_checker.get_cached_update(db) if db is not None else None
        return f"★ 发现新版本 {info['version']}（点击查看更新）" if info else ""

    def _export_logs():
        try:
            diagnostics.reveal_zip(diagnostics.export_diagnostics_zip())
        except Exception:
            pass

    def _open_logs():
        try:
            diagnostics.open_log_directory()
        except Exception:
            pass

    def _quit_app():
        QMetaObject.invokeMethod(qt, "quit", Qt.ConnectionType.QueuedConnection)

    def _restore_desktop():
        answer = 1
        try:
            answer = ctypes.windll.user32.MessageBoxW(
                None,
                "将重置桌面主控台记录并退出当前后台服务；退出后重新双击启动领航台即可尝试恢复默认桌面窗口。\n\n是否立即重置并退出？",
                APP_NAME,
                0x01 | 0x20 | 0x40000 | 0x10000,
            )
        except Exception:
            answer = 1
        if answer == 1:
            _clear_ui_guard(guard_path)
            _quit_app()

    tray = Win32TrayIcon(
        tooltip=f"{APP_NAME}（浏览器主控 + 165Hz 悬浮层）",
        icon_path=ico_path,
        on_open_web=lambda: webbrowser.open(web_url),
        on_open_workshop=lambda: webbrowser.open(workshop_url),
        on_export_logs=_export_logs,
        on_open_logs=_open_logs,
        on_restore_desktop=_restore_desktop,
        on_quit=_quit_app,
        get_update_label=_update_label,
        on_open_update=lambda: webbrowser.open(update_url),
    )
    tray.start()
    return tray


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


@lru_cache(maxsize=1)
def _build_kibo_chime_wav() -> bytes:
    """Synthesize a gentle two-note crystal chime (E6 -> B6) instead of a Windows alert sound."""
    rate = 22050
    duration_s = 0.36
    total = int(rate * duration_s)
    notes = ((0.0, 0.22, 1318.51, 0.16), (0.09, 0.27, 1975.53, 0.14))
    samples = bytearray(total * 2)
    for i in range(total):
        t = i / rate
        val = 0.0
        for start, length, freq, amp in notes:
            dt = t - start
            if 0.0 <= dt < length:
                attack = min(1.0, dt / 0.008)
                decay = math.exp(-dt * 10.5)
                tone = (math.sin(2.0 * math.pi * freq * dt)
                        + 0.25 * math.sin(2.0 * math.pi * freq * 2.0 * dt))
                val += amp * attack * decay * tone
        clipped = max(-0.95, min(0.95, val))
        struct.pack_into("<h", samples, i * 2, int(clipped * 32767))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples)
    return buf.getvalue()


def play_kibo_chime():
    import winsound
    try:
        winsound.PlaySound(
            _build_kibo_chime_wav(),
            winsound.SND_MEMORY | winsound.SND_ASYNC | winsound.SND_NOSTOP,
        )
    except RuntimeError:
        pass  # The user may have disabled system sounds or another sound is playing.


def register_hotkeys(app, overlay):
    from PyQt6.QtCore import QAbstractNativeEventFilter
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
    parser.add_argument("--compat-ui", action="store_true", help="使用原生实色兼容窗口与 GDI 软件渲染启动主控台")
    parser.add_argument("--web-hub", action="store_true", help="跳过桌面主控台窗口，改用浏览器星图控制台并保留 165Hz 游戏悬浮层")
    parser.add_argument("--normal-ui", action="store_true", help="重置兼容窗口记录并尝试恢复默认界面")
    parser.add_argument("--no-vision-loop", action="store_true", help="仅使用离线地图")
    parser.add_argument("--open-browser", action="store_true", help="同时打开独立星图")
    parser.add_argument("--record-demo", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    _enable_per_monitor_dpi_awareness()
    explicit_port = args.port is not None
    req_port = 18765 if args.port is None else args.port
    if not 1 <= req_port <= 65535:
        parser.error("端口必须在 1 至 65535 之间")
    args.port = req_port
    for stream in ("stdout", "stderr"):
        if getattr(sys, stream) is None:
            setattr(sys, stream, open(os.devnull, "w", encoding="utf-8"))

    instance_mutex = None
    if not args.no_gui and not explicit_port:
        instance_mutex, already_running = _acquire_single_instance_mutex()
        if already_running:
            _activate_existing_instance(req_port)
            _close_mutex_handle(instance_mutex)
            return 0

    try:
        guard_path = _ui_guard_path()
        pre_log_dir = diagnostics.log_directory()
        prev_guard = _load_ui_guard(guard_path)
        d3d9_conflict = False
        if prev_guard.get("pending"):
            d3d9_conflict = _detect_d3d9_driver_crash(
                pre_log_dir,
                since_offset=int(prev_guard.get("fatal_log_offset", 0) or 0),
            )
        ui_plan = _resolve_ui_startup_mode(
            guard_path,
            no_gui=args.no_gui,
            force_compat=args.compat_ui,
            force_web_hub=args.web_hub,
            force_normal=args.normal_ui,
            d3d9_crash=d3d9_conflict,
        )
        web_hub_mode = ui_plan["mode"] == "web_hub"
        if web_hub_mode:
            args.open_browser = True
        session = diagnostics.initialize(debug=args.debug, gui=not args.no_gui)
        log = logging.getLogger("ap_map_overlay.startup")
        fallback_notice_detail = None
        if web_hub_mode and ui_plan["recovered_from_crash"]:
            if not d3d9_conflict:
                d3d9_conflict = _detect_d3d9_driver_crash(
                    session.directory,
                    since_offset=int(prev_guard.get("fatal_log_offset", 0) or 0),
                )
            if d3d9_conflict:
                msg = (
                    "检测到当前系统 Intel 核显驱动（D3D9on12）导致桌面窗口异常中止，"
                    "已自动切换为「浏览器主控 + 165Hz 游戏内悬浮层」模式（全部图层投影、GPS、罗盘、热键与右下角托盘均正常生效）。"
                )
                fallback_notice_detail = (
                    f"{msg}\n\n"
                    "现在可以直接在已自动打开的浏览器页面控制星图并进游戏使用。\n"
                    "如需日后恢复桌面主控台窗口：请更新最新版显卡驱动，"
                    "或在系统「设置 → 系统 → 屏幕 → 图形」中调整图形首选项后，"
                    "右键右下角托盘选择「恢复默认桌面主控台」。"
                )
            else:
                msg = (
                    f"检测到桌面主控台连续 {ui_plan['failures']} 次在显示窗口阶段异常中止，"
                    "本次已自动切换为「浏览器主控 + 165Hz 游戏内悬浮层」模式（全部图层、GPS、罗盘、热键与右下角托盘均正常生效）。"
                )
                fallback_notice_detail = f"{msg}\n\n若需帮我们定位桌面窗口冲突原因，可将 logs 文件夹发到{QQ_GROUP}。"
            log.error(msg)
            session.write_native_note(f"[WebHubFallback] {msg}")
        elif web_hub_mode:
            log.info("领航台以「浏览器主控 + 165Hz 游戏内悬浮层」模式启动（已跳过桌面主控台窗口）")
        elif ui_plan["recovered_from_crash"]:
            log.warning(
                "检测到上次主控台窗口显示阶段异常中止（累计 %d 次），本次自动切换深度兼容窗口模式（原生窗口 + GDI 字体 + Fusion + 软件渲染）",
                ui_plan["failures"],
            )
        elif ui_plan["compat_ui"]:
            log.info("主控台以深度兼容窗口模式启动（原生窗口 + GDI 字体 + Fusion + 软件渲染）")

        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            is_admin = False
        summary_info = session.summary()
        log.info("启动环境 %s admin=%s", summary_info, is_admin)
        real_b = summary_info.get("real_windows_build", 0)
        rep_b = summary_info.get("reported_windows_build", 0)
        compat_env = summary_info.get("compat_layer", "")
        if (rep_b and real_b and rep_b != real_b) or compat_env:
            log.warning(
                "检测到 Windows 兼容层或系统版本伪装 (real_build=%s, reported_build=%s, compat_layer=%r)，已按真实内核版本运行",
                real_b, rep_b, compat_env,
            )
        import uvicorn
        from ap_map_overlay.database import MapDatabase
        from ap_map_overlay.gps_router import GpsNavigator
        from ap_map_overlay.vision_engine import VisionEngine
        from ap_map_overlay.web_server import create_web_app
        qt = None
        if not args.no_gui:
            if ui_plan["compat_ui"]:
                os.environ.setdefault("QT_OPENGL", "software")
                os.environ.setdefault("QT_QUICK_BACKEND", "software")
                if not os.environ.get("QT_QPA_PLATFORM"):
                    os.environ["QT_QPA_PLATFORM"] = "windows:fontengine=gdi"
            session.install_qt_handler()
            from PyQt6.QtCore import QTimer, Qt
            from PyQt6.QtWidgets import QApplication, QMessageBox
            if not ui_plan["compat_ui"]:
                QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
            qt = QApplication([sys.argv[0]])
            qt.setApplicationName(APP_NAME)
            if ui_plan["compat_ui"]:
                qt.setStyle("Fusion")
            if web_hub_mode:
                qt.setQuitOnLastWindowClosed(False)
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
            if qt and not web_hub_mode:
                QMessageBox.warning(None, APP_NAME, message)
            elif web_hub_mode:
                try:
                    ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x30 | 0x40000 | 0x10000)
                except Exception:
                    pass
            print(message, last_error, file=sys.stderr)
            return 1

        _write_active_instance(args.port, ui_plan["mode"])
        with listener:
            db = MapDatabase()
            gps = GpsNavigator(db, state_dir() / "gps_route.json")
            ctrl, gpu_status = {}, {}
            overlay = hub = None
            web_hub_tray = hotkey_filter = None
            guard_settled = [False]

            def _settle_ui_guard():
                if not guard_settled[0]:
                    guard_settled[0] = True
                    _mark_ui_show_succeeded(guard_path, persist_compat=ui_plan["persist_compat"])

            if qt and not web_hub_mode:
                from ap_map_overlay.control_hub_window import ControlHubWindow
                hub = ControlHubWindow(
                    db, None, gps, web_port=args.port, gpu_info=lambda: gpu_status,
                    compat_ui=ui_plan["compat_ui"],
                    on_restore_normal_ui=lambda: _clear_ui_guard(guard_path),
                )
                log.info("准备显示主控台窗口 (compat_ui=%s)", ui_plan["compat_ui"])
                _mark_ui_show_pending(
                    guard_path,
                    failures=ui_plan["failures"],
                    compat_ui=ui_plan["compat_ui"],
                    fatal_log_offset=_fatal_log_size(session.directory),
                )
                hub.show()
                qt.processEvents()
                QTimer.singleShot(1500, _settle_ui_guard)
                qt.aboutToQuit.connect(_settle_ui_guard)
                log.info("主控台窗口首次显示完成")
            elif qt and web_hub_mode:
                try:
                    web_hub_tray = _create_web_hub_tray(qt, args.port, guard_path, db=db)
                    if not web_hub_tray.icon_registered:
                        log.warning("浏览器主控模式原生托盘首次注册未就绪，后台已启动自动重试")
                except Exception as error:
                    log.warning("浏览器主控模式原生托盘初始化失败，继续运行悬浮层: %s", error)
            engine = VisionEngine(db, gps=gps, on_special_kibo=play_kibo_chime if qt else None)
            if hub:
                hub.engine = engine
            if qt and not args.no_vision_loop:
                from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay
                overlay = D3D11FrameLockedOverlay(
                    db, engine, web_port=args.port, gps=gps, allow_capture=args.record_demo
                )
                if overlay.start():
                    ctrl.update(get_interactive=lambda: overlay.interactive, get_gps_draw=lambda: overlay.gps_draw_mode,
                                set_interactive=overlay.request_set_interactive, set_gps_draw=overlay.request_set_gps_draw,
                                gpu_active=lambda: True, gpu_adapter=lambda: overlay.gpu_adapter_name,
                                gpu_vram_mb=lambda: overlay.gpu_vram_mb, gpu_present_ms=lambda: overlay.gpu_present_ms,
                                gpu_fps=lambda: overlay.gpu_fps_ema, wgc_info=lambda: overlay.wgc_info)
                    hotkey_filter = register_hotkeys(qt, overlay)
                    if hub:
                        hub.gpu_info = lambda: {"fps": overlay.gpu_fps_ema}
                        hub.hotkeys = hotkey_filter
                    else:
                        ctypes.windll.user32.UnregisterHotKey(None, 0xA103)
                else:
                    gpu_status["error"] = overlay.init_error
            elif not args.no_vision_loop:
                engine.start_background_loop()
            app = create_web_app(db, engine, gps=gps, overlay_ctrl=ctrl)
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning"))
            thread = None
            headless_check = None
            try:
                if hub is None:
                    headless_check = schedule_headless_check(db)
                if qt:
                    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
                    thread.start()
                    if args.open_browser:
                        webbrowser.open(f"http://127.0.0.1:{args.port}/")
                    if fallback_notice_detail and os.environ.get("AP_SUPPRESS_FALLBACK_MSGBOX") != "1":
                        threading.Thread(
                            target=lambda text=fallback_notice_detail: ctypes.windll.user32.MessageBoxW(
                                None, text, APP_NAME, 0x40 | 0x40000 | 0x10000
                            ),
                            name="APFallbackNoticeThread",
                            daemon=True,
                        ).start()
                    return qt.exec()
                if args.open_browser:
                    webbrowser.open(f"http://127.0.0.1:{args.port}/")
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
                if web_hub_tray is not None:
                    web_hub_tray.stop()
                engine.stop()
                _remove_active_instance()
                log.info("领航台正常退出")
    finally:
        _close_mutex_handle(instance_mutex)


if __name__ == "__main__":
    sys.exit(main())

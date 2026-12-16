"""Local, opt-in recognition samples and privacy-limited desktop diagnostics."""
from __future__ import annotations

import atexit
from collections import deque
import ctypes
from ctypes import wintypes
from datetime import datetime
import faulthandler
import json
import logging
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
import os
from pathlib import Path
import platform
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile

from . import app_meta

RUNTIME = "xingtu_runtime.log"
OPTIONS = ("overlay_enabled", "overlay_bigmap_enabled", "overlay_minimap_gps_enabled",
           "show_routes", "hide_done", "auto_verify_kibo_puzzle", "auto_verify_chest_wumi",
           "auto_verify_astraxiom", "debug_verbose_log", "debug_attach_crops")
logger = logging.getLogger("ap_map_overlay")
logger.addHandler(logging.NullHandler())
logger.propagate = False
log = logging.getLogger(__name__)
_session = None


def log_directory(directory=None):
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else app_meta.resource_root()
    return Path(directory or os.environ.get("AP_LOG_DIR") or base / "logs").resolve()


def redact(text):
    # Cover Windows profiles from another machine, UNC profiles and POSIX home folders.
    text = re.sub(r"(?i)([/\\]+(?:users|documents and settings|home)[/\\]+)[^/\\\r\n\"']+",
                  r"\1<USER>", text)
    for name in {os.environ.get("USERNAME"), os.environ.get("USER"), Path.home().name} - {None, "", "<USER>"}:
        text = re.sub(r"(?i)(?<![\w])" + re.escape(name) + r"(?![\w])", "<USER>", text)
    text = re.sub(r"(?i)(\b(?:uid|account|username|password|access_token|api_key)\b[\"']?\s*[:=]\s*[\"']?)"
                  r"[^\"'\s,;}\]]+", r"\1<PRIVATE>", text)
    text = re.sub(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<PRIVATE>", text)
    if "@" in text:
        text = re.sub(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "<PRIVATE>", text)
    return text


class PrivateFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


_NATIVE_GETWINVER = getattr(sys, "getwindowsversion", None)


def real_windows_build() -> int:
    """Read the true kernel build via RtlGetVersion (immune to AppCompat / PCA version-lie shims)."""
    if sys.platform == "win32":
        class _OSVERSIONINFOW(ctypes.Structure):
            _fields_ = [
                ("dwOSVersionInfoSize", wintypes.DWORD),
                ("dwMajorVersion", wintypes.DWORD),
                ("dwMinorVersion", wintypes.DWORD),
                ("dwBuildNumber", wintypes.DWORD),
                ("dwPlatformId", wintypes.DWORD),
                ("szCSDVersion", wintypes.WCHAR * 128),
            ]

        info = _OSVERSIONINFOW()
        info.dwOSVersionInfoSize = ctypes.sizeof(info)
        try:
            ntdll = ctypes.WinDLL("ntdll")
            ntdll.RtlGetVersion.argtypes = [ctypes.POINTER(_OSVERSIONINFOW)]
            ntdll.RtlGetVersion.restype = ctypes.c_long
            if ntdll.RtlGetVersion(ctypes.byref(info)) == 0 and info.dwBuildNumber > 0:
                return int(info.dwBuildNumber)
        except (OSError, AttributeError):
            pass
    parts = platform.version().split(".")
    if len(parts) >= 3 and parts[2].isdigit():
        return int(parts[2])
    return reported_windows_build()


def reported_windows_build() -> int:
    if _NATIVE_GETWINVER is not None:
        try:
            return int(_NATIVE_GETWINVER().build)
        except Exception:
            return 0
    return 0


def _qt_runtime_version() -> str:
    try:
        from PyQt6.QtCore import QT_VERSION_STR
        return str(QT_VERSION_STR)
    except Exception:
        return ""


def _pe_file_version(path: str) -> str:
    if sys.platform != "win32" or not path:
        return ""
    try:
        ver = ctypes.WinDLL("version", use_last_error=True)
        ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        ver.GetFileVersionInfoW.restype = wintypes.BOOL
        ver.VerQueryValueW.argtypes = [
            ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)
        ]
        ver.VerQueryValueW.restype = wintypes.BOOL
        dummy = wintypes.DWORD(0)
        size = ver.GetFileVersionInfoSizeW(path, ctypes.byref(dummy))
        if not size:
            return ""
        raw = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, raw):
            return ""
        ptr = ctypes.c_void_p()
        length = wintypes.UINT(0)
        if not ver.VerQueryValueW(raw, "\\", ctypes.byref(ptr), ctypes.byref(length)) or length.value < 16:
            return ""
        ms, ls = ctypes.c_uint32.from_address(ptr.value + 8).value, ctypes.c_uint32.from_address(ptr.value + 12).value
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return ""


def displays():
    result = []
    if sys.platform == "win32":
        callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
                                      ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

        @callback
        def visit(monitor, dc, rect, param):
            box = rect.contents
            dpi = wintypes.UINT(96)
            dy = wintypes.UINT(96)
            try:
                hr = ctypes.windll.shcore.GetDpiForMonitor(wintypes.HANDLE(monitor), 0,
                                                          ctypes.byref(dpi), ctypes.byref(dy))
            except (OSError, AttributeError):
                hr = -1
            result.append(dict(width=box.right-box.left, height=box.bottom-box.top,
                               dpi_scale=round(dpi.value / 96, 3) if hr == 0 else None))
            return True

        ctypes.windll.user32.EnumDisplayMonitors(None, None, visit, 0)
    return result


def _dated_path(directory, stem, suffix):
    basename = stem + datetime.now().strftime("%Y%m%d_%H%M%S")
    path = directory / (basename + suffix)
    index = 0
    while path.exists():
        index += 1
        path = directory / f"{basename}_{index:02d}{suffix}"
    return path


class Diagnostics:
    def __init__(self, directory, debug, gui):
        self.directory = log_directory(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.file = RotatingFileHandler(self.directory / RUNTIME, maxBytes=2*1024*1024,
                                        backupCount=3, encoding="utf-8")
        self.file.setFormatter(PrivateFormatter(
            "%(asctime)s.%(msecs)03d [%(threadName)s] %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"))
        self.pending = queue.Queue()
        self.writer = QueueListener(self.pending, self.file)
        self.handler = QueueHandler(self.pending)
        self.writer.start()
        logger.addHandler(self.handler)
        self.cli_debug = debug
        self.verbose = debug
        logger.setLevel(logging.DEBUG if debug else logging.INFO)
        self.gui = gui and os.environ.get("QT_QPA_PLATFORM", "").lower() not in ("offscreen", "minimal")
        self.port = None
        self.features = {}
        self.layers = []
        self.window = (False, None)
        self.bound_hwnd = 0
        self.state_lock = threading.RLock()
        self.export_lock = threading.Lock()
        self.crash_lock = threading.Lock()
        self.attach_crops = False
        self.crops = deque(maxlen=2)
        self.generation = 0
        self.next_crop = self.next_debug = 0.
        self.system_hook, self.thread_hook = sys.excepthook, threading.excepthook
        self.native = (self.directory / "fatal_native.log").open("ab", buffering=0)
        faulthandler.enable(self.native, all_threads=True)
        sys.excepthook, threading.excepthook = self.on_exception, self.on_thread_exception
        self._qt_handler_installed = False
        self._qt_prev_handler = None
        self._qt_msg_handler_ref = None
        self._sigabrt_ucrt = None
        self._sigabrt_prev = None
        self._sigabrt_cb_ref = None
        self._install_native_sigabrt_hook()

    def _install_native_sigabrt_hook(self):
        """Capture native x64 C++ stack frames and third-party DLL names before faulthandler on SIGABRT."""
        if sys.platform != "win32":
            return
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            k32.GetModuleHandleW.restype = wintypes.HMODULE
            ucrt_handle = k32.GetModuleHandleW("ucrtbase.dll")
            if not ucrt_handle:
                return
            ucrt = ctypes.CDLL("ucrtbase", handle=ucrt_handle)
            dbg = ctypes.WinDLL("dbghelp", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)

            k32.RtlCaptureStackBackTrace.argtypes = [
                wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)
            ]
            k32.RtlCaptureStackBackTrace.restype = wintypes.USHORT
            k32.GetModuleHandleExW.argtypes = [wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(wintypes.HMODULE)]
            k32.GetModuleHandleExW.restype = wintypes.BOOL
            k32.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
            k32.GetModuleFileNameW.restype = wintypes.DWORD
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.GetLastError.restype = wintypes.DWORD
            k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateProcess.restype = wintypes.BOOL
            psapi.EnumProcessModules.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
            ]
            psapi.EnumProcessModules.restype = wintypes.BOOL

            class _SymbolInfo(ctypes.Structure):
                _fields_ = [
                    ("SizeOfStruct", wintypes.ULONG), ("TypeIndex", wintypes.ULONG),
                    ("Reserved", ctypes.c_uint64 * 2), ("Index", wintypes.ULONG),
                    ("Size", wintypes.ULONG), ("ModBase", ctypes.c_uint64),
                    ("Flags", wintypes.ULONG), ("Value", ctypes.c_uint64),
                    ("Address", ctypes.c_uint64), ("Register", wintypes.ULONG),
                    ("Scope", wintypes.ULONG), ("Tag", wintypes.ULONG),
                    ("NameLen", wintypes.ULONG), ("MaxNameLen", wintypes.ULONG),
                    ("Name", ctypes.c_char * 256),
                ]

            dbg.SymInitialize.argtypes = [wintypes.HANDLE, ctypes.c_char_p, wintypes.BOOL]
            dbg.SymInitialize.restype = wintypes.BOOL
            dbg.SymFromAddr.argtypes = [
                wintypes.HANDLE, ctypes.c_uint64, ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(_SymbolInfo)
            ]
            dbg.SymFromAddr.restype = wintypes.BOOL

            sig_handler_t = ctypes.CFUNCTYPE(None, ctypes.c_int)
            ucrt.signal.argtypes = [ctypes.c_int, ctypes.c_void_p]
            ucrt.signal.restype = ctypes.c_void_p

            fd = self.native.fileno()
            app_root = str(
                Path(sys.executable).parent if getattr(sys, "frozen", False) else app_meta.resource_root()
            ).lower()
            win_dir = os.environ.get("WINDIR", r"C:\Windows").lower()
            prev_holder = [None]
            reentered = [False]

            @sig_handler_t
            def _on_sigabrt(sig):
                if not reentered[0]:
                    reentered[0] = True
                    try:
                        last_err = k32.GetLastError()
                        proc = k32.GetCurrentProcess()
                        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                        lines = [f"{stamp} === NATIVE SIGABRT BACKTRACE (last_error={last_err}) ==="]
                        try:
                            dbg.SymInitialize(proc, None, True)
                        except Exception:
                            pass
                        frames = (ctypes.c_void_p * 62)()
                        count = k32.RtlCaptureStackBackTrace(0, 62, frames, None)
                        buf = ctypes.create_unicode_buffer(512)
                        sym = _SymbolInfo()
                        sym.SizeOfStruct = 88
                        sym.MaxNameLen = 255
                        disp = ctypes.c_uint64(0)
                        for idx in range(count):
                            addr = frames[idx]
                            if not addr:
                                continue
                            mod = wintypes.HMODULE()
                            mod_name = "<unknown>"
                            rva = addr
                            if k32.GetModuleHandleExW(0x00000004 | 0x00000002, ctypes.c_void_p(addr), ctypes.byref(mod)):
                                if k32.GetModuleFileNameW(mod, buf, 512):
                                    mod_name = os.path.basename(buf.value)
                                rva = addr - mod.value
                            sym_str = ""
                            if dbg.SymFromAddr(proc, ctypes.c_uint64(addr), ctypes.byref(disp), ctypes.byref(sym)):
                                sym_str = f" {sym.Name.decode('ascii', 'replace')}+0x{disp.value:x}"
                            lines.append(f"  #{idx:02d} {mod_name}+0x{rva:x}{sym_str}")

                        mods = (wintypes.HMODULE * 512)()
                        needed = wintypes.DWORD(0)
                        gfx_tokens = ("igd", "nvoglv", "nvwgf2", "amdxn", "aticfx", "d3d9on12", "d3d12core", "d3d9.dll")
                        driver_tokens = ("d3d9on12", "igd", "nvoglv", "nvwgf2", "amdxn", "aticfx")
                        stack_blob = "\n".join(lines).lower()
                        driver_abort = any(tok in stack_blob for tok in driver_tokens)
                        if psapi.EnumProcessModules(proc, mods, ctypes.sizeof(mods), ctypes.byref(needed)):
                            total = min(512, needed.value // ctypes.sizeof(wintypes.HMODULE))
                            ext_mods = []
                            gfx_mods = []
                            for j in range(total):
                                if k32.GetModuleFileNameW(mods[j], buf, 512):
                                    full = buf.value
                                    low = full.lower()
                                    base = os.path.basename(full)
                                    base_low = base.lower()
                                    if not low.startswith(win_dir) and not low.startswith(app_root):
                                        ext_mods.append(base)
                                    if any(tok in base_low for tok in gfx_tokens):
                                        ver_str = _pe_file_version(full)
                                        gfx_mods.append(f"{base} ({ver_str or 'unknown'}) [{full}]")
                            unique_ext = sorted(set(ext_mods))
                            lines.append(f"=== EXTERNAL MODULES ({len(unique_ext)}) ===")
                            lines.append("  " + (", ".join(unique_ext) if unique_ext else "(none)"))
                            if gfx_mods:
                                lines.append(f"=== GRAPHICS DRIVERS ({len(gfx_mods)}) ===")
                                for entry in sorted(set(gfx_mods)):
                                    lines.append(f"  {entry}")
                        if driver_abort:
                            lines.append("Fatal Python error: Aborted (graphics driver abort; terminating process)")
                        payload = redact("\n".join(lines) + "\n").encode("utf-8", errors="replace")
                        os.write(fd, payload)
                        if driver_abort:
                            try:
                                faulthandler.dump_traceback(file=fd, all_threads=True)
                            except Exception:
                                pass
                        try:
                            os.fsync(fd)
                        except OSError:
                            pass
                        if driver_abort:
                            k32.TerminateProcess(proc, 134)
                    except BaseException:
                        pass
                prev = prev_holder[0]
                if prev and prev > 16:
                    sig_handler_t(prev)(sig)

            prev = ucrt.signal(signal.SIGABRT, ctypes.cast(_on_sigabrt, ctypes.c_void_p))
            prev_holder[0] = prev
            self._sigabrt_ucrt = ucrt
            self._sigabrt_prev = prev
            self._sigabrt_cb_ref = _on_sigabrt
        except Exception:
            pass

    def write_native_note(self, text: str):
        """Synchronously append a redacted line to fatal_native.log and fsync it."""
        try:
            if self.native.closed:
                return
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            line = f"{stamp} {redact(str(text)).strip()}\n".encode("utf-8", errors="replace")
            self.native.write(line)
            self.native.flush()
            try:
                os.fsync(self.native.fileno())
            except OSError:
                pass
        except Exception:
            pass

    def _handle_qt_message(self, mode, context, message):
        try:
            from PyQt6.QtCore import QtMsgType
            category = getattr(context, "category", None) if context is not None else None
            prefix = f"[{category}] " if category and category != "default" else ""
            text = redact(f"{prefix}{message or ''}").strip()
            if not text:
                return
            if mode == QtMsgType.QtFatalMsg:
                self.write_native_note(f"[QtFatal] {text}")
                log.critical("Qt 致命错误: %s", text)
            elif mode == QtMsgType.QtCriticalMsg:
                self.write_native_note(f"[QtCritical] {text}")
                log.error("Qt 严重错误: %s", text)
            elif mode == QtMsgType.QtWarningMsg:
                log.warning("Qt 警告: %s", text)
            elif mode in (QtMsgType.QtInfoMsg, QtMsgType.QtDebugMsg) and self.verbose:
                log.debug("Qt 调试: %s", text)
        except BaseException:
            pass

    def install_qt_handler(self):
        """Capture Qt warning/critical/fatal messages before QApplication initializes."""
        if self._qt_handler_installed:
            return True
        try:
            from PyQt6.QtCore import qInstallMessageHandler
        except Exception:
            return False

        def _handler(mode, context, message):
            self._handle_qt_message(mode, context, message)

        self._qt_msg_handler_ref = _handler
        self._qt_prev_handler = qInstallMessageHandler(_handler)
        self._qt_handler_installed = True
        return True

    def summary(self):
        screens = displays()
        with self.state_lock:
            bound, rect = self.window
            return dict(version=app_meta.APP_VERSION, build_tag=app_meta.BUILD_TAG,
                        engine_version=app_meta.ENGINE_VERSION,
                        qt_version=_qt_runtime_version(),
                        run_mode="打包 EXE" if getattr(sys, "frozen", False) else "源码",
                        windows_version=platform.version(),
                        real_windows_build=real_windows_build(),
                        reported_windows_build=reported_windows_build(),
                        compat_layer=os.environ.get("__COMPAT_LAYER", ""),
                        monitor_count=len(screens), monitors=screens,
                        listen_port=self.port, window_bound=bound, client_rect=rect,
                        features=dict(self.features), active_layers=list(self.layers),
                        verbose_effective=self.verbose, attach_crops=self.attach_crops)

    def binding(self, hwnd, rect):
        was_bound, old_rect = self.window
        if self.bound_hwnd == hwnd and old_rect == rect:
            return
        bound = rect is not None
        if was_bound != bound or self.bound_hwnd != hwnd:
            log.info("游戏窗口%s client_rect=%s", "已绑定" if bound else "已丢失", rect)
        elif bound and old_rect[2:] != rect[2:]:
            log.info("客户区分辨率变化 client_rect=%s", rect)
        self.bound_hwnd = hwnd
        self.window = (bound, rect)

    def settings(self, db):
        from .database import FILTER_GROUPS
        with self.state_lock:
            self.features = {k: getattr(db, k) is True for k in OPTIONS}
            self.layers = [g["id"] for g in FILTER_GROUPS if g["id"] in db.active_groups]
            self.verbose = self.cli_debug or db.debug_verbose_log
            logger.setLevel(logging.DEBUG if self.verbose else logging.INFO)
            if self.attach_crops != db.debug_attach_crops:
                self.generation += 1
                self.next_crop = 0.
                self.crops.clear()
                self.attach_crops = db.debug_attach_crops

    def on_exception(self, typ, value, tb):
        if issubclass(typ, (SystemExit, KeyboardInterrupt)):
            return self.system_hook(typ, value, tb)
        try:
            self.record_crash(typ, value, tb)
        except Exception:
            self.system_hook(typ, value, tb)

    def on_thread_exception(self, args):
        if args.exc_type is not SystemExit:
            self.on_exception(args.exc_type, args.exc_value, args.exc_traceback)

    def record_crash(self, typ, value, tb):
        report = redact(json.dumps(self.summary(), ensure_ascii=False) + "\n" +
                        "".join(traceback.format_exception(typ, value, tb)))
        with self.crash_lock:
            path = _dated_path(self.directory, "crash_", ".log")
            path.write_text(report, encoding="utf-8")
        log.critical("未捕获 Python 异常 %s\n%s", path.name, report)
        self.pending.join()
        if self.gui:
            ctypes.windll.user32.MessageBoxW(None, f"发生异常。请将 logs 文件夹中的日志发到{app_meta.QQ_GROUP}。",
                                            app_meta.APP_NAME, 0x10)
        return path

    def sample(self, snap, map_image, minimap_source, *, client_rect=None):
        """The GPU minimap source starts at viewport (0,0), even when it is only a partial readback."""
        now = time.monotonic()
        view = snap.big_map_view
        if self.verbose and now >= self.next_debug:
            self.next_debug = now + 1.
            log.debug("视觉匹配 client_rect=%s mode=%s match_score=%s match_inliers=%s residual_px=%s scale=%s "
                      "gps_confidence=%.3f capture_ms=%.2f track_ms=%.2f", client_rect, snap.mode,
                      view.inliers if view else snap.minimap_confidence,
                      view.inliers if view else None, view.residual_px if view else None,
                      view.scale if view else None, snap.minimap_confidence, snap.capture_ms, snap.track_ms)
        if not self.attach_crops or now < self.next_crop:
            return
        if snap.mode not in ("overworld", "big_map") or snap.big_map_hold_frame:
            return
        self.next_crop = now + 1.
        generation = self.generation
        x, y, w, h = snap.viewport_screen_rect
        if snap.mode == "overworld":
            # Central square inscribed in the circular minimap. All surrounding HUD is excluded.
            l, t, r, b = round(w*82/1920), round(h*60/1080), round(w*209/1920), round(h*187/1080)
            source, limit, kind = minimap_source, 240, "minimap"
            coords = (l, t, r, b)
        elif view is not None:
            # Interior of the verified terrain match, clear of minimap, drawer, chat and UID.
            source, limit, kind = map_image, 480, "bigmap"
            sh, sw = source.shape[:2]
            l, t, r, b = sw*3//10, sh*3//10, sw*6//10, sh*6//10
            coords = (w*3//10, h*3//10, w*6//10, h*6//10)
        else:
            return
        if r > source.shape[1] or b > source.shape[0] or r <= l or b <= t:
            return
        if snap.window_hwnd and not _unobscured(snap.window_hwnd, x, y, coords):
            return
        import cv2
        roi = source[t:b, l:r]
        scale = min(1., limit / max(roi.shape[:2]))
        size = max(1, round(roi.shape[1]*scale)), max(1, round(roi.shape[0]*scale))
        small = cv2.resize(roi, size, interpolation=cv2.INTER_AREA)
        if small.ndim == 3 and small.shape[2] == 4:
            small = cv2.cvtColor(small, cv2.COLOR_BGRA2BGR)
        with self.state_lock:
            if self.attach_crops and generation == self.generation:
                self.crops.append((kind, small))

    def export(self):
        with self.export_lock:
            with self.state_lock:
                generation = self.generation
                samples = tuple(self.crops) if self.attach_crops else None
            summary = self.summary()
            self.pending.join()
            # Snapshot rotated files together. Never hold the writer lock during ZIP compression.
            self.file.acquire()
            try:
                files = {}
                for name in [RUNTIME, *(f"{RUNTIME}.{n}" for n in range(1, 4))]:
                    path = self.directory / name
                    if path.is_file() and not path.is_symlink():
                        files[name] = path.read_bytes()
            finally:
                self.file.release()
            with self.crash_lock:
                crashes = sorted((p for p in self.directory.glob("crash_*.log")
                                  if re.fullmatch(r"crash_\d{8}_\d{6}(?:_\d+)?\.log", p.name)
                                  and p.is_file() and not p.is_symlink()),
                                 key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)[:5]
                for path in crashes:
                    files[path.name] = path.read_bytes()
            native_path = self.directory / "fatal_native.log"
            if native_path.is_file() and native_path.stat().st_size and not native_path.is_symlink():
                files[native_path.name] = native_path.read_bytes()
            with tempfile.NamedTemporaryFile(dir=self.directory, suffix=".tmp", delete=False) as f:
                tmp = Path(f.name)
            try:
                while True:
                    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                        z.writestr("env_summary.json", json.dumps(summary, ensure_ascii=False, indent=2))
                        for name, data in files.items():
                            z.writestr(name, redact(data.decode("utf-8", errors="replace")))
                        if samples is not None:
                            import cv2
                            meta = []
                            for n, (kind, small) in enumerate(samples, 1):
                                try:
                                    ok, jpeg = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 75])
                                except cv2.error as error:
                                    raise OSError("识别小图编码失败") from error
                                if not ok:
                                    raise OSError("识别小图编码失败")
                                name = f"debug_crops/{n}_{kind}.jpg"
                                z.writestr(name, jpeg.tobytes(), zipfile.ZIP_STORED)
                                meta.append(dict(file=name, kind=kind, width=small.shape[1], height=small.shape[0]))
                            z.writestr("crop_meta.json", json.dumps(meta, indent=2))
                    with self.state_lock:
                        # Disabling consent while a ZIP is being built invalidates even the old snapshot.
                        if samples is not None and self.generation != generation:
                            samples = None
                            summary["features"] = dict(self.features)
                            summary["attach_crops"] = self.attach_crops
                            continue
                        while True:
                            dest = _dated_path(self.directory, "星图诊断日志_", ".zip")
                            try:
                                tmp.rename(dest)
                                return dest
                            except FileExistsError:
                                continue
            finally:
                tmp.unlink(missing_ok=True)

    def close(self):
        if self._sigabrt_ucrt is not None:
            try:
                self._sigabrt_ucrt.signal(signal.SIGABRT, self._sigabrt_prev)
            except Exception:
                pass
            self._sigabrt_ucrt = None
            self._sigabrt_prev = None
            self._sigabrt_cb_ref = None
        if self._qt_handler_installed:
            try:
                from PyQt6.QtCore import qInstallMessageHandler
                qInstallMessageHandler(self._qt_prev_handler)
            except Exception:
                pass
            self._qt_handler_installed = False
            self._qt_prev_handler = None
            self._qt_msg_handler_ref = None
        sys.excepthook, threading.excepthook = self.system_hook, self.thread_hook
        faulthandler.disable()
        self.native.close()
        logger.removeHandler(self.handler)
        self.writer.stop()
        self.handler.close()
        self.file.close()


def _unobscured(hwnd, x, y, coords):
    # Check all higher top-level windows, including always-on-top windows. Ignore only
    # our own capture-excluded compositor. Never fetch another window's image.
    import win32gui
    try:
        left, top, right, bottom = coords
        other = win32gui.GetWindow(hwnd, 3)  # GW_HWNDPREV
        while other:
            if win32gui.IsWindowVisible(other) and not win32gui.IsIconic(other):
                a, b, c, d = win32gui.GetWindowRect(other)
                if a < x+right and c > x+left and b < y+bottom and d > y+top:
                    affinity = wintypes.DWORD()
                    if not (ctypes.windll.user32.GetWindowDisplayAffinity(
                            wintypes.HWND(other), ctypes.byref(affinity)) and affinity.value == 0x11):
                        return False
            other = win32gui.GetWindow(other, 3)
        return win32gui.IsWindow(hwnd)
    except OSError:
        return False


def initialize(directory=None, *, debug=False, gui=False):
    global _session
    shutdown()
    _session = Diagnostics(directory, debug, gui)
    return _session


def current():
    return _session


def sync_settings(db, *, verbose_changed=False):
    if _session is not None:
        if verbose_changed:
            _session.cli_debug = False
        _session.settings(db)


def export_diagnostics_zip():
    if _session is None:
        raise RuntimeError("日志服务尚未初始化")
    return _session.export()


def open_log_directory():
    path = _session.directory if _session else log_directory()
    os.startfile(str(path))


def reveal_zip(path):
    shell = Path(os.environ["WINDIR"]) / "explorer.exe"
    subprocess.Popen(f'"{shell}" /select,"{Path(path).resolve()}"')


def shutdown():
    global _session
    if _session is not None:
        _session.close()
        _session = None


atexit.register(shutdown)

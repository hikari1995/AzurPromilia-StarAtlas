"""Pure Win32 system tray icon & native popup menu (zero QWidget / zero d3d9.dll)."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
from pathlib import Path
import threading
from typing import Callable

log = logging.getLogger(__name__)

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_CONTEXTMENU = 0x007B
WM_TIMER = 0x0113
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
TIMER_RETRY_REGISTER = 1
SM_CXSMICON = 49
SM_CYSMICON = 50

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

CMD_OPEN_WEB = 1001
CMD_OPEN_WORKSHOP = 1002
CMD_EXPORT_LOGS = 1003
CMD_OPEN_LOGS = 1004
CMD_RESTORE_DESKTOP = 1005
CMD_QUIT = 1006
CMD_OPEN_UPDATE = 1007

WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t
)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


def _setup_win32_apis():
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    s32 = ctypes.WinDLL("shell32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    k32.GetModuleHandleW.restype = wintypes.HMODULE

    u32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    u32.RegisterClassExW.restype = wintypes.ATOM
    u32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    u32.UnregisterClassW.restype = wintypes.BOOL
    u32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    u32.CreateWindowExW.restype = wintypes.HWND
    u32.DestroyWindow.argtypes = [wintypes.HWND]
    u32.DestroyWindow.restype = wintypes.BOOL
    u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    u32.DefWindowProcW.restype = ctypes.c_ssize_t
    u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    u32.GetMessageW.restype = wintypes.BOOL
    u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u32.TranslateMessage.restype = wintypes.BOOL
    u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u32.DispatchMessageW.restype = ctypes.c_ssize_t
    u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    u32.PostMessageW.restype = wintypes.BOOL
    u32.PostQuitMessage.argtypes = [ctypes.c_int]
    u32.PostQuitMessage.restype = None
    u32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    u32.RegisterWindowMessageW.restype = wintypes.UINT
    u32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    u32.LoadImageW.restype = wintypes.HANDLE
    u32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    u32.LoadIconW.restype = wintypes.HICON
    u32.DestroyIcon.argtypes = [wintypes.HICON]
    u32.DestroyIcon.restype = wintypes.BOOL
    u32.CreatePopupMenu.argtypes = []
    u32.CreatePopupMenu.restype = wintypes.HMENU
    u32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    u32.AppendMenuW.restype = wintypes.BOOL
    u32.DestroyMenu.argtypes = [wintypes.HMENU]
    u32.DestroyMenu.restype = wintypes.BOOL
    u32.SetForegroundWindow.argtypes = [wintypes.HWND]
    u32.SetForegroundWindow.restype = wintypes.BOOL
    u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    u32.GetCursorPos.restype = wintypes.BOOL
    u32.TrackPopupMenuEx.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p
    ]
    u32.TrackPopupMenuEx.restype = wintypes.UINT
    u32.GetSystemMetrics.argtypes = [ctypes.c_int]
    u32.GetSystemMetrics.restype = ctypes.c_int
    u32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    u32.SetTimer.restype = ctypes.c_size_t
    u32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    u32.KillTimer.restype = wintypes.BOOL
    s32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    s32.Shell_NotifyIconW.restype = wintypes.BOOL
    return u32, s32, k32


class Win32TrayIcon:
    """Native Win32 notification-area icon and context menu running on its own message thread."""

    def __init__(
        self,
        *,
        tooltip: str,
        icon_path: Path | None,
        on_open_web: Callable[[], None],
        on_open_workshop: Callable[[], None],
        on_export_logs: Callable[[], None],
        on_open_logs: Callable[[], None],
        on_restore_desktop: Callable[[], None],
        on_quit: Callable[[], None],
        get_update_label: Callable[[], str] | None = None,
        on_open_update: Callable[[], None] | None = None,
    ):
        self.tooltip = str(tooltip or "")[:127]
        self.icon_path = Path(icon_path) if icon_path else None
        self._get_update_label = get_update_label
        self._callbacks: dict[int, Callable[[], None]] = {
            CMD_OPEN_WEB: on_open_web,
            CMD_OPEN_WORKSHOP: on_open_workshop,
            CMD_EXPORT_LOGS: on_export_logs,
            CMD_OPEN_LOGS: on_open_logs,
            CMD_RESTORE_DESKTOP: on_restore_desktop,
            CMD_QUIT: on_quit,
        }
        if on_open_update is not None:
            self._callbacks[CMD_OPEN_UPDATE] = on_open_update
        self._hwnd: int = 0
        self._ready = threading.Event()
        self._started = False
        self.icon_registered = False
        self._thread: threading.Thread | None = None
        self._u32 = None

    def start(self, timeout: float = 3.0) -> bool:
        if self._thread is not None:
            return self._started
        self._thread = threading.Thread(target=self._run, name="APWin32TrayThread", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self._started

    def stop(self) -> None:
        hwnd = self._hwnd
        u32 = self._u32
        if hwnd and u32 is not None:
            try:
                u32.PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _dispatch_command(self, cmd: int, *, background_allowed: bool = False) -> None:
        cb = self._callbacks.get(int(cmd))
        if cb is None:
            return
        if background_allowed and int(cmd) in (CMD_EXPORT_LOGS, CMD_RESTORE_DESKTOP):
            def _worker():
                try:
                    cb()
                except Exception as exc:
                    log.warning("原生托盘后台操作执行失败 (cmd=%s): %s", cmd, exc)
            threading.Thread(target=_worker, name=f"APTrayCmd_{cmd}", daemon=True).start()
            return
        try:
            cb()
        except Exception as exc:
            log.warning("原生托盘菜单操作执行失败 (cmd=%s): %s", cmd, exc)

    def _run(self) -> None:
        u32, s32, k32 = _setup_win32_apis()
        self._u32 = u32
        hinst = k32.GetModuleHandleW(None)
        class_name = f"APStarAtlasWin32Tray_{id(self):x}"
        taskbar_created = u32.RegisterWindowMessageW("TaskbarCreated")

        hicon = None
        owns_icon = False
        icon_w = max(16, int(u32.GetSystemMetrics(SM_CXSMICON) or 16))
        icon_h = max(16, int(u32.GetSystemMetrics(SM_CYSMICON) or 16))
        if self.icon_path and self.icon_path.is_file():
            hicon = u32.LoadImageW(
                None, str(self.icon_path), IMAGE_ICON, icon_w, icon_h, LR_LOADFROMFILE
            )
            if hicon:
                owns_icon = True
        if not hicon:
            hicon = u32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

        nid_holder: list[NOTIFYICONDATAW | None] = [None]
        menu_open = [False]
        retry_left = [10]

        def _add_icon(hwnd: int) -> bool:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = WM_TRAYICON
            nid.hIcon = hicon
            nid.szTip = self.tooltip
            nid_holder[0] = nid
            return bool(s32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

        def _remove_icon() -> None:
            nid = nid_holder[0]
            if nid is not None:
                try:
                    s32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                except Exception:
                    pass
                nid_holder[0] = None

        def _build_popup_menu():
            hmenu = u32.CreatePopupMenu()
            if not hmenu:
                return None
            if self._get_update_label is not None:
                try:
                    upd_text = self._get_update_label()
                except Exception:
                    upd_text = ""
                if upd_text:
                    u32.AppendMenuW(hmenu, MF_STRING, CMD_OPEN_UPDATE, upd_text)
                    u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            u32.AppendMenuW(hmenu, MF_STRING, CMD_OPEN_WEB, "打开独立星图（控制台）")
            u32.AppendMenuW(hmenu, MF_STRING, CMD_OPEN_WORKSHOP, "路线创意工坊")
            u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            u32.AppendMenuW(hmenu, MF_STRING, CMD_EXPORT_LOGS, "导出诊断日志")
            u32.AppendMenuW(hmenu, MF_STRING, CMD_OPEN_LOGS, "打开日志目录")
            u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            u32.AppendMenuW(hmenu, MF_STRING, CMD_RESTORE_DESKTOP, "恢复默认桌面主控台")
            u32.AppendMenuW(hmenu, MF_STRING, CMD_QUIT, "退出领航台")
            return hmenu

        def _show_popup_menu(hwnd: int) -> None:
            if menu_open[0]:
                return
            menu_open[0] = True
            hmenu = _build_popup_menu()
            if not hmenu:
                menu_open[0] = False
                return
            try:
                u32.SetForegroundWindow(hwnd)
                pt = wintypes.POINT()
                u32.GetCursorPos(ctypes.byref(pt))
                cmd = u32.TrackPopupMenuEx(
                    hmenu, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                    pt.x, pt.y, hwnd, None,
                )
                u32.PostMessageW(hwnd, WM_NULL, 0, 0)
            finally:
                u32.DestroyMenu(hmenu)
                menu_open[0] = False
            if cmd:
                self._dispatch_command(int(cmd), background_allowed=True)

        @WNDPROC
        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_TRAYICON:
                event = lparam & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self._dispatch_command(CMD_OPEN_WEB, background_allowed=True)
                    return 0
                if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    _show_popup_menu(hwnd)
                    return 0
            elif msg == WM_TIMER and wparam == TIMER_RETRY_REGISTER:
                if self.icon_registered or retry_left[0] <= 0:
                    u32.KillTimer(hwnd, TIMER_RETRY_REGISTER)
                else:
                    retry_left[0] -= 1
                    if _add_icon(hwnd):
                        self.icon_registered = True
                        u32.KillTimer(hwnd, TIMER_RETRY_REGISTER)
                        log.info("原生托盘图标后台重试注册成功")
                return 0
            elif taskbar_created and msg == taskbar_created:
                self.icon_registered = _add_icon(hwnd)
                if not self.icon_registered:
                    retry_left[0] = 10
                    u32.SetTimer(hwnd, TIMER_RETRY_REGISTER, 3000, None)
                return 0
            elif msg == WM_CLOSE:
                u32.KillTimer(hwnd, TIMER_RETRY_REGISTER)
                _remove_icon()
                u32.DestroyWindow(hwnd)
                return 0
            elif msg == WM_DESTROY:
                _remove_icon()
                u32.PostQuitMessage(0)
                return 0
            return u32.DefWindowProcW(hwnd, msg, wparam, lparam)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = _wndproc
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        atom = u32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            self._ready.set()
            return
        hwnd = u32.CreateWindowExW(
            0, class_name, self.tooltip, 0, 0, 0, 0, 0, None, None, hinst, None
        )
        if not hwnd:
            u32.UnregisterClassW(class_name, hinst)
            self._ready.set()
            return
        self._hwnd = int(hwnd)
        self.icon_registered = _add_icon(hwnd)
        if not self.icon_registered:
            u32.SetTimer(hwnd, TIMER_RETRY_REGISTER, 3000, None)
        self._started = True
        self._ready.set()
        try:
            msg = wintypes.MSG()
            while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            _remove_icon()
            self._hwnd = 0
            if owns_icon and hicon:
                try:
                    u32.DestroyIcon(hicon)
                except Exception:
                    pass
            try:
                u32.UnregisterClassW(class_name, hinst)
            except Exception:
                pass

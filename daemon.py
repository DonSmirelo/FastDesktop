"""Interactive Windows desktop service. Only accepts local clients."""
from __future__ import annotations

import atexit
import base64
import collections
import copy
import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import http.client
import http.server
import io
import json
import math
import mmap
import os
import pathlib
import queue
import re
import secrets
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
from desktop_guidance import guide_language, operator_label
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import system_ops  # noqa: E402
import uia_engine  # noqa: E402
import screen_text  # noqa: E402
import recipes as recipes_mod  # noqa: E402
import guide_overlay as guide_mod  # noqa: E402

import win32api
import win32clipboard
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image, ImageDraw, ImageFont, ImageGrab

# Best-effort Per-Monitor DPI v2 awareness with exact runtime verification
DPI_AWARENESS_OK = False
DPI_AWARENESS_MODE = "unknown"
try:
    _u32_dpi = ctypes.windll.user32
    _u32_dpi.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
    _u32_dpi.SetProcessDpiAwarenessContext.restype = wt.BOOL
    _u32_dpi.GetThreadDpiAwarenessContext.argtypes = ()
    _u32_dpi.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    _u32_dpi.GetAwarenessFromDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
    _u32_dpi.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
    _u32_dpi.AreDpiAwarenessContextsEqual.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    _u32_dpi.AreDpiAwarenessContextsEqual.restype = wt.BOOL
    # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
    # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE    = (DPI_AWARENESS_CONTEXT)-3
    _ctx_pmv2 = ctypes.c_void_p(-4)
    _ctx_pmv1 = ctypes.c_void_p(-3)
    _u32_dpi.SetProcessDpiAwarenessContext(_ctx_pmv2)
    _cur_ctx = _u32_dpi.GetThreadDpiAwarenessContext()
    _cur_aw = int(_u32_dpi.GetAwarenessFromDpiAwarenessContext(_cur_ctx))
    if _u32_dpi.AreDpiAwarenessContextsEqual(_cur_ctx, _ctx_pmv2):
        DPI_AWARENESS_OK = True
        DPI_AWARENESS_MODE = "per_monitor_v2"
    elif _u32_dpi.AreDpiAwarenessContextsEqual(_cur_ctx, _ctx_pmv1) or _cur_aw == 2:
        DPI_AWARENESS_OK = True
        DPI_AWARENESS_MODE = "per_monitor_v1"
    else:
        DPI_AWARENESS_OK = False
        DPI_AWARENESS_MODE = {0: "unaware", 1: "system"}.get(_cur_aw, f"mode_{_cur_aw}")
except Exception:
    try:
        hr = ctypes.windll.shcore.SetProcessDpiAwareness(2)
        DPI_AWARENESS_OK = (hr == 0)
        DPI_AWARENESS_MODE = "per_monitor_v1" if DPI_AWARENESS_OK else "fallback_failed"
    except Exception:
        try:
            _sys_ok = bool(ctypes.windll.user32.SetProcessDPIAware())
            DPI_AWARENESS_OK = False  # system-only DPI awareness is NOT per-monitor
            DPI_AWARENESS_MODE = "system" if _sys_ok else "unaware"
        except Exception:
            DPI_AWARENESS_OK = False
            DPI_AWARENESS_MODE = "unaware"

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

from runtime_paths import HTTP_PORT, STATE_DIR, TOKEN_PATH, VERSION, current_session_id
_SESSION_ID = current_session_id()
_REQUEST_OPERATOR = threading.local()
HUD_HEIGHT = 76
MAX_BODY_BYTES = 262_144
MAX_BATCH_ACTIONS = 64

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_MOUSEACTIVATE = 0x0021
WM_NCHITTEST = 0x0084
WM_NCACTIVATE = 0x0086
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_TIMER = 0x0113
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_MOUSEHWHEEL = 0x020E
WM_APP_SET_MOUSE_SHIELD = 0x8001
GW_HWNDPREV = 3

MA_NOACTIVATE = 3
HTTRANSPARENT = -1

OVERLAY_STYLE = win32con.WS_POPUP | win32con.WS_DISABLED
OVERLAY_EX_STYLE = (
    win32con.WS_EX_LAYERED
    | win32con.WS_EX_TRANSPARENT
    | win32con.WS_EX_TOPMOST
    | win32con.WS_EX_TOOLWINDOW
    | win32con.WS_EX_NOACTIVATE
)
OVERLAY_SHOW_CMD = win32con.SW_SHOWNOACTIVATE
OVERLAY_SWP_FLAGS = win32con.SWP_NOACTIVATE | win32con.SWP_NOOWNERZORDER | win32con.SWP_NOSENDCHANGING

POST_CLICK_SETTLE_SEC = 0.018
POST_CLICK_RESTORE_DELAY_SEC = 0.20
POST_DRAG_RESTORE_DELAY_SEC = 0.08
MAX_RESTORE_CURSOR_DELAY_SEC = 2.0

LLKHF_INJECTED = 0x00000010
LLMHF_INJECTED = 0x00000001
LLMHF_LOWER_IL_INJECTED = 0x00000002
VK_ESCAPE = 0x1B

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
PW_RENDERFULLCONTENT = 0x00000002
ALLOWED_HOSTS = {f"127.0.0.1:{HTTP_PORT}", f"localhost:{HTTP_PORT}"}


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("union", _INPUT_UNION)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte),
    ]


# Complete Win64 ctypes prototypes (prevents 64-bit handle truncation)
user32.SendInput.argtypes = (wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wt.UINT
user32.CallNextHookEx.argtypes = (wt.HANDLE, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.CallNextHookEx.restype = wt.LPARAM
user32.SetWindowsHookExW.argtypes = (ctypes.c_int, ctypes.c_void_p, wt.HINSTANCE, wt.DWORD)
user32.SetWindowsHookExW.restype = wt.HANDLE
user32.UnhookWindowsHookEx.argtypes = (wt.HANDLE,)
user32.UnhookWindowsHookEx.restype = wt.BOOL
user32.PostThreadMessageW.argtypes = (wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM)
user32.PostThreadMessageW.restype = wt.BOOL
user32.GetClipboardSequenceNumber.argtypes = ()
user32.GetClipboardSequenceNumber.restype = wt.DWORD
user32.GetClipboardOwner.argtypes = ()
user32.GetClipboardOwner.restype = wt.HWND
user32.MonitorFromWindow.argtypes = (wt.HWND, wt.DWORD)
user32.MonitorFromWindow.restype = wt.HMONITOR
user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
user32.GetAsyncKeyState.restype = ctypes.c_short
try:
    _shcore_dpi = ctypes.windll.shcore
    _shcore_dpi.GetDpiForMonitor.argtypes = (wt.HMONITOR, ctypes.c_int, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT))
    _shcore_dpi.GetDpiForMonitor.restype = ctypes.c_long
except Exception:
    _shcore_dpi = None
user32.GetDC.argtypes = (wt.HWND,)
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = (wt.HWND, wt.HDC)
user32.ReleaseDC.restype = ctypes.c_int
user32.GetCursorPos.argtypes = (ctypes.POINTER(wt.POINT),)
user32.GetCursorPos.restype = wt.BOOL
user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
user32.SetCursorPos.restype = wt.BOOL
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
user32.GetSystemMetrics.restype = ctypes.c_int
user32.MapVirtualKeyW.argtypes = (wt.UINT, wt.UINT)
user32.MapVirtualKeyW.restype = wt.UINT
user32.AttachThreadInput.argtypes = (wt.DWORD, wt.DWORD, wt.BOOL)
user32.AttachThreadInput.restype = wt.BOOL
user32.UpdateLayeredWindow.argtypes = (
    wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE),
    wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD,
)
user32.UpdateLayeredWindow.restype = wt.BOOL
user32.PrintWindow.argtypes = (wt.HWND, wt.HDC, wt.UINT)
user32.PrintWindow.restype = wt.BOOL
user32.SetTimer.argtypes = (wt.HWND, ULONG_PTR, wt.UINT, ctypes.c_void_p)
user32.SetTimer.restype = ULONG_PTR
user32.KillTimer.argtypes = (wt.HWND, ULONG_PTR)
user32.KillTimer.restype = wt.BOOL
user32.RegisterHotKey.argtypes = (wt.HWND, ctypes.c_int, wt.UINT, wt.UINT)
user32.RegisterHotKey.restype = wt.BOOL
user32.UnregisterHotKey.argtypes = (wt.HWND, ctypes.c_int)
user32.UnregisterHotKey.restype = wt.BOOL
user32.GetMessageW.argtypes = (ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
user32.GetMessageW.restype = wt.BOOL
user32.GetWindowDC.argtypes = (wt.HWND,)
user32.GetWindowDC.restype = wt.HDC
user32.WindowFromPoint.argtypes = (wt.POINT,)
user32.WindowFromPoint.restype = wt.HWND
user32.GetAncestor.argtypes = (wt.HWND, wt.UINT)
user32.GetAncestor.restype = wt.HWND
user32.GetWindow.argtypes = (wt.HWND, wt.UINT)
user32.GetWindow.restype = wt.HWND
user32.IsHungAppWindow.argtypes = (wt.HWND,)
user32.IsHungAppWindow.restype = wt.BOOL
user32.SendMessageTimeoutW.argtypes = (
    wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT, ctypes.POINTER(ULONG_PTR),
)
user32.SendMessageTimeoutW.restype = wt.LPARAM
user32.GetWindowTextLengthW.argtypes = (wt.HWND,)
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = (wt.HWND, wt.LPWSTR, ctypes.c_int)
user32.GetWindowTextW.restype = ctypes.c_int

GA_ROOT = 2
GW_OWNER = 4
WM_NULL = 0x0000
SMTO_BLOCK = 0x0001
SMTO_ABORTIFHUNG = 0x0002
_PRINTWINDOW_SEM = threading.Semaphore(2)
_INSPECT_SEM = threading.BoundedSemaphore(4)
_MAX_HTTP_WORKERS = 32
_MAX_SCREENSHOT_PIXELS = 40_000_000

kernel32.GetCurrentThreadId.argtypes = ()
kernel32.GetCurrentThreadId.restype = wt.DWORD
kernel32.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = (wt.HANDLE,)
kernel32.CloseHandle.restype = wt.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = (wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD))
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wt.BOOL, wt.LPCWSTR)
kernel32.CreateMutexW.restype = wt.HANDLE
kernel32.WaitForSingleObject.argtypes = (wt.HANDLE, wt.DWORD)
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.ReleaseMutex.argtypes = (wt.HANDLE,)
kernel32.ReleaseMutex.restype = wt.BOOL

STARTUP_MUTEX_NAME = "Local\\FastDesktopPublicDaemonStartupMutex"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\FastDesktopPublicDaemonSingleInstance"
_SINGLE_INSTANCE_HANDLE: Any = None
_SYSTEM_JOBS_LOCK = threading.Lock()
_SYSTEM_JOBS: dict[str, dict[str, Any]] = {}
_SYSTEM_IDEMPOTENCY: dict[str, str] = {}
_MAX_SYSTEM_JOBS = 32

gdi32.CreateDIBSection.argtypes = (
    wt.HDC, ctypes.POINTER(BITMAPINFOHEADER), wt.UINT,
    ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD,
)
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.CreateCompatibleDC.argtypes = (wt.HDC,)
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.SelectObject.argtypes = (wt.HDC, wt.HGDIOBJ)
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = (wt.HGDIOBJ,)
gdi32.DeleteObject.restype = wt.BOOL
gdi32.DeleteDC.argtypes = (wt.HDC,)
gdi32.DeleteDC.restype = wt.BOOL
gdi32.BitBlt.argtypes = (
    wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD,
)
gdi32.BitBlt.restype = wt.BOOL
gdi32.GdiFlush.argtypes = ()
gdi32.GdiFlush.restype = wt.BOOL
user32.PeekMessageW.argtypes = (ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
user32.PeekMessageW.restype = wt.BOOL

SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DWMWA_CLOAKED = 14
try:
    dwmapi = ctypes.windll.dwmapi
    dwmapi.DwmGetWindowAttribute.argtypes = (wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD)
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
except Exception:
    dwmapi = None


def _is_window_cloaked(hwnd: int) -> bool:
    if dwmapi is None:
        return False
    try:
        cloaked = wt.DWORD(0)
        hr = int(dwmapi.DwmGetWindowAttribute(int(hwnd), DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)))
        return hr == 0 and bool(cloaked.value)
    except Exception:
        return False


_SCREEN_DIB_LOCK = threading.Lock()
_SCREEN_DIB_CACHE: dict[str, Any] = {"w": 0, "h": 0, "hdc_mem": 0, "hbmp": 0, "old_obj": 0, "bits": 0}


def _release_screen_dib_locked() -> None:
    c = _SCREEN_DIB_CACHE
    if c["old_obj"] and c["hdc_mem"]:
        try:
            gdi32.SelectObject(c["hdc_mem"], c["old_obj"])
        except Exception:
            pass
    if c["hbmp"]:
        try:
            gdi32.DeleteObject(c["hbmp"])
        except Exception:
            pass
    if c["hdc_mem"]:
        try:
            gdi32.DeleteDC(c["hdc_mem"])
        except Exception:
            pass
    c["w"] = 0
    c["h"] = 0
    c["hdc_mem"] = 0
    c["hbmp"] = 0
    c["old_obj"] = 0
    c["bits"] = 0


def _cleanup_screen_dib() -> None:
    with _SCREEN_DIB_LOCK:
        _release_screen_dib_locked()


atexit.register(_cleanup_screen_dib)


def _grab_screen_roi(rect: tuple[int, int, int, int]) -> Image.Image:
    """Fast Win32 GDI BitBlt capture strictly for `rect=(l,t,r,b)` with cached DIBSection and zero-copy PIL decode."""
    l, t, r, b = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
    w, h = max(1, r - l), max(1, b - t)
    with _SCREEN_DIB_LOCK:
        hdc_scr = user32.GetDC(0)
        if not hdc_scr:
            return ImageGrab.grab(bbox=(l, t, r, b), all_screens=True).convert("RGB")
        try:
            c = _SCREEN_DIB_CACHE
            if c["w"] != w or c["h"] != h or not c["hdc_mem"] or not c["hbmp"] or not c["bits"]:
                _release_screen_dib_locked()
                hdc_mem = gdi32.CreateCompatibleDC(hdc_scr)
                if not hdc_mem:
                    return ImageGrab.grab(bbox=(l, t, r, b), all_screens=True).convert("RGB")
                bmi = BITMAPINFOHEADER()
                bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                bmi.biWidth = w
                bmi.biHeight = -h  # top-down DIB
                bmi.biPlanes = 1
                bmi.biBitCount = 32
                bmi.biCompression = 0  # BI_RGB
                bits = ctypes.c_void_p()
                hbmp = gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
                if not hbmp or not bits.value:
                    gdi32.DeleteDC(hdc_mem)
                    return ImageGrab.grab(bbox=(l, t, r, b), all_screens=True).convert("RGB")
                old_obj = gdi32.SelectObject(hdc_mem, hbmp)
                c["w"] = w
                c["h"] = h
                c["hdc_mem"] = hdc_mem
                c["hbmp"] = hbmp
                c["old_obj"] = old_obj
                c["bits"] = int(bits.value)
            ok = bool(gdi32.BitBlt(c["hdc_mem"], 0, 0, w, h, hdc_scr, l, t, SRCCOPY))
            if not ok:
                _release_screen_dib_locked()
                return ImageGrab.grab(bbox=(l, t, r, b), all_screens=True).convert("RGB")
            gdi32.GdiFlush()
            raw_view = (ctypes.c_ubyte * (w * h * 4)).from_address(c["bits"])
            return Image.frombytes("RGB", (w, h), memoryview(raw_view), "raw", "BGRX", 0, 1)
        finally:
            user32.ReleaseDC(0, hdc_scr)


def _read_existing_token() -> str:
    try:
        if TOKEN_PATH.exists():
            tok = TOKEN_PATH.read_text(encoding="utf-8").strip()
            if len(tok) >= 24:
                return tok
    except Exception:
        pass
    return ""


def _load_or_create_token_atomic() -> str:
    """Must be called under STARTUP_MUTEX_NAME so concurrent first starts never diverge."""
    existing = _read_existing_token()
    if existing:
        return existing
    tok = secrets.token_hex(24)
    fd, tmp_name = tempfile.mkstemp(prefix=".fast-desktop-token.", dir=str(TOKEN_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(tok)
        try:
            os.chmod(tmp_name, 0o600)
        except Exception:
            pass
        os.replace(tmp_name, TOKEN_PATH)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise
    return tok


def _compute_health_hmac(token: str, challenge: str) -> str:
    msg = f"fast-desktop:{VERSION}:{_SESSION_ID}:{challenge}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
        raise ValueError(f"Invalid boolean string {val!r}")
    raise ValueError(f"Invalid boolean value {val!r}")


# Read-only at import time; creation happens strictly under STARTUP_MUTEX_NAME in main()
API_TOKEN = _read_existing_token()


def _protected_title_terms() -> tuple[str, ...]:
    raw = os.environ.get("FASTDESKTOP_PROTECTED_TITLES", "")
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


def _is_forbidden_tracker(text: str) -> bool:
    terms = _protected_title_terms()
    if not terms or not text:
        return False
    low = text.lower()
    return any(t in low for t in terms)


def _get_monitor_dpi(hmon: Any) -> int:
    if _shcore_dpi is None:
        return 96
    try:
        dx, dy = wt.UINT(96), wt.UINT(96)
        hr = int(_shcore_dpi.GetDpiForMonitor(wt.HMONITOR(int(hmon)), 0, ctypes.byref(dx), ctypes.byref(dy)))
        if hr == 0 and 48 <= int(dx.value) <= 480:
            return int(dx.value)
    except Exception:
        pass
    return 96


def _list_monitors(include_hmon: bool = False) -> list[dict[str, Any]]:
    mons = []
    for idx, (hmon, _hdc, rect) in enumerate(win32api.EnumDisplayMonitors()):
        info = win32api.GetMonitorInfo(hmon)
        l, t, r, b = rect
        dpi = _get_monitor_dpi(hmon)
        entry: dict[str, Any] = {
            "index": idx,
            "device": info.get("Device", ""),
            "primary": bool(info.get("Flags", 0) & 1),
            "dpi": dpi,
            "scale": round(dpi / 96.0, 3),
            "bounds": {"left": l, "top": t, "right": r, "bottom": b, "width": r - l, "height": b - t},
        }
        if include_hmon:
            entry["_hmon"] = int(hmon)
        mons.append(entry)
    return mons


def _monitor_index_for_hwnd(hwnd: int, mons_with_hmon: list[dict[str, Any]]) -> int | None:
    if not hwnd or not mons_with_hmon:
        return None
    try:
        hm = int(user32.MonitorFromWindow(int(hwnd), 2) or 0)  # MONITOR_DEFAULTTONEAREST
        if hm:
            for m in mons_with_hmon:
                if m.get("_hmon") == hm:
                    return int(m["index"])
    except Exception:
        pass
    return None


def _monitor_bounds(display: int | None = None) -> tuple[int, int, int, int]:
    mons = _list_monitors()
    if not mons:
        raise ValueError("No display monitors detected")
    if display is None:
        mon = next((m for m in mons if m["primary"]), mons[0])
    else:
        i = int(display)
        if not (0 <= i < len(mons)):
            raise ValueError(f"Invalid display index {i}; available monitors: 0..{len(mons) - 1}")
        mon = mons[i]
    bd = mon["bounds"]
    return bd["left"], bd["top"], bd["right"], bd["bottom"]


def _rgba_to_premultiplied_bgra(rgba: Image.Image) -> bytes:
    pre = rgba.convert("RGBa")
    r, g, b, a = pre.split()
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


def _blit_bgra(hwnd: int, x: int, y: int, w: int, h: int, bgra: bytes, sca: int = 255) -> None:
    hdc_screen = user32.GetDC(0)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = 0
    old = 0
    try:
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        bits = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(hdc_screen, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            return
        ctypes.memmove(bits, bgra, len(bgra))
        old = gdi32.SelectObject(hdc_mem, hbmp)
        pt_dst = wt.POINT(int(x), int(y))
        sz = wt.SIZE(w, h)
        pt_src = wt.POINT(0, 0)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, max(0, min(255, int(sca))), AC_SRC_ALPHA)
        user32.UpdateLayeredWindow(
            hwnd, hdc_screen, ctypes.byref(pt_dst), ctypes.byref(sz),
            hdc_mem, ctypes.byref(pt_src), 0, ctypes.byref(blend), ULW_ALPHA,
        )
    finally:
        if old:
            gdi32.SelectObject(hdc_mem, old)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        if hdc_screen:
            user32.ReleaseDC(0, hdc_screen)


def _blit_layered(hwnd: int, x: int, y: int, rgba: Image.Image, sca: int = 255) -> None:
    w, h = rgba.size
    _blit_bgra(hwnd, x, y, w, h, _rgba_to_premultiplied_bgra(rgba), sca)


def _overlay_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    """Non-activating, click-through WndProc so HUD/glow/phantom overlays never steal focus from Slate/DX windows."""
    if msg == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    if msg == WM_NCHITTEST:
        return HTTRANSPARENT
    if msg in (WM_ACTIVATE, WM_NCACTIVATE, WM_SETFOCUS):
        return 0
    return int(win32gui.DefWindowProc(hwnd, msg, wparam, lparam))


WDA_EXCLUDEFROMCAPTURE = 0x00000011


def _exclude_hwnd_from_capture(hwnd: int) -> None:
    if not hwnd:
        return
    try:
        user32.SetWindowDisplayAffinity.argtypes = (wt.HWND, wt.DWORD)
        user32.SetWindowDisplayAffinity.restype = wt.BOOL
        user32.SetWindowDisplayAffinity(int(hwnd), WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        pass


def _show_overlay_window(
    hwnd: int,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    shown: bool,
    moved_or_resized: bool = False,
    exclude_from_capture: bool = True,
) -> None:
    """Position and reveal an overlay strictly without activation or redundant Z-order churn."""
    if not shown:
        win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, int(x), int(y), int(w), int(h), OVERLAY_SWP_FLAGS)
        win32gui.ShowWindow(hwnd, OVERLAY_SHOW_CMD)
        if exclude_from_capture:
            _exclude_hwnd_from_capture(hwnd)
    elif moved_or_resized:
        win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, int(x), int(y), int(w), int(h), OVERLAY_SWP_FLAGS)


def _get_window_text(hwnd: int) -> str:
    """Read window title as full UTF-16 Unicode via GetWindowTextW (safe for Cyrillic & arbitrary Unicode)."""
    h = int(hwnd or 0)
    if not h:
        return ""
    try:
        n = int(user32.GetWindowTextLengthW(h))
        if n > 0:
            buf_len = max(n + 2, 256)
            buf = ctypes.create_unicode_buffer(buf_len)
            copied = int(user32.GetWindowTextW(h, buf, buf_len))
            if copied > 0:
                return buf.value
    except Exception:
        pass
    try:
        return str(getattr(win32gui, "GetWindowText")(h) or "")
    except Exception:
        return ""


# ==============================================================================
# Single-Executor Control Lock + Dedicated Hook Thread + Overlay UI Thread
# ==============================================================================
def _hud_fonts():
    main = guide_mod._load_font("bold", 14)
    sub = guide_mod._load_font("regular", 12)
    try:
        timer = ImageFont.truetype(str(pathlib.Path(os.environ["WINDIR"]) / "Fonts" / "consolab.ttf"), 14)
    except OSError:
        timer = main
    return main, sub, timer


def _hud_text(ru: str, en: str) -> str:
    return en if guide_language() == "en" else ru


class OverlayEngine:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.control_lock = threading.Lock()
        self.control_owner: str | None = None
        self.lease_id: str | None = None
        self.lease_owner: str | None = None
        self._capture_suppress: int = 0
        self._suppress_gen: int = 0
        self._overlay_hwnds: tuple[int, int, int] = (0, 0, 0)
        self.lease_expires_at: float = 0.0
        self.hooks_ok: bool = True
        self.hooks_active: bool = False
        self._hook_tid: int = 0
        self._hook_thread: threading.Thread | None = None
        self._hook_ready = threading.Event()
        self._hook_lock = threading.Lock()
        self._hook_gen: int = 0
        self._hook_stop_ev: threading.Event | None = None

        # HUD state
        self.phase: str = "idle"
        self.text: str = ""
        self.focus_goal: str = ""
        self.hud_operator = operator_label(None)
        self.control_operator = self.hud_operator
        self.step_started: float = time.monotonic()
        self.prev_step: str = ""
        self.hud_hide_at: float = 0.0
        self.hud_muted_until: float = 0.0
        self.hud_display: int | None = None

        # Glow + Shield state
        self.glow_active: bool = False
        self.glow_hold_until: float = 0.0
        self.glow_bounds: tuple[int, int, int, int] = _monitor_bounds(None)
        self.shield_active: bool = False
        self.blocked_user_events: int = 0
        self.abort_event = threading.Event()
        self.abort_reason: str | None = None

        # v7.0: Persistent Esc pause latch + inter-batch Esc watcher + anti-stick mouse button tracking
        self.user_paused: bool = False
        self.pause_id: str | None = None
        self.pause_reason: str | None = None
        self.paused_at: float = 0.0
        self._esc_seq: int = 0
        self._esc_watch_until: float = 0.0
        self._esc_watch_timer: threading.Timer | None = None
        self._esc_watch_gen: int = 0
        self._mouse_hook_installed: bool = False
        self._mouse_cmd_done = threading.Event()
        self._mouse_cmd_ok: bool = True
        self._suppressed_buttons: set[str] = set()
        self._in_active_control: bool = False

        # Phantom cursor state
        self.phantom_visible: bool = False
        self.phantom_x: int = 1280
        self.phantom_y: int = 720
        self.phantom_click_until: float = 0.0
        self.phantom_hide_at: float = 0.0
        self.phantom_label: str = ""

        self.font_main, self.font_sub, self.font_timer = _hud_fonts()

        self._glow_bgra_cache: collections.OrderedDict[tuple[int, int, str], bytes] = collections.OrderedDict()
        self._glow_bgra_max_entries = 4
        self._glow_bgra_max_bytes = 96 * 1024 * 1024
        self._ui_ready = threading.Event()
        self._ui_thread = threading.Thread(target=self._ui_loop, daemon=True)
        self._ui_thread.start()
        self._ui_ready.wait(timeout=2.0)

    def _prune_lease_locked(self, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        if self.lease_id is not None and t >= self.lease_expires_at:
            self.lease_id = None
            self.lease_owner = None
            self.lease_expires_at = 0.0

    def get_pause_state(self) -> dict[str, Any]:
        with self.lock:
            return {
                "user_paused": self.user_paused,
                "pause_id": self.pause_id,
                "pause_reason": self.pause_reason,
                "paused_at": round(self.paused_at, 3) if self.paused_at else None,
            }

    def pause_reply_dict(self) -> dict[str, Any]:
        st = self.get_pause_state()
        pid = st["pause_id"] or ""
        reason = st["pause_reason"] or ""
        is_esc = ("esc" in reason.lower()) or not reason
        kind = "user_esc" if is_esc else "safety_pause"
        if is_esc:
            err = _hud_text(
                f"PAUSED_BY_USER_ESC ({pid}): пользователь нажал физический Esc. "
                f"НЕ повторяй действие автоматически — спроси пользователя (продолжить, скорректировать или отменить) "
                f"и только после его ответа вызови resume_control(pause_id={pid!r}).",
                f"PAUSED_BY_USER_ESC ({pid}): user pressed physical Esc. "
                f"DO NOT retry automatically — ask the user whether to continue, adjust, or cancel, "
                f"and call resume_control(pause_id={pid!r}) only after explicit confirmation.",
            )
        else:
            err = f"PAUSED_BY_SAFETY ({pid}): {reason}. Ask the user before calling resume_control(pause_id={pid!r})."
        return {
            "ok": False,
            "user_paused": True,
            "abort_kind": kind,
            "pause_id": pid,
            "error": err,
        }

    def trip_system_pause(self, reason: str) -> str:
        """Fail-closed persistent pause latch when a critical safety invariant (e.g. stuck key UP) fails."""
        now = time.monotonic()
        with self.lock:
            self.shield_active = False
            self.glow_active = False
            self.glow_hold_until = 0.0
            self.user_paused = True
            if not self.pause_id:
                self.pause_id = f"pause-{secrets.token_hex(4)}"
            self.pause_reason = str(reason)[:160]
            self.paused_at = now
            self.abort_reason = self.pause_reason
            self.abort_event.set()
            self.phase = "aborted"
            self.text = _hud_text(f"ПАУЗА (SAFETY) · {self.pause_reason[:44]}", f"PAUSED (SAFETY) · {self.pause_reason[:44]}")
            self.hud_hide_at = now + 12.0
            return self.pause_id

    def resume_from_pause(self, pause_id: str) -> tuple[bool, str]:
        with self.lock:
            if self._in_active_control or self.control_owner is not None:
                return False, "control_still_unwinding: wait for active batch abort cleanup to finish before resuming"
            if not self.user_paused:
                return True, "not_paused"
            want = str(pause_id or "").strip()
            if not want or not self.pause_id or not secrets.compare_digest(want, self.pause_id):
                return False, f"pause_id mismatch (current={self.pause_id!r})"
            self.user_paused = False
            self.pause_id = None
            self.pause_reason = None
            self.paused_at = 0.0
            self.abort_event.clear()
            self.abort_reason = None
            self.hud_muted_until = 0.0
            self.phase = "idle"
            self.hud_hide_at = 0.0
            return True, "resumed"

    def _schedule_esc_watch_stop(self, delay_sec: float = 20.0) -> None:
        with self._hook_lock:
            if self._esc_watch_timer is not None:
                try:
                    self._esc_watch_timer.cancel()
                except Exception:
                    pass
                self._esc_watch_timer = None
            self._esc_watch_gen += 1
            expected_gen = self._esc_watch_gen
            self._esc_watch_until = time.monotonic() + max(2.0, float(delay_sec))

            def _maybe_stop() -> None:
                with self._hook_lock:
                    if expected_gen != self._esc_watch_gen:
                        return
                    with self.lock:
                        keep = self._in_active_control or (self.lease_id is not None and time.monotonic() < self.lease_expires_at)
                    if keep:
                        return
                    if time.monotonic() >= self._esc_watch_until - 0.1:
                        self._stop_hooks_locked()

            t = threading.Timer(max(2.0, float(delay_sec)), _maybe_stop)
            t.daemon = True
            self._esc_watch_timer = t
            t.start()

    def acquire_lease(self, owner: str, ttl_sec: float = 90.0, wait_sec: float = 5.0) -> tuple[str | None, str | None, float]:
        ttl = max(5.0, min(float(ttl_sec), 300.0))
        deadline = time.monotonic() + max(0.0, float(wait_sec))
        while True:
            now = time.monotonic()
            with self.lock:
                self._prune_lease_locked(now)
                if self.lease_id is None and self.control_owner is None:
                    lid = secrets.token_hex(16)
                    self.lease_id = lid
                    self.lease_owner = owner[:64]
                    self.lease_expires_at = now + ttl
                    break
                holder = self.lease_owner or self.control_owner
                rem = max(0.0, self.lease_expires_at - now) if self.lease_id else 0.0
            if now >= deadline:
                return None, holder, rem
            time.sleep(0.025)
        # Keep non-blocking keyboard Esc watcher alive for the entire lease (0% idle CPU)
        with self._hook_lock:
            self._esc_watch_gen += 1
            if self._esc_watch_timer is not None:
                try:
                    self._esc_watch_timer.cancel()
                except Exception:
                    pass
                self._esc_watch_timer = None
        self._ensure_hooks(shield=False)
        return lid, None, ttl

    def renew_lease(self, lease_id: str, ttl_sec: float = 90.0) -> tuple[bool, float]:
        ttl = max(5.0, min(float(ttl_sec), 300.0))
        now = time.monotonic()
        with self.lock:
            self._prune_lease_locked(now)
            if self.lease_id is None or not lease_id or not secrets.compare_digest(self.lease_id, str(lease_id)):
                return False, 0.0
            self.lease_expires_at = now + ttl
            return True, ttl

    def release_lease(self, lease_id: str) -> bool:
        with self.lock:
            self._prune_lease_locked()
            if self.lease_id is None or not lease_id or not secrets.compare_digest(self.lease_id, str(lease_id)):
                return False
            self.lease_id = None
            self.lease_owner = None
            self.lease_expires_at = 0.0
            in_ctrl = self._in_active_control
        if not in_ctrl:
            self._schedule_esc_watch_stop(3.0)
        return True

    def acquire_control(self, owner: str, wait_sec: float = 3.0, lease_id: str | None = None) -> tuple[bool, str | None]:
        deadline = time.monotonic() + max(0.0, float(wait_sec))
        while True:
            now = time.monotonic()
            blocked_by: str | None = None
            with self.lock:
                self._prune_lease_locked(now)
                # Strict lease check: if caller supplied a lease_id, it MUST match an active unexpired lease!
                if lease_id is not None:
                    if self.lease_id is None or not secrets.compare_digest(self.lease_id, str(lease_id)):
                        return False, "expired_or_invalid_lease"
                elif self.lease_id is not None:
                    blocked_by = self.lease_owner
            if blocked_by is None and UIA is not None and UIA.has_inflight_side_effect():
                blocked_by = "uia_inflight"
            if blocked_by is None:
                if self.control_lock.acquire(blocking=False):
                    # Re-check lease & in-flight UIA after acquiring control_lock to close TOCTOU window
                    if UIA is not None and UIA.has_inflight_side_effect():
                        try:
                            self.control_lock.release()
                        except RuntimeError:
                            pass
                        blocked_by = "uia_inflight"
                    else:
                        with self.lock:
                            self._prune_lease_locked(time.monotonic())
                            if lease_id is not None and (self.lease_id is None or not secrets.compare_digest(self.lease_id, str(lease_id))):
                                try:
                                    self.control_lock.release()
                                except RuntimeError:
                                    pass
                                return False, "expired_or_invalid_lease"
                            if lease_id is None and self.lease_id is not None:
                                holder = self.lease_owner
                                try:
                                    self.control_lock.release()
                                except RuntimeError:
                                    pass
                                blocked_by = holder
                            else:
                                self.control_owner = owner
                                self.control_operator = operator_label(getattr(_REQUEST_OPERATOR, "value", None))
                                return True, None
            if time.monotonic() >= deadline:
                with self.lock:
                    self._prune_lease_locked(time.monotonic())
                    return False, blocked_by or self.lease_owner or self.control_owner
            time.sleep(0.02)

    def release_control(self) -> None:
        with self.lock:
            self.control_owner = None
        try:
            self.control_lock.release()
        except RuntimeError:
            pass

    def set_hud(self, phase: str, text: str, focus_goal: str | None = None, hold_sec: float = 45.0, display: int | None = None, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self.lock:
            if not force and now < self.hud_muted_until:
                return {"ok": True, "muted": True, "phase": self.phase}
            if self.phase not in ("idle", "done") and self.text and (text != self.text or phase != self.phase):
                dt = now - self.step_started
                self.prev_step = f"{self.text} — {dt:.2f} {_hud_text('с', 's')}"
            self.phase = phase
            self.text = text
            self.hud_operator = self.control_operator if self.control_owner else operator_label(getattr(_REQUEST_OPERATOR, "value", None))
            if focus_goal is not None:
                self.focus_goal = focus_goal
            self.step_started = now
            if display is not None:
                self.hud_display = display
            if phase == "idle":
                self.hud_hide_at = 0.0
            elif phase in ("done", "aborted"):
                self.hud_hide_at = now + min(float(hold_sec), 3.0)
            else:
                self.hud_hide_at = now + max(5.0, min(float(hold_sec), 60.0))
            return {"ok": True, "phase": self.phase, "text": self.text}

    def set_phantom(self, x: int, y: int, clicked: bool = False, label: str = "", hold_sec: float = 3.0) -> None:
        now = time.monotonic()
        with self.lock:
            self.phantom_visible = True
            self.phantom_x = int(x)
            self.phantom_y = int(y)
            self.phantom_label = label
            if clicked:
                self.phantom_click_until = now + 0.35
            self.phantom_hide_at = now + max(0.5, float(hold_sec))

    def _start_hooks_locked(self, shield: bool) -> bool:
        self._stop_hooks_locked()
        self._hook_gen += 1
        gen = self._hook_gen
        stop_ev = threading.Event()
        self._hook_stop_ev = stop_ev
        self._hook_ready.clear()
        self.hooks_ok = False
        self._mouse_hook_installed = False
        t = threading.Thread(target=self._hook_loop, args=(shield, gen, stop_ev), daemon=True)
        self._hook_thread = t
        t.start()
        ready = self._hook_ready.wait(timeout=0.8)
        if not ready or not self.hooks_ok:
            self._stop_hooks_locked()
            return False
        return True

    def _start_hooks(self, shield: bool) -> bool:
        with self._hook_lock:
            return self._start_hooks_locked(shield)

    def _ensure_hooks(self, shield: bool) -> bool:
        """Keep WH_KEYBOARD_LL continuously alive (0ms Esc blind window) and toggle WH_MOUSE_LL in-place."""
        want_mouse = bool(shield)
        with self._hook_lock:
            t = self._hook_thread
            tid = self._hook_tid
            if t is not None and t.is_alive() and self.hooks_active and tid:
                if self._mouse_hook_installed == want_mouse:
                    return True
                self._mouse_cmd_done.clear()
                self._mouse_cmd_ok = False
                try:
                    posted = bool(user32.PostThreadMessageW(tid, WM_APP_SET_MOUSE_SHIELD, 1 if want_mouse else 0, 0))
                except Exception:
                    posted = False
                if posted and self._mouse_cmd_done.wait(timeout=0.5) and self._mouse_cmd_ok:
                    return True
            return self._start_hooks_locked(want_mouse)

    def _stop_hooks(self) -> None:
        with self._hook_lock:
            self._esc_watch_gen += 1
            if self._esc_watch_timer is not None:
                try:
                    self._esc_watch_timer.cancel()
                except Exception:
                    pass
                self._esc_watch_timer = None
            self._stop_hooks_locked()

    def _stop_hooks_locked(self) -> None:
        t = self._hook_thread
        tid = self._hook_tid
        ev = self._hook_stop_ev
        if ev is not None:
            ev.set()
        if tid:
            try:
                user32.PostThreadMessageW(tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception:
                pass
        if t is not None and t.is_alive():
            t.join(timeout=0.6)
        if t is None or not t.is_alive():
            self._hook_thread = None
            self._hook_tid = 0
            self._hook_stop_ev = None
            self.hooks_active = False
            self._mouse_hook_installed = False

    def begin_control(self, bounds: tuple[int, int, int, int], shield: bool = True, status_text: str | None = None) -> bool:
        with self.lock:
            if self.user_paused:
                return False
            seq0 = self._esc_seq
            self.abort_event.clear()
            if self.user_paused or self._esc_seq != seq0:
                self.abort_event.set()
                self.glow_active = False
                self.shield_active = False
                self._in_active_control = False
                return False
            self.abort_reason = None
            self.glow_bounds = bounds
            self.glow_active = True
            self.glow_hold_until = 0.0
            self.shield_active = bool(shield)
            self.blocked_user_events = 0
            self._suppressed_buttons.clear()
            self._in_active_control = True
        with self._hook_lock:
            self._esc_watch_gen += 1
            if self._esc_watch_timer is not None:
                try:
                    self._esc_watch_timer.cancel()
                except Exception:
                    pass
                self._esc_watch_timer = None
        # Zero-gap hook upgrade: keep existing WH_KEYBOARD_LL uninterrupted, toggle WH_MOUSE_LL in-place
        if not self._ensure_hooks(bool(shield)) or self.user_paused or self._esc_seq != seq0:
            with self.lock:
                self.glow_active = False
                self.shield_active = False
                self.glow_hold_until = 0.0
                self._in_active_control = False
                if self.user_paused or self._esc_seq != seq0:
                    self.abort_event.set()
            return False
        if status_text:
            self.set_hud("control", status_text, hold_sec=30.0, force=True)
        return True

    def end_control(self, glow_tail_sec: float = 0.0, esc_watch_sec: float = 20.0) -> int:
        now = time.monotonic()
        with self.lock:
            self.shield_active = False
            self._in_active_control = False
            self._suppressed_buttons.clear()
            was_paused = self.user_paused
            has_lease = (self.lease_id is not None and now < self.lease_expires_at)
            if glow_tail_sec > 0.02 and not self.abort_event.is_set() and not was_paused:
                self.glow_hold_until = now + min(float(glow_tail_sec), 3.0)
                self.glow_active = True
            else:
                self.glow_active = False
                self.glow_hold_until = 0.0
            blocked = self.blocked_user_events
        # Drop mouse hook in-place (0ms Esc blind window!), keep lightweight KB Esc watcher alive between batches
        if was_paused:
            self._stop_hooks()
        else:
            if self._ensure_hooks(shield=False) and not has_lease:
                self._schedule_esc_watch_stop(esc_watch_sec)
        return blocked

    def _build_glow_bgra(self, w: int, h: int) -> bytes:
        lang = guide_language()
        ckey = (w, h, lang)
        cached = self._glow_bgra_cache.get(ckey)
        if cached is not None:
            self._glow_bgra_cache.move_to_end(ckey)
            return cached
        sw, sh = max(64, w // 4), max(64, h // 4)
        spread = max(16, 140 // 4)
        buf = bytearray(sw * sh)
        for y in range(sh):
            dy = min(y, sh - 1 - y)
            roff = y * sw
            for x in range(sw):
                d = min(x, sw - 1 - x, dy)
                if d < spread:
                    t = 1.0 - (d / spread)
                    buf[roff + x] = int(182 * (t ** 2.05))
        alpha = Image.frombytes("L", (sw, sh), bytes(buf)).resize((w, h), Image.Resampling.BILINEAR)
        da = ImageDraw.Draw(alpha)
        da.rectangle([0, 0, w - 1, h - 1], outline=238, width=3)
        rgba = Image.new("RGBA", (w, h), (217, 119, 87, 0))
        rgba.putalpha(alpha)

        d = ImageDraw.Draw(rgba)
        banner_txt = _hud_text("Автономный режим · Мышь защищена · Esc — стоп", "Autonomous mode · Mouse shielded · Esc to stop")
        tw = int(d.textlength(banner_txt, font=self.font_sub))
        pw, ph = max(368, tw + 52), 36
        px1, py1 = (w - pw) // 2, 16
        d.rounded_rectangle([px1, py1, px1 + pw, py1 + ph], radius=18, fill=(255, 247, 242, 244), outline=(217, 119, 87, 205), width=2)
        d.ellipse([px1 + 14, py1 + 13, px1 + 24, py1 + 23], fill=(217, 119, 87, 255))
        d.text((px1 + 34, py1 + 8), banner_txt, fill=(185, 88, 56, 255), font=self.font_sub)
        bgra = _rgba_to_premultiplied_bgra(rgba)
        self._glow_bgra_cache[ckey] = bgra
        while (
            len(self._glow_bgra_cache) > self._glow_bgra_max_entries
            or (len(self._glow_bgra_cache) > 1 and sum(len(v) for v in self._glow_bgra_cache.values()) > self._glow_bgra_max_bytes)
        ):
            self._glow_bgra_cache.popitem(last=False)
        return bgra

    def _render_hud_image(self, phase: str, text: str, prev_step: str, focus_goal: str, elapsed: float, blocked: int, operator: str = "") -> Image.Image:
        width, height = 560, HUD_HEIGHT
        img = Image.new("RGBA", (width, height))
        draw = ImageDraw.Draw(img)
        english = guide_language() == "en"
        palette = {
            "thinking": ((168, 85, 247), "THINKING" if english else "ДУМАЮ"),
            "tool": ((56, 189, 248), "WORKING" if english else "РАБОТА"),
            "control": ((217, 119, 87), "CONTROL · SHIELD" if english else "ЭКРАН · ЩИТ"),
            "done": ((52, 211, 153), "DONE" if english else "ГОТОВО"),
            "aborted": ((248, 113, 113), "STOP (ESC)" if english else "СТОП (ESC)"),
        }
        accent, tag = palette.get(phase, ((148, 163, 184), "STATUS" if english else "СТАТУС"))

        def fit(line, font, room):
            line = " ".join(line.split())
            if draw.textlength(line, font=font) <= room:
                return line
            low, high = 0, len(line)
            while low < high:
                mid = (low + high + 1) // 2
                if draw.textlength(line[:mid] + "…", font=font) <= room:
                    low = mid
                else:
                    high = mid - 1
            return line[:low].rstrip() + "…"

        def label(x, center_y, line, font, color):
            left, top, _, bottom = draw.textbbox((0, 0), line, font=font)
            draw.text((x - left, round(center_y - (top + bottom - 1) / 2)), line, font=font, fill=color)

        ink = (15, 19, 27)
        draw.rounded_rectangle((1, 1, width - 2, height - 2), radius=13, fill=ink, outline=tuple((a * 2 + b) // 3 for a, b in zip(accent, ink)), width=2)
        center_y = 18
        draw.ellipse((12, center_y - 4, 20, center_y + 4), fill=accent)
        timer = f"{elapsed:.1f} {'s' if english else 'с'}"
        timer_box = draw.textbbox((0, 0), timer, font=self.font_timer)
        timer_width = timer_box[2] - timer_box[0]
        inset = 28
        pill_width = max(58, timer_width + 16)
        tint = tuple((a + b * 4) // 5 for a, b in zip(accent, ink))
        draw.rounded_rectangle((inset, center_y - 10, inset + pill_width - 1, center_y + 10), radius=9, fill=tint)
        label(inset + (pill_width - timer_width) // 2, center_y, timer, self.font_timer, accent)
        title_x = inset + pill_width + 9
        title = f"{tag}: {text}" if text else tag
        label(title_x, center_y, fit(title, self.font_main, width - 14 - title_x), self.font_main, (248, 250, 252))

        detail = (("Previous: " if english else "Пред.: ") + prev_step) if prev_step else focus_goal
        stop = "Esc — hide / stop" if english else "Esc — скрыть / стоп"
        if blocked > 0:
            stop = (f"Shield: {blocked}" if english else f"Щит: {blocked}") + " · " + stop
        separator = " · "
        room = width - 14 - inset
        if detail:
            detail = fit(detail, self.font_sub, room - draw.textlength(separator + stop, font=self.font_sub))
        sub_line = detail + separator + stop if detail else stop
        label(inset, 41, sub_line, self.font_sub, (165, 178, 198))

        who = operator or operator_label(None)
        if english:
            role, sep, model = who.partition(" · ")
            role = {"Исполнитель": "Operator", "Основная модель": "Main model", "Субагент": "Subagent"}.get(role, role)
            who = role + sep + ("unspecified model" if model == "модель не указана" else model)
        label(inset, 60, fit(who, self.font_sub, room), self.font_sub, (219, 231, 245))
        return img

    def _render_phantom_bgra(self, click_pulse: bool) -> bytes:
        S = 64
        img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        ox, oy = 24, 24
        if click_pulse:
            d.ellipse([ox - 20, oy - 20, ox + 20, oy + 20], fill=(217, 119, 87, 75), outline=(217, 119, 87, 235), width=2)
        pts = [(ox, oy), (ox, oy + 22), (ox + 6, oy + 17), (ox + 11, oy + 26), (ox + 15, oy + 24), (ox + 10, oy + 15), (ox + 17, oy + 15)]
        d.polygon(pts, fill=(217, 119, 87, 255), outline=(255, 255, 255, 255))
        d.line(pts + [pts[0]], fill=(255, 255, 255, 255), width=2)
        return _rgba_to_premultiplied_bgra(img)

    def _hook_loop(self, install_mouse: bool = True, gen: int = 0, stop_ev: threading.Event | None = None) -> None:
        """On-demand zero-latency hook thread active ONLY during /batch or /preview (never sits idle)."""
        if stop_ev is not None and stop_ev.is_set():
            return
        if gen == self._hook_gen:
            self._hook_tid = int(kernel32.GetCurrentThreadId())
        KBPROC = ctypes.WINFUNCTYPE(wt.LPARAM, ctypes.c_int, wt.WPARAM, wt.LPARAM)
        MSPROC = ctypes.WINFUNCTYPE(wt.LPARAM, ctypes.c_int, wt.WPARAM, wt.LPARAM)

        def _kb_hook(nCode: int, wParam: int, lParam: int) -> int:
            if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if kb.vkCode == VK_ESCAPE and not (kb.flags & LLKHF_INJECTED):
                    now_esc = time.monotonic()
                    self._esc_seq += 1
                    self.shield_active = False
                    self.glow_active = False
                    self.glow_hold_until = 0.0
                    self.phantom_visible = False
                    self.phantom_hide_at = 0.0
                    self.user_paused = True
                    if not self.pause_id:
                        self.pause_id = f"pause-{secrets.token_hex(4)}"
                    self.pause_reason = "physical Esc pressed by user"
                    self.paused_at = now_esc
                    self.abort_reason = "physical Esc pressed by user"
                    self.abort_event.set()
                    self.phase = "aborted"
                    self.text = _hud_text("ПАУЗА (ESC) · Жду решения пользователя", "PAUSED (ESC) · Waiting for user")
                    self.hud_hide_at = now_esc + 12.0
                    self.hud_muted_until = now_esc + 4.0
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        _DOWN_MAP = {
            WM_LBUTTONDOWN: "left",
            WM_RBUTTONDOWN: "right",
            WM_MBUTTONDOWN: "middle",
        }
        _UP_MAP = {
            WM_LBUTTONUP: "left",
            WM_RBUTTONUP: "right",
            WM_MBUTTONUP: "middle",
        }

        def _ms_hook(nCode: int, wParam: int, lParam: int) -> int:
            # Fast lock-free callback: tracks suppressed DOWN buttons so pre-existing physical presses never stick!
            if nCode >= 0:
                ms = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                injected = bool(ms.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED))
                if not injected:
                    if wParam in _UP_MAP:
                        bname = _UP_MAP[wParam]
                        if bname in self._suppressed_buttons:
                            self._suppressed_buttons.discard(bname)
                            self.blocked_user_events += 1
                            return 1
                        # User pressed this button BEFORE shield started: let UP pass through so it never sticks!
                        return user32.CallNextHookEx(None, nCode, wParam, lParam)
                    if wParam == WM_XBUTTONUP:
                        xid = "x1" if ((ms.mouseData >> 16) & 0xFFFF) == 1 else "x2"
                        if xid in self._suppressed_buttons:
                            self._suppressed_buttons.discard(xid)
                            self.blocked_user_events += 1
                            return 1
                        return user32.CallNextHookEx(None, nCode, wParam, lParam)
                    if self.shield_active:
                        if wParam in _DOWN_MAP:
                            self._suppressed_buttons.add(_DOWN_MAP[wParam])
                            self.blocked_user_events += 1
                            return 1
                        if wParam == WM_XBUTTONDOWN:
                            xid = "x1" if ((ms.mouseData >> 16) & 0xFFFF) == 1 else "x2"
                            self._suppressed_buttons.add(xid)
                            self.blocked_user_events += 1
                            return 1
                        if wParam in (WM_MOUSEMOVE, WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                            self.blocked_user_events += 1
                            return 1
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        kb_cb = KBPROC(_kb_hook)
        ms_cb = MSPROC(_ms_hook)
        h_kb = user32.SetWindowsHookExW(WH_KEYBOARD_LL, kb_cb, None, 0)
        h_ms = user32.SetWindowsHookExW(WH_MOUSE_LL, ms_cb, None, 0) if install_mouse else None
        ok_all = bool(h_kb and (h_ms or not install_mouse))
        if not ok_all:
            if h_kb:
                user32.UnhookWindowsHookEx(h_kb)
            if h_ms:
                user32.UnhookWindowsHookEx(h_ms)
            if gen == self._hook_gen:
                self.hooks_ok = False
                self.hooks_active = False
                self._hook_ready.set()
            return
        msg = wt.MSG()
        # Force creation of the thread message queue BEFORE signalling _hook_ready so PostThreadMessageW never drops WM_QUIT
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        if gen == self._hook_gen:
            self.hooks_ok = True
            self.hooks_active = True
            self._mouse_hook_installed = bool(h_ms)
            self._hook_ready.set()
        try:
            if stop_ev is not None and stop_ev.is_set():
                return
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if stop_ev is not None and stop_ev.is_set():
                    break
                if msg.message == WM_APP_SET_MOUSE_SHIELD:
                    want_m = bool(msg.wParam)
                    if want_m and not h_ms:
                        h_ms = user32.SetWindowsHookExW(WH_MOUSE_LL, ms_cb, None, 0)
                    elif (not want_m) and h_ms:
                        user32.UnhookWindowsHookEx(h_ms)
                        h_ms = None
                    if gen == self._hook_gen:
                        self._mouse_hook_installed = bool(h_ms)
                        self._mouse_cmd_ok = (bool(h_ms) == want_m)
                        self._mouse_cmd_done.set()
                    continue
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if h_kb:
                user32.UnhookWindowsHookEx(h_kb)
            if h_ms:
                user32.UnhookWindowsHookEx(h_ms)
            if gen == self._hook_gen:
                self.hooks_active = False
                self._mouse_hook_installed = False

    def set_capture_suppress(self, active: bool) -> bool:
        """Temporarily hide HUD/glow/phantom during burst_capture so GDI BitBlt never captures overlay chrome."""
        was_visible = False
        with self.lock:
            if active:
                was_visible = bool(self.glow_active or self.phantom_visible or (self.hud_hide_at > time.monotonic() and self.phase != "idle"))
                self._capture_suppress += 1
                self._suppress_gen += 1
            else:
                self._capture_suppress = max(0, self._capture_suppress - 1)
            hwnds = self._overlay_hwnds
        if active:
            for h in hwnds:
                if h:
                    try:
                        user32.ShowWindowAsync(int(h), win32con.SW_HIDE)
                    except Exception:
                        pass
        return was_visible

    def _ui_loop(self) -> None:
        hinst = win32api.GetModuleHandle(None)
        cls_name = "FastDesktopDaemonOverlayV6"
        wc = win32gui.WNDCLASS()
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        wc.lpfnWndProc = _overlay_wndproc
        try:
            win32gui.RegisterClass(wc)
        except Exception:
            pass

        hwnd_hud = win32gui.CreateWindowEx(OVERLAY_EX_STYLE, cls_name, "", OVERLAY_STYLE, 0, 0, 560, HUD_HEIGHT, 0, 0, hinst, None)
        hwnd_glow = win32gui.CreateWindowEx(OVERLAY_EX_STYLE, cls_name, "", OVERLAY_STYLE, 0, 0, 100, 100, 0, 0, hinst, None)
        hwnd_cur = win32gui.CreateWindowEx(OVERLAY_EX_STYLE, cls_name, "", OVERLAY_STYLE, 0, 0, 64, 64, 0, 0, hinst, None)
        self._overlay_hwnds = (int(hwnd_hud or 0), int(hwnd_glow or 0), int(hwnd_cur or 0))
        # v7.1+: Keep HUD/glow/phantom visible to user on screen, but invisible to screenshots & burst_capture
        for _oh in self._overlay_hwnds:
            _exclude_hwnd_from_capture(_oh)

        phantom_normal_bgra = self._render_phantom_bgra(False)
        phantom_click_bgra = self._render_phantom_bgra(True)
        timer_id = user32.SetTimer(0, 0, 90, None)
        self._ui_ready.set()

        hud_shown = False
        glow_shown = False
        cur_shown = False
        last_suppress_gen = 0
        hud_rect: tuple[int, int, int, int] | None = None
        glow_rect: tuple[int, int, int, int] | None = None
        cur_rect: tuple[int, int, int, int] | None = None
        t0 = time.monotonic()

        msg = wt.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                if msg.message == WM_TIMER:
                    now = time.monotonic()
                    with self.lock:
                        phase = self.phase
                        text = self.text
                        prev_step = self.prev_step
                        focus_goal = self.focus_goal
                        hud_operator = self.hud_operator
                        elapsed = now - self.step_started
                        suppressed = self._capture_suppress > 0
                        cur_sup_gen = self._suppress_gen
                        hud_visible = (not suppressed) and self.hud_hide_at > now and phase != "idle"
                        hud_disp = self.hud_display
                        if self.glow_hold_until > 0.0 and now >= self.glow_hold_until:
                            self.glow_active = False
                            self.glow_hold_until = 0.0
                        glow_on = (not suppressed) and self.glow_active
                        g_bounds = self.glow_bounds
                        blocked = self.blocked_user_events
                        p_vis = (not suppressed) and self.phantom_visible and (self.phantom_hide_at > now)
                        px, py = self.phantom_x, self.phantom_y
                        p_pulse = now < self.phantom_click_until
                        if not hud_visible and self.hud_hide_at != 0.0 and now >= self.hud_hide_at:
                            self.phase = "idle"
                            self.hud_hide_at = 0.0

                    if cur_sup_gen != last_suppress_gen:
                        last_suppress_gen = cur_sup_gen
                        hud_shown = False
                        glow_shown = False
                        cur_shown = False
                        hud_rect = None
                        glow_rect = None
                        cur_rect = None

                    try:
                        if hud_visible:
                            try:
                                ml, mt, mr, mb = _monitor_bounds(hud_disp)
                            except ValueError:
                                ml, mt, mr, mb = _monitor_bounds(None)
                            hx = ml + 18
                            hy = mb - 48 - HUD_HEIGHT
                            new_hud_rect = (hx, hy, 560, HUD_HEIGHT)
                            hud_img = self._render_hud_image(phase, text, prev_step, focus_goal, elapsed, blocked, hud_operator)
                            _blit_layered(hwnd_hud, hx, hy, hud_img, 255)
                            _show_overlay_window(
                                hwnd_hud, hx, hy, 560, HUD_HEIGHT,
                                shown=hud_shown,
                                moved_or_resized=(new_hud_rect != hud_rect),
                            )
                            hud_shown = True
                            hud_rect = new_hud_rect
                        elif hud_shown:
                            win32gui.ShowWindow(hwnd_hud, win32con.SW_HIDE)
                            hud_shown = False
                            hud_rect = None

                        if glow_on:
                            gl, gt, gr, gb = g_bounds
                            gw, gh = gr - gl, gb - gt
                            new_glow_rect = (gl, gt, gw, gh)
                            if (not glow_shown) or (new_glow_rect != glow_rect):
                                bgra = self._build_glow_bgra(gw, gh)
                                _blit_bgra(hwnd_glow, gl, gt, gw, gh, bgra, 235)
                                _show_overlay_window(
                                    hwnd_glow, gl, gt, gw, gh,
                                    shown=glow_shown,
                                    moved_or_resized=(new_glow_rect != glow_rect),
                                )
                                glow_shown = True
                                glow_rect = new_glow_rect
                        elif glow_shown:
                            win32gui.ShowWindow(hwnd_glow, win32con.SW_HIDE)
                            glow_shown = False
                            glow_rect = None

                        if p_vis:
                            cx, cy = px - 24, py - 24
                            new_cur_rect = (cx, cy, 64, 64)
                            _blit_bgra(hwnd_cur, cx, cy, 64, 64, phantom_click_bgra if p_pulse else phantom_normal_bgra, 255)
                            _show_overlay_window(
                                hwnd_cur, cx, cy, 64, 64,
                                shown=cur_shown,
                                moved_or_resized=(new_cur_rect != cur_rect),
                            )
                            cur_shown = True
                            cur_rect = new_cur_rect
                        elif cur_shown:
                            win32gui.ShowWindow(hwnd_cur, win32con.SW_HIDE)
                            cur_shown = False
                            cur_rect = None
                    except Exception:
                        # Resilient against transient monitor disconnect or fullscreen mode switch
                        pass

                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if timer_id:
                user32.KillTimer(0, timer_id)
            for h in (hwnd_hud, hwnd_glow, hwnd_cur):
                try:
                    win32gui.DestroyWindow(h)
                except Exception:
                    pass


# ==============================================================================
# Verified Input, Window, Clipboard, Screenshot & Quiet Operations
# ==============================================================================
VK_MAP: dict[str, int] = {
    "ctrl": 0x11, "control": 0x11, "lctrl": 0xA2, "rctrl": 0xA3,
    "shift": 0x10, "lshift": 0xA0, "rshift": 0xA1,
    "alt": 0x12, "menu": 0x12, "lalt": 0xA4, "ralt": 0xA5,
    "win": 0x5B, "meta": 0x5B, "super": 0x5B, "lwin": 0x5B, "rwin": 0x5C,
    "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B,
    "tab": 0x09, "space": 0x20, "backspace": 0x08, "bs": 0x08,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "plus": 0xBB, "equal": 0xBB, "=": 0xBB, "minus": 0xBD, "-": 0xBD,
    "comma": 0xBC, ",": 0xBC, "period": 0xBE, ".": 0xBE,
    "slash": 0xBF, "/": 0xBF, "backslash": 0xDC, "\\": 0xDC,
    "semicolon": 0xBA, ";": 0xBA, "quote": 0xDE, "'": 0xDE,
    "bracketleft": 0xDB, "[": 0xDB, "bracketright": 0xDD, "]": 0xDD, "grave": 0xC0, "`": 0xC0,
}
for _i in range(26):
    VK_MAP[chr(ord("a") + _i)] = 0x41 + _i
for _i in range(10):
    VK_MAP[str(_i)] = 0x30 + _i
for _i in range(1, 13):
    VK_MAP[f"f{_i}"] = 0x6F + _i

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0xA3, 0xA5}
SELECT_ALL_ALIASES = {"ctrl+a", "control+a", "lctrl+a", "rctrl+a"}
COPY_CUT_ALIASES = {"ctrl+c", "control+c", "lctrl+c", "rctrl+c", "ctrl+x", "control+x", "lctrl+x", "rctrl+x"}


class InputBlockedError(RuntimeError):
    pass


def _send_inputs(*items: INPUT, strict: bool = True) -> int:
    if not items:
        return 0
    arr = (INPUT * len(items))(*items)
    sent = int(user32.SendInput(len(items), arr, ctypes.sizeof(INPUT)))
    if strict and sent != len(items):
        raise InputBlockedError(f"SendInput delivered {sent}/{len(items)} events (UIPI or OS blocked)")
    return sent


def _vk_input(vk: int, up: bool = False, scancode: bool = False) -> INPUT:
    scan = user32.MapVirtualKeyW(vk, 0) & 0xFF
    ext = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
    up_f = KEYEVENTF_KEYUP if up else 0
    if scancode and scan:
        return INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(wVk=0, wScan=scan, dwFlags=KEYEVENTF_SCANCODE | ext | up_f)))
    return INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=ext | up_f)))


_BRACE_KEY_RE = re.compile(r"^\{([A-Za-z0-9_]+)\}$")
_MOD_CANON: dict[str, str] = {
    "ctrl": "ctrl", "control": "ctrl", "lctrl": "ctrl", "rctrl": "ctrl",
    "alt": "alt", "menu": "alt", "lalt": "alt", "ralt": "alt",
    "shift": "shift", "lshift": "shift", "rshift": "shift",
    "win": "win", "meta": "win", "super": "win", "lwin": "win", "rwin": "win",
}


def _canonicalize_parts(parts: list[str], raw: str) -> str:
    if not parts:
        raise ValueError(f"invalid key combo {raw!r}; use format like 'ctrl+t', 'enter', 'alt+f4'")
    mods_seen: list[str] = []
    for p in parts[:-1]:
        if p not in _MOD_CANON:
            if p not in VK_MAP:
                raise ValueError(f"unknown key {p!r} in {raw!r}; use format like 'ctrl+t', 'enter', 'alt+f4'")
            raise ValueError(f"non-modifier key {p!r} before final key in {raw!r}")
        cm = _MOD_CANON[p]
        if cm not in mods_seen:
            mods_seen.append(cm)
    main = parts[-1]
    if main not in VK_MAP:
        raise ValueError(f"unknown key {main!r} in {raw!r}; use format like 'ctrl+t', 'enter', 'alt+f4'")
    if main in _MOD_CANON and _MOD_CANON[main] in mods_seen:
        raise ValueError(f"duplicate modifier {main!r} in {raw!r}")
    order = ("ctrl", "alt", "shift", "win")
    mods_sorted = [m for m in order if m in mods_seen]
    return "+".join(mods_sorted + [main])


def _normalize_key_combo(raw: str) -> str:
    """Normalize key combo into canonical deduplicated lowercase '+' form and validate every token.

    Supports canonical 'ctrl+t', 'enter', 'alt+f4' plus unambiguous SendKeys/AHK forms
    such as '{enter}', '^t', '^l', '^+t', '!{f4}', '%{f4}'. Rejects empty parts like 'ctrl++'.
    """
    s = str(raw or "").strip()
    if not s:
        raise ValueError("empty keys string; use format like 'ctrl+t', 'enter', 'alt+f4'")

    if s in VK_MAP:
        return s
    m_brace = _BRACE_KEY_RE.match(s)
    if m_brace:
        tok = m_brace.group(1).strip().lower()
        if tok in VK_MAP:
            return tok
        raise ValueError(f"unknown key {raw!r}; use format like 'ctrl+t', 'enter', 'alt+f4'")

    # Unambiguous SendKeys / AHK modifier prefixes at start (e.g. ^t, ^l, ^+t, !{f4}, %{f4})
    if len(s) >= 2 and s[0] in ("^", "!", "%"):
        mods: list[str] = []
        i = 0
        while i < len(s) - 1 and s[i] in ("^", "!", "%", "+"):
            ch = s[i]
            if ch == "^":
                mods.append("ctrl")
            elif ch in ("!", "%"):
                mods.append("alt")
            elif ch == "+":
                mods.append("shift")
            i += 1
        rest = s[i:].strip()
        mb = _BRACE_KEY_RE.match(rest)
        if mb:
            rest = mb.group(1).strip()
        return _canonicalize_parts(mods + [rest.lower()], raw)

    # Canonical '+' separated combo: strictly forbid empty tokens (catches 'ctrl++', '+a', 'ctrl+')
    raw_parts = s.split("+")
    if any(not p.strip() for p in raw_parts):
        raise ValueError(f"empty key token in {raw!r} (for literal plus use 'plus' or '=')")
    norm_parts: list[str] = []
    for p in raw_parts:
        ps = p.strip()
        mb = _BRACE_KEY_RE.match(ps)
        tok = (mb.group(1) if mb else ps).strip().lower()
        norm_parts.append(tok)
    return _canonicalize_parts(norm_parts, raw)


def _release_input_with_retry(inp: INPUT, label: str) -> bool:
    """Retry UP SendInput up to 3 times; trip fail-closed system pause if OS/UIPI still rejects it."""
    for attempt in range(3):
        if _send_inputs(inp, strict=False) > 0:
            return True
        time.sleep(0.012 * (attempt + 1))
    if OVERLAY is not None:
        OVERLAY.trip_system_pause(f"input_release_failed: stuck {label}")
    return False


def _press_combo(combo: str, repeat: int = 1, abort_event: threading.Event | None = None, scancode: bool = False) -> None:
    norm_combo = _normalize_key_combo(combo)
    parts = norm_combo.split("+")
    vks = [VK_MAP[p] for p in parts]
    mods, main_vk = vks[:-1], vks[-1]
    for _ in range(max(1, repeat)):
        if abort_event is not None and abort_event.is_set():
            return
        pressed: list[int] = []
        main_down = False
        release_failed: list[str] = []
        try:
            for m in mods:
                _send_inputs(_vk_input(m, False, scancode=scancode))
                pressed.append(m)
                time.sleep(0.006)
            _send_inputs(_vk_input(main_vk, False, scancode=scancode))
            main_down = True
            time.sleep(0.012 if scancode else 0.010)
            _send_inputs(_vk_input(main_vk, True, scancode=scancode))
            main_down = False
            time.sleep(0.006)
        finally:
            if main_down:
                if not _release_input_with_retry(_vk_input(main_vk, True, scancode=scancode), f"vk=0x{main_vk:02X}"):
                    release_failed.append(f"vk=0x{main_vk:02X}")
            for m in reversed(pressed):
                if not _release_input_with_retry(_vk_input(m, True, scancode=scancode), f"mod=0x{m:02X}"):
                    release_failed.append(f"mod=0x{m:02X}")
                time.sleep(0.005)
        if release_failed:
            raise InputBlockedError(f"input_release_failed: {', '.join(release_failed)}")
        if repeat > 1:
            time.sleep(0.014)


_MOUSE_BTN_FLAGS: dict[str, tuple[int, int]] = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def _mouse_rel_move(
    dx: int,
    dy: int,
    ms: int = 200,
    steps: int = 10,
    abort_event: threading.Event | None = None,
    check_hwnd: int | None = None,
) -> tuple[int, int, str | None]:
    """Send smooth relative MOUSEEVENTF_MOVE deltas (NO ABSOLUTE, NO SetCursorPos) with exact sum."""
    n = max(1, min(int(steps), 120))
    total_ms = max(0, min(int(ms), 10000))
    step_sec = (total_ms / 1000.0) / n if total_ms > 0 else 0.0
    sent_x, sent_y = 0, 0
    for i in range(1, n + 1):
        if abort_event is not None and abort_event.is_set():
            return sent_x, sent_y, "aborted"
        if check_hwnd is not None and int(win32gui.GetForegroundWindow() or 0) != int(check_hwnd):
            return sent_x, sent_y, f"focus lost from target_hwnd={check_hwnd}"
        want_x = int(round(dx * i / n))
        want_y = int(round(dy * i / n))
        ddx, ddy = want_x - sent_x, want_y - sent_y
        if ddx != 0 or ddy != 0:
            _send_inputs(
                INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dx=ddx, dy=ddy, dwFlags=MOUSEEVENTF_MOVE))),
                strict=True,
            )
            sent_x += ddx
            sent_y += ddy
        if step_sec > 0.001 and i < n:
            if abort_event is not None:
                if abort_event.wait(timeout=step_sec):
                    return sent_x, sent_y, "aborted"
            else:
                time.sleep(step_sec)
    return sent_x, sent_y, None


class _HeldInputTracker:
    """Tracks every DOWN key/mouse button sent by the agent in a batch and releases ONLY our own inputs in reverse order."""

    def __init__(self) -> None:
        self._stack: list[tuple[str, Any]] = []

    def has_held(self) -> bool:
        return bool(self._stack)

    def key_down(self, vk: int, scancode: bool = True) -> None:
        _send_inputs(_vk_input(vk, False, scancode=scancode), strict=True)
        self._stack.append(("key", (vk, scancode)))

    def mouse_down(self, button: str) -> None:
        df, _uf = _MOUSE_BTN_FLAGS[button]
        _send_inputs(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=df))), strict=True)
        self._stack.append(("mouse", button))

    def release_all(self) -> list[str]:
        errs: list[str] = []
        remaining_rev: list[tuple[str, Any]] = []
        for item in reversed(self._stack):
            kind, val = item
            released = False
            last_err = ""
            for attempt in range(2):
                try:
                    if kind == "key":
                        vk, sc = val
                        sent = _send_inputs(_vk_input(vk, True, scancode=sc), strict=False)
                        if sent == 1:
                            released = True
                            break
                        last_err = f"key_up_failed(vk={vk})"
                    elif kind == "mouse":
                        _df, uf = _MOUSE_BTN_FLAGS[val]
                        sent = _send_inputs(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=uf))), strict=False)
                        if sent == 1:
                            released = True
                            break
                        last_err = f"mouse_up_failed({val})"
                except Exception as exc:
                    last_err = f"release_err({kind}:{exc})"
                if attempt == 0:
                    time.sleep(0.005)
            if not released:
                remaining_rev.append(item)
                errs.append(last_err or f"release_failed({kind})")
        self._stack = list(reversed(remaining_rev))
        return errs


def _sanitize_burst_prefix(raw_prefix: Any) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]", "_", str(raw_prefix or "frame")).strip("._")[:32]
    return s or "frame"


class _BurstCaptureWorker:
    """Asynchronous low-latency frame burst capture that runs in parallel with in-batch game actions (e.g. sword swing)."""

    def __init__(
        self,
        *,
        out_dir: pathlib.Path,
        prefix: str,
        count: int,
        interval_ms: int,
        rect: tuple[int, int, int, int],
        quality: int = 88,
        abort_event: threading.Event | None = None,
    ) -> None:
        self.out_dir = out_dir.resolve()
        self.prefix = _sanitize_burst_prefix(prefix)
        self.count = max(1, min(int(count), 30))
        self.interval_sec = max(0.02, min(int(interval_ms) / 1000.0, 2.0))
        self.rect = rect
        self.quality = max(40, min(int(quality), 95))
        self.abort_event = abort_event
        self._stop_ev = threading.Event()
        self.ready_ev = threading.Event()
        self.files: list[str] = []
        self.timestamps_ms: list[int] = []
        self.error: str | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        # v7.3: JPEG encode + disk write moved to a writer thread so capture cadence is not blocked by I/O
        self._wq: "queue.Queue[tuple[int, int, Image.Image] | None]" = queue.Queue(maxsize=8)
        self._writer = threading.Thread(target=self._write_loop, daemon=True)
        self._writer_started = False
        self._files_lock = threading.Lock()

    def _write_loop(self) -> None:
        while True:
            item = self._wq.get()
            if item is None:
                return
            i, ts_ms, img = item
            try:
                fname = f"{self.prefix}_{i + 1:02d}_{ts_ms:04d}ms.jpg"
                fpath = (self.out_dir / fname).resolve()
                if fpath.parent != self.out_dir:
                    self.error = f"BLOCKED: burst_capture path traversal detected ({fname!r})"
                    continue
                img.save(str(fpath), format="JPEG", quality=self.quality, optimize=False)
                with self._files_lock:
                    self.files.append(str(fpath))
                    self.timestamps_ms.append(ts_ms)
            except Exception as exc:  # noqa: BLE001
                if self.error is None:
                    self.error = f"burst write failed: {exc}"

    def start_and_wait_ready(self) -> None:
        self._thread.start()
        self.ready_ev.wait(timeout=1.0)

    def stop(self) -> None:
        self._stop_ev.set()

    def _should_stop(self) -> bool:
        return self._stop_ev.is_set() or (self.abort_event is not None and self.abort_event.is_set())

    def _run(self) -> None:
        suppressed = False
        try:
            l, t, r, b = self.rect
            if r <= l or b <= t or (r - l) * (b - t) > _MAX_SCREENSHOT_PIXELS:
                self.error = f"invalid or oversized burst capture rect {list(self.rect)}"
                self.ready_ev.set()
                return
            _chk_p, _chk_err = _validate_local_fs_path(str(self.out_dir))
            if _chk_err or _chk_p is None:
                self.error = f"BLOCKED: burst_capture resolved dir forbidden ({_chk_err})"
                self.ready_ev.set()
                return
            self.out_dir.mkdir(parents=True, exist_ok=True)
            if OVERLAY is not None:
                was_vis = OVERLAY.set_capture_suppress(True)
                suppressed = True
                if was_vis:
                    time.sleep(0.025)
            self._writer.start()
            self._writer_started = True
            t0 = time.monotonic()
            self.ready_ev.set()
            for i in range(self.count):
                if self._should_stop():
                    break
                target_t = t0 + i * self.interval_sec
                while True:
                    if self._should_stop():
                        break
                    rem = target_t - time.monotonic()
                    if rem <= 0.0:
                        break
                    step = min(rem, 0.05)
                    if self.abort_event is not None:
                        if self.abort_event.wait(timeout=step):
                            break
                    else:
                        if self._stop_ev.wait(timeout=step):
                            break
                if self._should_stop():
                    break
                if self.error is not None:
                    break
                if _any_forbidden_window_overlapping(self.rect):
                    self.error = "BLOCKED: read-only tracker window overlaps burst_capture region"
                    break
                t_before = time.monotonic()
                img = _grab_screen_roi(self.rect)
                # v7.3: timestamp = midpoint of the actual grab (was: before the grab)
                ts_ms = int((((t_before + time.monotonic()) / 2.0) - t0) * 1000)
                self._wq.put((i, ts_ms, img))
        except Exception as exc:
            self.error = str(exc)
            self.ready_ev.set()
        finally:
            if suppressed and OVERLAY is not None:
                OVERLAY.set_capture_suppress(False)
            if self._writer_started:
                self._wq.put(None)

    def join_result(self, timeout: float = 15.0) -> dict[str, Any]:
        self._thread.join(timeout=max(0.5, float(timeout)))
        if self._thread.is_alive():
            self._stop_ev.set()
            self._thread.join(timeout=1.0)
            if self.error is None:
                self.error = "burst_capture stopped on join timeout"
        if self._writer_started:
            self._writer.join(timeout=max(1.0, min(10.0, float(timeout))))
        still_running = self._thread.is_alive() or (self._writer_started and self._writer.is_alive())
        with self._files_lock:
            files = list(self.files)
            stamps = list(self.timestamps_ms)
        completed = (not still_running) and (self.error is None) and (len(files) == self.count)
        return {
            "dir": str(self.out_dir),
            "count": len(files),
            "expected_count": self.count,
            "completed": completed,
            "still_running": still_running,
            "files": files,
            "timestamps_ms": stamps,
            "error": self.error,
        }


# Bounded LRU cache of post-redaction full-res frames for instant 1:1 zoom_cell / zoom_region
_INSPECT_RAW_LOCK = threading.Lock()
_INSPECT_RAW_CACHE: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
_INSPECT_RAW_MAX = 4


def _cache_inspect_raw(snapshot_id: str, entry: dict[str, Any]) -> None:
    entry = dict(entry)
    entry.setdefault("created_at", time.monotonic())
    with _INSPECT_RAW_LOCK:
        _INSPECT_RAW_CACHE[snapshot_id] = entry
        _INSPECT_RAW_CACHE.move_to_end(snapshot_id)
        while len(_INSPECT_RAW_CACHE) > _INSPECT_RAW_MAX:
            _INSPECT_RAW_CACHE.popitem(last=False)


def _get_inspect_raw(snapshot_id: str) -> dict[str, Any] | None:
    now = time.monotonic()
    ttl = getattr(uia_engine, "SNAPSHOT_TTL_SEC", 180.0)
    with _INSPECT_RAW_LOCK:
        ent = _INSPECT_RAW_CACHE.get(snapshot_id)
        if ent is None:
            return None
        if (now - float(ent.get("created_at", 0.0))) > ttl:
            _INSPECT_RAW_CACHE.pop(snapshot_id, None)
            return None
        _INSPECT_RAW_CACHE.move_to_end(snapshot_id)
        return ent


def _build_openai_tools_schema() -> list[dict[str, Any]]:
    """Compact OpenAI/Ollama/LM-Studio compatible tool schemas backed by this exact daemon."""
    return [
        {
            "type": "function",
            "function": {
                "name": "displays",
                "description": "List monitors (with DPI/scale/bounds), active_monitor, user_paused status, and top-level windows with monitor index and HWND.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "ui_inspect",
                "description": "Inspect a window via native UIA + automatic SoM/Grid inline JPEG. Supports 1:1 zoom via zoom_snapshot_id + zoom_cell ('D3') or zoom_region ([l,t,r,b]).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "hwnd": {"type": "integer"},
                        "screenshot": {"oneOf": [{"type": "string", "enum": ["auto"]}, {"type": "boolean"}]},
                        "inline": {"type": "boolean", "default": True},
                        "interactive_only": {"type": "boolean", "default": True},
                        "filter_text": {"type": "string"},
                        "zoom_snapshot_id": {"type": "string"},
                        "zoom_cell": {"type": "string"},
                        "zoom_region": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "batch",
                "description": "Execute atomic Windows UI/game actions. Ops: focus, launch(cmd,args?,cwd?,env?), wait_window(title|hwnd,state=foreground|exists|gone), wait_any(conditions[],timeout,stop_on?), key(keys,scancode?), key_hold(key,ms,scancode?,mods?,target_hwnd?), type(text), invoke_ui, type_ui(verify_value?), click_ui(mark_id|grid_cell|pixel), hover_ui(snapshot_id,mark_id|grid_cell|pixel), scroll_ui(snapshot_id,mark_id|grid_cell|pixel,dy?,dx?), mouse_rel(dx,dy,ms,steps,mods?), mouse_hold(button,ms,mods?,move?), burst_capture(count,interval_ms,dir,prefix?,region?), wait_ui, assert_ui, wait. Any step may have skip_if{condition}. Pass inspect_after=true (or {diff_from:'ui-...'}) to get the verified UI result in the SAME call instead of a separate ui_inspect.",
                "parameters": {
                    "type": "object",
                    "required": ["actions"],
                    "properties": {
                        "actions": {"type": "array", "items": {"type": "object"}},
                        "description": {"type": "string"},
                        "shield": {"type": "boolean", "default": True},
                        "restore_cursor": {"type": "boolean", "default": True},
                        "inspect_after": {"oneOf": [{"type": "boolean"}, {"type": "object"}]},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "system_run",
                "description": "One-call OS control via apps.json: configured presets or steps (open/close/status/close_and_remember_tabs/restore_tabs).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "preset": {"type": "string"},
                        "steps": {"type": "array", "items": {"type": "object"}},
                        "dry_run": {"type": "boolean", "default": False},
                        "stop_on_error": {"type": "boolean", "default": True},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "recipe",
                "description": "Replayable routines (0 model turns): mode=list | save(name, from_last=N successful batches OR batches=[{actions}], description) | run(name) | show(name) | delete(name). After a task succeeds once, save it; next time just run it.",
                "parameters": {
                    "type": "object",
                    "required": ["mode"],
                    "properties": {
                        "mode": {"type": "string", "enum": ["list", "save", "run", "show", "delete"]},
                        "name": {"type": "string"},
                        "from_last": {"type": "integer", "default": 1},
                        "batches": {"type": "array", "items": {"type": "object"}},
                        "description": {"type": "string"},
                        "allow_fragile": {"type": "boolean", "default": False},
                        "overwrite": {"type": "boolean", "default": False},
                        "dry_run": {"type": "boolean", "default": False},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "clipboard",
                "description": "Inspect or modify Windows clipboard ('info', 'get', 'set') via the interactive daemon.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": ["info", "get", "set"], "default": "info"},
                        "text": {"type": "string"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "folder_open",
                "description": "Open a local folder (or reveal a file with select=True) in Windows Explorer.",
                "parameters": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string"},
                        "select": {"type": "boolean", "default": False},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "guide",
                "description": "Show a high-contrast pulsing highlight ring and translucent speech-bubble callout on screen (click-through, mouse-dodging, closes via 'x' or Esc). Great for teaching/pointing out UI controls without clicking them.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": ["show", "clear", "list"], "default": "show"},
                        "text": {"type": "string"},
                        "title_badge": {"type": "string", "default": "ТУТ!"},
                        "snapshot_id": {"type": "string"},
                        "mark_id": {"type": "integer"},
                        "grid_cell": {"type": "string"},
                        "pixel": {"type": "array", "items": {"type": "integer"}},
                        "title": {"type": "string"},
                        "hwnd": {"type": "integer"},
                        "name": {"type": "string"},
                        "automation_id": {"type": "string"},
                        "control_type": {"type": "string"},
                        "rect": {"type": "array", "items": {"type": "integer"}},
                        "point": {"type": "array", "items": {"type": "integer"}},
                        "items": {"type": "array", "items": {"type": "object"}},
                        "accent": {"type": "string", "enum": ["amber", "cyan", "coral", "green", "violet"], "default": "amber"},
                        "placement": {"type": "string", "enum": ["auto", "top", "bottom", "left", "right"], "default": "auto"},
                        "replace": {"type": "boolean", "default": True},
                        "dismiss_on_click": {"type": "boolean", "default": False},
                        "timeout_sec": {"type": "number", "default": 0.0},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "resume_control",
                "description": "Resume automation after user pressed physical Esc (HTTP 423 PAUSED_BY_USER_ESC). Call ONLY after asking and receiving confirmation from the user.",
                "parameters": {
                    "type": "object",
                    "required": ["pause_id"],
                    "properties": {"pause_id": {"type": "string"}},
                },
            },
        },
    ]


def _type_unicode(
    text: str,
    abort_event: threading.Event | None = None,
    reverify_focus: Callable[[], None] | None = None,
) -> None:
    """Types arbitrary Unicode including >U+FFFF emoji via UTF-16 surrogate pairs."""
    batch_items: list[INPUT] = []

    def flush() -> None:
        if batch_items:
            _send_inputs(*batch_items)
            batch_items.clear()
            time.sleep(0.004)

    n_chars = len(text)
    for idx_ch, ch in enumerate(text):
        if abort_event is not None and abort_event.is_set():
            break
        if ch == "\n":
            flush()
            _press_combo("enter", abort_event=abort_event)
            if reverify_focus is not None and idx_ch + 1 < n_chars:
                time.sleep(0.02)
                reverify_focus()
            continue
        if ch == "\t":
            flush()
            _press_combo("tab", abort_event=abort_event)
            if reverify_focus is not None and idx_ch + 1 < n_chars:
                time.sleep(0.02)
                reverify_focus()
            continue
        if ch == "\r":
            continue
        utf16 = ch.encode("utf-16-le")
        units = struct.unpack(f"<{len(utf16) // 2}H", utf16)
        for u in units:
            batch_items.append(INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(wVk=0, wScan=u, dwFlags=KEYEVENTF_UNICODE))))
            batch_items.append(INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(wVk=0, wScan=u, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))))
        if len(batch_items) >= 48:
            flush()
    if abort_event is None or not abort_event.is_set():
        flush()


def _get_cursor() -> tuple[int, int]:
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def _move_physical_cursor(x: int, y: int) -> None:
    vx = user32.GetSystemMetrics(76)
    vy = user32.GetSystemMetrics(77)
    vw = max(2, user32.GetSystemMetrics(78))
    vh = max(2, user32.GetSystemMetrics(79))
    ax = int(round((x - vx) * 65535.0 / (vw - 1)))
    ay = int(round((y - vy) * 65535.0 / (vh - 1)))
    _send_inputs(
        INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dx=ax, dy=ay, dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK))),
        strict=False,
    )
    user32.SetCursorPos(int(x), int(y))


def _resolve_restore_delay(restore_delay_sec: float | None, default_sec: float) -> float:
    if restore_delay_sec is None:
        return default_sec
    return max(0.0, min(float(restore_delay_sec), MAX_RESTORE_CURSOR_DELAY_SEC))


def _atomic_phantom_click(
    overlay: OverlayEngine,
    x: int,
    y: int,
    button: str = "left",
    clicks: int = 1,
    mods: list[str] | None = None,
    restore_user_cursor: bool = True,
    restore_delay_sec: float | None = None,
) -> None:
    orig_x, orig_y = _get_cursor()
    overlay.set_phantom(x, y, clicked=True, hold_sec=3.5)
    down_flag, up_flag = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }[button]
    mod_vks = [VK_MAP[m.lower()] for m in (mods or [])]
    pressed: list[int] = []
    btn_down = False
    try:
        for m in mod_vks:
            _send_inputs(_vk_input(m, False))
            pressed.append(m)
            time.sleep(0.006)
        _move_physical_cursor(x, y)
        time.sleep(0.020)
        for i in range(max(1, clicks)):
            if overlay.abort_event.is_set():
                break
            _send_inputs(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=down_flag))))
            btn_down = True
            time.sleep(0.022)
            _send_inputs(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=up_flag))))
            btn_down = False
            if i < clicks - 1:
                time.sleep(0.042)
        for m in reversed(pressed):
            if not _release_input_with_retry(_vk_input(m, True), f"mod=0x{m:02X}"):
                raise InputBlockedError(f"input_release_failed: mod=0x{m:02X}")
            time.sleep(0.005)
        pressed.clear()
        if restore_user_cursor:
            delay = _resolve_restore_delay(restore_delay_sec, POST_CLICK_RESTORE_DELAY_SEC)
            if delay > 0.0 and not overlay.abort_event.is_set():
                # Hold cursor on target long enough for Slate (SButton DownAndUp) on secondary displays to commit click
                overlay.abort_event.wait(timeout=delay)
        else:
            time.sleep(POST_CLICK_SETTLE_SEC)
    finally:
        if btn_down:
            _release_input_with_retry(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=up_flag))), f"mouse_{button}_up")
        for m in reversed(pressed):
            _release_input_with_retry(_vk_input(m, True), f"mod=0x{m:02X}")
            time.sleep(0.005)
        if restore_user_cursor and not overlay.abort_event.is_set() and not overlay.user_paused:
            _move_physical_cursor(orig_x, orig_y)


def _hit_test_code(hwnd: int, x: int, y: int) -> int | None:
    result = ULONG_PTR()
    point = (x & 0xFFFF) | ((y & 0xFFFF) << 16)
    if user32.SendMessageTimeoutW(hwnd, WM_NCHITTEST, 0, point, SMTO_ABORTIFHUNG | SMTO_BLOCK, 150, ctypes.byref(result)):
        return ctypes.c_ssize_t(result.value).value
    return None


def _prepare_material_alert_click(overlay: OverlayEngine, hwnd: int, pid: int, x: int, y: int) -> None:
    """Dismiss a lingering Godot menu on neutral chrome before clicking the dialog's client area."""
    if _get_window_text(hwnd) != "Alert!" or win32gui.GetClassName(hwnd) != "Engine":
        return
    owner = int(user32.GetWindow(hwnd, GW_OWNER) or 0)
    if not owner or win32process.GetWindowThreadProcessId(owner)[1] != pid:
        return
    rect = win32gui.GetWindowRect(hwnd)
    left, top, right, _ = rect
    client_point = win32gui.ScreenToClient(hwnd, (x, y))
    _, _, client_width, client_height = win32gui.GetClientRect(hwnd)
    if not (0 <= client_point[0] < client_width and 0 <= client_point[1] < client_height):
        return
    if overlay.abort_event.is_set() or win32gui.GetForegroundWindow() != hwnd:
        raise uia_engine.UiaError("Material Maker dialog is no longer ready for client input")
    client_top = win32gui.ClientToScreen(hwnd, (0, 0))[1]
    caption = ((left + right) // 2, (top + client_top) // 2)
    # HTCAPTION (2) excludes the system menu, resize border and caption buttons.
    if (_hit_test_code(hwnd, *caption) != 2 or
            int(user32.WindowFromPoint(wt.POINT(*caption)) or 0) != hwnd):
        raise uia_engine.UiaError("Material Maker dialog has no verified neutral caption")
    _atomic_phantom_click(overlay, *caption, restore_user_cursor=True, restore_delay_sec=0.06)
    if overlay.abort_event.is_set():
        raise uia_engine.UiaError("Material Maker dialog click interrupted before client input")
    if (not win32gui.IsWindow(hwnd) or win32gui.GetForegroundWindow() != hwnd or
            win32process.GetWindowThreadProcessId(hwnd)[1] != pid or
            win32gui.GetWindowRect(hwnd) != rect or int(user32.GetWindow(hwnd, GW_OWNER) or 0) != owner):
        raise uia_engine.UiaError("Material Maker dialog changed before client input")
    ok, reason = _verify_point_hits_window(x, y, hwnd, pid)
    if not ok or int(user32.WindowFromPoint(wt.POINT(x, y)) or 0) != hwnd:
        raise uia_engine.UiaError(reason or "Material Maker dialog no longer owns the client point")


def _atomic_phantom_scroll(
    overlay: OverlayEngine,
    x: int,
    y: int,
    dy: int = 0,
    dx: int = 0,
    restore_user_cursor: bool = True,
) -> None:
    orig_x, orig_y = _get_cursor()
    overlay.set_phantom(x, y, clicked=False, hold_sec=2.5)
    try:
        _move_physical_cursor(x, y)
        time.sleep(0.008)
        if dy:
            _send_inputs(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(mouseData=int(dy) * 120 & 0xFFFFFFFF, dwFlags=MOUSEEVENTF_WHEEL))))
        if dx:
            _send_inputs(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(mouseData=int(dx) * 120 & 0xFFFFFFFF, dwFlags=MOUSEEVENTF_HWHEEL))))
        time.sleep(0.012)
    finally:
        if restore_user_cursor and not overlay.abort_event.is_set() and not overlay.user_paused:
            _move_physical_cursor(orig_x, orig_y)


def _atomic_phantom_drag(
    overlay: OverlayEngine,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    steps: int = 8,
    duration: float = 0.14,
    mods: list[str] | None = None,
    restore_user_cursor: bool = True,
    deadline: float | None = None,
    restore_delay_sec: float | None = None,
) -> None:
    orig_x, orig_y = _get_cursor()
    mod_vks = [VK_MAP[m.lower()] for m in (mods or [])]
    pressed: list[int] = []
    btn_down = False
    try:
        for m in mod_vks:
            _send_inputs(_vk_input(m, False))
            pressed.append(m)
            time.sleep(0.006)
        overlay.set_phantom(x1, y1, clicked=True, hold_sec=3.0)
        _move_physical_cursor(x1, y1)
        if overlay.abort_event.wait(timeout=0.012):
            return
        _send_inputs(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN))))
        btn_down = True
        n = max(2, min(int(steps), 120))
        dur = max(0.02, min(float(duration), 10.0))
        dt = max(0.005, dur / n)
        for i in range(1, n + 1):
            if overlay.abort_event.is_set():
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
            cx = int(round(x1 + (x2 - x1) * (i / n)))
            cy = int(round(y1 + (y2 - y1) * (i / n)))
            overlay.set_phantom(cx, cy, clicked=False, hold_sec=2.5)
            _move_physical_cursor(cx, cy)
            wait_step = dt if deadline is None else min(dt, max(0.0, deadline - time.monotonic()))
            if wait_step > 0 and overlay.abort_event.wait(timeout=wait_step):
                break
    finally:
        if btn_down:
            _release_input_with_retry(INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP))), "mouse_left_up")
            time.sleep(0.012)
        for m in reversed(pressed):
            _release_input_with_retry(_vk_input(m, True), f"mod=0x{m:02X}")
            time.sleep(0.005)
        if restore_user_cursor and not overlay.abort_event.is_set() and not overlay.user_paused:
            delay = _resolve_restore_delay(restore_delay_sec, POST_DRAG_RESTORE_DELAY_SEC)
            if delay > 0.0 and not overlay.abort_event.is_set():
                overlay.abort_event.wait(timeout=delay)
            if not overlay.abort_event.is_set() and not overlay.user_paused:
                _move_physical_cursor(orig_x, orig_y)


def _quiet_click_hwnd(overlay: OverlayEngine, hwnd: int, screen_x: int, screen_y: int, button: str = "left") -> dict[str, Any]:
    overlay.set_phantom(screen_x, screen_y, clicked=True, hold_sec=3.5)
    pt = wt.POINT(int(screen_x), int(screen_y))
    cur = hwnd
    for _ in range(8):
        cpt = win32gui.ScreenToClient(cur, (pt.x, pt.y))
        child = win32gui.ChildWindowFromPointEx(cur, cpt, win32con.CWP_SKIPINVISIBLE | win32con.CWP_SKIPDISABLED)
        if not child or child == cur:
            break
        cur = child
    cx, cy = win32gui.ScreenToClient(cur, (pt.x, pt.y))
    lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
    if button == "right":
        dn, up, mk = WM_RBUTTONDOWN, WM_RBUTTONUP, 0x0002
    elif button == "middle":
        dn, up, mk = WM_MBUTTONDOWN, WM_MBUTTONUP, 0x0010
    else:
        dn, up, mk = WM_LBUTTONDOWN, WM_LBUTTONUP, 0x0001
    win32gui.PostMessage(cur, WM_MOUSEMOVE, 0, lparam)
    win32gui.PostMessage(cur, dn, mk, lparam)
    time.sleep(0.018)
    win32gui.PostMessage(cur, up, 0, lparam)
    return {"ok": True, "posted": True, "target_hwnd": cur, "class": win32gui.GetClassName(cur), "client": [cx, cy]}


_JPEG_INLINE_LIMIT = 9400
_JPEG_FIT_HINTS: "collections.OrderedDict[tuple[int, int, int, int], tuple[int, int]]" = collections.OrderedDict()
_JPEG_FIT_HINTS_LOCK = threading.Lock()


def _encode_jpeg_fit(img: Image.Image, max_width: int | None, quality: int, inline: bool, prefer_detail: bool = False) -> tuple[bytes, int, int, float]:
    """Encode JPEG; with inline=True guarantee <= 9400 bytes.

    v7.3: predictive sizing (bytes ~ pixel count) + per-geometry hint cache -> usually 1-2 encodes
    instead of up to 7 (measured 42.7 ms -> ~12 ms on a 4K frame), with a guaranteed slow fallback.
    """
    w, h = img.size
    cur = img
    scale = 1.0
    if max_width is not None:
        mw_int = int(max_width)
        if mw_int <= 0:
            raise ValueError(f"max_width must be > 0 (got {mw_int})")
        if w > mw_int:
            scale = w / float(mw_int)
            cur = img.resize((mw_int, max(1, int(round(h / scale)))), Image.Resampling.BOX)

    def enc(im: Image.Image, q: int) -> bytes:
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=q, optimize=False)
        return buf.getvalue()

    def shrink_to(im: Image.Image, nw: int) -> Image.Image:
        nw = max(120, min(int(nw), im.width))
        if nw == im.width:
            return im
        return im.resize((nw, max(1, int(round(im.height * nw / float(im.width))))), Image.Resampling.BOX)

    def shrink_area(im: Image.Image, factor: float) -> Image.Image:
        # Aspect-preserving shrink limited by the LONGEST side (handles narrow-tall frames like 120x2160)
        nw = max(8, int(im.width * factor))
        nh = max(8, int(im.height * factor))
        if nw >= im.width and nh >= im.height:
            return im
        return im.resize((nw, nh), Image.Resampling.BOX)

    q = max(20, min(95, int(quality)))
    # Small UI panels often fit at native resolution even when the previous frame needed shrinking.
    if prefer_detail and inline and cur.width * cur.height <= 640_000:
        detail = enc(cur, min(q, 45))
        if len(detail) <= _JPEG_INLINE_LIMIT:
            return detail, cur.width, cur.height, round(scale, 6)
    hint_key = (w, h, int(max_width or 0), q)
    if inline:
        with _JPEG_FIT_HINTS_LOCK:
            hint = _JPEG_FIT_HINTS.get(hint_key)
        if hint is not None:
            hw, hq = hint
            if hw < cur.width:
                cur = shrink_to(cur, hw)
            q = min(q, hq)
    data = enc(cur, q)

    if inline and len(data) > _JPEG_INLINE_LIMIT:
        for _ in range(4):
            if len(data) <= _JPEG_INLINE_LIMIT:
                break
            ratio = (_JPEG_INLINE_LIMIT * 0.9) / float(len(data))
            q_drop_gain = 1.0
            if q > 40:
                q = max(40, q - 14)
                q_drop_gain = 1.3  # lowering quality alone saves ~25-30% bytes
            factor = max(0.3, min(0.97, (ratio * q_drop_gain) ** 0.5))
            if cur.width <= 120 and q <= 14:
                break
            if cur.width > 120:
                cur = shrink_to(cur, int(cur.width * factor))
            elif q > 14:
                q = max(14, q - 8)
            data = enc(cur, q)
        # Guaranteed fallback (legacy stepwise loop) for pathological high-entropy frames
        for _ in range(20):
            if len(data) <= _JPEG_INLINE_LIMIT:
                break
            if q > 32:
                q = max(32, q - 12)
            elif cur.width > 360:
                cur = shrink_to(cur, max(360, int(cur.width * 0.80)))
            elif q > 14:
                q = max(14, q - 6)
            elif cur.width > 120:
                cur = shrink_to(cur, max(120, int(cur.width * 0.75)))
            elif max(cur.size) > 120:
                cur = shrink_area(cur, 0.75)
            else:
                break
            data = enc(cur, q)

    if inline and len(data) <= _JPEG_INLINE_LIMIT:
        # Remember a slightly larger starting point so simpler frames are not over-shrunk next time
        nxt_w = cur.width if len(data) > _JPEG_INLINE_LIMIT * 0.6 else int(cur.width * 1.12)
        with _JPEG_FIT_HINTS_LOCK:
            _JPEG_FIT_HINTS[hint_key] = (nxt_w, q)
            _JPEG_FIT_HINTS.move_to_end(hint_key)
            while len(_JPEG_FIT_HINTS) > 32:
                _JPEG_FIT_HINTS.popitem(last=False)

    if cur.width != w:
        scale = w / float(cur.width)
    return data, cur.width, cur.height, round(scale, 6)


def _subtract_rect(
    rect: tuple[int, int, int, int],
    occluders: list[tuple[int, int, int, int]],
) -> list[tuple[int, int, int, int]]:
    """Return non-overlapping pieces of `rect` not covered by any rectangle in `occluders`."""
    pieces: list[tuple[int, int, int, int]] = [rect]
    for ol, ot, or_, ob in occluders:
        if not pieces:
            break
        nxt: list[tuple[int, int, int, int]] = []
        for l, t, r, b in pieces:
            if or_ <= l or ol >= r or ob <= t or ot >= b:
                nxt.append((l, t, r, b))
                continue
            if ot > t:
                nxt.append((l, t, r, ot))
            if ob < b:
                nxt.append((l, ob, r, b))
            mid_t = max(t, ot)
            mid_b = min(b, ob)
            if ol > l:
                nxt.append((l, mid_t, ol, mid_b))
            if or_ < r:
                nxt.append((or_, mid_t, r, mid_b))
        pieces = nxt
    return pieces


def _window_is_opaque_occluder(hwnd: int) -> bool:
    try:
        ex = int(win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE))
        if ex & (win32con.WS_EX_TRANSPARENT | win32con.WS_EX_LAYERED):
            return False
    except Exception:
        return False
    return True


def _redact_passwords_in_rect(img: Image.Image, cap_rect: tuple[int, int, int, int]) -> tuple[Image.Image, int, int]:
    """Z-order-aware fail-closed password redaction for screen captures without evicting live UIA snapshots."""
    if UIA is None:
        raise PermissionError("BLOCKED: UIA engine unavailable for password redaction")
    l, t, r, b = cap_rect
    pw_rects: list[tuple[int, int, int, int]] = []
    higher_opaque: list[tuple[int, int, int, int]] = []
    unscanned_masks = 0
    checked = 0
    for winfo in _list_windows():
        if winfo.get("minimized") or winfo.get("cloaked"):
            continue
        wr = winfo.get("rect")
        if not wr or len(wr) != 4:
            continue
        wl, wt_y, wr_x, wb = [int(v) for v in wr]
        if wr_x <= l or wl >= r or wb <= t or wt_y >= b:
            continue
        inter = (max(l, wl), max(t, wt_y), min(r, wr_x), min(b, wb))
        vis_parts = _subtract_rect(inter, higher_opaque)
        if not vis_parts:
            continue
        if _is_forbidden_tracker(winfo.get("title", "")):
            raise PermissionError("BLOCKED: read-only tracker window overlaps screenshot region")
        checked += 1
        if checked > 12:
            pw_rects.extend(vis_parts)
            unscanned_masks += 1
        else:
            try:
                scan = UIA.scan_password_rects(
                    hwnd=int(winfo["hwnd"]),
                    win_rect=(wl, wt_y, wr_x, wb),
                    capture_rect=inter,
                    pid=int(winfo.get("pid") or 0),
                    max_depth=30,
                    timeout_sec=1.2,
                )
                if scan.get("password_scan_complete"):
                    for pr in scan.get("password_rects") or []:
                        pr_t = (int(pr[0]), int(pr[1]), int(pr[2]), int(pr[3]))
                        pw_rects.extend(_subtract_rect(pr_t, higher_opaque))
                else:
                    pw_rects.extend(vis_parts)
                    unscanned_masks += 1
            except uia_engine.UiaBlockedError as ube:
                raise PermissionError(str(ube)) from ube
            except Exception:
                pw_rects.extend(vis_parts)
                unscanned_masks += 1
        if _window_is_opaque_occluder(int(winfo["hwnd"])):
            higher_opaque.append(inter)
    redacted = uia_engine.redact_password_rects(img, cap_rect, pw_rects) if pw_rects else img
    return redacted, len(pw_rects) - unscanned_masks, unscanned_masks


def _capture_screen(display: int | None = None, region: list[int] | None = None, max_width: int | None = 860, quality: int = 58, inline: bool = False) -> tuple[bytes, dict[str, Any]]:
    if max_width is not None and int(max_width) <= 0:
        raise ValueError(f"max_width must be > 0 (got {max_width})")
    if region is not None:
        if not isinstance(region, (list, tuple)) or len(region) != 4:
            raise ValueError("region must be a 4-element list [left, top, right, bottom]")
        l, t, r, b = [int(v) for v in region]
        if r <= l or b <= t:
            raise ValueError(f"Invalid region [{l}, {t}, {r}, {b}]: require left < right and top < bottom")
        if (r - l) * (b - t) > _MAX_SCREENSHOT_PIXELS:
            raise ValueError(f"region area {(r - l) * (b - t)} exceeds maximum {_MAX_SCREENSHOT_PIXELS} pixels")
        vbounds = uia_engine._virtual_screen_bounds()
        clipped = uia_engine._clip_rect((l, t, r, b), vbounds)
        if clipped is None:
            raise ValueError(f"region [{l}, {t}, {r}, {b}] does not intersect virtual screen {list(vbounds)}")
        l, t, r, b = clipped
    else:
        l, t, r, b = _monitor_bounds(display)
        if (r - l) * (b - t) > _MAX_SCREENSHOT_PIXELS:
            raise ValueError(f"display area {(r - l) * (b - t)} exceeds maximum {_MAX_SCREENSHOT_PIXELS} pixels")
    if _any_forbidden_window_overlapping((l, t, r, b)):
        raise PermissionError("BLOCKED: read-only tracker window overlaps screenshot region")
    w, h = max(1, r - l), max(1, b - t)
    img = _grab_screen_roi((l, t, r, b))
    img, pw_count, unscanned_masks = _redact_passwords_in_rect(img, (l, t, r, b))
    data, iw, ih, scale = _encode_jpeg_fit(img, max_width, quality, inline)
    pt = _get_cursor()
    return data, {
        "origin": [l, t],
        "orig_size": [w, h],
        "img_size": [iw, ih],
        "scale": scale,
        "bytes": len(data),
        "redacted_passwords": pw_count,
        "unscanned_window_masks": unscanned_masks,
        "cursor": [pt[0], pt[1]],
        "active_window": _get_window_text(win32gui.GetForegroundWindow()),
    }


def _window_is_responsive(hwnd: int, timeout_ms: int = 350) -> bool:
    """Fast pre-check before PrintWindow so hung windows never stall capture."""
    try:
        if not win32gui.IsWindow(hwnd):
            return False
        if bool(user32.IsHungAppWindow(hwnd)):
            return False
        res = ULONG_PTR(0)
        ok = user32.SendMessageTimeoutW(
            hwnd, WM_NULL, 0, 0, SMTO_ABORTIFHUNG | SMTO_BLOCK, int(timeout_ms), ctypes.byref(res)
        )
        return bool(ok)
    except Exception:
        return False


def _grab_window_printwindow_raw_inproc(hwnd: int) -> tuple[bool, bytes, tuple[int, int, int, int]]:
    """Low-level PrintWindow(PW_RENDERFULLCONTENT) into top-down 32-bit BGRX bytes with strict GDI cleanup."""
    if not win32gui.IsWindow(hwnd):
        return False, b"", (0, 0, 0, 0)
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    rect = (int(l), int(t), int(r), int(b))
    w, h = int(r - l), int(b - t)
    if w <= 0 or h <= 0 or w * h > _MAX_SCREENSHOT_PIXELS:
        return False, b"", rect
    hdc_win = 0
    hdc_mem = 0
    hbmp = 0
    old_bmp = 0
    try:
        hdc_win = user32.GetWindowDC(hwnd)
        if not hdc_win:
            return False, b"", rect
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        if not hdc_mem:
            return False, b"", rect
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        bits = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(hdc_win, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            return False, b"", rect
        old_bmp = gdi32.SelectObject(hdc_mem, hbmp)
        ok = bool(user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT))
        if ok:
            raw = ctypes.string_at(bits.value, w * h * 4)
            return True, raw, rect
        return False, b"", rect
    finally:
        if old_bmp and hdc_mem:
            try:
                gdi32.SelectObject(hdc_mem, old_bmp)
            except Exception:
                pass
        if hbmp:
            try:
                gdi32.DeleteObject(hbmp)
            except Exception:
                pass
        if hdc_mem:
            try:
                gdi32.DeleteDC(hdc_mem)
            except Exception:
                pass
        if hdc_win:
            try:
                user32.ReleaseDC(hwnd, hdc_win)
            except Exception:
                pass


_PW_SHM_SIZE = 40 * 1024 * 1024  # 40 MiB covers >4K 32bpp frames without pipe IPC


def _run_capture_worker() -> None:
    """Isolated child process for PrintWindow with cached DIBSection + shared-memory IPC."""
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    shm: mmap.mmap | None = None
    shm_size = 0
    try:
        if "--shm" in sys.argv:
            si = sys.argv.index("--shm")
            if si + 2 < len(sys.argv):
                shm_tag = sys.argv[si + 1]
                shm_size = int(sys.argv[si + 2])
                if shm_tag and shm_size > 0:
                    shm = mmap.mmap(-1, shm_size, tagname=shm_tag)
    except Exception:
        shm = None
        shm_size = 0

    cache = {"w": 0, "h": 0, "hdc_mem": 0, "hbmp": 0, "old_obj": 0, "bits": 0}

    def _free_cache() -> None:
        if cache["old_obj"] and cache["hdc_mem"]:
            try:
                gdi32.SelectObject(cache["hdc_mem"], cache["old_obj"])
            except Exception:
                pass
        if cache["hbmp"]:
            try:
                gdi32.DeleteObject(cache["hbmp"])
            except Exception:
                pass
        if cache["hdc_mem"]:
            try:
                gdi32.DeleteDC(cache["hdc_mem"])
            except Exception:
                pass
        cache["w"] = 0
        cache["h"] = 0
        cache["hdc_mem"] = 0
        cache["hbmp"] = 0
        cache["old_obj"] = 0
        cache["bits"] = 0

    try:
        while True:
            line = stdin.readline()
            if not line:
                break
            try:
                hwnd = int(line.strip())
            except Exception:
                stdout.write(struct.pack("<6i", 0, 0, 0, 0, 0, 0))
                stdout.flush()
                continue
            ok_code = 0
            raw = b""
            l = t = r = b = 0
            nbytes = 0
            try:
                if win32gui.IsWindow(hwnd):
                    l, t, r, b = win32gui.GetWindowRect(hwnd)
                    l, t, r, b = int(l), int(t), int(r), int(b)
                    w, h = r - l, b - t
                    if w > 0 and h > 0 and w * h <= _MAX_SCREENSHOT_PIXELS:
                        hdc_win = user32.GetWindowDC(hwnd)
                        if hdc_win:
                            try:
                                if cache["w"] != w or cache["h"] != h or not cache["hdc_mem"] or not cache["hbmp"] or not cache["bits"]:
                                    _free_cache()
                                    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
                                    if hdc_mem:
                                        bmi = BITMAPINFOHEADER()
                                        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                                        bmi.biWidth = w
                                        bmi.biHeight = -h
                                        bmi.biPlanes = 1
                                        bmi.biBitCount = 32
                                        bmi.biCompression = 0
                                        bits = ctypes.c_void_p()
                                        hbmp = gdi32.CreateDIBSection(hdc_win, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
                                        if hbmp and bits.value:
                                            old_obj = gdi32.SelectObject(hdc_mem, hbmp)
                                            cache["w"] = w
                                            cache["h"] = h
                                            cache["hdc_mem"] = hdc_mem
                                            cache["hbmp"] = hbmp
                                            cache["old_obj"] = old_obj
                                            cache["bits"] = int(bits.value)
                                        else:
                                            gdi32.DeleteDC(hdc_mem)
                                if cache["hdc_mem"] and cache["bits"]:
                                    if bool(user32.PrintWindow(hwnd, cache["hdc_mem"], PW_RENDERFULLCONTENT)):
                                        gdi32.GdiFlush()
                                        nbytes = w * h * 4
                                        if shm is not None and nbytes <= shm_size:
                                            c_shm = ctypes.c_char.from_buffer(shm)
                                            try:
                                                ctypes.memmove(ctypes.addressof(c_shm), cache["bits"], nbytes)
                                            finally:
                                                del c_shm
                                            ok_code = 2  # payload is in shared memory
                                        else:
                                            raw = ctypes.string_at(cache["bits"], nbytes)
                                            ok_code = 1  # payload follows on pipe
                            finally:
                                user32.ReleaseDC(hwnd, hdc_win)
            except Exception:
                ok_code, raw, l, t, r, b, nbytes = 0, b"", 0, 0, 0, 0, 0
            stdout.write(struct.pack("<6i", ok_code, l, t, r, b, nbytes if ok_code else 0))
            if ok_code == 1 and raw:
                stdout.write(raw)
            stdout.flush()
    finally:
        _free_cache()
        if shm is not None:
            try:
                shm.close()
            except Exception:
                pass


class _PrintWindowWorkerPool:
    """Persistent killable subprocess executor for PrintWindow with hard wall-clock timeout and shared-memory IPC."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._shm: mmap.mmap | None = None
        self._shm_gen: int = 0

    def _close_shm_locked(self) -> None:
        s = self._shm
        self._shm = None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def _kill_proc_locked(self) -> None:
        p = self._proc
        self._proc = None
        if p is not None:
            try:
                p.kill()
            except Exception:
                pass
            try:
                p.wait(timeout=0.5)
            except Exception:
                pass
            for pipe in (p.stdin, p.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
        self._close_shm_locked()

    def _ensure_proc_locked(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._kill_proc_locked()
        self._shm_gen += 1
        tag = f"Local\\FastDesktopPublicPW_{os.getpid()}_{self._shm_gen}"
        cmd = [sys.executable, "-B", str(pathlib.Path(__file__).resolve()), "--capture-worker"]
        try:
            self._shm = mmap.mmap(-1, _PW_SHM_SIZE, tagname=tag)
            cmd.extend(["--shm", tag, str(_PW_SHM_SIZE)])
        except Exception:
            self._shm = None
        flags = 0x08000000  # CREATE_NO_WINDOW
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(HERE),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        return self._proc

    def capture(self, hwnd: int, timeout_sec: float = 3.2, deadline: float | None = None) -> tuple[bool, Image.Image | None, tuple[int, int, int, int]]:
        abs_deadline = deadline if deadline is not None else (time.monotonic() + max(0.5, float(timeout_sec)))
        rem_lock = abs_deadline - time.monotonic()
        if rem_lock <= 0.05 or not self._lock.acquire(timeout=rem_lock):
            try:
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                return False, None, (int(l), int(t), int(r), int(b))
            except Exception:
                return False, None, (0, 0, 0, 0)
        try:
            try:
                proc = self._ensure_proc_locked()
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(f"{int(hwnd)}\n".encode("ascii"))
                proc.stdin.flush()
            except Exception:
                self._kill_proc_locked()
                try:
                    l, t, r, b = win32gui.GetWindowRect(hwnd)
                    return False, None, (int(l), int(t), int(r), int(b))
                except Exception:
                    return False, None, (0, 0, 0, 0)

            res_box: dict[str, Any] = {}
            done = threading.Event()

            def _reader() -> None:
                try:
                    assert proc.stdout is not None
                    hdr = proc.stdout.read(24)
                    if not hdr or len(hdr) != 24:
                        return
                    ok_i, l, t, r, b, nbytes = struct.unpack("<6i", hdr)
                    raw = b""
                    if ok_i == 1 and nbytes > 0:
                        raw = proc.stdout.read(nbytes)
                        if len(raw) != nbytes:
                            ok_i = 0
                            raw = b""
                    res_box["data"] = (ok_i, raw, nbytes, (l, t, r, b))
                except Exception:
                    pass
                finally:
                    done.set()

            rt = threading.Thread(target=_reader, daemon=True)
            rt.start()
            rem_wait = max(0.1, abs_deadline - time.monotonic())
            if not done.wait(timeout=rem_wait):
                # Hung PrintWindow: kill worker immediately to reclaim OS thread & GDI handles
                self._kill_proc_locked()
                rt.join(timeout=0.3)
                try:
                    l, t, r, b = win32gui.GetWindowRect(hwnd)
                    return False, None, (int(l), int(t), int(r), int(b))
                except Exception:
                    return False, None, (0, 0, 0, 0)

            if "data" not in res_box:
                self._kill_proc_locked()
                try:
                    l, t, r, b = win32gui.GetWindowRect(hwnd)
                    return False, None, (int(l), int(t), int(r), int(b))
                except Exception:
                    return False, None, (0, 0, 0, 0)

            ok_i, raw, nbytes, rect = res_box["data"]
            if not ok_i or nbytes <= 0:
                return False, None, rect
            w, h = max(1, rect[2] - rect[0]), max(1, rect[3] - rect[1])
            if nbytes != w * h * 4:
                return False, None, rect
            if ok_i == 2:
                if self._shm is None or nbytes > _PW_SHM_SIZE:
                    return False, None, rect
                mv = memoryview(self._shm)
                try:
                    img = Image.frombytes("RGB", (w, h), mv[:nbytes], "raw", "BGRX", 0, 1)
                finally:
                    mv.release()
                return True, img, rect
            if len(raw) != nbytes:
                return False, None, rect
            img = Image.frombytes("RGB", (w, h), raw, "raw", "BGRX", 0, 1)
            return True, img, rect
        finally:
            self._lock.release()

    def shutdown(self) -> None:
        with self._lock:
            self._kill_proc_locked()


_PW_WORKER = _PrintWindowWorkerPool()


def _grab_window_pil_printwindow(hwnd: int, timeout_sec: float = 3.2) -> tuple[bool, Image.Image | None, tuple[int, int, int, int]]:
    """Bounded, unified-deadline PrintWindow capture (for /quiet_window and /ui_inspect)."""
    deadline = time.monotonic() + max(0.6, float(timeout_sec))
    if not _window_is_responsive(hwnd, timeout_ms=350):
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            return False, None, (int(l), int(t), int(r), int(b))
        except Exception:
            return False, None, (0, 0, 0, 0)
    rem_sem = max(0.05, deadline - time.monotonic())
    if not _PRINTWINDOW_SEM.acquire(timeout=rem_sem):
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            return False, None, (int(l), int(t), int(r), int(b))
        except Exception:
            return False, None, (0, 0, 0, 0)
    try:
        rem_cap = deadline - time.monotonic()
        if rem_cap <= 0.15:
            try:
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                return False, None, (int(l), int(t), int(r), int(b))
            except Exception:
                return False, None, (0, 0, 0, 0)
        return _PW_WORKER.capture(hwnd, timeout_sec=rem_cap, deadline=deadline)
    finally:
        _PRINTWINDOW_SEM.release()


def _capture_window_occluded(hwnd: int, max_width: int | None = 960, quality: int = 62, inline: bool = False) -> tuple[bool, bytes, dict[str, Any]]:
    if max_width is not None and int(max_width) <= 0:
        raise ValueError(f"max_width must be > 0 (got {max_width})")
    ok, img, (l, t, r, b) = _grab_window_pil_printwindow(hwnd)
    if not ok or img is None:
        return False, b"", {
            "hwnd": hwnd,
            "title": _get_window_text(hwnd) if win32gui.IsWindow(hwnd) else "",
            "print_window_ok": False,
            "window_rect": [l, t, r, b],
        }
    if UIA is None:
        raise PermissionError("BLOCKED: UIA engine unavailable for password redaction")
    _proc_name, pid_val = _proc_name_for_hwnd(hwnd)
    live_title = _get_window_text(hwnd) if win32gui.IsWindow(hwnd) else ""
    try:
        scan = UIA.scan_password_rects(
            hwnd=hwnd,
            win_rect=(l, t, r, b),
            capture_rect=(l, t, r, b),
            pid=pid_val,
            max_depth=30,
            timeout_sec=2.5,
        )
    except uia_engine.UiaBlockedError as ube:
        raise PermissionError(str(ube)) from ube
    except uia_engine.UiaError as ue:
        raise PermissionError(f"BLOCKED: password redaction scan failed in quiet_window ({ue})") from ue
    if not scan.get("password_scan_complete"):
        raise PermissionError("BLOCKED: incomplete password redaction scan in quiet_window")
    pw_rects = [tuple(int(v) for v in pr) for pr in (scan.get("password_rects") or [])]
    if pw_rects:
        img = uia_engine.redact_password_rects(img, (l, t, r, b), pw_rects)
    data, iw, ih, scale = _encode_jpeg_fit(img, max_width, quality, inline)
    return True, data, {
        "hwnd": hwnd,
        "title": live_title,
        "print_window_ok": True,
        "window_rect": [l, t, r, b],
        "img_size": [iw, ih],
        "scale": scale,
        "bytes": len(data),
        "redacted_passwords": len(pw_rects),
        "password_scan_complete": True,
    }


def _is_image_mostly_black(img: Image.Image) -> bool:
    """Detect blank/black PrintWindow frames (typical for DX12/Vulkan/OpenGL viewports like UE5/Blender)."""
    try:
        small = img.resize((32, 32), Image.Resampling.BILINEAR).convert("L")
        px = list(small.getdata())
        if not px:
            return True
        bright = sum(1 for v in px if v > 8)
        return bright < max(4, len(px) // 64)
    except Exception:
        return False


def _any_forbidden_window_overlapping(rect: tuple[int, int, int, int], ignore_hwnd: int | None = None) -> bool:
    """Fast lightweight check: return True if any visible non-minimized read-only tracker window overlaps `rect`."""
    hit = [False]
    ign = int(ignore_hwnd) if ignore_hwnd is not None else None

    def _cb(hwnd: int, _: Any) -> bool:
        try:
            if ign is not None and int(hwnd) == ign:
                return True
            if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
                return True
            title = _get_window_text(hwnd)
            if not title or not _is_forbidden_tracker(title):
                return True
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            if r > l + 4 and b > t + 4:
                if uia_engine._clip_rect(rect, (int(l), int(t), int(r), int(b))) is not None:
                    hit[0] = True
                    return False
        except Exception:
            hit[0] = True
            return False
        return True

    try:
        win32gui.EnumWindows(_cb, None)
        return hit[0]
    except Exception:
        # Fail-closed on enumeration error when protecting tracker privacy
        return True


def _find_occluding_foreign_rects(target_hwnd: int, capture_rect: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """Return clipped rects of visible non-overlay foreign windows above `target_hwnd` in Z-order (prevents password leak)."""
    rects: list[tuple[int, int, int, int]] = []
    try:
        _, tgt_pid = win32process.GetWindowThreadProcessId(int(target_hwnd))
        cur = int(user32.GetWindow(int(target_hwnd), GW_HWNDPREV) or 0)
        steps = 0
        while cur and steps < 96:
            steps += 1
            try:
                if win32gui.IsWindowVisible(cur) and not win32gui.IsIconic(cur) and not _is_window_cloaked(cur):
                    cls = win32gui.GetClassName(cur) or ""
                    if cls not in ("FastDesktopDaemonOverlayV6", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW"):
                        _, cpid = win32process.GetWindowThreadProcessId(cur)
                        if int(cpid) != int(tgt_pid) and not _is_owned_by_window(cur, target_hwnd):
                            wr = tuple(int(v) for v in win32gui.GetWindowRect(cur))
                            if wr[2] > wr[0] + 4 and wr[3] > wr[1] + 4:
                                ov = uia_engine._clip_rect(capture_rect, wr)
                                if ov is not None:
                                    rects.append(ov)
            except Exception:
                pass
            cur = int(user32.GetWindow(cur, GW_HWNDPREV) or 0)
    except Exception:
        pass
    return rects


def _is_owned_by_window(popup_root_hwnd: int, owner_hwnd: int) -> bool:
    """Return True iff `owner_hwnd` is in the Win32 GW_OWNER chain of `popup_root_hwnd`."""
    cur = int(popup_root_hwnd)
    target = int(owner_hwnd)
    seen: set[int] = set()
    for _ in range(8):
        if not cur or cur in seen:
            return False
        seen.add(cur)
        ow = int(user32.GetWindow(cur, GW_OWNER) or 0)
        if not ow:
            return False
        ow_root = int(user32.GetAncestor(ow, GA_ROOT) or ow)
        if ow == target or ow_root == target:
            return True
        cur = ow_root
    return False


def _check_foreground_not_tracker() -> str | None:
    fg = int(win32gui.GetForegroundWindow() or 0)
    if not fg:
        return None
    title = _get_window_text(fg)
    if _is_forbidden_tracker(title):
        return "BLOCKED: active foreground window is a read-only tracker"
    return None


def _check_point_not_tracker(tx: int, ty: int) -> str | None:
    hit = int(user32.WindowFromPoint(wt.POINT(int(tx), int(ty))) or 0)
    if not hit:
        return None
    root_hit = int(user32.GetAncestor(hit, GA_ROOT) or hit)
    title = _get_window_text(root_hit)
    if _is_forbidden_tracker(title):
        return "BLOCKED: read-only tracker window is under target point"
    return None


def _verify_point_hits_window(tx: int, ty: int, target_hwnd: int, target_pid: int | None = None) -> tuple[bool, str | None]:
    """Verify screen point (tx, ty) is inside virtual screen and actually lands on target_hwnd (or its owned popup)."""
    vl, vt, vr, vb = uia_engine._virtual_screen_bounds()
    if not (vl <= tx < vr and vt <= ty < vb):
        return False, f"click point ({tx},{ty}) outside virtual screen [{vl},{vt},{vr},{vb})"
    if not win32gui.IsWindow(target_hwnd):
        return False, f"target window hwnd={target_hwnd} no longer exists"
    tgt_title = _get_window_text(target_hwnd)
    if _is_forbidden_tracker(tgt_title):
        return False, "BLOCKED: read-only tracker window interaction is forbidden"
    hit = int(user32.WindowFromPoint(wt.POINT(int(tx), int(ty))) or 0)
    if not hit:
        return False, f"WindowFromPoint({tx},{ty}) returned NULL"
    root_hit = int(user32.GetAncestor(hit, GA_ROOT) or hit)
    hit_title = _get_window_text(root_hit)
    if _is_forbidden_tracker(hit_title):
        return False, "BLOCKED: read-only tracker window is under click point"
    if root_hit == int(target_hwnd):
        return True, None
    # Allow ONLY popups/dropdowns with a verified GW_OWNER chain back to target_hwnd (and same PID, non-tracker)
    if _is_owned_by_window(root_hit, target_hwnd):
        if target_pid is None:
            return True, None
        try:
            _, hit_pid = win32process.GetWindowThreadProcessId(root_hit)
            if int(hit_pid) == int(target_pid):
                return True, None
        except Exception:
            pass
    return False, f"click point ({tx},{ty}) is occluded by another window hwnd={root_hit} ({hit_title[:48]!r})"


def _capture_window_for_inspect(
    hwnd: int,
    process: str,
    win_rect: tuple[int, int, int, int],
    capture_mode: str = "auto",
) -> tuple[Image.Image | None, tuple[int, int, int, int], str, bool]:
    """Capture target window RGB image + exact screen capture_rect + (method, capture_ok).

    Security: NEVER uses ImageGrab on a background window in `auto` mode, and refuses ImageGrab
    if a visible read-only tracker window overlaps the capture rectangle.
    """
    mode = (capture_mode or "auto").strip().lower()
    if mode not in ("auto", "screen", "quiet"):
        mode = "auto"

    if _is_forbidden_tracker(_get_window_text(hwnd)):
        return None, win_rect, "blocked_tracker", False

    vbounds = uia_engine._virtual_screen_bounds()
    screen_rect = uia_engine._clip_rect(win_rect, vbounds) or win_rect
    is_fg = int(win32gui.GetForegroundWindow()) == int(hwnd)
    # In `auto`, only use screen capture when target window is actually foreground!
    prefer_screen = (mode == "screen") or (mode == "auto" and is_fg)

    if prefer_screen:
        if not _any_forbidden_window_overlapping(screen_rect, ignore_hwnd=hwnd):
            try:
                img = _grab_screen_roi(screen_rect)
                if _is_forbidden_tracker(_get_window_text(hwnd)):
                    return None, screen_rect, "blocked_tracker", False
                return img, screen_rect, "screen", True
            except Exception:
                if mode == "screen":
                    return None, screen_rect, "screen_failed", False
        elif mode == "screen":
            return None, screen_rect, "blocked_tracker_overlap", False

    ok, pw_img, pw_rect = _grab_window_pil_printwindow(hwnd)
    if _is_forbidden_tracker(_get_window_text(hwnd)):
        return None, pw_rect, "blocked_tracker", False
    if ok and pw_img is not None:
        if not _is_image_mostly_black(pw_img):
            return pw_img, pw_rect, "quiet", True
        # PrintWindow returned a black frame (typical for DX12/Vulkan/OpenGL like UE5/Blender)
        if mode == "quiet":
            return None, pw_rect, "quiet_blank", False

    # Only fall back to ROI capture if window is actually foreground AND no tracker overlaps it
    if mode != "quiet" and is_fg and not _any_forbidden_window_overlapping(screen_rect, ignore_hwnd=hwnd):
        try:
            img = _grab_screen_roi(screen_rect)
            if _is_forbidden_tracker(_get_window_text(hwnd)):
                return None, screen_rect, "blocked_tracker", False
            return img, screen_rect, "screen_fallback", True
        except Exception:
            pass
    return None, pw_rect, ("quiet_blank" if ok else "failed"), False


def _proc_name_for_hwnd(hwnd: int) -> tuple[str, int]:
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        h = kernel32.OpenProcess(0x1000, False, pid)
        if not h:
            return "", int(pid)
        try:
            buf = ctypes.create_unicode_buffer(260)
            sz = wt.DWORD(260)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                return pathlib.Path(buf.value).stem, int(pid)
        finally:
            kernel32.CloseHandle(h)
        return "", int(pid)
    except Exception:
        return "", 0


def _list_windows(mons_with_hmon: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    mons_ref = mons_with_hmon if mons_with_hmon is not None else _list_monitors(include_hmon=True)
    out = []
    def cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = _get_window_text(hwnd)
            if not title:
                return True
            iconic = bool(win32gui.IsIconic(hwnd))
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            if not iconic and (r - l < 50 or b - t < 50):
                return True
            proc, pid = _proc_name_for_hwnd(hwnd)
            out.append({
                "hwnd": int(hwnd),
                "pid": pid,
                "title": title,
                "rect": [l, t, r, b],
                "monitor": _monitor_index_for_hwnd(int(hwnd), mons_ref),
                "minimized": iconic,
                "cloaked": _is_window_cloaked(hwnd),
                "process": proc,
            })
        except Exception:
            pass
        return True
    win32gui.EnumWindows(cb, None)
    return out


VALID_MATCH_MODES = frozenset({"substring", "exact", "figma_file"})


class WindowMatchError(RuntimeError):
    pass


def _validate_match_mode(match_mode: str | None) -> str:
    mode = (match_mode or "substring").strip().lower()
    if mode not in VALID_MATCH_MODES:
        raise WindowMatchError(f"Invalid match_mode={match_mode!r}; expected substring|exact|figma_file")
    return mode


_TITLE_DASH_RE = re.compile(r"[\u2010-\u2015\u2212]")
_TITLE_WS_RE = re.compile(r"\s+")


def _normalize_title(text: str | None) -> str:
    """Normalize Unicode window title for reliable Cyrillic/Latin matching (NFKC + strip Cf + collapse spaces + casefold)."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    cleaned = "".join(ch for ch in raw if unicodedata.category(ch) != "Cf")
    return _TITLE_WS_RE.sub(" ", cleaned).strip().casefold()


def _normalize_title_loose(text: str | None) -> str:
    """Looser normalization for substring search (normalizes dashes and Cyrillic ё -> е)."""
    norm = _normalize_title(text)
    norm = _TITLE_DASH_RE.sub("-", norm)
    return norm.replace("ё", "е")


def _title_matches(win_title: str, needle: str, match_mode: str = "substring") -> bool:
    mode = _validate_match_mode(match_mode)
    wt_norm = _normalize_title(win_title)
    nd_norm = _normalize_title(needle)
    if not wt_norm or not nd_norm:
        return False
    if mode == "exact":
        return wt_norm == nd_norm
    if mode == "figma_file":
        return wt_norm in (
            f"{nd_norm} \u2013 figma",
            f"{nd_norm} \u2014 figma",
            f"{nd_norm} - figma",
            nd_norm,
        )
    if nd_norm in wt_norm:
        return True
    return _normalize_title_loose(needle) in _normalize_title_loose(win_title)


def _inspect_hwnd_direct(hwnd: int) -> dict[str, Any] | None:
    """Fast O(1) lookup for an explicit HWND without enumerating all top-level windows."""
    h = int(hwnd)
    if not h or not win32gui.IsWindow(h):
        return None
    try:
        if not win32gui.IsWindowVisible(h):
            return None
        title = _get_window_text(h)
        iconic = bool(win32gui.IsIconic(h))
        l, t, r, b = win32gui.GetWindowRect(h)
        proc, pid = _proc_name_for_hwnd(h)
        return {
            "hwnd": h,
            "pid": pid,
            "title": title,
            "rect": [int(l), int(t), int(r), int(b)],
            "minimized": iconic,
            "cloaked": _is_window_cloaked(h),
            "process": proc,
        }
    except Exception:
        return None


def _pick_best_window_match(matches: list[dict[str, Any]]) -> dict[str, Any]:
    """Prefer real interactive windows over cloaked/hidden UWP core-window twins (e.g. SystemSettings vs ApplicationFrameHost)."""
    fg = int(win32gui.GetForegroundWindow() or 0)
    non_cloaked = [w for w in matches if not w.get("cloaked")]
    pool = non_cloaked or matches

    # Only prioritize ApplicationFrameHost when an actual UWP twin pair exists
    # (same normalized title on both an ApplicationFrameHost window and another process / cloaked twin).
    uwp_titles = {
        _normalize_title(w.get("title"))
        for w in matches
        if (w.get("process") or "").lower() == "applicationframehost"
    }
    has_confirmed_uwp_twin = any(
        (w.get("process") or "").lower() != "applicationframehost"
        and _normalize_title(w.get("title")) in uwp_titles
        and (w.get("cloaked") or _normalize_title(w.get("title")) != "")
        for w in matches
    )
    if has_confirmed_uwp_twin:
        def _rank(w: dict[str, Any]) -> tuple[int, int, int, int]:
            cloaked = 1 if w.get("cloaked") else 0
            is_fg = 0 if int(w["hwnd"]) == fg else 1
            is_uwp_host = 0 if (w.get("process") or "").lower() == "applicationframehost" else 1
            r = w.get("rect") or [0, 0, 0, 0]
            area = max(0, (r[2] - r[0]) * (r[3] - r[1]))
            # Non-cloaked first; if another non-twin window is actively foreground, let foreground win unless cloaked
            return (cloaked, is_uwp_host, is_fg, -area)
        # If the active foreground window is a non-cloaked non-twin regular window, keep foreground
        fg_win = next((w for w in pool if int(w["hwnd"]) == fg), None)
        if fg_win is not None and _normalize_title(fg_win.get("title")) not in uwp_titles:
            return fg_win
        return min(matches, key=_rank)

    for w in pool:
        if int(w["hwnd"]) == fg:
            return w
    return pool[0]


def _find_window(
    title_sub: str | None = None,
    hwnd: int | None = None,
    match_mode: str = "substring",
    process: str | None = None,
    strict_unique: bool = False,
) -> dict[str, Any] | None:
    mode = _validate_match_mode(match_mode)
    if hwnd is not None:
        return _inspect_hwnd_direct(int(hwnd))
    proc_filter = _normalize_title_loose(process) if process else ""
    if proc_filter.endswith("exe") and (process or "").strip().lower().endswith(".exe"):
        proc_filter = _normalize_title_loose((process or "").strip()[:-4])
    if not title_sub and not proc_filter:
        return None
    wins = _list_windows()
    if proc_filter:
        wins = [w for w in wins if _normalize_title_loose(w.get("process")) == proc_filter]
        if not wins:
            return None
        if not title_sub:
            for only_visible in (True, False):
                pool = [w for w in wins if (not only_visible or not w["minimized"]) and not w.get("cloaked")]
                if len(pool) == 1:
                    return pool[0]
                if len(pool) > 1:
                    if strict_unique:
                        raise WindowMatchError(f"AMBIGUOUS_WINDOW: {len(pool)} windows belong to process {process!r}")
                    return _pick_best_window_match(pool)
            return _pick_best_window_match(wins)
    for only_visible in (True, False):
        matches = [
            w for w in wins
            if (not only_visible or not w["minimized"])
            and _title_matches(w["title"], str(title_sub), mode)
            and (mode != "figma_file" or "figma" in _normalize_title(w.get("process")) or "figma" in _normalize_title(w["title"]))
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            if mode == "figma_file" or strict_unique:
                raise WindowMatchError(f"AMBIGUOUS_WINDOW: {len(matches)} windows match {title_sub!r}")
            return _pick_best_window_match(matches)
    if mode == "substring" and not proc_filter and title_sub:
        needle = _normalize_title_loose(title_sub)
        if needle:
            pmatches = [w for w in wins if needle in _normalize_title_loose(w.get("process"))]
            if pmatches:
                return _pick_best_window_match(pmatches)
    return None


def _focus_window(
    title_sub: str | None = None,
    hwnd: int | None = None,
    match_mode: str = "substring",
    process: str | None = None,
    strict_unique: bool = False,
) -> dict[str, Any]:
    try:
        match = _find_window(title_sub=title_sub, hwnd=hwnd, match_mode=match_mode, process=process, strict_unique=strict_unique)
    except WindowMatchError as e:
        return {"ok": False, "error": str(e)}
    if not match:
        return {"ok": False, "error": f"No visible window matching {title_sub or process or hwnd!r}"}
    if _is_forbidden_tracker(match["title"]):
        return {"ok": False, "error": "BLOCKED: read-only tracker window interaction is forbidden"}
    thwnd = match["hwnd"]
    if win32gui.IsIconic(thwnd):
        win32gui.ShowWindow(thwnd, win32con.SW_RESTORE)
        time.sleep(0.08)
    fg = win32gui.GetForegroundWindow()
    fg_tid = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
    cur_tid = kernel32.GetCurrentThreadId()
    target_tid = win32process.GetWindowThreadProcessId(thwnd)[0]
    att_fg = att_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            att_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid:
            att_tgt = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
        win32gui.BringWindowToTop(thwnd)
        win32gui.SetForegroundWindow(thwnd)
    except Exception:
        _send_inputs(_vk_input(0x12, False), _vk_input(0x12, True), strict=False)
        time.sleep(0.015)
        try:
            win32gui.SetForegroundWindow(thwnd)
        except Exception:
            pass
    finally:
        if att_tgt:
            user32.AttachThreadInput(cur_tid, target_tid, False)
        if att_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
    time.sleep(0.03)
    fg_now = win32gui.GetForegroundWindow()
    active = _get_window_text(fg_now)
    ok = (int(fg_now) == thwnd)
    return {
        "ok": ok,
        "hwnd": thwnd,
        "fg_hwnd": int(fg_now),
        "title": match["title"],
        "process": match.get("process", ""),
        "rect": list(win32gui.GetWindowRect(thwnd)),
        "active_title": active,
    }


def _clipboard_set_hdrop(resolved_paths: list[str]) -> None:
    """Populate Windows clipboard CF_HDROP using canonical GlobalAlloc(GMEM_MOVEABLE|GMEM_ZEROINIT)."""
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    body = ("\x00".join(resolved_paths) + "\x00\x00").encode("utf-16le")
    payload = header + body
    GMEM_MOVEABLE = 0x0002
    GMEM_ZEROINIT = 0x0040
    kernel32.GlobalAlloc.argtypes = (wt.UINT, ctypes.c_size_t)
    kernel32.GlobalAlloc.restype = wt.HGLOBAL
    kernel32.GlobalLock.argtypes = (wt.HGLOBAL,)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = (wt.HGLOBAL,)
    kernel32.GlobalUnlock.restype = wt.BOOL
    kernel32.GlobalFree.argtypes = (wt.HGLOBAL,)
    kernel32.GlobalFree.restype = wt.HGLOBAL
    user32.SetClipboardData.argtypes = (wt.UINT, wt.HANDLE)
    user32.SetClipboardData.restype = wt.HANDLE

    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(payload))
    if not hmem:
        raise OSError("GlobalAlloc failed for CF_HDROP")
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        raise OSError("GlobalLock failed for CF_HDROP")
    try:
        ctypes.memmove(ptr, payload, len(payload))
    finally:
        kernel32.GlobalUnlock(hmem)
    win32clipboard.EmptyClipboard()
    res = user32.SetClipboardData(win32con.CF_HDROP, hmem)
    if not res:
        kernel32.GlobalFree(hmem)
        raise OSError("SetClipboardData(CF_HDROP) failed")


def _clipboard_op(mode: str = "info", text: str | None = None, paths: list[str] | None = None) -> dict[str, Any]:
    resolved_files: list[str] = []
    if mode == "set_files":
        if not isinstance(paths, (list, tuple)) or not (1 <= len(paths) <= 10):
            return {"ok": False, "error": "clipboard set_files requires 1..10 local file paths"}
        for raw_p in paths:
            rp, err = _resolve_validated_local_path(str(raw_p))
            if err is not None or rp is None:
                return {"ok": False, "error": err or f"Invalid file path: {raw_p!r}"}
            if not rp.exists() or not rp.is_file():
                return {"ok": False, "error": f"File not found or not a regular file: {rp}"}
            resolved_files.append(str(rp))
    for _ in range(8):
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:
            time.sleep(0.02)
    else:
        return {
            "ok": False,
            "seq": int(user32.GetClipboardSequenceNumber()),
            "owner_hwnd": int(user32.GetClipboardOwner() or 0),
            "busy": True,
            "has_figmeta": False,
            "html_len": 0,
        }
    try:
        if mode == "get":
            val = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT) if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT) else None
            seq_after = int(user32.GetClipboardSequenceNumber())
            owner_hwnd = int(user32.GetClipboardOwner() or 0)
            return {"ok": True, "seq": seq_after, "owner_hwnd": owner_hwnd, "text": val}
        if mode == "set":
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(text or "", win32con.CF_UNICODETEXT)
            return {
                "ok": True,
                "seq": int(user32.GetClipboardSequenceNumber()),
                "owner_hwnd": int(user32.GetClipboardOwner() or 0),
                "len": len(text or ""),
            }
        if mode == "set_files":
            _clipboard_set_hdrop(resolved_files)
            return {
                "ok": True,
                "seq": int(user32.GetClipboardSequenceNumber()),
                "owner_hwnd": int(user32.GetClipboardOwner() or 0),
                "files": resolved_files,
                "count": len(resolved_files),
            }
        fmts, fmt, html_fmt = [], 0, None
        while True:
            fmt = win32clipboard.EnumClipboardFormats(fmt)
            if not fmt:
                break
            try:
                name = win32clipboard.GetClipboardFormatName(fmt)
            except Exception:
                name = f"std:{fmt}"
            fmts.append(name)
            if name == "HTML Format":
                html_fmt = fmt
        has_figmeta, html_len, figmeta_sha256 = False, 0, None
        if html_fmt:
            raw = win32clipboard.GetClipboardData(html_fmt)
            if isinstance(raw, bytes):
                html_len = len(raw)
                has_figmeta = b"figmeta" in raw
                if has_figmeta:
                    figmeta_sha256 = hashlib.sha256(raw).hexdigest()[:16]
            elif isinstance(raw, str):
                html_len = len(raw)
                has_figmeta = "figmeta" in raw
                if has_figmeta:
                    figmeta_sha256 = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
        txt = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)[:160] if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT) else None
        has_files = bool(win32clipboard.IsClipboardFormatAvailable(win32con.CF_HDROP))
        file_count = 0
        if has_files:
            try:
                fl = win32clipboard.GetClipboardData(win32con.CF_HDROP)
                file_count = len(fl) if fl else 0
            except Exception:
                file_count = 0
        # Capture sequence number & owner AFTER reading formats (handles Windows delayed rendering cleanly)
        seq_after = int(user32.GetClipboardSequenceNumber())
        owner_hwnd = int(user32.GetClipboardOwner() or 0)
        return {
            "ok": True,
            "seq": seq_after,
            "owner_hwnd": owner_hwnd,
            "busy": False,
            "formats": fmts,
            "has_figmeta": has_figmeta,
            "html_len": html_len,
            "figmeta_sha256": figmeta_sha256,
            "has_files": has_files,
            "file_count": file_count,
            "text_preview": txt,
        }
    finally:
        win32clipboard.CloseClipboard()


# ==============================================================================
# Universal System Verbs (v6.1): desktop_find & folder_open
# ==============================================================================
_FIND_DEFAULT_ROOTS = tuple(str(pathlib.Path.home() / name) for name in ("Desktop", "Downloads"))
_FIND_SKIP_DIRS: frozenset[str] = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache",
    ".pytest_cache", "$recycle.bin", "system volume information", ".next", "dist", "build",
})
_FORBIDDEN_LOCAL_PREFIXES: tuple[str, ...] = (
    "c:\\windows",
)


def _validate_local_fs_path(raw: str) -> tuple[pathlib.Path | None, str | None]:
    """Validate strictly local Windows drive path BEFORE any filesystem syscall (blocks URLs, UNC, device paths)."""
    s = (raw or "").strip()
    if not s:
        return None, "path is empty"
    low = s.lower()
    if _is_forbidden_tracker(s):
        return None, "BLOCKED: read-only tracker path is forbidden"
    if low.startswith(("http://", "https://", "file://", "ftp://", "\\\\", "//")):
        return None, "BLOCKED: only local drive paths (e.g. C:\\...) are allowed; UNC/URL paths are forbidden"
    expanded = os.path.expandvars(os.path.expanduser(s))
    if expanded.startswith(("\\\\", "//")):
        return None, "BLOCKED: UNC/device paths are forbidden"
    if len(expanded) < 3 or not (expanded[0].isalpha() and expanded[1] == ":" and expanded[2] in ("\\", "/")):
        return None, f"BLOCKED: expected absolute local drive path (e.g. C:\\...), got {raw!r}"
    norm = os.path.normpath(expanded)
    norm_low = norm.lower()
    for forb in _FORBIDDEN_LOCAL_PREFIXES:
        if norm_low == forb or norm_low.startswith(forb + "\\"):
            return None, f"BLOCKED: system path {norm!r} is forbidden"
    try:
        return pathlib.Path(norm), None
    except Exception as e:
        return None, f"Invalid path: {e}"


def _resolve_validated_local_path(raw: str) -> tuple[pathlib.Path | None, str | None]:
    """Validate raw path BEFORE resolve(), then re-validate resolved target (blocks symlinks/junctions to UNC/Windows)."""
    vp, err = _validate_local_fs_path(raw)
    if err is not None or vp is None:
        return None, err
    try:
        resolved = vp.resolve()
    except Exception as e:
        return None, f"Invalid path: {e}"
    vp2, err2 = _validate_local_fs_path(str(resolved))
    if err2 is not None or vp2 is None:
        return None, err2
    return resolved, None


def _desktop_find(
    query: str,
    roots: list[str] | None = None,
    kind: str = "any",
    limit: int = 30,
    max_sec: float = 3.5,
) -> dict[str, Any]:
    """Fast non-intrusive local filesystem search (never touches window focus or Explorer)."""
    t0 = time.monotonic()
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "query is empty", "items": []}
    q_low = q.lower()
    q_tokens = [tok for tok in q_low.split() if tok]
    kind_norm = (kind or "any").strip().lower()
    if kind_norm not in ("any", "file", "dir"):
        return {"ok": False, "error": f"Invalid kind={kind!r}; expected any|file|dir", "items": []}
    lim = max(1, min(int(limit), 200))

    deadline = t0 + max(0.3, min(float(max_sec), 10.0))
    raw_roots = list(roots) if roots else list(_FIND_DEFAULT_ROOTS)
    if len(raw_roots) > 16:
        return {"ok": False, "error": "Too many search roots (max 16)", "items": []}
    resolved_roots: list[pathlib.Path] = []
    seen_roots: set[str] = set()
    truncated = False
    for r in raw_roots:
        if time.monotonic() >= deadline:
            truncated = True
            break
        p, err = _resolve_validated_local_path(str(r))
        if err is not None or p is None:
            if roots:
                return {"ok": False, "error": err or "Invalid root", "items": []}
            continue
        try:
            key = str(p).lower()
            if p.is_dir() and key not in seen_roots:
                seen_roots.add(key)
                resolved_roots.append(p)
        except Exception:
            continue

    if not resolved_roots:
        return {"ok": False, "error": "No existing local search roots", "items": []}

    matches: list[tuple[int, float, dict[str, Any]]] = []
    seen_paths: set[str] = set()
    visited_dirs: set[str] = set()
    scanned = 0
    max_scan = 80_000

    def score_entry(name_low: str, full_low: str) -> int | None:
        if q_low == name_low:
            return 0
        if name_low.startswith(q_low):
            return 1
        if q_low in name_low:
            return 2
        if len(q_tokens) > 1 and all(tok in name_low for tok in q_tokens):
            return 3
        if q_low in full_low:
            return 4
        if len(q_tokens) > 1 and all(tok in full_low for tok in q_tokens):
            return 5
        return None

    for root in resolved_roots:
        stack: list[str] = [str(root)]
        while stack:
            if time.monotonic() >= deadline or scanned >= max_scan:
                truncated = True
                break
            cur = stack.pop()
            cur_key = cur.lower()
            if cur_key in visited_dirs:
                continue
            visited_dirs.add(cur_key)
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        scanned += 1
                        if scanned >= max_scan or (scanned & 255 == 0 and time.monotonic() >= deadline):
                            truncated = True
                            break
                        name = entry.name
                        name_low = name.lower()
                        try:
                            if entry.is_symlink():
                                continue
                            st = entry.stat(follow_symlinks=False)
                            # Skip Windows reparse points (junctions / symlinks) so forbidden trees cannot be entered
                            if int(getattr(st, "st_file_attributes", 0)) & 0x0400:
                                continue
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            continue
                        if is_dir and name_low in _FIND_SKIP_DIRS:
                            continue
                        full_path = entry.path
                        # Validate every child path against forbidden prefixes & tracker rules before descending/returning
                        _, child_err = _validate_local_fs_path(full_path)
                        if child_err is not None:
                            continue
                        if is_dir and full_path.lower() not in visited_dirs:
                            stack.append(full_path)
                        if (kind_norm == "file" and is_dir) or (kind_norm == "dir" and not is_dir):
                            continue
                        sc = score_entry(name_low, full_path.lower())
                        if sc is None:
                            continue
                        pk = full_path.lower()
                        if pk in seen_paths:
                            continue
                        seen_paths.add(pk)
                        size = 0 if is_dir else int(st.st_size)
                        mtime = float(st.st_mtime)
                        matches.append((
                            sc,
                            -mtime,
                            {
                                "path": full_path,
                                "name": name,
                                "kind": "dir" if is_dir else "file",
                                "size": size,
                                "mtime": round(mtime, 2),
                            },
                        ))
            except OSError:
                continue

    matches.sort(key=lambda item: (item[0], item[1], len(item[2]["path"])))
    items = [m[2] for m in matches[:lim]]
    return {
        "ok": True,
        "query": q,
        "kind": kind_norm,
        "roots": [str(r) for r in resolved_roots],
        "count": len(items),
        "total_matched": len(matches),
        "scanned": scanned,
        "truncated": truncated or len(matches) > lim,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "items": items,
    }


def _folder_open(path_str: str, select: bool = False) -> dict[str, Any]:
    """Open a local folder (or select a file) in Windows Explorer ONLY on explicit request."""
    p, err = _resolve_validated_local_path(path_str)
    if err is not None or p is None:
        return {"ok": False, "error": err or "Invalid path"}
    if not p.exists():
        return {"ok": False, "error": f"Path does not exist: {p}"}
    is_file = p.is_file()
    do_select = bool(select or is_file)
    DETACHED = 0x00000008 | 0x00000200
    if do_select:
        subprocess.Popen(["explorer.exe", f"/select,{str(p)}"], creationflags=DETACHED, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen(["explorer.exe", str(p)], creationflags=DETACHED, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "opened": str(p), "is_file": is_file, "selected": do_select}


# ==============================================================================
# HTTP + UDP Servers
# ==============================================================================
OVERLAY: OverlayEngine | None = None
UIA: uia_engine.UiaEngine | None = None
GUIDE: guide_mod.GuideOverlayManager | None = None




class _ThreadedHTTP(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass: type[http.server.BaseHTTPRequestHandler]) -> None:
        self._worker_sem = threading.BoundedSemaphore(_MAX_HTTP_WORKERS)
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._worker_sem.acquire(timeout=0.2):
            try:
                body = b'{"ok": false, "error": "server busy (max concurrent HTTP handlers reached)"}'
                hdr = (
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                )
                request.settimeout(1.0)
                request.sendall(hdr + body)
            except Exception:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._worker_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_sem.release()


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15.0

    def log_message(self, *_args) -> None:
        return

    def _reply(self, obj: Any, code: int = 200, close: bool = False) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        if close or code in (401, 403, 500):
            self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close" if self.close_connection else "keep-alive")
        self.end_headers()
        self.wfile.write(body)

    def _check_security(self, require_token: bool) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if (self.request_version == "HTTP/1.1" and not host) or (host and host not in ALLOWED_HOSTS):
            self._reply({"ok": False, "error": "forbidden host"}, 403)
            return False
        if self.headers.get("Origin"):
            self._reply({"ok": False, "error": "cross-origin browser requests forbidden"}, 403)
            return False
        if require_token:
            tok = (self.headers.get("X-FastDesktop-Token") or "").strip()
            if not tok:
                auth = (self.headers.get("Authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    tok = auth[7:].strip()
            if not API_TOKEN or not secrets.compare_digest(tok, API_TOKEN):
                self._reply({"ok": False, "error": "unauthorized: missing or invalid X-FastDesktop-Token"}, 401)
                return False
        return True

    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlsplit(self.path)
        clean_path = parsed_url.path
        require_tok = (clean_path != "/health")
        if not self._check_security(require_token=require_tok):
            return
        if clean_path == "/health":
            lease_owner = None
            lease_rem = 0.0
            ov_snap: dict[str, Any] = {
                "hooks_ok": False, "hooks_active": False, "control_owner": None,
                "user_paused": False, "pause_id": None, "phase": None, "text": None, "hud_operator": None,
            }
            if OVERLAY:
                with OVERLAY.lock:
                    OVERLAY._prune_lease_locked()
                    lease_owner = OVERLAY.lease_owner
                    lease_rem = round(max(0.0, OVERLAY.lease_expires_at - time.monotonic()), 2) if OVERLAY.lease_id else 0.0
                    ov_snap = {
                        "hooks_ok": OVERLAY.hooks_ok,
                        "hooks_active": OVERLAY.hooks_active,
                        "control_owner": OVERLAY.control_owner,
                        "user_paused": OVERLAY.user_paused,
                        "pause_id": OVERLAY.pause_id,
                        "phase": OVERLAY.phase,
                        "text": OVERLAY.text,
                        "hud_operator": OVERLAY.hud_operator,
                    }
            uia_h = UIA.health() if UIA else {"uia_ready": False, "uia_ok": False, "uia_error": "not initialized", "uia_snapshots": 0}
            tok_hdr = (self.headers.get("X-FastDesktop-Token") or "").strip()
            is_authed = bool(API_TOKEN and tok_hdr and secrets.compare_digest(tok_hdr, API_TOKEN))
            health_payload: dict[str, Any] = {
                "ok": True,
                "version": VERSION,
                "session_id": _SESSION_ID,
                "pid": os.getpid(),
                "dpi_aware": DPI_AWARENESS_OK,
                "dpi_mode": DPI_AWARENESS_MODE,
                "hooks_ok": ov_snap["hooks_ok"],
                "hooks_active": ov_snap["hooks_active"],
                "busy": (ov_snap["control_owner"] is not None or lease_owner is not None),
                "user_paused": ov_snap["user_paused"],
                "lease_expires_in_sec": lease_rem,
                "hud_phase": ov_snap["phase"],
                **uia_h,
            }
            qs = urllib.parse.parse_qs(parsed_url.query)
            challenge = (self.headers.get("X-FastDesktop-Challenge") or (qs.get("challenge", [""])[0])).strip()
            if challenge and len(challenge) <= 128 and API_TOKEN:
                health_payload["challenge_hmac"] = _compute_health_hmac(API_TOKEN, challenge)
            if is_authed:
                health_payload["pause_id"] = ov_snap["pause_id"]
                health_payload["owner"] = ov_snap["control_owner"] or lease_owner
                health_payload["lease_owner"] = lease_owner
                health_payload["hud_text"] = ov_snap["text"]
                health_payload["hud_operator"] = ov_snap["hud_operator"]
            self._reply(health_payload)
            return
        if clean_path == "/displays":
            pt = _get_cursor()
            fg_hwnd = int(win32gui.GetForegroundWindow() or 0)
            mons_raw = _list_monitors(include_hmon=True)
            wins = _list_windows(mons_with_hmon=mons_raw)
            active_mon = _monitor_index_for_hwnd(fg_hwnd, mons_raw)
            mons_pub = [{k: v for k, v in m.items() if k != "_hmon"} for m in mons_raw]
            self._reply({
                "ok": True,
                "monitors": mons_pub,
                "active_window": _get_window_text(fg_hwnd),
                "active_hwnd": fg_hwnd,
                "active_monitor": active_mon,
                "user_paused": OVERLAY.user_paused if OVERLAY else False,
                "pause_id": OVERLAY.pause_id if OVERLAY else None,
                "cursor": [pt[0], pt[1]],
                "windows": wins,
            })
            return
        if clean_path == "/tools_schema":
            self._reply({"ok": True, "version": VERSION, "openai_tools": _build_openai_tools_schema()})
            return
        if clean_path == "/system/apps":
            try:
                cfg = system_ops.load_apps_config()
                public_cfg = {k: v for k, v in cfg.items() if not k.startswith("_")}
                self._reply({"ok": True, "config": public_cfg})
            except Exception as exc:
                self._reply({"ok": False, "error": str(exc)}, 500)
            return
        if clean_path.startswith("/system/jobs/"):
            jid = clean_path[len("/system/jobs/"):].strip()
            with _SYSTEM_JOBS_LOCK:
                raw_job = _SYSTEM_JOBS.get(jid)
                job = copy.deepcopy(raw_job) if raw_job is not None else None
            if not job:
                self._reply({"ok": False, "error": f"job {jid!r} not found"}, 404)
                return
            self._reply({"ok": True, "job": job})
            return
        self._reply({"ok": False, "error": "not found"}, 404)

    def do_POST(self) -> None:
        t_req_entry = time.monotonic()
        assert OVERLAY is not None
        if not self._check_security(require_token=True):
            return

        try:
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            length = int(raw_len)
        except ValueError:
            self._reply({"ok": False, "error": "invalid Content-Length header"}, 400)
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._reply({"ok": False, "error": f"payload too large ({length} > {MAX_BODY_BYTES})"}, 413)
            return
        try:
            raw_body = self.rfile.read(length) if length else b""
            if len(raw_body) != length:
                self._reply({"ok": False, "error": "incomplete request body"}, 400)
                return
            def _reject_non_finite(val: str) -> Any:
                raise ValueError(f"Non-finite JSON constant not allowed: {val}")
            parsed = json.loads(raw_body.decode("utf-8"), parse_constant=_reject_non_finite) if length else {}
        except UnicodeDecodeError as ude:
            self._reply({"ok": False, "error": f"invalid UTF-8 body: {ude}"}, 400)
            return
        except (json.JSONDecodeError, ValueError) as jde:
            self._reply({"ok": False, "error": f"invalid JSON body: {jde}"}, 400)
            return
        except socket.timeout:
            self._reply({"ok": False, "error": "request read timed out"}, 408)
            return
        if not isinstance(parsed, dict):
            self._reply({"ok": False, "error": "JSON body must be an object"}, 400)
            return
        payload: dict[str, Any] = parsed
        _REQUEST_OPERATOR.value = payload.get("operator")

        # Extend socket write timeout for legitimately long operations after body is read (restored in finally)
        timeout_changed = False
        if self.path == "/batch":
            self.connection.settimeout(100.0)
            timeout_changed = True
        elif self.path == "/system_run":
            self.connection.settimeout(120.0)
            timeout_changed = True
        elif self.path == "/recipe":
            self.connection.settimeout(600.0)
            timeout_changed = True
        elif self.path == "/ui_inspect":
            self.connection.settimeout(35.0)
            timeout_changed = True
        elif self.path == "/guide":
            self.connection.settimeout(20.0)
            timeout_changed = True

        try:
            if self.path == "/hud":
                res = OVERLAY.set_hud(
                    phase=str(payload.get("phase", "tool")),
                    text=str(payload.get("text", "")),
                    focus_goal=payload.get("focus_goal"),
                    hold_sec=float(payload.get("hold_sec", 45.0)),
                    display=payload.get("display"),
                )
                self._reply(res)
            elif self.path == "/screenshot":
                try:
                    jpg, meta = _capture_screen(
                        display=payload.get("display"),
                        region=payload.get("region"),
                        max_width=payload.get("max_width", 860),
                        quality=int(payload.get("quality", 58)),
                        inline=_parse_bool(payload.get("inline"), False),
                    )
                except PermissionError as pe:
                    self._reply({"ok": False, "error": str(pe)}, 403)
                    return
                except ValueError as ve:
                    self._reply({"ok": False, "error": str(ve)}, 400)
                    return
                self._reply({"ok": True, "meta": meta, "jpeg_b64": base64.b64encode(jpg).decode("ascii")})
            elif self.path == "/lease/acquire":
                owner = str(payload.get("owner") or "lease")[:64]
                lid, holder, rem = OVERLAY.acquire_lease(
                    owner,
                    ttl_sec=float(payload.get("ttl_sec", 90.0)),
                    wait_sec=float(payload.get("wait_sec", 5.0)),
                )
                if not lid:
                    self._reply({"ok": False, "error": "busy", "owner": holder, "expires_in_sec": round(rem, 2)}, 409)
                    return
                self._reply({"ok": True, "lease_id": lid, "owner": owner, "ttl_sec": round(rem, 2)})
            elif self.path == "/lease/renew":
                lid = str(payload.get("lease_id") or "")
                ok_r, ttl_r = OVERLAY.renew_lease(lid, ttl_sec=float(payload.get("ttl_sec", 90.0)))
                if not ok_r:
                    self._reply({"ok": False, "error": "invalid_or_expired_lease"}, 409)
                    return
                self._reply({"ok": True, "ttl_sec": round(ttl_r, 2)})
            elif self.path == "/lease/release":
                lid = str(payload.get("lease_id") or "")
                released = OVERLAY.release_lease(lid)
                self._reply({"ok": True, "released": released})
            elif self.path == "/desktop_find":
                res = _desktop_find(
                    query=str(payload.get("query", "")),
                    roots=payload.get("roots"),
                    kind=str(payload.get("kind", "any")),
                    limit=int(payload.get("limit", 30)),
                    max_sec=float(payload.get("max_sec", 3.5)),
                )
                self._reply(res)
            elif self.path == "/resume":
                pid_req = str(payload.get("pause_id") or "").strip()
                ok_res, reason_res = OVERLAY.resume_from_pause(pid_req)
                if not ok_res:
                    self._reply({"ok": False, "error": reason_res, **OVERLAY.get_pause_state()}, 409)
                    return
                self._reply({"ok": True, "status": reason_res, **OVERLAY.get_pause_state()})
            elif self.path == "/folder_open":
                if OVERLAY.user_paused:
                    self._reply(OVERLAY.pause_reply_dict(), 423)
                    return
                got, cur_owner = OVERLAY.acquire_control(
                    "folder_open",
                    wait_sec=float(payload.get("wait_lock_sec", 2.0)),
                    lease_id=payload.get("lease_id"),
                )
                if not got:
                    self._reply({"ok": False, "error": "busy", "owner": cur_owner}, 409)
                    return
                try:
                    if OVERLAY.user_paused:
                        self._reply(OVERLAY.pause_reply_dict(), 423)
                        return
                    res = _folder_open(str(payload.get("path", "")), select=bool(payload.get("select", False)))
                    self._reply(res, 200 if res.get("ok") else 400)
                finally:
                    OVERLAY.release_control()
            elif self.path == "/system_run":
                if OVERLAY.user_paused:
                    self._reply(OVERLAY.pause_reply_dict(), 423)
                    return
                t_req = t_req_entry
                idem_key = str(payload.get("idempotency_key") or "").strip()[:80]
                job_id = f"sys-{secrets.token_hex(6)}"
                reserved_idem = False
                # Atomic check-and-reserve BEFORE plan/lock so concurrent identical requests never double-execute (P1 #11)
                with _SYSTEM_JOBS_LOCK:
                    if idem_key:
                        prev_jid = _SYSTEM_IDEMPOTENCY.get(idem_key)
                        prev_job = _SYSTEM_JOBS.get(prev_jid) if prev_jid else None
                        if prev_job is not None:
                            if prev_job["status"] == "running":
                                self._reply({
                                    "ok": False,
                                    "error": "idempotency_in_progress",
                                    "job_id": prev_job["job_id"],
                                    "status": "running",
                                    "total_ms": int((time.monotonic() - t_req) * 1000),
                                }, 409)
                                return
                            cached = dict(prev_job["result"])
                            cached["job_id"] = prev_job["job_id"]
                            cached["deduplicated"] = True
                            self._reply(cached, 200)
                            return
                        _SYSTEM_IDEMPOTENCY[idem_key] = job_id
                        reserved_idem = True
                    _SYSTEM_JOBS[job_id] = {
                        "job_id": job_id,
                        "status": "running",
                        "preset": payload.get("preset"),
                        "started_at": time.time(),
                        "result": None,
                    }
                    if len(_SYSTEM_JOBS) > _MAX_SYSTEM_JOBS:
                        evictable = [
                            (k, v) for k, v in _SYSTEM_JOBS.items()
                            if k != job_id and v.get("status") != "running"
                        ]
                        evictable.sort(key=lambda kv: kv[1]["started_at"])
                        for old_id, _ in evictable[: max(0, len(_SYSTEM_JOBS) - _MAX_SYSTEM_JOBS)]:
                            _SYSTEM_JOBS.pop(old_id, None)
                            for k in [k for k, v in _SYSTEM_IDEMPOTENCY.items() if v == old_id]:
                                _SYSTEM_IDEMPOTENCY.pop(k, None)

                def _release_failed_reservation() -> None:
                    with _SYSTEM_JOBS_LOCK:
                        _SYSTEM_JOBS.pop(job_id, None)
                        if reserved_idem and _SYSTEM_IDEMPOTENCY.get(idem_key) == job_id:
                            _SYSTEM_IDEMPOTENCY.pop(idem_key, None)

                plan = None
                acquired_lock = False
                res_sys: dict[str, Any] | None = None
                try:
                    try:
                        plan = system_ops.prepare_system_plan(
                            steps=payload.get("steps"),
                            preset=payload.get("preset"),
                            dry_run=_parse_bool(payload.get("dry_run"), False),
                            stop_on_error=_parse_bool(payload.get("stop_on_error"), True),
                        )
                    except (system_ops.PlanValidationError, ValueError) as ve:
                        _release_failed_reservation()
                        self._reply({"ok": False, "error": str(ve), "total_ms": int((time.monotonic() - t_req) * 1000)}, 400)
                        return

                    lock_wait_ms = 0
                    if plan.requires_control_lock:
                        t_lock = time.monotonic()
                        got, cur_owner = OVERLAY.acquire_control(
                            "system_run",
                            wait_sec=float(payload.get("wait_lock_sec", 3.0)),
                            lease_id=payload.get("lease_id"),
                        )
                        lock_wait_ms = int((time.monotonic() - t_lock) * 1000)
                        if not got:
                            _release_failed_reservation()
                            self._reply({
                                "ok": False,
                                "error": "busy",
                                "owner": cur_owner,
                                "lock_wait_ms": lock_wait_ms,
                                "total_ms": int((time.monotonic() - t_req) * 1000),
                            }, 409)
                            return
                        acquired_lock = True
                except Exception:
                    if acquired_lock:
                        OVERLAY.release_control()
                    _release_failed_reservation()
                    raise

                use_esc_control = acquired_lock and not plan.dry_run
                esc_started = False
                try:
                    if use_esc_control:
                        # v7.3: arm physical-Esc watcher (no mouse shield) so Esc aborts mid-plan, not only at entry
                        sys_label = str(payload.get("preset") or _hud_text(f"{len(plan.steps)} шагов", f"{len(plan.steps)} steps"))
                        esc_started = OVERLAY.begin_control(
                            _monitor_bounds(None),
                            shield=False,
                            status_text=_hud_text(f"Пульт ОС · {sys_label[:40]} (Esc — стоп)", f"System control · {sys_label[:40]} (Esc to stop)"),
                        )
                        if not esc_started:
                            _release_failed_reservation()
                            OVERLAY.release_control()
                            acquired_lock = False
                            if OVERLAY.user_paused:
                                self._reply(OVERLAY.pause_reply_dict(), 423)
                            else:
                                self._reply({"ok": False, "error": "Failed to install safety hooks (Esc) for system_run"}, 500)
                            return
                    res_sys = system_ops.execute_system_plan(
                        plan,
                        focus_fn=_focus_window,
                        req_start_monotonic=t_req,
                        lock_wait_ms=lock_wait_ms,
                        abort_event=OVERLAY.abort_event if esc_started else None,
                    )
                    res_sys["job_id"] = job_id
                    if res_sys.get("aborted") and OVERLAY.user_paused:
                        res_sys.update({k: v for k, v in OVERLAY.pause_reply_dict().items() if k != "ok"})
                    with _SYSTEM_JOBS_LOCK:
                        if job_id in _SYSTEM_JOBS:
                            _SYSTEM_JOBS[job_id]["status"] = "done" if res_sys.get("ok") else ("aborted" if res_sys.get("aborted") else "failed")
                            _SYSTEM_JOBS[job_id]["finished_at"] = time.time()
                            _SYSTEM_JOBS[job_id]["result"] = res_sys
                except Exception as exc:
                    with _SYSTEM_JOBS_LOCK:
                        if job_id in _SYSTEM_JOBS:
                            _SYSTEM_JOBS[job_id]["status"] = "failed"
                            _SYSTEM_JOBS[job_id]["finished_at"] = time.time()
                            _SYSTEM_JOBS[job_id]["result"] = {"ok": False, "error": str(exc)}
                    raise
                finally:
                    if esc_started:
                        OVERLAY.end_control()
                    if acquired_lock:
                        OVERLAY.release_control()
                # Send HTTP reply OUTSIDE execution try/except so client socket drop NEVER mutates job state
                self._reply(res_sys, 423 if (res_sys.get("aborted") and res_sys.get("user_paused")) else 200)
            elif self.path == "/recipe":
                try:
                    code_r, res_r = _handle_recipe(payload)
                except (TypeError, ValueError) as ve:
                    code_r, res_r = 400, {"ok": False, "error": str(ve)}
                except RuntimeError as re_err:
                    code_r, res_r = 500, {"ok": False, "error": str(re_err)}
                self._reply(res_r, code_r)
            elif self.path == "/guide":
                try:
                    code_g, res_g = _handle_guide(payload)
                except uia_engine.UiaBlockedError as ube:
                    code_g, res_g = 403, {"ok": False, "error": str(ube)}
                except (uia_engine.UiaError, TypeError, ValueError) as ge:
                    code_g, res_g = 400, {"ok": False, "error": str(ge)}
                self._reply(res_g, code_g)
            elif self.path == "/clipboard":
                cb_mode = str(payload.get("mode", "info"))
                cb_paths = payload.get("paths")
                if cb_mode in ("set", "set_files"):
                    if OVERLAY.user_paused:
                        self._reply(OVERLAY.pause_reply_dict(), 423)
                        return
                    got, cur_owner = OVERLAY.acquire_control(
                        f"clipboard:{cb_mode}",
                        wait_sec=float(payload.get("wait_lock_sec", 1.5)),
                        lease_id=payload.get("lease_id"),
                    )
                    if not got:
                        self._reply({"ok": False, "error": "busy", "owner": cur_owner}, 409)
                        return
                    try:
                        if OVERLAY.user_paused:
                            self._reply(OVERLAY.pause_reply_dict(), 423)
                            return
                        res_cb = _clipboard_op(cb_mode, payload.get("text"), paths=cb_paths)
                        self._reply(res_cb, 200 if res_cb.get("ok") else 400)
                    finally:
                        OVERLAY.release_control()
                else:
                    self._reply(_clipboard_op(cb_mode, payload.get("text")))
            elif self.path == "/preview":
                if OVERLAY.user_paused:
                    self._reply(OVERLAY.pause_reply_dict(), 423)
                    return
                owner = str(payload.get("owner") or "preview")
                got, cur_owner = OVERLAY.acquire_control(
                    owner,
                    wait_sec=float(payload.get("wait_lock_sec", 2.0)),
                    lease_id=payload.get("lease_id"),
                )
                if not got:
                    self._reply({"ok": False, "error": "busy", "owner": cur_owner}, 409)
                    return
                try:
                    if OVERLAY.user_paused:
                        self._reply(OVERLAY.pause_reply_dict(), 423)
                        return
                    sec = max(0.5, min(float(payload.get("sec", 3.5)), 15.0))
                    bounds = _monitor_bounds(payload.get("display"))
                    px = int(payload.get("phantom_x", bounds[0] + (bounds[2] - bounds[0]) // 2))
                    py = int(payload.get("phantom_y", bounds[1] + (bounds[3] - bounds[1]) // 2))
                    default_prev_txt = _hud_text("Проверка рамки, щита мыши и фантомного курсора", "Previewing border, mouse shield, and phantom cursor")
                    if not OVERLAY.begin_control(bounds, shield=_parse_bool(payload.get("shield"), True), status_text=str(payload.get("text", default_prev_txt))):
                        if OVERLAY.user_paused:
                            self._reply(OVERLAY.pause_reply_dict(), 423)
                        else:
                            self._reply({"ok": False, "error": "Failed to install safety hooks (Esc/shield)"}, 500)
                        return
                    try:
                        OVERLAY.set_phantom(px, py, clicked=True, hold_sec=sec + 0.5)
                        t0 = time.monotonic()
                        aborted = OVERLAY.abort_event.wait(timeout=sec)
                        reason = OVERLAY.abort_reason if aborted else None
                    finally:
                        blocked = OVERLAY.end_control()
                    if not aborted:
                        OVERLAY.set_hud(
                            "done",
                            _hud_text(f"Проверка завершена (защищено касаний мыши: {blocked})", f"Preview complete (blocked mouse events: {blocked})"),
                            hold_sec=4.0,
                        )
                    if aborted and OVERLAY.user_paused:
                        self._reply(OVERLAY.pause_reply_dict(), 423)
                        return
                    self._reply({"ok": not aborted, "aborted": reason, "blocked_user_mouse_events": blocked, "elapsed_ms": int((time.monotonic() - t0) * 1000)})
                finally:
                    OVERLAY.release_control()
            elif self.path == "/quiet_window":
                try:
                    match = _find_window(
                        title_sub=payload.get("title"),
                        hwnd=payload.get("hwnd"),
                        match_mode=str(payload.get("match_mode", "substring")),
                    )
                except WindowMatchError as wme:
                    self._reply({"ok": False, "error": str(wme)}, 400)
                    return
                if not match:
                    self._reply({"ok": False, "error": f"Window {payload.get('title') or payload.get('hwnd')!r} not found"})
                    return
                if _is_forbidden_tracker(match["title"]):
                    self._reply({"ok": False, "error": "BLOCKED: read-only tracker window is forbidden"}, 403)
                    return
                op = payload.get("op", "screenshot")
                if op == "screenshot":
                    title = match["title"][:36]
                    OVERLAY.set_hud("tool", _hud_text(f"Снимок окна «{title}»", f"Capture window “{title}”"), hold_sec=10.0)
                    try:
                        ok, jpg, meta = _capture_window_occluded(match["hwnd"], payload.get("max_width", 960), int(payload.get("quality", 62)), _parse_bool(payload.get("inline"), False))
                    except PermissionError as pe:
                        self._reply({"ok": False, "error": str(pe)}, 403)
                        return
                    except ValueError as ve:
                        self._reply({"ok": False, "error": str(ve)}, 400)
                        return
                    if not ok:
                        self._reply({"ok": False, "error": "PrintWindow failed", "meta": meta})
                        return
                    if _is_forbidden_tracker(_get_window_text(match["hwnd"])):
                        self._reply({"ok": False, "error": "BLOCKED: read-only tracker window is forbidden"}, 403)
                        return
                    self._reply({"ok": True, "meta": meta, "jpeg_b64": base64.b64encode(jpg).decode("ascii")})
                elif op == "click":
                    if OVERLAY.user_paused:
                        self._reply(OVERLAY.pause_reply_dict(), 423)
                        return
                    got, cur_owner = OVERLAY.acquire_control(
                        "quiet_click",
                        wait_sec=float(payload.get("wait_lock_sec", 2.0)),
                        lease_id=payload.get("lease_id"),
                    )
                    if not got:
                        self._reply({"ok": False, "error": "busy", "owner": cur_owner}, 409)
                        return
                    try:
                        if OVERLAY.user_paused:
                            self._reply(OVERLAY.pause_reply_dict(), 423)
                            return
                        q_hwnd = int(match["hwnd"])
                        if not win32gui.IsWindow(q_hwnd):
                            self._reply({"ok": False, "error": f"Window hwnd={q_hwnd} no longer exists"}, 404)
                            return
                        live_q_title = _get_window_text(q_hwnd)
                        if _is_forbidden_tracker(live_q_title):
                            self._reply({"ok": False, "error": "BLOCKED: read-only tracker window is forbidden"}, 403)
                            return
                        title = live_q_title[:32]
                        OVERLAY.set_hud("tool", _hud_text(f"Фоновое нажатие в «{title}»", f"Background click in “{title}”"), hold_sec=10.0)
                        if OVERLAY.user_paused or OVERLAY.abort_event.is_set():
                            self._reply(OVERLAY.pause_reply_dict(), 423)
                            return
                        res = _quiet_click_hwnd(OVERLAY, q_hwnd, int(payload["x"]), int(payload["y"]), str(payload.get("button", "left")))
                        self._reply(res)
                    finally:
                        OVERLAY.release_control()
                else:
                    self._reply({"ok": False, "error": f"Unknown quiet op {op!r}"})
            elif self.path == "/ui_inspect":
                if UIA is None:
                    self._reply({"ok": False, "error": "UIA engine not initialized"}, 503)
                    return
                if not _INSPECT_SEM.acquire(timeout=0.5):
                    self._reply({"ok": False, "error": "busy: too many concurrent ui_inspect requests"}, 503)
                    return
                try:
                    t_ui = time.monotonic()
                    # v7.0 Fast 1:1 Zoom path from cached post-redaction full-res frame (0ms UIA/BitBlt overhead!)
                    zoom_snap_id = payload.get("zoom_snapshot_id")
                    zoom_cell = payload.get("zoom_cell")
                    zoom_region = payload.get("zoom_region")
                    if zoom_snap_id or zoom_cell is not None or zoom_region is not None:
                        if not zoom_snap_id:
                            self._reply({"ok": False, "error": "zoom_cell/zoom_region requires zoom_snapshot_id"}, 400)
                            return
                        if (zoom_cell is not None) == (zoom_region is not None):
                            self._reply({"ok": False, "error": "Provide exactly one of zoom_cell or zoom_region"}, 400)
                            return
                        cached = _get_inspect_raw(str(zoom_snap_id))
                        if not cached:
                            self._reply({"ok": False, "error": f"STALE_ZOOM_SNAPSHOT: {zoom_snap_id!r} not in raw frame cache; re-run ui_inspect with screenshot=True"}, 400)
                            return
                        z_hwnd = int(cached["hwnd"])
                        if not win32gui.IsWindow(z_hwnd):
                            self._reply({"ok": False, "error": f"Window hwnd={z_hwnd} no longer exists"}, 404)
                            return
                        if _is_forbidden_tracker(_get_window_text(z_hwnd)):
                            self._reply({"ok": False, "error": "BLOCKED: read-only tracker window zoom is forbidden"}, 403)
                            return
                        live_wrect = tuple(int(x) for x in win32gui.GetWindowRect(z_hwnd))
                        if live_wrect != tuple(cached["win_rect"]):
                            self._reply({"ok": False, "error": f"STALE_ZOOM_SNAPSHOT: window moved/resized since {zoom_snap_id!r}; re-run ui_inspect"}, 400)
                            return
                        cap_l, cap_t, cap_r, cap_b = cached["cap_rect"]
                        base_im: Image.Image = cached["img"]
                        bw, bh = base_im.size
                        if zoom_cell is not None:
                            p_grid = cached.get("grid")
                            if not p_grid:
                                self._reply({"ok": False, "error": f"Parent snapshot {zoom_snap_id!r} has no grid; pass zoom_region=[l,t,r,b] or re-run ui_inspect(grid_fallback='always')"}, 400)
                                return
                            try:
                                ci, ri = uia_engine._parse_grid_cell(str(zoom_cell), int(p_grid["cols"]), int(p_grid["rows"]))
                            except Exception as exc:
                                self._reply({"ok": False, "error": str(exc)}, 400)
                                return
                            cw = (cap_r - cap_l) / float(p_grid["cols"])
                            ch = (cap_b - cap_t) / float(p_grid["rows"])
                            # Add 15% margin around cell so buttons sitting on cell borders are fully visible
                            pad_x, pad_y = cw * 0.15, ch * 0.15
                            zl = max(cap_l, int(round(cap_l + ci * cw - pad_x)))
                            zt = max(cap_t, int(round(cap_t + ri * ch - pad_y)))
                            zr = min(cap_r, int(round(cap_l + (ci + 1) * cw + pad_x)))
                            zb = min(cap_b, int(round(cap_t + (ri + 1) * ch + pad_y)))
                        else:
                            if not isinstance(zoom_region, (list, tuple)) or len(zoom_region) != 4:
                                self._reply({"ok": False, "error": "zoom_region must be [left, top, right, bottom]"}, 400)
                                return
                            zl, zt, zr, zb = [int(v) for v in zoom_region]
                            zl, zt = max(cap_l, zl), max(cap_t, zt)
                            zr, zb = min(cap_r, zr), min(cap_b, zb)
                        if zr - zl < 16 or zb - zt < 16:
                            self._reply({"ok": False, "error": f"Invalid or empty zoom ROI [{zl},{zt},{zr},{zb}] inside {list(cached['cap_rect'])}"}, 400)
                            return

                        t_ren = time.monotonic()
                        x0, y0 = max(0, zl - cap_l), max(0, zt - cap_t)
                        x1, y1 = min(bw, zr - cap_l), min(bh, zb - cap_t)
                        crop_im = base_im.crop((x0, y0, x1, y1))
                        z_rect = (cap_l + x0, cap_t + y0, cap_l + x1, cap_t + y1)
                        z_inline = _parse_bool(payload.get("inline"), True)
                        z_q = int(payload.get("quality", 72))
                        z_cropped = False
                        # Keep crisp 1:1 readability inside 9400B inline budget; if too large, tighten center 1:1 crop once before downscaling
                        if z_inline and (crop_im.width > 560 or crop_im.height > 420):
                            test_buf = io.BytesIO()
                            crop_im.save(test_buf, format="JPEG", quality=42, optimize=False)
                            if len(test_buf.getvalue()) > 9400:
                                tw = min(crop_im.width, 480)
                                th = min(crop_im.height, 360)
                                cx_off = (crop_im.width - tw) // 2
                                cy_off = (crop_im.height - th) // 2
                                crop_im = crop_im.crop((cx_off, cy_off, cx_off + tw, cy_off + th))
                                z_rect = (z_rect[0] + cx_off, z_rect[1] + cy_off, z_rect[0] + cx_off + tw, z_rect[1] + cy_off + th)
                                z_cropped = True

                        try:
                            z_reg = UIA.create_zoom_snapshot(
                                parent_snapshot_id=str(zoom_snap_id),
                                hwnd=z_hwnd,
                                pid=int(cached["pid"]),
                                title=cached["title"],
                                process=cached["process"],
                                window_rect=live_wrect,
                                capture_rect=z_rect,
                                grid_cols=int(payload.get("grid_cols", 4)),
                                grid_rows=int(payload.get("grid_rows", 4)),
                            )
                        except uia_engine.UiaError as ue:
                            self._reply({"ok": False, "error": str(ue)}, 400)
                            return
                        over_im = uia_engine.render_som_and_grid_overlay(
                            crop_im, z_rect, [], draw_som=False, grid=z_reg["grid"], password_rects=None
                        )
                        render_ms = int((time.monotonic() - t_ren) * 1000)
                        t_enc = time.monotonic()
                        jpg, iw, ih, enc_scale = _encode_jpeg_fit(over_im, max_width=None, quality=z_q, inline=z_inline)
                        encode_ms = int((time.monotonic() - t_enc) * 1000)
                        UIA.set_snapshot_image_metrics(z_reg["snapshot_id"], (iw, ih), enc_scale)
                        self._reply({
                            "ok": True,
                            "snapshot_id": z_reg["snapshot_id"],
                            "parent_snapshot_id": str(zoom_snap_id),
                            "mode": "zoom",
                            "window": {"hwnd": z_hwnd, "pid": cached["pid"], "title": cached["title"], "process": cached["process"], "rect": list(live_wrect)},
                            "grid": z_reg["grid"],
                            "compact_tree": f"[ZOOM 1:1] parent={zoom_snap_id} rect={list(z_rect)} orig={crop_im.width}x{crop_im.height} shown={iw}x{ih} scale={enc_scale} — use click_ui(snapshot_id={z_reg['snapshot_id']!r}, grid_cell='B2') or pixel=[u,v] (in shown image coords 0..{iw-1}, 0..{ih-1})",
                            "jpeg_b64": base64.b64encode(jpg).decode("ascii"),
                            "meta": {
                                "capture_rect": list(z_rect),
                                "orig_size": [crop_im.width, crop_im.height],
                                "img_size": [iw, ih],
                                "scale": enc_scale,
                                "cropped": z_cropped,
                                "bytes": len(jpg),
                                "grid_drawn": True,
                                "timings_ms": {"capture_ms": 0, "uia_ms": 0, "render_ms": render_ms, "encode_ms": encode_ms},
                            },
                            "elapsed_ms": int((time.monotonic() - t_ui) * 1000),
                        })
                        return

                    req_title = payload.get("title")
                    req_hwnd = payload.get("hwnd")
                    req_mode = str(payload.get("match_mode", "substring"))
                    if req_title is None and req_hwnd is None:
                        fg_hwnd = int(win32gui.GetForegroundWindow())
                        if not fg_hwnd:
                            self._reply({"ok": False, "error": "No active foreground window"}, 400)
                            return
                        fg_title = _get_window_text(fg_hwnd)
                        fg_proc, fg_pid = _proc_name_for_hwnd(fg_hwnd)
                        fg_rect = list(win32gui.GetWindowRect(fg_hwnd))
                        match = {
                            "hwnd": fg_hwnd,
                            "pid": fg_pid,
                            "title": fg_title,
                            "rect": fg_rect,
                            "minimized": bool(win32gui.IsIconic(fg_hwnd)),
                            "process": fg_proc,
                        }
                    else:
                        try:
                            match = _find_window(title_sub=req_title, hwnd=req_hwnd, match_mode=req_mode)
                        except WindowMatchError as wme:
                            self._reply({"ok": False, "error": str(wme)}, 400)
                            return
                        if not match:
                            self._reply({"ok": False, "error": f"Window {req_title or req_hwnd!r} not found"}, 404)
                            return

                    if _is_forbidden_tracker(match["title"]):
                        self._reply({"ok": False, "error": "BLOCKED: read-only tracker window inspection is forbidden"}, 403)
                        return
                    if match.get("minimized"):
                        self._reply({
                            "ok": False,
                            "error": f"Window {match['title']!r} is minimized; focus/restore it before ui_inspect",
                            "window": match,
                        }, 400)
                        return

                    thwnd = int(match["hwnd"])
                    win_rect_t = tuple(int(x) for x in win32gui.GetWindowRect(thwnd))
                    expected_pid = payload.get("expected_pid")
                    if expected_pid is not None and int(match["pid"]) != expected_pid:
                        self._reply({"ok": False, "error": "feedback target changed"}, 409)
                        return
                    match["rect"] = list(win_rect_t)
                    raw_shot_opt = payload.get("screenshot", True)
                    if isinstance(raw_shot_opt, str) and raw_shot_opt.strip().lower() == "auto":
                        shot_mode = "auto"
                    else:
                        shot_mode = "always" if _parse_bool(raw_shot_opt, True) else "never"
                    want_som = _parse_bool(payload.get("som"), True)
                    include_elements = _parse_bool(payload.get("include_elements"), True)
                    capture_mode = str(payload.get("capture_mode", "auto"))

                    process_name = match.get("process") or _hud_text("окно", "window")
                    OVERLAY.set_hud("tool", _hud_text(f"Проверка окна ({process_name})", f"Inspecting window ({process_name})"), hold_sec=10.0)

                    raw_img: Image.Image | None = None
                    capture_method = "none"
                    capture_ok = True
                    capture_ms = 0
                    render_ms = 0
                    encode_ms = 0
                    vbounds = uia_engine._virtual_screen_bounds()
                    cap_rect_t = uia_engine._clip_rect(win_rect_t, vbounds) or win_rect_t

                    proc_low_ui = (match.get("process") or "").strip().lower()
                    req_grid_fb = str(payload.get("grid_fallback", "auto"))
                    want_gpu_fast_path = (
                        shot_mode == "always"
                        and proc_low_ui in uia_engine.GPU_GRID_PROCESSES
                        and req_grid_fb in ("auto", "always")
                        and not payload.get("filter_text")
                        and not payload.get("control_types")
                        and not include_elements
                    )

                    cap_box: dict[str, Any] = {}
                    cap_thread: threading.Thread | None = None

                    if shot_mode == "always":
                        if want_gpu_fast_path:
                            t_cap = time.monotonic()
                            raw_img, cap_rect_t, capture_method, capture_ok = _capture_window_for_inspect(
                                thwnd, match.get("process", ""), win_rect_t, capture_mode=capture_mode
                            )
                            capture_ms = int((time.monotonic() - t_cap) * 1000)
                            if capture_method in ("blocked_tracker", "blocked_tracker_overlap"):
                                self._reply({
                                    "ok": False,
                                    "error": f"BLOCKED: read-only tracker window detected ({capture_method})",
                                    "window": match,
                                }, 403)
                                return
                        else:
                            # Overlap window capture with UIA tree walk on independent worker thread
                            def _bg_cap() -> None:
                                tc = time.monotonic()
                                res = _capture_window_for_inspect(
                                    thwnd, match.get("process", ""), win_rect_t, capture_mode=capture_mode
                                )
                                cap_box["res"] = res
                                cap_box["ms"] = int((time.monotonic() - tc) * 1000)

                            cap_thread = threading.Thread(target=_bg_cap, daemon=True)
                            cap_thread.start()

                    use_gpu_fast_path = bool(want_gpu_fast_path and raw_img is not None and capture_ok)

                    if use_gpu_fast_path:
                        try:
                            insp = UIA.create_grid_only_snapshot(
                                hwnd=thwnd,
                                pid=int(match.get("pid", 0)),
                                title=match["title"],
                                process=match.get("process", ""),
                                window_rect=win_rect_t,
                                capture_rect=cap_rect_t,
                                grid_cols=int(payload.get("grid_cols", 8)),
                                grid_rows=int(payload.get("grid_rows", 6)),
                                reason=f"gpu_fast_path:{proc_low_ui}",
                            )
                        except uia_engine.UiaBlockedError as ube:
                            self._reply({"ok": False, "error": str(ube), "window": match}, 403)
                            return
                        except uia_engine.UiaError as ue:
                            self._reply({"ok": False, "error": str(ue), "window": match}, 400)
                            return
                    else:
                        uia_exc: Exception | None = None
                        try:
                            insp = UIA.inspect_window(
                                hwnd=thwnd,
                                title=match["title"],
                                process=match.get("process", ""),
                                pid=int(match.get("pid", 0)),
                                win_rect=win_rect_t,
                                capture_rect=cap_rect_t,
                                interactive_only=_parse_bool(payload.get("interactive_only"), True),
                                include_offscreen=_parse_bool(payload.get("include_offscreen"), False),
                                max_elements=int(payload.get("max_elements", 120)),
                                max_depth=int(payload.get("max_depth", 18)),
                                filter_text=payload.get("filter_text"),
                                control_types=payload.get("control_types"),
                                grid_fallback=req_grid_fb,
                                grid_cols=int(payload.get("grid_cols", 8)),
                                grid_rows=int(payload.get("grid_rows", 6)),
                                allow_grid=True,
                                scan_all_passwords=(shot_mode == "always"),
                                timeout_sec=float(payload.get("timeout", 6.0)),
                            )
                        except Exception as exc:
                            insp = None  # type: ignore[assignment]
                            uia_exc = exc

                        if cap_thread is not None:
                            cap_thread.join()
                            if "res" in cap_box:
                                raw_img, actual_cap_rect, capture_method, capture_ok = cap_box["res"]
                                capture_ms = int(cap_box.get("ms", 0))
                            else:
                                raw_img, actual_cap_rect, capture_method, capture_ok = None, cap_rect_t, "failed", False
                            if capture_method in ("blocked_tracker", "blocked_tracker_overlap"):
                                self._reply({
                                    "ok": False,
                                    "error": f"BLOCKED: read-only tracker window detected ({capture_method})",
                                    "window": match,
                                }, 403)
                                return
                            cap_rect_t = actual_cap_rect

                        if uia_exc is not None:
                            if isinstance(uia_exc, uia_engine.UiaBlockedError):
                                self._reply({"ok": False, "error": str(uia_exc), "window": match}, 403)
                                return
                            elif isinstance(uia_exc, uia_engine.UiaError):
                                # v7.1: Auto-fallback to grid_only snapshot if a starting 3D game throws transient COMError!
                                if shot_mode == "always" and raw_img is not None and capture_ok and ("comerror" in str(uia_exc).lower() or "timed out" in str(uia_exc).lower()):
                                    try:
                                        insp = UIA.create_grid_only_snapshot(
                                            hwnd=thwnd,
                                            pid=int(match.get("pid", 0)),
                                            title=match["title"],
                                            process=match.get("process", ""),
                                            window_rect=win_rect_t,
                                            capture_rect=cap_rect_t,
                                            grid_cols=int(payload.get("grid_cols", 8)),
                                            grid_rows=int(payload.get("grid_rows", 6)),
                                            reason="uia_comerror_fallback",
                                        )
                                    except Exception:
                                        self._reply({"ok": False, "error": str(uia_exc), "window": match}, 400)
                                        return
                                else:
                                    self._reply({"ok": False, "error": str(uia_exc), "window": match}, 400)
                                    return
                            else:
                                raise uia_exc

                        if cap_thread is not None and insp is not None:
                            # Sync snapshot capture_rect/grid with actual captured frame (or disable grid if capture failed)
                            if (not capture_ok) or raw_img is None or tuple(insp.get("capture_rect") or ()) != tuple(cap_rect_t):
                                insp["grid"] = UIA.update_snapshot_capture(
                                    insp["snapshot_id"], cap_rect_t, bool(raw_img is not None and capture_ok)
                                )

                    # In screenshot="auto" mode: capture ONLY when UIA fell back to grid (GPU/Slate/Blender/UE5/empty UIA),
                    # then sync snapshot capture_rect/grid with actual captured rect and run password scan fail-closed.
                    want_shot = (shot_mode == "always") or (shot_mode == "auto" and insp.get("mode") == "grid_fallback")
                    if shot_mode == "auto" and want_shot:
                        t_cap = time.monotonic()
                        raw_img, cap_rect_t, capture_method, capture_ok = _capture_window_for_inspect(
                            thwnd, match.get("process", ""), win_rect_t, capture_mode=capture_mode
                        )
                        capture_ms = int((time.monotonic() - t_cap) * 1000)
                        if capture_method in ("blocked_tracker", "blocked_tracker_overlap"):
                            self._reply({
                                "ok": False,
                                "error": f"BLOCKED: read-only tracker window detected ({capture_method})",
                                "window": match,
                            }, 403)
                            return
                        if raw_img is not None and capture_ok:
                            # Re-inspect with exact actual capture_rect + full password scan so grid coords & redaction match 1:1
                            try:
                                insp = UIA.inspect_window(
                                    hwnd=thwnd,
                                    title=match["title"],
                                    process=match.get("process", ""),
                                    pid=int(match.get("pid", 0)),
                                    win_rect=win_rect_t,
                                    capture_rect=cap_rect_t,
                                    interactive_only=_parse_bool(payload.get("interactive_only"), True),
                                    include_offscreen=_parse_bool(payload.get("include_offscreen"), False),
                                    max_elements=int(payload.get("max_elements", 120)),
                                    max_depth=int(payload.get("max_depth", 18)),
                                    filter_text=payload.get("filter_text"),
                                    control_types=payload.get("control_types"),
                                    grid_fallback=str(payload.get("grid_fallback", "auto")),
                                    grid_cols=int(payload.get("grid_cols", 8)),
                                    grid_rows=int(payload.get("grid_rows", 6)),
                                    allow_grid=True,
                                    scan_all_passwords=True,
                                    timeout_sec=float(payload.get("timeout", 6.0)),
                                )
                            except uia_engine.UiaBlockedError as ube:
                                self._reply({"ok": False, "error": str(ube), "window": match}, 403)
                                return
                            except uia_engine.UiaError as ue:
                                self._reply({"ok": False, "error": str(ue), "window": match}, 400)
                                return
                        else:
                            # Capture failed: disable grid on snapshot so click_ui(grid_cell=...) cannot click unshown grid
                            insp["grid"] = UIA.update_snapshot_capture(insp["snapshot_id"], cap_rect_t, False)

                    # Final tracker check before returning screenshot/elements
                    if expected_pid is not None and _window_pid(thwnd) != expected_pid:
                        self._reply({"ok": False, "error": "feedback target changed"}, 409)
                        return
                    if _is_forbidden_tracker(_get_window_text(thwnd)):
                        self._reply({"ok": False, "error": "BLOCKED: window switched to read-only tracker during ui_inspect"}, 403)
                        return

                    if insp.get("live_title"):
                        match["title"] = insp.pop("live_title")
                    render_els = insp.pop("render_elements", [])
                    pw_rects = insp.pop("password_rects", [])
                    pw_scan_complete = bool(insp.pop("password_scan_complete", False))

                    # Fail-closed screenshot guard: omit JPEG if password redaction scan was incomplete
                    # or if window geometry changed between screenshot capture and UIA traversal.
                    win_rect_after = tuple(int(x) for x in win32gui.GetWindowRect(thwnd)) if win32gui.IsWindow(thwnd) else (0, 0, 0, 0)
                    shot_omit_reason: str | None = None
                    if want_shot and raw_img is not None and capture_ok:
                        if win_rect_after != win_rect_t:
                            shot_omit_reason = "window_geometry_changed"
                        elif not pw_scan_complete:
                            shot_omit_reason = f"incomplete_password_scan:{insp['stats'].get('truncated_reason') or 'unknown'}"
                    if shot_omit_reason is not None and insp.get("grid") is not None:
                        # v7.3: never leave an UNSEEN grid clickable (click_ui(grid_cell=...) would be blind)
                        try:
                            insp["grid"] = UIA.update_snapshot_capture(insp["snapshot_id"], cap_rect_t, False)
                        except Exception:
                            insp["grid"] = None

                    resp: dict[str, Any] = {
                        "ok": True,
                        "snapshot_id": insp["snapshot_id"],
                        "mode": insp["mode"],
                        "window": match,
                        "stats": insp["stats"],
                        "grid": insp["grid"],
                        "compact_tree": insp["compact_tree"],
                        "meta": {
                            "screenshot_mode": shot_mode,
                            "capture_method": capture_method,
                            "capture_ok": bool(capture_ok) if want_shot else None,
                            "capture_rect": list(cap_rect_t),
                            "som_drawn": False,
                            "grid_drawn": False,
                            "redacted_passwords": len(pw_rects),
                            "confirmed_passwords": int(insp["stats"].get("confirmed_passwords", 0)),
                            "unknown_input_masks": int(insp["stats"].get("unknown_input_masks", 0)),
                            "password_scan_complete": pw_scan_complete,
                            "timings_ms": {
                                "capture_ms": capture_ms,
                                "uia_ms": int(insp["stats"].get("uia_ms", 0)),
                                "render_ms": 0,
                                "encode_ms": 0,
                            },
                        },
                    }
                    if include_elements:
                        resp["elements"] = insp["elements"]

                    if want_shot and raw_img is not None and capture_ok and shot_omit_reason is None:
                        t_ren = time.monotonic()
                        # Redact target passwords AND any foreign windows occluding a screen capture BEFORE caching/scaling
                        redact_rects = list(pw_rects)
                        if capture_method in ("screen", "screen_fallback"):
                            occ_rects = _find_occluding_foreign_rects(thwnd, cap_rect_t)
                            if occ_rects:
                                redact_rects.extend(occ_rects)
                                resp["meta"]["occluded_foreign_masks"] = len(occ_rects)
                        work_base = uia_engine.redact_password_rects(raw_img, cap_rect_t, redact_rects) if redact_rects else raw_img
                        if payload.get("visual_text") is True:
                            resp["visual_text"] = screen_text.read(work_base)
                        _cache_inspect_raw(insp["snapshot_id"], {
                            "img": work_base,
                            "cap_rect": cap_rect_t,
                            "win_rect": win_rect_t,
                            "hwnd": thwnd,
                            "pid": int(match.get("pid", 0)),
                            "title": match["title"],
                            "process": match.get("process", ""),
                            "grid": insp["grid"],
                        })
                        max_w = payload.get("max_width", 1280)
                        max_w_int = int(max_w) if max_w is not None else None
                        if max_w_int is not None and max_w_int <= 0:
                            self._reply({"ok": False, "error": f"max_width must be > 0 (got {max_w_int})"}, 400)
                            return
                        w0, h0 = work_base.size
                        work_img = work_base
                        scale = 1.0
                        if max_w_int and w0 > max_w_int:
                            scale = w0 / float(max_w_int)
                            work_img = work_base.resize(
                                (max_w_int, max(1, int(round(h0 / scale)))),
                                Image.Resampling.BOX,
                            )
                        draw_som_now = want_som and len(render_els) > 0
                        draw_grid_now = insp["grid"] is not None
                        if draw_som_now or draw_grid_now:
                            work_img = uia_engine.render_som_and_grid_overlay(
                                work_img,
                                cap_rect_t,
                                render_els,
                                draw_som=draw_som_now,
                                grid=insp["grid"],
                                password_rects=None,  # already redacted at full resolution above
                            )
                        render_ms = int((time.monotonic() - t_ren) * 1000)
                        t_enc = time.monotonic()
                        jpg, iw, ih, enc_scale = _encode_jpeg_fit(
                            work_img,
                            max_width=None,
                            quality=int(payload.get("quality", 68)),
                            inline=_parse_bool(payload.get("inline"), False),
                            prefer_detail=payload.get("prefer_detail") is True,
                        )
                        encode_ms = int((time.monotonic() - t_enc) * 1000)
                        total_scale = round(scale * enc_scale, 6)
                        UIA.set_snapshot_image_metrics(insp["snapshot_id"], (iw, ih), total_scale)
                        resp["jpeg_b64"] = base64.b64encode(jpg).decode("ascii")
                        resp["meta"]["timings_ms"]["render_ms"] = render_ms
                        resp["meta"]["timings_ms"]["encode_ms"] = encode_ms
                        resp["meta"].update({
                            "orig_size": [w0, h0],
                            "img_size": [iw, ih],
                            "scale": total_scale,
                            "bytes": len(jpg),
                            "som_drawn": draw_som_now,
                            "grid_drawn": draw_grid_now,
                        })
                    elif shot_omit_reason is not None:
                        resp["meta"]["screenshot_omitted_reason"] = shot_omit_reason
                        resp["meta"]["warning"] = f"Screenshot omitted fail-closed ({shot_omit_reason})"
                    elif want_shot and not capture_ok:
                        resp["meta"]["warning"] = f"Screenshot unavailable ({capture_method}); focus window for DX12/OpenGL capture"

                    resp["elapsed_ms"] = int((time.monotonic() - t_ui) * 1000)
                    self._reply(resp)
                finally:
                    _INSPECT_SEM.release()
            elif self.path == "/batch":
                if OVERLAY.user_paused:
                    self._reply(OVERLAY.pause_reply_dict(), 423)
                    return
                actions = payload.get("actions", [])
                if not isinstance(actions, list) or len(actions) > MAX_BATCH_ACTIONS:
                    self._reply({"ok": False, "error": f"Invalid actions list (max {MAX_BATCH_ACTIONS})"}, 400)
                    return
                val_err = _validate_batch_actions(actions)
                feedback_pid = None
                if val_err is None:
                    try:
                        val_err = _validate_inspect_after(payload.get("inspect_after"))
                        if _wants_feedback(payload) and any(payload.get(k) is not None for k in ("screenshot_region", "screenshot_display")):
                            val_err = "window feedback supplies its own target-scoped screenshot"
                        if val_err is None and _wants_feedback(payload):
                            feedback_pid = _window_pid(int(payload["inspect_after"]["hwnd"]))
                            if not feedback_pid:
                                val_err = "feedback target must be an existing window before the batch"
                    except (TypeError, ValueError) as ia_ve:
                        val_err = f"inspect_after: invalid argument ({ia_ve})"
                if val_err is not None:
                    self._reply({"ok": False, "error": val_err}, 400)
                    return
                try:
                    shield_req = _parse_bool(payload.get("shield"), True)
                    # v7.1: Passive-only batches (wait/assert/burst_capture) do NOT steal user's mouse on another monitor
                    # unless caller explicitly asked for shield=True on a pure wait (e.g. Esc shield test).
                    _PASSIVE_OPS = frozenset({"wait_window", "assert_window", "wait_ui", "assert_ui", "wait_any", "burst_capture", "wait_clipboard", "assert_clipboard_seq"})
                    has_non_passive = any(str(a.get("op", "")) not in _PASSIVE_OPS for a in actions)
                    shield = shield_req and (has_non_passive or any(str(a.get("op", "")) == "wait" for a in actions))
                    restore_cursor = _parse_bool(payload.get("restore_cursor"), True)
                    restore_focus = _parse_bool(payload.get("restore_focus"), False)
                    allow_user_drag = _parse_bool(payload.get("allow_during_user_drag"), False)
                    raw_rcd = payload.get("restore_cursor_delay_sec")
                    restore_cursor_delay = (
                        None if raw_rcd is None
                        else _resolve_restore_delay(float(raw_rcd), POST_CLICK_RESTORE_DELAY_SEC)
                    )
                    min_glow = max(0.0, min(float(payload.get("min_glow_sec", 0.9)), 5.0))
                    max_dur = max(1.0, min(float(payload.get("max_duration_sec", 75.0)), 85.0))
                except (TypeError, ValueError) as ve:
                    self._reply({"ok": False, "error": f"Invalid batch option: {ve}"}, 400)
                    return
                owner = str(payload.get("owner") or payload.get("description") or "batch")[:64]
                got, cur_owner = OVERLAY.acquire_control(
                    owner,
                    wait_sec=float(payload.get("wait_lock_sec", 3.0)),
                    lease_id=payload.get("lease_id"),
                )
                if not got:
                    self._reply({"ok": False, "error": "busy", "owner": cur_owner}, 409)
                    return
                try:
                    if OVERLAY.user_paused:
                        self._reply(OVERLAY.pause_reply_dict(), 423)
                        return
                    # Fool-proof guard INSIDE control_lock (no TOCTOU while waiting for lock!):
                    if shield and not allow_user_drag:
                        def _user_holding_mouse() -> bool:
                            return any((int(user32.GetAsyncKeyState(vk)) & 0x8000) != 0 for vk in (0x01, 0x02, 0x04))
                        if _user_holding_mouse():
                            t_wait_btn = time.monotonic() + 0.16
                            while time.monotonic() < t_wait_btn and _user_holding_mouse():
                                time.sleep(0.02)
                            if _user_holding_mouse():
                                self._reply({
                                    "ok": False,
                                    "user_input_busy": True,
                                    "aborted": "user_input_busy: user is physically holding a mouse button — retry once user releases mouse",
                                }, 409)
                                return
                    try:
                        bounds = _monitor_bounds(payload.get("glow_display"))
                    except ValueError as ve:
                        self._reply({"ok": False, "error": str(ve)}, 400)
                        return
                    desc = str(payload.get("description") or _hud_text(f"Действий: {len(actions)}", f"Actions: {len(actions)}"))

                    t0 = time.monotonic()
                    batch_deadline = t0 + max_dur
                    log: list[str] = []
                    aborted: str | None = None
                    outcome_unknown: bool = False
                    last_confirmed_step: int = -1
                    failed_step: int | None = None
                    cb_seq_mark = int(user32.GetClipboardSequenceNumber())
                    last_cb_seq: int | None = None
                    last_cb_html_len: int = 0
                    glow_tail = 0.0
                    batch_orig_cursor: tuple[int, int] | None = _get_cursor() if restore_cursor else None
                    batch_orig_fg: int = int(win32gui.GetForegroundWindow() or 0) if restore_focus else 0
                    cursor_moved_by_batch = False
                    last_cursor_op: str | None = None
                    used_relative_3d_mouse = False
                    is_recipe_replay = bool(payload.get("_recipe_replay"))
                    password_steps: set[int] = set()
                    held = _HeldInputTracker()
                    burst_workers: list[tuple[int, _BurstCaptureWorker]] = []
                    burst_results: list[dict[str, Any]] = []
                    in_batch_shot: dict[str, Any] | None = None
                    release_errors: list[str] = []
                    skipped_steps: list[int] = []
                    wait_any_matches: list[dict[str, Any]] = []
                    stopped_on: dict[str, Any] | None = None
                    after_obj: dict[str, Any] | None = None

                    def _step_restore_opts(step_idx: int, step_act: dict[str, Any], target_proc: str = "") -> tuple[bool, float | None]:
                        """Defer cursor restore & 200ms Slate delay ONLY for known non-GPU/non-Figma apps inside a chain."""
                        if not restore_cursor:
                            return False, None
                        explicit = step_act.get("restore_delay_sec", restore_cursor_delay)
                        if explicit is not None:
                            return True, explicit
                        p_low = (target_proc or "").strip().lower()
                        # Unknown process or GPU/Slate/Figma -> ALWAYS keep full restore delay for maximum reliability
                        if (not p_low) or (p_low in uia_engine.GPU_GRID_PROCESSES) or ("figma" in p_low):
                            return True, None
                        if step_idx + 1 < len(actions):
                            nxt_op = actions[step_idx + 1].get("op")
                            if nxt_op in ("click", "click_rel", "click_ui", "invoke_ui", "type_ui", "scroll", "drag", "key", "type", "wait_ui", "assert_ui"):
                                return False, None
                        return True, None

                    def _proc_under_point(px: int, py: int) -> str:
                        try:
                            hit = int(user32.WindowFromPoint(wt.POINT(int(px), int(py))) or 0)
                            if not hit:
                                return ""
                            root_hit = int(user32.GetAncestor(hit, GA_ROOT) or hit)
                            pn, _ = _proc_name_for_hwnd(root_hit)
                            return pn
                        except Exception:
                            return ""

                    if not OVERLAY.begin_control(bounds, shield=shield, status_text=desc):
                        if OVERLAY.user_paused:
                            self._reply(OVERLAY.pause_reply_dict(), 423)
                        else:
                            self._reply({"ok": False, "error": "Failed to install safety hooks (Esc/shield)"}, 500)
                        return
                    try:
                        cur_step_idx: int | None = None
                        step_side_effect_started = False
                        for idx, act in enumerate(actions):
                            cur_step_idx = idx
                            step_side_effect_started = False
                            if OVERLAY.abort_event.is_set():
                                aborted = OVERLAY.abort_reason or "aborted"
                                failed_step = idx
                                log.append(f"ABORTED before {idx}: {aborted}")
                                break
                            rem_batch = batch_deadline - time.monotonic()
                            if rem_batch <= 0.0:
                                aborted = f"batch timed out after {max_dur:.1f}s before step {idx}"
                                failed_step = idx
                                log.append(f"TIMEOUT before {idx}: {aborted}")
                                break
                            op = act.get("op")
                            step = _hud_text("шаг", "step")
                            OVERLAY.set_hud("control", f"{desc} · {step} {idx + 1}/{len(actions)}: {op}", hold_sec=20.0)

                            # v7.3: skip_if — skip the step instantly when the target state is already reached
                            if act.get("skip_if") is not None:
                                sk_hit, sk_why = _eval_condition(act["skip_if"])
                                if sk_hit:
                                    skipped_steps.append(idx)
                                    log.append(f"{idx}:{op}->skipped (skip_if: {sk_why})")
                                    last_confirmed_step = idx
                                    continue

                            if op == "wait_any":
                                wa_conds = act["conditions"]
                                wa_to = min(max(0.0, float(act.get("timeout", 5.0))), max(0.0, rem_batch - 0.5))
                                wa_deadline = time.monotonic() + wa_to
                                wa_t0 = time.monotonic()
                                wa_hit: int | None = None
                                wa_label = ""
                                while True:
                                    if OVERLAY.abort_event.is_set():
                                        aborted = OVERLAY.abort_reason or "aborted"
                                        break
                                    for ci, cond in enumerate(wa_conds):
                                        c_hit, c_why = _eval_condition(cond)
                                        if c_hit:
                                            wa_hit, wa_label = ci, c_why
                                            break
                                    if wa_hit is not None or time.monotonic() >= wa_deadline:
                                        break
                                    OVERLAY.abort_event.wait(timeout=0.05)
                                if aborted is not None:
                                    failed_step = idx
                                    break
                                wa_ms = int((time.monotonic() - wa_t0) * 1000)
                                if wa_hit is None:
                                    aborted = f"wait_any timeout after {wa_ms}ms (none of {len(wa_conds)} conditions met)"
                                    failed_step = idx
                                    log.append(f"{idx}:wait_any->TIMEOUT ({wa_ms}ms)")
                                    break
                                wait_any_matches.append({"step": idx, "matched": wa_hit, "label": wa_label, "elapsed_ms": wa_ms})
                                log.append(f"{idx}:wait_any->[{wa_hit}] {wa_label} ({wa_ms}ms)")
                                if wa_hit in (act.get("stop_on") or []):
                                    stopped_on = {"step": idx, "condition": wa_hit, "label": wa_label}
                                    aborted = f"stopped_on_condition[{wa_hit}]: {wa_label}"
                                    failed_step = idx
                                    last_confirmed_step = idx
                                    break
                                last_confirmed_step = idx
                                continue

                            if op == "focus":
                                r = _focus_window(
                                    title_sub=act.get("title"),
                                    hwnd=act.get("hwnd"),
                                    match_mode=str(act.get("match_mode", "substring")),
                                    process=act.get("process"),
                                    strict_unique=is_recipe_replay,
                                )
                                log.append(f"{idx}:focus({act.get('title') or act.get('process') or act.get('hwnd')})->{r.get('ok')} hwnd={r.get('hwnd')} active={r.get('active_title')!r}")
                                if not r.get("ok"):
                                    aborted = r.get("error") or f"focus failed (active={r.get('active_title')!r})"
                                    break
                            elif op == "assert_window":
                                fg = win32gui.GetForegroundWindow()
                                cur_t = _get_window_text(fg)
                                if act.get("hwnd") is not None:
                                    ok = (int(fg) == int(act["hwnd"]))
                                else:
                                    ok = True
                                    if act.get("process"):
                                        fg_proc, _ = _proc_name_for_hwnd(int(fg))
                                        want_p = _normalize_title_loose(str(act["process"]))
                                        if want_p.endswith("exe") and str(act["process"]).strip().lower().endswith(".exe"):
                                            want_p = _normalize_title_loose(str(act["process"]).strip()[:-4])
                                        ok = (_normalize_title_loose(fg_proc) == want_p)
                                    if ok and act.get("title"):
                                        try:
                                            ok = _title_matches(cur_t, str(act["title"]), str(act.get("match_mode", "substring")))
                                        except WindowMatchError as wme:
                                            aborted = str(wme)
                                            break
                                log.append(f"{idx}:assert_window->{ok} active={cur_t!r}")
                                if not ok:
                                    aborted = f"assert_window failed: got {cur_t!r}"
                                    break
                            elif op == "open_uri":
                                uri = str(act["uri"])
                                uri_err = _validate_open_uri(uri)
                                if uri_err:
                                    aborted = f"BLOCKED: {uri_err}"
                                    break
                                if _is_forbidden_tracker(uri):
                                    aborted = "BLOCKED: read-only tracker URI is forbidden"
                                    break
                                os.startfile(uri)
                                log.append(f"{idx}:open_uri({uri[:68]})")
                            elif op == "launch":
                                cmd = act.get("cmd")
                                if isinstance(cmd, str):
                                    cmd = [cmd] + [str(a) for a in (act.get("args") or [])]
                                else:
                                    cmd = [str(x) for x in cmd]
                                if any(_is_forbidden_tracker(x) for x in cmd):
                                    aborted = "BLOCKED: read-only tracker launch argument is forbidden"
                                    break
                                DETACHED = 0x00000008 | 0x00000200
                                raw_env = act.get("env")
                                extra_env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else None
                                launch_env = system_ops.build_fresh_windows_env(extra_env=extra_env)
                                subprocess.Popen(cmd, cwd=act.get("cwd") or None, env=launch_env, creationflags=DETACHED, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                                log.append(f"{idx}:launch({cmd[0][:40]} args={len(cmd)-1})")
                            elif op == "wait_window":
                                w_title = act.get("title")
                                w_proc = act.get("process")
                                w_hwnd = int(act["hwnd"]) if act.get("hwnd") is not None else None
                                w_state = str(act.get("state", "foreground")).strip().lower()
                                try:
                                    w_mode = _validate_match_mode(str(act.get("match_mode", "substring")))
                                except WindowMatchError as wme:
                                    aborted = str(wme)
                                    break
                                to = min(max(0.0, float(act.get("timeout", 4.0))), rem_batch)
                                ts = time.monotonic()
                                matched, cur_t = False, ""
                                while True:
                                    if OVERLAY.abort_event.is_set():
                                        aborted = OVERLAY.abort_reason
                                        break
                                    if w_state == "foreground":
                                        fg_h = int(win32gui.GetForegroundWindow() or 0)
                                        cur_t = _get_window_text(fg_h)
                                        if w_hwnd is not None:
                                            if fg_h == w_hwnd:
                                                matched = True
                                                break
                                        else:
                                            proc_ok = True
                                            if w_proc:
                                                fg_p, _ = _proc_name_for_hwnd(fg_h)
                                                want_p = _normalize_title_loose(str(w_proc))
                                                if want_p.endswith("exe") and str(w_proc).strip().lower().endswith(".exe"):
                                                    want_p = _normalize_title_loose(str(w_proc).strip()[:-4])
                                                proc_ok = (_normalize_title_loose(fg_p) == want_p)
                                            title_ok = (not w_title) or _title_matches(cur_t, str(w_title), w_mode)
                                            if proc_ok and title_ok and (w_proc or w_title):
                                                matched = True
                                                break
                                    elif w_state == "exists":
                                        if w_hwnd is not None:
                                            m_ex = _inspect_hwnd_direct(w_hwnd)
                                        else:
                                            m_ex = _find_window(title_sub=w_title, match_mode=w_mode, process=w_proc)
                                        if m_ex is not None and not m_ex.get("cloaked"):
                                            cur_t = m_ex.get("title", "")
                                            matched = True
                                            break
                                        cur_t = _get_window_text(win32gui.GetForegroundWindow())
                                    elif w_state == "gone":
                                        if w_hwnd is not None:
                                            # Explicit hwnd: truly gone ONLY when Win32 destroys the handle (not merely hidden/cloaked)
                                            still_open = bool(win32gui.IsWindow(w_hwnd))
                                            cur_t = _get_window_text(w_hwnd) if still_open else ""
                                        else:
                                            m_ex = _find_window(title_sub=w_title, match_mode=w_mode, process=w_proc)
                                            still_open = (m_ex is not None and not m_ex.get("cloaked"))
                                            cur_t = m_ex.get("title", "") if m_ex else ""
                                        if not still_open:
                                            matched = True
                                            break
                                    if time.monotonic() - ts >= to:
                                        break
                                    time.sleep(0.025)
                                label = w_title or w_proc or f"hwnd={w_hwnd}"
                                log.append(f"{idx}:wait_window({label},{w_mode},state={w_state})->{matched} ({int((time.monotonic()-ts)*1000)}ms)")
                                if aborted or not matched:
                                    aborted = aborted or f"wait_window({w_state}) timed out (last={cur_t!r})"
                                    break
                            elif op == "wait_clipboard":
                                expect = str(act.get("expect", "any")).lower()
                                to = min(max(0.0, float(act.get("timeout", 3.0))), rem_batch)
                                max_b = int(act.get("max_bytes", 0))
                                ts = time.monotonic()
                                matched, info = False, {}
                                while time.monotonic() - ts < to:
                                    if OVERLAY.abort_event.is_set():
                                        aborted = OVERLAY.abort_reason
                                        break
                                    # Only read clipboard AFTER sequence number actually advances (never trigger delayed render on stale data)
                                    if int(user32.GetClipboardSequenceNumber()) != cb_seq_mark:
                                        info = _clipboard_op("info")
                                        if info.get("ok") and not info.get("busy"):
                                            seq_after = int(info.get("seq", 0))
                                            if seq_after != cb_seq_mark and (expect != "figmeta" or info.get("has_figmeta")):
                                                matched = True
                                                break
                                    time.sleep(0.02)
                                hlen = int(info.get("html_len", 0))
                                if matched:
                                    last_cb_seq = int(info.get("seq", user32.GetClipboardSequenceNumber()))
                                    last_cb_html_len = hlen
                                log.append(f"{idx}:wait_clipboard({expect})->{matched} (seq={last_cb_seq}, html_len={hlen}, owner={info.get('owner_hwnd')})")
                                if aborted or not matched:
                                    aborted = aborted or "wait_clipboard failed"
                                    break
                                if max_b > 0 and hlen > max_b:
                                    aborted = f"clipboard payload {hlen} > max_bytes={max_b}"
                                    break
                            elif op == "assert_clipboard_seq":
                                want_seq = int(act["seq"])
                                cur_seq = int(user32.GetClipboardSequenceNumber())
                                if cur_seq != want_seq:
                                    aborted = f"clipboard_seq mismatch: expected {want_seq}, got {cur_seq}"
                                    log.append(f"{idx}:assert_clipboard_seq->{aborted}")
                                    break
                                if str(act.get("expect", "")).lower() == "figmeta":
                                    info = _clipboard_op("info")
                                    if not info.get("ok") or not info.get("has_figmeta"):
                                        aborted = "assert_clipboard_seq failed: clipboard missing figmeta"
                                        log.append(f"{idx}:assert_clipboard_seq->{aborted}")
                                        break
                                    seq_after = int(info.get("seq", cur_seq))
                                    if seq_after != want_seq:
                                        aborted = f"clipboard_seq shifted during read: expected {want_seq}, got {seq_after} (owner={info.get('owner_hwnd')})"
                                        log.append(f"{idx}:assert_clipboard_seq->{aborted}")
                                        break
                                    want_hash = act.get("sha256")
                                    if want_hash and info.get("figmeta_sha256") != str(want_hash):
                                        aborted = f"clipboard_seq figmeta hash mismatch"
                                        log.append(f"{idx}:assert_clipboard_seq->{aborted}")
                                        break
                                log.append(f"{idx}:assert_clipboard_seq({want_seq})->ok")
                            elif op == "click":
                                cx, cy = int(act["x"]), int(act["y"])
                                trk_err = _check_point_not_tracker(cx, cy)
                                if trk_err:
                                    aborted = trk_err
                                    break
                                pt_proc = _proc_under_point(cx, cy)
                                r_step, d_step = _step_restore_opts(idx, act, pt_proc)
                                cursor_moved_by_batch = True
                                step_side_effect_started = True
                                _atomic_phantom_click(
                                    OVERLAY, cx, cy,
                                    button=str(act.get("button", "left")),
                                    clicks=max(1, min(int(act.get("clicks", 1)), 5)),
                                    mods=act.get("mods"),
                                    restore_user_cursor=r_step,
                                    restore_delay_sec=d_step,
                                )
                                log.append(f"{idx}:click({cx},{cy})")
                            elif op == "click_rel":
                                try:
                                    match = _find_window(
                                        title_sub=act.get("title"),
                                        hwnd=act.get("hwnd"),
                                        match_mode=str(act.get("match_mode", "substring")),
                                    )
                                except WindowMatchError as wme:
                                    aborted = str(wme)
                                    break
                                if not match:
                                    aborted = f"click_rel window not found: {act.get('title') or act.get('hwnd')!r}"
                                    break
                                if _is_forbidden_tracker(match["title"]):
                                    aborted = "BLOCKED: read-only tracker window is forbidden"
                                    break
                                wl, wt_, wr, wb = win32gui.GetWindowRect(match["hwnd"])
                                ww, wh = max(1, wr - wl), max(1, wb - wt_)
                                rx, ry = float(act["rx"]), float(act["ry"])
                                if rx < 0.0:
                                    tx = wr + int(round(rx))
                                elif 0.0 <= rx <= 1.0:
                                    tx = wl + min(ww - 1, int(round(ww * rx)))
                                else:
                                    tx = wl + int(round(rx))
                                if ry < 0.0:
                                    ty = wb + int(round(ry))
                                elif 0.0 <= ry <= 1.0:
                                    ty = wt_ + min(wh - 1, int(round(wh * ry)))
                                else:
                                    ty = wt_ + int(round(ry))
                                # Win32 GetWindowRect right/bottom are exclusive: strictly [wl, wr) x [wt_, wb)
                                if not (wl <= tx < wr and wt_ <= ty < wb):
                                    aborted = f"click_rel point ({tx},{ty}) outside exclusive window rect [{wl},{wt_},{wr},{wb})"
                                    break
                                hit_ok, hit_err = _verify_point_hits_window(tx, ty, int(match["hwnd"]), match.get("pid"))
                                if not hit_ok:
                                    aborted = f"click_rel target check failed: {hit_err}"
                                    break
                                r_step, d_step = _step_restore_opts(idx, act, match.get("process", ""))
                                cursor_moved_by_batch = True
                                step_side_effect_started = True
                                _atomic_phantom_click(
                                    OVERLAY, tx, ty,
                                    button=str(act.get("button", "left")),
                                    clicks=max(1, min(int(act.get("clicks", 1)), 5)),
                                    mods=act.get("mods"),
                                    restore_user_cursor=r_step,
                                    restore_delay_sec=d_step,
                                )
                                log.append(f"{idx}:click_rel({match['title'][:24]}@{tx},{ty})")
                            elif op == "phantom_move" or op == "move":
                                OVERLAY.set_phantom(int(act["x"]), int(act["y"]), clicked=False, hold_sec=3.5)
                                if op == "move":
                                    cursor_moved_by_batch = True
                                    last_cursor_op = "move"
                                    _move_physical_cursor(int(act["x"]), int(act["y"]))
                                log.append(f"{idx}:{op}({act['x']},{act['y']})")
                            elif op == "scroll":
                                sx, sy = int(act["x"]), int(act["y"])
                                trk_err = _check_point_not_tracker(sx, sy)
                                if trk_err:
                                    aborted = trk_err
                                    break
                                _atomic_phantom_scroll(OVERLAY, sx, sy, dy=int(act.get("dy", -3)), dx=int(act.get("dx", 0)), restore_user_cursor=restore_cursor)
                                log.append(f"{idx}:scroll({sx},{sy},dy={act.get('dy', -3)})")
                            elif op == "drag":
                                dx1, dy1, dx2, dy2 = int(act["x1"]), int(act["y1"]), int(act["x2"]), int(act["y2"])
                                trk_err = _check_point_not_tracker(dx1, dy1) or _check_point_not_tracker(dx2, dy2)
                                if trk_err:
                                    aborted = trk_err
                                    break
                                _atomic_phantom_drag(
                                    OVERLAY, dx1, dy1, dx2, dy2,
                                    steps=max(2, min(int(act.get("steps", 8)), 120)),
                                    duration=max(0.02, min(float(act.get("duration", 0.14)), 10.0)),
                                    mods=act.get("mods"),
                                    restore_user_cursor=restore_cursor,
                                    deadline=batch_deadline,
                                    restore_delay_sec=act.get("restore_delay_sec", restore_cursor_delay),
                                )
                                log.append(f"{idx}:drag({dx1},{dy1}->{dx2},{dy2})")
                            elif op == "key":
                                trk_err = _check_foreground_not_tracker()
                                if trk_err:
                                    aborted = trk_err
                                    break
                                ks = str(act["keys"])
                                norm = ks.strip().lower().replace(" ", "")
                                if norm in SELECT_ALL_ALIASES and not _parse_bool(act.get("allow_select_all"), False):
                                    aborted = "Refusing blind ctrl+a without allow_select_all=True"
                                    break
                                if norm in COPY_CUT_ALIASES:
                                    cb_seq_mark = int(user32.GetClipboardSequenceNumber())
                                use_sc = _parse_bool(act.get("scancode"), False)
                                _press_combo(ks, repeat=max(1, min(int(act.get("repeat", 1)), 50)), abort_event=OVERLAY.abort_event, scancode=use_sc)
                                log.append(f"{idx}:key({ks}" + (",sc" if use_sc else "") + ")")
                            elif op == "key_hold":
                                trk_err = _check_foreground_not_tracker()
                                if trk_err:
                                    aborted = trk_err
                                    break
                                tgt_h = int(act["target_hwnd"]) if act.get("target_hwnd") is not None else None
                                if tgt_h is not None and int(win32gui.GetForegroundWindow() or 0) != tgt_h:
                                    aborted = f"key_hold aborted: foreground window != target_hwnd={tgt_h}"
                                    break
                                kh_key = _normalize_key_combo(str(act["key"]))
                                kh_ms = max(10, min(int(act.get("ms", 300)), int(rem_batch * 1000)))
                                kh_sc = _parse_bool(act.get("scancode"), True)
                                kh_mods = [str(m).strip().lower() for m in (act.get("mods") or [])]
                                step_side_effect_started = True
                                try:
                                    for m in kh_mods:
                                        held.key_down(VK_MAP[m], scancode=kh_sc)
                                        time.sleep(0.006)
                                    for part in kh_key.split("+"):
                                        held.key_down(VK_MAP[part], scancode=kh_sc)
                                    t_end = time.monotonic() + (kh_ms / 1000.0)
                                    while time.monotonic() < t_end:
                                        if OVERLAY.abort_event.wait(timeout=min(0.02, max(0.001, t_end - time.monotonic()))):
                                            aborted = OVERLAY.abort_reason or "aborted"
                                            break
                                        if tgt_h is not None and int(win32gui.GetForegroundWindow() or 0) != tgt_h:
                                            aborted = f"key_hold lost focus from target_hwnd={tgt_h}"
                                            break
                                finally:
                                    step_rel_errs = held.release_all()
                                    if step_rel_errs:
                                        release_errors.extend(step_rel_errs)
                                        if aborted is None:
                                            aborted = f"input_release_failed: {'; '.join(step_rel_errs)}"
                                        outcome_unknown = True
                                log.append(f"{idx}:key_hold({kh_key},{kh_ms}ms,sc={kh_sc})")
                                if aborted is not None:
                                    break
                            elif op == "mouse_rel":
                                trk_err = _check_foreground_not_tracker()
                                if trk_err:
                                    aborted = trk_err
                                    break
                                tgt_h = int(act["target_hwnd"]) if act.get("target_hwnd") is not None else None
                                if tgt_h is not None and int(win32gui.GetForegroundWindow() or 0) != tgt_h:
                                    aborted = f"mouse_rel aborted: foreground window != target_hwnd={tgt_h}"
                                    break
                                mr_mods = [str(m).strip().lower() for m in (act.get("mods") or [])]
                                used_relative_3d_mouse = True
                                step_side_effect_started = True
                                sx, sy, mr_err = 0, 0, None
                                try:
                                    for m in mr_mods:
                                        held.key_down(VK_MAP[m], scancode=True)
                                        time.sleep(0.006)
                                    sx, sy, mr_err = _mouse_rel_move(
                                        dx=int(act.get("dx", 0)),
                                        dy=int(act.get("dy", 0)),
                                        ms=int(act.get("ms", 200)),
                                        steps=int(act.get("steps", 12)),
                                        abort_event=OVERLAY.abort_event,
                                        check_hwnd=tgt_h,
                                    )
                                finally:
                                    if mr_mods:
                                        step_rel_errs = held.release_all()
                                        if step_rel_errs:
                                            release_errors.extend(step_rel_errs)
                                            if aborted is None:
                                                aborted = f"input_release_failed: {'; '.join(step_rel_errs)}"
                                            outcome_unknown = True
                                log.append(f"{idx}:mouse_rel({sx},{sy}" + (f",mods={mr_mods}" if mr_mods else "") + ")")
                                if mr_err is not None and aborted is None:
                                    aborted = OVERLAY.abort_reason or mr_err
                                if aborted is not None:
                                    break
                            elif op == "mouse_hold":
                                trk_err = _check_foreground_not_tracker()
                                if trk_err:
                                    aborted = trk_err
                                    break
                                cx_mh, cy_mh = _get_cursor()
                                trk_pt_err = _check_point_not_tracker(cx_mh, cy_mh)
                                if trk_pt_err:
                                    aborted = trk_pt_err
                                    break
                                tgt_h = int(act["target_hwnd"]) if act.get("target_hwnd") is not None else None
                                if tgt_h is not None:
                                    if int(win32gui.GetForegroundWindow() or 0) != tgt_h:
                                        aborted = f"mouse_hold aborted: foreground window != target_hwnd={tgt_h}"
                                        break
                                    ok_mh_hit, mh_hit_err = _verify_point_hits_window(cx_mh, cy_mh, tgt_h)
                                    if not ok_mh_hit:
                                        aborted = f"mouse_hold aborted: cursor ({cx_mh},{cy_mh}) not over target_hwnd={tgt_h} ({mh_hit_err})"
                                        break
                                mh_btn = str(act.get("button", "left")).strip().lower()
                                mh_ms = max(10, min(int(act.get("ms", 300)), int(rem_batch * 1000)))
                                mh_mods = [str(m).strip().lower() for m in (act.get("mods") or [])]
                                mh_move = act.get("move")
                                if mh_move:
                                    used_relative_3d_mouse = True
                                step_side_effect_started = True
                                try:
                                    for m in mh_mods:
                                        held.key_down(VK_MAP[m], scancode=True)
                                        time.sleep(0.006)
                                    held.mouse_down(mh_btn)
                                    if isinstance(mh_move, dict):
                                        _sx, _sy, mr_err = _mouse_rel_move(
                                            dx=int(mh_move.get("dx", 0)),
                                            dy=int(mh_move.get("dy", 0)),
                                            ms=int(mh_move.get("ms", mh_ms)),
                                            steps=int(mh_move.get("steps", 14)),
                                            abort_event=OVERLAY.abort_event,
                                            check_hwnd=tgt_h,
                                        )
                                        if mr_err is not None:
                                            aborted = OVERLAY.abort_reason or mr_err
                                    else:
                                        t_end = time.monotonic() + (mh_ms / 1000.0)
                                        while time.monotonic() < t_end:
                                            if OVERLAY.abort_event.wait(timeout=min(0.02, max(0.001, t_end - time.monotonic()))):
                                                aborted = OVERLAY.abort_reason or "aborted"
                                                break
                                            if tgt_h is not None and int(win32gui.GetForegroundWindow() or 0) != tgt_h:
                                                aborted = f"mouse_hold lost focus from target_hwnd={tgt_h}"
                                                break
                                finally:
                                    step_rel_errs = held.release_all()
                                    if step_rel_errs:
                                        release_errors.extend(step_rel_errs)
                                        if aborted is None:
                                            aborted = f"input_release_failed: {'; '.join(step_rel_errs)}"
                                        outcome_unknown = True
                                log.append(f"{idx}:mouse_hold({mh_btn},{mh_ms}ms)")
                                if aborted is not None:
                                    break
                            elif op == "burst_capture":
                                out_p, p_err = _resolve_validated_local_path(str(act["dir"]))
                                if p_err or out_p is None:
                                    aborted = f"burst_capture invalid dir: {p_err}"
                                    break
                                if act.get("region") is not None:
                                    br = [int(v) for v in act["region"]]
                                    b_rect = (br[0], br[1], br[2], br[3])
                                elif act.get("hwnd") is not None:
                                    bh = int(act["hwnd"])
                                    if not win32gui.IsWindow(bh):
                                        aborted = f"burst_capture window hwnd={bh} not found"
                                        break
                                    b_rect = tuple(int(v) for v in win32gui.GetWindowRect(bh))
                                else:
                                    b_rect = _monitor_bounds(act.get("display"))
                                if (b_rect[2] - b_rect[0]) * (b_rect[3] - b_rect[1]) > _MAX_SCREENSHOT_PIXELS:
                                    aborted = f"burst_capture rect exceeds maximum {_MAX_SCREENSHOT_PIXELS} pixels"
                                    break
                                if _any_forbidden_window_overlapping(b_rect):
                                    aborted = "BLOCKED: read-only tracker window overlaps burst_capture region"
                                    break
                                bw = _BurstCaptureWorker(
                                    out_dir=out_p,
                                    prefix=_sanitize_burst_prefix(act.get("prefix") or "frame"),
                                    count=int(act.get("count", 6)),
                                    interval_ms=int(act.get("interval_ms", 90)),
                                    rect=b_rect,
                                    quality=int(act.get("quality", 88)),
                                    abort_event=OVERLAY.abort_event,
                                )
                                bw.start_and_wait_ready()
                                burst_workers.append((idx, bw))
                                log.append(f"{idx}:burst_capture(started count={bw.count} @{int(bw.interval_sec*1000)}ms)")
                            elif op == "type":
                                trk_err = _check_foreground_not_tracker()
                                if trk_err:
                                    aborted = trk_err
                                    break
                                if _parse_bool(act.get("clear"), False):
                                    if not _parse_bool(act.get("allow_select_all"), False):
                                        aborted = "Refusing type(clear=True) without allow_select_all=True"
                                        break
                                    _press_combo("ctrl+a", abort_event=OVERLAY.abort_event)
                                    time.sleep(0.010)
                                    _press_combo("backspace", abort_event=OVERLAY.abort_event)
                                    time.sleep(0.010)
                                def _check_fg_still_safe() -> None:
                                    e = _check_foreground_not_tracker()
                                    if e:
                                        raise InputBlockedError(e)
                                _type_unicode(str(act.get("text", "")), abort_event=OVERLAY.abort_event, reverify_focus=_check_fg_still_safe)
                                if _parse_bool(act.get("enter"), False) and not OVERLAY.abort_event.is_set():
                                    trk_err = _check_foreground_not_tracker()
                                    if trk_err:
                                        aborted = trk_err
                                        break
                                    time.sleep(0.010)
                                    _press_combo("enter", abort_event=OVERLAY.abort_event)
                                log.append(f"{idx}:type(len={len(str(act.get('text', '')))})")
                            elif op == "wait":
                                wait_sec = min(max(0.0, min(float(act.get("sec", 0.3)), 15.0)), rem_batch)
                                if OVERLAY.abort_event.wait(timeout=wait_sec):
                                    aborted = OVERLAY.abort_reason or "aborted"
                                    break
                                log.append(f"{idx}:wait({act.get('sec', 0.3)}s)")
                            elif op in ("click_ui", "hover_ui", "scroll_ui", "invoke_ui", "type_ui"):
                                if UIA is None:
                                    aborted = f"{op}: UIA engine not initialized"
                                    break
                                ui_hwnd: int | None = None
                                if act.get("hwnd") is not None or act.get("title") or act.get("process"):
                                    try:
                                        m_ui = _find_window(
                                            title_sub=act.get("title"),
                                            hwnd=act.get("hwnd"),
                                            match_mode=str(act.get("match_mode", "substring")),
                                            process=act.get("process"),
                                            strict_unique=is_recipe_replay,
                                        )
                                    except WindowMatchError as wme:
                                        aborted = str(wme)
                                        break
                                    if not m_ui:
                                        aborted = f"{op} window not found: {act.get('title') or act.get('process') or act.get('hwnd')!r}"
                                        break
                                    if _is_forbidden_tracker(m_ui["title"]):
                                        aborted = "BLOCKED: read-only tracker window is forbidden"
                                        break
                                    ui_hwnd = int(m_ui["hwnd"])

                                mark_raw = act.get("mark_id")
                                if mark_raw is None:
                                    mark_raw = act.get("element_id")
                                if mark_raw is None:
                                    mark_raw = act.get("id")
                                mark_id_val = int(mark_raw) if mark_raw is not None else None
                                snap_id_val = act.get("snapshot_id")
                                step_to = min(max(0.0, float(act.get("timeout", 0.0))), max(0.0, rem_batch - 0.5))

                                try:
                                    is_quiet_ui = _parse_bool(act.get("quiet"), False)
                                    if op == "click_ui":
                                        btn_name = str(act.get("button", "left"))
                                        n_clicks = max(1, min(int(act.get("clicks", 1)), 5))
                                        mods_list = act.get("mods") or []
                                        if is_quiet_ui and mods_list:
                                            aborted = "click_ui(quiet=True) does not support modifier keys (`mods`)"
                                            break

                                        # Focus target window BEFORE resolving coordinates so raising/restoring never shifts click point
                                        if not is_quiet_ui and _parse_bool(act.get("focus_window"), True):
                                            pre_hwnd = ui_hwnd
                                            has_snap_ref = (mark_id_val is not None or act.get("grid_cell") is not None or act.get("pixel") is not None or snap_id_val is not None)
                                            if pre_hwnd is None and has_snap_ref:
                                                snap_info = UIA.get_snapshot_hwnd(
                                                    snap_id_val,
                                                    hwnd=ui_hwnd,
                                                    require_explicit=(mark_id_val is not None or act.get("grid_cell") is not None or act.get("pixel") is not None),
                                                    abort_event=OVERLAY.abort_event,
                                                )
                                                pre_hwnd = int(snap_info["hwnd"])
                                                snap_id_val = snap_info["snapshot_id"]
                                            if pre_hwnd is not None and int(win32gui.GetForegroundWindow()) != pre_hwnd:
                                                fr = _focus_window(hwnd=pre_hwnd)
                                                if not fr.get("ok"):
                                                    aborted = fr.get("error") or f"click_ui focus failed (active={fr.get('active_title')!r})"
                                                    break
                                                time.sleep(0.035)

                                        tgt = UIA.resolve_click_target(
                                            hwnd=ui_hwnd,
                                            snapshot_id=snap_id_val,
                                            mark_id=mark_id_val,
                                            grid_cell=act.get("grid_cell"),
                                            pixel=act.get("pixel"),
                                            rx=float(act.get("rx", 0.5)),
                                            ry=float(act.get("ry", 0.5)),
                                            name=act.get("name"),
                                            exact_name=_parse_bool(act.get("exact_name"), False),
                                            automation_id=act.get("automation_id"),
                                            control_type=act.get("control_type"),
                                            index=int(act.get("index", 0)),
                                            timeout=step_to,
                                            abort_event=OVERLAY.abort_event,
                                        )
                                        if tgt.get("snapshot_id"):
                                            snap_id_val = tgt["snapshot_id"]
                                        if is_quiet_ui:
                                            for ci in range(n_clicks):
                                                if OVERLAY.abort_event.is_set():
                                                    break
                                                _quiet_click_hwnd(OVERLAY, int(tgt["hwnd"]), int(tgt["x"]), int(tgt["y"]), button=btn_name)
                                                if ci < n_clicks - 1:
                                                    time.sleep(0.04)
                                            log.append(f"{idx}:click_ui(quiet posted x{n_clicks} {tgt.get('label')}@{tgt['x']},{tgt['y']})")
                                        else:
                                            if _parse_bool(act.get("focus_window"), True) and int(win32gui.GetForegroundWindow()) != int(tgt["hwnd"]):
                                                fr = _focus_window(hwnd=int(tgt["hwnd"]))
                                                if not fr.get("ok"):
                                                    aborted = fr.get("error") or f"click_ui focus failed (active={fr.get('active_title')!r})"
                                                    break
                                                time.sleep(0.035)
                                                # Re-resolve fresh coordinates after late focus using pinned snapshot_id
                                                tgt = UIA.resolve_click_target(
                                                    hwnd=int(tgt["hwnd"]),
                                                    snapshot_id=snap_id_val,
                                                    mark_id=mark_id_val,
                                                    grid_cell=act.get("grid_cell"),
                                                    pixel=act.get("pixel"),
                                                    rx=float(act.get("rx", 0.5)),
                                                    ry=float(act.get("ry", 0.5)),
                                                    name=act.get("name"),
                                                    exact_name=_parse_bool(act.get("exact_name"), False),
                                                    automation_id=act.get("automation_id"),
                                                    control_type=act.get("control_type"),
                                                    index=int(act.get("index", 0)),
                                                    timeout=0.0,
                                                    abort_event=OVERLAY.abort_event,
                                                )
                                            hit_ok, hit_err = _verify_point_hits_window(int(tgt["x"]), int(tgt["y"]), int(tgt["hwnd"]), tgt.get("pid"))
                                            if not hit_ok:
                                                aborted = f"click_ui target check failed: {hit_err}"
                                                break
                                            tgt_proc, click_pid = _proc_name_for_hwnd(int(tgt["hwnd"]))
                                            r_step, d_step = _step_restore_opts(idx, act, tgt_proc)
                                            cursor_moved_by_batch = True
                                            step_side_effect_started = True
                                            if tgt_proc.lower() == "material_maker" and btn_name == "left" and n_clicks == 1 and not mods_list:
                                                _prepare_material_alert_click(OVERLAY, int(tgt["hwnd"]), click_pid, int(tgt["x"]), int(tgt["y"]))
                                            _atomic_phantom_click(
                                                OVERLAY, int(tgt["x"]), int(tgt["y"]),
                                                button=btn_name,
                                                clicks=n_clicks,
                                                mods=mods_list or None,
                                                restore_user_cursor=r_step,
                                                restore_delay_sec=d_step,
                                            )
                                            log.append(f"{idx}:click_ui(sent {tgt.get('label')}@{tgt['x']},{tgt['y']})")
                                    elif op in ("hover_ui", "scroll_ui"):
                                        if _parse_bool(act.get("focus_window"), True):
                                            pre_hwnd = ui_hwnd
                                            has_snap_ref = (mark_id_val is not None or act.get("grid_cell") is not None or act.get("pixel") is not None or snap_id_val is not None)
                                            if pre_hwnd is None and has_snap_ref:
                                                snap_info = UIA.get_snapshot_hwnd(
                                                    snap_id_val,
                                                    hwnd=ui_hwnd,
                                                    require_explicit=(mark_id_val is not None or act.get("grid_cell") is not None or act.get("pixel") is not None),
                                                    abort_event=OVERLAY.abort_event,
                                                )
                                                pre_hwnd = int(snap_info["hwnd"])
                                                snap_id_val = snap_info["snapshot_id"]
                                            if pre_hwnd is not None and int(win32gui.GetForegroundWindow()) != pre_hwnd:
                                                fr = _focus_window(hwnd=pre_hwnd)
                                                if not fr.get("ok"):
                                                    aborted = fr.get("error") or f"{op} focus failed (active={fr.get('active_title')!r})"
                                                    break
                                                time.sleep(0.035)

                                        tgt = UIA.resolve_click_target(
                                            hwnd=ui_hwnd,
                                            snapshot_id=snap_id_val,
                                            mark_id=mark_id_val,
                                            grid_cell=act.get("grid_cell"),
                                            pixel=act.get("pixel"),
                                            rx=float(act.get("rx", 0.5)),
                                            ry=float(act.get("ry", 0.5)),
                                            name=act.get("name"),
                                            exact_name=_parse_bool(act.get("exact_name"), False),
                                            automation_id=act.get("automation_id"),
                                            control_type=act.get("control_type"),
                                            index=int(act.get("index", 0)),
                                            timeout=step_to,
                                            abort_event=OVERLAY.abort_event,
                                        )
                                        if tgt.get("snapshot_id"):
                                            snap_id_val = tgt["snapshot_id"]
                                        if _parse_bool(act.get("focus_window"), True) and int(win32gui.GetForegroundWindow()) != int(tgt["hwnd"]):
                                            fr = _focus_window(hwnd=int(tgt["hwnd"]))
                                            if not fr.get("ok"):
                                                aborted = fr.get("error") or f"{op} focus failed (active={fr.get('active_title')!r})"
                                                break
                                            time.sleep(0.035)
                                            tgt = UIA.resolve_click_target(
                                                hwnd=int(tgt["hwnd"]),
                                                snapshot_id=snap_id_val,
                                                mark_id=mark_id_val,
                                                grid_cell=act.get("grid_cell"),
                                                pixel=act.get("pixel"),
                                                rx=float(act.get("rx", 0.5)),
                                                ry=float(act.get("ry", 0.5)),
                                                name=act.get("name"),
                                                exact_name=_parse_bool(act.get("exact_name"), False),
                                                automation_id=act.get("automation_id"),
                                                control_type=act.get("control_type"),
                                                index=int(act.get("index", 0)),
                                                timeout=0.0,
                                                abort_event=OVERLAY.abort_event,
                                            )
                                        tx, ty = int(tgt["x"]), int(tgt["y"])
                                        trk_err = _check_point_not_tracker(tx, ty)
                                        if trk_err:
                                            aborted = trk_err
                                            break
                                        hit_ok, hit_err = _verify_point_hits_window(tx, ty, int(tgt["hwnd"]), tgt.get("pid"))
                                        if not hit_ok:
                                            aborted = f"{op} target check failed: {hit_err}"
                                            break
                                        tgt_proc, _ = _proc_name_for_hwnd(int(tgt["hwnd"]))
                                        r_step, _d_step = _step_restore_opts(idx, act, tgt_proc)
                                        cursor_moved_by_batch = True
                                        step_side_effect_started = True
                                        if op == "hover_ui":
                                            last_cursor_op = "hover_ui"
                                            OVERLAY.set_phantom(tx, ty, clicked=False, hold_sec=3.5)
                                            _move_physical_cursor(tx, ty)
                                            log.append(f"{idx}:hover_ui({tgt.get('label')}@{tx},{ty})")
                                        else:
                                            last_cursor_op = "scroll_ui"
                                            s_dy = int(act.get("dy", -3))
                                            s_dx = int(act.get("dx", 0))
                                            _atomic_phantom_scroll(OVERLAY, tx, ty, dy=s_dy, dx=s_dx, restore_user_cursor=r_step)
                                            log.append(f"{idx}:scroll_ui({tgt.get('label')}@{tx},{ty},dy={s_dy})")
                                    elif op == "invoke_ui":
                                        allow_fb = False if is_quiet_ui else _parse_bool(act.get("fallback_click"), True)
                                        res_inv = UIA.invoke_element(
                                            hwnd=ui_hwnd,
                                            snapshot_id=snap_id_val,
                                            mark_id=mark_id_val,
                                            name=act.get("name"),
                                            exact_name=_parse_bool(act.get("exact_name"), False),
                                            automation_id=act.get("automation_id"),
                                            control_type=act.get("control_type"),
                                            index=int(act.get("index", 0)),
                                            action=str(act.get("action", "auto")),
                                            timeout=step_to,
                                            abort_event=OVERLAY.abort_event,
                                        )
                                        if res_inv.get("snapshot_id"):
                                            snap_id_val = res_inv["snapshot_id"]
                                        if res_inv.get("invoked"):
                                            OVERLAY.set_phantom(int(res_inv["x"]), int(res_inv["y"]), clicked=True, hold_sec=2.5)
                                            log.append(f"{idx}:invoke_ui({res_inv.get('name')!r})->{res_inv.get('pattern')}")
                                        elif allow_fb:
                                            if int(win32gui.GetForegroundWindow()) != int(res_inv["hwnd"]):
                                                fr = _focus_window(hwnd=int(res_inv["hwnd"]))
                                                if not fr.get("ok"):
                                                    aborted = fr.get("error") or "invoke_ui fallback focus failed"
                                                    break
                                                time.sleep(0.035)
                                            # Re-resolve fresh visible coordinates AFTER focus before fallback physical click
                                            tgt_fb = UIA.resolve_click_target(
                                                hwnd=int(res_inv["hwnd"]),
                                                snapshot_id=snap_id_val,
                                                mark_id=mark_id_val,
                                                name=act.get("name"),
                                                exact_name=_parse_bool(act.get("exact_name"), False),
                                                automation_id=act.get("automation_id"),
                                                control_type=act.get("control_type"),
                                                index=int(act.get("index", 0)),
                                                timeout=0.0,
                                                abort_event=OVERLAY.abort_event,
                                            )
                                            hit_ok, hit_err = _verify_point_hits_window(int(tgt_fb["x"]), int(tgt_fb["y"]), int(tgt_fb["hwnd"]), tgt_fb.get("pid"))
                                            if not hit_ok:
                                                aborted = f"invoke_ui fallback target check failed: {hit_err}"
                                                break
                                            _atomic_phantom_click(
                                                OVERLAY, int(tgt_fb["x"]), int(tgt_fb["y"]),
                                                button="left", clicks=1, restore_user_cursor=restore_cursor,
                                                restore_delay_sec=act.get("restore_delay_sec", restore_cursor_delay),
                                            )
                                            log.append(f"{idx}:invoke_ui({res_inv.get('name')!r})->fallback_click@{tgt_fb['x']},{tgt_fb['y']}")
                                        else:
                                            aborted = "invoke_ui: no native UIA pattern supported on element"
                                            break
                                    elif op == "type_ui":
                                        txt_val = str(act.get("text", ""))
                                        do_clear = _parse_bool(act.get("clear"), False)
                                        do_enter = _parse_bool(act.get("enter"), False)
                                        allow_nl = _parse_bool(act.get("allow_newlines"), False)
                                        tp_method = "value_pattern" if is_quiet_ui else str(act.get("method", "auto"))
                                        if is_quiet_ui and do_enter:
                                            aborted = "type_ui(quiet=True) does not support enter=True (requires foreground SendInput)"
                                            break
                                        if tp_method != "value_pattern" and not allow_nl and any(c in txt_val for c in ("\n", "\r", "\t")):
                                            aborted = "Refusing control chars (\\n/\\r/\\t) in type_ui text without allow_newlines=True"
                                            break

                                        # Focus target window first when SendInput may be used so coordinates are post-focus
                                        if not is_quiet_ui and tp_method == "send_input":
                                            pre_hwnd = ui_hwnd
                                            if pre_hwnd is None and (mark_id_val is not None or snap_id_val is not None):
                                                snap_info = UIA.get_snapshot_hwnd(
                                                    snap_id_val,
                                                    hwnd=ui_hwnd,
                                                    require_explicit=(mark_id_val is not None),
                                                    abort_event=OVERLAY.abort_event,
                                                )
                                                pre_hwnd = int(snap_info["hwnd"])
                                                snap_id_val = snap_info["snapshot_id"]
                                            if pre_hwnd is not None and int(win32gui.GetForegroundWindow()) != pre_hwnd:
                                                fr = _focus_window(hwnd=pre_hwnd)
                                                if not fr.get("ok"):
                                                    aborted = fr.get("error") or "type_ui focus failed"
                                                    break
                                                time.sleep(0.035)

                                        do_verify_val = _parse_bool(act.get("verify_value"), False)
                                        res_tp = UIA.prepare_type_target(
                                            text=txt_val,
                                            hwnd=ui_hwnd,
                                            snapshot_id=snap_id_val,
                                            mark_id=mark_id_val,
                                            name=act.get("name"),
                                            exact_name=_parse_bool(act.get("exact_name"), False),
                                            automation_id=act.get("automation_id"),
                                            control_type=act.get("control_type"),
                                            index=int(act.get("index", 0)),
                                            clear=do_clear,
                                            enter=do_enter,
                                            method=tp_method,
                                            verify_value=do_verify_val,
                                            timeout=step_to,
                                            abort_event=OVERLAY.abort_event,
                                        )
                                        if res_tp.get("snapshot_id"):
                                            snap_id_val = res_tp["snapshot_id"]
                                        if res_tp.get("is_password"):
                                            password_steps.add(idx)
                                        if do_verify_val and res_tp.get("is_password"):
                                            aborted = "type_ui(verify_value=True) refused on password field"
                                            break
                                        if res_tp.get("done"):
                                            if do_verify_val:
                                                got_vp = res_tp.get("current_value")
                                                if got_vp is None:
                                                    aborted = "type_ui(verify_value=True) failed: ValuePattern value unreadable"
                                                    break
                                                if str(got_vp) != txt_val:
                                                    aborted = f"type_ui verify_value mismatch after ValuePattern: expected {txt_val[:80]!r}, got {str(got_vp)[:80]!r}"
                                                    break
                                            OVERLAY.set_phantom(int(res_tp["x"]), int(res_tp["y"]), clicked=False, hold_sec=2.5)
                                            if res_tp.get("needs_enter"):
                                                if int(win32gui.GetForegroundWindow()) != int(res_tp["hwnd"]):
                                                    fr = _focus_window(hwnd=int(res_tp["hwnd"]))
                                                    if not fr.get("ok"):
                                                        aborted = fr.get("error") or "type_ui(ValuePattern+enter) focus failed"
                                                        break
                                                    time.sleep(0.035)
                                                vf = UIA.verify_focus_matches(
                                                    hwnd=int(res_tp["hwnd"]),
                                                    expected_pid=int(res_tp["pid"]),
                                                    snapshot_id=snap_id_val,
                                                    mark_id=mark_id_val,
                                                    runtime_id=res_tp.get("runtime_id"),
                                                    control_type_id=res_tp.get("control_type_id"),
                                                    abort_event=OVERLAY.abort_event,
                                                )
                                                if not vf.get("ok"):
                                                    # Re-resolve fresh visible coordinates AFTER focus before clicking to focus
                                                    tgt_ent = UIA.resolve_click_target(
                                                        hwnd=int(res_tp["hwnd"]),
                                                        snapshot_id=snap_id_val,
                                                        mark_id=mark_id_val,
                                                        name=act.get("name"),
                                                        exact_name=_parse_bool(act.get("exact_name"), False),
                                                        automation_id=act.get("automation_id"),
                                                        control_type=act.get("control_type"),
                                                        index=int(act.get("index", 0)),
                                                        timeout=0.0,
                                                        abort_event=OVERLAY.abort_event,
                                                    )
                                                    hit_ok, hit_err = _verify_point_hits_window(int(tgt_ent["x"]), int(tgt_ent["y"]), int(tgt_ent["hwnd"]), tgt_ent.get("pid"))
                                                    if not hit_ok:
                                                        aborted = f"type_ui(enter) target check failed: {hit_err}"
                                                        break
                                                    _atomic_phantom_click(
                                                        OVERLAY, int(tgt_ent["x"]), int(tgt_ent["y"]),
                                                        button="left", clicks=1, restore_user_cursor=restore_cursor,
                                                        restore_delay_sec=act.get("restore_delay_sec", restore_cursor_delay),
                                                    )
                                                    time.sleep(0.035)
                                                    vf = UIA.verify_focus_matches(
                                                        hwnd=int(res_tp["hwnd"]),
                                                        expected_pid=int(res_tp["pid"]),
                                                        snapshot_id=snap_id_val,
                                                        mark_id=mark_id_val,
                                                        runtime_id=res_tp.get("runtime_id"),
                                                        control_type_id=res_tp.get("control_type_id"),
                                                        abort_event=OVERLAY.abort_event,
                                                    )
                                                    if not vf.get("ok"):
                                                        aborted = f"type_ui(enter) focus verification failed: {vf.get('reason')}"
                                                        break
                                                _press_combo("enter", abort_event=OVERLAY.abort_event)
                                            norm_tag = " (normalized)" if res_tp.get("value_normalized") else ""
                                            log.append(f"{idx}:type_ui({res_tp.get('name')!r}, len={len(txt_val)})->ValuePattern{norm_tag}" + ("+enter" if res_tp.get("needs_enter") else ""))
                                        else:
                                            if not allow_nl and any(c in txt_val for c in ("\n", "\r", "\t")):
                                                aborted = "Refusing control chars (\\n/\\r/\\t) in type_ui text without allow_newlines=True"
                                                break
                                            if do_clear and not res_tp.get("is_text_input") and not _parse_bool(act.get("allow_select_all"), False):
                                                aborted = f"Refusing type_ui(clear=True) on {res_tp.get('control_type')} without allow_select_all=True"
                                                break
                                            if int(win32gui.GetForegroundWindow()) != int(res_tp["hwnd"]):
                                                fr = _focus_window(hwnd=int(res_tp["hwnd"]))
                                                if not fr.get("ok"):
                                                    aborted = fr.get("error") or "type_ui focus failed"
                                                    break
                                                time.sleep(0.035)
                                                # Refresh coords after raising window
                                                tgt_tp = UIA.resolve_click_target(
                                                    hwnd=int(res_tp["hwnd"]),
                                                    snapshot_id=snap_id_val,
                                                    mark_id=mark_id_val,
                                                    name=act.get("name"),
                                                    exact_name=_parse_bool(act.get("exact_name"), False),
                                                    automation_id=act.get("automation_id"),
                                                    control_type=act.get("control_type"),
                                                    index=int(act.get("index", 0)),
                                                    timeout=0.0,
                                                    abort_event=OVERLAY.abort_event,
                                                )
                                                res_tp["x"], res_tp["y"] = tgt_tp["x"], tgt_tp["y"]
                                            # Check if target control is ALREADY focused before clicking (preserves Ctrl+L selection & saves ~50ms)
                                            already_focused_vf = None
                                            if int(win32gui.GetForegroundWindow()) == int(res_tp["hwnd"]):
                                                try:
                                                    pre_vf = UIA.verify_focus_matches(
                                                        hwnd=int(res_tp["hwnd"]),
                                                        expected_pid=int(res_tp["pid"]),
                                                        snapshot_id=snap_id_val,
                                                        mark_id=mark_id_val,
                                                        runtime_id=res_tp.get("runtime_id"),
                                                        control_type_id=res_tp.get("control_type_id"),
                                                        abort_event=OVERLAY.abort_event,
                                                    )
                                                    if pre_vf.get("ok"):
                                                        already_focused_vf = pre_vf
                                                except Exception:
                                                    already_focused_vf = None
                                            if already_focused_vf is None:
                                                hit_ok, hit_err = _verify_point_hits_window(int(res_tp["x"]), int(res_tp["y"]), int(res_tp["hwnd"]), res_tp.get("pid"))
                                                if not hit_ok:
                                                    aborted = f"type_ui target check failed: {hit_err}"
                                                    break
                                                _atomic_phantom_click(
                                                    OVERLAY, int(res_tp["x"]), int(res_tp["y"]),
                                                    button="left", clicks=1, restore_user_cursor=restore_cursor,
                                                    restore_delay_sec=act.get("restore_delay_sec", restore_cursor_delay),
                                                )
                                                time.sleep(0.04)
                                            # MANDATORY focus verification via CompareElements/RuntimeId BEFORE Ctrl+A or typing!
                                            def _reverify_type_focus() -> dict[str, Any]:
                                                res_vf = UIA.verify_focus_matches(
                                                    hwnd=int(res_tp["hwnd"]),
                                                    expected_pid=int(res_tp["pid"]),
                                                    snapshot_id=snap_id_val,
                                                    mark_id=mark_id_val,
                                                    runtime_id=res_tp.get("runtime_id"),
                                                    control_type_id=res_tp.get("control_type_id"),
                                                    abort_event=OVERLAY.abort_event,
                                                )
                                                if not res_vf.get("ok"):
                                                    raise uia_engine.UiaError(f"type_ui aborted — focus verification failed: {res_vf.get('reason')}")
                                                return res_vf
                                            vf = already_focused_vf if already_focused_vf is not None else _reverify_type_focus()
                                            if OVERLAY.abort_event.is_set():
                                                aborted = OVERLAY.abort_reason or "aborted"
                                                break
                                            if do_clear:
                                                _press_combo("ctrl+a", abort_event=OVERLAY.abort_event)
                                                time.sleep(0.012)
                                                _press_combo("backspace", abort_event=OVERLAY.abort_event)
                                                time.sleep(0.012)
                                                _reverify_type_focus()
                                            if not OVERLAY.abort_event.is_set():
                                                _type_unicode(txt_val, abort_event=OVERLAY.abort_event, reverify_focus=lambda: (_reverify_type_focus(), None)[1])
                                            if do_verify_val and not OVERLAY.abort_event.is_set():
                                                time.sleep(0.02)
                                                rv = UIA.read_element_text(
                                                    hwnd=int(res_tp["hwnd"]),
                                                    snapshot_id=snap_id_val,
                                                    mark_id=mark_id_val,
                                                    name=act.get("name"),
                                                    exact_name=_parse_bool(act.get("exact_name"), False),
                                                    automation_id=act.get("automation_id"),
                                                    control_type=act.get("control_type"),
                                                    index=int(act.get("index", 0)),
                                                    abort_event=OVERLAY.abort_event,
                                                )
                                                if rv.get("is_password"):
                                                    aborted = "type_ui(verify_value=True) refused on password field"
                                                    break
                                                if not rv.get("ok"):
                                                    aborted = f"type_ui(verify_value=True) failed: {rv.get('reason') or 'element value unreadable'}"
                                                    break
                                                got_val = str(rv.get("value") or "")
                                                if do_clear:
                                                    if rv.get("truncated") or got_val != txt_val:
                                                        aborted = f"type_ui verify_value mismatch before enter: expected {txt_val[:80]!r}, got {got_val[:80]!r}"
                                                        break
                                                elif txt_val not in got_val:
                                                    aborted = f"type_ui verify_value missing typed text before enter: got {got_val[:80]!r}"
                                                    break
                                            if do_enter and not OVERLAY.abort_event.is_set():
                                                _reverify_type_focus()
                                                time.sleep(0.012)
                                                _press_combo("enter", abort_event=OVERLAY.abort_event)
                                            log.append(f"{idx}:type_ui({res_tp.get('name')!r}, len={len(txt_val)})->SendInput({vf.get('matched')})")
                                except uia_engine.UiaOutcomeUnknownError as uoe:
                                    aborted = str(uoe)
                                    outcome_unknown = True
                                    failed_step = idx
                                    log.append(f"{idx}:{op}->OUTCOME_UNKNOWN:{aborted}")
                                    break
                                except uia_engine.UiaError as ue:
                                    aborted = str(ue)
                                    failed_step = idx
                                    log.append(f"{idx}:{op}->ERR:{aborted}")
                                    break
                            elif op in ("wait_ui", "assert_ui"):
                                if UIA is None:
                                    aborted = f"{op}: UIA engine not initialized"
                                    failed_step = idx
                                    break
                                wu_to = 0.0 if op == "assert_ui" else min(max(0.0, float(act.get("timeout", 4.0))), max(0.0, rem_batch - 0.5))
                                wu_deadline = time.monotonic() + wu_to
                                wu_expect = str(act.get("expect", "exists")).strip().lower()
                                wu_hwnd: int | None = None
                                wu_window_gone_ok = False
                                if act.get("hwnd") is not None or act.get("title") or act.get("process"):
                                    m_wu = None
                                    while True:
                                        if OVERLAY.abort_event.is_set():
                                            aborted = OVERLAY.abort_reason or "aborted"
                                            failed_step = idx
                                            break
                                        try:
                                            m_wu = _find_window(
                                                title_sub=act.get("title"),
                                                hwnd=act.get("hwnd"),
                                                match_mode=str(act.get("match_mode", "substring")),
                                                process=act.get("process"),
                                                strict_unique=is_recipe_replay,
                                            )
                                        except WindowMatchError as wme:
                                            aborted = str(wme)
                                            failed_step = idx
                                            break
                                        if m_wu is not None:
                                            break
                                        if wu_expect == "gone":
                                            wu_window_gone_ok = True
                                            break
                                        if time.monotonic() >= wu_deadline:
                                            aborted = f"{op} window not found: {act.get('title') or act.get('process') or act.get('hwnd')!r}"
                                            failed_step = idx
                                            break
                                        time.sleep(0.05)
                                    if aborted is not None:
                                        break
                                    if wu_window_gone_ok:
                                        log.append(f"{idx}:{op}({act.get('name') or act.get('automation_id') or 'window'})->ok (window gone)")
                                        last_confirmed_step = idx
                                        continue
                                    if _is_forbidden_tracker(m_wu["title"]):
                                        aborted = "BLOCKED: read-only tracker window is forbidden"
                                        failed_step = idx
                                        break
                                    wu_hwnd = int(m_wu["hwnd"])
                                wu_rem_to = max(0.0, wu_deadline - time.monotonic()) if op == "wait_ui" else 0.0
                                wu_mark = act.get("mark_id")
                                if wu_mark is None:
                                    wu_mark = act.get("element_id")
                                try:
                                    wu_res = UIA.wait_or_assert_element(
                                        hwnd=wu_hwnd,
                                        snapshot_id=act.get("snapshot_id"),
                                        mark_id=int(wu_mark) if wu_mark is not None else None,
                                        name=act.get("name"),
                                        exact_name=_parse_bool(act.get("exact_name"), False),
                                        automation_id=act.get("automation_id"),
                                        control_type=act.get("control_type"),
                                        index=int(act.get("index", 0)),
                                        expect=str(act.get("expect", "exists")),
                                        enabled=(None if "enabled" not in act or act["enabled"] is None else _parse_bool(act["enabled"], True)),
                                        selected=(None if "selected" not in act or act["selected"] is None else _parse_bool(act["selected"], True)),
                                        toggle=act.get("toggle"),
                                        value_equals=(None if "value_equals" not in act or act["value_equals"] is None else str(act["value_equals"])),
                                        value_contains=(None if "value_contains" not in act or act["value_contains"] is None else str(act["value_contains"])),
                                        timeout=wu_rem_to,
                                        abort_event=OVERLAY.abort_event,
                                    )
                                    log.append(f"{idx}:{op}({act.get('name') or act.get('automation_id') or wu_mark})->ok ({wu_res.get('elapsed_ms', 0)}ms)")
                                except uia_engine.UiaError as ue:
                                    aborted = str(ue)
                                    failed_step = idx
                                    log.append(f"{idx}:{op}->ERR:{aborted}")
                                    break
                            else:
                                aborted = f"Unknown op {op!r}"
                                failed_step = idx
                                break

                            if OVERLAY.abort_event.is_set():
                                aborted = OVERLAY.abort_reason or "aborted"
                                failed_step = idx
                                if step_side_effect_started or op in ("key", "type", "drag", "scroll", "invoke_ui", "type_ui", "open_uri", "launch"):
                                    outcome_unknown = True
                                log.append(f"ABORTED during/after {idx}: {aborted}")
                                break
                            last_confirmed_step = idx

                        if aborted is not None and failed_step is None and cur_step_idx is not None:
                            failed_step = cur_step_idx
                        # Optional in-batch final screenshot BEFORE releasing control (with tracker overlap check!)
                        # v7.3: also on failure (that is exactly when the model needs to see the screen), never after Esc
                        if (not OVERLAY.abort_event.is_set()) and (payload.get("screenshot_display") is not None or payload.get("screenshot_region") is not None):
                            try:
                                if payload.get("screenshot_region") is not None:
                                    sr_raw = [int(v) for v in payload["screenshot_region"]]
                                    chk_rect = (sr_raw[0], sr_raw[1], sr_raw[2], sr_raw[3])
                                else:
                                    chk_rect = _monitor_bounds(payload.get("screenshot_display"))
                                if _any_forbidden_window_overlapping(chk_rect):
                                    in_batch_shot = {"error": "BLOCKED: read-only tracker window overlaps in-batch screenshot region"}
                                else:
                                    s_jpg, s_meta = _capture_screen(
                                        display=payload.get("screenshot_display"),
                                        region=payload.get("screenshot_region"),
                                        max_width=payload.get("screenshot_max_width", 860),
                                        quality=int(payload.get("screenshot_quality", 58)),
                                        inline=_parse_bool(payload.get("screenshot_inline"), True),
                                    )
                                    in_batch_shot = {"meta": s_meta, "jpeg_b64": base64.b64encode(s_jpg).decode("ascii")}
                            except Exception as exc:
                                in_batch_shot = {"error": str(exc)}
                            if isinstance(in_batch_shot, dict) and aborted is not None:
                                in_batch_shot["on_error"] = True
                        # v7.3: inspect_after — verified UIA result (tree or diff) in the SAME call, also on failure
                        if payload.get("inspect_after") not in (None, False) and not _wants_feedback(payload) and not OVERLAY.abort_event.is_set():
                            try:
                                after_obj = _run_inspect_after(payload.get("inspect_after"))
                            except Exception as exc:  # noqa: BLE001
                                after_obj = {"ok": False, "error": str(exc)}
                        if not aborted and min_glow > 0:
                            glow_tail = max(0.0, min_glow - (time.monotonic() - t0))
                    except InputBlockedError as ibe:
                        aborted = str(ibe)
                        if failed_step is None and cur_step_idx is not None:
                            failed_step = cur_step_idx
                        outcome_unknown = True
                        log.append(f"INPUT_BLOCKED: {aborted}")
                    except Exception as step_exc:
                        aborted = f"{type(step_exc).__name__}: {step_exc}"
                        if failed_step is None and cur_step_idx is not None:
                            failed_step = cur_step_idx
                        if step_side_effect_started:
                            outcome_unknown = True
                        log.append(f"STEP_ERROR: {aborted}")
                    finally:
                        # Always join/stop any background burst capture workers even on exception/abort!
                        for bw_step, bw in burst_workers:
                            if aborted is not None or OVERLAY.abort_event.is_set():
                                bw.stop()
                                join_to = 2.0
                            else:
                                join_to = min(max_dur, bw.count * bw.interval_sec + 5.0)
                            br_res = bw.join_result(timeout=join_to)
                            burst_results.append(br_res)
                            if not br_res.get("completed") and aborted is None:
                                aborted = br_res.get("error") or f"burst_capture incomplete ({br_res.get('count', 0)}/{br_res.get('expected_count', 0)} frames)"
                                if failed_step is None:
                                    failed_step = bw_step
                        final_rel_errs = held.release_all()
                        if final_rel_errs:
                            release_errors.extend(final_rel_errs)
                            if aborted is None:
                                aborted = f"input_release_failed: {'; '.join(final_rel_errs)}"
                            outcome_unknown = True
                            if held.has_held():
                                OVERLAY.trip_system_pause("input_release_failed: stuck key/button")
                        # Never restore cursor if user pressed Esc, relative 3D mouse was used, or batch ended with hover_ui!
                        if (
                            restore_cursor and cursor_moved_by_batch and not used_relative_3d_mouse
                            and last_cursor_op != "hover_ui"
                            and not OVERLAY.user_paused and not OVERLAY.abort_event.is_set()
                            and batch_orig_cursor is not None
                        ):
                            try:
                                _move_physical_cursor(batch_orig_cursor[0], batch_orig_cursor[1])
                            except Exception:
                                pass
                        if restore_focus and batch_orig_fg and not OVERLAY.user_paused and not OVERLAY.abort_event.is_set():
                            try:
                                if win32gui.IsWindow(batch_orig_fg) and not _is_forbidden_tracker(_get_window_text(batch_orig_fg)):
                                    win32gui.SetForegroundWindow(batch_orig_fg)
                            except Exception:
                                pass
                        blocked = OVERLAY.end_control(glow_tail_sec=glow_tail if not aborted else 0.0)

                    if _wants_feedback(payload) and not OVERLAY.user_paused and not OVERLAY.abort_event.is_set():
                        try:
                            after_obj, in_batch_shot = _window_feedback(payload["inspect_after"], feedback_pid)
                        except Exception as exc:
                            # The action has already run. A failed observation must never trigger replay.
                            after_obj = {"ok": False, "error": f"feedback unavailable: {type(exc).__name__}"}
                        if OVERLAY.user_paused or OVERLAY.abort_event.is_set():
                            after_obj = in_batch_shot = None

                    if not aborted:
                        duration = int((time.monotonic() - t0) * 1000)
                        OVERLAY.set_hud("done", _hud_text(f"Выполнено за {duration} мс", f"Completed in {duration} ms"), hold_sec=2.0)
                    elif not OVERLAY.user_paused:
                        OVERLAY.set_hud("aborted", aborted[:60], hold_sec=2.0, force=True)

                    pause_st = OVERLAY.get_pause_state()
                    is_paused_now = bool(pause_st["user_paused"])
                    p_reason = str(pause_st.get("pause_reason") or "")
                    pause_kind = ("user_esc" if ("esc" in p_reason.lower() or not p_reason) else "safety_pause") if is_paused_now else None
                    reply_obj: dict[str, Any] = {
                        "ok": aborted is None and not release_errors and not is_paused_now,
                        "steps": log,
                        "aborted": aborted,
                        "abort_kind": pause_kind,
                        "user_paused": is_paused_now,
                        "pause_id": pause_st["pause_id"],
                        "outcome_unknown": outcome_unknown,
                        "last_confirmed_step": last_confirmed_step,
                        "failed_step": failed_step,
                        "blocked_user_mouse_events": blocked,
                        "elapsed_ms": int((time.monotonic() - t0) * 1000),
                        "active_window": _get_window_text(win32gui.GetForegroundWindow()),
                        "active_hwnd": int(win32gui.GetForegroundWindow()),
                        "clipboard_seq": last_cb_seq,
                        "clipboard_html_len": last_cb_html_len,
                    }
                    if release_errors:
                        reply_obj["release_errors"] = release_errors
                    if burst_results:
                        reply_obj["burst_captures"] = burst_results
                    if in_batch_shot is not None:
                        reply_obj["screenshot"] = in_batch_shot
                    if skipped_steps:
                        reply_obj["skipped_steps"] = skipped_steps
                    if wait_any_matches:
                        reply_obj["wait_any"] = wait_any_matches
                    if stopped_on is not None:
                        reply_obj["stopped_on_condition"] = stopped_on
                        reply_obj["abort_kind"] = "condition"
                    if after_obj is not None:
                        reply_obj["after"] = after_obj
                    if reply_obj["ok"] and not payload.get("_recipe_replay") and _parse_bool(payload.get("record"), True):
                        try:
                            reply_obj["history_id"] = _record_successful_batch(
                                actions, desc, reply_obj.get("active_window") or "", password_steps=password_steps
                            )
                        except Exception:
                            pass
                    self._reply(reply_obj, 423 if is_paused_now else 200)
                finally:
                    OVERLAY.release_control()
            elif self.path == "/shutdown":
                got, cur_owner = OVERLAY.acquire_control("shutdown", wait_sec=3.0, lease_id=payload.get("lease_id"))
                if not got:
                    self._reply({"ok": False, "error": "busy", "owner": cur_owner}, 409)
                    return
                try:
                    self._reply({"ok": True})
                except Exception:
                    OVERLAY.release_control()
                    raise
                def _graceful_exit() -> None:
                    time.sleep(0.08)
                    try:
                        _PW_WORKER.shutdown()
                    except Exception:
                        pass
                    try:
                        if GUIDE is not None:
                            GUIDE.shutdown()
                    except Exception:
                        pass
                    try:
                        if UIA is not None:
                            UIA.shutdown(timeout=1.5)
                    except Exception:
                        pass
                    os._exit(0)
                threading.Thread(target=_graceful_exit, daemon=True).start()
            else:
                self._reply({"ok": False, "error": "unknown endpoint"}, 404)
        except Exception as exc:
            self._reply({"ok": False, "error": str(exc)}, 500)
        finally:
            if timeout_changed:
                try:
                    self.connection.settimeout(self.timeout)
                except OSError:
                    pass


# ==============================================================================
# v7.3: Conditions (skip_if / wait_any) + inspect_after (verified result in the SAME batch call)
# ==============================================================================
_COND_UI_SELECTORS = ("name", "automation_id", "control_type")


_SAFE_OPEN_URI_SCHEMES = frozenset({"http", "https", "mailto", "tg"})
_SAFE_TG_ACTIONS = frozenset({"resolve", "openmessage", "privatepost", "msg_url"})


def _validate_open_uri(raw: str) -> str | None:
    """Allow only safe explicit URI schemes; block UNC paths, file://, and bare local executables."""
    s = str(raw or "").strip()
    if not s:
        return "open_uri requires a non-empty URI"
    if any(ch in s for ch in ("\r", "\n", "\x00")):
        return "open_uri contains forbidden control characters"
    if s.startswith("\\\\") or s.startswith("//"):
        return "open_uri blocks UNC/network paths"
    parsed = urllib.parse.urlsplit(s)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _SAFE_OPEN_URI_SCHEMES:
        return f"open_uri scheme {scheme!r} is forbidden (allowed: http, https, mailto, tg)"
    if scheme in ("http", "https") and not parsed.netloc:
        return f"open_uri {scheme} URI requires a host"
    if scheme == "tg":
        action = (parsed.netloc or "").strip().lower()
        if action not in _SAFE_TG_ACTIONS:
            return f"open_uri tg://{action} is forbidden (allowed actions: {', '.join(sorted(_SAFE_TG_ACTIONS))})"
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        if action == "resolve" and not (qs.get("domain") or qs.get("phone")):
            return "open_uri tg://resolve requires non-empty domain or phone query parameter"
        if action == "privatepost" and not (qs.get("channel") and qs.get("post")):
            return "open_uri tg://privatepost requires channel and post query parameters"
    return None


def _validate_condition(cond: Any, where: str) -> str | None:
    if not isinstance(cond, dict):
        return f"{where} must be an object"
    if cond.get("window") is not None or cond.get("window_hwnd") is not None or (cond.get("process") is not None and "state" in cond):
        st = str(cond.get("state", "exists")).strip().lower()
        if st not in ("exists", "gone", "foreground"):
            return f"{where}: window state must be exists|gone|foreground"
        if cond.get("window_hwnd") is not None:
            int(cond["window_hwnd"])
        _validate_match_mode(str(cond.get("match_mode", "substring")))
        return None
    mark = cond.get("mark_id", cond.get("element_id"))
    if mark is not None:
        int(mark)
        if not cond.get("snapshot_id"):
            return f"{where}: mark_id requires snapshot_id"
    elif not any(cond.get(k) for k in _COND_UI_SELECTORS):
        return f"{where} requires name/automation_id/control_type, mark_id+snapshot_id, or window"
    exp = str(cond.get("expect", "exists")).strip().lower()
    if exp not in ("exists", "gone"):
        return f"{where}: expect must be exists|gone"
    if cond.get("toggle") is not None and str(cond["toggle"]).strip().lower() not in ("on", "off", "indeterminate"):
        return f"{where}: toggle must be on|off|indeterminate"
    if cond.get("hwnd") is not None:
        int(cond["hwnd"])
    if cond.get("match_mode") is not None:
        _validate_match_mode(str(cond["match_mode"]))
    int(cond.get("index", 0))
    return None


def _eval_condition(cond: dict[str, Any]) -> tuple[bool, str]:
    """Instant (timeout=0) evaluation of a UI/window condition. Never raises; unknown -> (False, reason)."""
    label = str(cond.get("label") or "")[:60]
    if cond.get("window") is not None or cond.get("window_hwnd") is not None or (cond.get("process") is not None and "state" in cond):
        st = str(cond.get("state", "exists")).strip().lower()
        try:
            m = _find_window(
                title_sub=cond.get("window"),
                hwnd=cond.get("window_hwnd"),
                match_mode=str(cond.get("match_mode", "substring")),
                process=cond.get("process"),
            )
        except WindowMatchError:
            m = None
        if st == "exists":
            hit = m is not None
        elif st == "gone":
            hit = m is None
        else:
            hit = m is not None and int(win32gui.GetForegroundWindow() or 0) == int(m["hwnd"])
        return hit, label or f"window {cond.get('window') or cond.get('process') or cond.get('window_hwnd')} {st}"
    if UIA is None:
        return False, "uia_unavailable"
    exp = str(cond.get("expect", "exists")).strip().lower()
    c_hwnd: int | None = None
    if cond.get("hwnd") is not None or cond.get("title") or cond.get("process"):
        try:
            m = _find_window(
                title_sub=cond.get("title"),
                hwnd=cond.get("hwnd"),
                match_mode=str(cond.get("match_mode", "substring")),
                process=cond.get("process"),
            )
        except WindowMatchError:
            m = None
        if m is None:
            return (exp == "gone"), label or "window_not_found"
        if _is_forbidden_tracker(m["title"]):
            return False, "blocked_tracker"
        c_hwnd = int(m["hwnd"])
    mark = cond.get("mark_id", cond.get("element_id"))
    desc = label or f"{cond.get('name') or cond.get('automation_id') or cond.get('control_type') or mark} {exp}"
    try:
        UIA.wait_or_assert_element(
            hwnd=c_hwnd,
            snapshot_id=cond.get("snapshot_id"),
            mark_id=int(mark) if mark is not None else None,
            name=cond.get("name"),
            exact_name=_parse_bool(cond.get("exact_name"), False),
            automation_id=cond.get("automation_id"),
            control_type=cond.get("control_type"),
            index=int(cond.get("index", 0)),
            expect=exp,
            enabled=(None if cond.get("enabled") is None else _parse_bool(cond["enabled"], True)),
            selected=(None if cond.get("selected") is None else _parse_bool(cond["selected"], True)),
            toggle=cond.get("toggle"),
            value_equals=(None if cond.get("value_equals") is None else str(cond["value_equals"])),
            value_contains=(None if cond.get("value_contains") is None else str(cond["value_contains"])),
            timeout=0.0,
            abort_event=OVERLAY.abort_event if OVERLAY is not None else None,
        )
        return True, desc
    except uia_engine.UiaError as exc:
        return False, f"{desc}: {str(exc)[:80]}"
    except Exception as exc:  # noqa: BLE001 - condition must never crash the batch
        return False, f"{desc}: {type(exc).__name__}"


def _wants_feedback(payload: dict) -> bool:
    spec = payload.get("inspect_after")
    return isinstance(spec, dict) and spec.get("feedback") in ("auto", "visual", "image")


def _window_pid(hwnd: int) -> int | None:
    try:
        return int(win32process.GetWindowThreadProcessId(hwnd)[1]) or None
    except Exception:
        return None


def _window_feedback(spec: dict, expected_pid: int) -> tuple[dict, dict | None]:
    """Reuse the guarded window inspector after releasing the input shield."""
    import http.client
    opts = {"hwnd": int(spec["hwnd"]), "expected_pid": expected_pid, "screenshot": "auto" if spec["feedback"] == "auto" else True,
            "visual_text": spec["feedback"] != "image", "prefer_detail": True,
            "som": False, "grid_fallback": "auto" if spec["feedback"] == "auto" else "never",
            "include_elements": False, "interactive_only": False, "max_width": 1000, "inline": True,
            "capture_mode": spec.get("capture_mode", "auto")}
    conn = http.client.HTTPConnection("127.0.0.1", HTTP_PORT, timeout=8)
    try:
        opts["operator"] = getattr(_REQUEST_OPERATOR, "value", None)
        conn.request("POST", "/ui_inspect", body=json.dumps(opts), headers={
            "Content-Type": "application/json", "X-FastDesktop-Token": API_TOKEN})
        response = conn.getresponse()
        observed = json.loads(response.read())
    finally:
        conn.close()
    if not observed.get("ok"):
        return {"ok": False, "error": observed.get("error", "inspection failed")}, None
    meta = observed.get("meta", {})
    after = {key: observed[key] for key in ("ok", "snapshot_id", "mode", "window", "compact_tree", "visual_text") if key in observed}
    encoded = observed.get("jpeg_b64")
    if not encoded:
        if meta.get("screenshot_omitted_reason"):
            after["screenshot_omitted_reason"] = meta["screenshot_omitted_reason"]
        return after, None
    return after, {"jpeg_b64": encoded, "meta": meta}


def _validate_inspect_after(spec: Any) -> str | None:
    if spec is None or spec is False:
        return None
    if spec is True:
        return None
    if not isinstance(spec, dict):
        return "inspect_after must be true or an object"
    if "feedback" in spec:
        if spec["feedback"] not in ("auto", "visual", "image") or int(spec.get("hwnd") or 0) <= 0:
            return "feedback requires auto|visual|image and a target hwnd"
        if set(spec) - {"feedback", "hwnd", "capture_mode"}:
            return "feedback accepts hwnd, feedback and optional capture_mode"
        if spec.get("capture_mode", "auto") not in ("auto", "quiet", "screen"):
            return "feedback capture_mode must be auto|quiet|screen"
    if spec.get("hwnd") is not None:
        int(spec["hwnd"])
    int(spec.get("max_elements", 60))
    if spec.get("control_types") is not None and not isinstance(spec["control_types"], list):
        return "inspect_after.control_types must be a list"
    return None


def _run_inspect_after(spec: Any) -> dict[str, Any]:
    """Text-only UIA inspect (+ optional diff) of the target window right after the batch, in the SAME call."""
    if UIA is None:
        return {"ok": False, "error": "uia_unavailable"}
    opts = spec if isinstance(spec, dict) else {}
    t_ia = time.monotonic()
    try:
        if opts.get("hwnd") is not None or opts.get("title"):
            m = _find_window(title_sub=opts.get("title"), hwnd=opts.get("hwnd"), match_mode=str(opts.get("match_mode", "substring")))
        else:
            fg = int(win32gui.GetForegroundWindow() or 0)
            m = _find_window(hwnd=fg) if fg else None
    except WindowMatchError as wme:
        return {"ok": False, "error": str(wme)}
    if not m:
        return {"ok": False, "error": "inspect_after: target window not found"}
    if _is_forbidden_tracker(m["title"]):
        return {"ok": False, "error": "BLOCKED: read-only tracker window"}
    thwnd = int(m["hwnd"])
    try:
        wr = tuple(int(x) for x in win32gui.GetWindowRect(thwnd))
        insp = UIA.inspect_window(
            hwnd=thwnd,
            title=m["title"],
            process=m.get("process", ""),
            pid=int(m.get("pid", 0)),
            win_rect=wr,
            capture_rect=wr,
            interactive_only=_parse_bool(opts.get("interactive_only"), True),
            include_offscreen=False,
            max_elements=max(5, min(int(opts.get("max_elements", 60)), 200)),
            max_depth=int(opts.get("max_depth", 18)),
            filter_text=opts.get("filter_text"),
            control_types=opts.get("control_types"),
            grid_fallback="never",
            allow_grid=False,
            scan_all_passwords=False,
            timeout_sec=float(opts.get("timeout", 3.0)),
        )
    except uia_engine.UiaError as ue:
        return {"ok": False, "error": str(ue), "window": {"hwnd": thwnd, "title": m["title"]}}
    out: dict[str, Any] = {
        "ok": True,
        "snapshot_id": insp.get("snapshot_id"),
        "mode": insp.get("mode"),
        "window": {"hwnd": thwnd, "title": insp.get("live_title") or m["title"], "process": m.get("process")},
    }
    diff_from = opts.get("diff_from")
    if diff_from:
        try:
            out["diff"] = UIA.diff_snapshots(str(diff_from), str(insp.get("snapshot_id")), max_lines=int(opts.get("max_diff_lines", 40)))
        except Exception as exc:  # noqa: BLE001
            out["diff"] = {"ok": False, "error": str(exc)}
    if not diff_from or not (out.get("diff") or {}).get("ok") or _parse_bool(opts.get("include_tree"), False):
        out["compact_tree"] = insp.get("compact_tree")
    out["elapsed_ms"] = int((time.monotonic() - t_ia) * 1000)
    return out


_VALID_BATCH_OPS = frozenset({
    "focus", "assert_window", "open_uri", "launch", "wait_window", "wait_clipboard",
    "assert_clipboard_seq", "click", "click_rel", "phantom_move", "move", "scroll",
    "drag", "key", "key_hold", "mouse_rel", "mouse_hold", "burst_capture",
    "type", "wait", "click_ui", "hover_ui", "scroll_ui", "invoke_ui", "type_ui", "wait_ui", "assert_ui",
    "wait_any",
})


# ==============================================================================
# v7.3: Recipes (record successful batches -> compile to selectors -> replay with 0 model turns)
# ==============================================================================
_BATCH_HISTORY_LOCK = threading.Lock()
_BATCH_HISTORY: "collections.deque[dict[str, Any]]" = collections.deque(maxlen=24)
_BATCH_HISTORY_SEQ = 0
_RECIPES = recipes_mod.RecipeStore(STATE_DIR / "recipes.json")


def _record_successful_batch(
    actions: list[dict[str, Any]],
    description: str,
    active_title: str,
    password_steps: set[int] | None = None,
) -> int | None:
    global _BATCH_HISTORY_SEQ
    if UIA is None:
        describe = lambda refs: {}  # noqa: E731
    else:
        describe = UIA.describe_marks
    try:
        compiled, fragile = recipes_mod.compile_actions(
            actions, describe, lambda h: _proc_name_for_hwnd(int(h))[0], password_steps=password_steps
        )
    except Exception as exc:  # noqa: BLE001 - recording must never break a successful batch reply
        compiled, fragile = [recipes_mod._strip_secret_fields(dict(a)) if isinstance(a, dict) else a for a in actions], [f"compile_error: {exc}"]
    with _BATCH_HISTORY_LOCK:
        _BATCH_HISTORY_SEQ += 1
        _BATCH_HISTORY.append({
            "id": _BATCH_HISTORY_SEQ,
            "ts": time.strftime("%H:%M:%S"),
            "description": description[:120],
            "active_window": active_title[:80],
            "actions": compiled,
            "fragile": fragile,
        })
        return _BATCH_HISTORY_SEQ


def _internal_batch_call(body: dict[str, Any], timeout: float = 95.0) -> tuple[int, dict[str, Any]]:
    """Replay directly over loopback HTTPConnection (bypasses system/env HTTP_PROXY so API_TOKEN never leaves localhost)."""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", HTTP_PORT, timeout=timeout)
    try:
        conn.request(
            "POST",
            "/batch",
            body=data,
            headers={
                "Host": f"127.0.0.1:{HTTP_PORT}",
                "Content-Type": "application/json; charset=utf-8",
                "X-FastDesktop-Token": API_TOKEN,
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"ok": False, "error": f"HTTP {resp.status}: {raw[:200]}"}
        return int(resp.status), parsed
    except Exception as exc:  # noqa: BLE001
        return 599, {"ok": False, "error": str(exc), "outcome_unknown": True}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _handle_recipe(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    mode = str(payload.get("mode") or payload.get("op") or "list").strip().lower()
    name = str(payload.get("name") or "").strip()
    if mode == "list":
        with _BATCH_HISTORY_LOCK:
            hist = [
                {"id": h["id"], "ts": h["ts"], "description": h["description"], "steps": len(h["actions"]), "fragile": len(h["fragile"])}
                for h in list(_BATCH_HISTORY)[-10:]
            ]
        return 200, {"ok": True, "recipes": _RECIPES.list(), "recent_batches": hist}
    if mode == "show":
        r = _RECIPES.get(name)
        return (200, {"ok": True, "name": name, "recipe": r}) if r else (404, {"ok": False, "error": f"recipe {name!r} not found"})
    if mode == "delete":
        return 200, {"ok": True, "deleted": _RECIPES.delete(name)}
    if mode == "save":
        allow_fragile = _parse_bool(payload.get("allow_fragile"), False)
        batches_in: list[dict[str, Any]] = []
        fragile_all: list[str] = []
        if payload.get("batches") is not None:
            if not isinstance(payload["batches"], list):
                return 400, {"ok": False, "error": "batches must be a list of {actions:[...]} objects"}
            for bi, b in enumerate(payload["batches"]):
                acts = (b or {}).get("actions") if isinstance(b, dict) else None
                if not isinstance(acts, list) or not acts:
                    return 400, {"ok": False, "error": f"batches[{bi}].actions must be a non-empty list"}
                compiled, fragile = recipes_mod.compile_actions(
                    acts, UIA.describe_marks if UIA is not None else (lambda refs: {}), lambda h: _proc_name_for_hwnd(int(h))[0]
                )
                batches_in.append({"description": str((b or {}).get("description") or "")[:120], "actions": compiled})
                fragile_all.extend(f"batch {bi}: {f}" for f in fragile)
        else:
            n_last = max(1, min(int(payload.get("from_last", 1)), 16))
            with _BATCH_HISTORY_LOCK:
                picked = list(_BATCH_HISTORY)[-n_last:]
            if len(picked) < n_last:
                return 400, {"ok": False, "error": f"only {len(picked)} successful batches recorded since daemon start"}
            for bi, h in enumerate(picked):
                batches_in.append({"description": h["description"], "actions": copy.deepcopy(h["actions"])})
                fragile_all.extend(f"batch {bi}: {f}" for f in h["fragile"])
        if recipes_mod.has_password_block(fragile_all):
            return 400, {
                "ok": False,
                "error": "recipe contains password field interaction; password steps are never stored in recipes even with allow_fragile=true",
                "fragile": fragile_all,
            }
        for bi, b in enumerate(batches_in):
            v_err = _validate_batch_actions(copy.deepcopy(b["actions"]))
            if v_err:
                return 400, {"ok": False, "error": f"batch {bi} does not validate after compile: {v_err}"}
        if fragile_all and not allow_fragile:
            return 400, {
                "ok": False,
                "error": "recipe has fragile steps (coordinates / grid / expired snapshot); re-run them with selectors or pass allow_fragile=true",
                "fragile": fragile_all,
            }
        try:
            _RECIPES.put(name, {
                "description": str(payload.get("description") or "")[:200],
                "batches": batches_in,
                "fragile": fragile_all,
            }, overwrite=_parse_bool(payload.get("overwrite"), False))
        except ValueError as ve:
            return 400, {"ok": False, "error": str(ve)}
        return 200, {"ok": True, "saved": name, "batches": len(batches_in), "steps": sum(len(b["actions"]) for b in batches_in), "fragile": fragile_all}
    if mode == "run":
        r = _RECIPES.get(name)
        if not r:
            return 404, {"ok": False, "error": f"recipe {name!r} not found"}
        batches = r.get("batches") or []
        for bi, b in enumerate(batches):
            v_err = _validate_batch_actions(copy.deepcopy(b.get("actions") or []))
            if v_err:
                return 400, {"ok": False, "error": f"recipe batch {bi} invalid: {v_err}"}
        if _parse_bool(payload.get("dry_run"), False):
            return 200, {"ok": True, "dry_run": True, "name": name, "batches": len(batches), "steps": sum(len(b.get("actions") or []) for b in batches)}
        t_run = time.monotonic()
        results: list[dict[str, Any]] = []
        last: dict[str, Any] = {}
        status = 200
        for bi, b in enumerate(batches):
            body: dict[str, Any] = {
                "actions": b.get("actions") or [],
                "description": _hud_text(f"Рецепт «{name}» · {bi + 1}/{len(batches)}", f"Recipe “{name}” · {bi + 1}/{len(batches)}"),
                "owner": f"recipe:{name}"[:64],
                "min_glow_sec": 0.3,
                "_recipe_replay": True,
                "operator": payload.get("operator"),
            }
            if payload.get("lease_id") is not None:
                body["lease_id"] = payload.get("lease_id")
            if bi == len(batches) - 1 and payload.get("inspect_after", True) not in (None, False):
                body["inspect_after"] = payload.get("inspect_after", True)
            code, res = _internal_batch_call(body)
            last = res
            results.append({
                "batch": bi,
                "ok": bool(res.get("ok")),
                "elapsed_ms": res.get("elapsed_ms"),
                "aborted": res.get("aborted"),
                "failed_step": res.get("failed_step"),
                "skipped_steps": res.get("skipped_steps"),
            })
            if code == 423 or res.get("user_paused"):
                status = 423
                break
            if not res.get("ok"):
                break
        total_ms = int((time.monotonic() - t_run) * 1000)
        ok_all = len(results) == len(batches) and all(x["ok"] for x in results)
        try:
            _RECIPES.mark_run(name, ok_all, total_ms)
        except Exception:
            pass
        out: dict[str, Any] = {"ok": ok_all, "name": name, "total_ms": total_ms, "batches_run": len(results), "batches_total": len(batches), "results": results}
        for k in ("after", "screenshot", "user_paused", "pause_id", "abort_kind", "outcome_unknown", "steps"):
            if k in last:
                out[k] = last[k]
        return status, out
    return 400, {"ok": False, "error": f"unknown recipe mode {mode!r} (list|show|save|run|delete)"}


def _apply_alias(act: dict[str, Any], canonical: str, aliases: tuple[str, ...], idx: int, op: str) -> str | None:
    """Normalize unambiguous field alias into canonical key; error on conflicting values."""
    for al in aliases:
        if al in act and act[al] is not None:
            if canonical in act and act[canonical] is not None and act[canonical] != act[al]:
                return f"step {idx} ({op}): conflicting keys {canonical!r} and {al!r}"
            if canonical not in act or act[canonical] is None:
                act[canonical] = act[al]
    return None


def _validate_batch_actions(actions: list[Any]) -> str | None:
    """Normalize unambiguous aliases and validate EVERY batch action BEFORE acquiring control or mutating OS state."""
    for idx, act in enumerate(actions):
        if not isinstance(act, dict):
            return f"step {idx}: action must be an object"
        op = act.get("op")
        if op not in _VALID_BATCH_OPS:
            return f"step {idx}: unknown op {op!r}"
        try:
            if act.get("skip_if") is not None:
                sk_err = _validate_condition(act["skip_if"], f"step {idx} ({op}) skip_if")
                if sk_err:
                    return sk_err
            if op == "wait_any":
                conds = act.get("conditions")
                if not isinstance(conds, list) or not (1 <= len(conds) <= 8):
                    return f"step {idx}: wait_any requires 'conditions' list of 1..8 condition objects"
                for ci, c in enumerate(conds):
                    c_err = _validate_condition(c, f"step {idx} wait_any.conditions[{ci}]")
                    if c_err:
                        return c_err
                to_wa = float(act.get("timeout", 5.0))
                if to_wa < 0 or to_wa > 60:
                    return f"step {idx}: wait_any timeout must be 0..60"
                stop_on = act.get("stop_on", [])
                if not isinstance(stop_on, list) or any((not isinstance(s, int)) or s < 0 or s >= len(conds) for s in stop_on):
                    return f"step {idx}: wait_any stop_on must be a list of condition indexes 0..{len(conds) - 1}"
            # Normalize common unambiguous LLM field aliases (fail on conflict)
            if op == "key":
                err_al = _apply_alias(act, "keys", ("key", "combo"), idx, op)
                if err_al:
                    return err_al
            elif op == "launch":
                err_al = _apply_alias(act, "cmd", ("target", "command", "path", "exe"), idx, op)
                if err_al:
                    return err_al
            elif op == "open_uri":
                err_al = _apply_alias(act, "uri", ("url",), idx, op)
                if err_al:
                    return err_al
            elif op == "wait":
                err_al = _apply_alias(act, "sec", ("seconds", "timeout", "timeout_sec"), idx, op)
                if err_al:
                    return err_al
                ms_val = act.get("ms") if act.get("ms") is not None else act.get("milliseconds")
                if act.get("ms") is not None and act.get("milliseconds") is not None and float(act["ms"]) != float(act["milliseconds"]):
                    return f"step {idx} (wait): conflicting keys 'ms' and 'milliseconds'"
                if ms_val is not None:
                    ms_sec = float(ms_val) / 1000.0
                    if act.get("sec") is not None and abs(float(act["sec"]) - ms_sec) > 1e-6:
                        return f"step {idx} (wait): conflicting keys 'sec' and 'ms'"
                    act["sec"] = ms_sec
            elif op in ("type", "type_ui"):
                err_al = _apply_alias(act, "text", ("value",), idx, op)
                if err_al:
                    return err_al
            if op in ("wait_window", "wait_clipboard", "wait_ui", "click_ui", "hover_ui", "scroll_ui", "invoke_ui", "type_ui"):
                err_al = _apply_alias(act, "timeout", ("timeout_sec",), idx, op)
                if err_al:
                    return err_al

            if op in ("click", "move", "phantom_move", "scroll"):
                int(act["x"])
                int(act["y"])
                if op == "click":
                    btn = str(act.get("button", "left"))
                    if btn not in ("left", "right", "middle"):
                        return f"step {idx}: invalid button {btn!r}"
                    int(act.get("clicks", 1))
                elif op == "scroll":
                    int(act.get("dy", -3))
                    int(act.get("dx", 0))
            elif op == "click_rel":
                if act.get("hwnd") is None and not act.get("title"):
                    return f"step {idx}: click_rel requires title or hwnd"
                float(act["rx"])
                float(act["ry"])
                btn = str(act.get("button", "left"))
                if btn not in ("left", "right", "middle"):
                    return f"step {idx}: invalid button {btn!r}"
                int(act.get("clicks", 1))
            elif op == "drag":
                int(act["x1"]); int(act["y1"]); int(act["x2"]); int(act["y2"])
                int(act.get("steps", 8))
                float(act.get("duration", 0.14))
            elif op == "key":
                if not act.get("keys"):
                    return f"step {idx}: key requires non-empty 'keys' (e.g. {{\"op\":\"key\",\"keys\":\"ctrl+t\"}})"
                act["keys"] = _normalize_key_combo(str(act["keys"]))
                int(act.get("repeat", 1))
                _parse_bool(act.get("allow_select_all"), False)
                _parse_bool(act.get("scancode"), False)
            elif op == "key_hold":
                err_al = _apply_alias(act, "key", ("keys",), idx, op)
                if err_al:
                    return err_al
                if not act.get("key"):
                    return f"step {idx}: key_hold requires 'key' (e.g. {{\"op\":\"key_hold\",\"key\":\"w\",\"ms\":1000}})"
                act["key"] = _normalize_key_combo(str(act["key"]))
                ms_v = int(act.get("ms", 300))
                if ms_v < 10 or ms_v > 30000:
                    return f"step {idx}: key_hold ms must be 10..30000"
                _parse_bool(act.get("scancode"), True)
                if act.get("mods") is not None:
                    if not isinstance(act["mods"], list):
                        return f"step {idx}: key_hold mods must be a list of key names"
                    for m in act["mods"]:
                        mn = str(m).strip().lower()
                        if mn not in VK_MAP:
                            return f"step {idx}: key_hold unknown modifier {m!r}"
                if act.get("target_hwnd") is not None:
                    int(act["target_hwnd"])
            elif op == "mouse_rel":
                int(act.get("dx", 0))
                int(act.get("dy", 0))
                ms_v = int(act.get("ms", 200))
                if ms_v < 0 or ms_v > 15000:
                    return f"step {idx}: mouse_rel ms must be 0..15000"
                st_v = int(act.get("steps", 12))
                if st_v < 1 or st_v > 200:
                    return f"step {idx}: mouse_rel steps must be 1..200"
                if act.get("mods") is not None:
                    if not isinstance(act["mods"], list):
                        return f"step {idx}: mouse_rel mods must be a list of key names"
                    for m in act["mods"]:
                        mn = str(m).strip().lower()
                        if mn not in VK_MAP:
                            return f"step {idx}: mouse_rel unknown modifier {m!r}"
                if act.get("target_hwnd") is not None:
                    int(act["target_hwnd"])
            elif op == "mouse_hold":
                btn = str(act.get("button", "left")).strip().lower()
                if btn not in ("left", "right", "middle"):
                    return f"step {idx}: mouse_hold invalid button {btn!r}"
                ms_v = int(act.get("ms", 300))
                if ms_v < 10 or ms_v > 30000:
                    return f"step {idx}: mouse_hold ms must be 10..30000"
                if act.get("mods") is not None:
                    if not isinstance(act["mods"], list):
                        return f"step {idx}: mouse_hold mods must be a list of key names"
                    for m in act["mods"]:
                        mn = str(m).strip().lower()
                        if mn not in VK_MAP:
                            return f"step {idx}: mouse_hold unknown modifier {m!r}"
                if act.get("move") is not None:
                    if not isinstance(act["move"], dict):
                        return f"step {idx}: mouse_hold move must be an object {{dx,dy,ms,steps}}"
                    int(act["move"].get("dx", 0))
                    int(act["move"].get("dy", 0))
                    mv_ms = int(act["move"].get("ms", ms_v))
                    if mv_ms < 0 or mv_ms > 30000:
                        return f"step {idx}: mouse_hold move.ms must be 0..30000"
                    mv_steps = int(act["move"].get("steps", 14))
                    if mv_steps < 1 or mv_steps > 200:
                        return f"step {idx}: mouse_hold move.steps must be 1..200"
                if act.get("target_hwnd") is not None:
                    int(act["target_hwnd"])
            elif op == "burst_capture":
                if not act.get("dir"):
                    return f"step {idx}: burst_capture requires local 'dir' path"
                _bp, bp_err = _resolve_validated_local_path(str(act["dir"]))
                if bp_err:
                    return f"step {idx}: burst_capture invalid dir ({bp_err})"
                if act.get("hwnd") is not None:
                    int(act["hwnd"])
                if act.get("display") is not None:
                    int(act["display"])
                if act.get("quality") is not None:
                    q_bc = int(act["quality"])
                    if q_bc < 1 or q_bc > 100:
                        return f"step {idx}: burst_capture quality must be 1..100"
                if act.get("prefix") is not None:
                    pf_s = str(act["prefix"])
                    if ".." in pf_s or "/" in pf_s or "\\" in pf_s:
                        return f"step {idx}: burst_capture prefix must not contain path separators or '..'"
                cnt = int(act.get("count", 6))
                if cnt < 1 or cnt > 30:
                    return f"step {idx}: burst_capture count must be 1..30"
                iv = int(act.get("interval_ms", 90))
                if iv < 20 or iv > 2000:
                    return f"step {idx}: burst_capture interval_ms must be 20..2000"
                if act.get("region") is not None:
                    reg = act["region"]
                    if not isinstance(reg, (list, tuple)) or len(reg) != 4:
                        return f"step {idx}: burst_capture region must be [l,t,r,b]"
                    l, t, r, b = [int(v) for v in reg]
                    if r <= l or b <= t:
                        return f"step {idx}: burst_capture invalid region"
                    if (r - l) * (b - t) > _MAX_SCREENSHOT_PIXELS:
                        return f"step {idx}: burst_capture region exceeds maximum {_MAX_SCREENSHOT_PIXELS} pixels"
            elif op == "type":
                _parse_bool(act.get("clear"), False)
                _parse_bool(act.get("allow_select_all"), False)
                _parse_bool(act.get("enter"), False)
            elif op == "wait":
                allowed_wait = {"op", "sec", "seconds", "timeout", "timeout_sec", "ms", "milliseconds", "skip_if", "label"}
                bad_wait = sorted(k for k in act.keys() if k not in allowed_wait)
                if bad_wait:
                    return f"step {idx} (wait): unsupported field(s) {bad_wait}; use 'sec' or 'ms'"
                w_sec = float(act.get("sec", 0.3))
                if w_sec < 0:
                    return f"step {idx} (wait): duration must be >= 0 (got {w_sec})"
            elif op == "open_uri":
                uri_err = _validate_open_uri(str(act.get("uri") or ""))
                if uri_err:
                    return f"step {idx}: {uri_err}"
            elif op == "launch":
                cmd = act.get("cmd")
                if not cmd or (not isinstance(cmd, (str, list))):
                    return f"step {idx}: launch requires 'cmd' (str or list, e.g. {{\"op\":\"launch\",\"cmd\":\"notepad.exe\"}})"
                if act.get("args") is not None and not isinstance(act["args"], list):
                    return f"step {idx}: launch args must be a list of strings"
                if act.get("cwd") is not None and not isinstance(act["cwd"], str):
                    return f"step {idx}: launch cwd must be a string path"
                if act.get("env") is not None:
                    if not isinstance(act["env"], dict):
                        return f"step {idx}: launch env must be an object of string key/value pairs"
                    for ek, ev in act["env"].items():
                        eks = str(ek)
                        evs = str(ev)
                        if not eks or "=" in eks or "\x00" in eks or "\x00" in evs:
                            return f"step {idx}: launch env contains invalid key/value {ek!r}"
            elif op == "wait_window":
                if act.get("hwnd") is None and not act.get("title") and not act.get("process"):
                    return f"step {idx}: wait_window requires 'title', 'process', or 'hwnd'"
                if act.get("hwnd") is not None:
                    int(act["hwnd"])
                w_mode = _validate_match_mode(str(act.get("match_mode", "substring")))
                w_state = str(act.get("state", "foreground")).strip().lower()
                if w_state not in ("foreground", "exists", "gone"):
                    return f"step {idx}: wait_window invalid state={w_state!r} (expected foreground|exists|gone)"
                if act.get("title") and w_mode == "substring":
                    ts_chk = str(act["title"]).strip()
                    if len(ts_chk) >= 3 and ts_chk.startswith("*") and ts_chk.endswith("*"):
                        return f"step {idx}: wait_window title {ts_chk!r} looks like a wildcard glob; match_mode='substring' matches literal text — pass {ts_chk.strip('*')!r} without '*'"
                float(act.get("timeout", 4.0))
            elif op == "assert_window":
                if act.get("hwnd") is None and not act.get("title") and not act.get("process"):
                    return f"step {idx}: assert_window requires 'title', 'process', or 'hwnd'"
                if act.get("hwnd") is not None:
                    int(act["hwnd"])
                else:
                    _validate_match_mode(str(act.get("match_mode", "substring")))
            elif op == "focus":
                if act.get("hwnd") is None and not act.get("title") and not act.get("process"):
                    return f"step {idx}: focus requires 'title', 'process', or 'hwnd'"
                if act.get("hwnd") is not None:
                    int(act["hwnd"])
                if act.get("match_mode") is not None:
                    _validate_match_mode(str(act["match_mode"]))
            elif op == "assert_clipboard_seq":
                int(act["seq"])
                cb_exp = str(act.get("expect", "")).strip().lower()
                if cb_exp not in ("", "any", "figmeta"):
                    return f"step {idx}: assert_clipboard_seq invalid expect={cb_exp!r} (expected ''|any|figmeta)"
            elif op == "wait_clipboard":
                cb_exp = str(act.get("expect", "any")).strip().lower()
                if cb_exp not in ("any", "figmeta"):
                    return f"step {idx}: wait_clipboard invalid expect={cb_exp!r} (expected any|figmeta)"
                float(act.get("timeout", 3.0))
                int(act.get("max_bytes", 0))
            elif op in ("click_ui", "hover_ui", "scroll_ui", "invoke_ui", "type_ui"):
                mark_raw = act.get("mark_id")
                if mark_raw is None:
                    mark_raw = act.get("element_id")
                if mark_raw is None:
                    mark_raw = act.get("id")
                if mark_raw is not None:
                    int(mark_raw)
                    if not act.get("snapshot_id"):
                        return f"step {idx}: {op} with mark_id requires explicit snapshot_id"
                if act.get("grid_cell") is not None:
                    if op not in ("click_ui", "hover_ui", "scroll_ui"):
                        return f"step {idx}: grid_cell is only supported in click_ui/hover_ui/scroll_ui"
                    if not act.get("snapshot_id"):
                        return f"step {idx}: {op} with grid_cell requires explicit snapshot_id"
                if act.get("pixel") is not None:
                    if op not in ("click_ui", "hover_ui", "scroll_ui"):
                        return f"step {idx}: pixel is only supported in click_ui/hover_ui/scroll_ui"
                    if not act.get("snapshot_id"):
                        return f"step {idx}: {op} with pixel requires explicit snapshot_id"
                    px = act["pixel"]
                    if not isinstance(px, (list, tuple)) or len(px) != 2:
                        return f"step {idx}: {op} pixel must be [u, v]"
                    int(px[0]); int(px[1])
                if mark_raw is None and act.get("grid_cell") is None and act.get("pixel") is None:
                    if not act.get("name") and not act.get("automation_id") and not act.get("control_type"):
                        return f"step {idx}: {op} requires mark_id+snapshot_id, grid_cell+snapshot_id, pixel+snapshot_id, or selector (name/automation_id/control_type)"
                for bf in ("quiet", "exact_name", "focus_window", "fallback_click", "clear", "enter", "allow_newlines", "allow_select_all", "verify_value"):
                    if bf in act:
                        _parse_bool(act.get(bf), False)
                if op in ("click_ui", "hover_ui", "scroll_ui"):
                    float(act.get("rx", 0.5))
                    float(act.get("ry", 0.5))
                if op == "click_ui":
                    btn = str(act.get("button", "left"))
                    if btn not in ("left", "right", "middle"):
                        return f"step {idx}: invalid button {btn!r}"
                    int(act.get("clicks", 1))
                if op == "scroll_ui":
                    int(act.get("dy", -3))
                    int(act.get("dx", 0))
                if op == "invoke_ui":
                    a_mode = str(act.get("action", "auto")).strip().lower()
                    if a_mode not in ("auto", "invoke", "toggle", "select", "expand", "collapse", "scroll", "legacy"):
                        return f"step {idx}: invalid invoke_ui action {a_mode!r}"
                if op == "type_ui":
                    m_mode = str(act.get("method", "auto")).strip().lower()
                    if m_mode not in ("auto", "value_pattern", "send_input"):
                        return f"step {idx}: invalid type_ui method {m_mode!r}"
                float(act.get("timeout", 0.0))
                int(act.get("index", 0))
                if act.get("hwnd") is not None:
                    int(act["hwnd"])
                if act.get("match_mode") is not None:
                    _validate_match_mode(str(act["match_mode"]))
            elif op in ("wait_ui", "assert_ui"):
                if act.get("hwnd") is not None:
                    int(act["hwnd"])
                if act.get("match_mode") is not None:
                    _validate_match_mode(str(act["match_mode"]))
                wu_mark = act.get("mark_id")
                if wu_mark is None:
                    wu_mark = act.get("element_id")
                if wu_mark is not None:
                    int(wu_mark)
                    if not act.get("snapshot_id"):
                        return f"step {idx}: {op} with mark_id requires explicit snapshot_id"
                if wu_mark is None and not act.get("name") and not act.get("automation_id") and not act.get("control_type"):
                    return f"step {idx}: {op} requires mark_id+snapshot_id or selector (name/automation_id/control_type)"
                exp = str(act.get("expect", "exists")).strip().lower()
                if exp not in ("exists", "gone"):
                    return f"step {idx}: {op} invalid expect={exp!r} (expected exists|gone)"
                for bf in ("exact_name", "enabled", "selected"):
                    if bf in act and act[bf] is not None:
                        _parse_bool(act[bf], False)
                float(act.get("timeout", 4.0))
                int(act.get("index", 0))
            if act.get("restore_delay_sec") is not None:
                float(act["restore_delay_sec"])
            if act.get("mods") is not None:
                if not isinstance(act["mods"], list):
                    return f"step {idx}: mods must be a list"
                for m in act["mods"]:
                    if str(m).lower() not in VK_MAP:
                        return f"step {idx}: unknown modifier key {m!r}"
        except (KeyError, TypeError, ValueError, WindowMatchError) as exc:
            return f"step {idx} ({op}): invalid argument ({exc})"
    return None






def _hotkey_listener() -> None:
    """Optional zero-LLM global hotkey launcher driven by apps.json -> hotkeys (disabled by default)."""
    try:
        cfg = system_ops.load_apps_config()
    except Exception:
        return
    hk_cfg = cfg.get("hotkeys") or {}
    if not hk_cfg.get("enabled"):
        return
    bindings = hk_cfg.get("bindings") or {}
    if not isinstance(bindings, dict) or not bindings:
        return

    u32_err = ctypes.WinDLL("user32", use_last_error=True)
    u32_err.RegisterHotKey.argtypes = (wt.HWND, ctypes.c_int, wt.UINT, wt.UINT)
    u32_err.RegisterHotKey.restype = wt.BOOL

    MOD_MAP = {"alt": 0x0001, "ctrl": 0x0002, "control": 0x0002, "shift": 0x0004, "win": 0x0008, "norepeat": 0x4000}
    registered: dict[int, str] = {}
    failed_msgs: list[str] = []
    next_id = 100
    for combo, preset_name in bindings.items():
        raw_parts = [p.strip().lower() for p in str(combo).split("+")]
        if not raw_parts or any(not p for p in raw_parts):
            failed_msgs.append(f"{combo}(пустой токен)")
            continue
        mods = 0x4000  # MOD_NOREPEAT
        vk = 0
        bad_token: str | None = None
        for p in raw_parts:
            if p in MOD_MAP:
                mods |= MOD_MAP[p]
            elif vk == 0 and len(p) == 1 and p.isascii() and p.isalnum():
                vk = ord(p.upper())
            elif vk == 0 and p.startswith("f") and p[1:].isascii() and p[1:].isdigit() and 1 <= int(p[1:]) <= 12:
                vk = 0x70 + (int(p[1:]) - 1)
            else:
                bad_token = p
                break
        if bad_token or not vk:
            failed_msgs.append(f"{combo}(неверный ключ:{bad_token or 'нет'})")
            continue
        if u32_err.RegisterHotKey(None, next_id, mods, vk):
            registered[next_id] = str(preset_name)
            next_id += 1
        else:
            werr = int(ctypes.get_last_error())
            reason = "занят" if werr == 1409 else f"err={werr}"
            failed_msgs.append(f"{combo}({reason})")
    if failed_msgs and OVERLAY is not None:
        OVERLAY.set_hud("aborted", f"Хоткеи: {', '.join(failed_msgs)[:56]}", hold_sec=3.0, force=True)
    if not registered:
        return

    msg = wt.MSG()
    WM_HOTKEY = 0x0312
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                pname = registered.get(int(msg.wParam))
                if pname and OVERLAY is not None:
                    def _run_preset(pn: str = pname) -> None:
                        t_req = time.monotonic()
                        if OVERLAY.user_paused:
                            OVERLAY.set_hud("aborted", _hud_text(f"Пресет {pn}: пауза (Esc)", f"Preset {pn}: paused (Esc)"), hold_sec=2.5, force=True)
                            return
                        try:
                            plan = system_ops.prepare_system_plan(preset=pn)
                        except system_ops.PlanValidationError as ve:
                            OVERLAY.set_hud("aborted", f"Пресет {pn}: {str(ve)[:48]}", hold_sec=3.0, force=True)
                            return
                        got, cur_owner = OVERLAY.acquire_control(f"hotkey:{pn}", wait_sec=1.0)
                        if not got:
                            OVERLAY.set_hud("aborted", f"Пресет {pn}: занято ({cur_owner})", hold_sec=2.5, force=True)
                            return
                        esc_ok = False
                        try:
                            if OVERLAY.user_paused:
                                return
                            esc_ok = OVERLAY.begin_control(
                                _monitor_bounds(None),
                                shield=False,
                                status_text=_hud_text(f"Хоткей · {pn[:36]} (Esc — стоп)", f"Hotkey · {pn[:36]} (Esc to stop)"),
                            )
                            if not esc_ok:
                                OVERLAY.set_hud("aborted", _hud_text(f"Пресет {pn}: ошибка хука Esc", f"Preset {pn}: Esc hook failed"), hold_sec=2.5, force=True)
                                return
                            res = system_ops.execute_system_plan(
                                plan, focus_fn=_focus_window, req_start_monotonic=t_req, abort_event=OVERLAY.abort_event
                            )
                            status = "done" if res.get("ok") else "aborted"
                            txt = _hud_text(
                                f"Пресет {pn}: {res.get('total_ms', 0)} мс" if res.get("ok") else f"Пресет {pn}: {res.get('error', 'ошибка')[:48]}",
                                f"Preset {pn}: {res.get('total_ms', 0)} ms" if res.get("ok") else f"Preset {pn}: {res.get('error', 'error')[:48]}",
                            )
                            OVERLAY.set_hud(status, txt, hold_sec=2.5, force=True)
                        finally:
                            if esc_ok:
                                OVERLAY.end_control()
                            OVERLAY.release_control()
                    threading.Thread(target=_run_preset, daemon=True).start()
    finally:
        for hid in registered:
            try:
                user32.UnregisterHotKey(None, hid)
            except Exception:
                pass


def _monitor_info_for_rect(rect: tuple[int, int, int, int]) -> tuple[tuple[int, int, int, int], float]:
    """Return ((left, top, right, bottom), dpi_scale) of the monitor containing the center of `rect`."""
    cx = (int(rect[0]) + int(rect[2])) // 2
    cy = (int(rect[1]) + int(rect[3])) // 2
    mons = _list_monitors()
    if not mons:
        return (0, 0, 2560, 1440), 1.0
    for m in mons:
        bd = m["bounds"]
        if bd["left"] <= cx < bd["right"] and bd["top"] <= cy < bd["bottom"]:
            return (int(bd["left"]), int(bd["top"]), int(bd["right"]), int(bd["bottom"])), float(m.get("scale", 1.0))
    # Fallback: closest monitor center
    best = min(
        mons,
        key=lambda m: abs((m["bounds"]["left"] + m["bounds"]["right"]) / 2.0 - cx)
        + abs((m["bounds"]["top"] + m["bounds"]["bottom"]) / 2.0 - cy),
    )
    bd = best["bounds"]
    return (int(bd["left"]), int(bd["top"]), int(bd["right"]), int(bd["bottom"])), float(best.get("scale", 1.0))


def _resolve_guide_item_spec(raw: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """Resolve a single guide item (rect / point / snapshot mark|grid|pixel / UIA selector) into screen geometry."""
    merged = {**defaults, **raw}
    anchor_hwnd: int | None = int(merged["hwnd"]) if merged.get("hwnd") is not None else None
    shape = str(merged.get("shape") or "").strip().lower()
    rect_out: list[int] | None = None

    if merged.get("rect") is not None:
        r = merged["rect"]
        if not isinstance(r, (list, tuple)) or len(r) != 4:
            raise ValueError("guide rect must be [left, top, right, bottom]")
        l, t, ri, b = [int(v) for v in r]
        if ri <= l or b <= t:
            raise ValueError(f"invalid guide rect [{l},{t},{ri},{b}]")
        rect_out = [l, t, ri, b]
        shape = shape or "rect"
        if anchor_hwnd and _is_forbidden_tracker(_get_window_text(anchor_hwnd)):
            raise uia_engine.UiaBlockedError("BLOCKED: read-only tracker window cannot be targeted by guide")
    elif merged.get("point") is not None:
        pt = merged["point"]
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError("guide point must be [x, y]")
        px, py = int(pt[0]), int(pt[1])
        rad = max(8, min(int(merged.get("radius", 20)), 80))
        rect_out = [px - rad, py - rad, px + rad, py + rad]
        shape = shape or "point"
    else:
        # Resolve via UIA snapshot (mark_id / grid_cell / pixel) or live UIA selector
        sid = merged.get("snapshot_id")
        mid = merged.get("mark_id", merged.get("element_id"))
        gcell = merged.get("grid_cell")
        pix = merged.get("pixel")
        sel_name = merged.get("name")
        sel_aid = merged.get("automation_id")
        sel_ct = merged.get("control_type")
        has_uia_target = any(x is not None for x in (mid, gcell, pix, sel_name, sel_aid, sel_ct))
        if not has_uia_target:
            raise ValueError("guide requires rect, point, snapshot_id+mark_id/grid_cell/pixel, or UIA selector (title+name/automation_id)")
        if UIA is None:
            raise ValueError("UIA engine not initialized")
        if anchor_hwnd is None and merged.get("title"):
            mm = _validate_match_mode(merged.get("match_mode"))
            win = _find_window(str(merged["title"]), hwnd=None, match_mode=mm)
            if win is None:
                raise uia_engine.UiaError(f"Window {merged['title']!r} not found")
            if _is_forbidden_tracker(win.get("title", "")):
                raise uia_engine.UiaBlockedError("BLOCKED: read-only tracker window cannot be targeted by guide")
            anchor_hwnd = int(win["hwnd"])
        res = UIA.resolve_click_target(
            hwnd=anchor_hwnd,
            snapshot_id=str(sid) if sid else None,
            mark_id=int(mid) if mid is not None else None,
            grid_cell=str(gcell) if gcell is not None else None,
            pixel=list(pix) if pix is not None else None,
            rx=float(merged.get("rx", 0.5)),
            ry=float(merged.get("ry", 0.5)),
            name=str(sel_name) if sel_name is not None else None,
            exact_name=_parse_bool(merged.get("exact_name"), True),
            automation_id=str(sel_aid) if sel_aid is not None else None,
            control_type=str(sel_ct) if sel_ct is not None else None,
            index=int(merged.get("index", 0)),
            timeout=float(merged.get("timeout", 2.0)),
            allow_disabled=True,
        )
        anchor_hwnd = int(res["hwnd"]) if res.get("hwnd") else anchor_hwnd
        if res.get("rect"):
            rect_out = [int(v) for v in res["rect"]]
            shape = shape or "rect"
        else:
            px, py = int(res["x"]), int(res["y"])
            rad = max(10, min(int(merged.get("radius", 18)), 80))
            rect_out = [px - rad, py - rad, px + rad, py + rad]
            shape = shape or "point"

    assert rect_out is not None
    return {
        "id": merged.get("id"),
        "rect": rect_out,
        "shape": shape or "rect",
        "title_badge": merged.get("title_badge"),
        "language": guide_language(merged.get("language"), str(merged.get("text") or "")),
        "text": str(merged.get("text") or ""),
        "accent": str(merged.get("accent") or "amber"),
        "placement": str(merged.get("placement") or "auto"),
        "dismiss_on_click": _parse_bool(merged.get("dismiss_on_click"), False),
        "capture_visible": _parse_bool(merged.get("capture_visible"), False),
        "timeout_sec": float(merged.get("timeout_sec", 0.0)),
        "step_num": merged.get("step_num"),
        "anchor_hwnd": anchor_hwnd,
    }


def _handle_guide(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    mode = str(payload.get("mode") or payload.get("op") or "show").strip().lower()
    if GUIDE is None:
        return 503, {"ok": False, "error": "guide overlay not initialized"}
    if mode == "list":
        items = GUIDE.list_active()
        return 200, {"ok": True, "count": len(items), "items": items}
    if mode in ("clear", "hide", "close", "dismiss"):
        gid = str(payload["id"]).strip() if payload.get("id") else None
        removed = GUIDE.clear(gid)
        return 200, {"ok": True, "cleared": removed, "remaining": GUIDE.count()}
    if mode != "show":
        return 400, {"ok": False, "error": f"invalid guide mode {mode!r}; expected show|clear|list"}

    defaults = {
        k: payload[k]
        for k in ("snapshot_id", "title", "hwnd", "match_mode", "accent", "placement", "dismiss_on_click", "capture_visible", "timeout_sec", "language", "exact_name")
        if k in payload and payload[k] is not None
    }
    raw_items = payload.get("items")
    if raw_items is not None:
        if not isinstance(raw_items, list) or not raw_items:
            return 400, {"ok": False, "error": "guide items must be a non-empty list"}
        specs = [_resolve_guide_item_spec(it, defaults) for it in raw_items[:8]]
    else:
        specs = [_resolve_guide_item_spec(payload, {})]

    replace = _parse_bool(payload.get("replace"), True)
    shown = GUIDE.show(specs, replace=replace)
    return 200, {"ok": True, "count": len(shown), "items": shown}


def main() -> None:
    if "--capture-worker" in sys.argv:
        _run_capture_worker()
        return

    global OVERLAY, UIA, GUIDE, _SINGLE_INSTANCE_HANDLE, API_TOKEN
    k32_err = ctypes.WinDLL("kernel32", use_last_error=True)
    k32_err.CreateMutexW.argtypes = (ctypes.c_void_p, wt.BOOL, wt.LPCWSTR)
    k32_err.CreateMutexW.restype = wt.HANDLE
    k32_err.WaitForSingleObject.argtypes = (wt.HANDLE, wt.DWORD)
    k32_err.WaitForSingleObject.restype = wt.DWORD
    k32_err.ReleaseMutex.argtypes = (wt.HANDLE,)
    k32_err.ReleaseMutex.restype = wt.BOOL
    k32_err.CloseHandle.argtypes = (wt.HANDLE,)
    k32_err.CloseHandle.restype = wt.BOOL

    h_mtx = k32_err.CreateMutexW(None, False, STARTUP_MUTEX_NAME)
    if not h_mtx:
        return
    wr = k32_err.WaitForSingleObject(h_mtx, 6000)
    if wr not in (0, 0x00000080):  # Fail closed on WAIT_TIMEOUT / WAIT_FAILED
        k32_err.CloseHandle(h_mtx)
        return
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        API_TOKEN = _load_or_create_token_atomic()
        # Acquire permanent single-instance mutex so two daemons can NEVER coexist
        h_single = k32_err.CreateMutexW(None, True, SINGLE_INSTANCE_MUTEX_NAME)
        if not h_single:
            return
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS — wait briefly for old instance to exit
            w2 = k32_err.WaitForSingleObject(h_single, 3000)
            if w2 not in (0, 0x00000080):
                k32_err.CloseHandle(h_single)
                return
        _SINGLE_INSTANCE_HANDLE = h_single
        # Bind port FIRST so a duplicate daemon exits before creating any UI windows or threads
        try:
            srv = _ThreadedHTTP(("127.0.0.1", HTTP_PORT), _Handler)
        except OSError:
            return
        OVERLAY = OverlayEngine()
        UIA = uia_engine.UiaEngine(_is_forbidden_tracker, wait_ready=False)
        GUIDE = guide_mod.GuideOverlayManager(_monitor_info_for_rect)
        threading.Thread(target=_hotkey_listener, daemon=True).start()
        OVERLAY.set_hud("idle", "", hold_sec=0.0)
    finally:
        k32_err.ReleaseMutex(h_mtx)
        k32_err.CloseHandle(h_mtx)
    srv.serve_forever()


if __name__ == "__main__":
    main()

"""FastDesktop Interactive Visual Guide Overlay (highlight ring + translucent speech-bubble callout).

Designed for visual onboarding & "show me where to click" workflows:
- High-contrast dual-stroke pulsing highlight ring around any screen rect/point (100% click-through).
- Translucent dark-glass speech-bubble callout with seamless triangular pointer aiming directly at the target.
- Smart multi-monitor & DPI-aware placement (auto-chooses best side, keeps pointer anchored to target).
- Mouse-aware dodge: hovering the bubble body smoothly relocates it to an opposite/free side so it never blocks
  the UI underneath (or turns ghost click-through if cornered), while hovering the close 'x' button stabilizes
  the bubble so the user can effortlessly click to dismiss.
- Instant dismiss via close 'x' button, right-click on bubble, physical Esc key (without triggering daemon pause),
  optional auto-dismiss on clicking inside the target, or programmatic /guide clear.
- Optional window anchor: follows moved window, hides when minimized, auto-closes when target window closes.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import pathlib
import os
from desktop_guidance import guide_language
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import win32api
import win32con
import win32gui
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# Isolated WinDLL instances with complete Win64 prototypes (avoids argtypes collision with daemon.py)
user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

# Win32 constants
WM_TIMER = 0x0113
WM_APP = 0x8000
WM_APP_SYNC = WM_APP + 101
WM_APP_QUIT = WM_APP + 102
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
WM_NCHITTEST = 0x0084
HTCLIENT = 1
HTTRANSPARENT = -1
WM_SETCURSOR = 0x0020
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_ACTIVATE = 0x0006
WM_NCACTIVATE = 0x0086
WM_SETFOCUS = 0x0007
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WH_KEYBOARD_LL = 13
VK_ESCAPE = 0x1B
VK_LBUTTON = 0x01
LLKHF_INJECTED = 0x00000010
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
WDA_EXCLUDEFROMCAPTURE = 0x00000011

RING_EX_STYLE = (
    win32con.WS_EX_LAYERED
    | win32con.WS_EX_TRANSPARENT
    | win32con.WS_EX_TOPMOST
    | win32con.WS_EX_TOOLWINDOW
    | win32con.WS_EX_NOACTIVATE
)
BUBBLE_EX_STYLE = (
    win32con.WS_EX_LAYERED
    | win32con.WS_EX_TOPMOST
    | win32con.WS_EX_TOOLWINDOW
    | win32con.WS_EX_NOACTIVATE
)
POPUP_STYLE = win32con.WS_POPUP
SWP_NOACTIVATE_FLAGS = win32con.SWP_NOACTIVATE | win32con.SWP_NOSENDCHANGING

# Accent palettes: (primary_rgb, bright_rgb, glow_rgb, badge_bg_rgb, badge_fg_rgb)
ACCENTS: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {
    "amber":  ((245, 158, 11),  (253, 224, 71),  (251, 191, 36),  (245, 158, 11),  (15, 18, 28)),
    "cyan":   ((6, 182, 212),   (103, 232, 249), (34, 211, 238),  (34, 211, 238),  (12, 18, 28)),
    "coral":  ((244, 63, 94),   (253, 164, 175), (251, 113, 133), (244, 63, 94),   (255, 255, 255)),
    "green":  ((16, 185, 129),  (110, 231, 183), (52, 211, 153),  (16, 185, 129),  (12, 20, 18)),
    "violet": ((139, 92, 246),  (196, 181, 253), (167, 139, 250), (139, 92, 246),  (255, 255, 255)),
}


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


user32.GetDC.argtypes = (wt.HWND,)
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = (wt.HWND, wt.HDC)
user32.ReleaseDC.restype = ctypes.c_int
user32.UpdateLayeredWindow.argtypes = (
    wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE),
    wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD,
)
user32.UpdateLayeredWindow.restype = wt.BOOL
user32.SetWindowDisplayAffinity.argtypes = (wt.HWND, wt.DWORD)
user32.SetWindowDisplayAffinity.restype = wt.BOOL
user32.SetTimer.argtypes = (wt.HWND, ULONG_PTR, wt.UINT, ctypes.c_void_p)
user32.SetTimer.restype = ULONG_PTR
user32.KillTimer.argtypes = (wt.HWND, ULONG_PTR)
user32.KillTimer.restype = wt.BOOL
user32.GetMessageW.argtypes = (ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
user32.GetMessageW.restype = wt.BOOL
user32.PeekMessageW.argtypes = (ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
user32.PeekMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = (ctypes.POINTER(wt.MSG),)
user32.TranslateMessage.restype = wt.BOOL
user32.DispatchMessageW.argtypes = (ctypes.POINTER(wt.MSG),)
user32.DispatchMessageW.restype = wt.LPARAM
user32.PostThreadMessageW.argtypes = (wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM)
user32.PostThreadMessageW.restype = wt.BOOL
user32.SetWindowsHookExW.argtypes = (ctypes.c_int, ctypes.c_void_p, wt.HINSTANCE, wt.DWORD)
user32.SetWindowsHookExW.restype = wt.HANDLE
user32.UnhookWindowsHookEx.argtypes = (wt.HANDLE,)
user32.UnhookWindowsHookEx.restype = wt.BOOL
user32.CallNextHookEx.argtypes = (wt.HANDLE, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.CallNextHookEx.restype = wt.LPARAM
user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
user32.GetAsyncKeyState.restype = ctypes.c_short
gdi32.CreateCompatibleDC.argtypes = (wt.HDC,)
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateDIBSection.argtypes = (wt.HDC, ctypes.POINTER(BITMAPINFOHEADER), wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD)
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = (wt.HDC, wt.HGDIOBJ)
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = (wt.HGDIOBJ,)
gdi32.DeleteObject.restype = wt.BOOL
gdi32.DeleteDC.argtypes = (wt.HDC,)
gdi32.DeleteDC.restype = wt.BOOL
kernel32.GetCurrentThreadId.argtypes = ()
kernel32.GetCurrentThreadId.restype = wt.DWORD


def _rgba_to_premultiplied_bgra(rgba: Image.Image) -> bytes:
    pre = rgba.convert("RGBa")
    r, g, b, a = pre.split()
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


def _blit_bgra(hwnd: int, x: int, y: int, w: int, h: int, bgra: bytes, sca: int = 255) -> None:
    if not hwnd or w <= 0 or h <= 0 or not bgra:
        return
    if len(bgra) != int(w) * int(h) * 4:
        return
    hdc_screen = 0
    hdc_mem = 0
    hbmp = 0
    old = 0
    try:
        hdc_screen = user32.GetDC(0)
        if not hdc_screen:
            return
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            return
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
        sz = wt.SIZE(int(w), int(h))
        pt_src = wt.POINT(0, 0)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, max(0, min(255, int(sca))), AC_SRC_ALPHA)
        user32.UpdateLayeredWindow(
            int(hwnd), hdc_screen, ctypes.byref(pt_dst), ctypes.byref(sz),
            hdc_mem, ctypes.byref(pt_src), 0, ctypes.byref(blend), ULW_ALPHA,
        )
    finally:
        if old and hdc_mem:
            gdi32.SelectObject(hdc_mem, old)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        if hdc_screen:
            user32.ReleaseDC(0, hdc_screen)


def _set_capture_affinity(hwnd: int, exclude: bool) -> None:
    if not hwnd:
        return
    try:
        user32.SetWindowDisplayAffinity.argtypes = (wt.HWND, wt.DWORD)
        user32.SetWindowDisplayAffinity.restype = wt.BOOL
        user32.SetWindowDisplayAffinity(int(hwnd), WDA_EXCLUDEFROMCAPTURE if exclude else 0)
    except Exception:
        pass


_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _load_font(weight: str, size_px: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    sz = max(10, int(round(size_px)))
    key = (weight, sz)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    fonts_dir = pathlib.Path(os.environ["WINDIR"]) / "Fonts"
    candidates = {
        "bold": ("segoeuib.ttf", "arialbd.ttf", "segoeui.ttf"),
        "semibold": ("seguisb.ttf", "segoeuib.ttf", "segoeui.ttf"),
        "regular": ("segoeui.ttf", "arial.ttf"),
    }.get(weight, ("segoeui.ttf", "arial.ttf"))
    fallback = "DejaVuSans.ttf" if weight == "regular" else "DejaVuSans-Bold.ttf"
    bundled = pathlib.Path(__file__).with_name("fonts") / fallback
    for p in [*(fonts_dir / fn for fn in candidates), bundled]:
        if p.exists():
            try:
                f = ImageFont.truetype(str(p), sz)
                _FONT_CACHE[key] = f
                return f
            except Exception:
                pass
    raise RuntimeError("No compatible font found. Extract the complete FastDesktop archive, including fonts.")


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int, max_lines: int = 8) -> list[str]:
    """Word-wrap text (preserving explicit newlines) to fit inside `max_width` pixels."""
    def fits(value):
        bounds = draw.textbbox((0, 0), value, font=font)
        return bounds[2] - bounds[0] <= max_width

    lines = []
    for paragraph in text.splitlines():
        current = ""
        for word in paragraph.split():
            proposal = f"{current} {word}" if current else word
            if fits(proposal):
                current = proposal
                continue
            if current:
                lines.append(current)
            current = ""
            for char in word:
                if current and not fits(current + char):
                    lines.append(current)
                    current = ""
                    if len(lines) >= max_lines:
                        break
                current += char
            if len(lines) >= max_lines:
                break
        lines.append(current)
        if len(lines) > max_lines:
            break
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1].rstrip()
        while last and not fits(last + "…"):
            last = last[:-1]
        lines[-1] = last + "…"
    return lines


def _rect_intersects(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def _rect_intersection_area(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    l = max(a[0], b[0])
    t = max(a[1], b[1])
    r = min(a[2], b[2])
    bt = min(a[3], b[3])
    return max(0, r - l) * max(0, bt - t)


def _point_in_rect(pt: tuple[int, int], r: tuple[int, int, int, int], margin: int = 0) -> bool:
    return (r[0] - margin) <= pt[0] <= (r[2] + margin) and (r[1] - margin) <= pt[1] <= (r[3] + margin)


def compute_bubble_placement(
    target_rect: tuple[int, int, int, int],
    card_w: int,
    card_h: int,
    tail_h: int,
    gap: int,
    monitor_rect: tuple[int, int, int, int],
    preferred_side: str = "auto",
    avoid_rects: list[tuple[int, int, int, int]] | None = None,
    cursor_pt: tuple[int, int] | None = None,
    exclude_sides: set[str] | None = None,
) -> tuple[str, tuple[int, int, int, int], tuple[int, int]]:
    """Compute best side ('top'|'bottom'|'right'|'left'), card screen rect, and target anchor point.

    Returns (side, (card_l, card_t, card_r, card_b), (anchor_x, anchor_y)).
    `side` is where the bubble sits relative to the target (e.g. 'top' means bubble is ABOVE target, tail points DOWN).
    """
    tl, tt, tr, tb = target_rect
    tcx = (tl + tr) // 2
    tcy = (tt + tb) // 2
    ml, mt, mr, mb = monitor_rect
    edge_pad = 12
    offset = tail_h + gap

    all_sides = ["top", "bottom", "right", "left"]
    if preferred_side in all_sides:
        order = [preferred_side] + [s for s in all_sides if s != preferred_side]
    else:
        order = ["top", "bottom", "right", "left"]

    best_score = -1e18
    best_res: tuple[str, tuple[int, int, int, int], tuple[int, int]] | None = None

    for idx, side in enumerate(order):
        if exclude_sides and side in exclude_sides:
            continue
        if side == "top":
            cl = max(ml + edge_pad, min(mr - edge_pad - card_w, tcx - card_w // 2))
            ct = tt - offset - card_h
            anchor = (tcx, tt - gap)
        elif side == "bottom":
            cl = max(ml + edge_pad, min(mr - edge_pad - card_w, tcx - card_w // 2))
            ct = tb + offset
            anchor = (tcx, tb + gap)
        elif side == "right":
            cl = tr + offset
            ct = max(mt + edge_pad, min(mb - edge_pad - card_h, tcy - card_h // 2))
            anchor = (tr + gap, tcy)
        else:  # left
            cl = tl - offset - card_w
            ct = max(mt + edge_pad, min(mb - edge_pad - card_h, tcy - card_h // 2))
            anchor = (tl - gap, tcy)

        # Slide along the same edge if a neighboring card or field would be covered.
        if avoid_rects:
            horizontal = side in ("top", "bottom")
            start = cl if horizontal else ct
            size = card_w if horizontal else card_h
            edge_min = (ml if horizontal else mt) + edge_pad
            edge_max = (mr if horizontal else mb) - edge_pad - size
            anchor_pos = tcx if horizontal else tcy
            lo, hi = max(edge_min, anchor_pos - size + 22), min(edge_max, anchor_pos - 22)
            if lo <= hi:
                offsets = {max(lo, min(hi, start))}
                for aleft, atop, aright, abottom in avoid_rects:
                    near, far = (aleft, aright) if horizontal else (atop, abottom)
                    offsets.update((max(lo, min(hi, near - size - gap)), max(lo, min(hi, far + gap))))

                def shift_cost(pos):
                    l, t = (pos, ct) if horizontal else (cl, pos)
                    box = (l, t, l + card_w, t + card_h)
                    overlap = sum(_rect_intersection_area(box, obstacle) for obstacle in avoid_rects)
                    return overlap, abs(pos - start), pos

                chosen = min(offsets, key=shift_cost)
                if horizontal:
                    cl = chosen
                else:
                    ct = chosen

        cr = cl + card_w
        cb = ct + card_h

        # Measure how cleanly this side fits inside the monitor
        overflow_x = max(0, (ml + edge_pad) - cl) + max(0, cr - (mr - edge_pad))
        overflow_y = max(0, (mt + edge_pad) - ct) + max(0, cb - (mb - edge_pad))
        fits_cleanly = (overflow_x == 0 and overflow_y == 0)

        # Clamp if needed only for final fallback
        cl_c = max(ml + edge_pad, min(mr - edge_pad - card_w, cl))
        ct_c = max(mt + edge_pad, min(mb - edge_pad - card_h, ct))
        rect = (cl_c, ct_c, cl_c + card_w, ct_c + card_h)

        score = 0.0
        if fits_cleanly:
            score += 10000.0
        else:
            score -= (overflow_x + overflow_y) * 20.0

        # Strongly avoid overlapping target itself
        ov_target = _rect_intersection_area(rect, target_rect)
        score -= ov_target * 50.0

        # Avoid overlapping other guide targets/cards
        if avoid_rects:
            for ar in avoid_rects:
                score -= _rect_intersection_area(rect, ar) * 5.0

        # Strongly avoid the current mouse cursor (when dodging!)
        if cursor_pt is not None and _point_in_rect(cursor_pt, rect, margin=26):
            score -= 25000.0

        # Small tie-breaker favoring natural order
        score -= idx * 25.0

        if score > best_score:
            best_score = score
            best_res = (side, rect, anchor)

    assert best_res is not None
    return best_res


def compute_pushed_placement(
    target_rect: tuple[int, int, int, int],
    card_w: int,
    card_h: int,
    monitor_rect: tuple[int, int, int, int],
    cursor_pt: tuple[int, int],
    avoid_rects: list[tuple[int, int, int, int]] | None = None,
) -> tuple[str, tuple[int, int, int, int], tuple[int, int]] | None:
    """When all 4 tight sides around target are blocked by screen edge or cursor, push the bubble
    away from `cursor_pt` while keeping the pointer aimed at `target_rect`."""
    tl, tt, tr, tb = target_rect
    tcx = (tl + tr) // 2
    tcy = (tt + tb) // 2
    ml, mt, mr, mb = monitor_rect
    cx, cy = cursor_pt
    edge_pad = 14
    cur_pad = 36

    # Candidate pushed card positions: left of cursor, right of cursor, below cursor, above cursor
    raw_cands = [
        (cx - cur_pad - card_w, max(mt + edge_pad, min(mb - edge_pad - card_h, tcy - card_h // 2))),
        (cx + cur_pad,          max(mt + edge_pad, min(mb - edge_pad - card_h, tcy - card_h // 2))),
        (max(ml + edge_pad, min(mr - edge_pad - card_w, tcx - card_w // 2)), cy + cur_pad),
        (max(ml + edge_pad, min(mr - edge_pad - card_w, tcx - card_w // 2)), cy - cur_pad - card_h),
        # Also diagonal pull-away (e.g. top-right corner -> pull further left & slightly down/up)
        (cx - cur_pad - card_w, mt + edge_pad),
        (ml + edge_pad,         cy + cur_pad),
    ]

    best_score = -1e18
    best_res: tuple[str, tuple[int, int, int, int], tuple[int, int]] | None = None

    for cl, ct in raw_cands:
        cl = max(ml + edge_pad, min(mr - edge_pad - card_w, int(cl)))
        ct = max(mt + edge_pad, min(mb - edge_pad - card_h, int(ct)))
        rect = (cl, ct, cl + card_w, ct + card_h)
        if _point_in_rect(cursor_pt, rect, margin=22):
            continue
        if _rect_intersects(rect, target_rect):
            continue

        # Determine which card edge faces the target center and clamp max pointer stretch
        ccx = (rect[0] + rect[2]) // 2
        ccy = (rect[1] + rect[3]) // 2
        dx = tcx - ccx
        dy = tcy - ccy
        if abs(dx) >= abs(dy):
            if dx > 0:
                side = "left"   # card is to the left of target -> tail exits right edge
                anchor = (tl - 6, tcy)
                stretch = max(0, anchor[0] - rect[2])
            else:
                side = "right"  # card is to the right of target -> tail exits left edge
                anchor = (tr + 6, tcy)
                stretch = max(0, rect[0] - anchor[0])
        else:
            if dy > 0:
                side = "top"    # card is above target -> tail exits bottom edge
                anchor = (tcx, tt - 6)
                stretch = max(0, anchor[1] - rect[3])
            else:
                side = "bottom" # card is below target -> tail exits top edge
                anchor = (tcx, tb + 6)
                stretch = max(0, rect[1] - anchor[1])

        if stretch > 480:
            continue

        score = 10000.0 - math.hypot(dx, dy) * 2.5
        if avoid_rects:
            for ar in avoid_rects:
                score -= _rect_intersection_area(rect, ar) * 6.0
        if score > best_score:
            best_score = score
            best_res = (side, rect, anchor)

    return best_res


def _opposite_side(side: str) -> str:
    return {"top": "bottom", "bottom": "top", "left": "right", "right": "left"}.get(side, "bottom")


def render_ring_frames(
    target_rect: tuple[int, int, int, int],
    *,
    shape: str = "rect",
    accent: str = "amber",
    dpi_scale: float = 1.0,
    step_num: int | None = None,
    n_phases: int = 6,
) -> tuple[list[bytes], tuple[int, int, int, int]]:
    """Pre-render `n_phases` smooth pulsing frames for the click-through highlight ring.

    Returns (list_of_premultiplied_bgra, (win_x, win_y, win_w, win_h)).
    """
    sc = max(0.85, min(2.5, float(dpi_scale)))
    prim, bright, glow, badge_bg, badge_fg = ACCENTS.get(accent, ACCENTS["amber"])
    tl, tt, tr, tb = target_rect
    tw = max(12, tr - tl)
    th = max(12, tb - tt)

    ring_pad = int(round(5 * sc))
    glow_margin = int(round(16 * sc))
    extra_top = int(round(10 * sc)) if step_num is not None else 0
    extra_left = int(round(10 * sc)) if step_num is not None else 0

    if shape == "point":
        cx = (tl + tr) // 2
        cy = (tt + tb) // 2
        base_r = int(round(20 * sc))
        win_w = (base_r + glow_margin) * 2 + extra_left
        win_h = (base_r + glow_margin) * 2 + extra_top
        win_x = cx - (base_r + glow_margin) - extra_left
        win_y = cy - (base_r + glow_margin) - extra_top
        rel_cx = cx - win_x
        rel_cy = cy - win_y
    else:
        win_w = tw + (ring_pad + glow_margin) * 2 + extra_left
        win_h = th + (ring_pad + glow_margin) * 2 + extra_top
        win_x = tl - ring_pad - glow_margin - extra_left
        win_y = tt - ring_pad - glow_margin - extra_top
        rx0 = glow_margin + extra_left
        ry0 = glow_margin + extra_top
        rx1 = rx0 + tw + ring_pad * 2
        ry1 = ry0 + th + ring_pad * 2

    area = win_w * win_h
    ss = 1 if area > 1_200_000 else 2  # drop 2x supersampling on large/4K targets to cap memory
    eff_phases = min(max(1, n_phases), 2 if area > 2_000_000 else max(1, n_phases))
    frames: list[bytes] = []
    font_num = _load_font("bold", int(round(12 * sc * ss))) if step_num is not None else None

    for pi in range(eff_phases):
        t = pi / float(max(1, eff_phases - 1))  # 0.0 .. 1.0
        glow_alpha = int(round(85 + 115 * t))
        glow_expand = int(round((2 + 4 * t) * sc))
        stroke_w = max(2, int(round((3.0 + 0.6 * t) * sc * ss)))
        dark_w = stroke_w + int(round(3.0 * sc * ss))
        radius = int(round(min(11 * sc, max(5 * sc, min(tw, th) * 0.22)) * ss))

        # 1) Soft outer glow layer (rendered at 1x then blurred for speed & smoothness)
        glow_img = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow_img)
        if shape == "point":
            gr = base_r + glow_expand
            gd.ellipse(
                (rel_cx - gr, rel_cy - gr, rel_cx + gr, rel_cy + gr),
                outline=(glow[0], glow[1], glow[2], glow_alpha),
                width=max(3, int(round((5 + 3 * t) * sc))),
            )
        else:
            gd.rounded_rectangle(
                (rx0 - glow_expand, ry0 - glow_expand, rx1 + glow_expand, ry1 + glow_expand),
                radius=max(4, radius // ss + glow_expand),
                outline=(glow[0], glow[1], glow[2], glow_alpha),
                width=max(3, int(round((5 + 3 * t) * sc))),
            )
        glow_img = glow_img.filter(ImageFilter.GaussianBlur(radius=max(2.0, (4.5 + 2.5 * t) * sc)))

        # 2) Sharp dual-contrast stroke layer at 2x supersampling
        hi = Image.new("RGBA", (win_w * ss, win_h * ss), (0, 0, 0, 0))
        hd = ImageDraw.Draw(hi)
        if shape == "point":
            rcx, rcy = rel_cx * ss, rel_cy * ss
            rr = int(round((base_r + t * 2.5 * sc) * ss))
            # Dark contrast backing ring
            hd.ellipse((rcx - rr, rcy - rr, rcx + rr, rcy + rr), outline=(10, 12, 20, 215), width=dark_w)
            # Bright primary ring
            hd.ellipse((rcx - rr, rcy - rr, rcx + rr, rcy + rr), outline=(prim[0], prim[1], prim[2], 255), width=stroke_w)
            # Inner highlight shimmer
            rr_in = max(4, rr - int(round(1.5 * sc * ss)))
            hd.ellipse((rcx - rr_in, rcy - rr_in, rcx + rr_in, rcy + rr_in), outline=(bright[0], bright[1], bright[2], int(150 + 95 * t)), width=max(1, int(round(1.0 * sc * ss))))
            # Center dot
            dr = max(3, int(round(4.0 * sc * ss)))
            hd.ellipse((rcx - dr - 2, rcy - dr - 2, rcx + dr + 2, rcy + dr + 2), fill=(10, 12, 20, 210))
            hd.ellipse((rcx - dr, rcy - dr, rcx + dr, rcy + dr), fill=(bright[0], bright[1], bright[2], 255))
            bx, by = rcx - rr, rcy - rr
        else:
            x0, y0, x1, y1 = rx0 * ss, ry0 * ss, rx1 * ss, ry1 * ss
            # Subtle tinted interior wash on pulse peak (very light so UI stays 100% readable)
            wash_a = int(round(10 + 14 * t))
            hd.rounded_rectangle((x0, y0, x1, y1), radius=radius, fill=(prim[0], prim[1], prim[2], wash_a))
            # Dark outer backing stroke for high contrast on white backgrounds
            hd.rounded_rectangle((x0 - 2, y0 - 2, x1 + 2, y1 + 2), radius=radius + 2, outline=(10, 12, 20, 215), width=dark_w)
            # Crisp accent stroke
            hd.rounded_rectangle((x0, y0, x1, y1), radius=radius, outline=(prim[0], prim[1], prim[2], 255), width=stroke_w)
            # Bright inner highlight rim
            inset = max(1, stroke_w // 2)
            hd.rounded_rectangle(
                (x0 + inset, y0 + inset, x1 - inset, y1 - inset),
                radius=max(2, radius - inset),
                outline=(bright[0], bright[1], bright[2], int(145 + 100 * t)),
                width=max(1, int(round(1.1 * sc * ss))),
            )
            bx, by = x0, y0

        # Optional step number badge at top-left corner of the ring
        if step_num is not None and font_num is not None:
            br = int(round(11 * sc * ss))
            bcx = max(br + 2, bx)
            bcy = max(br + 2, by)
            hd.ellipse((bcx - br - 3, bcy - br - 3, bcx + br + 3, bcy + br + 3), fill=(10, 12, 20, 225))
            hd.ellipse((bcx - br, bcy - br, bcx + br, bcy + br), fill=(badge_bg[0], badge_bg[1], badge_bg[2], 255))
            ns = str(step_num)
            nb = hd.textbbox((0, 0), ns, font=font_num)
            nw, nh = nb[2] - nb[0], nb[3] - nb[1]
            hd.text((bcx - nw // 2 - nb[0], bcy - nh // 2 - nb[1]), ns, font=font_num, fill=(badge_fg[0], badge_fg[1], badge_fg[2], 255))

        sharp = hi.resize((win_w, win_h), Image.Resampling.LANCZOS)
        comp = Image.alpha_composite(glow_img, sharp)
        frames.append(_rgba_to_premultiplied_bgra(comp))

    return frames, (win_x, win_y, win_w, win_h)


def measure_bubble_card(
    title_badge: str,
    text: str,
    dpi_scale: float = 1.0,
    multi_hint: bool = False,
    language: str | None = None,
) -> dict[str, Any]:
    """Compute exact card dimensions (logical screen px) and wrapped text lines."""
    sc = max(0.85, min(2.5, float(dpi_scale)))
    dummy = Image.new("RGBA", (8, 8))
    dr = ImageDraw.Draw(dummy)

    f_badge = _load_font("bold", int(round(12.5 * sc)))
    f_body = _load_font("semibold", int(round(14.0 * sc)))
    f_hint = _load_font("regular", int(round(10.5 * sc)))

    pad_x = int(round(15 * sc))
    pad_y = int(round(12 * sc))
    close_sz = int(round(24 * sc))
    max_body_w = int(round(310 * sc))
    min_card_w = int(round(186 * sc))

    english = guide_language(language, text) == "en"
    badge_txt = (title_badge or "").strip()[:36] or ("Here" if english else "Здесь")
    badge_txt = wrap_text(dr, badge_txt, f_badge, int(232 * sc), max_lines=1)[0]
    bb = dr.textbbox((0, 0), badge_txt, font=f_badge)
    badge_tw = bb[2] - bb[0]
    badge_th = bb[3] - bb[1]
    badge_px = int(round(9 * sc))
    badge_py = int(round(4 * sc))
    badge_w = badge_tw + badge_px * 2
    badge_h = max(int(round(22 * sc)), badge_th + badge_py * 2)

    lines = wrap_text(dr, (text or "").strip(), f_body, max_body_w, max_lines=7)
    line_heights: list[int] = []
    max_lw = 0
    for ln in lines:
        lb = dr.textbbox((0, 0), ln or "Й", font=f_body)
        max_lw = max(max_lw, lb[2] - lb[0])
        line_heights.append(max(int(round(17 * sc)), lb[3] - lb[1]))
    line_step = int(round(max(line_heights, default=int(round(18 * sc))) * 1.32))

    if english:
        hint_txt = "× close · Esc closes all" if multi_hint else "Esc to hide"
    else:
        hint_txt = "× убрать · Esc — все" if multi_hint else "Esc — скрыть"
    hb = dr.textbbox((0, 0), hint_txt, font=f_hint)
    hint_w = hb[2] - hb[0]
    hint_h = max(int(round(13 * sc)), hb[3] - hb[1])

    header_w = badge_w + int(round(14 * sc)) + close_sz
    content_w = max(header_w, max_lw, hint_w)
    card_w = max(min_card_w, min(int(round(360 * sc)), content_w + pad_x * 2))

    header_h = max(badge_h, close_sz)
    body_gap = int(round(9 * sc)) if lines else 0
    body_h = (line_step * len(lines)) if lines else 0
    footer_gap = int(round(7 * sc))
    card_h = pad_y + header_h + body_gap + body_h + footer_gap + hint_h + pad_y

    return {
        "scale": sc,
        "card_w": card_w,
        "card_h": card_h,
        "pad_x": pad_x,
        "pad_y": pad_y,
        "badge_txt": badge_txt,
        "badge_w": badge_w,
        "badge_h": badge_h,
        "badge_px": badge_px,
        "badge_py": badge_py,
        "close_sz": close_sz,
        "header_h": header_h,
        "lines": lines,
        "line_step": line_step,
        "body_gap": body_gap,
        "body_h": body_h,
        "footer_gap": footer_gap,
        "hint_txt": hint_txt,
        "hint_h": hint_h,
        "tail_h": int(round(13 * sc)),
        "tail_base": int(round(20 * sc)),
        "shadow_pad": int(round(14 * sc)),
    }


def render_bubble_pair(
    metrics: dict[str, Any],
    *,
    side: str,
    card_rect: tuple[int, int, int, int],
    anchor_pt: tuple[int, int],
    accent: str = "amber",
) -> dict[str, Any]:
    """Render seamless translucent dark-glass speech bubble + triangular pointer (normal & close-hover BGRA).

    Returns dict with: win_rect (x,y,w,h), card_local_rect, close_local_rect, bgra_normal, bgra_hover.
    """
    sc = float(metrics["scale"])
    card_w = int(metrics["card_w"])
    card_h = int(metrics["card_h"])
    tail_h = int(metrics["tail_h"])
    tail_base = int(metrics["tail_base"])
    sp = int(metrics["shadow_pad"])
    prim, bright, glow, badge_bg, badge_fg = ACCENTS.get(accent, ACCENTS["amber"])

    # Compute window bounds that tightly wrap card + bounded tail + drop shadow
    cl, ct, cr, cb = card_rect
    max_stretch = int(round(480 * sc))
    ax = max(cl - max_stretch, min(cr + max_stretch, int(anchor_pt[0])))
    ay = max(ct - max_stretch, min(cb + max_stretch, int(anchor_pt[1])))

    ext_l = sp + max(tail_h if side == "right" else 0, cl - ax)
    ext_r = sp + max(tail_h if side == "left" else 0, ax - cr)
    ext_t = sp + max(tail_h if side == "bottom" else 0, ct - ay)
    ext_b = sp + max(tail_h if side == "top" else 0, ay - cb)

    win_x = cl - ext_l
    win_y = ct - ext_t
    win_w = card_w + ext_l + ext_r
    win_h = card_h + ext_t + ext_b

    # Card coordinates inside window
    cx0, cy0 = ext_l, ext_t
    cx1, cy1 = ext_l + card_w, ext_t + card_h

    # Corner radius and clamped pointer base along the edge facing the target
    rad = int(round(13 * sc))
    margin_along = rad + tail_base // 2 + int(round(4 * sc))

    # Build pointer triangle vertices (tip reaches anchor_pt even when bubble is pulled away from cursor)
    tip_x = ax - win_x
    tip_y = ay - win_y
    if side == "top":
        tx_mid = max(cx0 + margin_along, min(cx1 - margin_along, tip_x))
        p_base1 = (tx_mid - tail_base // 2, cy1)
        p_base2 = (tx_mid + tail_base // 2, cy1)
        p_tip = (tip_x, max(cy1 + tail_h, tip_y))
    elif side == "bottom":
        tx_mid = max(cx0 + margin_along, min(cx1 - margin_along, tip_x))
        p_base1 = (tx_mid - tail_base // 2, cy0)
        p_base2 = (tx_mid + tail_base // 2, cy0)
        p_tip = (tip_x, min(cy0 - tail_h, tip_y))
    elif side == "right":
        ty_mid = max(cy0 + margin_along, min(cy1 - margin_along, tip_y))
        p_base1 = (cx0, ty_mid - tail_base // 2)
        p_base2 = (cx0, ty_mid + tail_base // 2)
        p_tip = (min(cx0 - tail_h, tip_x), tip_y)
    else:  # left
        ty_mid = max(cy0 + margin_along, min(cy1 - margin_along, tip_y))
        p_base1 = (cx1, ty_mid - tail_base // 2)
        p_base2 = (cx1, ty_mid + tail_base // 2)
        p_tip = (max(cx1 + tail_h, tip_x), tip_y)

    # 1) Soft drop shadow (1x blurred)
    sh_img = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
    sh_d = ImageDraw.Draw(sh_img)
    sh_dy = int(round(3 * sc))
    sh_d.rounded_rectangle((cx0, cy0 + sh_dy, cx1, cy1 + sh_dy), radius=rad, fill=(0, 0, 0, 145))
    sh_d.polygon([(p_base1[0], p_base1[1] + sh_dy), (p_tip[0], p_tip[1] + sh_dy), (p_base2[0], p_base2[1] + sh_dy)], fill=(0, 0, 0, 130))
    sh_img = sh_img.filter(ImageFilter.GaussianBlur(radius=max(3.0, 6.5 * sc)))

    # 2) Build supersampled glass-dark card + seamless tail (cap supersampling on large bounds)
    ss = 1 if (win_w * win_h) > 1_200_000 else 2
    W2, H2 = win_w * ss, win_h * ss
    x0, y0, x1, y1 = cx0 * ss, cy0 * ss, cx1 * ss, cy1 * ss
    r2 = rad * ss
    b1 = (p_base1[0] * ss, p_base1[1] * ss)
    b2 = (p_base2[0] * ss, p_base2[1] * ss)
    tip = (p_tip[0] * ss, p_tip[1] * ss)

    # Silhouette mask for vertical dark-glass gradient fill
    mask = Image.new("L", (W2, H2), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle((x0, y0, x1, y1), radius=r2, fill=255)
    # Slight 2px overlap into card guarantees zero hairline seam between card and tail
    if side == "top":
        poly = [(b1[0], b1[1] - 3), tip, (b2[0], b2[1] - 3)]
    elif side == "bottom":
        poly = [(b1[0], b1[1] + 3), tip, (b2[0], b2[1] + 3)]
    elif side == "right":
        poly = [(b1[0] + 3, b1[1]), tip, (b2[0] + 3, b2[1])]
    else:
        poly = [(b1[0] - 3, b1[1]), tip, (b2[0] - 3, b2[1])]
    md.polygon(poly, fill=255)

    # Vertical translucent gradient (dark obsidian glass with subtle top highlight)
    grad = Image.new("RGBA", (1, H2))
    gp = grad.load()
    span = max(1, y1 - y0)
    for yy in range(H2):
        frac = max(0.0, min(1.0, (yy - y0) / float(span)))
        rr = int(round(22 - 9 * frac))
        gg = int(round(27 - 11 * frac))
        bb = int(round(40 - 15 * frac))
        aa = int(round(222 + 16 * frac))
        gp[0, yy] = (rr, gg, bb, aa)
    grad_full = grad.resize((W2, H2), Image.Resampling.NEAREST)
    body_hi = Image.new("RGBA", (W2, H2), (0, 0, 0, 0))
    body_hi.paste(grad_full, (0, 0), mask)

    bd = ImageDraw.Draw(body_hi)
    # Subtle top glass sheen line inside card
    bd.line((x0 + r2, y0 + ss, x1 - r2, y0 + ss), fill=(255, 255, 255, 34), width=ss)

    # Seamless glowing border around card + tail (draw card border, then erase base bridge, then draw tail sides)
    bw = max(2, int(round(1.6 * sc * ss)))
    border_col = (prim[0], prim[1], prim[2], 235)
    bd.rounded_rectangle((x0, y0, x1, y1), radius=r2, outline=border_col, width=bw)
    # Paint over the border segment across the tail opening with matching glass fill so card flows into tail
    fill_mid = (16, 20, 30, 232) if side in ("top", "left", "right") else (21, 26, 38, 224)
    if side in ("top", "bottom"):
        bd.line((b1[0] + bw, b1[1], b2[0] - bw, b2[1]), fill=fill_mid, width=bw * 2 + 2)
    else:
        bd.line((b1[0], b1[1] + bw, b2[0], b2[1] - bw), fill=fill_mid, width=bw * 2 + 2)
    # Crisp tail edges meeting at the tip
    bd.line([b1, tip, b2], fill=border_col, width=bw, joint="curve")

    # Typography & header elements
    f_badge = _load_font("bold", int(round(12.5 * sc * ss)))
    f_body = _load_font("semibold", int(round(14.0 * sc * ss)))
    f_hint = _load_font("regular", int(round(10.5 * sc * ss)))

    px = int(metrics["pad_x"]) * ss
    py = int(metrics["pad_y"]) * ss
    badge_w = int(metrics["badge_w"]) * ss
    badge_h = int(metrics["badge_h"]) * ss
    header_h = int(metrics["header_h"]) * ss

    # Accent pill badge ("ТУТ!")
    bx0 = x0 + px
    by0 = y0 + py + (header_h - badge_h) // 2
    bd.rounded_rectangle((bx0, by0, bx0 + badge_w, by0 + badge_h), radius=badge_h // 2, fill=(badge_bg[0], badge_bg[1], badge_bg[2], 255))
    btxt = str(metrics["badge_txt"])
    btb = bd.textbbox((0, 0), btxt, font=f_badge)
    btw, bth = btb[2] - btb[0], btb[3] - btb[1]
    bd.text(
        (bx0 + (badge_w - btw) // 2 - btb[0], by0 + (badge_h - bth) // 2 - btb[1]),
        btxt,
        font=f_badge,
        fill=(badge_fg[0], badge_fg[1], badge_fg[2], 255),
    )

    # Body text
    ty = y0 + py + header_h + int(metrics["body_gap"]) * ss
    line_step = int(metrics["line_step"]) * ss
    for ln in metrics["lines"]:
        if ln:
            bd.text((x0 + px, ty), ln, font=f_body, fill=(248, 250, 252, 255))
        ty += line_step

    # Subtle footer hint
    fy = y0 + py + header_h + int(metrics["body_gap"]) * ss + int(metrics["body_h"]) * ss + int(metrics["footer_gap"]) * ss
    bd.text((x0 + px, fy), str(metrics["hint_txt"]), font=f_hint, fill=(148, 163, 184, 210))

    # Close 'x' button geometry (local logical coords + 2x draw)
    close_sz = int(metrics["close_sz"])
    cl_lx = cx1 - int(metrics["pad_x"]) - close_sz
    cl_ly = cy0 + int(metrics["pad_y"]) + (int(metrics["header_h"]) - close_sz) // 2
    close_local = (cl_lx, cl_ly, cl_lx + close_sz, cl_ly + close_sz)

    def _draw_close(base_hi: Image.Image, hover: bool) -> bytes:
        im = base_hi.copy()
        cd = ImageDraw.Draw(im)
        kx0, ky0, kx1, ky1 = cl_lx * ss, cl_ly * ss, (cl_lx + close_sz) * ss, (cl_ly + close_sz) * ss
        if hover:
            cd.ellipse((kx0, ky0, kx1, ky1), fill=(244, 63, 94, 235), outline=(253, 164, 175, 255), width=max(1, int(round(1.2 * sc * ss))))
            x_col = (255, 255, 255, 255)
        else:
            cd.ellipse((kx0, ky0, kx1, ky1), fill=(255, 255, 255, 26), outline=(255, 255, 255, 55), width=max(1, int(round(1.0 * sc * ss))))
            x_col = (226, 232, 240, 235)
        ins = int(round(close_sz * 0.31 * ss))
        xw = max(2, int(round(1.8 * sc * ss)))
        cd.line((kx0 + ins, ky0 + ins, kx1 - ins, ky1 - ins), fill=x_col, width=xw)
        cd.line((kx1 - ins, ky0 + ins, kx0 + ins, ky1 - ins), fill=x_col, width=xw)
        down = im.resize((win_w, win_h), Image.Resampling.LANCZOS)
        comp = Image.alpha_composite(sh_img, down)
        return _rgba_to_premultiplied_bgra(comp)

    return {
        "win_rect": (win_x, win_y, win_w, win_h),
        "card_local_rect": (cx0, cy0, cx1, cy1),
        "close_local_rect": close_local,
        "bgra_normal": _draw_close(body_hi, False),
        "bgra_hover": _draw_close(body_hi, True),
    }


def _nearby_edit_fields(hwnd: int | None, target: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """Reserve visible native text fields when placing a callout on a form."""
    fields = []
    if not hwnd or not win32gui.IsWindow(hwnd):
        return fields

    def visit(child, _):
        if win32gui.IsWindowVisible(child) and "edit" in win32gui.GetClassName(child).lower():
            rect = win32gui.GetWindowRect(child)
            if rect != target:
                fields.append(rect)
        return len(fields) < 64

    try:
        win32gui.EnumChildWindows(hwnd, visit, None)
    except win32gui.error:
        pass
    return fields


@dataclass
class _GuideItemState:
    gid: str
    target_rect: tuple[int, int, int, int]
    shape: str  # "rect" | "point"
    title_badge: str
    text: str
    accent: str
    preferred_side: str
    dismiss_on_click: bool
    exclude_from_capture: bool
    timeout_sec: float
    step_num: int | None
    anchor_hwnd: int | None
    anchor_win_rect: tuple[int, int, int, int] | None
    created_at: float
    language: str = "auto"
    # Live UI thread state
    dpi_scale: float = 1.0
    monitor_rect: tuple[int, int, int, int] = (0, 0, 2560, 1440)
    ring_hwnd: int = 0
    bubble_hwnd: int = 0
    ring_frames: list[bytes] = field(default_factory=list)
    ring_win_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    metrics: dict[str, Any] = field(default_factory=dict)
    side: str = "top"
    card_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    bubble_win_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    card_local_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    close_local_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    bgra_normal: bytes = b""
    bgra_hover: bytes = b""
    # Dynamic interaction / animation state
    shown: bool = False
    hidden_by_window: bool = False
    close_hover: bool = False
    ghost: bool = False
    is_click_through: bool = True
    pulled_home_rect: tuple[int, int, int, int] | None = None
    hover_body_since: float = 0.0
    last_dodge_at: float = 0.0
    anim_from: tuple[int, int] | None = None
    anim_to: tuple[int, int] | None = None
    anim_start: float = 0.0
    anim_dur: float = 0.14
    cur_bubble_pos: tuple[int, int] | None = None
    lbtn_was_down: bool = False
    pending_close_at: float = 0.0


class GuideOverlayManager:
    """Dedicated lightweight Win32 UI thread + on-demand Esc hook for interactive visual guides."""

    def __init__(self, monitor_info_fn: Callable[[tuple[int, int, int, int]], tuple[tuple[int, int, int, int], float]]) -> None:
        self._monitor_info_fn = monitor_info_fn
        self._lock = threading.Lock()
        self._items: dict[str, _GuideItemState] = {}
        self._retired: list[_GuideItemState] = []
        self._bubble_hwnd_map: dict[int, str] = {}
        self._ui_tid: int = 0
        self._ui_ready = threading.Event()
        self._stopped = threading.Event()
        self.last_error: str | None = None
        # On-demand Esc hook (active ONLY when >=1 guide is on screen)
        self._esc_lock = threading.Lock()
        self._esc_tid: int = 0
        self._esc_thread: threading.Thread | None = None
        self._esc_stop: threading.Event | None = None

        self._ui_thread = threading.Thread(target=self._ui_loop, name="FastDesktopGuideUI", daemon=True)
        self._ui_thread.start()
        self._ui_ready.wait(timeout=3.0)

    def _ensure_esc_hook(self, want_active: bool) -> None:
        with self._esc_lock:
            if want_active:
                if self._esc_thread is not None and self._esc_thread.is_alive():
                    return
                ev = threading.Event()
                self._esc_stop = ev
                self._esc_tid = 0
                th = threading.Thread(target=self._esc_hook_loop, args=(ev,), name="FastDesktopGuideEsc", daemon=True)
                self._esc_thread = th
                th.start()
            else:
                ev = self._esc_stop
                tid = self._esc_tid
                self._esc_stop = None
                self._esc_thread = None
                self._esc_tid = 0
                if ev is not None:
                    ev.set()
                if tid:
                    try:
                        user32.PostThreadMessageW(int(tid), win32con.WM_QUIT, 0, 0)
                    except Exception:
                        pass

    def _esc_hook_loop(self, stop_ev: threading.Event) -> None:
        tid = int(kernel32.GetCurrentThreadId())
        msg = wt.MSG()
        # Force thread message queue creation BEFORE publishing _esc_tid so PostThreadMessageW(WM_QUIT) never fails
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        with self._esc_lock:
            if stop_ev.is_set() or self._esc_stop is not stop_ev:
                return
            self._esc_tid = tid
        KBPROC = ctypes.WINFUNCTYPE(wt.LPARAM, ctypes.c_int, wt.WPARAM, wt.LPARAM)

        def _kb(nCode: int, wParam: int, lParam: int) -> int:
            if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if kb.vkCode == VK_ESCAPE and not (kb.flags & LLKHF_INJECTED):
                    # Lock-free: post to UI thread so WH_KEYBOARD_LL never blocks on self._lock
                    ui_tid = self._ui_tid
                    if ui_tid:
                        try:
                            user32.PostThreadMessageW(int(ui_tid), WM_APP_QUIT + 1, 0, 0)
                        except Exception:
                            pass
            return int(user32.CallNextHookEx(None, nCode, wParam, lParam))

        cb = KBPROC(_kb)
        h_kb = user32.SetWindowsHookExW(WH_KEYBOARD_LL, cb, None, 0)
        if not h_kb:
            return
        try:
            if stop_ev.is_set():
                return
            while not stop_ev.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if stop_ev.is_set():
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            user32.UnhookWindowsHookEx(h_kb)

    def _signal_sync(self) -> None:
        tid = self._ui_tid
        if tid:
            try:
                user32.PostThreadMessageW(int(tid), WM_APP_SYNC, 0, 0)
            except Exception:
                pass

    def show(self, specs: list[dict[str, Any]], *, replace: bool = True) -> list[dict[str, Any]]:
        """Show one or more visual guide callouts. Returns summary list of active items."""
        now = time.monotonic()
        multi = (len(specs) > 1) or (not replace and self.count() > 0)
        created: list[dict[str, Any]] = []

        with self._lock:
            if replace:
                for it in self._items.values():
                    it.pending_close_at = 1.0  # mark for UI-thread destroy
            for idx, sp in enumerate(specs[:8]):
                gid = str(sp.get("id") or f"guide-{secrets.token_hex(3)}")
                trect = tuple(int(v) for v in sp["rect"])
                mon_rect, dpi_scale = self._monitor_info_fn(trect)
                shape = str(sp.get("shape") or "rect").lower()
                if shape not in ("rect", "point"):
                    shape = "rect"
                accent = str(sp.get("accent") or "amber").lower()
                if accent not in ACCENTS:
                    accent = "amber"
                pref_side = str(sp.get("placement") or "auto").lower()
                step_num = sp.get("step_num")
                if step_num is None and multi:
                    step_num = idx + 1
                ahwnd = int(sp["anchor_hwnd"]) if sp.get("anchor_hwnd") else None
                arect = None
                if ahwnd and win32gui.IsWindow(ahwnd):
                    try:
                        arect = tuple(int(v) for v in win32gui.GetWindowRect(ahwnd))
                    except Exception:
                        arect = None
                lang = guide_language(sp.get("language"), str(sp.get("text") or ""))
                step = "Step" if lang == "en" else "Шаг"
                badge = f"{step} {step_num}" if step_num else ("Here" if lang == "en" else "Здесь")
                st = _GuideItemState(
                    gid=gid,
                    target_rect=trect,
                    shape=shape,
                    title_badge=str(sp.get("title_badge") or badge),
                    language=lang,
                    text=str(sp.get("text") or ""),
                    accent=accent,
                    preferred_side=pref_side,
                    dismiss_on_click=bool(sp.get("dismiss_on_click", False)),
                    exclude_from_capture=not bool(sp.get("capture_visible", False)),
                    timeout_sec=max(0.0, float(sp.get("timeout_sec", 0.0))),
                    step_num=int(step_num) if step_num is not None else None,
                    anchor_hwnd=ahwnd,
                    anchor_win_rect=arect,
                    created_at=now,
                    dpi_scale=dpi_scale,
                    monitor_rect=mon_rect,
                )
                previous = self._items.get(gid)
                if previous is not None:
                    self._retired.append(previous)
                self._items[gid] = st
                created.append({
                    "id": gid,
                    "rect": list(trect),
                    "shape": shape,
                    "title_badge": st.title_badge,
                    "text": st.text,
                    "accent": accent,
                    "anchor_hwnd": ahwnd,
                })

        has_any = self.count() > 0
        self._ensure_esc_hook(has_any)
        self._signal_sync()
        return created

    def clear(self, guide_id: str | None = None) -> int:
        """Dismiss a specific guide by id or all active guides."""
        removed = 0
        any_left = False
        with self._lock:
            if guide_id:
                it = self._items.get(str(guide_id))
                if it is not None and it.pending_close_at == 0.0:
                    it.pending_close_at = 1.0
                    removed = 1
            else:
                for it in self._items.values():
                    if it.pending_close_at == 0.0:
                        it.pending_close_at = 1.0
                        removed += 1
            any_left = any(it.pending_close_at == 0.0 for it in self._items.values())
        if not any_left:
            self._ensure_esc_hook(False)
        self._signal_sync()
        return removed

    def list_active(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "id": it.gid,
                    "rect": list(it.target_rect),
                    "shape": it.shape,
                    "title_badge": it.title_badge,
                    "text": it.text,
                    "accent": it.accent,
                    "side": it.side,
                    "anchor_hwnd": it.anchor_hwnd,
                    "age_sec": round(time.monotonic() - it.created_at, 1),
                }
                for it in self._items.values()
                if it.pending_close_at == 0.0
            ]

    def count(self) -> int:
        with self._lock:
            return sum(1 for it in self._items.values() if it.pending_close_at == 0.0)

    def shutdown(self) -> None:
        self._stopped.set()
        self.clear()
        tid = self._ui_tid
        if tid:
            try:
                user32.PostThreadMessageW(int(tid), WM_APP_QUIT, 0, 0)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Win32 UI thread internals
    # ------------------------------------------------------------------
    def _build_item_graphics(self, it: _GuideItemState, *, side_override: str | None = None, cursor_pt: tuple[int, int] | None = None, exclude_sides: set[str] | None = None, avoid_rects: list[tuple[int, int, int, int]] | None = None) -> None:
        if not it.ring_frames:
            frames, rrect = render_ring_frames(
                it.target_rect,
                shape=it.shape,
                accent=it.accent,
                dpi_scale=it.dpi_scale,
                step_num=it.step_num,
                n_phases=6,
            )
            it.ring_frames = frames
            it.ring_win_rect = rrect

        multi = self.count() > 1
        it.metrics = measure_bubble_card(it.title_badge, it.text, dpi_scale=it.dpi_scale, multi_hint=multi, language=it.language)
        gap = int(round(8 * it.dpi_scale))
        avoid_rects = list(avoid_rects or ()) + _nearby_edit_fields(it.anchor_hwnd, it.target_rect)
        side, card_rect, anchor_pt = compute_bubble_placement(
            it.target_rect,
            int(it.metrics["card_w"]),
            int(it.metrics["card_h"]),
            int(it.metrics["tail_h"]),
            gap,
            it.monitor_rect,
            preferred_side=side_override or it.preferred_side,
            avoid_rects=avoid_rects,
            cursor_pt=cursor_pt,
            exclude_sides=exclude_sides,
        )
        rendered = render_bubble_pair(
            it.metrics,
            side=side,
            card_rect=card_rect,
            anchor_pt=anchor_pt,
            accent=it.accent,
        )
        it.side = side
        it.card_rect = card_rect
        it.bubble_win_rect = rendered["win_rect"]
        it.card_local_rect = rendered["card_local_rect"]
        it.close_local_rect = rendered["close_local_rect"]
        it.bgra_normal = rendered["bgra_normal"]
        it.bgra_hover = rendered["bgra_hover"]

    def _destroy_item_windows(self, it: _GuideItemState) -> None:
        if it.bubble_hwnd:
            self._bubble_hwnd_map.pop(it.bubble_hwnd, None)
            try:
                win32gui.DestroyWindow(it.bubble_hwnd)
            except Exception:
                pass
            it.bubble_hwnd = 0
        if it.ring_hwnd:
            try:
                win32gui.DestroyWindow(it.ring_hwnd)
            except Exception:
                pass
            it.ring_hwnd = 0

    def _ui_loop(self) -> None:
        self._ui_tid = int(kernel32.GetCurrentThreadId())
        hinst = win32api.GetModuleHandle(None)
        cls_tag = secrets.token_hex(4)
        ring_cls = f"FastDesktopGuideRing_{cls_tag}"
        bub_cls = f"FastDesktopGuideBubble_{cls_tag}"
        registered_classes: list[str] = []
        h_hand = win32gui.LoadCursor(0, win32con.IDC_HAND)
        h_arrow = win32gui.LoadCursor(0, win32con.IDC_ARROW)

        def _ring_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_NCHITTEST:
                return HTTRANSPARENT
            if msg in (WM_ACTIVATE, WM_NCACTIVATE, WM_SETFOCUS):
                return 0
            return int(win32gui.DefWindowProc(hwnd, msg, wparam, lparam))

        def _bubble_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg in (WM_ACTIVATE, WM_NCACTIVATE, WM_SETFOCUS):
                return 0
            gid = self._bubble_hwnd_map.get(int(hwnd))
            if msg == WM_NCHITTEST:
                if not gid:
                    return HTTRANSPARENT
                with self._lock:
                    it = self._items.get(gid)
                    if it is None or it.pending_close_at != 0.0 or it.ghost:
                        return HTTRANSPARENT
                    wx, wy = it.cur_bubble_pos if it.cur_bubble_pos is not None else it.bubble_win_rect[:2]
                    cl = it.card_local_rect
                    xl = it.close_local_rect
                sx = ctypes.c_short(lparam & 0xFFFF).value
                sy = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                lx, ly = sx - wx, sy - wy
                if _point_in_rect((lx, ly), xl, margin=6) or _point_in_rect((lx, ly), cl, margin=0):
                    return HTCLIENT
                return HTTRANSPARENT
            if msg == WM_SETCURSOR:
                if gid:
                    try:
                        pt = win32api.GetCursorPos()
                        with self._lock:
                            it = self._items.get(gid)
                            if it is not None:
                                wx, wy = it.cur_bubble_pos if it.cur_bubble_pos is not None else it.bubble_win_rect[:2]
                                on_x = _point_in_rect((pt[0] - wx, pt[1] - wy), it.close_local_rect, margin=6)
                            else:
                                on_x = False
                        win32api.SetCursor(h_hand if on_x else h_arrow)
                        return 1
                    except Exception:
                        pass
            if msg in (WM_LBUTTONDOWN, WM_LBUTTONUP):
                if gid:
                    try:
                        lx = ctypes.c_short(lparam & 0xFFFF).value
                        ly = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                        with self._lock:
                            it = self._items.get(gid)
                            on_x = bool(it is not None and _point_in_rect((lx, ly), it.close_local_rect, margin=7))
                        if on_x and msg == WM_LBUTTONUP:
                            self.clear(gid)
                        return 0
                    except Exception:
                        pass
            if msg == WM_RBUTTONUP and gid:
                self.clear(gid)
                return 0
            return int(win32gui.DefWindowProc(hwnd, msg, wparam, lparam))

        for cname, proc in ((ring_cls, _ring_wndproc), (bub_cls, _bubble_wndproc)):
            wc = win32gui.WNDCLASS()
            wc.hInstance = hinst
            wc.lpszClassName = cname
            wc.lpfnWndProc = proc
            try:
                win32gui.RegisterClass(wc)
                registered_classes.append(cname)
            except Exception:
                pass

        timer_id = user32.SetTimer(0, 0, 33, None)  # 30 FPS smooth animation & mouse dodge
        self._ui_ready.set()

        def _tick() -> None:
            now = time.monotonic()
            try:
                cur_pt = win32api.GetCursorPos()
            except Exception:
                cur_pt = (-99999, -99999)
            lbtn_down = bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)

            to_destroy: list[_GuideItemState] = []
            with self._lock:
                to_destroy, self._retired = self._retired, []
                # 1) Prune expired / marked-for-close items
                dead_ids = [
                    gid for gid, it in self._items.items()
                    if (it.pending_close_at > 0.0 and now >= it.pending_close_at)
                    or (it.timeout_sec > 0.0 and (now - it.created_at) >= it.timeout_sec)
                ]
                for gid in dead_ids:
                    to_destroy.append(self._items.pop(gid))
                active_list = list(self._items.values())

            for dead in to_destroy:
                self._destroy_item_windows(dead)
            if to_destroy and not active_list:
                self._ensure_esc_hook(False)
            if not active_list:
                return

            avoid_all = [it.target_rect for it in active_list]
            placed_cards: list[tuple[int, int, int, int]] = [
                it.card_rect for it in active_list if it.ring_hwnd and it.card_rect != (0, 0, 0, 0)
            ]

            for it in active_list:
                other_avoid = [r for r in avoid_all if r != it.target_rect] + [
                    cr for cr in placed_cards if cr != it.card_rect
                ]
                # 2) Track anchored window (auto-close if gone, hide if minimized, follow if moved)
                if it.anchor_hwnd:
                    if not win32gui.IsWindow(it.anchor_hwnd):
                        self.clear(it.gid)
                        continue
                    try:
                        cur_wrect = tuple(int(v) for v in win32gui.GetWindowRect(it.anchor_hwnd))
                        if not win32gui.IsIconic(it.anchor_hwnd) and it.anchor_win_rect is not None and cur_wrect[:2] != it.anchor_win_rect[:2]:
                            dx = cur_wrect[0] - it.anchor_win_rect[0]
                            dy = cur_wrect[1] - it.anchor_win_rect[1]
                            it.anchor_win_rect = cur_wrect
                            tl, tt, tr, tb = it.target_rect
                            it.target_rect = (tl + dx, tt + dy, tr + dx, tb + dy)
                            it.ring_frames = []
                            it.pulled_home_rect = None
                            it.monitor_rect, it.dpi_scale = self._monitor_info_fn(it.target_rect)
                            it.anim_from = None
                            it.anim_to = None
                            self._build_item_graphics(it, side_override=it.side, avoid_rects=other_avoid)
                    except Exception:
                        pass

                    l, t, r, b = it.target_rect
                    center = ((l + r) // 2, (t + b) // 2)
                    visible = win32gui.IsWindowVisible(it.anchor_hwnd) and not win32gui.IsIconic(it.anchor_hwnd)
                    if visible:
                        hit = win32gui.WindowFromPoint(center)
                        root = win32gui.GetAncestor(hit, 2) if hit else 0
                        visible = bool(root) and root in (
                            win32gui.GetAncestor(it.anchor_hwnd, 2), it.bubble_hwnd, it.ring_hwnd,
                        )
                    if not visible:
                        if not it.hidden_by_window:
                            for h in (it.ring_hwnd, it.bubble_hwnd):
                                if h:
                                    win32gui.ShowWindow(h, win32con.SW_HIDE)
                            it.hidden_by_window = True
                        continue
                    if it.hidden_by_window:
                        it.hidden_by_window = False
                        it.shown = False

                # 3) Create windows & initial render if newly added
                if not it.ring_hwnd or not it.bubble_hwnd:
                    try:
                        self._build_item_graphics(it, cursor_pt=cur_pt, avoid_rects=other_avoid)
                        placed_cards.append(it.card_rect)
                        rx, ry, rw, rh = it.ring_win_rect
                        bx, by, bw, bh = it.bubble_win_rect
                        it.cur_bubble_pos = (bx, by)
                        if not it.ring_hwnd:
                            it.ring_hwnd = win32gui.CreateWindowEx(RING_EX_STYLE, ring_cls, "", POPUP_STYLE, rx, ry, rw, rh, 0, 0, hinst, None)
                        # Start bubble with WS_EX_TRANSPARENT so body NEVER blocks clicks to other apps; only close 'x' toggles it off
                        if not it.bubble_hwnd:
                            it.bubble_hwnd = win32gui.CreateWindowEx(BUBBLE_EX_STYLE | win32con.WS_EX_TRANSPARENT, bub_cls, "", POPUP_STYLE, bx, by, bw, bh, 0, 0, hinst, None)
                        it.is_click_through = True
                        self._bubble_hwnd_map[int(it.bubble_hwnd)] = it.gid
                    except Exception:
                        self._destroy_item_windows(it)
                        it.pending_close_at = 1.0
                        raise

                # 4) Optional auto-dismiss when user clicks inside the highlighted target
                if it.dismiss_on_click:
                    if lbtn_down and not it.lbtn_was_down and _point_in_rect(cur_pt, it.target_rect, margin=4):
                        it.pending_close_at = now + 0.18
                    it.lbtn_was_down = lbtn_down

                # 5) Mouse hover on close 'x' vs smooth pull-away dodge on bubble body
                wx, wy, bw, bh = it.bubble_win_rect
                draw_bx, draw_by = wx, wy
                if it.anim_from is not None and it.anim_to is not None:
                    frac = min(1.0, (now - it.anim_start) / max(0.05, it.anim_dur))
                    ease = 1.0 - (1.0 - frac) ** 3  # cubic ease-out
                    draw_bx = int(round(it.anim_from[0] + (it.anim_to[0] - it.anim_from[0]) * ease))
                    draw_by = int(round(it.anim_from[1] + (it.anim_to[1] - it.anim_from[1]) * ease))
                    if frac >= 1.0:
                        it.anim_from = None
                        it.anim_to = None

                lx = cur_pt[0] - draw_bx
                ly = cur_pt[1] - draw_by
                on_close = (not it.ghost) and _point_in_rect((lx, ly), it.close_local_rect, margin=8)
                on_card = _point_in_rect((lx, ly), it.card_local_rect, margin=2)

                # Real Win32 WS_EX_TRANSPARENT toggle: click-through ALWAYS except when hovering the 'x' button!
                want_ct = not on_close
                if want_ct != it.is_click_through and it.bubble_hwnd:
                    try:
                        ex_style = BUBBLE_EX_STYLE | (win32con.WS_EX_TRANSPARENT if want_ct else 0)
                        win32gui.SetWindowLong(int(it.bubble_hwnd), win32con.GWL_EXSTYLE, ex_style)
                        win32gui.SetWindowPos(
                            int(it.bubble_hwnd), 0, 0, 0, 0, 0,
                            win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE | win32con.SWP_FRAMECHANGED,
                        )
                        it.is_click_through = want_ct
                    except Exception:
                        pass

                it.close_hover = on_close
                if on_close:
                    it.hover_body_since = 0.0
                elif on_card:
                    if not it.ghost:
                        if it.hover_body_since == 0.0:
                            it.hover_body_since = now
                        clx = (it.close_local_rect[0] + it.close_local_rect[2]) // 2
                        cly = (it.close_local_rect[1] + it.close_local_rect[3]) // 2
                        dist_close = math.hypot(lx - clx, ly - cly)
                        dodge_delay = 0.34 if dist_close < (58.0 * it.dpi_scale) else 0.09
                        if (now - it.hover_body_since) >= dodge_delay and (now - it.last_dodge_at) >= 0.25:
                            old_bx, old_by = draw_bx, draw_by
                            old_side = it.side
                            old_card_rect = it.card_rect
                            alt_order = [_opposite_side(old_side)] + [s for s in ("top", "bottom", "right", "left") if s not in (old_side, _opposite_side(old_side))]
                            chosen: tuple[str, tuple[int, int, int, int], tuple[int, int]] | None = None
                            gap = int(round(8 * it.dpi_scale))
                            for cand in alt_order:
                                s_c, cr_c, anc_c = compute_bubble_placement(
                                    it.target_rect,
                                    int(it.metrics["card_w"]),
                                    int(it.metrics["card_h"]),
                                    int(it.metrics["tail_h"]),
                                    gap,
                                    it.monitor_rect,
                                    preferred_side=cand,
                                    avoid_rects=other_avoid,
                                    cursor_pt=cur_pt,
                                    exclude_sides={old_side},
                                )
                                if not _point_in_rect(cur_pt, cr_c, margin=24):
                                    chosen = (s_c, cr_c, anc_c)
                                    break
                            # Corner fallback: pull bubble away from cursor with stretched pointer!
                            if chosen is None:
                                chosen = compute_pushed_placement(
                                    it.target_rect,
                                    int(it.metrics["card_w"]),
                                    int(it.metrics["card_h"]),
                                    it.monitor_rect,
                                    cur_pt,
                                    avoid_rects=other_avoid,
                                )
                                if chosen is not None and it.pulled_home_rect is None:
                                    it.pulled_home_rect = old_card_rect
                            if chosen is not None:
                                s_c, cr_c, anc_c = chosen
                                rendered = render_bubble_pair(it.metrics, side=s_c, card_rect=cr_c, anchor_pt=anc_c, accent=it.accent)
                                it.side = s_c
                                it.card_rect = cr_c
                                it.bubble_win_rect = rendered["win_rect"]
                                it.card_local_rect = rendered["card_local_rect"]
                                it.close_local_rect = rendered["close_local_rect"]
                                it.bgra_normal = rendered["bgra_normal"]
                                it.bgra_hover = rendered["bgra_hover"]
                                it.anim_from = (old_bx, old_by)
                                it.anim_to = (it.bubble_win_rect[0], it.bubble_win_rect[1])
                                it.anim_start = now
                                it.last_dodge_at = now
                                it.hover_body_since = 0.0
                                draw_bx, draw_by = old_bx, old_by
                                bw, bh = it.bubble_win_rect[2], it.bubble_win_rect[3]
                            else:
                                # Truly no space anywhere: ghost translucent + already WS_EX_TRANSPARENT
                                it.ghost = True
                                it.hover_body_since = 0.0
                else:
                    it.hover_body_since = 0.0
                    if it.ghost and not _point_in_rect((lx, ly), it.card_local_rect, margin=26):
                        it.ghost = False
                    # If bubble was pulled away from cursor and cursor moved away from old home, smoothly return home
                    if it.pulled_home_rect is not None and (now - it.last_dodge_at) >= 0.7 and not _point_in_rect(cur_pt, it.pulled_home_rect, margin=36):
                        old_bx, old_by = draw_bx, draw_by
                        it.pulled_home_rect = None
                        self._build_item_graphics(it, cursor_pt=cur_pt, avoid_rects=other_avoid)
                        it.anim_from = (old_bx, old_by)
                        it.anim_to = (it.bubble_win_rect[0], it.bubble_win_rect[1])
                        it.anim_start = now
                        it.last_dodge_at = now
                        draw_bx, draw_by = old_bx, old_by
                        bw, bh = it.bubble_win_rect[2], it.bubble_win_rect[3]

                # 6) Render ring pulse frame + bubble frame with smooth fade-in
                fade_in = min(1.0, (now - it.created_at) / 0.16)
                ring_sca = int(round(255 * fade_in))
                bub_sca = int(round((58 if it.ghost else 255) * fade_in))

                # Smooth ping-pong index across pre-rendered pulse frames (~2.2s cycle)
                n_fr = len(it.ring_frames)
                if n_fr > 1:
                    phase_f = (math.sin((now - it.created_at) * (2.0 * math.pi / 2.2) - math.pi / 2.0) + 1.0) * 0.5
                    fi = min(n_fr - 1, max(0, int(round(phase_f * (n_fr - 1)))))
                else:
                    fi = 0

                it.cur_bubble_pos = (draw_bx, draw_by)
                rx, ry, rw, rh = it.ring_win_rect
                _blit_bgra(it.ring_hwnd, rx, ry, rw, rh, it.ring_frames[fi], ring_sca)
                _blit_bgra(
                    it.bubble_hwnd,
                    draw_bx,
                    draw_by,
                    bw,
                    bh,
                    it.bgra_hover if it.close_hover else it.bgra_normal,
                    bub_sca,
                )

                if not it.shown:
                    win32gui.SetWindowPos(it.ring_hwnd, win32con.HWND_TOPMOST, rx, ry, rw, rh, SWP_NOACTIVATE_FLAGS)
                    win32gui.ShowWindow(it.ring_hwnd, win32con.SW_SHOWNOACTIVATE)
                    win32gui.SetWindowPos(it.bubble_hwnd, win32con.HWND_TOPMOST, draw_bx, draw_by, bw, bh, SWP_NOACTIVATE_FLAGS)
                    win32gui.ShowWindow(it.bubble_hwnd, win32con.SW_SHOWNOACTIVATE)
                    if it.exclude_from_capture:
                        _set_capture_affinity(it.ring_hwnd, True)
                        _set_capture_affinity(it.bubble_hwnd, True)
                    it.shown = True

        msg = wt.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                if msg.message == WM_APP_QUIT:
                    break
                if msg.message == WM_APP_QUIT + 1:
                    self.clear()
                    continue
                if msg.message in (WM_TIMER, WM_APP_SYNC):
                    try:
                        _tick()
                    except Exception as exc:
                        self.last_error = f"{type(exc).__name__}: {exc}"
                    continue
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if timer_id:
                user32.KillTimer(0, timer_id)
            with self._lock:
                rem = self._retired + list(self._items.values())
                self._retired.clear()
                self._items.clear()
            for it in rem:
                self._destroy_item_windows(it)
            for cname in registered_classes:
                try:
                    win32gui.UnregisterClass(cname, hinst)
                except Exception:
                    pass
            self._ensure_esc_hook(False)

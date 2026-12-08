"""Native Windows UI Automation + Set-of-Mark + 3D/Canvas Grid Fallback Engine for FastDesktop v6.3.

Design principles:
1. Dedicated MTA COM worker thread (`COINIT_MULTITHREADED`) — never touches STA/UI threads,
   never leaks raw COM pointers or COM exception tracebacks across thread boundaries, and bounds
   IPC stalls via `IUIAutomation2.ConnectionTimeout` / `TransactionTimeout`.
2. Batched `IUIAutomationCacheRequest` (`TreeScope_Element | TreeScope_Children`, `ControlViewCondition`)
   with strict root-level child caps, queue cap, visited cap, wall-clock budget, and cancel_event support.
3. Fail-closed password protection: `UIA_ValueValuePropertyId` is NEVER bulk-cached and NEVER read for
   password or unknown-IsPassword controls; password rects are redacted on SoM screenshots.
4. Tracker-guarded at inspect start, inspect end, and before every action; HWND + PID + RuntimeId
   staleness checks; `CompareElements(GetFocusedElement(), target)` focus verification before `type_ui`
   `Ctrl+A`/SendInput; no fallback click after a pattern call has already been dispatched.
5. Set-of-Mark (SoM) crisp post-resize overlay with collision-avoidance badge placement +
   automatic fallback coordinate grid (A1..H6) for GPU/Slate/OpenGL/DirectX apps (UE5, Blender, etc.).
"""
from __future__ import annotations

import collections
import concurrent.futures
import ctypes
import dataclasses
import queue
import secrets
import sys
import threading
import time
from typing import Any, Callable

import win32gui
import win32process
from PIL import Image, ImageDraw, ImageFont

# ControlTypeId -> canonical short name (Windows UIAutomationClient constants)
CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}

INTERACTIVE_CONTROL_TYPES: frozenset[int] = frozenset({
    50000,  # Button
    50002,  # CheckBox
    50003,  # ComboBox
    50004,  # Edit
    50005,  # Hyperlink
    50007,  # ListItem
    50011,  # MenuItem
    50013,  # RadioButton
    50015,  # Slider
    50016,  # Spinner
    50019,  # TabItem
    50024,  # TreeItem
    50029,  # DataItem
    50030,  # Document
    50031,  # SplitButton
    50035,  # HeaderItem
})

TEXT_INPUT_CONTROL_TYPES: frozenset[int] = frozenset({
    50003,  # ComboBox
    50004,  # Edit
    50016,  # Spinner
})

SKIP_SUBTREE_CONTROL_TYPES: frozenset[int] = frozenset({
    50022,  # ToolTip
})

# Wide virtualized containers where bulk TreeScope_Children may materialize thousands of rows
_WIDE_CONTAINER_CONTROL_TYPES: frozenset[int] = frozenset({
    50008,  # List
    50023,  # Tree
    50028,  # DataGrid
    50036,  # Table
})

# Processes that render custom GPU/Slate/OpenGL/DirectX viewports with minimal UIA coverage
GPU_GRID_PROCESSES: frozenset[str] = frozenset({
    "unrealeditor",
    "unrealengine",
    "blender",
    "houdini",
    "houdinifx",
    "maya",
    "3dsmax",
    "zbrush",
    "unity",
    "godot",
    "substance_painter",
    "substance_designer",
    "bannerlord",
    "mountandblade",
    "taleworlds.mountandblade.launcher",
})

# Category colors for Set-of-Mark overlays (RGB)
_COLOR_CLICK = (232, 93, 4)      # vivid orange-red: Button, MenuItem, Hyperlink, SplitButton
_COLOR_INPUT = (0, 119, 182)     # vivid blue: Edit, ComboBox, Document, Slider, Spinner
_COLOR_SELECT = (34, 150, 128)   # emerald: CheckBox, RadioButton, TabItem, ListItem, TreeItem, DataItem
_COLOR_OTHER = (123, 44, 191)    # purple: other interactive controls

_CLICK_TYPES = frozenset({50000, 50005, 50011, 50031, 50035})
_INPUT_TYPES = frozenset({50003, 50004, 50015, 50016, 50030})
_SELECT_TYPES = frozenset({50002, 50007, 50013, 50019, 50024, 50029})

MAX_SNAPSHOTS = 12
SNAPSHOT_TTL_SEC = 180.0
MAX_VISITED_NODES = 2500
MAX_BFS_QUEUE = 1200
MAX_CHILDREN_PER_NODE = 180
MAX_CHILDREN_SCAN = 1200
MAX_PENDING_JOBS = 16
_OFFSCREEN_PRUNABLE_ITEM_TYPES: frozenset[int] = frozenset({
    50007,  # ListItem
    50024,  # TreeItem
    50029,  # DataItem
})


class UiaError(RuntimeError):
    """Structured UI Automation error (safe to pass across threads without COM frames)."""


class UiaBlockedError(UiaError):
    """Security / read-only tracker policy violation."""


class UiaOutcomeUnknownError(UiaError):
    """A side-effecting COM action was already dispatched when failure or timeout occurred."""


class UiaNotFoundError(UiaError):
    """Element definitively not found after a complete (non-truncated) search."""


class _CallGate:
    """Atomic cancellation vs. side-effect dispatch gate shared by caller and MTA worker."""

    def __init__(self, on_side_effect_start: Callable[[], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._state = "pending"  # pending -> cancelled | dispatched -> done
        self._cancel_requested = False
        self._on_se_start = on_side_effect_start

    def is_cancelled(self) -> bool:
        with self._lock:
            return self._state == "cancelled" or self._cancel_requested

    def is_dispatched(self) -> bool:
        with self._lock:
            return self._state in ("dispatched", "done")

    def try_cancel(self) -> bool:
        """Atomically record cancellation; returns True iff no side-effecting COM call has started yet."""
        with self._lock:
            self._cancel_requested = True
            if self._state == "pending":
                self._state = "cancelled"
                return True
            return self._state == "cancelled"

    def enter_side_effect(self, stage: str) -> None:
        """Atomically transition pending -> dispatched, or raise if cancellation was requested."""
        cb: Callable[[], None] | None = None
        with self._lock:
            if self._state == "cancelled":
                raise UiaError(f"UIA operation cancelled before {stage}")
            if self._cancel_requested:
                raise UiaOutcomeUnknownError(f"UIA operation cancelled before {stage} after prior side effect")
            if self._state == "pending":
                self._state = "dispatched"
                cb = self._on_se_start
        if cb is not None:
            cb()

    def mark_done(self) -> None:
        with self._lock:
            if self._state == "dispatched":
                self._state = "done"


def _safe_set_result(fut: concurrent.futures.Future, value: Any) -> None:
    try:
        fut.set_result(value)
    except concurrent.futures.InvalidStateError:
        pass


def _safe_set_exception(fut: concurrent.futures.Future, exc: BaseException) -> None:
    try:
        fut.set_exception(exc)
    except concurrent.futures.InvalidStateError:
        pass


@dataclasses.dataclass
class _StoredElement:
    mark_id: int
    com_el: Any
    element_pid: int
    runtime_id: tuple[int, ...] | None
    control_type_id: int
    control_type: str
    name: str
    automation_id: str
    class_name: str
    rect: tuple[int, int, int, int]
    center: tuple[int, int]
    enabled: bool
    offscreen: bool
    focusable: bool
    focused: bool
    is_password: bool
    value: str | None
    patterns: tuple[str, ...]
    state: dict[str, Any]
    depth: int


@dataclasses.dataclass
class _Snapshot:
    snapshot_id: str
    created_at: float
    hwnd: int
    pid: int
    title: str
    process: str
    window_rect: tuple[int, int, int, int]
    capture_rect: tuple[int, int, int, int]
    mode: str
    elements: dict[int, _StoredElement]
    grid: dict[str, Any] | None
    img_size: tuple[int, int] | None = None
    img_scale: float = 1.0


def _color_for_control_type(ct_id: int) -> tuple[int, int, int]:
    if ct_id in _CLICK_TYPES:
        return _COLOR_CLICK
    if ct_id in _INPUT_TYPES:
        return _COLOR_INPUT
    if ct_id in _SELECT_TYPES:
        return _COLOR_SELECT
    return _COLOR_OTHER


def _clip_rect(
    rect: tuple[int, int, int, int],
    bounds: tuple[int, int, int, int],
) -> tuple[int, int, int, int] | None:
    l = max(rect[0], bounds[0])
    t = max(rect[1], bounds[1])
    r = min(rect[2], bounds[2])
    b = min(rect[3], bounds[3])
    if r <= l or b <= t:
        return None
    return (l, t, r, b)


def _virtual_screen_bounds() -> tuple[int, int, int, int]:
    u32 = ctypes.windll.user32
    vx = int(u32.GetSystemMetrics(76))
    vy = int(u32.GetSystemMetrics(77))
    vw = max(1, int(u32.GetSystemMetrics(78)))
    vh = max(1, int(u32.GetSystemMetrics(79)))
    return (vx, vy, vx + vw, vy + vh)


def _parse_grid_cell(cell: str, cols: int, rows: int) -> tuple[int, int]:
    """Parse cell label like 'A1', 'C4', 'H6' -> (col_idx, row_idx) 0-based."""
    s = (cell or "").strip().upper()
    if len(s) < 2 or not s[0].isalpha() or not s[1:].isdigit():
        raise UiaError(f"Invalid grid_cell={cell!r}; expected e.g. 'A1'..'H6'")
    c = ord(s[0]) - ord("A")
    r = int(s[1:]) - 1
    if not (0 <= c < cols and 0 <= r < rows):
        max_col = chr(ord("A") + cols - 1)
        raise UiaError(f"grid_cell={cell!r} out of range (A1..{max_col}{rows})")
    return c, r


def _load_som_fonts() -> tuple[Any, Any]:
    try:
        f_badge = ImageFont.truetype("C:/Windows/Fonts/consolab.ttf", 12)
        f_grid = ImageFont.truetype("C:/Windows/Fonts/consolab.ttf", 13)
        return f_badge, f_grid
    except Exception:
        try:
            f_badge = ImageFont.truetype("C:/Windows/Fonts/segoeuib.ttf", 12)
            return f_badge, f_badge
        except Exception:
            df = ImageFont.load_default()
            return df, df


def redact_password_rects(
    img: Image.Image,
    capture_rect: tuple[int, int, int, int],
    password_rects: list[tuple[int, int, int, int]] | None,
) -> Image.Image:
    """Mask password rects directly on the full-resolution image BEFORE any downscaling/resizing."""
    if not password_rects:
        return img
    out = img.copy() if img.mode == "RGB" else img.convert("RGB")
    draw = ImageDraw.Draw(out)
    iw, ih = out.size
    cap_l, cap_t, cap_r, cap_b = capture_rect
    cw = max(1, cap_r - cap_l)
    ch = max(1, cap_b - cap_t)
    sx = iw / float(cw)
    sy = ih / float(ch)
    f_badge, _ = _load_som_fonts()
    for pr in password_rects:
        clipped = _clip_rect(pr, capture_rect)
        if clipped is None:
            continue
        x1 = max(0, min(iw - 1, int(round((clipped[0] - cap_l) * sx))))
        y1 = max(0, min(ih - 1, int(round((clipped[1] - cap_t) * sy))))
        x2 = max(x1 + 1, min(iw - 1, int(round((clipped[2] - cap_l) * sx))))
        y2 = max(y1 + 1, min(ih - 1, int(round((clipped[3] - cap_t) * sy))))
        draw.rectangle([x1, y1, x2, y2], fill=(24, 28, 36), outline=(120, 130, 150), width=1)
        if x2 - x1 >= 26 and y2 - y1 >= 14:
            draw.text((x1 + 4, y1 + max(1, (y2 - y1 - 12) // 2)), "***", fill=(200, 210, 225), font=f_badge)
    return out


def render_som_and_grid_overlay(
    img: Image.Image,
    capture_rect: tuple[int, int, int, int],
    elements: list[dict[str, Any]],
    draw_som: bool = True,
    grid: dict[str, Any] | None = None,
    password_rects: list[tuple[int, int, int, int]] | None = None,
) -> Image.Image:
    """Redact password rects, then draw crisp Set-of-Mark boxes/badges and/or fallback grid."""
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    iw, ih = base.size
    cap_l, cap_t, cap_r, cap_b = capture_rect
    cw = max(1, cap_r - cap_l)
    ch = max(1, cap_b - cap_t)
    sx = iw / float(cw)
    sy = ih / float(ch)
    f_badge, f_grid = _load_som_fonts()

    # 0. Redact password fields directly onto base BEFORE any overlay so secrets never appear in JPEG
    if password_rects:
        base_draw = ImageDraw.Draw(base)
        for pr in password_rects:
            clipped = _clip_rect(pr, capture_rect)
            if clipped is None:
                continue
            x1 = max(0, min(iw - 1, int(round((clipped[0] - cap_l) * sx))))
            y1 = max(0, min(ih - 1, int(round((clipped[1] - cap_t) * sy))))
            x2 = max(x1 + 1, min(iw - 1, int(round((clipped[2] - cap_l) * sx))))
            y2 = max(y1 + 1, min(ih - 1, int(round((clipped[3] - cap_t) * sy))))
            base_draw.rectangle([x1, y1, x2, y2], fill=(24, 28, 36, 255), outline=(120, 130, 150, 255), width=1)
            if x2 - x1 >= 26 and y2 - y1 >= 14:
                base_draw.text((x1 + 4, y1 + max(1, (y2 - y1 - 12) // 2)), "***", fill=(200, 210, 225, 255), font=f_badge)

    # 1. Fallback coordinate grid (drawn underneath SoM badges)
    if grid:
        cols = int(grid["cols"])
        rows = int(grid["rows"])
        cell_w = iw / float(cols)
        cell_h = ih / float(rows)

        for c in range(1, cols):
            x = int(round(c * cell_w))
            draw.line([(x, 0), (x, ih - 1)], fill=(0, 230, 255, 115), width=1)
        for r in range(1, rows):
            y = int(round(r * cell_h))
            draw.line([(0, y), (iw - 1, y)], fill=(0, 230, 255, 115), width=1)

        draw.rectangle([0, 0, iw - 1, ih - 1], outline=(0, 230, 255, 175), width=2)

        for r in range(rows):
            for c in range(cols):
                label = f"{chr(ord('A') + c)}{r + 1}"
                tx = int(round(c * cell_w)) + 4
                ty = int(round(r * cell_h)) + 3
                bbox = draw.textbbox((0, 0), label, font=f_grid)
                tw = bbox[2] - bbox[0]
                th = bbox[3] - bbox[1]
                pw, ph = tw + 8, th + 4
                if tx + pw < iw and ty + ph < ih:
                    draw.rounded_rectangle(
                        [tx, ty, tx + pw, ty + ph],
                        radius=3,
                        fill=(10, 18, 28, 175),
                        outline=(0, 230, 255, 190),
                        width=1,
                    )
                    draw.text((tx + 4, ty + 1), label, fill=(210, 252, 255, 245), font=f_grid)

    # 2. Set-of-Mark boxes & collision-free numbered pills
    if draw_som and elements:
        placed_badges: list[tuple[int, int, int, int]] = []

        def _overlaps(box: tuple[int, int, int, int]) -> bool:
            bx1, by1, bx2, by2 = box
            for ox1, oy1, ox2, oy2 in placed_badges:
                if bx1 < ox2 + 2 and bx2 + 2 > ox1 and by1 < oy2 + 2 and by2 + 2 > oy1:
                    return True
            return False

        for el in elements:
            er = el.get("rect")
            if not er or len(er) != 4:
                continue
            clipped = _clip_rect((er[0], er[1], er[2], er[3]), capture_rect)
            if clipped is None:
                continue
            x1 = max(0, min(iw - 1, int(round((clipped[0] - cap_l) * sx))))
            y1 = max(0, min(ih - 1, int(round((clipped[1] - cap_t) * sy))))
            x2 = max(x1 + 1, min(iw - 1, int(round((clipped[2] - cap_l) * sx))))
            y2 = max(y1 + 1, min(ih - 1, int(round((clipped[3] - cap_t) * sy))))

            ct_id = int(el.get("_ct_id", 50025))
            rgb = _color_for_control_type(ct_id)
            draw.rectangle([x1, y1, x2, y2], outline=(rgb[0], rgb[1], rgb[2], 215), width=2)

            label = str(el["id"])
            tb = draw.textbbox((0, 0), label, font=f_badge)
            tw = tb[2] - tb[0]
            th = tb[3] - tb[1]
            pw = max(18, tw + 8)
            ph = max(15, th + 4)

            candidates = [
                (x1, max(0, y1 - ph + 2)),
                (x1, y1),
                (min(iw - pw, x2 - pw), max(0, y1 - ph + 2)),
                (x1, min(ih - ph, y2 - ph)),
                (min(iw - pw, x1 + pw + 3), y1),
                (x1, min(ih - ph, y1 + ph + 2)),
            ]
            chosen: tuple[int, int, int, int] | None = None
            for cx, cy in candidates:
                cx = max(0, min(iw - pw, cx))
                cy = max(0, min(ih - ph, cy))
                cand = (cx, cy, cx + pw, cy + ph)
                if not _overlaps(cand):
                    chosen = cand
                    break
            if chosen is None:
                cx = max(0, min(iw - pw, x1))
                cy = max(0, min(ih - ph, y1))
                chosen = (cx, cy, cx + pw, cy + ph)
            placed_badges.append(chosen)

            bx1, by1, bx2, by2 = chosen
            draw.rounded_rectangle(
                [bx1, by1, bx2, by2],
                radius=3,
                fill=(rgb[0], rgb[1], rgb[2], 242),
                outline=(15, 18, 24, 245),
                width=1,
            )
            tx = bx1 + (pw - tw) // 2
            ty = by1 + max(0, (ph - th) // 2 - 1)
            draw.text((tx, ty), label, fill=(255, 255, 255, 255), font=f_badge)

    return Image.alpha_composite(base, overlay).convert("RGB")


def _build_compact_line(el: dict[str, Any]) -> str:
    parts = [f"[{el['id']}]", el["type"]]
    if el.get("name"):
        parts.append(f'"{el["name"]}"')
    if el.get("automation_id"):
        parts.append(f"aid={el['automation_id']}")
    if el.get("value") is not None:
        val_s = str(el["value"])
        if len(val_s) > 40:
            val_s = val_s[:39] + "…"
        parts.append(f'val="{val_s}"')
    st = el.get("state")
    if st:
        st_bits = [f"{k}={v}" for k, v in st.items()]
        parts.append("{" + ",".join(st_bits) + "}")
    c = el["center"]
    parts.append(f"({c[0]},{c[1]})")
    if el.get("patterns"):
        parts.append("[" + ",".join(el["patterns"]) + "]")
    if el.get("enabled") is False:
        parts.append("(disabled)")
    return " ".join(parts)


# ==============================================================================
# Dedicated MTA UIA Worker
# ==============================================================================
class UiaEngine:
    """Thread-safe Windows UI Automation engine owning a dedicated MTA COM thread."""

    def __init__(self, forbidden_check: Callable[[str], bool], wait_ready: bool = False) -> None:
        self._is_forbidden = forbidden_check
        self._req_q: queue.Queue[
            tuple[Callable[[_CallGate], Any], concurrent.futures.Future, _CallGate] | None
        ] = queue.Queue(maxsize=MAX_PENDING_JOBS)
        self._ready = threading.Event()
        self._stop_ev = threading.Event()
        self._init_error: str | None = None
        self._snapshots: collections.OrderedDict[str, _Snapshot] = collections.OrderedDict()
        self._snapshot_count: int = 0
        self._uia_mod: Any = None
        self._auto: Any = None
        self._cr_node_children: Any = None
        self._cr_node_only: Any = None
        self._cr_pw_only: Any = None
        self._pw_true_cond: Any = None
        self._walker: Any = None
        self._state_lock = threading.Lock()
        self._busy_since: float | None = None
        self._inflight_se_active: bool = False
        self._com_init_count: int = 0
        self._thread = threading.Thread(target=self._worker_loop, name="FastDesktopUiaMTA", daemon=True)
        self._thread.start()
        if wait_ready:
            self._ready.wait(timeout=5.0)

    def _init_com(self) -> None:
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        ole32.CoInitializeEx.restype = ctypes.c_long
        hr = int(ole32.CoInitializeEx(None, 0))  # COINIT_MULTITHREADED = 0
        if hr not in (0, 1):  # S_OK or S_FALSE
            raise UiaError(f"CoInitializeEx(COINIT_MULTITHREADED) failed: HRESULT=0x{hr & 0xFFFFFFFF:08x}")
        self._com_init_count = 1

        was_loaded = "comtypes" in sys.modules
        sys.coinit_flags = 0
        import comtypes
        import comtypes.client
        # comtypes calls CoInitializeEx() once on first import on this thread (returning S_FALSE)
        if not was_loaded:
            self._com_init_count += 1

        comtypes.client.GetModule("UIAutomationCore.dll")
        import comtypes.gen.UIAutomationClient as uia

        auto = comtypes.client.CreateObject(uia.CUIAutomation8, interface=uia.IUIAutomation)
        try:
            auto2 = auto.QueryInterface(uia.IUIAutomation2)
            auto2.ConnectionTimeout = 1000
            auto2.TransactionTimeout = 3500
            auto2.AutoSetFocus = 0
        except Exception:
            pass

        # NOTE: UIA_ValueValuePropertyId is intentionally EXCLUDED from bulk cache
        # so password values never cross COM before fail-closed IsPassword verification.
        props = [
            uia.UIA_NamePropertyId,
            uia.UIA_ControlTypePropertyId,
            uia.UIA_AutomationIdPropertyId,
            uia.UIA_ClassNamePropertyId,
            uia.UIA_BoundingRectanglePropertyId,
            uia.UIA_IsEnabledPropertyId,
            uia.UIA_IsOffscreenPropertyId,
            uia.UIA_IsKeyboardFocusablePropertyId,
            uia.UIA_HasKeyboardFocusPropertyId,
            uia.UIA_IsPasswordPropertyId,
            uia.UIA_ToggleToggleStatePropertyId,
            uia.UIA_SelectionItemIsSelectedPropertyId,
            uia.UIA_ExpandCollapseExpandCollapseStatePropertyId,
            uia.UIA_IsInvokePatternAvailablePropertyId,
            uia.UIA_IsValuePatternAvailablePropertyId,
            uia.UIA_IsTogglePatternAvailablePropertyId,
            uia.UIA_IsSelectionItemPatternAvailablePropertyId,
            uia.UIA_IsExpandCollapsePatternAvailablePropertyId,
            uia.UIA_IsScrollItemPatternAvailablePropertyId,
            uia.UIA_ProcessIdPropertyId,
            uia.UIA_RuntimeIdPropertyId,
        ]
        legacy_avail = getattr(uia, "UIA_IsLegacyIAccessiblePatternAvailablePropertyId", None)
        if legacy_avail is not None:
            props.append(legacy_avail)

        def _make_cr(scope: int, prop_list: list[int] | None = None) -> Any:
            cr = auto.CreateCacheRequest()
            for pid in (prop_list if prop_list is not None else props):
                cr.AddProperty(pid)
            cr.TreeScope = scope
            cr.TreeFilter = auto.ControlViewCondition
            cr.AutomationElementMode = uia.AutomationElementMode_Full
            return cr

        self._uia_mod = uia
        self._auto = auto
        self._cr_node_children = _make_cr(uia.TreeScope_Element | uia.TreeScope_Children)
        self._cr_node_only = _make_cr(uia.TreeScope_Element)
        self._cr_pw_only = _make_cr(
            uia.TreeScope_Element,
            [uia.UIA_BoundingRectanglePropertyId, uia.UIA_IsOffscreenPropertyId, uia.UIA_IsPasswordPropertyId],
        )
        self._pw_true_cond = auto.CreatePropertyCondition(uia.UIA_IsPasswordPropertyId, True)
        self._walker = auto.ControlViewWalker

    def shutdown(self, timeout: float = 2.0) -> None:
        """Gracefully stop the MTA worker thread so COM references and CoUninitialize balance cleanly."""
        self._stop_ev.set()
        try:
            self._req_q.put_nowait(None)
        except queue.Full:
            try:
                while True:
                    item = self._req_q.get_nowait()
                    if item is not None:
                        _, fut, gate = item
                        gate.try_cancel()
                        _safe_set_exception(fut, UiaError("UIA engine shutting down"))
            except queue.Empty:
                pass
            try:
                self._req_q.put_nowait(None)
            except queue.Full:
                pass
        if self._thread.is_alive():
            self._thread.join(timeout=max(0.1, float(timeout)))

    def _worker_loop(self) -> None:
        try:
            self._init_com()
        except Exception as exc:
            self._init_error = f"UIA init failed: {type(exc).__name__}: {exc}"
        finally:
            self._ready.set()

        try:
            while not self._stop_ev.is_set():
                item = self._req_q.get()
                if item is None:
                    break
                fn, fut, gate = item
                if not fut.set_running_or_notify_cancel():
                    continue
                if gate.is_cancelled():
                    err = UiaError("UIA operation cancelled before start")
                    err.__traceback__ = None
                    _safe_set_exception(fut, err)
                    continue
                with self._state_lock:
                    self._busy_since = time.monotonic()
                try:
                    res = fn(gate)
                    _safe_set_result(fut, res)
                except UiaBlockedError as exc:
                    clean = UiaBlockedError(str(exc))
                    clean.__traceback__ = None
                    _safe_set_exception(fut, clean)
                except UiaOutcomeUnknownError as exc:
                    clean = UiaOutcomeUnknownError(str(exc))
                    clean.__traceback__ = None
                    _safe_set_exception(fut, clean)
                except UiaError as exc:
                    clean = UiaError(str(exc))
                    clean.__traceback__ = None
                    _safe_set_exception(fut, clean)
                except Exception as exc:
                    # Strip COM traceback/frames so no COM pointers leak across thread boundaries
                    clean = UiaError(f"{type(exc).__name__}: {exc}")
                    clean.__traceback__ = None
                    _safe_set_exception(fut, clean)
                finally:
                    gate.mark_done()
                    with self._state_lock:
                        self._busy_since = None
                        self._inflight_se_active = False
        finally:
            self._snapshots.clear()
            with self._state_lock:
                self._snapshot_count = 0
                self._busy_since = None
                self._inflight_se_active = False
            self._walker = None
            self._pw_true_cond = None
            self._cr_pw_only = None
            self._cr_node_children = None
            self._cr_node_only = None
            self._auto = None
            if self._com_init_count > 0:
                try:
                    ole32 = ctypes.WinDLL("ole32")
                    ole32.CoUninitialize.argtypes = ()
                    ole32.CoUninitialize.restype = None
                    for _ in range(self._com_init_count):
                        ole32.CoUninitialize()
                except Exception:
                    pass
                self._com_init_count = 0

    def has_inflight_side_effect(self) -> bool:
        with self._state_lock:
            return self._inflight_se_active

    def _call(
        self,
        fn: Callable[[_CallGate], Any],
        timeout: float = 8.0,
        abort_event: threading.Event | None = None,
    ) -> Any:
        if not self._ready.wait(timeout=4.0):
            raise UiaError("UIA engine is still initializing")
        if self._init_error:
            raise UiaError(self._init_error)
        if not self._thread.is_alive():
            raise UiaError("UIA worker thread is not running")
        if self.has_inflight_side_effect():
            raise UiaError("UIA worker has an in-flight side-effecting COM call; retry shortly")

        def _mark_se() -> None:
            with self._state_lock:
                self._inflight_se_active = True

        gate = _CallGate(on_side_effect_start=_mark_se)
        fut: concurrent.futures.Future = concurrent.futures.Future()
        try:
            self._req_q.put_nowait((fn, fut, gate))
        except queue.Full:
            raise UiaError("UIA worker queue is full (busy); retry shortly")

        deadline = time.monotonic() + max(0.5, float(timeout))
        while True:
            if abort_event is not None and abort_event.is_set():
                if gate.try_cancel():
                    fut.cancel()
                    raise UiaError("UIA operation aborted by user (Esc)")
                # Side-effect already started atomically before cancel: wait for settle
                try:
                    fut.result(timeout=3.8)
                except Exception:
                    pass
                raise UiaOutcomeUnknownError("Aborted while native UIA action was already in flight (outcome unknown)")
            rem = deadline - time.monotonic()
            if rem <= 0:
                if gate.try_cancel():
                    fut.cancel()
                    raise UiaError(f"UIA operation timed out after {timeout:.1f}s")
                try:
                    return fut.result(timeout=3.8)
                except Exception:
                    raise UiaOutcomeUnknownError(f"UIA action timed out after {timeout:.1f}s while in flight (outcome unknown)")
            try:
                return fut.result(timeout=min(0.05, rem))
            except concurrent.futures.TimeoutError:
                continue

    def health(self) -> dict[str, Any]:
        with self._state_lock:
            busy_since = self._busy_since
            snap_count = self._snapshot_count
            inflight_se = self._inflight_se_active
        busy_sec = round(max(0.0, time.monotonic() - busy_since), 2) if busy_since is not None else 0.0
        alive = self._thread.is_alive()
        ready = self._ready.is_set()
        stuck = busy_sec > 10.0
        return {
            "uia_ready": ready,
            "uia_ok": bool(ready and self._init_error is None and self._auto is not None and alive and not stuck),
            "uia_busy": busy_since is not None,
            "uia_busy_sec": busy_sec,
            "uia_inflight_side_effect": inflight_se,
            "uia_queue": self._req_q.qsize(),
            "uia_error": self._init_error,
            "uia_snapshots": snap_count,
        }

    # ------------------------------------------------------------------
    # Internal helpers (ONLY called inside MTA worker thread)
    # ------------------------------------------------------------------
    def _check_cancel(self, gate: _CallGate, stage: str = "") -> None:
        if gate.is_cancelled():
            raise UiaError(f"UIA operation cancelled{(' before ' + stage) if stage else ''}")

    def _prune_snapshots(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._snapshots.items() if now - v.created_at > SNAPSHOT_TTL_SEC]
        for k in expired:
            self._snapshots.pop(k, None)
        while len(self._snapshots) > MAX_SNAPSHOTS:
            self._snapshots.popitem(last=False)
        with self._state_lock:
            self._snapshot_count = len(self._snapshots)

    def _safe_prop(self, el: Any, prop_id: int) -> Any:
        try:
            val = el.GetCachedPropertyValue(prop_id)
        except Exception:
            return None
        if val is None:
            return None
        try:
            if self._auto.CheckNotSupported(val):
                return None
        except Exception:
            pass
        return val

    def _safe_prop_ex(self, el: Any, prop_id: int) -> Any:
        """Read cached property with ignoreDefaultValue=True so unsupported properties return None, not defaults."""
        try:
            val = el.GetCachedPropertyValueEx(prop_id, 1)
        except Exception:
            return None
        if val is None:
            return None
        try:
            if self._auto.CheckNotSupported(val):
                return None
        except Exception:
            return None
        return val

    def _safe_current_prop(self, el: Any, prop_id: int) -> Any:
        try:
            val = el.GetCurrentPropertyValue(prop_id)
        except Exception:
            return None
        if val is None:
            return None
        try:
            if self._auto.CheckNotSupported(val):
                return None
        except Exception:
            pass
        return val

    def _safe_current_prop_ex(self, el: Any, prop_id: int) -> Any:
        """Read live property with ignoreDefaultValue=True so unsupported properties return None, not defaults."""
        try:
            val = el.GetCurrentPropertyValueEx(prop_id, 1)
        except Exception:
            return None
        if val is None:
            return None
        try:
            if self._auto.CheckNotSupported(val):
                return None
        except Exception:
            return None
        return val

    def _is_password_live(self, el: Any) -> bool:
        """Fail-closed check: returns False ONLY when provider explicitly reports IsPassword=False."""
        val = self._safe_current_prop_ex(el, self._uia_mod.UIA_IsPasswordPropertyId)
        return val is not False

    def _read_cached_rect(self, el: Any) -> tuple[int, int, int, int] | None:
        try:
            r = el.CachedBoundingRectangle
            l, t, ri, b = int(r.left), int(r.top), int(r.right), int(r.bottom)
            if ri <= l or b <= t:
                return None
            if abs(l) > 60000 or abs(t) > 60000 or abs(ri) > 60000 or abs(b) > 60000:
                return None
            return (l, t, ri, b)
        except Exception:
            return None

    def _read_live_rect(self, el: Any) -> tuple[int, int, int, int] | None:
        try:
            r = el.CurrentBoundingRectangle
            l, t, ri, b = int(r.left), int(r.top), int(r.right), int(r.bottom)
            if ri <= l or b <= t:
                return None
            if abs(l) > 60000 or abs(t) > 60000 or abs(ri) > 60000 or abs(b) > 60000:
                return None
            return (l, t, ri, b)
        except Exception:
            return None

    def _extract_cached_node(
        self,
        el: Any,
        depth: int,
        win_rect: tuple[int, int, int, int],
        capture_rect: tuple[int, int, int, int],
        read_value: bool = True,
    ) -> dict[str, Any] | None:
        uia = self._uia_mod
        try:
            ct_id = int(el.CachedControlType)
        except Exception:
            return None

        try:
            full_name = str(el.CachedName or "").strip()
        except Exception:
            full_name = ""

        try:
            full_aid = str(el.CachedAutomationId or "").strip()
        except Exception:
            full_aid = ""

        try:
            cls_name = str(el.CachedClassName or "").strip()
        except Exception:
            cls_name = ""

        try:
            enabled = bool(el.CachedIsEnabled)
        except Exception:
            enabled = True

        try:
            offscreen = bool(el.CachedIsOffscreen)
        except Exception:
            offscreen = False

        try:
            focusable = bool(el.CachedIsKeyboardFocusable)
        except Exception:
            focusable = False

        try:
            focused = bool(el.CachedHasKeyboardFocus)
        except Exception:
            focused = False

        # Fail-closed IsPassword check via ignoreDefaultValue=True:
        # allow reading Value ONLY when provider explicitly reports IsPassword == False!
        try:
            pw_raw = self._safe_prop_ex(el, uia.UIA_IsPasswordPropertyId)
            is_pw_confirmed = (pw_raw is True)
            is_pw_unknown = (pw_raw is None)
            is_pw = (pw_raw is not False)
        except Exception:
            is_pw_confirmed = False
            is_pw_unknown = True
            is_pw = True

        rect = self._read_cached_rect(el)

        patterns: list[str] = []
        if bool(self._safe_prop(el, uia.UIA_IsInvokePatternAvailablePropertyId)):
            patterns.append("invoke")
        if bool(self._safe_prop(el, uia.UIA_IsValuePatternAvailablePropertyId)):
            patterns.append("value")
        if bool(self._safe_prop(el, uia.UIA_IsTogglePatternAvailablePropertyId)):
            patterns.append("toggle")
        if bool(self._safe_prop(el, uia.UIA_IsSelectionItemPatternAvailablePropertyId)):
            patterns.append("select")
        if bool(self._safe_prop(el, uia.UIA_IsExpandCollapsePatternAvailablePropertyId)):
            patterns.append("expand")
        if bool(self._safe_prop(el, uia.UIA_IsScrollItemPatternAvailablePropertyId)):
            patterns.append("scroll")
        legacy_pid = getattr(uia, "UIA_IsLegacyIAccessiblePatternAvailablePropertyId", None)
        if legacy_pid is not None and bool(self._safe_prop(el, legacy_pid)):
            if not patterns:
                patterns.append("legacy")

        # Read Value on-demand ONLY when provider explicitly returned IsPassword == False
        value: str | None = None
        if read_value and "value" in patterns:
            if is_pw_confirmed:
                value = "***"
            elif not is_pw_unknown and not is_pw:
                v = self._safe_current_prop(el, uia.UIA_ValueValuePropertyId)
                if isinstance(v, str) and v != "":
                    value = v[:120] + ("…" if len(v) > 120 else "")

        state: dict[str, Any] = {}
        if focused:
            state["focused"] = True
        if "toggle" in patterns:
            ts = self._safe_prop(el, uia.UIA_ToggleToggleStatePropertyId)
            if isinstance(ts, int):
                state["toggle"] = {0: "off", 1: "on", 2: "indeterminate"}.get(ts, str(ts))
        if "select" in patterns:
            sel = self._safe_prop(el, uia.UIA_SelectionItemIsSelectedPropertyId)
            if isinstance(sel, bool) and sel:
                state["selected"] = True
        if "expand" in patterns:
            ec = self._safe_prop(el, uia.UIA_ExpandCollapseExpandCollapseStatePropertyId)
            if isinstance(ec, int):
                state["expand"] = {0: "collapsed", 1: "expanded", 2: "partial", 3: "leaf"}.get(ec, str(ec))

        try:
            el_pid = int(el.CachedProcessId)
        except Exception:
            el_pid = 0

        rid_raw = self._safe_prop(el, uia.UIA_RuntimeIdPropertyId)
        rid: tuple[int, ...] | None = None
        if isinstance(rid_raw, (tuple, list)):
            try:
                rid = tuple(int(x) for x in rid_raw)
            except Exception:
                rid = None

        clipped = _clip_rect(rect, capture_rect) if rect else None
        if clipped is None and rect:
            clipped = _clip_rect(rect, win_rect)
        center = (
            (clipped[0] + clipped[2]) // 2,
            (clipped[1] + clipped[3]) // 2,
        ) if clipped else (
            ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2) if rect else (0, 0)
        )

        return {
            "com_el": el,
            "element_pid": el_pid,
            "runtime_id": rid,
            "ct_id": ct_id,
            "type": CONTROL_TYPE_NAMES.get(ct_id, f"Control({ct_id})"),
            "full_name": full_name,
            "name": full_name[:119] + "…" if len(full_name) > 120 else full_name,
            "full_aid": full_aid,
            "automation_id": full_aid[:79] + "…" if len(full_aid) > 80 else full_aid,
            "class_name": cls_name,
            "rect": rect,
            "clipped": clipped,
            "center": center,
            "enabled": enabled,
            "offscreen": offscreen,
            "focusable": focusable,
            "focused": focused,
            "is_password": is_pw,
            "is_password_confirmed": is_pw_confirmed,
            "is_password_unknown": is_pw_unknown,
            "value": value,
            "patterns": tuple(patterns),
            "state": state,
            "depth": depth,
        }

    def _is_interactive_node(self, info: dict[str, Any]) -> bool:
        ct = info["ct_id"]
        if ct in INTERACTIVE_CONTROL_TYPES:
            return True
        pats = info["patterns"]
        if any(p in pats for p in ("invoke", "value", "toggle", "select", "expand")):
            return True
        if info["focusable"] and info["full_name"] and ct not in (50032, 50033, 50026, 50037, 50008, 50023, 50036, 50018, 50010, 50021):
            return True
        return False

    def _bfs_collect(
        self,
        hwnd: int,
        win_rect: tuple[int, int, int, int],
        capture_rect: tuple[int, int, int, int],
        max_depth: int,
        max_elements: int,
        interactive_only: bool,
        include_offscreen: bool,
        filter_text: str | None,
        control_types_norm: set[str] | None,
        gate: _CallGate,
        budget_sec: float = 2.8,
        selector_name: str | None = None,
        selector_exact_name: bool = False,
        selector_aid: str | None = None,
        read_values: bool = True,
        scan_all_passwords: bool = False,
    ) -> tuple[list[dict[str, Any]], list[tuple[int, int, int, int]], dict[str, Any]]:
        t0 = time.monotonic()
        deadline = t0 + max(0.4, min(float(budget_sec), 6.0))
        self._check_cancel(gate, "root lookup")

        root = self._auto.ElementFromHandleBuildCache(hwnd, self._cr_node_children)
        if not root:
            return [], [], {
                "visited": 0,
                "matched": 0,
                "truncated": False,
                "truncated_reason": None,
                "password_scan_complete": False,
                "uia_ms": int((time.monotonic() - t0) * 1000),
            }

        ft_low = (filter_text or "").strip().lower()
        sel_name_q = (selector_name or "").strip().lower()
        sel_aid_q = (selector_aid or "").strip().lower()

        collected: list[dict[str, Any]] = []
        password_rects: list[tuple[int, int, int, int]] = []
        confirmed_pw_rects: list[tuple[int, int, int, int]] = []
        unknown_pw_rects: list[tuple[int, int, int, int]] = []
        seen_pw_rects: set[tuple[int, int, int, int]] = set()
        seen_keys: set[tuple[int, str, str, tuple[int, int, int, int]]] = set()
        visited = 0
        truncated_tags: set[str] = set()
        truncated_reasons: list[str] = []

        def _add_trunc(tag: str, label: str) -> None:
            if tag not in truncated_tags:
                truncated_tags.add(tag)
                truncated_reasons.append(label)

        def _record_pw_rect(r: tuple[int, int, int, int] | None, confirmed: bool = False) -> None:
            if r is not None and r not in seen_pw_rects:
                seen_pw_rects.add(r)
                password_rects.append(r)
                if confirmed:
                    confirmed_pw_rects.append(r)
                else:
                    unknown_pw_rects.append(r)

        # Bounded BFS below performs password detection under budget_sec/MAX_VISITED_NODES/cancel_event
        # (never call uncapped TreeScope_Subtree FindAllBuildCache which can wedge the sole MTA thread).
        q: collections.deque[tuple[Any, int]] = collections.deque()

        def _is_offscreen_list_item(child_el: Any) -> bool:
            """Skip guaranteed-offscreen ListItem/TreeItem/DataItem rows when include_offscreen=False.

            Fail-closed: returns False whenever control type, offscreen flag, or bounding rect cannot be verified.
            """
            if include_offscreen or not child_el:
                return False
            try:
                c_ct = int(child_el.CachedControlType)
            except Exception:
                return False
            if c_ct not in _OFFSCREEN_PRUNABLE_ITEM_TYPES:
                return False
            try:
                if bool(child_el.CachedIsOffscreen):
                    return True
            except Exception:
                return False
            try:
                br = child_el.CachedBoundingRectangle
                rl, rt, rr, rb = int(br.left), int(br.top), int(br.right), int(br.bottom)
                if rr > rl and rb > rt and _clip_rect((rl, rt, rr, rb), capture_rect) is None:
                    return True
            except Exception:
                return False
            return False

        def _enqueue_children_array(arr: Any, child_depth: int) -> None:
            # IMPORTANT: in comtypes, NULL COM pointers pass `is not None` but evaluate falsy (`bool(arr) == False`)
            if not arr:
                return
            try:
                clen = int(arr.Length)
            except Exception:
                _add_trunc("subtree_error", "subtree_error")
                return
            if clen <= 0:
                return
            scan_cap = min(clen, MAX_CHILDREN_SCAN)
            if clen > MAX_CHILDREN_SCAN:
                _add_trunc("children_cap", f"children_cap({MAX_CHILDREN_SCAN})")
            enqueued = 0
            for i in range(scan_cap):
                if len(q) >= MAX_BFS_QUEUE:
                    _add_trunc("queue_cap", f"queue_cap({MAX_BFS_QUEUE})")
                    break
                if (i & 31) == 0 and (gate.is_cancelled() or time.monotonic() >= deadline):
                    if time.monotonic() >= deadline:
                        _add_trunc("budget_sec", f"budget_sec({budget_sec:.1f}s)")
                    break
                child = arr.GetElement(i)
                if not child:
                    continue
                if _is_offscreen_list_item(child):
                    continue
                if enqueued >= MAX_CHILDREN_PER_NODE:
                    _add_trunc("children_cap", f"children_cap({MAX_CHILDREN_PER_NODE})")
                    break
                q.append((child, child_depth))
                enqueued += 1

        def _enqueue_via_walker(parent_el: Any, child_depth: int) -> None:
            """Bounded sibling iteration that avoids materializing thousands of children on wide lists/tables."""
            try:
                ch = self._walker.GetFirstChildElementBuildCache(parent_el, self._cr_node_only)
                n_walk = 0
                enqueued = 0
                while ch:
                    if gate.is_cancelled():
                        break
                    if time.monotonic() >= deadline:
                        _add_trunc("budget_sec", f"budget_sec({budget_sec:.1f}s)")
                        break
                    if n_walk >= MAX_CHILDREN_SCAN:
                        _add_trunc("children_cap", f"children_cap({MAX_CHILDREN_SCAN})")
                        break
                    if len(q) >= MAX_BFS_QUEUE:
                        _add_trunc("queue_cap", f"queue_cap({MAX_BFS_QUEUE})")
                        break
                    n_walk += 1
                    if not _is_offscreen_list_item(ch):
                        if enqueued >= MAX_CHILDREN_PER_NODE:
                            _add_trunc("children_cap", f"children_cap({MAX_CHILDREN_PER_NODE})")
                            break
                        q.append((ch, child_depth))
                        enqueued += 1
                    ch = self._walker.GetNextSiblingElementBuildCache(ch, self._cr_node_only)
            except Exception:
                _add_trunc("subtree_error", "subtree_error")

        # Seed queue from root's cached children with NULL-pointer-safe check
        root_children = None
        try:
            root_children = root.GetCachedChildren()
        except Exception:
            root_children = None

        if root_children:
            _enqueue_children_array(root_children, 1)
        else:
            _enqueue_via_walker(root, 1)

        while q:
            if gate.is_cancelled():
                raise UiaError("UIA traversal cancelled")
            if visited >= MAX_VISITED_NODES:
                _add_trunc("max_visited", f"max_visited({MAX_VISITED_NODES})")
                break
            if time.monotonic() >= deadline:
                _add_trunc("budget_sec", f"budget_sec({budget_sec:.1f}s)")
                break
            elements_full = len(collected) >= max_elements
            if elements_full:
                _add_trunc("max_elements", f"max_elements({max_elements})")
                if not scan_all_passwords:
                    break

            el, depth = q.popleft()
            if not el:
                continue
            visited += 1

            info = self._extract_cached_node(
                el, depth, win_rect, capture_rect,
                read_value=(read_values and not elements_full),
            )
            if info is None:
                continue

            # Track any confirmed password rect OR fail-closed unknown IsPassword on actual text/custom input controls
            # (never misclassify read-only ListItem/ToolBar/TitleBar/Group/StatusBar controls that expose ValuePattern).
            if info["rect"] is not None and not info["offscreen"]:
                if info["is_password_confirmed"]:
                    _record_pw_rect(info["rect"], confirmed=True)
                elif info["is_password_unknown"] and (
                    info["ct_id"] in (50004, 50003, 50030)
                    or (info["ct_id"] == 50025 and info["focusable"] and "value" in info["patterns"])
                ):
                    _record_pw_rect(info["rect"], confirmed=False)

            ct_id = info["ct_id"]
            if ct_id in SKIP_SUBTREE_CONTROL_TYPES:
                continue

            # Enqueue children only while queue and time budget remain
            if depth < max_depth:
                if len(q) >= MAX_BFS_QUEUE:
                    _add_trunc("queue_cap", f"queue_cap({MAX_BFS_QUEUE})")
                elif time.monotonic() >= deadline:
                    _add_trunc("budget_sec", f"budget_sec({budget_sec:.1f}s)")
                elif ct_id in _WIDE_CONTAINER_CONTROL_TYPES:
                    _enqueue_via_walker(el, depth + 1)
                else:
                    try:
                        updated = el.BuildUpdatedCache(self._cr_node_children)
                        if updated:
                            ch_arr = updated.GetCachedChildren()
                            if ch_arr:
                                _enqueue_children_array(ch_arr, depth + 1)
                    except Exception:
                        _add_trunc("subtree_error", "subtree_error")
            elif ct_id in (50008, 50009, 50018, 50021, 50023, 50025, 50026, 50028, 50030, 50032, 50033, 50036):
                _add_trunc("max_depth", f"max_depth({max_depth})")

            if elements_full:
                continue

            rect = info["rect"]
            if rect is None:
                continue
            w = rect[2] - rect[0]
            h = rect[3] - rect[1]
            if w < 3 or h < 3:
                continue
            if not include_offscreen:
                if info["offscreen"] or info["clipped"] is None:
                    continue
            if interactive_only and not self._is_interactive_node(info):
                continue
            if not info["full_name"] and not info["full_aid"] and not info["value"] and ct_id not in (50004, 50003, 50002, 50013, 50015):
                if ct_id not in (50000, 50011, 50019):
                    continue
            if control_types_norm and info["type"].lower() not in control_types_norm:
                continue
            # Full-string selector filters (never truncated prior to comparison!)
            if sel_aid_q and info["full_aid"].lower() != sel_aid_q:
                continue
            if sel_name_q:
                nn = info["full_name"].lower()
                if selector_exact_name:
                    if nn != sel_name_q:
                        continue
                else:
                    if sel_name_q not in nn:
                        continue
            if ft_low:
                hay = f"{info['full_name']} {info['full_aid']} {info['value'] or ''} {info['type']}".lower()
                if ft_low not in hay:
                    continue

            # Include full_aid in dedup key so two elements sharing rect+name with different AutomationIds are kept
            dedup_key = (ct_id, info["full_name"], info["full_aid"], rect)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            collected.append(info)

        # Password scan is complete iff scan_all_passwords was enabled and BFS did not hit any truncation
        # other than max_elements (which continues scanning passwords until queue/budget/depth completes).
        pw_blocking_truncs = truncated_tags - {"max_elements"}
        stats = {
            "visited": visited,
            "matched": len(collected),
            "truncated": len(truncated_reasons) > 0,
            "truncated_reason": ", ".join(truncated_reasons) if truncated_reasons else None,
            "password_scan_complete": bool(scan_all_passwords) and (len(pw_blocking_truncs) == 0),
            "confirmed_passwords": len(confirmed_pw_rects),
            "unknown_input_masks": len(unknown_pw_rects),
            "uia_ms": int((time.monotonic() - t0) * 1000),
        }
        return collected, password_rects, stats

    # ------------------------------------------------------------------
    # Element resolution & validation (MTA thread)
    # ------------------------------------------------------------------
    def _validate_hwnd_and_tracker(self, hwnd: int, expected_pid: int | None = None) -> tuple[int, str]:
        if not win32gui.IsWindow(hwnd):
            raise UiaError(f"Window hwnd={hwnd} no longer exists")
        cur_title = win32gui.GetWindowText(hwnd)
        if self._is_forbidden(cur_title):
            raise UiaBlockedError("BLOCKED: read-only tracker window interaction is forbidden")
        _, cur_pid = win32process.GetWindowThreadProcessId(hwnd)
        if expected_pid is not None and int(cur_pid) != int(expected_pid):
            raise UiaError(f"Window hwnd={hwnd} PID changed ({expected_pid} -> {cur_pid}); re-run ui_inspect")
        return int(cur_pid), cur_title

    def _find_snapshot(self, snapshot_id: str | None, hwnd: int | None = None, require_explicit: bool = False) -> _Snapshot:
        self._prune_snapshots()
        if require_explicit and not snapshot_id:
            raise UiaError("snapshot_id is required when using mark_id or grid_cell; pass snapshot_id from ui_inspect")
        if snapshot_id:
            snap = self._snapshots.get(snapshot_id)
            if snap is None:
                raise UiaError(f"STALE_SNAPSHOT: snapshot_id={snapshot_id!r} expired or not found; re-run ui_inspect")
            if hwnd is not None and snap.hwnd != int(hwnd):
                raise UiaError(
                    f"CONFLICTING_TARGET: snapshot_id={snapshot_id!r} belongs to hwnd={snap.hwnd}, not requested hwnd={hwnd}"
                )
            return snap
        for snap in reversed(self._snapshots.values()):
            if hwnd is None or snap.hwnd == int(hwnd):
                return snap
        raise UiaError("No active ui_inspect snapshot found; call ui_inspect first or pass a selector (name/automation_id)")

    def _resolve_target_in_mta(
        self,
        gate: _CallGate,
        *,
        hwnd: int | None = None,
        snapshot_id: str | None = None,
        mark_id: int | None = None,
        name: str | None = None,
        exact_name: bool = False,
        automation_id: str | None = None,
        control_type: str | None = None,
        index: int = 0,
        require_visible_rect: bool = False,
    ) -> tuple[Any, dict[str, Any]]:
        """Resolve a live IUIAutomationElement + metadata dict inside the MTA thread."""
        self._check_cancel(gate, "target resolution")

        if mark_id is not None:
            snap = self._find_snapshot(snapshot_id, hwnd=hwnd, require_explicit=True)
            self._validate_hwnd_and_tracker(snap.hwnd, expected_pid=snap.pid)
            se = snap.elements.get(int(mark_id))
            if se is None:
                raise UiaError(f"mark_id={mark_id} not in snapshot {snap.snapshot_id} (has 1..{len(snap.elements)})")
            el = se.com_el
            if not el:
                raise UiaError(f"STALE_ELEMENT: mark_id={mark_id} COM pointer missing; re-run ui_inspect")
            try:
                cur_pid = int(el.CurrentProcessId)
                if se.element_pid and cur_pid != se.element_pid:
                    raise UiaError(f"STALE_ELEMENT: mark_id={mark_id} process mismatch ({se.element_pid} -> {cur_pid}); re-run ui_inspect")
                if se.runtime_id is not None:
                    cur_rid = el.GetRuntimeId()
                    if isinstance(cur_rid, (tuple, list)) and tuple(int(x) for x in cur_rid) != se.runtime_id:
                        raise UiaError(f"STALE_ELEMENT: mark_id={mark_id} runtime_id changed; re-run ui_inspect")
                enabled = bool(el.CurrentIsEnabled)
                ct_id = int(el.CurrentControlType)
                cur_name = str(el.CurrentName or se.name).strip()
            except UiaError:
                raise
            except Exception as exc:
                raise UiaNotFoundError(f"STALE_ELEMENT: mark_id={mark_id} no longer available ({exc}); re-run ui_inspect")

            live_rect = self._read_live_rect(el)
            win_rect = tuple(int(x) for x in win32gui.GetWindowRect(snap.hwnd))
            clipped = _clip_rect(live_rect, win_rect) if live_rect else None
            if require_visible_rect and clipped is None:
                raise UiaError(
                    f"STALE_OR_OFFSCREEN_ELEMENT: mark_id={mark_id} has no visible coordinates inside window; re-run ui_inspect"
                )
            use_rect = clipped or live_rect or se.rect
            center = ((use_rect[0] + use_rect[2]) // 2, (use_rect[1] + use_rect[3]) // 2)
            return el, {
                "hwnd": snap.hwnd,
                "pid": snap.pid,
                "mark_id": int(mark_id),
                "snapshot_id": snap.snapshot_id,
                "name": cur_name[:80],
                "control_type_id": ct_id,
                "control_type": CONTROL_TYPE_NAMES.get(ct_id, se.control_type),
                "rect": list(live_rect) if live_rect else list(se.rect),
                "clipped_rect": list(clipped) if clipped else None,
                "center": list(center),
                "enabled": enabled,
                "is_password": self._is_password_live(el),
            }

        # Live selector search — consistently honor snapshot_id if provided!
        if not name and not automation_id and not control_type:
            raise UiaError("Provide mark_id, grid_cell, or at least one selector (name / automation_id / control_type)")

        expected_pid: int | None = None
        if snapshot_id is not None:
            snap = self._find_snapshot(snapshot_id, hwnd=hwnd)
            hwnd = snap.hwnd
            expected_pid = snap.pid
        elif hwnd is None:
            hwnd = int(win32gui.GetForegroundWindow())
            if not hwnd:
                raise UiaError("No active foreground window for UIA selector search")

        cur_pid, _ = self._validate_hwnd_and_tracker(hwnd, expected_pid=expected_pid)
        win_rect = tuple(int(x) for x in win32gui.GetWindowRect(hwnd))
        cap_rect = _clip_rect(win_rect, _virtual_screen_bounds()) or win_rect

        ct_norm = {control_type.strip().lower()} if control_type else None
        idx = int(index)
        matches: list[dict[str, Any]] = []
        stats: dict[str, Any] = {}

        # Use bounded _bfs_collect (respects budget_sec, MAX_VISITED_NODES, cancel_event) instead of
        # uncapped TreeScope_Subtree FindAllBuildCache which can wedge the MTA worker on wide virtualized trees.
        if not matches:
            matches, _, stats = self._bfs_collect(
                hwnd=hwnd,
                win_rect=win_rect,
                capture_rect=cap_rect,
                max_depth=22,
                max_elements=max(idx + 5, 32),
                interactive_only=False,
                include_offscreen=True,
                filter_text=None,
                control_types_norm=ct_norm,
                gate=gate,
                budget_sec=2.5,
                selector_name=name,
                selector_exact_name=exact_name,
                selector_aid=automation_id,
                read_values=False,
            )

        # Re-check tracker after traversal in case tab switched mid-search
        self._validate_hwnd_and_tracker(hwnd, expected_pid=cur_pid)

        if not matches:
            if stats.get("truncated"):
                trunc_note = f" (search truncated: {stats['truncated_reason']})"
                raise UiaError(
                    f"Element not found in hwnd={hwnd} (name={name!r}, automation_id={automation_id!r}, control_type={control_type!r}){trunc_note}"
                )
            raise UiaNotFoundError(
                f"Element not found in hwnd={hwnd} (name={name!r}, automation_id={automation_id!r}, control_type={control_type!r})"
            )
        if idx < 0 or idx >= len(matches):
            raise UiaError(f"Selector matched {len(matches)} elements, index={idx} out of range")
        chosen = matches[idx]
        el = chosen["com_el"]
        live_rect = self._read_live_rect(el)
        clipped = _clip_rect(live_rect, win_rect) if live_rect else None
        if require_visible_rect and clipped is None:
            raise UiaError(f"Element {chosen['name']!r} has no visible coordinates inside window")
        use_rect = clipped or live_rect or chosen["rect"]
        center = ((use_rect[0] + use_rect[2]) // 2, (use_rect[1] + use_rect[3]) // 2)
        return el, {
            "hwnd": hwnd,
            "pid": cur_pid,
            "mark_id": None,
            "snapshot_id": snapshot_id,
            "name": chosen["name"][:80],
            "control_type_id": chosen["ct_id"],
            "control_type": chosen["type"],
            "rect": list(live_rect) if live_rect else list(chosen["rect"]),
            "clipped_rect": list(clipped) if clipped else None,
            "center": list(center),
            "enabled": chosen["enabled"],
            "is_password": self._is_password_live(el),
        }

    def _try_scroll_into_view(self, el: Any, gate: _CallGate) -> bool:
        uia = self._uia_mod
        self._check_cancel(gate, "ScrollIntoView")
        try:
            if not bool(el.CurrentIsOffscreen):
                return False
            pat = el.GetCurrentPattern(uia.UIA_ScrollItemPatternId)
            if pat:
                sp = pat.QueryInterface(uia.IUIAutomationScrollItemPattern)
                gate.enter_side_effect("ScrollIntoView")
                sp.ScrollIntoView()
                time.sleep(0.04)
                return True
        except UiaError:
            raise
        except Exception:
            pass
        return False

    def _is_focus_on_target(self, target_el: Any, target_ct_id: int) -> bool:
        """Verify GetFocusedElement() matches target_el (or its inner Edit for composite ComboBox)."""
        try:
            focused = self._auto.GetFocusedElement()
            if not focused:
                return False
            if bool(self._auto.CompareElements(focused, target_el)):
                return True
            # Composite ComboBox delegates keyboard focus strictly to its inner Edit control (not drop-down button)
            if target_ct_id == 50003:  # ComboBox
                try:
                    foc_ct = int(focused.CurrentControlType)
                except Exception:
                    foc_ct = 0
                if foc_ct == 50004:  # Edit
                    parent = self._walker.GetParentElement(focused)
                    if parent and bool(self._auto.CompareElements(parent, target_el)):
                        return True
            return False
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Public methods called by daemon.py
    # ------------------------------------------------------------------
    def scan_password_rects(
        self,
        *,
        hwnd: int,
        win_rect: tuple[int, int, int, int],
        capture_rect: tuple[int, int, int, int],
        pid: int = 0,
        max_depth: int = 30,
        timeout_sec: float = 1.5,
    ) -> dict[str, Any]:
        """Lightweight password-only UIA scan that NEVER stores a snapshot or evicts live snapshot_ids."""
        max_d = max(1, min(int(max_depth), 40))

        def _work(gate: _CallGate) -> dict[str, Any]:
            live_pid, _live_title = self._validate_hwnd_and_tracker(hwnd, expected_pid=pid or None)
            _, pw_rects, stats = self._bfs_collect(
                hwnd=hwnd,
                win_rect=win_rect,
                capture_rect=capture_rect,
                max_depth=max_d,
                max_elements=1,
                interactive_only=True,
                include_offscreen=False,
                filter_text=None,
                control_types_norm=None,
                gate=gate,
                budget_sec=min(2.5, max(0.4, float(timeout_sec) - 0.25)),
                read_values=False,
                scan_all_passwords=True,
            )
            self._validate_hwnd_and_tracker(hwnd, expected_pid=live_pid)
            return {
                "password_rects": [list(r) for r in pw_rects],
                "password_scan_complete": bool(stats.get("password_scan_complete", False)),
                "truncated_reason": stats.get("truncated_reason"),
            }

        return self._call(_work, timeout=max(0.8, float(timeout_sec)))

    def inspect_window(
        self,
        hwnd: int,
        title: str,
        process: str,
        pid: int,
        win_rect: tuple[int, int, int, int],
        capture_rect: tuple[int, int, int, int],
        interactive_only: bool = True,
        include_offscreen: bool = False,
        max_elements: int = 120,
        max_depth: int = 18,
        filter_text: str | None = None,
        control_types: list[str] | None = None,
        grid_fallback: str = "auto",
        grid_cols: int = 8,
        grid_rows: int = 6,
        allow_grid: bool = True,
        scan_all_passwords: bool = False,
        timeout_sec: float = 6.0,
    ) -> dict[str, Any]:
        """Inspect window UIA tree and store a numbered Set-of-Mark snapshot."""
        if self._is_forbidden(title):
            raise UiaBlockedError("BLOCKED: read-only tracker window inspection is forbidden")

        gmode = (grid_fallback or "auto").strip().lower()
        if gmode not in ("auto", "always", "never"):
            raise UiaError(f"Invalid grid_fallback={grid_fallback!r}; expected auto|always|never")
        gcols = max(2, min(int(grid_cols), 26))
        grows = max(2, min(int(grid_rows), 20))
        max_el = max(1, min(int(max_elements), 300))
        max_d = max(1, min(int(max_depth), 30))
        ct_norm = {c.strip().lower() for c in control_types if c and c.strip()} if control_types else None

        def _work(gate: _CallGate) -> dict[str, Any]:
            self._prune_snapshots()
            # Re-verify live window title + PID right inside MTA thread BEFORE traversal
            live_pid, live_title = self._validate_hwnd_and_tracker(hwnd, expected_pid=pid or None)

            nodes, pw_rects, stats = self._bfs_collect(
                hwnd=hwnd,
                win_rect=win_rect,
                capture_rect=capture_rect,
                max_depth=max_d,
                max_elements=max_el,
                interactive_only=interactive_only,
                include_offscreen=include_offscreen,
                filter_text=filter_text,
                control_types_norm=ct_norm,
                gate=gate,
                budget_sec=min(3.2, max(1.0, timeout_sec - 1.0)),
                scan_all_passwords=scan_all_passwords,
            )

            # One-shot fast retry for Electron/Chromium apps whose accessibility tree lazily wakes up on first probe
            proc_low_pre = (process or "").strip().lower()
            if (
                gmode != "always"
                and proc_low_pre not in GPU_GRID_PROCESSES
                and not filter_text
                and not ct_norm
                and not gate.is_cancelled()
            ):
                ntb_pre = [
                    n for n in nodes
                    if n["rect"][1] > win_rect[1] + 44
                    and n["full_name"].lower() not in ("свернуть", "развернуть", "закрыть", "minimize", "maximize", "restore", "close")
                ]
                if len(ntb_pre) < 3 and int(stats.get("uia_ms", 0)) < 500:
                    time.sleep(0.06)
                    if not gate.is_cancelled():
                        nodes2, pw_rects2, stats2 = self._bfs_collect(
                            hwnd=hwnd,
                            win_rect=win_rect,
                            capture_rect=capture_rect,
                            max_depth=max_d,
                            max_elements=max_el,
                            interactive_only=interactive_only,
                            include_offscreen=include_offscreen,
                            filter_text=filter_text,
                            control_types_norm=ct_norm,
                            gate=gate,
                            budget_sec=min(2.0, max(0.8, timeout_sec - 1.5)),
                            scan_all_passwords=scan_all_passwords,
                        )
                        if len(nodes2) > len(nodes):
                            nodes, pw_rects, stats = nodes2, pw_rects2, stats2
                            stats["retried_lazy_uia"] = True

            # Re-verify live window title + PID AFTER traversal (guards mid-inspect tab switch to tracker!)
            _, live_title_after = self._validate_hwnd_and_tracker(hwnd, expected_pid=live_pid)

            nodes.sort(key=lambda n: (n["center"][1] // 12, n["center"][0]))

            snap_id = f"ui-{secrets.token_hex(4)}"
            stored_map: dict[int, _StoredElement] = {}
            public_elements: list[dict[str, Any]] = []
            render_elements: list[dict[str, Any]] = []

            for idx, n in enumerate(nodes, start=1):
                se = _StoredElement(
                    mark_id=idx,
                    com_el=n["com_el"],
                    element_pid=int(n.get("element_pid") or live_pid),
                    runtime_id=n["runtime_id"],
                    control_type_id=n["ct_id"],
                    control_type=n["type"],
                    name=n["name"],
                    automation_id=n["automation_id"],
                    class_name=n["class_name"],
                    rect=n["rect"],
                    center=n["center"],
                    enabled=n["enabled"],
                    offscreen=n["offscreen"],
                    focusable=n["focusable"],
                    focused=n["focused"],
                    is_password=n["is_password"],
                    value=n["value"],
                    patterns=n["patterns"],
                    state=n["state"],
                    depth=n["depth"],
                )
                stored_map[idx] = se

                pub: dict[str, Any] = {
                    "id": idx,
                    "type": n["type"],
                    "name": n["name"],
                    "rect": list(n["rect"]),
                    "center": list(n["center"]),
                }
                if n["automation_id"]:
                    pub["automation_id"] = n["automation_id"]
                if n["value"] is not None:
                    pub["value"] = n["value"]
                if n["state"]:
                    pub["state"] = n["state"]
                if n["patterns"]:
                    pub["patterns"] = list(n["patterns"])
                if not n["enabled"]:
                    pub["enabled"] = False
                if n["offscreen"]:
                    pub["offscreen"] = True
                public_elements.append(pub)

                ren = dict(pub)
                ren["_ct_id"] = n["ct_id"]
                render_elements.append(ren)

            proc_low = (process or "").strip().lower()
            non_titlebar = [
                n for n in nodes
                if n["rect"][1] > win_rect[1] + 44
                and n["full_name"].lower() not in ("свернуть", "развернуть", "закрыть", "minimize", "maximize", "restore", "close")
            ]
            use_grid = False
            grid_reason = ""
            if allow_grid:
                if gmode == "always":
                    use_grid = True
                    grid_reason = "requested"
                elif gmode == "auto":
                    if proc_low in GPU_GRID_PROCESSES:
                        use_grid = True
                        grid_reason = f"gpu_app:{proc_low}"
                    elif len(non_titlebar) < 3 and not filter_text and not ct_norm:
                        use_grid = True
                        grid_reason = f"sparse_uia({len(non_titlebar)} non-titlebar)"

            grid_info: dict[str, Any] | None = None
            if use_grid:
                cap_l, cap_t, cap_r, cap_b = capture_rect
                grid_info = {
                    "cols": gcols,
                    "rows": grows,
                    "col_labels": [chr(ord("A") + i) for i in range(gcols)],
                    "row_labels": list(range(1, grows + 1)),
                    "capture_rect": [cap_l, cap_t, cap_r, cap_b],
                    "cell_size_px": [round((cap_r - cap_l) / gcols, 1), round((cap_b - cap_t) / grows, 1)],
                    "reason": grid_reason,
                }

            mode = "grid_fallback" if use_grid else "uia"
            snap = _Snapshot(
                snapshot_id=snap_id,
                created_at=time.monotonic(),
                hwnd=hwnd,
                pid=live_pid,
                title=live_title_after or live_title,
                process=process,
                window_rect=win_rect,
                capture_rect=capture_rect,
                mode=mode,
                elements=stored_map,
                grid=grid_info,
            )
            self._snapshots[snap_id] = snap
            self._prune_snapshots()

            compact_lines = [_build_compact_line(e) for e in public_elements]
            return {
                "snapshot_id": snap_id,
                "mode": mode,
                "live_title": live_title_after or live_title,
                "stats": stats,
                "password_scan_complete": bool(stats.get("password_scan_complete", False)),
                "grid": grid_info,
                "elements": public_elements,
                "render_elements": render_elements,
                "password_rects": pw_rects,
                "compact_tree": "\n".join(compact_lines),
            }

        return self._call(_work, timeout=timeout_sec)

    def update_snapshot_capture(
        self,
        snapshot_id: str,
        capture_rect: tuple[int, int, int, int],
        capture_ok: bool,
    ) -> dict[str, Any] | None:
        """Synchronize stored snapshot capture_rect/grid with actual captured frame (or disable grid on failed capture)."""
        def _work(gate: _CallGate) -> dict[str, Any] | None:
            snap = self._snapshots.get(snapshot_id)
            if snap is None:
                return None
            snap.capture_rect = capture_rect
            if not capture_ok:
                snap.grid = None
                return None
            if snap.grid is not None:
                cap_l, cap_t, cap_r, cap_b = capture_rect
                gcols = int(snap.grid["cols"])
                grows = int(snap.grid["rows"])
                snap.grid["capture_rect"] = [cap_l, cap_t, cap_r, cap_b]
                snap.grid["cell_size_px"] = [round((cap_r - cap_l) / gcols, 1), round((cap_b - cap_t) / grows, 1)]
                return dict(snap.grid)
            return None
        return self._call(_work, timeout=2.0)

    def get_snapshot_hwnd(
        self,
        snapshot_id: str | None,
        hwnd: int | None = None,
        require_explicit: bool = False,
        abort_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Resolve and validate the target window HWND for a snapshot BEFORE focusing."""
        def _work(gate: _CallGate) -> dict[str, Any]:
            self._check_cancel(gate, "snapshot hwnd lookup")
            snap = self._find_snapshot(snapshot_id, hwnd=hwnd, require_explicit=require_explicit)
            cur_pid, cur_title = self._validate_hwnd_and_tracker(snap.hwnd, expected_pid=snap.pid)
            return {"hwnd": snap.hwnd, "pid": cur_pid, "title": cur_title, "snapshot_id": snap.snapshot_id}
        return self._call(_work, timeout=4.0, abort_event=abort_event)

    def set_snapshot_image_metrics(
        self,
        snapshot_id: str,
        img_size: tuple[int, int],
        img_scale: float = 1.0,
    ) -> None:
        """Record the exact JPEG image dimensions shown to the caller so click_ui(pixel=[u,v]) maps accurately."""
        def _work(gate: _CallGate) -> None:
            snap = self._snapshots.get(snapshot_id)
            if snap is None:
                return
            iw, ih = max(1, int(img_size[0])), max(1, int(img_size[1]))
            snap.img_size = (iw, ih)
            snap.img_scale = max(0.01, float(img_scale))
        self._call(_work, timeout=2.0)

    def create_grid_only_snapshot(
        self,
        *,
        hwnd: int,
        pid: int,
        title: str,
        process: str,
        window_rect: tuple[int, int, int, int],
        capture_rect: tuple[int, int, int, int],
        grid_cols: int = 8,
        grid_rows: int = 6,
        reason: str = "gpu_fast_path",
    ) -> dict[str, Any]:
        """Fast 0ms-UIA grid snapshot for GPU/DirectX games or when COM UIA is unresponsive during engine startup."""
        def _work(gate: _CallGate) -> dict[str, Any]:
            live_pid, live_title = self._validate_hwnd_and_tracker(hwnd, expected_pid=pid or None)
            gcols = max(2, min(int(grid_cols), 12))
            grows = max(2, min(int(grid_rows), 12))
            cap_l, cap_t, cap_r, cap_b = capture_rect
            grid_info = {
                "cols": gcols,
                "rows": grows,
                "col_labels": [chr(ord("A") + i) for i in range(gcols)],
                "row_labels": list(range(1, grows + 1)),
                "capture_rect": [cap_l, cap_t, cap_r, cap_b],
                "cell_size_px": [round((cap_r - cap_l) / gcols, 1), round((cap_b - cap_t) / grows, 1)],
                "reason": reason,
            }
            self._snapshot_count += 1
            snap_id = f"ui-{secrets.token_hex(4)}"
            snap = _Snapshot(
                snapshot_id=snap_id,
                created_at=time.monotonic(),
                hwnd=int(hwnd),
                pid=int(live_pid),
                title=live_title or title,
                process=process,
                window_rect=window_rect,
                capture_rect=capture_rect,
                mode="grid_fallback",
                elements={},
                grid=grid_info,
            )
            self._snapshots[snap_id] = snap
            self._prune_snapshots()
            # v7.3 honesty fix: 0 elements were scanned. A JPEG may only be released without a password scan
            # for known GPU/DirectX viewports (no UIA password fields exist there). For any other process
            # (e.g. a hung browser login form hitting COMError) the scan is UNAVAILABLE -> fail-closed (no JPEG).
            proc_key = (process or "").strip().lower()
            if proc_key.endswith(".exe"):
                proc_key = proc_key[:-4]
            is_gpu_viewport = proc_key in GPU_GRID_PROCESSES
            scan_state = "not_applicable_gpu_viewport" if is_gpu_viewport else "unavailable"
            return {
                "snapshot_id": snap_id,
                "mode": "grid_fallback",
                "live_title": live_title or title,
                "stats": {
                    "visited": 0,
                    "returned": 0,
                    "uia_ms": 0,
                    "fast_path": reason,
                    "confirmed_passwords": 0,
                    "unknown_input_masks": 0,
                    "password_scan_complete": is_gpu_viewport,
                    "password_scan_state": scan_state,
                    "truncated_reason": None if is_gpu_viewport else "no_uia_scan_non_gpu_process",
                },
                "password_scan_complete": is_gpu_viewport,
                "grid": grid_info,
                "elements": [],
                "render_elements": [],
                "password_rects": [],
                "compact_tree": f"[GPU GRID FAST-PATH] ({reason}) use click_ui(snapshot_id={snap_id!r}, grid_cell='D3') or ui_inspect(zoom_snapshot_id={snap_id!r}, zoom_cell='D3')",
            }
        return self._call(_work, timeout=2.0)

    def describe_marks(self, refs: list[tuple[str, int]]) -> dict[str, dict[str, Any]]:
        """v7.3 (recipes): stable selector description for (snapshot_id, mark_id) pairs while snapshots are alive.
        Passing mark_id == -1 returns snapshot window metadata under key '{snapshot_id}:*'.
        """
        want = [(str(s), int(m)) for s, m in refs if s and m is not None][:64]

        def _work(gate: _CallGate) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for sid, mid in want:
                snap = self._snapshots.get(sid)
                if snap is None:
                    continue
                if mid < 0:
                    out[f"{sid}:*"] = {
                        "hwnd": int(snap.hwnd),
                        "process": snap.process or "",
                        "title": snap.title or "",
                    }
                    continue
                el = snap.elements.get(mid)
                if el is None:
                    continue
                out[f"{sid}:{mid}"] = {
                    "name": el.name or "",
                    "automation_id": el.automation_id or "",
                    "control_type": el.control_type or "",
                    "hwnd": int(snap.hwnd),
                    "process": snap.process or "",
                    "title": snap.title or "",
                    "is_password": bool(el.is_password),
                }
            return out

        if not want:
            return {}
        return self._call(_work, timeout=2.0)

    def diff_snapshots(self, old_id: str, new_id: str, max_lines: int = 40) -> dict[str, Any]:
        """v7.3: compact semantic diff between two UIA snapshots of the SAME window (added / removed / changed).

        Elements are keyed by (control_type, name, automation_id, occurrence) so mark_id renumbering is ignored.
        Password values are never included.
        """
        lim = max(5, min(int(max_lines), 120))

        def _work(gate: _CallGate) -> dict[str, Any]:
            old = self._snapshots.get(str(old_id or ""))
            new = self._snapshots.get(str(new_id or ""))
            if old is None:
                return {"ok": False, "error": f"diff_from snapshot {old_id!r} expired or unknown"}
            if new is None:
                return {"ok": False, "error": f"snapshot {new_id!r} expired or unknown"}
            if int(old.hwnd) != int(new.hwnd):
                return {"ok": False, "error": "diff_from snapshot belongs to a different window", "old_hwnd": old.hwnd, "new_hwnd": new.hwnd}

            def _keyed(snap: _Snapshot) -> dict[tuple[Any, ...], _StoredElement]:
                out: dict[tuple[Any, ...], _StoredElement] = {}
                seen: dict[tuple[str, str, str], int] = {}
                for mid in sorted(snap.elements):
                    el = snap.elements[mid]
                    base = (el.control_type, el.name or "", el.automation_id or "")
                    n = seen.get(base, 0)
                    seen[base] = n + 1
                    out[base + (n,)] = el
                return out

            def _sig(el: _StoredElement) -> dict[str, Any]:
                sig: dict[str, Any] = {"enabled": bool(el.enabled)}
                if not el.is_password and el.value is not None:
                    sig["value"] = str(el.value)[:80]
                for sk, sv in (el.state or {}).items():
                    if isinstance(sv, (str, int, float, bool)) or sv is None:
                        sig[str(sk)] = sv
                return sig

            a = _keyed(old)
            b = _keyed(new)
            added = [k for k in b if k not in a]
            removed = [k for k in a if k not in b]
            changed: list[tuple[tuple[Any, ...], dict[str, list[Any]]]] = []
            for k, el_new in b.items():
                el_old = a.get(k)
                if el_old is None:
                    continue
                sa, sb = _sig(el_old), _sig(el_new)
                if sa != sb:
                    fields = {f: [sa.get(f), sb.get(f)] for f in sorted(set(sa) | set(sb)) if sa.get(f) != sb.get(f)}
                    changed.append((k, fields))

            def _lbl(k: tuple[Any, ...]) -> str:
                ct, nm, aid = k[0], k[1], k[2]
                s = f"{ct} {nm!r}" if nm else f"{ct}"
                if aid and not nm:
                    s += f" aid={aid}"
                return s

            lines: list[str] = []
            for k in added:
                lines.append(f"+ [{b[k].mark_id}] {_lbl(k)}")
            for k in removed:
                lines.append(f"- {_lbl(k)}")
            for k, fields in changed:
                parts = ", ".join(f"{f}: {v[0]!r}->{v[1]!r}" for f, v in fields.items())
                lines.append(f"~ [{b[k].mark_id}] {_lbl(k)}: {parts}")
            truncated = len(lines) > lim
            return {
                "ok": True,
                "from": old.snapshot_id,
                "to": new.snapshot_id,
                "added": len(added),
                "removed": len(removed),
                "changed": len(changed),
                "unchanged": (len(added) + len(removed) + len(changed)) == 0,
                "lines": lines[:lim],
                "truncated": truncated,
            }

        return self._call(_work, timeout=2.0)

    def create_zoom_snapshot(
        self,
        *,
        parent_snapshot_id: str,
        hwnd: int,
        pid: int,
        title: str,
        process: str,
        window_rect: tuple[int, int, int, int],
        capture_rect: tuple[int, int, int, int],
        grid_cols: int = 4,
        grid_rows: int = 4,
        img_size: tuple[int, int] | None = None,
        img_scale: float = 1.0,
    ) -> dict[str, Any]:
        """Register a child 1:1 zoom snapshot with local mini-grid (A1..D4) and inherited parent TTL."""
        def _work(gate: _CallGate) -> dict[str, Any]:
            self._prune_snapshots()
            parent = self._snapshots.get(str(parent_snapshot_id))
            if parent is None or (time.monotonic() - parent.created_at) > SNAPSHOT_TTL_SEC:
                raise UiaError(
                    f"STALE_ZOOM_SNAPSHOT: parent snapshot {parent_snapshot_id!r} expired or missing; re-run ui_inspect"
                )
            if int(parent.hwnd) != int(hwnd) or int(parent.pid) != int(pid):
                raise UiaError(
                    f"STALE_ZOOM_SNAPSHOT: parent snapshot {parent_snapshot_id!r} hwnd/pid mismatch; re-run ui_inspect"
                )
            gcols = max(2, min(int(grid_cols), 12))
            grows = max(2, min(int(grid_rows), 12))
            cap_l, cap_t, cap_r, cap_b = capture_rect
            col_labels = [chr(ord("A") + i) for i in range(gcols)]
            row_labels = list(range(1, grows + 1))
            grid_info = {
                "cols": gcols,
                "rows": grows,
                "col_labels": col_labels,
                "row_labels": row_labels,
                "capture_rect": [cap_l, cap_t, cap_r, cap_b],
                "cell_size_px": [round((cap_r - cap_l) / gcols, 1), round((cap_b - cap_t) / grows, 1)],
                "reason": f"zoom_from:{parent_snapshot_id}",
            }
            snap_id = f"ui-z-{secrets.token_hex(4)}"
            norm_img_sz = (max(1, int(img_size[0])), max(1, int(img_size[1]))) if img_size is not None else None
            snap = _Snapshot(
                snapshot_id=snap_id,
                created_at=parent.created_at,  # Inherit parent TTL; zoom NEVER extends expired frame lifetime
                hwnd=int(hwnd),
                pid=int(pid),
                title=title,
                process=process,
                window_rect=window_rect,
                capture_rect=capture_rect,
                mode="zoom",
                elements={},
                grid=grid_info,
                img_size=norm_img_sz,
                img_scale=max(0.01, float(img_scale)),
            )
            self._snapshots[snap_id] = snap
            self._prune_snapshots()
            return {"snapshot_id": snap_id, "grid": grid_info}
        return self._call(_work, timeout=2.0)

    def resolve_click_target(
        self,
        *,
        hwnd: int | None = None,
        snapshot_id: str | None = None,
        mark_id: int | None = None,
        grid_cell: str | None = None,
        pixel: list[int] | tuple[int, int] | None = None,
        rx: float = 0.5,
        ry: float = 0.5,
        name: str | None = None,
        exact_name: bool = False,
        automation_id: str | None = None,
        control_type: str | None = None,
        index: int = 0,
        timeout: float = 0.0,
        abort_event: threading.Event | None = None,
        allow_disabled: bool = False,
    ) -> dict[str, Any]:
        """Resolve a click_ui target to verified fresh visible screen coordinates."""
        wait_deadline = time.monotonic() + max(0.0, min(float(timeout), 10.0))

        def _work(gate: _CallGate) -> dict[str, Any]:
            self._check_cancel(gate, "click_ui")
            if pixel is not None:
                snap = self._find_snapshot(snapshot_id, hwnd=hwnd, require_explicit=True)
                self._validate_hwnd_and_tracker(snap.hwnd, expected_pid=snap.pid)
                cur_wrect = tuple(int(x) for x in win32gui.GetWindowRect(snap.hwnd))
                if cur_wrect != snap.window_rect:
                    raise UiaError(
                        f"STALE_SNAPSHOT: window moved/resized ({list(snap.window_rect)} -> {list(cur_wrect)}); re-run ui_inspect"
                    )
                cap_l, cap_t, cap_r, cap_b = snap.capture_rect
                cap_w = max(1, cap_r - cap_l)
                cap_h = max(1, cap_b - cap_t)
                u, v = int(pixel[0]), int(pixel[1])
                if snap.img_size is not None:
                    iw, ih = snap.img_size
                    if u < 0 or v < 0 or u >= iw or v >= ih:
                        raise UiaError(
                            f"click_ui pixel=[{u},{v}] out of shown image bounds ({iw}x{ih})"
                        )
                    if iw == cap_w and ih == cap_h:
                        ox, oy = u, v
                    else:
                        ox = min(cap_w - 1, max(0, int(round((u + 0.5) * (cap_w / float(iw)) - 0.5))))
                        oy = min(cap_h - 1, max(0, int(round((v + 0.5) * (cap_h / float(ih)) - 0.5))))
                else:
                    if u < 0 or v < 0 or u >= cap_w or v >= cap_h:
                        raise UiaError(
                            f"click_ui pixel=[{u},{v}] out of snapshot capture bounds ({cap_w}x{cap_h})"
                        )
                    ox, oy = u, v
                return {
                    "hwnd": snap.hwnd,
                    "pid": snap.pid,
                    "x": int(cap_l + ox),
                    "y": int(cap_t + oy),
                    "label": f"pixel:{u},{v}",
                    "snapshot_id": snap.snapshot_id,
                }
            if grid_cell is not None:
                snap = self._find_snapshot(snapshot_id, hwnd=hwnd, require_explicit=True)
                self._validate_hwnd_and_tracker(snap.hwnd, expected_pid=snap.pid)
                if not snap.grid:
                    raise UiaError(
                        f"Snapshot {snap.snapshot_id} has no grid (mode={snap.mode}); call ui_inspect(..., grid_fallback='always')"
                    )
                cur_wrect = tuple(int(x) for x in win32gui.GetWindowRect(snap.hwnd))
                if cur_wrect != snap.window_rect:
                    raise UiaError(
                        f"STALE_GRID_SNAPSHOT: window moved/resized ({list(snap.window_rect)} -> {list(cur_wrect)}); re-run ui_inspect"
                    )
                cols = int(snap.grid["cols"])
                rows = int(snap.grid["rows"])
                c_idx, r_idx = _parse_grid_cell(grid_cell, cols, rows)
                cap_l, cap_t, cap_r, cap_b = snap.grid["capture_rect"]
                cw = (cap_r - cap_l) / float(cols)
                ch = (cap_b - cap_t) / float(rows)
                fx = max(0.05, min(0.95, float(rx)))
                fy = max(0.05, min(0.95, float(ry)))
                tx = int(round(cap_l + (c_idx + fx) * cw))
                ty = int(round(cap_t + (r_idx + fy) * ch))
                cell_l = int(round(cap_l + c_idx * cw))
                cell_t = int(round(cap_t + r_idx * ch))
                cell_r = int(round(cap_l + (c_idx + 1) * cw))
                cell_b = int(round(cap_t + (r_idx + 1) * ch))
                return {
                    "hwnd": snap.hwnd,
                    "pid": snap.pid,
                    "x": tx,
                    "y": ty,
                    "rect": [cell_l, cell_t, cell_r, cell_b],
                    "label": f"grid:{grid_cell.upper()}",
                    "snapshot_id": snap.snapshot_id,
                }

            while True:
                self._check_cancel(gate, "click_ui search")
                try:
                    el, meta = self._resolve_target_in_mta(
                        gate,
                        hwnd=hwnd,
                        snapshot_id=snapshot_id,
                        mark_id=mark_id,
                        name=name,
                        exact_name=exact_name,
                        automation_id=automation_id,
                        control_type=control_type,
                        index=index,
                        require_visible_rect=False,
                    )
                    break
                except UiaBlockedError:
                    raise
                except UiaError:
                    if mark_id is not None or time.monotonic() >= wait_deadline:
                        raise
                    time.sleep(0.12)

            if not allow_disabled and not meta["enabled"]:
                raise UiaError(f"Element {meta['name']!r} ({meta['control_type']}) is disabled")

            scrolled = self._try_scroll_into_view(el, gate)
            self._check_cancel(gate, "click_ui rect refresh")

            # ALWAYS require fresh visible coordinates inside the target window right before click!
            live_rect = self._read_live_rect(el)
            win_rect = tuple(int(x) for x in win32gui.GetWindowRect(meta["hwnd"]))
            vbounds = _virtual_screen_bounds()
            vis_win = _clip_rect(win_rect, vbounds)
            clipped = _clip_rect(live_rect, vis_win) if (live_rect and vis_win) else None
            if clipped is None:
                raise UiaError(
                    f"STALE_OR_OFFSCREEN_ELEMENT: {meta['name']!r} has no visible coordinates inside window; re-run ui_inspect"
                )
            meta["rect"] = list(live_rect)
            meta["center"] = [(clipped[0] + clipped[2]) // 2, (clipped[1] + clipped[3]) // 2]

            tx, ty = meta["center"][0], meta["center"][1]
            try:
                pt, got_pt = el.GetClickablePoint()
                if got_pt:
                    px, py = int(pt.x), int(pt.y)
                    if clipped[0] <= px < clipped[2] and clipped[1] <= py < clipped[3]:
                        tx, ty = px, py
            except Exception:
                pass

            meta["x"] = tx
            meta["y"] = ty
            meta["scrolled"] = scrolled
            meta["label"] = f"#{meta['mark_id']} {meta['name']}" if meta["mark_id"] else f"{meta['control_type']}:{meta['name']}"
            return meta

        return self._call(_work, timeout=max(6.0, float(timeout) + 4.0), abort_event=abort_event)

    def invoke_element(
        self,
        *,
        hwnd: int | None = None,
        snapshot_id: str | None = None,
        mark_id: int | None = None,
        name: str | None = None,
        exact_name: bool = False,
        automation_id: str | None = None,
        control_type: str | None = None,
        index: int = 0,
        action: str = "auto",
        timeout: float = 0.0,
        abort_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Invoke a UIA element via native UIA Control Patterns.

        Distinguishes cleanly between:
        - pattern unavailable (`invoked=False, dispatched=False`) -> caller may fallback_click if allowed;
        - pattern dispatched and failed (`UiaOutcomeUnknownError`) -> NEVER fallback_click (prevents double-fire).
        """
        act_mode = (action or "auto").strip().lower()
        valid_actions = ("auto", "invoke", "toggle", "select", "expand", "collapse", "scroll", "legacy")
        if act_mode not in valid_actions:
            raise UiaError(f"Invalid invoke_ui action={action!r}; expected {'|'.join(valid_actions)}")
        wait_deadline = time.monotonic() + max(0.0, min(float(timeout), 10.0))

        def _work(gate: _CallGate) -> dict[str, Any]:
            uia = self._uia_mod
            while True:
                self._check_cancel(gate, "invoke_ui search")
                try:
                    el, meta = self._resolve_target_in_mta(
                        gate,
                        hwnd=hwnd,
                        snapshot_id=snapshot_id,
                        mark_id=mark_id,
                        name=name,
                        exact_name=exact_name,
                        automation_id=automation_id,
                        control_type=control_type,
                        index=index,
                    )
                    break
                except UiaBlockedError:
                    raise
                except UiaError:
                    if mark_id is not None or time.monotonic() >= wait_deadline:
                        raise
                    time.sleep(0.12)

            if not meta["enabled"]:
                raise UiaError(f"Element {meta['name']!r} ({meta['control_type']}) is disabled")

            self._try_scroll_into_view(el, gate)
            self._check_cancel(gate, "invoke_ui dispatch")
            # Re-verify tracker right before dispatch
            self._validate_hwnd_and_tracker(meta["hwnd"], expected_pid=meta["pid"])

            # Refresh coordinates AFTER ScrollIntoView so any fallback_click or phantom cursor uses live geometry
            live_rect = self._read_live_rect(el)
            win_rect = tuple(int(x) for x in win32gui.GetWindowRect(meta["hwnd"]))
            vbounds = _virtual_screen_bounds()
            vis_win = _clip_rect(win_rect, vbounds)
            clipped = _clip_rect(live_rect, vis_win) if (live_rect and vis_win) else None
            if clipped:
                meta["rect"] = list(live_rect)
                meta["center"] = [(clipped[0] + clipped[2]) // 2, (clipped[1] + clipped[3]) // 2]
                meta["has_visible_rect"] = True
            else:
                meta["has_visible_rect"] = False

            def _acquire_and_run(pat_id: int, iface: Any, label: str, runner: Callable[[Any], str]) -> str | None:
                try:
                    pat = el.GetCurrentPattern(pat_id)
                    if not pat:
                        return None
                    obj = pat.QueryInterface(iface)
                    if not obj:
                        return None
                except Exception:
                    return None
                gate.enter_side_effect(label)
                try:
                    return runner(obj)
                except Exception as exc:
                    raise UiaOutcomeUnknownError(f"{label} failed after dispatch (outcome unknown): {exc}")

            def _run_expand(ec: Any, want: str) -> str:
                if want == "expand":
                    ec.Expand()
                    return "ExpandCollapsePattern.Expand"
                if want == "collapse":
                    ec.Collapse()
                    return "ExpandCollapsePattern.Collapse"
                cur_state = int(ec.CurrentExpandCollapseState)
                if cur_state == 1:
                    ec.Collapse()
                    return "ExpandCollapsePattern.Collapse"
                ec.Expand()
                return "ExpandCollapsePattern.Expand"

            plan: list[Callable[[], str | None]]
            if act_mode == "invoke":
                plan = [lambda: _acquire_and_run(uia.UIA_InvokePatternId, uia.IUIAutomationInvokePattern, "InvokePattern", lambda o: (o.Invoke(), "InvokePattern")[1])]
            elif act_mode == "toggle":
                plan = [lambda: _acquire_and_run(uia.UIA_TogglePatternId, uia.IUIAutomationTogglePattern, "TogglePattern", lambda o: (o.Toggle(), "TogglePattern")[1])]
            elif act_mode == "select":
                plan = [lambda: _acquire_and_run(uia.UIA_SelectionItemPatternId, uia.IUIAutomationSelectionItemPattern, "SelectionItemPattern", lambda o: (o.Select(), "SelectionItemPattern")[1])]
            elif act_mode in ("expand", "collapse"):
                plan = [lambda: _acquire_and_run(uia.UIA_ExpandCollapsePatternId, uia.IUIAutomationExpandCollapsePattern, "ExpandCollapsePattern", lambda o: _run_expand(o, act_mode))]
            elif act_mode == "scroll":
                plan = [lambda: _acquire_and_run(uia.UIA_ScrollItemPatternId, uia.IUIAutomationScrollItemPattern, "ScrollItemPattern", lambda o: (o.ScrollIntoView(), "ScrollItemPattern")[1])]
            elif act_mode == "legacy":
                plan = [lambda: _acquire_and_run(uia.UIA_LegacyIAccessiblePatternId, uia.IUIAutomationLegacyIAccessiblePattern, "LegacyIAccessiblePattern", lambda o: (o.DoDefaultAction(), "LegacyIAccessiblePattern")[1])]
            else:
                plan = [
                    lambda: _acquire_and_run(uia.UIA_InvokePatternId, uia.IUIAutomationInvokePattern, "InvokePattern", lambda o: (o.Invoke(), "InvokePattern")[1]),
                    lambda: _acquire_and_run(uia.UIA_TogglePatternId, uia.IUIAutomationTogglePattern, "TogglePattern", lambda o: (o.Toggle(), "TogglePattern")[1]),
                    lambda: _acquire_and_run(uia.UIA_SelectionItemPatternId, uia.IUIAutomationSelectionItemPattern, "SelectionItemPattern", lambda o: (o.Select(), "SelectionItemPattern")[1]),
                    lambda: _acquire_and_run(uia.UIA_ExpandCollapsePatternId, uia.IUIAutomationExpandCollapsePattern, "ExpandCollapsePattern", lambda o: _run_expand(o, "auto")),
                    lambda: _acquire_and_run(uia.UIA_LegacyIAccessiblePatternId, uia.IUIAutomationLegacyIAccessiblePattern, "LegacyIAccessiblePattern", lambda o: (o.DoDefaultAction(), "LegacyIAccessiblePattern")[1]),
                ]

            used_pattern: str | None = None
            for step in plan:
                used_pattern = step()
                if used_pattern:
                    break

            meta["invoked"] = used_pattern is not None
            meta["pattern"] = used_pattern
            meta["x"] = meta["center"][0]
            meta["y"] = meta["center"][1]
            return meta

        return self._call(
            _work,
            timeout=max(6.0, float(timeout) + 4.0),
            abort_event=abort_event,
        )

    def prepare_type_target(
        self,
        *,
        text: str,
        hwnd: int | None = None,
        snapshot_id: str | None = None,
        mark_id: int | None = None,
        name: str | None = None,
        exact_name: bool = False,
        automation_id: str | None = None,
        control_type: str | None = None,
        index: int = 0,
        clear: bool = False,
        enter: bool = False,
        method: str = "auto",
        verify_value: bool = False,
        timeout: float = 0.0,
        abort_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Attempt ValuePattern.SetValue (when safe/requested) or return live verified focus target for SendInput."""
        m = (method or "auto").strip().lower()
        if m not in ("auto", "value_pattern", "send_input"):
            raise UiaError(f"Invalid type_ui method={method!r}; expected auto|value_pattern|send_input")
        wait_deadline = time.monotonic() + max(0.0, min(float(timeout), 10.0))

        def _work(gate: _CallGate) -> dict[str, Any]:
            uia = self._uia_mod
            while True:
                self._check_cancel(gate, "type_ui search")
                try:
                    el, meta = self._resolve_target_in_mta(
                        gate,
                        hwnd=hwnd,
                        snapshot_id=snapshot_id,
                        mark_id=mark_id,
                        name=name,
                        exact_name=exact_name,
                        automation_id=automation_id,
                        control_type=control_type,
                        index=index,
                    )
                    break
                except UiaBlockedError:
                    raise
                except UiaError:
                    if mark_id is not None or time.monotonic() >= wait_deadline:
                        raise
                    time.sleep(0.12)

            if not meta["enabled"]:
                raise UiaError(f"Element {meta['name']!r} ({meta['control_type']}) is disabled")
            if verify_value and meta.get("is_password"):
                raise UiaError("Refusing type_ui(verify_value=True) on password field before typing")

            self._try_scroll_into_view(el, gate)
            self._check_cancel(gate, "type_ui dispatch")
            self._validate_hwnd_and_tracker(meta["hwnd"], expected_pid=meta["pid"])
            meta["is_text_input"] = meta["control_type_id"] in TEXT_INPUT_CONTROL_TYPES

            live_rid: tuple[int, ...] | None = None
            try:
                r = el.GetRuntimeId()
                if isinstance(r, (tuple, list)):
                    live_rid = tuple(int(x) for x in r)
            except Exception:
                pass
            meta["runtime_id"] = list(live_rid) if live_rid else None

            # Refresh coordinates after scroll
            live_rect = self._read_live_rect(el)
            win_rect = tuple(int(x) for x in win32gui.GetWindowRect(meta["hwnd"]))
            vbounds = _virtual_screen_bounds()
            vis_win = _clip_rect(win_rect, vbounds)
            clipped = _clip_rect(live_rect, vis_win) if (live_rect and vis_win) else None
            if clipped:
                meta["rect"] = list(live_rect)
                meta["center"] = [(clipped[0] + clipped[2]) // 2, (clipped[1] + clipped[3]) // 2]
                meta["has_visible_rect"] = True
            else:
                meta["has_visible_rect"] = False

            if m == "value_pattern" or (m == "auto" and clear and not enter):
                vp = None
                is_ro = False
                vp_err: Exception | None = None
                try:
                    pat = el.GetCurrentPattern(uia.UIA_ValuePatternId)
                    if pat:
                        vp = pat.QueryInterface(uia.IUIAutomationValuePattern)
                        if vp:
                            is_ro = bool(vp.CurrentIsReadOnly)
                except Exception as exc:
                    vp = None
                    vp_err = exc
                if vp is not None:
                    if is_ro:
                        if m == "value_pattern":
                            raise UiaError(f"Element {meta['name']!r} ValuePattern is read-only")
                    else:
                        gate.enter_side_effect("ValuePattern.SetValue")
                        try:
                            vp.SetValue(text)
                        except Exception as exc:
                            raise UiaOutcomeUnknownError(f"ValuePattern.SetValue failed after dispatch (outcome unknown): {exc}")
                        # Once SetValue succeeds, ALWAYS finish without falling back to SendInput (prevents double-write).
                        if not meta["is_password"]:
                            try:
                                cur_v = str(vp.CurrentValue or "")
                                if verify_value:
                                    cur_v = self._verified_edit_value(el, cur_v)
                                meta["current_value"] = cur_v
                                if cur_v != text:
                                    meta["value_normalized"] = True
                            except Exception:
                                meta["current_value"] = None
                        meta["typed_via"] = "ValuePattern"
                        meta["done"] = True
                        meta["needs_enter"] = bool(enter)
                        meta["x"] = meta["center"][0]
                        meta["y"] = meta["center"][1]
                        return meta
                elif m == "value_pattern":
                    detail = f": {vp_err}" if vp_err is not None else ""
                    raise UiaError(f"Element {meta['name']!r} does not support ValuePattern{detail}")

            # SendInput path requires fresh visible coordinates
            if not meta["has_visible_rect"]:
                raise UiaError(f"STALE_OR_OFFSCREEN_ELEMENT: {meta['name']!r} has no visible coordinates for typing")

            try:
                gate.enter_side_effect("SetFocus")
                el.SetFocus()
            except UiaError:
                raise
            except Exception:
                pass
            meta["typed_via"] = "SendInput"
            meta["done"] = False
            meta["needs_enter"] = bool(enter)
            meta["x"] = meta["center"][0]
            meta["y"] = meta["center"][1]
            return meta

        return self._call(
            _work,
            timeout=max(6.0, float(timeout) + 4.0),
            abort_event=abort_event,
        )

    def verify_focus_matches(
        self,
        *,
        hwnd: int,
        expected_pid: int,
        snapshot_id: str | None = None,
        mark_id: int | None = None,
        runtime_id: list[int] | None = None,
        control_type_id: int | None = None,
        abort_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Verify right before Ctrl+A/SendInput that active UIA focus is actually on the target control."""
        def _work(gate: _CallGate) -> dict[str, Any]:
            self._check_cancel(gate, "focus verification")
            self._validate_hwnd_and_tracker(hwnd, expected_pid=expected_pid)
            fg = int(win32gui.GetForegroundWindow())
            if fg != int(hwnd):
                return {"ok": False, "reason": f"foreground hwnd mismatch (expected {hwnd}, got {fg})"}
            focused = self._auto.GetFocusedElement()
            if not focused:
                return {"ok": False, "reason": "UIA GetFocusedElement returned NULL"}

            # 1. Compare against stored snapshot element if available
            if mark_id is not None:
                snap = self._find_snapshot(snapshot_id, hwnd=hwnd, require_explicit=True)
                se = snap.elements.get(int(mark_id))
                if se and se.com_el:
                    if self._is_focus_on_target(se.com_el, se.control_type_id):
                        return {"ok": True, "matched": "CompareElements"}

            # 2. Compare via RuntimeId (handles selector-resolved elements without snapshot)
            if runtime_id:
                want_rid = tuple(int(x) for x in runtime_id)
                try:
                    foc_rid = focused.GetRuntimeId()
                    if isinstance(foc_rid, (tuple, list)) and tuple(int(x) for x in foc_rid) == want_rid:
                        return {"ok": True, "matched": "RuntimeId"}
                    # Composite ComboBox inner Edit check (must be Edit, not drop-down button)
                    if control_type_id == 50003:
                        try:
                            foc_ct = int(focused.CurrentControlType)
                        except Exception:
                            foc_ct = 0
                        if foc_ct == 50004:  # Edit
                            parent = self._walker.GetParentElement(focused)
                            if parent:
                                prid = parent.GetRuntimeId()
                                if isinstance(prid, (tuple, list)) and tuple(int(x) for x in prid) == want_rid:
                                    return {"ok": True, "matched": "ParentEditRuntimeId"}
                except Exception:
                    pass

            try:
                foc_name = str(focused.CurrentName or "")[:60]
                foc_ct = CONTROL_TYPE_NAMES.get(int(focused.CurrentControlType), "unknown")
            except Exception:
                foc_name, foc_ct = "", "unknown"
            return {"ok": False, "reason": f"focus landed on {foc_ct}({foc_name!r}) instead of target"}

        return self._call(_work, timeout=3.0, abort_event=abort_event)

    def read_element_text(
        self,
        *,
        hwnd: int | None = None,
        snapshot_id: str | None = None,
        mark_id: int | None = None,
        name: str | None = None,
        exact_name: bool = False,
        automation_id: str | None = None,
        control_type: str | None = None,
        index: int = 0,
        abort_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Read non-password control text via ValuePattern or TextPattern (used by type_ui verify_value)."""
        def _work(gate: _CallGate) -> dict[str, Any]:
            el, meta = self._resolve_target_in_mta(
                gate,
                hwnd=hwnd,
                snapshot_id=snapshot_id,
                mark_id=mark_id,
                name=name,
                exact_name=exact_name,
                automation_id=automation_id,
                control_type=control_type,
                index=index,
                require_visible_rect=False,
            )
            if meta.get("is_password"):
                return {"ok": False, "is_password": True, "reason": "Refusing to read value of password field"}
            val, trunc = self._read_live_text_value(el, verify_edit_value=True)
            return {"ok": val is not None, "value": val, "truncated": trunc, "is_password": False, "name": meta.get("name")}

        return self._call(_work, timeout=3.0, abort_event=abort_event)

    def _document_text(self, el: Any, limit: int) -> str | None:
        uia = self._uia_mod
        try:
            pat = el.GetCurrentPattern(uia.UIA_TextPatternId)
            if pat:
                document = pat.QueryInterface(uia.IUIAutomationTextPattern).DocumentRange
                if document:
                    return document.GetText(limit)
        except Exception:
            pass
        return None

    def _verified_edit_value(self, el: Any, value: str) -> str:
        if not value.endswith("\r"):
            return value
        try:
            if not el.CurrentClassName.lower().startswith("richedit"):
                return value
        except Exception:
            return value
        # RichEdit can expose its final paragraph marker only through ValuePattern.
        # Read past the expected end, including when characters use two UTF-16 units.
        document = self._document_text(el, 2 * len(value) + 1)
        return document if document == value[:-1] else value

    def _read_live_text_value(self, el: Any, *, verify_edit_value: bool = False) -> tuple[str | None, bool]:
        """Read control text via ValuePattern first, then TextPattern (flags truncation if >4096 chars)."""
        uia = self._uia_mod
        v = self._safe_current_prop_ex(el, uia.UIA_ValueValuePropertyId)
        if isinstance(v, str):
            return (self._verified_edit_value(el, v) if verify_edit_value else v), False
        txt = self._document_text(el, 4097)
        if isinstance(txt, str):
            return txt[:4096], len(txt) > 4096
        return None, False

    def wait_or_assert_element(
        self,
        *,
        hwnd: int | None = None,
        snapshot_id: str | None = None,
        mark_id: int | None = None,
        name: str | None = None,
        exact_name: bool = False,
        automation_id: str | None = None,
        control_type: str | None = None,
        index: int = 0,
        expect: str = "exists",
        enabled: bool | None = None,
        selected: bool | None = None,
        toggle: str | None = None,
        value_equals: str | None = None,
        value_contains: str | None = None,
        timeout: float = 0.0,
        abort_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Speculative multi-action guard: wait for (or immediately assert) UI element presence/state."""
        exp = (expect or "exists").strip().lower()
        if exp not in ("exists", "gone"):
            raise UiaError(f"Invalid expect={expect!r}; expected exists|gone")
        tog_want = toggle.strip().lower() if isinstance(toggle, str) and toggle.strip() else None
        wait_deadline = time.monotonic() + max(0.0, min(float(timeout), 10.0))

        def _work(gate: _CallGate) -> dict[str, Any]:
            t0 = time.monotonic()
            uia = self._uia_mod
            last_reason = "not found"
            while True:
                self._check_cancel(gate, "wait_ui/assert_ui")
                found_el = None
                found_meta: dict[str, Any] | None = None
                definitively_absent = False
                try:
                    found_el, found_meta = self._resolve_target_in_mta(
                        gate,
                        hwnd=hwnd,
                        snapshot_id=snapshot_id,
                        mark_id=mark_id,
                        name=name,
                        exact_name=exact_name,
                        automation_id=automation_id,
                        control_type=control_type,
                        index=index,
                        require_visible_rect=False,
                    )
                except UiaBlockedError:
                    raise
                except UiaNotFoundError as nfe:
                    definitively_absent = True
                    last_reason = str(nfe)
                except UiaError as exc:
                    # Stale snapshot, truncated search, or missing window MUST NOT satisfy expect="gone"
                    if exp == "gone" and ("STALE_SNAPSHOT" in str(exc) or "CONFLICTING_TARGET" in str(exc)):
                        raise
                    last_reason = str(exc)

                if exp == "gone":
                    if definitively_absent:
                        return {"ok": True, "expect": "gone", "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                    if found_el is not None:
                        last_reason = f"element {found_meta.get('name') if found_meta else ''} still exists"
                else:
                    if found_el is not None and found_meta is not None:
                        cond_ok = True
                        if enabled is not None and bool(found_meta.get("enabled")) != bool(enabled):
                            cond_ok = False
                            last_reason = f"enabled={found_meta.get('enabled')} != {enabled}"
                        if cond_ok and selected is not None:
                            sel_v = self._safe_current_prop_ex(found_el, uia.UIA_SelectionItemIsSelectedPropertyId)
                            if not isinstance(sel_v, bool):
                                cond_ok = False
                                last_reason = "SelectionItem.IsSelected property unavailable on element"
                            elif sel_v != bool(selected):
                                cond_ok = False
                                last_reason = f"selected={sel_v} != {selected}"
                        if cond_ok and tog_want is not None:
                            ts = self._safe_current_prop_ex(found_el, uia.UIA_ToggleToggleStatePropertyId)
                            if not isinstance(ts, int) or ts not in (0, 1, 2):
                                cond_ok = False
                                last_reason = "Toggle.ToggleState property unavailable on element"
                            else:
                                ts_s = {0: "off", 1: "on", 2: "indeterminate"}[ts]
                                if ts_s != tog_want:
                                    cond_ok = False
                                    last_reason = f"toggle={ts_s!r} != {tog_want!r}"
                        if cond_ok and (value_equals is not None or value_contains is not None):
                            if found_meta.get("is_password"):
                                raise UiaError("Refusing value_equals/value_contains check on password field")
                            live_txt, live_trunc = self._read_live_text_value(found_el)
                            if live_txt is None:
                                cond_ok = False
                                last_reason = "ValuePattern/TextPattern text unavailable on element"
                            else:
                                if value_equals is not None:
                                    if live_trunc:
                                        cond_ok = False
                                        last_reason = "document exceeds 4096 chars; cannot confirm value_equals"
                                    elif live_txt != str(value_equals):
                                        cond_ok = False
                                        last_reason = f"value={live_txt[:80]!r} != {str(value_equals)[:80]!r}"
                                if cond_ok and value_contains is not None and str(value_contains) not in live_txt:
                                    cond_ok = False
                                    last_reason = (
                                        f"value (truncated at 4096 chars) does not contain {str(value_contains)[:80]!r}"
                                        if live_trunc
                                        else f"value={live_txt[:80]!r} does not contain {str(value_contains)[:80]!r}"
                                    )
                        if cond_ok:
                            found_meta["ok"] = True
                            found_meta["expect"] = "exists"
                            found_meta["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
                            return found_meta

                if time.monotonic() >= wait_deadline:
                    raise UiaError(f"UI condition ({exp}) failed after {int((time.monotonic() - t0) * 1000)}ms: {last_reason}")
                time.sleep(0.05)

        return self._call(_work, timeout=max(4.0, float(timeout) + 3.0), abort_event=abort_event)

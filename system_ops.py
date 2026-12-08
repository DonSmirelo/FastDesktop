"""FastDesktop v6.2 System Control Engine for Windows.

Design principles:
- Single-pass plan preparation & upfront validation (`prepare_system_plan` -> `execute_system_plan`)
  so no config drift or partial side-effects happen on invalid late steps.
- Strict JSON boolean parsing (`"false"` is rejected, never treated as True).
- Closed app allowlist from `apps.json` (no free `.exe` close, no arbitrary `args`/`project`/`snapshot_path`).
- Process identity pinning `(pid, create_time, exe, cmdline, session_id)` before `WM_CLOSE` and `force` kill,
  with HWND ownership re-verification right before `PostMessageW`.
- Before/after window diff for save-prompt detection (no false positives on existing palettes);
  clean split of `windows_closed`, `processes_exited`, `prompt_detected`, and `wait_windows_only` helpers.
- Chromium SNSS v1/v3/v4 parser matched against Chromium `session_service_commands.cc`
  (cid 0, 2, 5, 6, 7, 8, 9, 11, 12, 16, 17, 20, 24, 255) + 1-byte truncation check.
- Honest Chromium lock handling: live `Session_*` holds exclusive lock (Win32 error 32); `remember_tabs`
  never silently falls back to stale session files, and `close_and_remember_tabs` tracks ALL active profiles
  by their locked `Session_*`, closes Chrome gracefully, waits for handle release, then atomically saves
  verified fresh snapshots under `_SNAPSHOT_WRITE_LOCK` with collision-free history filenames.
- `restore_tabs` validates entire plan, profile, IDNA/unquote tracker guard, and UTF-16 `CreateProcessW`
  command-line limit (<= 30,000 code units) BEFORE spawning the first window.
- `ctypes.WinDLL(..., use_last_error=True)` everywhere so `ctypes.get_last_error()` reports true Win32 errors.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import dataclasses
import datetime as _dt
import hashlib
import json
import os
from runtime_paths import STATE_DIR
import pathlib
import re
import secrets
import struct
import subprocess
import threading
import time
import urllib.parse
from typing import Any, Callable

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore[assignment]

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_APPS_CONFIG = HERE / "apps.json"

MAX_SYSTEM_STEPS = 24
MAX_PRESET_DEPTH = 3
MAX_CMDLINE_UTF16_UNITS = 30000  # Win32 CreateProcessW hard limit is 32,767 incl. NUL

# Absolute hard-coded denylist: NEVER close even if force=True or apps.json is edited.
_NEVER_CLOSE_PROCS: frozenset[str] = frozenset({
    "csrss.exe",
    "dwm.exe",
    "explorer.exe",
    "lsass.exe",
    "services.exe",
    "smss.exe",
    "svchost.exe",
    "system",
    "system idle process",
    "wininit.exe",
    "winlogon.exe",
})

_PROTECTED_PROCS: frozenset[str] = frozenset({
    "antigravity.exe",
    "codex.exe",
})

_SAVE_PROMPT_HINTS: tuple[str, ...] = (
    "save",
    "unsaved",
    "сохран",
    "несохран",
    "изменен",
    "changes",
    "leave site",
    "покинуть сайт",
    "discard",
    "confirm",
    "подтверд",
)

_PROFILE_RE = re.compile(r"^[A-Za-z0-9 _-]{1,64}$")
_UE_MAP_RE = re.compile(r"^/Game/[A-Za-z0-9_/-]+(?:\.[A-Za-z0-9_-]+)?$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# Win32 constants
GENERIC_READ = 0x80000000
FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
INVALID_HANDLE_VALUE = wt.HANDLE(-1).value
ERROR_SHARING_VIOLATION = 32

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_DEFAULT_ERROR_MODE = 0x04000000

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010

WM_CLOSE = 0x0010
GW_OWNER = 4
GW_ENABLEDPOPUP = 6


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


_WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM) if os.name == "nt" else None

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
_user32 = ctypes.WinDLL("user32", use_last_error=True) if os.name == "nt" else None
_psapi = ctypes.WinDLL("psapi", use_last_error=True) if os.name == "nt" else None

if _kernel32 is not None:
    _kernel32.CreateFileW.argtypes = (
        wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE,
    )
    _kernel32.CreateFileW.restype = wt.HANDLE
    _kernel32.ReadFile.argtypes = (
        wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
    )
    _kernel32.ReadFile.restype = wt.BOOL
    _kernel32.CloseHandle.argtypes = (wt.HANDLE,)
    _kernel32.CloseHandle.restype = wt.BOOL
    _kernel32.CreateToolhelp32Snapshot.argtypes = (wt.DWORD, wt.DWORD)
    _kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    _kernel32.Process32FirstW.argtypes = (wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    _kernel32.Process32FirstW.restype = wt.BOOL
    _kernel32.Process32NextW.argtypes = (wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    _kernel32.Process32NextW.restype = wt.BOOL
    _kernel32.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    _kernel32.OpenProcess.restype = wt.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = (wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD))
    _kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    _kernel32.ProcessIdToSessionId.argtypes = (wt.DWORD, ctypes.POINTER(wt.DWORD))
    _kernel32.ProcessIdToSessionId.restype = wt.BOOL

if _psapi is not None:
    _psapi.GetProcessMemoryInfo.argtypes = (wt.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wt.DWORD)
    _psapi.GetProcessMemoryInfo.restype = wt.BOOL

if _user32 is not None:
    _user32.PostMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    _user32.PostMessageW.restype = wt.BOOL
    _user32.GetWindow.argtypes = (wt.HWND, wt.UINT)
    _user32.GetWindow.restype = wt.HWND
    _user32.IsWindowEnabled.argtypes = (wt.HWND,)
    _user32.IsWindowEnabled.restype = wt.BOOL
    _user32.IsWindowVisible.argtypes = (wt.HWND,)
    _user32.IsWindowVisible.restype = wt.BOOL
    _user32.GetWindowThreadProcessId.argtypes = (wt.HWND, ctypes.POINTER(wt.DWORD))
    _user32.GetWindowThreadProcessId.restype = wt.DWORD
    _user32.GetWindowTextLengthW.argtypes = (wt.HWND,)
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = (wt.HWND, wt.LPWSTR, ctypes.c_int)
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetClassNameW.argtypes = (wt.HWND, wt.LPWSTR, ctypes.c_int)
    _user32.GetClassNameW.restype = ctypes.c_int
    if _WNDENUMPROC is not None:
        _user32.EnumWindows.argtypes = (_WNDENUMPROC, wt.LPARAM)
        _user32.EnumWindows.restype = wt.BOOL


_CFG_LOCK = threading.Lock()
_CFG_CACHE: dict[str, tuple[int, dict[str, Any]]] = {}
_SNAPSHOT_WRITE_LOCK = threading.RLock()

VALID_OPS = frozenset({
    "open",
    "close",
    "remember_tabs",
    "close_and_remember_tabs",
    "restore_tabs",
    "status",
    "wait",
    "preset",
})


class PlanValidationError(ValueError):
    """Raised during upfront plan validation before any side effects occur."""


def _norm_key(text: str) -> str:
    s = (text or "").strip().lower().replace("ё", "е")
    return re.sub(r"\s+", " ", s)


def _strict_bool(val: Any, field_name: str, default: bool = False) -> bool:
    """Strictly require JSON boolean (reject string 'false' or numbers)."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    raise PlanValidationError(f"INVALID_BOOL: field '{field_name}' must be boolean true/false, got {val!r}")


def _strict_float(val: Any, field_name: str, default: float, lo: float, hi: float) -> float:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise PlanValidationError(f"INVALID_NUMBER: field '{field_name}' must be a number, got {val!r}")
    f = float(val)
    if f < lo or f > hi:
        raise PlanValidationError(f"OUT_OF_RANGE: field '{field_name}'={f} outside [{lo}, {hi}]")
    return f


def _strict_int(val: Any, field_name: str, default: int, lo: int, hi: int) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise PlanValidationError(f"INVALID_INT: field '{field_name}' must be integer, got {val!r}")
    if val < lo or val > hi:
        raise PlanValidationError(f"OUT_OF_RANGE: field '{field_name}'={val} outside [{lo}, {hi}]")
    return val


def _protected_title_terms() -> tuple[str, ...]:
    raw = os.environ.get("FASTDESKTOP_PROTECTED_TITLES", "")
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


def is_forbidden_tracker(text: str | None) -> bool:
    """Return True if text/URL matches a user-configured FASTDESKTOP_PROTECTED_TITLES entry."""
    terms = _protected_title_terms()
    if not terms or not text:
        return False
    raw = str(text)
    candidates = [raw]
    try:
        unq1 = urllib.parse.unquote(raw)
        candidates.append(unq1)
        unq2 = urllib.parse.unquote(unq1)
        candidates.append(unq2)
    except Exception:
        pass
    for c in list(candidates):
        try:
            sp = urllib.parse.urlsplit(c)
            host = (sp.hostname or "").strip()
            if host:
                candidates.append(host)
                try:
                    candidates.append(host.encode("ascii").decode("idna"))
                except Exception:
                    pass
                try:
                    candidates.append(host.encode("idna").decode("ascii"))
                except Exception:
                    pass
        except Exception:
            pass
    for c in candidates:
        low = c.lower()
        if any(t in low for t in terms):
            return True
    return False


def _validate_http_url(raw_url: str) -> tuple[str | None, str | None]:
    """Validate and normalize an HTTP/HTTPS URL. Returns (clean_url, rejection_reason)."""
    if not isinstance(raw_url, str):
        return None, "non_string"
    u = raw_url.strip()
    if not u:
        return None, "empty"
    if _CTRL_CHARS_RE.search(u):
        return None, "control_chars"
    if u.startswith("-"):
        return None, "flag_like"
    if is_forbidden_tracker(u):
        return None, "forbidden_tracker"
    try:
        sp = urllib.parse.urlsplit(u)
    except ValueError:
        return None, "invalid_url"
    scheme = (sp.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None, "non_http"
    host = sp.hostname or ""
    if not host:
        return None, "missing_host"
    if is_forbidden_tracker(host):
        return None, "forbidden_tracker"
    return u, None


def _cmdline_utf16_units(cmd: list[str]) -> int:
    """Exact UTF-16 code units (including NUL terminator) for Windows CreateProcessW."""
    line = subprocess.list2cmdline(cmd)
    return (len(line.encode("utf-16-le")) // 2) + 1


# ==============================================================================
# Apps Registry Loader
# ==============================================================================
def load_apps_config(config_path: pathlib.Path | str | None = None) -> dict[str, Any]:
    """Load `apps.json` with mtime-based hot-reload cache."""
    p = pathlib.Path(config_path) if config_path else DEFAULT_APPS_CONFIG
    key = str(p.resolve())
    st = p.stat()
    mtime_ns = int(st.st_mtime_ns)
    with _CFG_LOCK:
        cached = _CFG_CACHE.get(key)
        if cached and cached[0] == mtime_ns:
            return cached[1]
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("apps"), dict):
        raise ValueError(f"Invalid apps.json schema in {p}")
    alias_map: dict[str, str] = {}
    for app_id, entry in data["apps"].items():
        if not isinstance(entry, dict):
            continue
        alias_map[_norm_key(app_id)] = app_id
        for al in entry.get("aliases") or []:
            na = _norm_key(str(al))
            if na and na not in alias_map:
                alias_map[na] = app_id
    data["_alias_map"] = alias_map
    data["_config_path"] = key
    with _CFG_LOCK:
        _CFG_CACHE[key] = (mtime_ns, data)
    return data


def resolve_app(target: str, cfg: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve exact app_id or normalized alias from apps.json (closed allowlist)."""
    nk = _norm_key(target)
    if not nk:
        return None, None
    app_id = (cfg.get("_alias_map") or {}).get(nk)
    if app_id and app_id in cfg.get("apps", {}):
        return app_id, cfg["apps"][app_id]
    return None, None


def _snapshot_path_for(app_id: str, app_cfg: dict[str, Any], profile: str, cfg: dict[str, Any]) -> pathlib.Path:
    """Compute collision-free config-owned snapshot path strictly inside the allowed snapshots directory."""
    snaps = cfg.get("snapshots") or {}
    allowed_dir = pathlib.Path(snaps.get("dir") or STATE_DIR).resolve()
    default_prof = str(app_cfg.get("default_profile") or "Default")
    if profile == default_prof and app_cfg.get("snapshot_path"):
        cand = pathlib.Path(app_cfg["snapshot_path"]).resolve()
    else:
        safe_prof = re.sub(r"[^A-Za-z0-9_-]+", "_", profile).strip("_") or "default"
        prof_hash = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:8]
        cand = (allowed_dir / f"saved-{app_id}-{safe_prof.lower()}-{prof_hash}-tabs.json").resolve()
    try:
        cand.relative_to(allowed_dir)
    except ValueError as exc:
        raise PlanValidationError(f"SNAPSHOT_PATH_OUTSIDE_DIR: {cand} not under {allowed_dir}") from exc
    return cand


def _validate_chromium_profile(app_cfg: dict[str, Any], profile: str) -> pathlib.Path:
    if not _PROFILE_RE.fullmatch(profile) or ".." in profile:
        raise PlanValidationError(f"INVALID_PROFILE: {profile!r}")
    udd_raw = app_cfg.get("user_data_dir")
    if not udd_raw:
        raise PlanValidationError("MISSING_APP_CONFIG_FIELD: Chromium app requires 'user_data_dir' in apps.json")
    udd = pathlib.Path(str(udd_raw)).resolve()
    prof_dir = (udd / profile).resolve()
    try:
        prof_dir.relative_to(udd)
    except ValueError as exc:
        raise PlanValidationError(f"INVALID_PROFILE_PATH: {profile!r}") from exc
    if not prof_dir.is_dir():
        raise PlanValidationError(f"PROFILE_NOT_FOUND: {prof_dir}")
    return prof_dir


# ==============================================================================
# Atomic File I/O & Win32 Shared Read (true GetLastError via use_last_error=True)
# ==============================================================================
class SharedReadError(OSError):
    def __init__(self, path: pathlib.Path, winerror: int, message: str) -> None:
        super().__init__(message)
        self.path = path
        self.winerror = winerror


def probe_file_lock_win32(path: pathlib.Path) -> tuple[bool, int]:
    """Check whether `path` is readable right now. Returns (readable, winerror)."""
    if _kernel32 is None or os.name != "nt":
        return path.is_file(), 0
    h = _kernel32.CreateFileW(
        str(path),
        GENERIC_READ,
        FILE_SHARE_ALL,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if not h or h == INVALID_HANDLE_VALUE:
        return False, int(ctypes.get_last_error())
    _kernel32.CloseHandle(h)
    return True, 0


def read_file_shared(path: pathlib.Path) -> bytes:
    """Read a file on Windows using FILE_SHARE_READ|WRITE|DELETE with accurate Win32 error codes."""
    if _kernel32 is None or os.name != "nt":
        return path.read_bytes()
    h = _kernel32.CreateFileW(
        str(path),
        GENERIC_READ,
        FILE_SHARE_ALL,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if not h or h == INVALID_HANDLE_VALUE:
        err = int(ctypes.get_last_error())
        raise SharedReadError(path, err, f"CreateFileW failed for {path.name} (winerr={err})")
    chunks: list[bytes] = []
    buf = ctypes.create_string_buffer(65536)
    read_n = wt.DWORD(0)
    try:
        while True:
            ok = _kernel32.ReadFile(h, buf, 65536, ctypes.byref(read_n), None)
            if not ok:
                err = int(ctypes.get_last_error())
                raise SharedReadError(path, err, f"ReadFile failed for {path.name} (winerr={err})")
            n = int(read_n.value)
            if n == 0:
                break
            chunks.append(buf.raw[:n])
    finally:
        _kernel32.CloseHandle(h)
    return b"".join(chunks)


def atomic_write_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    """Serialized atomic JSON write (fsync + os.replace + read-back verification)."""
    with _SNAPSHOT_WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(3)}.tmp")
        raw = json.dumps(data, ensure_ascii=False, indent=2)
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        verified = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(verified, dict) or verified.get("count") != data.get("count"):
            raise IOError(f"Atomic JSON verification failed for {path}")


# ==============================================================================
# Chromium SNSS Session Parser (Chromium session_service_commands.cc accurate)
# ==============================================================================
def _align4(n: int) -> int:
    return (4 - (n % 4)) % 4


def _session_numeric_id(path: pathlib.Path) -> int:
    tail = path.name.partition("_")[2]
    return int(tail) if tail.isdigit() else -1


def parse_snss_bytes(raw: bytes) -> dict[str, Any]:
    """Parse Chromium `Session_*` SNSS v1/v3/v4 binary stream into active windows & ordered tabs.

    Command IDs verified against Chromium `components/sessions/core/session_service_commands.cc`:
      0  kCommandSetTabWindow                (window_id:i32, tab_id:i32)
      2  kCommandSetTabIndexInWindow         (tab_id:i32, index:i32)
      5  kCommandTabNavigationPathPrunedFromBack  (tab_id:i32, index:i32)
      6  kCommandUpdateTabNavigation         (Pickle: tab_id, nav_index, url, title, ...)
      7  kCommandSetSelectedNavigationIndex  (tab_id:i32, index:i32)
      8  kCommandSetSelectedTabInIndex       (window_id:i32, index:i32)
      9  kCommandSetWindowType               (window_id:i32, type:i32)
     11  kCommandTabNavigationPathPrunedFromFront (tab_id:i32, count:i32)
     12  kCommandSetPinnedState              (tab_id:i32, pinned:u8)
     16  kCommandTabClosed                   (tab_id:i32, close_time:i64)
     17  kCommandWindowClosed                (window_id:i32, close_time:i64)
     20  kCommandSetActiveWindow             (window_id:i32)
     24  kCommandTabNavigationPathPruned     (tab_id:i32, index:i32, count:i32)
    255  kCommandStorageBackendMarker        (0 bytes, marks initial state snapshot in v3/v4)
    """
    if len(raw) < 8 or raw[:4] != b"SNSS":
        raise ValueError("Invalid SNSS header (expected 'SNSS' magic)")
    version = struct.unpack_from("<I", raw, 4)[0]
    if version == 4:
        raise ValueError("SNSS_V4_ENCRYPTED_UNSUPPORTED: encrypted SNSS v4 stream cannot be parsed as plaintext")
    if version not in (1, 3):
        raise ValueError(f"Unsupported SNSS version: {version}")

    pos = 8
    total_len = len(raw)
    tabs_navs: dict[int, dict[int, tuple[str, str]]] = {}
    tab_window: dict[int, int] = {}
    tab_index: dict[int, int] = {}
    tab_selected_nav: dict[int, int] = {}
    tab_pinned: dict[int, bool] = {}
    window_type: dict[int, int] = {}
    window_selected_tab: dict[int, int] = {}
    closed_tabs: set[int] = set()
    closed_windows: set[int] = set()
    active_window: int | None = None
    has_initial_marker = False
    commands_parsed = 0
    truncated_tail = False

    while pos + 2 <= total_len:
        sz = struct.unpack_from("<H", raw, pos)[0]
        pos += 2
        if sz == 0:
            truncated_tail = True
            break
        if pos + sz > total_len:
            truncated_tail = True
            break
        cid = raw[pos]
        data = raw[pos + 1 : pos + sz]
        pos += sz
        commands_parsed += 1

        if cid == 0 and len(data) >= 8:
            w_id, t_id = struct.unpack_from("<ii", data, 0)
            tab_window[t_id] = w_id
            closed_tabs.discard(t_id)
            closed_windows.discard(w_id)
        elif cid == 2 and len(data) >= 8:
            t_id, idx = struct.unpack_from("<ii", data, 0)
            tab_index[t_id] = idx
        elif cid == 5 and len(data) >= 8:
            # kCommandTabNavigationPathPrunedFromBack: drop nav_idx >= index
            t_id, idx = struct.unpack_from("<ii", data, 0)
            navs = tabs_navs.get(t_id)
            if navs is not None:
                for k in [k for k in navs if k >= idx]:
                    del navs[k]
                if t_id in tab_selected_nav and tab_selected_nav[t_id] >= idx:
                    tab_selected_nav[t_id] = max(0, idx - 1)
        elif cid == 6 and len(data) >= 16:
            try:
                p_size = struct.unpack_from("<I", data, 0)[0]
                p_end = min(len(data), 4 + p_size)
                off = 4
                if off + 12 > p_end:
                    continue
                t_id, nav_idx = struct.unpack_from("<ii", data, off)
                off += 8
                u_len = struct.unpack_from("<I", data, off)[0]
                off += 4
                if off + u_len > p_end:
                    continue
                url = data[off : off + u_len].decode("utf-8", "replace")
                off += u_len + _align4(u_len)
                title = ""
                if off + 4 <= p_end:
                    t_chars = struct.unpack_from("<I", data, off)[0]
                    off += 4
                    t_bytes = t_chars * 2
                    if off + t_bytes <= p_end:
                        title = data[off : off + t_bytes].decode("utf-16-le", "replace")
                tabs_navs.setdefault(t_id, {})[nav_idx] = (title, url)
                closed_tabs.discard(t_id)
            except Exception:
                continue
        elif cid == 7 and len(data) >= 8:
            t_id, idx = struct.unpack_from("<ii", data, 0)
            tab_selected_nav[t_id] = idx
        elif cid == 8 and len(data) >= 8:
            w_id, idx = struct.unpack_from("<ii", data, 0)
            window_selected_tab[w_id] = idx
        elif cid == 9 and len(data) >= 8:
            # kCommandSetWindowType: (window_id, type)
            w_id, w_type = struct.unpack_from("<ii", data, 0)
            window_type[w_id] = w_type
        elif cid == 11 and len(data) >= 8:
            # kCommandTabNavigationPathPrunedFromFront: drop first `count` entries
            t_id, count = struct.unpack_from("<ii", data, 0)
            navs = tabs_navs.get(t_id)
            if navs is not None and count > 0:
                tabs_navs[t_id] = {k - count: v for k, v in navs.items() if k >= count}
                if t_id in tab_selected_nav:
                    tab_selected_nav[t_id] = max(0, tab_selected_nav[t_id] - count)
        elif cid == 12 and len(data) >= 5:
            t_id = struct.unpack_from("<i", data, 0)[0]
            tab_pinned[t_id] = bool(data[4])
        elif cid == 16 and len(data) >= 4:
            t_id = struct.unpack_from("<i", data, 0)[0]
            closed_tabs.add(t_id)
        elif cid == 17 and len(data) >= 4:
            w_id = struct.unpack_from("<i", data, 0)[0]
            closed_windows.add(w_id)
        elif cid == 20 and len(data) >= 4:
            # kCommandSetActiveWindow
            active_window = struct.unpack_from("<i", data, 0)[0]
        elif cid == 24 and len(data) >= 12:
            # kCommandTabNavigationPathPruned: (tab_id, index, count)
            t_id, idx, count = struct.unpack_from("<iii", data, 0)
            navs = tabs_navs.get(t_id)
            if navs is not None and count > 0:
                new_navs: dict[int, tuple[str, str]] = {}
                for k, v in navs.items():
                    if k < idx:
                        new_navs[k] = v
                    elif k >= idx + count:
                        new_navs[k - count] = v
                tabs_navs[t_id] = new_navs
                if t_id in tab_selected_nav:
                    cur = tab_selected_nav[t_id]
                    if cur >= idx + count:
                        tab_selected_nav[t_id] = cur - count
                    elif cur >= idx:
                        tab_selected_nav[t_id] = max(0, idx - 1)
        elif cid == 255:
            has_initial_marker = True

    # Catch trailing 1-byte truncation as well!
    if pos != total_len:
        truncated_tail = True

    out_tabs: list[dict[str, Any]] = []
    for tid, navs in tabs_navs.items():
        if tid in closed_tabs or not navs:
            continue
        wid = tab_window.get(tid)
        if wid is None or wid in closed_windows:
            continue
        # Skip devtools windows (type == 3)
        if window_type.get(wid, 0) == 3:
            continue
        sidx = tab_selected_nav.get(tid)
        if sidx is not None and sidx in navs:
            title, url = navs[sidx]
        else:
            title, url = navs[max(navs.keys())]
        if not url:
            continue
        out_tabs.append({
            "window_id": wid,
            "index": tab_index.get(tid, 9999),
            "pinned": bool(tab_pinned.get(tid, False)),
            "title": title,
            "url": url,
        })

    out_tabs.sort(key=lambda t: (t["window_id"], t["index"], t["url"]))
    return {
        "snss_version": version,
        "has_initial_marker": has_initial_marker,
        "commands_parsed": commands_parsed,
        "truncated_tail": truncated_tail,
        "active_window": active_window,
        "window_count": len({t["window_id"] for t in out_tabs}),
        "tabs": out_tabs,
    }


# ==============================================================================
# Process Identity Pinning & Window Inspection
# ==============================================================================
@dataclasses.dataclass(frozen=True)
class PinnedProcess:
    pid: int
    create_time: float
    name: str
    exe_path: str


def _current_session_id() -> int | None:
    if _kernel32 is None or os.name != "nt":
        return None
    sid = wt.DWORD(0)
    if _kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
        return int(sid.value)
    return None


def _pid_session_id(pid: int) -> int | None:
    if _kernel32 is None or os.name != "nt":
        return None
    sid = wt.DWORD(0)
    if _kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid)):
        return int(sid.value)
    return None


def _snapshot_processes_win32() -> list[tuple[int, int, str]]:
    """Fast (~5ms) Win32 process enumeration returning (pid, ppid, exe_name)."""
    if _kernel32 is None or os.name != "nt":
        out: list[tuple[int, int, str]] = []
        if psutil is not None:
            for p in psutil.process_iter(["pid", "ppid", "name"]):
                try:
                    out.append((int(p.info["pid"]), int(p.info.get("ppid") or 0), str(p.info.get("name") or "")))
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        return out
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return []
    out = []
    pe = _PROCESSENTRY32W()
    pe.dwSize = ctypes.sizeof(pe)
    try:
        if _kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                out.append((int(pe.th32ProcessID), int(pe.th32ParentProcessID), str(pe.szExeFile)))
                if not _kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        _kernel32.CloseHandle(snap)
    return out


def _process_rss_win32(pid: int) -> int:
    if _kernel32 is None or _psapi is None or os.name != "nt":
        if psutil is not None:
            try:
                return int(psutil.Process(pid).memory_info().rss)
            except Exception:
                return 0
        return 0
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return 0
    try:
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        if _psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return int(pmc.WorkingSetSize)
    finally:
        _kernel32.CloseHandle(h)
    return 0


def _process_exe_path_win32(pid: int) -> str:
    if _kernel32 is None or os.name != "nt":
        return ""
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        sz = wt.DWORD(1024)
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
            return buf.value
        return ""
    finally:
        _kernel32.CloseHandle(h)


def _own_and_ancestor_pids() -> set[int]:
    my_pid = os.getpid()
    pids = {my_pid}
    parent_map = {pid: ppid for pid, ppid, _ in _snapshot_processes_win32()}
    cur = my_pid
    for _ in range(16):
        par = parent_map.get(cur)
        if not par or par in pids:
            break
        pids.add(par)
        cur = par
    return pids


def _pin_app_processes(app_cfg: dict[str, Any]) -> list[PinnedProcess]:
    pinned, _unverified = _pin_app_processes_detailed(app_cfg)
    return pinned


def _pin_app_processes_detailed(app_cfg: dict[str, Any]) -> tuple[list[PinnedProcess], int]:
    """Identify matching processes for `app_cfg` fail-closed.

    Returns (pinned_list, unverified_count) where unverified_count > 0 means processes with matching
    name exist (or current Windows session could not be determined) so callers must NOT report already_closed=True.
    """
    pnames = {n.lower() for n in (app_cfg.get("process_names") or [])}
    if not pnames:
        return [], 0
    all_procs = _snapshot_processes_win32()
    my_sid = _current_session_id()
    if os.name == "nt" and my_sid is None:
        # Fail closed: report unverified so close never claims already_closed=True
        matching_name = sum(1 for _pid, _ppid, name in all_procs if name.lower() in pnames)
        return [], max(1, matching_name)
    protected_pids = _own_and_ancestor_pids()
    expected_exe = os.path.normcase(os.path.normpath(str(app_cfg.get("exe") or ""))) if app_cfg.get("exe") else ""
    cmd_filters = [c.lower() for c in (app_cfg.get("cmdline_contains") or []) if c]

    pinned: list[PinnedProcess] = []
    unverified = 0
    for pid, _ppid, name in all_procs:
        if pid in protected_pids:
            continue
        if name.lower() not in pnames:
            continue
        if my_sid is not None:
            psid = _pid_session_id(pid)
            if psid is None:
                unverified += 1
                continue
            if psid != my_sid:
                continue

        exe_actual = _process_exe_path_win32(pid)
        if expected_exe:
            if not exe_actual:
                unverified += 1
                continue
            if os.path.normcase(os.path.normpath(exe_actual)) != expected_exe:
                exp_parent = os.path.normcase(os.path.normpath(str(pathlib.Path(expected_exe).parent)))
                act_norm = os.path.normcase(os.path.normpath(exe_actual))
                if not act_norm.startswith(exp_parent + os.sep):
                    continue

        ctime = 0.0
        if cmd_filters and psutil is None:
            unverified += 1
            continue
        if psutil is not None:
            try:
                proc = psutil.Process(pid)
                ctime = float(proc.create_time())
                if cmd_filters:
                    cmdline_str = " ".join(proc.cmdline()).lower()
                    if not all(cf in cmdline_str for cf in cmd_filters):
                        continue
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                unverified += 1
                continue
        pinned.append(PinnedProcess(pid=pid, create_time=ctime, name=name, exe_path=exe_actual))
    return pinned, unverified


def _is_pinned_alive(pp: PinnedProcess) -> bool:
    """Verify that the EXACT pinned process (same PID AND create_time) is still alive."""
    if psutil is None:
        return any(pid == pp.pid for pid, _, _ in _snapshot_processes_win32())
    try:
        p = psutil.Process(pp.pid)
        if not p.is_running():
            return False
        if pp.create_time > 0 and abs(float(p.create_time()) - pp.create_time) > 0.5:
            return False
        return True
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _windows_for_pids(pids: set[int], window_class: str | None = None) -> list[dict[str, Any]]:
    if _user32 is None or _WNDENUMPROC is None or not pids:
        return []
    wins: list[dict[str, Any]] = []
    cls_buf = ctypes.create_unicode_buffer(256)

    def cb(hwnd: int, _lparam: int) -> bool:
        try:
            wpid_dw = wt.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid_dw))
            wpid = int(wpid_dw.value)
            if wpid not in pids:
                return True
            visible = bool(_user32.IsWindowVisible(hwnd))
            clen = _user32.GetClassNameW(hwnd, cls_buf, 256)
            cls = cls_buf.value[:clen] if clen > 0 else ""
            tlen = _user32.GetWindowTextLengthW(hwnd)
            if tlen > 0:
                tbuf = ctypes.create_unicode_buffer(min(tlen + 1, 512))
                _user32.GetWindowTextW(hwnd, tbuf, len(tbuf))
                title = tbuf.value
            else:
                title = ""
            owner = int(_user32.GetWindow(hwnd, GW_OWNER) or 0)
            enabled = bool(_user32.IsWindowEnabled(hwnd))
            popup = int(_user32.GetWindow(hwnd, GW_ENABLEDPOPUP) or 0)
            wins.append({
                "hwnd": int(hwnd),
                "pid": wpid,
                "visible": visible,
                "class": cls,
                "title": title,
                "owner": owner,
                "enabled": enabled,
                "enabled_popup": popup if popup and popup != int(hwnd) else 0,
            })
        except Exception:
            pass
        return True

    _user32.EnumWindows(_WNDENUMPROC(cb), 0)
    if window_class:
        cls_low = window_class.lower()
        preferred = [w for w in wins if w["visible"] and w["class"].lower() == cls_low]
        if preferred:
            return preferred
    return wins


def _detect_new_save_prompts(
    alive_pids: set[int],
    before_hwnds: set[int],
    signaled_hwnds: set[int],
    before_enabled: dict[int, bool],
) -> list[dict[str, Any]]:
    """Detect NEW modal/save prompts that appeared AFTER WM_CLOSE (avoids false positives on tool palettes)."""
    wins = _windows_for_pids(alive_pids)
    prompts: list[dict[str, Any]] = []
    seen: set[int] = set()
    for w in wins:
        if not w["visible"]:
            continue
        hwnd = w["hwnd"]
        is_new = hwnd not in before_hwnds
        became_disabled = (hwnd in signaled_hwnds) and before_enabled.get(hwnd, True) and (not w["enabled"])
        has_new_popup = bool(w["enabled_popup"]) and (w["enabled_popup"] not in before_hwnds)
        t_low = (w["title"] or "").lower()
        has_hint = any(h in t_low for h in _SAVE_PROMPT_HINTS)

        is_new_modal_child = is_new and (
            w["class"] == "#32770"
            or (w["owner"] in signaled_hwnds)
            or has_hint
        )
        if became_disabled or has_new_popup or is_new_modal_child:
            if hwnd not in seen:
                seen.add(hwnd)
                prompts.append({
                    "hwnd": hwnd,
                    "pid": w["pid"],
                    "title": w["title"],
                    "class": w["class"],
                    "is_new_window": is_new,
                    "became_disabled": became_disabled,
                    "new_popup_hwnd": w["enabled_popup"] if has_new_popup else 0,
                })
    return prompts


_ENV_VAR_REF_RE = re.compile(r"%([^%]+)%")


def _read_winreg_env(root: Any, subkey: str) -> dict[str, tuple[str, int]]:
    """Read Windows registry environment key read-only; returns {name: (value, reg_type)}."""
    out: dict[str, tuple[str, int]] = {}
    if winreg is None:
        return out
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as k:
            idx = 0
            while True:
                try:
                    name, val, vtype = winreg.EnumValue(k, idx)
                except OSError:
                    break
                idx += 1
                if isinstance(name, str) and name and isinstance(val, str):
                    out[name] = (val, int(vtype))
    except OSError:
        pass
    return out


def _expand_env_refs(val: str, lookup_upper: dict[str, str]) -> str:
    def _repl(m: re.Match[str]) -> str:
        ref = m.group(1).upper()
        return lookup_upper.get(ref, m.group(0))
    res = _ENV_VAR_REF_RE.sub(_repl, val)
    return os.path.expandvars(res)


def _merge_path_segments(*path_strings: str) -> str:
    seen: set[str] = set()
    merged: list[str] = []
    for ps in path_strings:
        if not ps:
            continue
        for seg in ps.split(";"):
            s = seg.strip()
            if not s:
                continue
            key = s.rstrip("\\/").lower()
            if key not in seen:
                seen.add(key)
                merged.append(s)
    return ";".join(merged)


# ==============================================================================
# v7.3: Cooperative Esc / abort for system_run (checked between steps and inside polling loops)
# ==============================================================================
_EXEC_CTX = threading.local()


class SystemAbort(Exception):
    """Raised inside a system_run step when the user pressed physical Esc (abort_event set)."""


def _active_abort_event() -> threading.Event | None:
    return getattr(_EXEC_CTX, "abort_event", None)


def _abort_requested() -> bool:
    ev = _active_abort_event()
    return bool(ev is not None and ev.is_set())


def _abortable_sleep(sec: float) -> None:
    """Sleep that wakes instantly on Esc and raises SystemAbort (never proceeds to force-kill/next step)."""
    ev = _active_abort_event()
    if ev is None:
        time.sleep(max(0.0, float(sec)))
        return
    if ev.wait(timeout=max(0.0, float(sec))):
        raise SystemAbort("ABORTED_BY_USER_ESC")


def build_fresh_windows_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build a fresh process environment by merging current os.environ with live HKLM + HKCU registry env.

    Ensures apps launched by a long-lived daemon always inherit newly added User/System env vars
    (such as UNSLOTH_HOME, HF_HOME, PATH updates) without requiring a daemon restart.
    """
    env_map: dict[str, str] = {}
    upper_to_name: dict[str, str] = {}

    def _put(name: str, val: str) -> None:
        up = name.upper()
        prev = upper_to_name.get(up)
        if prev is not None and prev != name:
            env_map.pop(prev, None)
        upper_to_name[up] = name
        env_map[name] = val

    for k, v in os.environ.items():
        _put(k, v)

    cur_path = env_map.get(upper_to_name.get("PATH", "PATH"), "")
    if winreg is not None:
        sys_raw = _read_winreg_env(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")
        usr_raw = _read_winreg_env(winreg.HKEY_CURRENT_USER, r"Environment")

        # Build lookup for REG_EXPAND_SZ resolution (non-PATH first)
        lookup_up = {k.upper(): v for k, v in env_map.items()}
        for src in (sys_raw, usr_raw):
            for name, (val, _vtype) in src.items():
                if name.upper() != "PATH":
                    lookup_up[name.upper()] = val

        sys_path = ""
        usr_path = ""
        for is_usr, src in ((False, sys_raw), (True, usr_raw)):
            for name, (val, vtype) in src.items():
                resolved = _expand_env_refs(val, lookup_up) if vtype == getattr(winreg, "REG_EXPAND_SZ", 2) else val
                if name.upper() == "PATH":
                    if is_usr:
                        usr_path = resolved
                    else:
                        sys_path = resolved
                else:
                    _put(name, resolved)
                    lookup_up[name.upper()] = resolved

        if sys_path or usr_path:
            _put(upper_to_name.get("PATH", "PATH"), _merge_path_segments(sys_path, usr_path, cur_path))

    if extra_env:
        for k, v in extra_env.items():
            ks = str(k)
            vs = str(v)
            if not ks or "=" in ks or "\x00" in ks or "\x00" in vs:
                raise ValueError(f"Invalid environment entry: {ks!r}")
            _put(ks, vs)
    return env_map


def _launch_detached(
    cmd: list[str],
    cwd: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.Popen[Any], bool, str | None]:
    """Launch an external GUI app detached with fresh registry env; returns (proc, detached_from_job, breakaway_error)."""
    flags_primary = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB | CREATE_DEFAULT_ERROR_MODE
    flags_fallback = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_DEFAULT_ERROR_MODE
    kwargs: dict[str, Any] = {
        "cwd": cwd or None,
        "env": build_fresh_windows_env(extra_env=extra_env),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    try:
        return subprocess.Popen(cmd, creationflags=flags_primary, **kwargs), True, None
    except OSError as exc:
        return subprocess.Popen(cmd, creationflags=flags_fallback, **kwargs), False, str(exc)


def _resolve_verified_ue_map(app_cfg: dict[str, Any], map_spec: str) -> tuple[str, pathlib.Path]:
    """Resolve and strictly validate a UE5 `/Game/...` map path inside `<ProjectDir>/Content`."""
    ms = str(map_spec or "").strip()
    if not ms or ms.startswith("-") or _CTRL_CHARS_RE.search(ms):
        raise PlanValidationError(f"INVALID_MAP_SPEC: {map_spec!r}")
    maps_dict = app_cfg.get("maps") or {}
    resolved = maps_dict.get(_norm_key(ms)) or maps_dict.get(ms) or ms
    if not _UE_MAP_RE.fullmatch(resolved) or ".." in resolved:
        raise PlanValidationError(f"INVALID_UE_MAP_PATH: {resolved!r} (must be canonical /Game/... path)")
    proj_raw = app_cfg.get("project")
    if not proj_raw:
        raise PlanValidationError("MISSING_APP_CONFIG_FIELD: 'map' requires 'project' in apps.json")
    proj = pathlib.Path(str(proj_raw)).resolve()
    content_root = (proj.parent / "Content").resolve()
    rel = resolved[len("/Game/"):]
    parts = rel.split("/")
    if "." in parts[-1]:
        parts[-1] = parts[-1].split(".", 1)[0]
    umap = (content_root.joinpath(*parts)).with_suffix(".umap").resolve()
    try:
        umap.relative_to(content_root)
    except ValueError as exc:
        raise PlanValidationError(f"MAP_OUTSIDE_CONTENT: {resolved!r}") from exc
    if not umap.is_file():
        raise PlanValidationError(f"MAP_NOT_FOUND: {umap}")
    return resolved, umap


# ==============================================================================
# Chromium Active Profile & Session Helpers
# ==============================================================================
def _find_chromium_profiles_with_sessions(app_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Inspect all profiles in Chromium User Data and detect which have locked (active) Session_* files."""
    udd_raw = app_cfg.get("user_data_dir")
    if not udd_raw:
        return []
    udd = pathlib.Path(str(udd_raw))
    if not udd.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for d in sorted(udd.iterdir()):
        if not d.is_dir() or not _PROFILE_RE.fullmatch(d.name):
            continue
        sdir = d / "Sessions"
        if not sdir.is_dir():
            continue
        sfiles = sorted(
            (p for p in sdir.glob("Session_*") if p.is_file() and _session_numeric_id(p) >= 0),
            key=_session_numeric_id,
            reverse=True,
        )
        if not sfiles:
            continue
        newest = sfiles[0]
        readable, winerr = probe_file_lock_win32(newest)
        out.append({
            "profile": d.name,
            "newest_session": newest,
            "readable": readable,
            "locked": (not readable) and (winerr == ERROR_SHARING_VIOLATION),
            "winerr": winerr,
        })
    return out


def _save_parsed_tabs_snapshot(
    app_id: str,
    app_cfg: dict[str, Any],
    profile: str,
    session_file: pathlib.Path,
    parsed: dict[str, Any],
    browser_was_running: bool,
    cfg: dict[str, Any],
    dry_run: bool,
) -> dict[str, Any]:
    tabs = parsed["tabs"]
    forbidden_count = sum(1 for t in tabs if is_forbidden_tracker(t.get("url")) or is_forbidden_tracker(t.get("title")))
    snap_path = _snapshot_path_for(app_id, app_cfg, profile, cfg)

    now = _dt.datetime.now()
    snapshot_doc: dict[str, Any] = {
        "saved_at": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "browser": f"{app_cfg.get('label', app_id)} ({profile})",
        "app_id": app_id,
        "profile": profile,
        "source_session": str(session_file),
        "browser_was_running": browser_was_running,
        "snss_version": parsed["snss_version"],
        "has_initial_marker": parsed["has_initial_marker"],
        "truncated_tail": parsed["truncated_tail"],
        "window_count": parsed["window_count"],
        "count": len(tabs),
        "forbidden_tracker_count": forbidden_count,
        "tabs": tabs,
    }

    history_written: str | None = None
    if not dry_run:
        atomic_write_json(snap_path, snapshot_doc)
        hist_dir_str = (cfg.get("snapshots") or {}).get("history_dir")
        if hist_dir_str:
            try:
                hist_dir = pathlib.Path(hist_dir_str)
                hist_dir.mkdir(parents=True, exist_ok=True)
                safe_prof = re.sub(r"[^A-Za-z0-9_-]+", "_", profile).strip("_") or "default"
                stamp = now.strftime("%Y%m%d-%H%M%S-%f") + "-" + secrets.token_hex(2)
                hfile = hist_dir / f"tabs-{app_id}-{safe_prof}-{stamp}.json"
                atomic_write_json(hfile, snapshot_doc)
                history_written = str(hfile)
                max_hist = int((cfg.get("snapshots") or {}).get("max_history", 25))
                existing = sorted(hist_dir.glob(f"tabs-{app_id}-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
                for old in existing[max_hist:]:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            except Exception:
                pass

    return {
        "profile": profile,
        "source_session": str(session_file),
        "snapshot_path": str(snap_path),
        "history_path": history_written,
        "count": len(tabs),
        "window_count": parsed["window_count"],
        "forbidden_tracker_count": forbidden_count,
        "truncated_tail": parsed["truncated_tail"],
        "tabs": tabs,
    }


# ==============================================================================
# Single-Pass Plan Preparation & Upfront Validation (P1 #9)
# ==============================================================================
@dataclasses.dataclass
class PreparedPlan:
    cfg: dict[str, Any]
    preset: str | None
    dry_run: bool
    stop_on_error: bool
    steps: list[dict[str, Any]]
    requires_control_lock: bool


def _expand_raw_steps(
    steps: list[dict[str, Any]] | None,
    preset: str | None,
    cfg: dict[str, Any],
    _depth: int = 0,
) -> list[dict[str, Any]]:
    if _depth > MAX_PRESET_DEPTH:
        raise PlanValidationError("PRESET_RECURSION_LIMIT exceeded")
    presets_map = cfg.get("presets") or {}
    raw_list: list[dict[str, Any]] = []
    if preset:
        pkey = _norm_key(preset)
        pdef = presets_map.get(pkey) or presets_map.get(preset)
        if not pdef:
            raise PlanValidationError(
                f"UNKNOWN_PRESET: {preset!r} (available: {', '.join(sorted(presets_map.keys()))})"
            )
        raw_list.extend(list(pdef.get("steps") or []))
    if steps:
        raw_list.extend(steps)

    expanded: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            raise PlanValidationError(f"Each step must be an object, got {type(item).__name__}")
        op = _norm_key(str(item.get("op") or ""))
        if op not in VALID_OPS:
            raise PlanValidationError(f"UNKNOWN_OP: {op!r} (allowed: {', '.join(sorted(VALID_OPS))})")
        if op == "preset":
            pname = str(item.get("name") or item.get("target") or "").strip()
            expanded.extend(_expand_raw_steps(None, pname, cfg, _depth=_depth + 1))
        else:
            expanded.append(dict(item, op=op))
        if len(expanded) > MAX_SYSTEM_STEPS:
            raise PlanValidationError(f"Too many steps (max {MAX_SYSTEM_STEPS})")
    return expanded


def _validate_single_step(step: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize one step BEFORE execution begins."""
    op = step["op"]
    if op == "status":
        top_n = _strict_int(step.get("top_n"), "top_n", 8, 1, 25)
        apps = step.get("apps")
        if apps is not None and (not isinstance(apps, list) or not all(isinstance(a, str) for a in apps)):
            raise PlanValidationError("INVALID_APPS_FILTER: 'apps' must be a list of strings")
        return {"op": "status", "top_n": top_n, "apps": apps}

    if op == "wait":
        sec = _strict_float(step.get("sec"), "sec", 0.2, 0.0, 10.0)
        return {"op": "wait", "sec": sec}

    if op == "close":
        target = str(step.get("target") or "").strip()
        if not target:
            raise PlanValidationError("MISSING_TARGET in close")
        app_id, app_cfg = resolve_app(target, cfg)
        if not app_cfg or not app_id:
            raise PlanValidationError(
                f"UNKNOWN_APP: {target!r} not in apps.json (free .exe closing is disabled for safety)"
            )
        if app_cfg.get("never_close"):
            raise PlanValidationError(f"BLOCKED_NEVER_CLOSE: {app_cfg.get('label', app_id)} is permanently protected")
        for pn in (app_cfg.get("process_names") or []):
            low = pn.lower()
            if low in _NEVER_CLOSE_PROCS:
                raise PlanValidationError(f"BLOCKED_NEVER_CLOSE: {pn} cannot be closed")
            if low in _PROTECTED_PROCS and not _strict_bool(step.get("allow_protected"), "allow_protected", False):
                raise PlanValidationError(f"BLOCKED_PROTECTED: {pn} requires allow_protected=True")
        force = _strict_bool(step.get("force"), "force", False)
        timeout_sec = _strict_float(step.get("timeout_sec"), "timeout_sec", float(app_cfg.get("close_timeout_sec", 5.0)), 0.5, 30.0)
        return {
            "op": "close",
            "app_id": app_id,
            "force": force,
            "timeout_sec": timeout_sec,
        }

    if op == "open":
        target = str(step.get("target") or "").strip()
        if not target:
            raise PlanValidationError("MISSING_TARGET in open")
        if is_forbidden_tracker(target):
            raise PlanValidationError("BLOCKED: read-only tracker target is forbidden")
        app_id, app_cfg = resolve_app(target, cfg)
        if not app_cfg or not app_id:
            raise PlanValidationError(
                f"UNKNOWN_APP: {target!r} not in apps.json (available: {', '.join(sorted((cfg.get('apps') or {}).keys()))})"
            )
        allowed_fields = set(app_cfg.get("allowed_open_fields") or []) | {"op", "target"}
        extra_keys = set(step.keys()) - allowed_fields
        if extra_keys:
            raise PlanValidationError(
                f"DISALLOWED_OPEN_FIELDS for {app_id}: {sorted(extra_keys)} (allowed: {sorted(allowed_fields - {'op', 'target'})})"
            )
        exe_raw = app_cfg.get("exe")
        if not exe_raw:
            raise PlanValidationError(f"MISSING_APP_CONFIG_FIELD: {app_id!r} requires 'exe' in apps.json")
        exe = pathlib.Path(str(exe_raw))
        if exe.suffix.lower() not in (".exe", ".com"):
            raise PlanValidationError(f"UNSAFE_EXECUTABLE_EXT: {exe.name!r} (only .exe/.com allowed)")
        if not exe.is_file():
            raise PlanValidationError(f"EXE_NOT_FOUND: {exe}")
        cmd: list[str] = [str(exe)]
        cwd = app_cfg.get("cwd") or str(exe.parent)

        if app_cfg.get("project"):
            proj = pathlib.Path(app_cfg["project"])
            if not proj.is_file():
                raise PlanValidationError(f"PROJECT_NOT_FOUND: {proj}")
            cmd.append(str(proj))

        resolved_map: str | None = None
        map_spec = step.get("map")
        if map_spec is None and app_cfg.get("default_map"):
            map_spec = app_cfg.get("default_map")
        if map_spec is not None:
            resolved_map, _umap = _resolve_verified_ue_map(app_cfg, str(map_spec))
            cmd.append(resolved_map)

        if app_cfg.get("is_chromium"):
            prof = str(step.get("profile") or app_cfg.get("default_profile") or "Default")
            _validate_chromium_profile(app_cfg, prof)
            cmd.append(f"--profile-directory={prof}")

        clean_url: str | None = None
        if step.get("url") is not None:
            clean_url, rej = _validate_http_url(str(step["url"]))
            if rej == "forbidden_tracker":
                raise PlanValidationError("BLOCKED: read-only tracker URL cannot be opened in browser")
            if clean_url is None:
                raise PlanValidationError(f"INVALID_URL: {step['url']!r} ({rej})")
            cmd.append(clean_url)

        if_running = str(step.get("if_running") or ("focus" if app_cfg.get("single_instance") else "launch_new")).strip().lower()
        if if_running not in ("focus", "skip", "launch_new"):
            raise PlanValidationError(f"INVALID_IF_RUNNING: {if_running!r} (expected focus|skip|launch_new)")
        require_win = _strict_bool(step.get("require_window"), "require_window", False)
        if step.get("wait_window_sec") is None:
            wait_win = 5.0 if require_win else 0.0
        else:
            wait_win = _strict_float(step.get("wait_window_sec"), "wait_window_sec", 0.0, 0.0, 15.0)
            if require_win and wait_win <= 0.0:
                raise PlanValidationError("INVALID_WAIT_WINDOW: require_window=True requires wait_window_sec > 0")
        if _cmdline_utf16_units(cmd) > MAX_CMDLINE_UTF16_UNITS:
            raise PlanValidationError("CMDLINE_TOO_LONG: exceeds CreateProcessW UTF-16 limit")
        return {
            "op": "open",
            "app_id": app_id,
            "cmd": cmd,
            "cwd": cwd,
            "map": resolved_map,
            "url": clean_url,
            "if_running": if_running,
            "wait_window_sec": wait_win,
            "require_window": require_win,
        }

    if op in ("remember_tabs", "close_and_remember_tabs"):
        target = str(step.get("target") or "chrome")
        app_id, app_cfg = resolve_app(target, cfg)
        if not app_cfg or not app_id or not app_cfg.get("is_chromium"):
            raise PlanValidationError(f"UNKNOWN_OR_NON_CHROMIUM_BROWSER: {target!r}")
        if step.get("snapshot_path") is not None:
            raise PlanValidationError("DISALLOWED_FIELD: custom 'snapshot_path' is not permitted; paths are managed by apps.json")
        if not app_cfg.get("user_data_dir"):
            raise PlanValidationError(f"MISSING_APP_CONFIG_FIELD: {app_id!r} requires 'user_data_dir' in apps.json")
        profile = step.get("profile")
        if profile is not None:
            _validate_chromium_profile(app_cfg, str(profile))
        allow_empty = _strict_bool(step.get("allow_empty"), "allow_empty", False)
        allow_truncated = _strict_bool(step.get("allow_truncated"), "allow_truncated", False)
        include_tabs = _strict_bool(step.get("include_tabs"), "include_tabs", True)
        timeout_sec = _strict_float(step.get("timeout_sec"), "timeout_sec", float(app_cfg.get("close_timeout_sec", 6.0)), 1.0, 30.0)
        return {
            "op": op,
            "app_id": app_id,
            "profile": str(profile) if profile is not None else None,
            "allow_empty": allow_empty,
            "allow_truncated": allow_truncated,
            "include_tabs": include_tabs,
            "timeout_sec": timeout_sec,
        }

    if op == "restore_tabs":
        target = str(step.get("target") or "chrome")
        app_id, app_cfg = resolve_app(target, cfg)
        if not app_cfg or not app_id or not app_cfg.get("is_chromium"):
            raise PlanValidationError(f"UNKNOWN_OR_NON_CHROMIUM_BROWSER: {target!r}")
        if step.get("snapshot_path") is not None:
            raise PlanValidationError("DISALLOWED_FIELD: custom 'snapshot_path' is not permitted; paths are managed by apps.json")
        exe_raw = app_cfg.get("exe")
        if not exe_raw:
            raise PlanValidationError(f"MISSING_APP_CONFIG_FIELD: {app_id!r} requires 'exe' in apps.json")
        exe = pathlib.Path(str(exe_raw))
        if exe.suffix.lower() not in (".exe", ".com"):
            raise PlanValidationError(f"UNSAFE_EXECUTABLE_EXT: {exe.name!r} (only .exe/.com allowed)")
        if not exe.is_file():
            raise PlanValidationError(f"EXE_NOT_FOUND: {exe}")
        prof = str(step.get("profile") or app_cfg.get("default_profile") or "Default")
        _validate_chromium_profile(app_cfg, prof)
        if_exists = _strict_bool(step.get("if_snapshot_exists"), "if_snapshot_exists", False)
        limit = _strict_int(step.get("limit"), "limit", 200, 1, 500)
        snap_path = _snapshot_path_for(app_id, app_cfg, prof, cfg)
        if not snap_path.is_file():
            if not if_exists:
                raise PlanValidationError(f"SNAPSHOT_NOT_FOUND: {snap_path}")
            preparsed = None
        else:
            # Upfront JSON & schema validation BEFORE any earlier step mutates OS (P1 #6/#9)
            preparsed = _plan_restore_batches(snap_path, exe, prof, limit)
        return {
            "op": "restore_tabs",
            "app_id": app_id,
            "profile": prof,
            "snapshot_path": str(snap_path),
            "if_snapshot_exists": if_exists,
            "limit": limit,
            "preparsed": preparsed,
        }

    raise PlanValidationError(f"UNKNOWN_OP: {op!r}")


def prepare_system_plan(
    steps: list[dict[str, Any]] | None = None,
    preset: str | None = None,
    dry_run: Any = False,
    stop_on_error: Any = True,
    config_path: pathlib.Path | str | None = None,
) -> PreparedPlan:
    """Load config once, expand presets, and validate EVERY step before acquiring locks or mutating OS."""
    dry = _strict_bool(dry_run, "dry_run", False)
    soe = _strict_bool(stop_on_error, "stop_on_error", True)
    if steps is not None and not isinstance(steps, list):
        raise PlanValidationError("steps must be a list of step objects")
    try:
        cfg = load_apps_config(config_path)
    except (OSError, ValueError) as exc:
        raise PlanValidationError(f"APPS_CONFIG_ERROR: {exc}") from exc
    expanded = _expand_raw_steps(steps, preset, cfg)
    if not expanded:
        expanded = [{"op": "status"}]
    validated = [_validate_single_step(s, cfg) for s in expanded]
    est_budget = 0.0
    for s in validated:
        sop = s["op"]
        if sop == "wait":
            est_budget += float(s.get("sec", 0.0))
        elif sop == "close":
            est_budget += float(s.get("timeout_sec", 5.0)) + (2.5 if s.get("force") else 0.0)
        elif sop == "close_and_remember_tabs":
            est_budget += float(s.get("timeout_sec", 6.0)) + 3.0
        elif sop == "open":
            est_budget += float(s.get("wait_window_sec", 0.0)) + 1.0
        elif sop == "restore_tabs":
            est_budget += 3.0
    if est_budget > 90.0:
        raise PlanValidationError(
            f"PLAN_TIMEOUT_BUDGET_EXCEEDED: worst-case plan duration {est_budget:.1f}s exceeds 90.0s limit"
        )
    mutating = {"open", "close", "close_and_remember_tabs", "restore_tabs"}
    needs_lock = (not dry) and any(s["op"] in mutating for s in validated)
    return PreparedPlan(
        cfg=cfg,
        preset=preset,
        dry_run=dry,
        stop_on_error=soe,
        steps=validated,
        requires_control_lock=needs_lock,
    )


# ==============================================================================
# Core Operation Executors
# ==============================================================================
def _exec_status(step: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    top_n = step["top_n"]
    filter_apps = step.get("apps")
    filter_set = {_norm_key(a) for a in filter_apps} if isinstance(filter_apps, list) else None

    ram_info: dict[str, Any] = {}
    cpu_pct: float | None = None
    grouped: dict[str, dict[str, Any]] = {}
    if psutil is not None:
        vm = psutil.virtual_memory()
        ram_info = {
            "total_gb": round(vm.total / (1024 ** 3), 2),
            "used_gb": round(vm.used / (1024 ** 3), 2),
            "available_gb": round(vm.available / (1024 ** 3), 2),
            "percent": round(float(vm.percent), 1),
        }
        try:
            cpu_pct = round(float(psutil.cpu_percent(interval=None)), 1)
        except Exception:
            cpu_pct = None

    for pid, _ppid, name in _snapshot_processes_win32():
        if not name:
            continue
        low = name.lower()
        rss = _process_rss_win32(pid)
        g = grouped.setdefault(low, {"name": name, "pids": [], "rss_bytes": 0})
        g["pids"].append(pid)
        g["rss_bytes"] += rss

    apps_state: dict[str, Any] = {}
    for app_id, entry in (cfg.get("apps") or {}).items():
        if filter_set is not None and _norm_key(app_id) not in filter_set:
            continue
        pnames = [n.lower() for n in (entry.get("process_names") or [])]
        pids: list[int] = []
        rss = 0
        for pn in pnames:
            g = grouped.get(pn)
            if g:
                pids.extend(g["pids"])
                rss += g["rss_bytes"]
        apps_state[app_id] = {
            "label": entry.get("label", app_id),
            "running": bool(pids),
            "procs": len(pids),
            "ram_mb": round(rss / (1024 ** 2), 1),
            "never_close": bool(entry.get("never_close", False)),
        }

    top_ram = sorted(grouped.values(), key=lambda x: x["rss_bytes"], reverse=True)[:top_n]
    top_ram_out = [
        {"process": g["name"], "procs": len(g["pids"]), "ram_mb": round(g["rss_bytes"] / (1024 ** 2), 1)}
        for g in top_ram
    ]

    snap_path = pathlib.Path((cfg.get("snapshots") or {}).get("chrome_tabs_path") or STATE_DIR / "saved-chrome-tabs.json")
    snap_meta: dict[str, Any] = {"path": str(snap_path), "exists": snap_path.is_file()}
    if snap_path.is_file():
        try:
            sd = json.loads(snap_path.read_text(encoding="utf-8"))
            snap_meta["saved_at"] = sd.get("saved_at")
            snap_meta["count"] = sd.get("count", len(sd.get("tabs") or []))
            snap_meta["browser"] = sd.get("browser")
        except Exception as exc:
            snap_meta["error"] = str(exc)

    return {
        "ok": True,
        "op": "status",
        "ram": ram_info,
        "cpu_percent": cpu_pct,
        "apps": apps_state,
        "top_ram": top_ram_out,
        "saved_tabs": snap_meta,
        "presets": sorted((cfg.get("presets") or {}).keys()),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def _exec_close_pinned(
    app_id: str,
    app_cfg: dict[str, Any],
    timeout_sec: float,
    force: bool,
    dry_run: bool,
    on_first_action: Callable[[], None] | None = None,
    browser_wide_exit: bool = False,
) -> dict[str, Any]:
    t0 = time.monotonic()
    label = app_cfg.get("label", app_id)
    window_class = app_cfg.get("window_class")
    wait_windows_only = bool(app_cfg.get("wait_windows_only", False))
    helper_grace_sec = float(app_cfg.get("helper_grace_sec", 1.5))

    pinned, unverified_cnt = _pin_app_processes_detailed(app_cfg)
    if not pinned:
        if unverified_cnt > 0:
            return {
                "ok": False,
                "op": "close",
                "target": app_id,
                "label": label,
                "already_closed": False,
                "windows_closed": False,
                "processes_exited": False,
                "prompt_detected": False,
                "unverified_processes": unverified_cnt,
                "error": f"UNVERIFIED_TARGET_PROCESSES: found {unverified_cnt} matching process(es) whose session/exe/project could not be verified",
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
        return {
            "ok": True,
            "op": "close",
            "target": app_id,
            "label": label,
            "already_closed": True,
            "windows_closed": True,
            "processes_exited": True,
            "prompt_detected": False,
            "closed_pids": [],
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    pinned_by_pid = {pp.pid: pp for pp in pinned}
    pids = set(pinned_by_pid.keys())
    wins_before = _windows_for_pids(pids, window_class=window_class)
    all_wins_before = _windows_for_pids(pids)
    before_hwnds = {w["hwnd"] for w in all_wins_before}
    before_enabled = {w["hwnd"]: w["enabled"] for w in all_wins_before}

    close_targets = [w for w in wins_before if w["visible"] and w["owner"] == 0]
    if not close_targets:
        close_targets = [w for w in wins_before if w["visible"]]

    if dry_run:
        return {
            "ok": True,
            "op": "close",
            "target": app_id,
            "label": label,
            "dry_run": True,
            "would_close_pids": sorted(pids),
            "would_signal_hwnds": [w["hwnd"] for w in close_targets],
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    if on_first_action is not None:
        on_first_action()

    # Step 1: Verify pinned process alive FIRST, then re-verify EXACT HWND->PID immediately before signaling.
    # For multi-window Chromium in close_and_remember_tabs, fail closed rather than sending per-window WM_CLOSE
    # (which writes kCommandWindowClosed for earlier windows and truncates Session_* tabs).
    if browser_wide_exit and len(close_targets) > 1:
        return {
            "ok": False,
            "op": "close",
            "target": app_id,
            "label": label,
            "windows_closed": False,
            "processes_exited": False,
            "reason": "multi_window_chromium_unsafe",
            "error": (
                f"{label} has {len(close_targets)} open windows; closing windows individually would drop tabs "
                "from earlier windows in Session_*. Close extra windows or exit the browser manually first."
            ),
            "open_window_count": len(close_targets),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    signaled_hwnds: list[int] = []
    if _user32 is not None:
        for w in close_targets:
            hwnd = w["hwnd"]
            expected_pid = w["pid"]
            pp = pinned_by_pid.get(expected_pid)
            if pp is None or not _is_pinned_alive(pp):
                continue
            wpid_dw = wt.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid_dw))
            if int(wpid_dw.value) != expected_pid:
                continue
            try:
                if _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
                    signaled_hwnds.append(hwnd)
            except Exception:
                pass

    signaled_set = set(signaled_hwnds)

    # Step 2: Wait for pinned processes to exit (or windows to close if wait_windows_only)
    deadline = time.monotonic() + timeout_sec
    windows_closed_at: float | None = None
    alive = pinned

    while time.monotonic() < deadline:
        alive = [pp for pp in pinned if _is_pinned_alive(pp)]
        if not alive:
            break
        alive_pids = {pp.pid for pp in alive}
        vis_now = [w for w in _windows_for_pids(alive_pids) if w["visible"]]

        # Detect NEW modal/save prompts after short settle window
        if not force and (time.monotonic() - t0) >= 0.55:
            prompts = _detect_new_save_prompts(alive_pids, before_hwnds, signaled_set, before_enabled)
            if prompts:
                return {
                    "ok": False,
                    "op": "close",
                    "target": app_id,
                    "label": label,
                    "windows_closed": False,
                    "processes_exited": False,
                    "prompt_detected": True,
                    "reason": "save_prompt_detected",
                    "error": f"{label} показало диалог сохранения/подтверждения — принудительно не закрываю",
                    "signaled_hwnds": signaled_hwnds,
                    "prompts": prompts,
                    "remaining_pids": sorted(alive_pids),
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }

        if not vis_now:
            if windows_closed_at is None:
                windows_closed_at = time.monotonic()
            elif wait_windows_only and (time.monotonic() - windows_closed_at) >= helper_grace_sec:
                # All visible windows closed cleanly and helper grace elapsed
                return {
                    "ok": True,
                    "op": "close",
                    "target": app_id,
                    "label": label,
                    "graceful": True,
                    "forced": False,
                    "windows_closed": True,
                    "processes_exited": False,
                    "prompt_detected": False,
                    "signaled_hwnds": signaled_hwnds,
                    "closed_pids": sorted(pids - alive_pids),
                    "background_helpers_remaining": sorted(alive_pids),
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
        else:
            windows_closed_at = None

        _abortable_sleep(0.04)

    alive = [pp for pp in pinned if _is_pinned_alive(pp)]
    if not alive:
        return {
            "ok": True,
            "op": "close",
            "target": app_id,
            "label": label,
            "graceful": True,
            "forced": False,
            "windows_closed": True,
            "processes_exited": True,
            "prompt_detected": False,
            "signaled_hwnds": signaled_hwnds,
            "closed_pids": sorted(pids),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    alive_pids = {pp.pid for pp in alive}
    vis_rem = [w for w in _windows_for_pids(alive_pids) if w["visible"]]
    prompts = _detect_new_save_prompts(alive_pids, before_hwnds, signaled_set, before_enabled)

    if not force:
        return {
            "ok": False,
            "op": "close",
            "target": app_id,
            "label": label,
            "windows_closed": len(vis_rem) == 0,
            "processes_exited": False,
            "prompt_detected": bool(prompts),
            "reason": "save_prompt_detected" if prompts else ("headless_helpers_remaining" if not vis_rem else "close_timeout"),
            "error": (
                f"{label} не завершилось за {timeout_sec:.1f} с "
                f"(осталось процессов: {len(alive_pids)}, видимых окон: {len(vis_rem)}). "
                "Проверь диалог сохранения или повтори с force=True."
            ),
            "signaled_hwnds": signaled_hwnds,
            "prompts": prompts,
            "remaining_windows": [{"hwnd": w["hwnd"], "title": w["title"]} for w in vis_rem[:10]],
            "remaining_pids": sorted(alive_pids),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    # Explicit force=True on strictly pinned (pid, create_time) processes ONLY
    if _abort_requested():
        raise SystemAbort("ABORTED_BY_USER_ESC")
    ps_targets = []
    if psutil is not None:
        for pp in alive:
            if _abort_requested():
                raise SystemAbort("ABORTED_BY_USER_ESC")
            if not _is_pinned_alive(pp):
                continue
            try:
                p = psutil.Process(pp.pid)
                if pp.create_time <= 0 or abs(float(p.create_time()) - pp.create_time) <= 0.5:
                    p.terminate()
                    ps_targets.append((pp, p))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if ps_targets:
            _, still_ps = psutil.wait_procs([p for _, p in ps_targets], timeout=1.5)
            if _abort_requested():
                raise SystemAbort("ABORTED_BY_USER_ESC")
            for p in still_ps:
                if _abort_requested():
                    raise SystemAbort("ABORTED_BY_USER_ESC")
                try:
                    p.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if still_ps:
                psutil.wait_procs(still_ps, timeout=1.0)

    still = [pp for pp in pinned if _is_pinned_alive(pp)]
    still_pids = {pp.pid for pp in still}
    return {
        "ok": len(still) == 0,
        "op": "close",
        "target": app_id,
        "label": label,
        "graceful": False,
        "forced": True,
        "windows_closed": len([w for w in _windows_for_pids(still_pids) if w["visible"]]) == 0,
        "processes_exited": len(still) == 0,
        "prompt_detected": False,
        "signaled_hwnds": signaled_hwnds,
        "closed_pids": sorted(pids - still_pids),
        "remaining_pids": sorted(still_pids),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def _read_and_parse_newest_session(
    profile_dir: pathlib.Path,
    allow_truncated: bool,
    min_session_id: int | None = None,
) -> tuple[pathlib.Path | None, dict[str, Any] | None, str | None, int]:
    """Read strictly the NEWEST Session_* by numeric ID; never silently fall back to older sessions."""
    sdir = profile_dir / "Sessions"
    if not sdir.is_dir():
        return None, None, f"SESSIONS_DIR_NOT_FOUND: {sdir}", 0
    sfiles = sorted(
        (p for p in sdir.glob("Session_*") if p.is_file() and _session_numeric_id(p) >= 0),
        key=_session_numeric_id,
        reverse=True,
    )
    if not sfiles:
        return None, None, f"NO_SESSION_FILES: {sdir}", 0
    newest = sfiles[0]
    if min_session_id is not None and _session_numeric_id(newest) < min_session_id:
        return newest, None, (
            f"SESSION_REGRESSED: expected Session id >= {min_session_id}, found only older {newest.name}"
        ), 0
    try:
        raw = read_file_shared(newest)
    except SharedReadError as sre:
        if sre.winerror == ERROR_SHARING_VIOLATION:
            return newest, None, f"SESSION_LOCKED_WHILE_RUNNING: {newest.name} is exclusively locked by browser (winerr=32)", sre.winerror
        return newest, None, str(sre), sre.winerror
    except Exception as exc:
        return newest, None, f"SESSION_READ_FAILED: {exc}", 0

    if len(raw) <= 8:
        return newest, None, f"SESSION_EMPTY: {newest.name} has only {len(raw)} bytes", 0
    try:
        parsed = parse_snss_bytes(raw)
    except Exception as exc:
        return newest, None, f"SESSION_PARSE_FAILED: {newest.name}: {exc}", 0
    if parsed["snss_version"] == 3 and not parsed["has_initial_marker"]:
        return newest, parsed, f"SESSION_INCOMPLETE_NO_INITIAL_MARKER: {newest.name} missing SNSS v3 marker (255)", 0
    if parsed["truncated_tail"] and not allow_truncated:
        return newest, parsed, f"SESSION_TRUNCATED: {newest.name} has incomplete trailing bytes", 0
    return newest, parsed, None, 0


def _exec_remember_tabs(
    step: dict[str, Any],
    cfg: dict[str, Any],
    dry_run: bool,
    on_first_action: Callable[[], None] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    app_id = step["app_id"]
    app_cfg = cfg["apps"][app_id]
    profile = step.get("profile") or str(app_cfg.get("default_profile") or "Default")
    prof_dir = _validate_chromium_profile(app_cfg, profile)
    browser_running = bool(_pin_app_processes(app_cfg))

    if on_first_action is not None:
        on_first_action()

    session_file, parsed, err, winerr = _read_and_parse_newest_session(prof_dir, step["allow_truncated"])
    if err or parsed is None or session_file is None:
        hint = (
            " Используй op='close_and_remember_tabs' (или пресет 'chrome_save_close'), "
            "чтобы мягко закрыть браузер и сразу сохранить свежий Session_* без потери вкладок."
            if winerr == ERROR_SHARING_VIOLATION
            else ""
        )
        return {
            "ok": False,
            "op": "remember_tabs",
            "target": app_id,
            "profile": profile,
            "browser_running": browser_running,
            "source_session": str(session_file) if session_file else None,
            "winerror": winerr,
            "error": f"{err}{hint}",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    if not parsed["tabs"] and not step["allow_empty"]:
        return {
            "ok": False,
            "op": "remember_tabs",
            "target": app_id,
            "profile": profile,
            "browser_running": browser_running,
            "source_session": str(session_file),
            "error": "NO_TABS_PARSED: refusing to overwrite snapshot with 0 tabs (pass allow_empty=True to override)",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    saved = _save_parsed_tabs_snapshot(
        app_id, app_cfg, profile, session_file, parsed, browser_running, cfg, dry_run=dry_run
    )
    if not step["include_tabs"]:
        saved["tabs"] = []
    return {
        "ok": True,
        "op": "remember_tabs",
        "target": app_id,
        "dry_run": dry_run,
        "browser_running": browser_running,
        **saved,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def _exec_close_and_remember_tabs(
    step: dict[str, Any],
    cfg: dict[str, Any],
    dry_run: bool,
    on_first_action: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Safely close Chromium gracefully, wait for Session_* unlock on ALL active profiles, and save all-or-nothing snapshots."""
    t0 = time.monotonic()
    app_id = step["app_id"]
    app_cfg = cfg["apps"][app_id]
    default_prof = str(app_cfg.get("default_profile") or "Default")

    pinned = _pin_app_processes(app_cfg)
    browser_was_running = bool(pinned)

    # Detect ALL currently active (locked) profiles and pin their exact Session_* numeric IDs BEFORE WM_CLOSE!
    prof_scan = _find_chromium_profiles_with_sessions(app_cfg)
    locked_by_prof = {p["profile"]: p for p in prof_scan if p["locked"]}
    req_profile = step.get("profile")

    if req_profile:
        other_locked = sorted(p for p in locked_by_prof if p != req_profile)
        if browser_was_running and other_locked:
            return {
                "ok": False,
                "op": "close_and_remember_tabs",
                "target": app_id,
                "stage": "precheck",
                "error": (
                    f"OTHER_ACTIVE_PROFILES_OPEN: requested profile={req_profile!r}, "
                    f"but other profiles are also open ({other_locked}); omit 'profile' to save ALL active profiles safely."
                ),
                "active_locked_profiles": sorted(locked_by_prof.keys()),
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
        target_profiles = [req_profile]
    elif locked_by_prof:
        target_profiles = sorted(locked_by_prof.keys())
    else:
        target_profiles = [default_prof]

    # Pin minimum Session_* numeric ID per profile before closing (forbids silent fallback to older Session_*)
    pinned_min_sid: dict[str, int] = {}
    for prof in target_profiles:
        info = locked_by_prof.get(prof) or next((p for p in prof_scan if p["profile"] == prof), None)
        if info and info.get("newest_session") is not None:
            sid_num = _session_numeric_id(info["newest_session"])
            if sid_num >= 0:
                pinned_min_sid[prof] = sid_num

    if dry_run:
        return {
            "ok": True,
            "op": "close_and_remember_tabs",
            "target": app_id,
            "dry_run": True,
            "browser_was_running": browser_was_running,
            "would_close_pids": sorted(pp.pid for pp in pinned),
            "active_locked_profiles": sorted(locked_by_prof.keys()),
            "target_profiles": target_profiles,
            "pinned_min_session_ids": pinned_min_sid,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    # Step 1: Gracefully close browser (NEVER force=True so Chrome flushes Session_* cleanly!)
    close_res: dict[str, Any]
    if browser_was_running:
        close_res = _exec_close_pinned(
            app_id=app_id,
            app_cfg=app_cfg,
            timeout_sec=step["timeout_sec"],
            force=False,
            dry_run=False,
            on_first_action=on_first_action,
            browser_wide_exit=True,
        )
        if not close_res.get("ok"):
            return {
                "ok": False,
                "op": "close_and_remember_tabs",
                "target": app_id,
                "stage": "close",
                "error": close_res.get("error") or "Failed to close browser gracefully",
                "close_result": close_res,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
    else:
        if on_first_action is not None:
            on_first_action()
        close_res = {"ok": True, "already_closed": True, "windows_closed": True, "processes_exited": True}

    # Step 2 (Phase 1 - Read & validate ALL profiles into memory before touching any snapshot on disk!)
    staged: list[tuple[str, pathlib.Path, dict[str, Any]]] = []
    errors: list[str] = []
    for prof in target_profiles:
        prof_dir = _validate_chromium_profile(app_cfg, prof)
        min_sid = pinned_min_sid.get(prof)
        unlock_deadline = time.monotonic() + 2.5
        sfile, parsed, err, winerr = None, None, None, 0
        while True:
            sfile, parsed, err, winerr = _read_and_parse_newest_session(
                prof_dir, step["allow_truncated"], min_session_id=min_sid
            )
            if err is None and parsed is not None and sfile is not None:
                break
            if winerr != ERROR_SHARING_VIOLATION or time.monotonic() >= unlock_deadline:
                break
            _abortable_sleep(0.05)

        if err or parsed is None or sfile is None:
            errors.append(f"{prof}: {err}")
            continue
        if not parsed["tabs"] and not step["allow_empty"]:
            errors.append(f"{prof}: NO_TABS_PARSED (existing snapshots preserved)")
            continue
        staged.append((prof, sfile, parsed))

    if errors:
        # All-or-nothing: ZERO existing snapshots were overwritten!
        return {
            "ok": False,
            "op": "close_and_remember_tabs",
            "target": app_id,
            "stage": "remember_tabs",
            "error": "; ".join(errors),
            "close_result": close_res,
            "snapshots_modified": False,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    # Step 2 (Phase 2 - Transactional commit under RLock with full rollback of all touched snapshots if any write fails)
    saved_profiles: list[dict[str, Any]] = []
    with _SNAPSHOT_WRITE_LOCK:
        backups: dict[pathlib.Path, bytes | None] = {}
        for prof, _sfile, _parsed in staged:
            sp = _snapshot_path_for(app_id, app_cfg, prof, cfg)
            backups[sp] = sp.read_bytes() if sp.is_file() else None

        attempted_paths: list[pathlib.Path] = []
        try:
            for prof, sfile, parsed in staged:
                sp_cur = _snapshot_path_for(app_id, app_cfg, prof, cfg)
                attempted_paths.append(sp_cur)
                saved = _save_parsed_tabs_snapshot(
                    app_id, app_cfg, prof, sfile, parsed, browser_was_running, cfg, dry_run=False
                )
                if not step["include_tabs"]:
                    saved["tabs"] = []
                saved_profiles.append(saved)
        except Exception as exc:
            # Roll back EVERY attempted snapshot (including the failing one if os.replace already occurred)
            rollback_errors: list[str] = []
            for cp in attempted_paths:
                prev_bytes = backups.get(cp)
                try:
                    if prev_bytes is None:
                        if cp.exists():
                            cp.unlink()
                    else:
                        tmp_rb = cp.with_name(f".{cp.name}.rb.{secrets.token_hex(3)}.tmp")
                        tmp_rb.write_bytes(prev_bytes)
                        os.replace(tmp_rb, cp)
                except Exception as rb_exc:
                    rollback_errors.append(f"{cp.name}: {rb_exc}")
            return {
                "ok": False,
                "op": "close_and_remember_tabs",
                "target": app_id,
                "stage": "commit_rollback",
                "error": f"SNAPSHOT_COMMIT_FAILED ({'rollback_failed: ' + '; '.join(rollback_errors) if rollback_errors else 'rolled back'}): {exc}",
                "close_result": close_res,
                "snapshots_modified": bool(rollback_errors),
                "rollback_errors": rollback_errors,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

    total_tabs = sum(p["count"] for p in saved_profiles)
    primary = saved_profiles[0] if saved_profiles else {}
    return {
        "ok": True,
        "op": "close_and_remember_tabs",
        "target": app_id,
        "browser_was_running": browser_was_running,
        "close_result": close_res,
        "profiles_saved": [p["profile"] for p in saved_profiles],
        "total_tabs": total_tabs,
        "count": primary.get("count", total_tabs),
        "snapshot_path": primary.get("snapshot_path"),
        "saved_profiles": saved_profiles,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def _plan_restore_batches(
    snap_path: pathlib.Path,
    exe: pathlib.Path,
    profile: str,
    limit: int,
) -> dict[str, Any]:
    """Read, validate schema, filter URLs, and build UTF-16-safe launch batches upfront (raises PlanValidationError on corrupt snapshot)."""
    try:
        doc = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PlanValidationError(f"SNAPSHOT_CORRUPT: {snap_path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise PlanValidationError(f"SNAPSHOT_INVALID_SCHEMA: expected JSON object in {snap_path}")
    raw_tabs = doc.get("tabs")
    if not isinstance(raw_tabs, list):
        raise PlanValidationError(f"SNAPSHOT_INVALID_TABS: 'tabs' must be a list in {snap_path}")

    windows_urls: dict[int, list[str]] = {}
    skipped_forbidden: list[dict[str, str]] = []
    skipped_non_http: list[dict[str, str]] = []
    skipped_invalid: list[dict[str, str]] = []
    skipped_too_long: list[dict[str, str]] = []
    truncated_by_limit = 0
    allowed_count = 0
    base_cmd_prefix = [str(exe), f"--profile-directory={profile}", "--new-window"]

    for tab in raw_tabs:
        if not isinstance(tab, dict):
            skipped_invalid.append({"title": "", "url": repr(tab)[:80], "reason": "non_object"})
            continue
        raw_url = str(tab.get("url") or "")
        title = str(tab.get("title") or "")
        clean_u, rej = _validate_http_url(raw_url)
        if rej == "forbidden_tracker" or is_forbidden_tracker(title):
            skipped_forbidden.append({"title": title, "url": raw_url})
            continue
        if rej == "non_http":
            skipped_non_http.append({"title": title, "url": raw_url})
            continue
        if clean_u is None:
            skipped_invalid.append({"title": title, "url": raw_url[:160], "reason": rej or "invalid"})
            continue
        if _cmdline_utf16_units(base_cmd_prefix + [clean_u]) > MAX_CMDLINE_UTF16_UNITS:
            skipped_too_long.append({"title": title, "url": clean_u[:160]})
            continue
        if allowed_count >= limit:
            truncated_by_limit += 1
            continue
        try:
            wid = int(tab.get("window_id", 0))
        except Exception:
            wid = 0
        windows_urls.setdefault(wid, []).append(clean_u)
        allowed_count += 1

    batches_planned: list[list[str]] = []
    for _wid, urls in windows_urls.items():
        chunk: list[str] = []
        for u in urls:
            cand = base_cmd_prefix + chunk + [u]
            if chunk and (len(chunk) >= 20 or _cmdline_utf16_units(cand) > MAX_CMDLINE_UTF16_UNITS):
                batches_planned.append(chunk)
                chunk = [u]
            else:
                chunk.append(u)
        if chunk:
            batches_planned.append(chunk)

    return {
        "allowed_count": allowed_count,
        "batches_planned": batches_planned,
        "truncated_by_limit": truncated_by_limit,
        "skipped_forbidden": skipped_forbidden,
        "skipped_non_http": skipped_non_http,
        "skipped_invalid": skipped_invalid,
        "skipped_too_long": skipped_too_long,
    }


def _exec_restore_tabs(
    step: dict[str, Any],
    cfg: dict[str, Any],
    dry_run: bool,
    on_first_action: Callable[[], None] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    app_id = step["app_id"]
    app_cfg = cfg["apps"][app_id]
    snap_path = pathlib.Path(step["snapshot_path"])
    profile = step["profile"]
    exe = pathlib.Path(app_cfg["exe"])

    preparsed = step.get("preparsed")
    if preparsed is None:
        # Plan already verified snapshot did not exist at prepare time (if_snapshot_exists=True): stay deterministic!
        return {
            "ok": True,
            "op": "restore_tabs",
            "target": app_id,
            "skipped": True,
            "reason": "no_snapshot_at_plan_time",
            "snapshot_path": str(snap_path),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    allowed_count = preparsed["allowed_count"]
    batches_planned = preparsed["batches_planned"]
    if allowed_count == 0:
        return {
            "ok": True,
            "op": "restore_tabs",
            "target": app_id,
            "profile": profile,
            "dry_run": dry_run,
            "restored_count": 0,
            "batches_planned": 0,
            "batches_launched": 0,
            "truncated_by_limit": preparsed["truncated_by_limit"],
            "skipped_forbidden": preparsed["skipped_forbidden"],
            "skipped_non_http": preparsed["skipped_non_http"],
            "skipped_invalid": preparsed["skipped_invalid"],
            "skipped_too_long": preparsed["skipped_too_long"],
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    launched_pids: list[int] = []
    detached_all = True
    breakaway_errors: list[str] = []
    if not dry_run:
        if on_first_action is not None:
            on_first_action()
        for idx_b, batch_urls in enumerate(batches_planned):
            if _abort_requested():
                raise SystemAbort("ABORTED_BY_USER_ESC")
            cmd = [str(exe), f"--profile-directory={profile}", "--new-window", *batch_urls]
            proc, det_ok, b_err = _launch_detached(cmd, cwd=str(exe.parent))
            launched_pids.append(int(proc.pid))
            if not det_ok:
                detached_all = False
                if b_err:
                    breakaway_errors.append(b_err)
            if idx_b + 1 < len(batches_planned):
                _abortable_sleep(0.15)

    return {
        "ok": True,
        "op": "restore_tabs",
        "target": app_id,
        "profile": profile,
        "dry_run": dry_run,
        "snapshot_path": str(snap_path),
        "restored_count": allowed_count,
        "batches_planned": len(batches_planned),
        "batches_launched": len(launched_pids),
        "launched_pids": launched_pids,
        "detached_from_job": detached_all if not dry_run else None,
        "breakaway_errors": breakaway_errors,
        "truncated_by_limit": preparsed["truncated_by_limit"],
        "skipped_forbidden": preparsed["skipped_forbidden"],
        "skipped_non_http": preparsed["skipped_non_http"],
        "skipped_invalid": preparsed["skipped_invalid"],
        "skipped_too_long": preparsed["skipped_too_long"],
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def _exec_open(
    step: dict[str, Any],
    cfg: dict[str, Any],
    dry_run: bool,
    focus_fn: Callable[..., dict[str, Any]] | None = None,
    on_first_action: Callable[[], None] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    app_id = step["app_id"]
    app_cfg = cfg["apps"][app_id]
    cmd = step["cmd"]
    cwd = step["cwd"]
    resolved_map = step.get("map")
    if_running = step["if_running"]

    # Check if THIS exact app/project is already running WITH a visible window
    existing = _pin_app_processes(app_cfg)
    existing_pids = {pp.pid for pp in existing}
    # Capture ALL existing HWNDs (visible OR hidden/untitled) BEFORE launch so launch_new never matches an old window
    existing_all_wins = _windows_for_pids(existing_pids) if existing_pids else []
    existing_hwnds_before = {w["hwnd"] for w in existing_all_wins}
    existing_vis = [
        w for w in _windows_for_pids(existing_pids, window_class=app_cfg.get("window_class"))
        if w["visible"] and w["title"]
    ] if existing_pids else []

    if existing and existing_vis and if_running in ("focus", "skip"):
        focused_res = None
        focused_ok: bool | None = None
        if not dry_run and if_running == "focus":
            if on_first_action is not None:
                on_first_action()
            if focus_fn is not None:
                try:
                    focused_res = focus_fn(hwnd=existing_vis[0]["hwnd"])
                    focused_ok = bool(focused_res.get("ok"))
                except Exception as exc:
                    focused_res = {"ok": False, "error": str(exc)}
                    focused_ok = False
        return {
            "ok": True if focused_ok is not False else False,
            "op": "open",
            "target": app_id,
            "label": app_cfg.get("label", app_id),
            "already_running": True,
            "launched": False,
            "window_ready": True,
            "action": if_running,
            "pids": sorted(existing_pids),
            "focused_ok": focused_ok,
            "focused": focused_res,
            "map_requested": resolved_map,
            "map_verified_on_disk": bool(resolved_map),
            "error": (focused_res or {}).get("error") if focused_ok is False else None,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    if dry_run:
        return {
            "ok": True,
            "op": "open",
            "target": app_id,
            "label": app_cfg.get("label", app_id),
            "dry_run": True,
            "launched": False,
            "cmd": cmd,
            "cwd": cwd,
            "map_requested": resolved_map,
            "map_verified_on_disk": bool(resolved_map),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    if on_first_action is not None:
        on_first_action()

    proc, detached_ok, breakaway_err = _launch_detached(cmd, cwd=cwd)
    time.sleep(0.08)
    rc = proc.poll()
    if rc is not None and rc != 0:
        return {
            "ok": False,
            "op": "open",
            "target": app_id,
            "label": app_cfg.get("label", app_id),
            "launched": False,
            "detached_from_job": detached_ok,
            "breakaway_error": breakaway_err,
            "error": f"PROCESS_EXITED_IMMEDIATELY: exit_code={rc}",
            "cmd": cmd,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    wait_win_sec = step["wait_window_sec"]
    appeared_window: dict[str, Any] | None = None
    window_ready: bool | None = None
    if wait_win_sec > 0:
        w_dead = time.monotonic() + wait_win_sec
        while time.monotonic() < w_dead:
            cur_pids = {pp.pid for pp in _pin_app_processes(app_cfg)} | {int(proc.pid)}
            vis = [
                w for w in _windows_for_pids(cur_pids, window_class=app_cfg.get("window_class"))
                if w["visible"] and w["title"]
                and (w["hwnd"] not in existing_hwnds_before or w["pid"] == int(proc.pid))
            ]
            if vis:
                appeared_window = {"hwnd": vis[0]["hwnd"], "title": vis[0]["title"], "pid": vis[0]["pid"]}
                window_ready = True
                break
            _abortable_sleep(0.05)
        if appeared_window is None:
            window_ready = False

    ok_final = not (step["require_window"] and window_ready is not True)
    return {
        "ok": ok_final,
        "op": "open",
        "target": app_id,
        "label": app_cfg.get("label", app_id),
        "launched": True,
        "pid": int(proc.pid),
        "detached_from_job": detached_ok,
        "breakaway_error": breakaway_err,
        "window_ready": window_ready,
        "window": appeared_window,
        "map_requested": resolved_map,
        "map_verified_on_disk": bool(resolved_map),
        "map_loaded_confirmed": False if resolved_map else None,
        "cmd": cmd,
        "error": f"WINDOW_NOT_READY within {wait_win_sec}s" if not ok_final else None,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def execute_system_plan(
    plan: PreparedPlan,
    focus_fn: Callable[..., dict[str, Any]] | None = None,
    req_start_monotonic: float | None = None,
    lock_wait_ms: int = 0,
    abort_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute a pre-validated `PreparedPlan` with honest end-to-end timing from request entry.

    v7.3: `abort_event` (physical Esc) is checked before every step and inside polling loops
    (close wait, window wait, `wait`). On abort the plan stops immediately, never force-kills,
    and reports `aborted=True` + `outcome_unknown` for the interrupted step.
    """
    t_base = req_start_monotonic if req_start_monotonic is not None else time.monotonic()
    results: list[dict[str, Any]] = []
    prev_ev = getattr(_EXEC_CTX, "abort_event", None)
    _EXEC_CTX.abort_event = abort_event
    try:
        return _execute_system_plan_inner(plan, focus_fn, t_base, lock_wait_ms, results)
    finally:
        _EXEC_CTX.abort_event = prev_ev


def _execute_system_plan_inner(
    plan: PreparedPlan,
    focus_fn: Callable[..., dict[str, Any]] | None,
    t_base: float,
    lock_wait_ms: int,
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    first_action_ms: int | None = None
    failed_step: dict[str, Any] | None = None
    aborted = False

    def _mark_first_action() -> None:
        nonlocal first_action_ms
        if first_action_ms is None:
            first_action_ms = int((time.monotonic() - t_base) * 1000)

    for idx, step in enumerate(plan.steps):
        op = step["op"]
        if _abort_requested():
            aborted = True
            failed_step = {"ok": False, "op": op, "error": "ABORTED_BY_USER_ESC", "step_index": idx, "not_started": True}
            break
        try:
            res = _run_system_step(op, step, plan, focus_fn, _mark_first_action)
        except SystemAbort:
            aborted = True
            res = {
                "ok": False,
                "op": op,
                "aborted": True,
                "outcome_unknown": op != "wait",
                "error": "ABORTED_BY_USER_ESC",
            }
        res["step_index"] = idx
        results.append(res)
        if aborted:
            failed_step = res
            break
        if not res.get("ok"):
            failed_step = res
            if plan.stop_on_error:
                break

    return {
        "ok": failed_step is None,
        "preset": plan.preset,
        "dry_run": plan.dry_run,
        "aborted": aborted,
        "steps_executed": len(results),
        "steps_total": len(plan.steps),
        "lock_wait_ms": lock_wait_ms,
        "first_action_ms": first_action_ms,
        "total_ms": int((time.monotonic() - t_base) * 1000),
        "error": failed_step.get("error") if failed_step else None,
        "failed_step_index": failed_step.get("step_index") if failed_step else None,
        "results": results,
    }


def _run_system_step(
    op: str,
    step: dict[str, Any],
    plan: PreparedPlan,
    focus_fn: Callable[..., dict[str, Any]] | None,
    _mark_first_action: Callable[[], None],
) -> dict[str, Any]:
    if op == "status":
        _mark_first_action()
        return _exec_status(step, plan.cfg)
    if op == "open":
        return _exec_open(step, plan.cfg, dry_run=plan.dry_run, focus_fn=focus_fn, on_first_action=_mark_first_action)
    if op == "close":
        return _exec_close_pinned(
            app_id=step["app_id"],
            app_cfg=plan.cfg["apps"][step["app_id"]],
            timeout_sec=step["timeout_sec"],
            force=step["force"],
            dry_run=plan.dry_run,
            on_first_action=_mark_first_action,
        )
    if op == "remember_tabs":
        return _exec_remember_tabs(step, plan.cfg, dry_run=plan.dry_run, on_first_action=_mark_first_action)
    if op == "close_and_remember_tabs":
        return _exec_close_and_remember_tabs(step, plan.cfg, dry_run=plan.dry_run, on_first_action=_mark_first_action)
    if op == "restore_tabs":
        return _exec_restore_tabs(step, plan.cfg, dry_run=plan.dry_run, on_first_action=_mark_first_action)
    if op == "wait":
        _mark_first_action()
        if not plan.dry_run:
            _abortable_sleep(step["sec"])
        return {
            "ok": True,
            "op": "wait",
            "sec": step["sec"],
            "dry_run": plan.dry_run,
            "elapsed_ms": int(step["sec"] * 1000) if not plan.dry_run else 0,
        }
    return {"ok": False, "op": op, "error": f"UNKNOWN_OP: {op!r}"}  # pragma: no cover


def run_system_steps(
    steps: list[dict[str, Any]] | None = None,
    preset: str | None = None,
    dry_run: Any = False,
    stop_on_error: Any = True,
    config_path: pathlib.Path | str | None = None,
    focus_fn: Callable[..., dict[str, Any]] | None = None,
    req_start_monotonic: float | None = None,
    lock_wait_ms: int = 0,
) -> dict[str, Any]:
    """Convenience wrapper: prepare + execute in one call."""
    t_base = req_start_monotonic if req_start_monotonic is not None else time.monotonic()
    try:
        plan = prepare_system_plan(
            steps=steps,
            preset=preset,
            dry_run=dry_run,
            stop_on_error=stop_on_error,
            config_path=config_path,
        )
    except PlanValidationError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "lock_wait_ms": lock_wait_ms,
            "first_action_ms": None,
            "total_ms": int((time.monotonic() - t_base) * 1000),
        }
    return execute_system_plan(plan, focus_fn=focus_fn, req_start_monotonic=t_base, lock_wait_ms=lock_wait_ms)

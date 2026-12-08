"""Windows desktop tools for local MCP clients."""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import http.client
import json
import os
import pathlib
import secrets
import select
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import urllib3
from fastmcp import FastMCP
from fastmcp.utilities.types import Image as McpImage
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

from desktop_guidance import TOOL_HINT, Operator, app_guide, guide_language, startup_instructions

HERE = pathlib.Path(__file__).resolve().parent
from runtime_paths import HTTP_PORT, ORIGIN, TOKEN_PATH, VERSION, current_session_id
import telegram_ops  # noqa: E402

DAEMON_URL = "http://" + ORIGIN
PYTHONW = pathlib.Path(sys.executable).with_name("pythonw.exe")
_SESSION_ID = current_session_id()
_MUTATING_PATHS = frozenset({
    "/batch", "/system_run", "/folder_open", "/recipe", "/guide",
    "/hud", "/preview", "/quiet_window", "/clipboard", "/resume", "/shutdown",
})


def _read_token() -> str:
    try:
        return TOKEN_PATH.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


CLIENT_ENSURE_MUTEX_NAME = "Local\\FastDesktopPublicClientEnsureMutex"
_HTTP_POOL = urllib3.HTTPConnectionPool("127.0.0.1", HTTP_PORT, maxsize=6, block=False, retries=False)
_KA_LOCK = threading.Lock()
_KA_CONN: http.client.HTTPConnection | None = None
_KA_VERIFIED_SOCK: Any = None


def _reset_ka_conn_locked() -> None:
    global _KA_CONN, _KA_VERIFIED_SOCK
    if _KA_CONN is not None:
        try:
            _KA_CONN.close()
        except Exception:
            pass
    _KA_CONN = None
    _KA_VERIFIED_SOCK = None


def _ka_verify_on_conn_locked(conn: http.client.HTTPConnection, *, allow_any_version: bool = False) -> bool:
    """Authenticate THIS exact TCP socket via HMAC challenge-response BEFORE sending X-FastDesktop-Token."""
    global _KA_VERIFIED_SOCK
    if conn.sock is not None and conn.sock is _KA_VERIFIED_SOCK:
        return True
    challenge = secrets.token_hex(16)
    conn.timeout = 0.8
    if conn.sock is not None:
        conn.sock.settimeout(0.8)
    conn.request(
        "GET",
        f"/health?challenge={challenge}",
        headers={
            "Host": ORIGIN,
            "X-FastDesktop-Challenge": challenge,
            "Connection": "keep-alive",
        },
    )
    resp = conn.getresponse()
    raw = resp.read()
    if resp.status != 200:
        return False
    data = json.loads(raw.decode("utf-8"))
    if not _verify_health_identity(data, challenge, allow_any_version=allow_any_version):
        return False
    if conn.sock is None:
        return False
    _KA_VERIFIED_SOCK = conn.sock
    return True


def _sock_is_dead_idle(sock: Any) -> bool:
    """Zero-cost check whether an idle keep-alive socket already received EOF/FIN from daemon."""
    if sock is None:
        return True
    try:
        rlist, _, xlist = select.select([sock], [], [sock], 0.0)
        return bool(rlist or xlist)
    except Exception:
        return True


def _daemon_health(challenge: str | None = None) -> dict[str, Any] | None:
    try:
        path = f"/health?challenge={challenge}" if challenge else "/health"
        headers: dict[str, str] = {"Host": ORIGIN}
        if challenge:
            headers["X-FastDesktop-Challenge"] = challenge
        r = _HTTP_POOL.request("GET", path, headers=headers, timeout=urllib3.Timeout(connect=0.5, read=0.8), retries=False)
        if r.status != 200:
            return None
        return json.loads(r.data.decode("utf-8"))
    except Exception:
        return None


def _verify_health_identity(data: dict[str, Any] | None, challenge: str, *, allow_any_version: bool = False) -> bool:
    """Verify via HMAC challenge-response that the loopback peer is genuinely our FastDesktop daemon in this session."""
    if not data or not data.get("ok"):
        return False
    if not allow_any_version and data.get("version") != VERSION:
        return False
    if "session_id" in data and _SESSION_ID >= 0:
        try:
            if int(data["session_id"]) != _SESSION_ID:
                return False
        except (TypeError, ValueError):
            return False
    tok = _read_token()
    if not tok:
        return False
    got_mac = str(data.get("challenge_hmac") or "")
    if not got_mac:
        return False
    ver = str(data.get("version") or "")
    if "session_id" in data:
        msg = f"fast-desktop:{ver}:{int(data['session_id'])}:{challenge}"
    else:
        if not allow_any_version:
            return False
        msg = f"fast-desktop:{ver}:{challenge}"
    exp_mac = hmac.new(tok.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(got_mac, exp_mac)


def _daemon_alive(*, allow_any_version: bool = False) -> bool:
    challenge = secrets.token_hex(16)
    data = _daemon_health(challenge)
    return _verify_health_identity(data, challenge, allow_any_version=allow_any_version)


def _ensure_daemon() -> bool:
    if _daemon_alive():
        return True
    k32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
    h_mtx = None
    if k32 is not None:
        k32.CreateMutexW.argtypes = (ctypes.c_void_p, wt.BOOL, wt.LPCWSTR)
        k32.CreateMutexW.restype = wt.HANDLE
        k32.WaitForSingleObject.argtypes = (wt.HANDLE, wt.DWORD)
        k32.WaitForSingleObject.restype = wt.DWORD
        k32.ReleaseMutex.argtypes = (wt.HANDLE,)
        k32.ReleaseMutex.restype = wt.BOOL
        k32.CloseHandle.argtypes = (wt.HANDLE,)
        k32.CloseHandle.restype = wt.BOOL
        h_mtx = k32.CreateMutexW(None, False, CLIENT_ENSURE_MUTEX_NAME)
        if not h_mtx:
            return False
        wr = k32.WaitForSingleObject(h_mtx, 7000)
        if wr not in (0, 0x00000080):  # Do NOT proceed on timeout — avoid concurrent duplicate spawns
            k32.CloseHandle(h_mtx)
            return _daemon_alive()
    try:
        # Hold client mutex across spawn AND readiness wait so a second client never spawns a duplicate
        if _daemon_alive():
            return True
        cur = _daemon_health()
        if cur:
            return False
        DETACHED = 0x00000008 | 0x00000200 | 0x08000000
        subprocess.Popen(
            [str(PYTHONW), str(HERE / "daemon.py")],
            cwd=str(HERE),
            creationflags=DETACHED,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if _daemon_alive():
                return True
            time.sleep(0.08)
        return False
    finally:
        if h_mtx and k32 is not None:
            k32.ReleaseMutex(h_mtx)
            k32.CloseHandle(h_mtx)


def _daemon_req(
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 35.0,
    *,
    operator: Operator | None = None,
    allow_any_version: bool = False,
) -> dict[str, Any]:
    global _KA_CONN
    tok = _read_token()
    if not tok:
        _ensure_daemon()
        tok = _read_token()
        if not tok:
            return {"ok": False, "error": "FastDesktop daemon token missing on disk"}
    method = "GET" if payload is None else "POST"
    body: bytes | None = None
    if payload is not None:
        if operator:
            payload = {**payload, "operator": operator}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    mutating = path in _MUTATING_PATHS and not (path == "/quiet_window" and isinstance(payload, dict) and payload.get("op") == "screenshot")

    # Fast path: reuse HMAC-verified HTTP/1.1 keep-alive TCP socket (0 extra /health round-trips!)
    with _KA_LOCK:
        for attempt in range(2):
            sent_request = False
            try:
                if _KA_CONN is not None and _KA_CONN.sock is not None and _sock_is_dead_idle(_KA_CONN.sock):
                    _reset_ka_conn_locked()
                if _KA_CONN is None or _KA_CONN.sock is None:
                    _reset_ka_conn_locked()
                    _KA_CONN = http.client.HTTPConnection("127.0.0.1", HTTP_PORT, timeout=1.5)
                    if not _ka_verify_on_conn_locked(_KA_CONN, allow_any_version=allow_any_version):
                        _reset_ka_conn_locked()
                        if attempt == 0 and not allow_any_version and _ensure_daemon():
                            continue
                        return {"ok": False, "error": f"FastDesktop daemon v{VERSION} is unavailable, unverified, outdated, or busy mid-lease"}
                elif _KA_CONN.sock is not _KA_VERIFIED_SOCK:
                    if not _ka_verify_on_conn_locked(_KA_CONN, allow_any_version=allow_any_version):
                        _reset_ka_conn_locked()
                        if attempt == 0 and not allow_any_version and _ensure_daemon():
                            continue
                        return {"ok": False, "error": "FastDesktop daemon identity verification failed"}
                if _KA_CONN.sock is None or _KA_CONN.sock is not _KA_VERIFIED_SOCK:
                    _reset_ka_conn_locked()
                    if attempt == 0 and not allow_any_version and _ensure_daemon():
                        continue
                    return {"ok": False, "error": "FastDesktop daemon socket lost verification before request"}
                tok = _read_token()
                if not tok:
                    return {"ok": False, "error": "FastDesktop daemon token missing on disk"}
                headers = {"X-FastDesktop-Token": tok, "Host": ORIGIN, "Connection": "keep-alive"}
                if body is not None:
                    headers["Content-Type"] = "application/json; charset=utf-8"
                eff_timeout = max(0.5, float(timeout))
                _KA_CONN.timeout = eff_timeout
                _KA_CONN.sock.settimeout(eff_timeout)
                sent_request = True
                _KA_CONN.request(method, path, body=body, headers=headers)
                r = _KA_CONN.getresponse()
                raw_txt = r.read().decode("utf-8", errors="replace")
                if r.will_close:
                    _reset_ka_conn_locked()
                if r.status == 200:
                    data = json.loads(raw_txt)
                    return data if isinstance(data, dict) else {"ok": True, "data": data}
                try:
                    data = json.loads(raw_txt)
                    if isinstance(data, dict):
                        data.setdefault("http_status", r.status)
                        return data
                    return {"ok": False, "http_status": r.status, "body": data}
                except Exception:
                    return {"ok": False, "http_status": r.status, "error": f"HTTP {r.status}: {raw_txt[:200]}"}
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError, ConnectionRefusedError) as exc:
                _reset_ka_conn_locked()
                # NEVER auto-retry a mutating request after request() was sent — daemon may have already executed it!
                if attempt == 0 and (not mutating or not sent_request):
                    if _ensure_daemon():
                        continue
                out_d: dict[str, Any] = {"ok": False, "error": f"daemon transport error on {path}: {exc}"}
                if mutating and sent_request:
                    out_d["outcome_unknown"] = True
                return out_d
            except (http.client.HTTPException, TimeoutError, OSError, json.JSONDecodeError) as exc:
                _reset_ka_conn_locked()
                # If connect/HMAC verify timed out BEFORE sending the actual request (Windows loopback SYN timeout ~2s > 0.8s),
                # auto-spawn the daemon on attempt 0!
                if attempt == 0 and not sent_request:
                    if _ensure_daemon():
                        continue
                out: dict[str, Any] = {"ok": False, "error": f"daemon transport error on {path}: {exc}"}
                if mutating and sent_request:
                    out["outcome_unknown"] = True
                return out
    return {"ok": False, "error": f"FastDesktop daemon unreachable on {path}"}


mcp = FastMCP("fast-desktop", instructions=startup_instructions())

_RO_LOCAL = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_MUT_LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
_MUT_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
_MUT_OPEN = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)


def _error_result(res: dict[str, Any], shot_obj: dict[str, Any] | None = None) -> CallToolResult:
    """Wrap failed daemon replies (including HTTP 423 Esc pause) as MCP isError=True while preserving full JSON and optional frame."""
    content: list[Any] = [TextContent(type="text", text=json.dumps(res, ensure_ascii=False))]
    if isinstance(shot_obj, dict) and shot_obj.get("jpeg_b64"):
        if shot_obj.get("meta") is not None:
            content.append(TextContent(type="text", text=f"meta: {shot_obj.get('meta')}"))
        content.append(ImageContent(type="image", data=str(shot_obj["jpeg_b64"]), mimeType="image/jpeg"))
    return CallToolResult(content=content, isError=True)


def _dict_or_error(res: dict[str, Any]) -> dict[str, Any] | CallToolResult:
    if isinstance(res, dict) and res.get("ok") is False:
        return _error_result(res)
    return res


mcp.tool(app_guide, annotations=_RO_LOCAL, description=app_guide.__doc__ + " " + TOOL_HINT)


@mcp.tool(output_schema=None, annotations=_MUT_DESTRUCTIVE)
def system_run(
    steps: list[dict[str, Any]] | None = None,
    preset: str | None = None,
    dry_run: bool = False,
    stop_on_error: bool = True,
    idempotency_key: str | None = None,
    operator: Operator | None = None,
) -> dict[str, Any] | CallToolResult:
    """Run configured application steps, or inspect a plan with dry_run=True."""
    return _dict_or_error(_daemon_req(
        "/system_run",
        {
            "steps": steps,
            "preset": preset,
            "dry_run": dry_run,
            "stop_on_error": stop_on_error,
            "idempotency_key": idempotency_key,
        },
        timeout=105.0,
        operator=operator,
    ))


# ==============================================================================
# Universal System Verbs (v6.1)
# ==============================================================================
@mcp.tool(output_schema=None, annotations=_RO_LOCAL)
def desktop_find(
    query: str,
    roots: list[str] | None = None,
    kind: str = "any",
    limit: int = 30,
) -> dict[str, Any] | CallToolResult:
    """Fast local file/folder search across Desktop/Downloads (or custom roots) without stealing window focus or opening Explorer."""
    return _dict_or_error(_daemon_req("/desktop_find", {"query": query, "roots": roots, "kind": kind, "limit": limit}, timeout=12.0))


@mcp.tool(output_schema=None, annotations=_MUT_LOCAL)
def folder_open(path: str, select: bool = False) -> dict[str, Any] | CallToolResult:
    """Open a local folder (or reveal a file with select=True) in Windows Explorer ONLY on explicit user request."""
    return _dict_or_error(_daemon_req("/folder_open", {"path": path, "select": select}, timeout=8.0))


@mcp.tool(output_schema=None, annotations=_MUT_DESTRUCTIVE)
def recipe(
    mode: str = "list",
    op: str | None = None,
    name: str | None = None,
    from_last: int = 1,
    batches: list[dict[str, Any]] | None = None,
    description: str = "",
    allow_fragile: bool = False,
    overwrite: bool = False,
    dry_run: bool = False,
    inspect_after: bool | dict[str, Any] = True,
    operator: Operator | None = None,
) -> dict[str, Any] | list[Any] | CallToolResult:
    """Replayable routines with ZERO model turns (v7.4).

    After a multi-step UI task succeeded once, call recipe(mode="save", name="...", from_last=N) to compile the last N
    successful batch calls into stable UIA selectors (snapshot mark_ids -> name/automation_id/control_type + process window).
    Next time call recipe(mode="run", name="...") instead of re-driving the UI turn by turn (seconds instead of minutes).
    Steps with raw coordinates / grid cells / expired snapshots are refused unless allow_fragile=true.
    Modes: list | save | run | show | delete (alias `op` also accepted). Replay goes through the normal validated /batch path (Esc, shield, guards).
    """
    eff_mode = (op or mode or "list").strip().lower()
    body: dict[str, Any] = {
        "mode": eff_mode,
        "name": name,
        "from_last": from_last,
        "description": description,
        "allow_fragile": allow_fragile,
        "overwrite": overwrite,
        "dry_run": dry_run,
        "inspect_after": inspect_after,
    }
    if batches is not None:
        body["batches"] = batches
    res = _daemon_req("/recipe", body, timeout=600.0, operator=operator)
    shot_obj = res.pop("screenshot", None) if isinstance(res, dict) else None
    if isinstance(shot_obj, dict) and shot_obj.get("error") and isinstance(res, dict):
        res["screenshot_error"] = shot_obj["error"]
    if isinstance(res, dict) and res.get("ok") is False:
        return _error_result(res, shot_obj)
    if isinstance(shot_obj, dict) and shot_obj.get("jpeg_b64"):
        jpg = base64.b64decode(shot_obj["jpeg_b64"])
        return [json.dumps(res, ensure_ascii=False), f"meta: {shot_obj.get('meta')}", McpImage(data=jpg, format="jpeg")]
    return res


# ==============================================================================
# Desktop Control & HUD Tools
# ==============================================================================
@mcp.tool(output_schema=None, annotations=_MUT_LOCAL)
def guide(
    mode: str = "show",
    op: str | None = None,
    text: str = "",
    title_badge: str | None = None,
    snapshot_id: str | None = None,
    mark_id: int | None = None,
    grid_cell: str | None = None,
    pixel: list[int] | None = None,
    title: str | None = None,
    hwnd: int | None = None,
    name: str | None = None,
    automation_id: str | None = None,
    control_type: str | None = None,
    rect: list[int] | None = None,
    point: list[int] | None = None,
    items: list[dict[str, Any]] | None = None,
    accent: str = "amber",
    placement: str = "auto",
    replace: bool = True,
    dismiss_on_click: bool = False,
    capture_visible: bool = False,
    timeout_sec: float = 0.0,
    id: str | None = None,
    language: str = "auto",
    exact_name: bool = True,
) -> dict[str, Any] | CallToolResult:
    """Highlight a UI target on screen with a high-contrast pulsing ring and translucent speech-bubble callout.

    Use language="en" or "ru" to match the person; write text in their language.
    Use when the user asks "show me where to click" / "explain what's where" instead of clicking for them.
    - The highlight ring is 100% click-through so the user can click right on the highlighted control.
    - The translucent dark-glass callout bubble has a triangular pointer aimed at the target, automatically dodges
      out of the way if the mouse hovers its body (so it never blocks clicking UI underneath), and has a close 'x'
      button; pressing Esc also dismisses all active guides instantly without pausing FastDesktop.
    - Named controls match exactly by default. Use control_type to distinguish roles or exact_name=False for a partial name.
    - Target by `snapshot_id` + `mark_id`/`grid_cell`/`pixel`, OR by live UIA selector (`title`/`hwnd` + `name`/
      `automation_id`/`control_type`), OR by screen `rect=[l,t,r,b]` / `point=[x,y]`, OR pass `items=[...]` (up to 8)
      to label multiple controls at once.
    - Modes: `show` | `clear` | `list` (alias `op` also accepted). Accents: `amber` | `cyan` | `coral` | `green` | `violet`.
    """
    body: dict[str, Any] = {
        "mode": (op or mode or "show").strip().lower(),
        "text": text,
        "title_badge": title_badge,
        "language": language,
        "exact_name": exact_name,
        "accent": accent,
        "placement": placement,
        "replace": replace,
        "dismiss_on_click": dismiss_on_click,
        "capture_visible": capture_visible,
        "timeout_sec": timeout_sec,
    }
    for k, v in (
        ("snapshot_id", snapshot_id),
        ("mark_id", mark_id),
        ("grid_cell", grid_cell),
        ("pixel", pixel),
        ("title", title),
        ("hwnd", hwnd),
        ("name", name),
        ("automation_id", automation_id),
        ("control_type", control_type),
        ("rect", rect),
        ("point", point),
        ("items", items),
        ("id", id),
    ):
        if v is not None:
            body[k] = v
    return _dict_or_error(_daemon_req("/guide", body, timeout=20.0))


@mcp.tool(output_schema=None, annotations=_MUT_LOCAL)
def hud_status(phase: str = "tool", text: str = "", focus_goal: str | None = None, hold_sec: float = 45.0, operator: Operator | None = None) -> dict[str, Any] | CallToolResult:
    """Update the bottom-left status panel with the current step and elapsed time."""
    return _dict_or_error(_daemon_req("/hud", {"phase": phase, "text": text, "focus_goal": focus_goal, "hold_sec": hold_sec}, operator=operator))


@mcp.tool(output_schema=None, annotations=_MUT_LOCAL)
def preview_glow(sec: float = 3.5, shield: bool = True, display: int | None = None) -> dict[str, Any] | CallToolResult:
    """Preview the full translucent glow border, HUD, phantom cursor, and mouse shield (press Esc to abort)."""
    eff_sec = max(0.1, min(float(sec), 15.0))
    return _dict_or_error(_daemon_req("/preview", {"sec": sec, "shield": shield, "display": display}, timeout=eff_sec + 5.0))


@mcp.tool(output_schema=None, annotations=_RO_LOCAL)
def displays() -> dict[str, Any] | CallToolResult:
    """List active monitors and all top-level windows (including minimized, with HWND, PID, and process name)."""
    return _dict_or_error(_daemon_req("/displays", None, timeout=5.0))


@mcp.tool(output_schema=None, annotations=_MUT_DESTRUCTIVE)
def quiet_window(title: str | None = None, op: str = "screenshot", x: int = 0, y: int = 0, button: str = "left", max_width: int = 960, inline: bool = False, hwnd: int | None = None, match_mode: str = "substring", operator: Operator | None = None) -> list[Any] | CallToolResult:
    """Capture or click a window WITHOUT taking over the screen or moving the user's physical mouse."""
    res = _daemon_req("/quiet_window", {"title": title or "", "hwnd": hwnd, "match_mode": match_mode, "op": op, "x": x, "y": y, "button": button, "max_width": max_width, "inline": inline}, operator=operator)
    if isinstance(res, dict) and res.get("ok") is False:
        return _error_result(res)
    if op == "screenshot" and res.get("ok") and res.get("jpeg_b64"):
        jpg = base64.b64decode(res.pop("jpeg_b64"))
        return [f"meta: {res.get('meta')}", McpImage(data=jpg, format="jpeg")]
    return [json.dumps(res, ensure_ascii=False)]


@mcp.tool(output_schema=None, annotations=_MUT_LOCAL)
def focus_window(title: str | None = None, hwnd: int | None = None, match_mode: str = "substring", operator: Operator | None = None) -> dict[str, Any] | CallToolResult:
    """Bring window matching `title` (or exact `hwnd`) to foreground, restoring it if minimized."""
    label = title or (f"hwnd={hwnd}" if hwnd is not None else "")
    desc = f"Focus window {label}" if guide_language() == "en" else f"Фокус окна {label}"
    act: dict[str, Any] = {"op": "focus", "match_mode": match_mode}
    if title is not None:
        act["title"] = title
    if hwnd is not None:
        act["hwnd"] = hwnd
    return _dict_or_error(_daemon_req("/batch", {"actions": [act], "shield": False, "min_glow_sec": 0.0, "description": desc}, operator=operator))


@mcp.tool(output_schema=None, annotations=_MUT_DESTRUCTIVE)
def clipboard(mode: str = "info", text: str | None = None, paths: list[str] | None = None) -> dict[str, Any] | CallToolResult:
    """Inspect or modify Windows clipboard ('info', 'get', 'set', 'set_files') via the interactive daemon.

    Use mode='set_files' with `paths=[...]` to place 1..10 local files as CF_HDROP for instant Ctrl+V attachment.
    """
    return _dict_or_error(_daemon_req("/clipboard", {"mode": mode, "text": text, "paths": paths}))


@mcp.tool(output_schema=None, annotations=_MUT_OPEN)
def telegram(
    op: str = "status",
    target: str | None = None,
    targets: list[str] | None = None,
    query: str | None = None,
    scope: str = "global",
    expect_chat: str | None = None,
    text: str | None = None,
    files: list[str] | None = None,
    caption: str | None = None,
    confirm_send: bool = False,
    open_info: bool = False,
    delay_sec: float = 3.0,
    checkpoint_path: str | None = None,
    skip_done: bool = True,
    scroll_dy: int = 0,
    snapshot_id: str | None = None,
    pixel: list[int] | None = None,
    grid_cell: str | None = None,
    copy_mode: str = "text",
    download_method: str = "context",
    wait_sec: float = 15.0,
    limit: int = 10,
    select_first: bool = True,
    include_screenshot: bool = True,
    operator: Operator | None = None,
) -> list[Any] | CallToolResult:
    """API-free Telegram Desktop 7.x automation (read, search, inspect accounts, download, draft-first post/send).

    Operations (`op`):
    - `status`: read-only check of Telegram window, current chat title, and recent files in Downloads/Telegram Desktop.
    - `open`: jump to `target` ('saved', '@username', 'https://t.me/...', 'tg://...', or chat name search).
    - `inspect_account`: read-only check of one `target` or a batch `targets` (up to 50, paced with delay_sec>=1.5 + jitter, checkpoint_path resume, auto-stop on FloodWait/Esc). Parses existence, account type (user/bot/channel/group/deleted), online/last-seen bucket, `is_alive`, and optional Info bio (`open_info=True`).
    - `search`: search `query` with `scope='global'` (chats/global) or `scope='chat'` (inside current/target chat via Ctrl+F), returning OCR + screenshot.
    - `read`: read current/target chat via OCR + grid screenshot (optional `scroll_dy`), or copy exact message text/link with `snapshot_id` + `pixel`/`grid_cell` (`copy_mode='text'|'link'`).
    - `download`: trigger download at `snapshot_id` + `pixel`/`grid_cell` (`download_method='context'|'click'`) and wait for the completed file in Downloads/Telegram Desktop.
    - `draft`: safe default — verifies `expect_chat` against Telegram's live window title, attaches `files` via CF_HDROP + Ctrl+V and/or pastes `text`/`caption`, NEVER presses Send, returns verification screenshot.
    - `send`: requires `expect_chat` match AND `confirm_send=True` (unless Saved Messages). Only pass `confirm_send=True` after explicit user approval.
    """
    res, jpg_bytes = telegram_ops.run_telegram_op(
        _daemon_req,
        op=op,
        target=target,
        targets=targets,
        query=query,
        scope=scope,
        expect_chat=expect_chat,
        text=text,
        files=files,
        caption=caption,
        confirm_send=confirm_send,
        open_info=open_info,
        delay_sec=delay_sec,
        checkpoint_path=checkpoint_path,
        skip_done=skip_done,
        scroll_dy=scroll_dy,
        snapshot_id=snapshot_id,
        pixel=pixel,
        grid_cell=grid_cell,
        copy_mode=copy_mode,
        download_method=download_method,
        wait_sec=wait_sec,
        limit=limit,
        select_first=select_first,
        include_screenshot=include_screenshot,
        operator=operator,
    )
    if isinstance(res, dict) and res.get("ok") is False:
        return _error_result(res)
    out: list[Any] = [json.dumps(res, ensure_ascii=False)]
    if jpg_bytes:
        out.append(McpImage(data=jpg_bytes, format="jpeg"))
    return out


@mcp.tool(output_schema=None, annotations=_RO_LOCAL)
def screenshot(display: int | None = None, region: tuple[int, int, int, int] | None = None, max_width: int | None = 860, quality: int = 58, inline: bool = True) -> list[Any] | CallToolResult:
    """Fast JPEG screenshot via interactive daemon.

    Default `inline=True` auto-fits <=9.4 KB so MCP clients render the image inline quickly in the same turn.
    Pass `inline=False` to disable the 9.4 KB size cap (still returned inline as an image; pass `max_width=None` for native width).
    """
    reg_list = list(region) if region is not None else None
    res = _daemon_req("/screenshot", {"display": display, "region": reg_list, "max_width": max_width, "quality": quality, "inline": inline})
    if isinstance(res, dict) and res.get("ok") is False:
        return _error_result(res)
    if res.get("ok") and res.get("jpeg_b64"):
        jpg = base64.b64decode(res.pop("jpeg_b64"))
        return [f"meta: {res.get('meta')}", McpImage(data=jpg, format="jpeg")]
    return [json.dumps(res, ensure_ascii=False)]


@mcp.tool(output_schema=None, annotations=_MUT_LOCAL)
def resume_control(pause_id: str) -> dict[str, Any] | CallToolResult:
    """Resume screen control AFTER user pressed physical Esc (HTTP 423 PAUSED_BY_USER_ESC).

    ONLY call this after stopping, asking the user whether to continue/adjust/cancel, and receiving explicit user confirmation.
    Pass the exact `pause_id` returned by the 423 pause response.
    """
    return _dict_or_error(_daemon_req("/resume", {"pause_id": pause_id}, timeout=5.0))


@mcp.tool(output_schema=None, annotations=_RO_LOCAL)
def ui_inspect(
    title: str | None = None,
    hwnd: int | None = None,
    match_mode: str = "substring",
    screenshot: str | bool = "auto",
    som: bool = True,
    grid_fallback: str = "auto",
    grid_cols: int = 8,
    grid_rows: int = 6,
    capture_mode: str = "auto",
    interactive_only: bool = True,
    include_offscreen: bool = False,
    include_elements: bool = False,
    max_elements: int = 100,
    max_depth: int = 18,
    max_width: int = 1100,
    quality: int = 64,
    inline: bool = True,
    filter_text: str | None = None,
    control_types: list[str] | None = None,
    zoom_snapshot_id: str | None = None,
    zoom_cell: str | None = None,
    zoom_region: list[int] | None = None,
    operator: Operator | None = None,
) -> str | list[Any]:
    """Inspect a window via native Windows UI Automation (UIA-first) + automatic Set-of-Mark/Grid screenshot fallback + 1:1 Zoom.

    app_guide() returns desktop usage tips and available app guides. operator identifies the current caller for the HUD.
    Default `screenshot="auto"` returns fast text-only `compact_tree` for standard UIA windows (<100ms, no truncation)
    and automatically attaches an annotated inline JPEG with grid (A1..H6) for GPU/Slate/OpenGL/canvas/game apps (UE5, Blender, Figma, Bannerlord).
    Default `inline=True` fits screenshots <=9.4 KB so the image arrives directly in the same turn without an extra `read_file`.
    For tiny 4K/game UI: call a 2nd `ui_inspect(zoom_snapshot_id="ui-...", zoom_cell="D3")` (or `zoom_region=[l,t,r,b]`) for an instant 1:1 crop with mini-grid A1..D4 and a new child `snapshot_id` for exact `click_ui(grid_cell=...)` or `click_ui(pixel=[u,v])`.
    Pass `screenshot=True` to force a SoM screenshot, or `interactive_only=False` to also read static page text.
    """
    res = _daemon_req("/ui_inspect", {
        "title": title,
        "hwnd": hwnd,
        "match_mode": match_mode,
        "screenshot": screenshot,
        "som": som,
        "grid_fallback": grid_fallback,
        "grid_cols": grid_cols,
        "grid_rows": grid_rows,
        "capture_mode": capture_mode,
        "interactive_only": interactive_only,
        "include_offscreen": include_offscreen,
        "include_elements": include_elements,
        "max_elements": max_elements,
        "max_depth": max_depth,
        "max_width": max_width,
        "quality": quality,
        "inline": inline,
        "filter_text": filter_text,
        "control_types": control_types,
        "zoom_snapshot_id": zoom_snapshot_id,
        "zoom_cell": zoom_cell,
        "zoom_region": zoom_region,
    }, timeout=25.0, operator=operator)
    if isinstance(res, dict) and res.get("ok") is False:
        return _error_result(res)
    if res.get("ok") and res.get("jpeg_b64"):
        jpg = base64.b64decode(res.pop("jpeg_b64"))
        return [json.dumps(res, ensure_ascii=False), McpImage(data=jpg, format="jpeg")]
    return json.dumps(res, ensure_ascii=False)


@mcp.tool(output_schema=None, annotations=_MUT_OPEN)
def batch(
    actions: list[dict[str, Any]],
    description: str = "",
    shield: bool = True,
    restore_cursor: bool = True,
    min_glow_sec: float = 0.7,
    glow_display: int | None = None,
    screenshot_display: int | None = None,
    screenshot_region: tuple[int, int, int, int] | None = None,
    screenshot_max_width: int | None = 860,
    screenshot_quality: int = 58,
    screenshot_inline: bool = True,
    check_clipboard: bool = False,
    owner: str | None = None,
    lease_id: str | None = None,
    inspect_after: bool | dict[str, Any] | None = None,
    operator: Operator | None = None,
) -> list[Any]:
    """Execute atomic desktop & 3D/game actions via FastDesktop Daemon v7.4. All steps are pre-validated before step 0.

    app_guide() returns desktop usage tips and available app guides. operator identifies the current caller for the HUD.
    SPEED RULE (v7.4): get the verified result in the SAME call instead of a separate ui_inspect turn:
    - inspect_after=true -> returns `after` = fresh text-only UIA tree of the foreground window (also on failure).
    - inspect_after={"diff_from":"ui-...","max_elements":60,"filter_text":"...","hwnd":123} -> returns only what changed
      (+ added / - removed / ~ changed toggle/value/enabled) vs the earlier snapshot.
    - Any step may carry skip_if={...condition...}: the step is skipped instantly if the state is already reached.
    - wait_any{"conditions":[cond,...],"timeout":5,"stop_on":[1]} waits for the FIRST matching condition (no blind wait()).
      Condition = UI {"name"|"automation_id"|"control_type"|"mark_id"+"snapshot_id", "title"?, "expect":"exists|gone",
      "toggle":"on|off", "value_equals"|"value_contains", "enabled", "label"} OR window {"window":"title","state":"exists|gone|foreground"}.
    - screenshot_display/screenshot_region now also returns a frame when the batch FAILS (never after Esc).

    For an unfamiliar window use inspect_after={"hwnd":123,"feedback":"auto"}: returns named controls or a protected
    image plus locally recognized labels and their positions. "visual" also requests the image in text-rich windows.
    For repeated visual decisions on a familiar layout, "image" returns the protected picture without OCR.
    OCR x/y mark the top-left of each label in visual_text.size. For click_ui(pixel), use coordinates in the
    displayed JPEG (meta.img_size). Check the image when OCR is ambiguous.
    The action result and the subsequent observation have separate statuses. Do not retry an action because observation failed.

    Exact op schemas:
    - focus / assert_window / open_uri / launch: focus{"title"|"hwnd"}, launch{"cmd":"notepad.exe","args"?:[],"cwd"?:".","env"?:{}}, open_uri{"uri":"..."}
    - wait_window: {"op":"wait_window", "title":"Notepad"|"hwnd":123, "state":"foreground|exists|gone", "timeout":4.0} (NO *wildcards*)
    - key / key_hold: key{"keys":"ctrl+t","scancode":false}, key_hold{"key":"w","ms":1500,"scancode":true,"mods":["shift"],"target_hwnd":123}
    - mouse_rel / mouse_hold (3D camera & attacks): mouse_rel{"dx":400,"dy":0,"ms":250,"steps":14,"mods":["grave"],"target_hwnd":123}, mouse_hold{"button":"left|right","ms":500,"mods":["alt"],"move":{"dx":300,"dy":0,"steps":12}}
    - burst_capture (async frame burst during next action): {"op":"burst_capture","count":6,"interval_ms":90,"dir":"C:\\...","prefix":"swing","region":[l,t,r,b]}
    - type / invoke_ui / type_ui / click_ui / hover_ui / scroll_ui / wait_ui / assert_ui:
      click_ui{"snapshot_id":"ui-...","mark_id":5 | "grid_cell":"D3" | "pixel":[u,v]},
      hover_ui{"snapshot_id":"ui-...","mark_id":5 | "grid_cell":"D3" | "pixel":[u,v]},
      scroll_ui{"snapshot_id":"ui-...","mark_id":5 | "grid_cell":"D3" | "pixel":[u,v],"dy":-5,"dx":0},
      invoke_ui{"snapshot_id":"ui-...","mark_id":5}, type_ui{"snapshot_id":"...","mark_id":5,"text":"...","clear":true,"enter":false,"verify_value":false},
      wait_ui/assert_ui{"title":"...","name":"...","expect":"exists|gone","value_contains":"...","value_equals":"...","timeout":4.0}
    - click / move / scroll / drag / click_rel / wait / wait_clipboard / assert_clipboard_seq.
    If user presses physical Esc, daemon returns HTTP 423 (`user_paused: true`, `pause_id`): STOP immediately, ask the user, and call `resume_control(pause_id)` ONLY after user confirmation.
    """
    req_body: dict[str, Any] = {
        "actions": actions,
        "description": description,
        "owner": owner or description or "mcp-batch",
        "shield": shield,
        "restore_cursor": restore_cursor,
        "min_glow_sec": min_glow_sec,
        "max_duration_sec": 75.0,
        "glow_display": glow_display if glow_display is not None else screenshot_display,
    }
    if lease_id is not None:
        req_body["lease_id"] = lease_id
    if inspect_after not in (None, False):
        req_body["inspect_after"] = inspect_after
    if screenshot_display is not None:
        req_body["screenshot_display"] = screenshot_display
    if screenshot_region is not None:
        req_body["screenshot_region"] = list(screenshot_region)
    if screenshot_display is not None or screenshot_region is not None:
        req_body["screenshot_max_width"] = screenshot_max_width
        req_body["screenshot_quality"] = screenshot_quality
        req_body["screenshot_inline"] = screenshot_inline
    res = _daemon_req("/batch", req_body, timeout=90.0, operator=operator)
    if res.get("ok") and check_clipboard:
        res["clipboard"] = _daemon_req("/clipboard", {"mode": "info"})
    shot_obj = res.pop("screenshot", None) if isinstance(res, dict) else None
    if isinstance(shot_obj, dict) and shot_obj.get("error") and isinstance(res, dict):
        res["screenshot_error"] = shot_obj["error"]
    if isinstance(res, dict) and res.get("ok") is False:
        return _error_result(res, shot_obj)
    out: list[Any] = [json.dumps(res, ensure_ascii=False)]
    if isinstance(shot_obj, dict) and shot_obj.get("jpeg_b64"):
        jpg = base64.b64decode(shot_obj["jpeg_b64"])
        out.append(f"meta: {shot_obj.get('meta')}")
        out.append(McpImage(data=jpg, format="jpeg"))
    return out


if __name__ == "__main__":
    if sys.argv[1:] == ["--stop"]:
        if _daemon_alive(allow_any_version=True):
            result = _daemon_req("/shutdown", {}, allow_any_version=True)
            if not result.get("ok"):
                raise SystemExit(result.get("error", "Could not stop the desktop service"))
        raise SystemExit(0)
    if not _ensure_daemon():
        raise SystemExit("FastDesktop could not start in this Windows session. Check the local port and try again.")
    mcp.run(transport="stdio", show_banner=False)

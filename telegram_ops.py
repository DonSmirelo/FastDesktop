"""Telegram Desktop automation helpers for FastDesktop (API-free, fail-closed, draft-first).

Designed for Telegram Desktop 7.x on Windows:
- Uses Win32 window title (`<chat> – (N)`) as a zero-ms verified chat-identity check.
- Uses safe `tg://resolve` / `tg://privatepost` deep links for instant navigation.
- Uses UIA for buttons/search/chat-list items and local Windows OCR (`screen_text`) on
  focused crops for the Qt message/profile canvas.
- Uses Windows `CF_HDROP` clipboard (`set_files`) + `Ctrl+V` for instant file attachments.
- Enforces draft-first safety: sending outside Saved Messages requires explicit `confirm_send=True`
  plus an exact `expect_chat` match against the live Telegram window title.
"""
from __future__ import annotations

import base64
import datetime as _dt
import io
import json
import os
import pathlib
import random
import re
import time
import urllib.parse
from typing import Any, Callable

from PIL import Image

import screen_text

DaemonReqFn = Callable[..., dict[str, Any]]

_BIDI_STRIP = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\ufeff\u2066\u2067\u2068\u2069"
_LEADING_UNREAD_RE = re.compile(r"^\((\d+)\)\s*")
_TRAILING_UNREAD_RE = re.compile(r"\s+[–—-]\s+\((\d+)\)\s*$")
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_DATE_DMY_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})\b")

_SAVED_ALIASES = frozenset({"saved", "saved messages", "избранное", "сохранённые", "сохраненные"})
_TEMP_DL_SUFFIXES = (".tmp", ".part", ".crdownload", ".download", ".partial")

_MIN_BATCH_DELAY_SEC = 1.5
_MAX_BATCH_TARGETS = 50


def parse_telegram_title(raw_title: str) -> dict[str, Any]:
    """Parse Telegram Desktop window title into clean chat name + unread counts."""
    s = (raw_title or "").strip()
    unread_in_chat: int | None = None
    total_unread: int | None = None

    m_lead = _LEADING_UNREAD_RE.match(s)
    if m_lead:
        unread_in_chat = int(m_lead.group(1))
        s = s[m_lead.end():]

    m_trail = _TRAILING_UNREAD_RE.search(s)
    if m_trail:
        total_unread = int(m_trail.group(1))
        s = s[:m_trail.start()]

    s = s.strip(_BIDI_STRIP + " \t")
    # Strip trailing "Telegram" if window has no open chat
    is_no_chat = (not s) or (s.lower() == "telegram")
    chat_name = "" if is_no_chat else s
    is_saved = chat_name.lower() in _SAVED_ALIASES
    return {
        "raw_title": raw_title or "",
        "chat_name": chat_name,
        "unread_in_chat": unread_in_chat,
        "total_unread": total_unread,
        "is_saved_messages": is_saved,
    }


def _chat_name_matches(actual: str, expected: str) -> bool:
    a = (actual or "").strip(_BIDI_STRIP + " \t").lower()
    e = (expected or "").strip(_BIDI_STRIP + " \t").lower()
    if not a or not e:
        return False
    if e in _SAVED_ALIASES and a in _SAVED_ALIASES:
        return True
    if a == e:
        return True
    # Allow substring match only if expected is >= 3 chars and not ambiguous single-word noise
    return len(e) >= 3 and (e in a)


def normalize_target(target: str) -> dict[str, Any]:
    """Convert @username, t.me URL, tg:// URI, 'saved', or search query into a normalized action spec."""
    raw = (target or "").strip()
    if not raw:
        return {"kind": "empty"}
    low = raw.lower()
    if low in _SAVED_ALIASES:
        return {"kind": "saved", "label": "Saved Messages"}

    if low.startswith("tg://"):
        parsed = urllib.parse.urlsplit(raw)
        qs = urllib.parse.parse_qs(parsed.query)
        dom = (qs.get("domain") or [""])[0]
        return {"kind": "uri", "uri": raw, "domain": dom, "label": f"@{dom}" if dom else raw}

    # Handle https://t.me/... or t.me/... or telegram.me/...
    url_cand = raw
    if re.match(r"^(?:t\.me|telegram\.me)/", low):
        url_cand = "https://" + raw
    if url_cand.lower().startswith(("http://t.me/", "https://t.me/", "http://telegram.me/", "https://telegram.me/")):
        parsed = urllib.parse.urlsplit(url_cand)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 3 and parts[0].lower() == "c" and parts[1].isdigit() and parts[2].isdigit():
            uri = f"tg://privatepost?channel={parts[1]}&post={parts[2]}"
            return {"kind": "uri", "uri": uri, "domain": "", "label": raw}
        if parts and not parts[0].startswith("+") and parts[0].lower() != "joinchat":
            dom = parts[0].lstrip("@")
            if _USERNAME_RE.match(dom):
                uri = f"tg://resolve?domain={urllib.parse.quote(dom)}"
                if len(parts) >= 2 and parts[1].isdigit():
                    uri += f"&post={parts[1]}"
                return {"kind": "uri", "uri": uri, "domain": dom, "label": f"@{dom}"}

    if raw.startswith("@"):
        dom = raw[1:].strip()
        if _USERNAME_RE.match(dom):
            return {"kind": "uri", "uri": f"tg://resolve?domain={urllib.parse.quote(dom)}", "domain": dom, "label": f"@{dom}"}

    # Bare valid ASCII Telegram username (only if no spaces and matches Telegram username rules)
    if " " not in raw and _USERNAME_RE.match(raw):
        return {"kind": "uri", "uri": f"tg://resolve?domain={urllib.parse.quote(raw)}", "domain": raw, "label": f"@{raw}"}

    return {"kind": "search", "query": raw, "label": raw}


def default_downloads_dir() -> pathlib.Path:
    env_dir = (os.environ.get("FASTDESKTOP_TELEGRAM_DOWNLOADS") or "").strip()
    if env_dir:
        p = pathlib.Path(env_dir)
        if p.exists() and p.is_dir():
            return p
    tg_dl = pathlib.Path.home() / "Downloads" / "Telegram Desktop"
    if tg_dl.exists() and tg_dl.is_dir():
        return tg_dl
    return pathlib.Path.home() / "Downloads"


def list_recent_downloads(dl_dir: pathlib.Path, limit: int = 10) -> list[dict[str, Any]]:
    if not dl_dir.exists() or not dl_dir.is_dir():
        return []
    items: list[tuple[float, dict[str, Any]]] = []
    try:
        with os.scandir(dl_dir) as it:
            for ent in it:
                try:
                    if not ent.is_file(follow_symlinks=False):
                        continue
                    st = ent.stat(follow_symlinks=False)
                    items.append((
                        float(st.st_mtime),
                        {
                            "path": ent.path,
                            "name": ent.name,
                            "size_bytes": int(st.st_size),
                            "mtime": round(float(st.st_mtime), 2),
                        },
                    ))
                except OSError:
                    continue
    except OSError:
        return []
    items.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _, row in items[:max(1, min(int(limit), 50))]]


def _snapshot_downloads(dl_dir: pathlib.Path) -> dict[str, tuple[int, float]]:
    snap: dict[str, tuple[int, float]] = {}
    if not dl_dir.exists() or not dl_dir.is_dir():
        return snap
    try:
        with os.scandir(dl_dir) as it:
            for ent in it:
                try:
                    if ent.is_file(follow_symlinks=False):
                        st = ent.stat(follow_symlinks=False)
                        snap[ent.name.lower()] = (int(st.st_size), float(st.st_mtime))
                except OSError:
                    continue
    except OSError:
        pass
    return snap


def _wait_new_download(
    dl_dir: pathlib.Path,
    before: dict[str, tuple[int, float]],
    wait_sec: float = 15.0,
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + max(1.0, min(float(wait_sec), 60.0))
    stable_seen: dict[str, tuple[int, int]] = {}  # key -> (last_size, stable_ticks)
    while time.monotonic() < deadline:
        cur: list[tuple[str, str, int, float]] = []
        try:
            with os.scandir(dl_dir) as it:
                for ent in it:
                    try:
                        if not ent.is_file(follow_symlinks=False):
                            continue
                        low = ent.name.lower()
                        if any(low.endswith(suf) for suf in _TEMP_DL_SUFFIXES):
                            continue
                        st = ent.stat(follow_symlinks=False)
                        sz = int(st.st_size)
                        mt = float(st.st_mtime)
                        prev = before.get(low)
                        if prev is None or mt > prev[1] + 0.05 or sz != prev[0]:
                            if sz > 0:
                                cur.append((low, ent.path, sz, mt))
                    except OSError:
                        continue
        except OSError:
            pass

        ready: list[dict[str, Any]] = []
        for low, full_p, sz, mt in cur:
            prev_sz, ticks = stable_seen.get(low, (-1, 0))
            if sz == prev_sz:
                ticks += 1
            else:
                ticks = 0
            stable_seen[low] = (sz, ticks)
            if ticks >= 2:
                ready.append({
                    "path": full_p,
                    "name": pathlib.Path(full_p).name,
                    "size_bytes": sz,
                    "mtime": round(mt, 2),
                })
        if ready:
            ready.sort(key=lambda r: r["mtime"], reverse=True)
            return ready
        time.sleep(0.35)
    return []


def _find_telegram_window(daemon_req: DaemonReqFn) -> dict[str, Any] | None:
    disp = daemon_req("/displays", None, timeout=5.0)
    if not disp.get("ok"):
        return None
    wins = disp.get("windows") or []
    tg_wins = [w for w in wins if str(w.get("process") or "").lower() == "telegram" and not w.get("cloaked")]
    if not tg_wins:
        return None
    non_min = [w for w in tg_wins if not w.get("minimized")]
    return non_min[0] if non_min else tg_wins[0]


_OCR_ROW_SEG_RE = re.compile(r"^\d+:\s*(.*)$")


def _extract_ocr_texts(ocr: Any) -> list[str]:
    """Extract clean text strings in reading order from screen_text.read() output ('rows' or 'lines')."""
    if not isinstance(ocr, dict):
        return []
    out: list[str] = []
    if isinstance(ocr.get("rows"), list):
        for row in ocr["rows"]:
            s = str(row or "")
            parts = s.split(" | ")
            # Format: "y=12 | 45: Label 1 | 210: Label 2"
            for seg in parts[1:] if (parts and parts[0].startswith("y=")) else parts:
                m = _OCR_ROW_SEG_RE.match(seg.strip())
                txt = (m.group(1) if m else seg).strip()
                if txt:
                    out.append(txt)
    elif isinstance(ocr.get("lines"), list):
        for it in ocr["lines"]:
            txt = str((it.get("text") if isinstance(it, dict) else it) or "").strip()
            if txt:
                out.append(txt)
    return out


def _ocr_crop_from_b64(
    jpeg_b64: str,
    rel_box: tuple[float, float, float, float] | None = None,
    *,
    upscale: float = 2.0,
) -> tuple[list[str], list[str], tuple[int, int]]:
    """Decode JPEG bytes, optionally crop relative [x0, y0, x1, y1], upscale small UI text for crisp Windows OCR."""
    img = Image.open(io.BytesIO(base64.b64decode(jpeg_b64))).convert("RGB")
    w, h = img.size
    if rel_box is not None:
        x0 = max(0, min(w - 1, int(round(w * rel_box[0]))))
        y0 = max(0, min(h - 1, int(round(h * rel_box[1]))))
        x1 = max(x0 + 1, min(w, int(round(w * rel_box[2]))))
        y1 = max(y0 + 1, min(h, int(round(h * rel_box[3]))))
        crop = img.crop((x0, y0, x1, y1))
    else:
        crop = img
    if upscale > 1.05 and max(crop.size) < 1200:
        scale = min(upscale, 1500.0 / max(1, max(crop.size)))
        if scale > 1.05:
            crop = crop.resize((int(round(crop.width * scale)), int(round(crop.height * scale))), Image.Resampling.LANCZOS)
    ocr = screen_text.read(crop)
    texts = _extract_ocr_texts(ocr)
    rows = [str(r) for r in (ocr.get("rows") or [])] if isinstance(ocr, dict) else []
    return texts, rows, (w, h)


def parse_account_status(
    header_lines: list[str],
    popup_lines: list[str],
    info_lines: list[str],
    *,
    title_chat: str,
    domain: str,
    now_date: _dt.date | None = None,
) -> dict[str, Any]:
    """Classify Telegram account liveness/type from window title + OCR text of header/popup/info."""
    all_popup = " | ".join(popup_lines).lower()
    all_header = " | ".join(header_lines).lower()
    all_info = " | ".join(info_lines).lower()
    combined = f"{all_popup} | {all_header} | {all_info}"

    # 1. FloodWait / rate-limit detection (highest priority — stop batch immediately!)
    if any(tok in combined for tok in (
        "too many requests",
        "flood_wait",
        "flood wait",
        "try again later",
        "слишком много запросов",
        "попробуйте позже",
    )):
        return {
            "exists": None,
            "account_type": "unknown",
            "display_name": title_chat,
            "status_raw": "FLOOD_WAIT",
            "activity_bucket": "unknown",
            "is_alive": False,
            "flood_wait": True,
            "bio": "",
        }

    # 2. Not found popup (Telegram Desktop shows "Sorry, this user doesn't seem to exist." / "Username not found" / etc.)
    if any(tok in all_popup or tok in all_header for tok in (
        "username not found",
        "no user has",
        "there is no telegram account",
        "doesn't seem to exist",
        "does not exist",
        "not found",
        "не найдено",
        "не найден",
        "аккаунт не существует",
        "не существует",
    )):
        return {
            "exists": False,
            "account_type": "not_found",
            "display_name": "",
            "status_raw": "not_found",
            "activity_bucket": "not_found",
            "is_alive": False,
            "flood_wait": False,
            "bio": "",
        }

    # 3. Deleted account
    title_low = (title_chat or "").lower()
    if any(tok in title_low or tok in all_header for tok in ("deleted account", "удалённый аккаунт", "удаленный аккаунт")):
        return {
            "exists": False,
            "account_type": "deleted",
            "display_name": title_chat,
            "status_raw": "Deleted Account",
            "activity_bucket": "deleted",
            "is_alive": False,
            "flood_wait": False,
            "bio": "",
        }

    # 4. Find status line in header / info (skip display-name line matching title_chat)
    status_raw = ""
    candidates = list(header_lines) + list(info_lines[:10])
    status_markers = (
        "last seen", "online", "subscriber", "member",
        "в сети", "был", "подписчик", "участник",
        "monthly users", "пользователей в месяц", "service notifications",
    )
    for line in candidates:
        ll = line.strip().lower()
        if not ll or (title_low and ll == title_low):
            continue
        if ll in ("bot", "бот") or ll.endswith(" bot") or ll.endswith(" бот") or any(m in ll for m in status_markers):
            status_raw = line.strip()
            break

    sl = status_raw.lower()
    account_type = "user"
    activity_bucket = "unknown"

    if any(m in sl for m in ("subscriber", "подписчик")):
        account_type = "channel"
        activity_bucket = "channel_or_group"
    elif any(m in sl for m in ("member", "участник")):
        account_type = "group"
        activity_bucket = "channel_or_group"
    elif sl == "bot" or sl == "бот" or " bot" in sl or "monthly users" in sl or "пользователей в месяц" in sl:
        account_type = "bot"
        activity_bucket = "bot"
    elif sl in ("online", "в сети") or sl.startswith("online") or sl.startswith("в сети"):
        activity_bucket = "online"
    elif any(m in sl for m in ("recently", "недавно")):
        activity_bucket = "recently"
    elif any(m in sl for m in ("within a week", "на этой неделе")):
        activity_bucket = "within_week"
    elif any(m in sl for m in ("within a month", "в этом месяце")):
        activity_bucket = "within_month"
    elif any(m in sl for m in ("long time ago", "давно")):
        activity_bucket = "long_ago"
    elif any(m in sl for m in ("just now", "today", "yesterday", "minutes ago", "hours ago", "at ", "только что", "вчера", "сегодня", "минут назад", "час")):
        activity_bucket = "today_yesterday"
    else:
        dm = _DATE_DMY_RE.search(sl)
        if dm:
            try:
                day, mon, yr = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
                if yr < 100:
                    yr += 2000
                seen_dt = _dt.date(yr, mon, day)
                ref = now_date or _dt.date.today()
                delta = (ref - seen_dt).days
                if delta <= 1:
                    activity_bucket = "today_yesterday"
                elif delta <= 7:
                    activity_bucket = "within_week"
                elif delta <= 31:
                    activity_bucket = "within_month"
                else:
                    activity_bucket = "long_ago"
            except ValueError:
                pass

    # Extract bio from info_lines if present (lines between "Bio" / "О себе" and next section)
    bio = ""
    if info_lines:
        for i, ln in enumerate(info_lines):
            if ln.strip().lower() in ("bio", "о себе"):
                # In Telegram Desktop Info panel, the bio text sits immediately ABOVE the "Bio" label
                if i > 0:
                    bio = info_lines[i - 1].strip()
                break

    display_name = title_chat or (header_lines[0] if header_lines else "")
    is_alive = (account_type == "user") and (activity_bucket in ("online", "today_yesterday", "recently", "within_week"))

    return {
        "exists": True,
        "account_type": account_type,
        "display_name": display_name,
        "status_raw": status_raw,
        "activity_bucket": activity_bucket,
        "is_alive": is_alive,
        "flood_wait": False,
        "bio": bio,
    }


def _find_telegram_exe() -> str | None:
    candidates = [
        pathlib.Path(os.environ.get("APPDATA", "")) / "Telegram Desktop" / "Telegram.exe",
        pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "Telegram Desktop" / "Telegram.exe",
        pathlib.Path(r"C:\Program Files\Telegram Desktop\Telegram.exe"),
    ]
    for c in candidates:
        try:
            if c.exists() and c.is_file():
                return str(c)
        except OSError:
            continue
    return None


def _ensure_telegram_visible(daemon_req: DaemonReqFn, *, operator: Any = None) -> dict[str, Any]:
    """Ensure Telegram Desktop has a visible top-level window (wakes it cleanly from Windows system tray)."""
    win = _find_telegram_window(daemon_req)
    if win is not None:
        return {"ok": True, "window": win, "hwnd": int(win["hwnd"]), "woke_from_tray": False}
    exe = _find_telegram_exe()
    if not exe:
        return {"ok": False, "error": "Telegram Desktop window not found (tray/closed) and Telegram.exe not located"}
    r = daemon_req("/batch", {
        "actions": [
            {"op": "launch", "cmd": exe},
            {"op": "wait_window", "process": "Telegram", "state": "exists", "timeout": 7.0},
            {"op": "wait", "ms": 350},
        ],
        "description": "Telegram: wake from tray / launch",
        "owner": "telegram:wake",
        "shield": False,
        "min_glow_sec": 0.0,
    }, timeout=15.0, operator=operator)
    if not r.get("ok"):
        return r
    win2 = _find_telegram_window(daemon_req)
    if win2 is None:
        return {"ok": False, "error": "Telegram launched/woke but visible window was not found"}
    return {"ok": True, "window": win2, "hwnd": int(win2["hwnd"]), "woke_from_tray": True}


def _open_target_in_telegram(
    daemon_req: DaemonReqFn,
    target: str,
    *,
    operator: Any = None,
    select_first: bool = True,
) -> dict[str, Any]:
    spec = normalize_target(target)
    kind = spec["kind"]
    if kind == "empty":
        return {"ok": False, "error": "target is empty"}

    if kind == "saved":
        woke = _ensure_telegram_visible(daemon_req, operator=operator)
        if not woke.get("ok"):
            return woke
        actions: list[dict[str, Any]] = [
            {"op": "focus", "hwnd": woke["hwnd"]},
            {"op": "wait", "ms": 200},
            {"op": "key", "keys": "esc"},
            {"op": "wait", "ms": 180},
            {"op": "key", "keys": "esc"},
            {"op": "wait", "ms": 150},
            {"op": "key", "keys": "ctrl+0"},
            {"op": "wait", "ms": 420},
        ]
        res = daemon_req("/batch", {
            "actions": actions,
            "description": "Telegram: open Saved Messages",
            "owner": "telegram:open",
            "shield": True,
            "min_glow_sec": 0.0,
        }, timeout=20.0, operator=operator)
        if not res.get("ok"):
            return res
        parsed = parse_telegram_title(res.get("active_window") or "")
        return {
            "ok": True,
            "hwnd": res.get("active_hwnd") or woke["hwnd"],
            "active_chat": parsed["chat_name"],
            "is_saved_messages": parsed["is_saved_messages"],
            "window_title": parsed["raw_title"],
            "spec": spec,
        }

    if kind == "uri":
        # Wake from tray first if hidden so tg:// focuses cleanly and reliably
        _ensure_telegram_visible(daemon_req, operator=operator)
        actions = [
            {"op": "open_uri", "uri": spec["uri"]},
            {"op": "wait_window", "process": "Telegram", "state": "foreground", "timeout": 7.0},
            {"op": "wait", "ms": 800},
        ]
        res = daemon_req("/batch", {
            "actions": actions,
            "description": f"Telegram: open {spec['label'][:32]}",
            "owner": "telegram:open",
            "shield": True,
            "min_glow_sec": 0.0,
        }, timeout=25.0, operator=operator)
        if not res.get("ok"):
            return res
        parsed = parse_telegram_title(res.get("active_window") or "")
        return {
            "ok": True,
            "hwnd": res.get("active_hwnd"),
            "active_chat": parsed["chat_name"],
            "is_saved_messages": parsed["is_saved_messages"],
            "window_title": parsed["raw_title"],
            "spec": spec,
        }

    # kind == "search": use Telegram's Search Edit box via UIA (EN/RU)
    woke = _ensure_telegram_visible(daemon_req, operator=operator)
    if not woke.get("ok"):
        return woke
    hwnd = int(woke["hwnd"])
    cb_res = daemon_req("/clipboard", {"mode": "set", "text": spec["query"]}, timeout=5.0)
    if not cb_res.get("ok"):
        return cb_res

    r_esc = daemon_req("/batch", {
        "actions": [{"op": "focus", "hwnd": hwnd}, {"op": "wait", "ms": 150}, {"op": "key", "keys": "esc"}, {"op": "wait", "ms": 100}],
        "description": "Telegram: clear active overlay before search",
        "owner": "telegram:open",
        "shield": True,
        "min_glow_sec": 0.0,
    }, timeout=10.0, operator=operator)
    if not r_esc.get("ok"):
        return r_esc
    r_box = _click_telegram_edit_or_button(daemon_req, hwnd, ("Search", "Поиск"), "Edit", fallback_rel=(0.14, 0.055), operator=operator)
    if not r_box.get("ok"):
        return r_box

    actions = [
        {"op": "key", "keys": "ctrl+a", "allow_select_all": True},
        {"op": "key", "keys": "ctrl+v"},
        {"op": "wait", "ms": 550},
    ]
    if select_first:
        actions.extend([
            {"op": "key", "keys": "down"},
            {"op": "wait", "ms": 100},
            {"op": "key", "keys": "enter"},
            {"op": "wait", "ms": 350},
        ])
    res = daemon_req("/batch", {
        "actions": actions,
        "description": f"Telegram: search {spec['query'][:28]}",
        "owner": "telegram:open",
        "shield": True,
        "min_glow_sec": 0.0,
    }, timeout=25.0, operator=operator)
    if not res.get("ok"):
        return res
    parsed = parse_telegram_title(res.get("active_window") or "")
    return {
        "ok": True,
        "hwnd": res.get("active_hwnd") or hwnd,
        "active_chat": parsed["chat_name"],
        "is_saved_messages": parsed["is_saved_messages"],
        "window_title": parsed["raw_title"],
        "spec": spec,
    }


def _capture_telegram_frame(
    daemon_req: DaemonReqFn,
    hwnd: int,
    *,
    max_width: int | None = 1280,
    quality: int = 75,
    inline: bool = False,
    grid: bool = False,
    operator: Any = None,
) -> dict[str, Any]:
    return daemon_req("/ui_inspect", {
        "hwnd": int(hwnd),
        "screenshot": True,
        "som": False,
        "grid_fallback": "always" if grid else "never",
        "interactive_only": True,
        "max_elements": 60,
        "max_depth": 30,
        "max_width": max_width,
        "quality": quality,
        "inline": inline,
    }, timeout=15.0, operator=operator)


def _inspect_single_account(
    daemon_req: DaemonReqFn,
    target: str,
    *,
    open_info: bool = False,
    operator: Any = None,
) -> dict[str, Any]:
    spec = normalize_target(target)
    if spec["kind"] != "uri":
        return {
            "ok": False,
            "target": target,
            "error": "inspect_account expects @username, https://t.me/<username>, or tg://resolve?domain=...",
        }

    # Record previous chat title so we know if tg://resolve failed without changing chat
    prev_win = _find_telegram_window(daemon_req)
    prev_title = (prev_win or {}).get("title") or ""

    opened = _open_target_in_telegram(daemon_req, spec["uri"], operator=operator)
    if not opened.get("ok"):
        return {"ok": False, "target": target, "domain": spec.get("domain", ""), **opened}

    hwnd = int(opened["hwnd"])
    title_chat = opened["active_chat"]
    # Capture native full-res JPEG for crisp OCR of small gray Telegram status lines!
    shot = _capture_telegram_frame(daemon_req, hwnd, max_width=None, quality=90, inline=False, operator=operator)
    if not shot.get("ok") or not shot.get("jpeg_b64"):
        return {
            "ok": False,
            "target": target,
            "domain": spec.get("domain", ""),
            "active_chat": title_chat,
            "error": shot.get("error") or shot.get("meta", {}).get("screenshot_omitted_reason") or "screenshot unavailable",
        }

    jb64 = shot["jpeg_b64"]
    # Crop 1: chat header bar (top-middle/right pane: x=0.25..0.80, y=0.02..0.11)
    header_lines, _, _ = _ocr_crop_from_b64(jb64, (0.25, 0.02, 0.80, 0.11), upscale=2.0)
    # Crop 2: center + bottom toast/modal area (where "Username not found" / "Too many requests" appears)
    popup_lines, _, _ = _ocr_crop_from_b64(jb64, (0.25, 0.30, 0.78, 0.92), upscale=1.5)

    info_lines: list[str] = []
    parsed = parse_account_status(header_lines, popup_lines, info_lines, title_chat=title_chat, domain=spec.get("domain", ""))

    # Dismiss error popup with Esc if not_found or flood_wait so next account starts clean
    if parsed["account_type"] == "not_found" or parsed["flood_wait"]:
        daemon_req("/batch", {
            "actions": [{"op": "focus", "hwnd": hwnd}, {"op": "key", "keys": "esc"}, {"op": "wait", "ms": 150}],
            "description": "Telegram: dismiss alert popup",
            "owner": "telegram:inspect",
            "shield": False,
            "min_glow_sec": 0.0,
        }, timeout=8.0, operator=operator)
    elif open_info and parsed["exists"]:
        # Read right Info sidebar if requested (shows Bio, username, birthday, channel)
        right_lines, _, _ = _ocr_crop_from_b64(jb64, (0.76, 0.02, 0.99, 0.58), upscale=2.0)
        if not any(tok in " ".join(right_lines).lower() for tok in ("user info", "channel info", "group info", "bot info", "информация")):
            r_info = _click_telegram_edit_or_button(daemon_req, hwnd, ("Info", "Информация"), "Button", operator=operator)
            if r_info.get("ok"):
                time.sleep(0.28)
                shot2 = _capture_telegram_frame(daemon_req, hwnd, max_width=None, quality=90, inline=False, operator=operator)
                if shot2.get("ok") and shot2.get("jpeg_b64"):
                    right_lines, _, _ = _ocr_crop_from_b64(shot2["jpeg_b64"], (0.76, 0.02, 0.99, 0.60), upscale=2.0)
        info_lines = right_lines
        parsed = parse_account_status(header_lines, popup_lines, info_lines, title_chat=title_chat, domain=spec.get("domain", ""))

    # Guard: if window title stayed identical to previous chat after tg://resolve, check popup/toast again and never misattribute previous chat!
    title_unchanged = bool(prev_title and prev_title == opened.get("window_title"))
    if title_unchanged and parsed["exists"] and not parsed["flood_wait"]:
        dom_low = (spec.get("domain") or "").lower()
        header_blob = " ".join(header_lines + info_lines + popup_lines).lower()
        if not dom_low or (dom_low not in header_blob and dom_low not in title_chat.lower()):
            time.sleep(0.35)
            shot_re = _capture_telegram_frame(daemon_req, hwnd, max_width=None, quality=90, inline=False, operator=operator)
            if shot_re.get("ok") and shot_re.get("jpeg_b64"):
                pop2, _, _ = _ocr_crop_from_b64(shot_re["jpeg_b64"], (0.20, 0.25, 0.80, 0.94), upscale=1.5)
                parsed2 = parse_account_status(header_lines, pop2, info_lines, title_chat=title_chat, domain=dom_low)
                if parsed2["flood_wait"] or not parsed2["exists"]:
                    parsed = parsed2
            win_re = _find_telegram_window(daemon_req)
            if parsed["exists"] and not parsed["flood_wait"] and ((win_re or {}).get("title") or "") == prev_title:
                parsed = {
                    "exists": False,
                    "account_type": "not_found",
                    "display_name": "",
                    "status_raw": "not_found (chat unchanged)",
                    "activity_bucket": "not_found",
                    "is_alive": False,
                    "flood_wait": False,
                    "bio": "",
                }
                daemon_req("/batch", {
                    "actions": [{"op": "focus", "hwnd": hwnd}, {"op": "key", "keys": "esc"}, {"op": "wait", "ms": 120}],
                    "description": "Telegram: dismiss alert popup",
                    "owner": "telegram:inspect",
                    "shield": False,
                    "min_glow_sec": 0.0,
                }, timeout=8.0, operator=operator)
    return {
        "ok": True,
        "target": target,
        "domain": spec.get("domain", ""),
        **parsed,
        "header_ocr": header_lines[:8],
        "info_ocr": info_lines[:15] if open_info else [],
        "title_unchanged": title_unchanged,
    }


_FORBIDDEN_CHECKPOINT_PREFIXES = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
)


def _validate_checkpoint_path(raw: str) -> tuple[pathlib.Path | None, str | None]:
    s = str(raw or "").strip()
    if not s or any(c in s for c in ("\x00", "\r", "\n")):
        return None, "Invalid checkpoint_path"
    if s.startswith("\\\\") or s.startswith("//"):
        return None, "checkpoint_path blocks UNC/network paths"
    try:
        p = pathlib.Path(s).expanduser().resolve()
    except Exception as e:
        return None, f"Invalid checkpoint_path: {e}"
    if p.suffix.lower() != ".json":
        return None, "checkpoint_path must end with .json"
    low = str(p).lower()
    if any(low == pref or low.startswith(pref + "\\") for pref in _FORBIDDEN_CHECKPOINT_PREFIXES):
        return None, f"checkpoint_path in protected system directory is forbidden: {p}"
    return p, None


def _click_telegram_edit_or_button(
    daemon_req: DaemonReqFn,
    hwnd: int,
    names: tuple[str, ...],
    control_type: str,
    *,
    fallback_rel: tuple[float, float] | None = None,
    operator: Any = None,
) -> dict[str, Any]:
    for nm in names:
        r = daemon_req("/batch", {
            "actions": [
                {"op": "focus", "hwnd": hwnd},
                {"op": "wait", "ms": 120},
                {"op": "click_ui", "hwnd": hwnd, "name": nm, "control_type": control_type, "index": 0},
                {"op": "wait", "ms": 120},
            ],
            "description": f"Telegram: click {nm}",
            "owner": "telegram:ui",
            "shield": True,
            "min_glow_sec": 0.0,
        }, timeout=10.0, operator=operator)
        if r.get("ok"):
            return r
        if r.get("user_paused") or r.get("http_status") == 423:
            return r
    if fallback_rel is not None:
        return daemon_req("/batch", {
            "actions": [
                {"op": "focus", "hwnd": hwnd},
                {"op": "wait", "ms": 120},
                {"op": "click_rel", "hwnd": hwnd, "rx": fallback_rel[0], "ry": fallback_rel[1], "button": "left"},
                {"op": "wait", "ms": 120},
            ],
            "description": f"Telegram: fallback click {names[0]}",
            "owner": "telegram:ui",
            "shield": True,
            "min_glow_sec": 0.0,
        }, timeout=10.0, operator=operator)
    return {"ok": False, "error": f"Could not find Telegram control {names} ({control_type})"}


def _load_checkpoint(cp_path: pathlib.Path) -> dict[str, dict[str, Any]]:
    if not cp_path.exists():
        return {}
    done: dict[str, dict[str, Any]] = {}
    try:
        raw = cp_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            for row in data["results"]:
                key = str(row.get("domain") or row.get("target") or "").strip().lower()
                if key:
                    done[key] = row
    except Exception:
        return {}
    return done


def _save_checkpoint(cp_path: pathlib.Path, results: list[dict[str, Any]], meta: dict[str, Any]) -> None:
    cp_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cp_path.with_suffix(cp_path.suffix + ".tmp")
    payload = {"updated_at": _dt.datetime.now().isoformat(timespec="seconds"), "meta": meta, "results": results}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, cp_path)


def run_telegram_op(
    daemon_req: DaemonReqFn,
    *,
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
    operator: Any = None,
) -> tuple[dict[str, Any], bytes | None]:
    """Execute a Telegram Desktop operation via FastDesktop daemon. Returns (result_dict, optional_jpeg_bytes)."""
    mode = (op or "status").strip().lower()
    dl_dir = default_downloads_dir()

    if mode == "status":
        win = _find_telegram_window(daemon_req)
        parsed = parse_telegram_title((win or {}).get("title") or "")
        return {
            "ok": True,
            "op": "status",
            "running": win is not None,
            "window": win,
            "active_chat": parsed["chat_name"],
            "is_saved_messages": parsed["is_saved_messages"],
            "unread_in_chat": parsed["unread_in_chat"],
            "total_unread": parsed["total_unread"],
            "downloads_dir": str(dl_dir),
            "recent_downloads": list_recent_downloads(dl_dir, limit=limit),
        }, None

    if mode == "open":
        if not target:
            return {"ok": False, "error": "telegram op='open' requires target (@username, t.me URL, 'saved', or chat name)"}, None
        res = _open_target_in_telegram(daemon_req, target, operator=operator, select_first=select_first)
        if not res.get("ok"):
            return res, None
        jpg_bytes = None
        if include_screenshot and res.get("hwnd"):
            shot = _capture_telegram_frame(daemon_req, int(res["hwnd"]), max_width=960, quality=62, inline=True, grid=True, operator=operator)
            if shot.get("ok") and shot.get("jpeg_b64"):
                jpg_bytes = base64.b64decode(shot["jpeg_b64"])
                res["snapshot_id"] = shot.get("snapshot_id")
                res["meta"] = shot.get("meta")
        return res, jpg_bytes

    if mode == "inspect_account":
        batch_list = list(targets) if targets else ([target] if target else [])
        if not batch_list:
            return {"ok": False, "error": "inspect_account requires target or targets list"}, None
        if len(batch_list) > _MAX_BATCH_TARGETS:
            return {"ok": False, "error": f"Too many targets ({len(batch_list)}); max {_MAX_BATCH_TARGETS} per call for Telegram rate-limit safety"}, None

        cp_file: pathlib.Path | None = None
        done_map: dict[str, dict[str, Any]] = {}
        if checkpoint_path:
            cp_file, cp_err = _validate_checkpoint_path(checkpoint_path)
            if cp_err or cp_file is None:
                return {"ok": False, "error": cp_err or "Invalid checkpoint_path"}, None
            if skip_done:
                done_map = _load_checkpoint(cp_file)

        eff_delay = max(_MIN_BATCH_DELAY_SEC, min(float(delay_sec), 15.0))
        results: list[dict[str, Any]] = list(done_map.values())
        seen_keys = set(done_map.keys())
        checked_now = 0
        stopped_reason: str | None = None

        for idx, raw_t in enumerate(batch_list):
            spec = normalize_target(str(raw_t))
            key = (spec.get("domain") or str(raw_t)).strip().lower()
            if skip_done and key in seen_keys:
                continue
            if checked_now > 0:
                time.sleep(eff_delay + random.uniform(0.0, 0.85))
            row = _inspect_single_account(daemon_req, str(raw_t), open_info=open_info, operator=operator)
            if row.get("user_paused") or row.get("http_status") == 423:
                stopped_reason = "user_paused"
                if cp_file is not None:
                    _save_checkpoint(cp_file, results, {"stopped_reason": stopped_reason})
                return {
                    "ok": False,
                    "op": "inspect_account",
                    "user_paused": True,
                    "pause_id": row.get("pause_id"),
                    "http_status": 423,
                    "stopped_reason": stopped_reason,
                    "checked_now": checked_now,
                    "total_saved": len(results),
                    "checkpoint_path": str(cp_file) if cp_file else None,
                    "results": results,
                }, None
            results.append(row)
            seen_keys.add(key)
            checked_now += 1
            if cp_file is not None:
                _save_checkpoint(cp_file, results, {"checked_now": checked_now})
            if row.get("flood_wait"):
                stopped_reason = "flood_wait_detected"
                break

        alive_list = [r for r in results if r.get("is_alive")]
        failed_list = [r for r in results if not r.get("ok")]
        all_ok = (stopped_reason is None) and not (len(batch_list) == 1 and len(failed_list) == len(results))
        out_acc: dict[str, Any] = {
            "ok": all_ok,
            "op": "inspect_account",
            "checked_now": checked_now,
            "total_results": len(results),
            "alive_count": len(alive_list),
            "failed_count": len(failed_list),
            "stopped_reason": stopped_reason,
            "checkpoint_path": str(cp_file) if cp_file else None,
            "results": results,
        }
        if not all_ok and failed_list and not stopped_reason:
            out_acc["error"] = failed_list[0].get("error") or "inspect_account failed"
        return out_acc, None

    if mode == "search":
        q_str = (query or "").strip()
        if not q_str:
            return {"ok": False, "error": "telegram op='search' requires non-empty query"}, None
        sc = (scope or "global").strip().lower()
        if sc not in ("global", "chat"):
            return {"ok": False, "error": f"Invalid search scope={scope!r}; expected global|chat"}, None

        if sc == "chat" and target:
            opened = _open_target_in_telegram(daemon_req, target, operator=operator)
            if not opened.get("ok"):
                return opened, None
            hwnd = int(opened["hwnd"])
        else:
            win = _find_telegram_window(daemon_req)
            if not win:
                return {"ok": False, "error": "Telegram Desktop window not found"}, None
            hwnd = int(win["hwnd"])

        cb_res = daemon_req("/clipboard", {"mode": "set", "text": q_str}, timeout=5.0)
        if not cb_res.get("ok"):
            return cb_res, None

        if sc == "global":
            r_esc = daemon_req("/batch", {
                "actions": [{"op": "focus", "hwnd": hwnd}, {"op": "wait", "ms": 150}, {"op": "key", "keys": "esc"}, {"op": "wait", "ms": 100}],
                "description": "Telegram: clear before global search",
                "owner": "telegram:search",
                "shield": True,
                "min_glow_sec": 0.0,
            }, timeout=10.0, operator=operator)
            if not r_esc.get("ok"):
                return r_esc, None
            r_box = _click_telegram_edit_or_button(daemon_req, hwnd, ("Search", "Поиск"), "Edit", fallback_rel=(0.14, 0.055), operator=operator)
            if not r_box.get("ok"):
                return r_box, None
            actions = [
                {"op": "key", "keys": "ctrl+a", "allow_select_all": True},
                {"op": "key", "keys": "ctrl+v"},
                {"op": "wait", "ms": 650},
            ]
        else:
            actions = [
                {"op": "focus", "hwnd": hwnd},
                {"op": "wait", "ms": 180},
                {"op": "key", "keys": "ctrl+f"},
                {"op": "wait", "ms": 220},
                {"op": "key", "keys": "ctrl+a", "allow_select_all": True},
                {"op": "key", "keys": "ctrl+v"},
                {"op": "key", "keys": "enter"},
                {"op": "wait", "ms": 650},
            ]
        res = daemon_req("/batch", {
            "actions": actions,
            "description": f"Telegram: search({sc}) {q_str[:24]}",
            "owner": "telegram:search",
            "shield": True,
            "min_glow_sec": 0.0,
        }, timeout=20.0, operator=operator)
        if not res.get("ok"):
            return res, None

        shot = _capture_telegram_frame(daemon_req, hwnd, max_width=1024, quality=68, inline=True, grid=True, operator=operator)
        jpg_bytes = None
        ocr_lines: list[str] = []
        if shot.get("ok") and shot.get("jpeg_b64"):
            jpg_bytes = base64.b64decode(shot["jpeg_b64"])
            crop_box = (0.0, 0.08, 0.36, 0.95) if sc == "global" else (0.72, 0.08, 1.0, 0.95)
            ocr_lines, _, _ = _ocr_crop_from_b64(shot["jpeg_b64"], crop_box)
        return {
            "ok": True,
            "op": "search",
            "scope": sc,
            "query": q_str,
            "hwnd": hwnd,
            "snapshot_id": shot.get("snapshot_id"),
            "active_chat": parse_telegram_title(res.get("active_window") or "")["chat_name"],
            "ocr_results": ocr_lines[:40],
            "compact_tree": shot.get("compact_tree"),
            "meta": shot.get("meta"),
        }, jpg_bytes

    if mode == "read":
        if target:
            opened = _open_target_in_telegram(daemon_req, target, operator=operator)
            if not opened.get("ok"):
                return opened, None
            hwnd = int(opened["hwnd"])
        else:
            win = _find_telegram_window(daemon_req)
            if not win:
                return {"ok": False, "error": "Telegram Desktop window not found"}, None
            hwnd = int(win["hwnd"])

        # Copy exact message text/link via right-click context menu if pixel or grid_cell given
        if pixel is not None or grid_cell is not None:
            if not snapshot_id:
                return {"ok": False, "error": "read with pixel/grid_cell requires snapshot_id"}, None
            rclick: dict[str, Any] = {"op": "click_ui", "snapshot_id": snapshot_id, "button": "right"}
            if pixel is not None:
                rclick["pixel"] = list(pixel)
            else:
                rclick["grid_cell"] = grid_cell
            b_rc = daemon_req("/batch", {
                "actions": [{"op": "focus", "hwnd": hwnd}, {"op": "wait", "ms": 150}, rclick, {"op": "wait", "ms": 280}],
                "description": "Telegram: open message context menu",
                "owner": "telegram:read",
                "shield": True,
                "min_glow_sec": 0.0,
            }, timeout=15.0, operator=operator)
            if not b_rc.get("ok"):
                return b_rc, None

            # Try clicking "Copy Text" / "Copy Message Link" via UIA MenuItem (EN/RU)
            want_names = (
                ("Copy Message Link", "Copy Post Link", "Копировать ссылку")
                if (copy_mode or "text").lower() == "link"
                else ("Copy Text", "Copy Selected Text", "Копировать текст")
            )
            cb_before = daemon_req("/clipboard", {"mode": "info"}, timeout=5.0)
            seq_before = int(cb_before.get("seq", 0))
            clicked_item = None
            for nm in want_names:
                r_cl = daemon_req("/batch", {
                    "actions": [{"op": "click_ui", "hwnd": hwnd, "name": nm, "control_type": "MenuItem"}],
                    "description": f"Telegram: {nm}",
                    "owner": "telegram:read",
                    "shield": True,
                    "min_glow_sec": 0.0,
                }, timeout=8.0, operator=operator)
                if r_cl.get("ok"):
                    clicked_item = nm
                    break
            if not clicked_item:
                daemon_req("/batch", {"actions": [{"op": "key", "keys": "esc"}], "shield": False, "min_glow_sec": 0.0}, timeout=5.0)
                return {"ok": False, "error": f"Context menu item not found ({', '.join(want_names)})"}, None

            time.sleep(0.18)
            cb_get = daemon_req("/clipboard", {"mode": "get"}, timeout=5.0)
            return {
                "ok": True,
                "op": "read",
                "copied_via": clicked_item,
                "clipboard_changed": int(cb_get.get("seq", 0)) != seq_before,
                "text": cb_get.get("text"),
            }, None

        if scroll_dy:
            cur_w = _find_telegram_window(daemon_req)
            rect = (cur_w or {}).get("rect") or [0, 0, 1920, 1080]
            sx = int(rect[0] + (rect[2] - rect[0]) * 0.62)
            sy = int(rect[1] + (rect[3] - rect[1]) * 0.50)
            r_sc = daemon_req("/batch", {
                "actions": [
                    {"op": "focus", "hwnd": hwnd},
                    {"op": "wait", "ms": 120},
                    {"op": "scroll", "x": sx, "y": sy, "dy": int(scroll_dy)},
                    {"op": "wait", "ms": 250},
                ],
                "description": f"Telegram: scroll ({scroll_dy})",
                "owner": "telegram:read",
                "shield": True,
                "min_glow_sec": 0.0,
            }, timeout=15.0, operator=operator)
            if not r_sc.get("ok"):
                return r_sc, None

        shot = _capture_telegram_frame(daemon_req, hwnd, max_width=1280, quality=72, inline=include_screenshot, grid=True, operator=operator)
        if not shot.get("ok"):
            return shot, None
        jpg_bytes = base64.b64decode(shot["jpeg_b64"]) if shot.get("jpeg_b64") else None
        chat_ocr: list[str] = []
        if shot.get("jpeg_b64"):
            chat_ocr, _, _ = _ocr_crop_from_b64(shot["jpeg_b64"], (0.26, 0.02, 0.99, 0.94))
        cur_win = _find_telegram_window(daemon_req)
        return {
            "ok": True,
            "op": "read",
            "hwnd": hwnd,
            "snapshot_id": shot.get("snapshot_id"),
            "active_chat": parse_telegram_title((cur_win or {}).get("title") or "")["chat_name"],
            "chat_ocr": chat_ocr[:80],
            "meta": shot.get("meta"),
        }, (jpg_bytes if include_screenshot else None)

    if mode == "download":
        if not snapshot_id or (pixel is None and grid_cell is None):
            return {"ok": False, "error": "telegram op='download' requires snapshot_id and pixel=[u,v] or grid_cell"}, None
        win = _find_telegram_window(daemon_req)
        if not win:
            return {"ok": False, "error": "Telegram Desktop window not found"}, None
        hwnd = int(win["hwnd"])
        before = _snapshot_downloads(dl_dir)

        click_act: dict[str, Any] = {
            "op": "click_ui",
            "snapshot_id": snapshot_id,
            "button": "right" if (download_method or "context").lower() == "context" else "left",
        }
        if pixel is not None:
            click_act["pixel"] = list(pixel)
        else:
            click_act["grid_cell"] = grid_cell

        r_clk = daemon_req("/batch", {
            "actions": [{"op": "focus", "hwnd": hwnd}, {"op": "wait", "ms": 150}, click_act, {"op": "wait", "ms": 300}],
            "description": "Telegram: trigger download",
            "owner": "telegram:download",
            "shield": True,
            "min_glow_sec": 0.0,
        }, timeout=15.0, operator=operator)
        if not r_clk.get("ok"):
            return r_clk, None

        if (download_method or "context").lower() == "context":
            save_items = ("Save As...", "Save File As...", "Save Image As...", "Save Video As...", "Сохранить как...")
            saved_clicked = None
            for nm in save_items:
                r_sv = daemon_req("/batch", {
                    "actions": [
                        {"op": "click_ui", "hwnd": hwnd, "name": nm, "control_type": "MenuItem"},
                        {"op": "wait", "ms": 450},
                    ],
                    "description": f"Telegram: {nm}",
                    "owner": "telegram:download",
                    "shield": True,
                    "min_glow_sec": 0.0,
                }, timeout=8.0, operator=operator)
                if r_sv.get("ok"):
                    saved_clicked = nm
                    break
            if saved_clicked:
                # Confirm standard Windows Save As dialog in default Telegram Downloads folder
                daemon_req("/batch", {
                    "actions": [{"op": "key", "keys": "enter"}, {"op": "wait", "ms": 350}],
                    "description": "Telegram: confirm Save As dialog",
                    "owner": "telegram:download",
                    "shield": True,
                    "min_glow_sec": 0.0,
                }, timeout=10.0, operator=operator)

        downloaded = _wait_new_download(dl_dir, before, wait_sec=wait_sec)
        return {
            "ok": len(downloaded) > 0,
            "op": "download",
            "downloads_dir": str(dl_dir),
            "downloaded_files": downloaded,
            "error": None if downloaded else f"No new completed file detected in {dl_dir} within {wait_sec}s",
        }, None

    if mode in ("draft", "send"):
        is_send = (mode == "send")
        if target:
            opened = _open_target_in_telegram(daemon_req, target, operator=operator)
            if not opened.get("ok"):
                return opened, None

        win = _find_telegram_window(daemon_req)
        if not win:
            return {"ok": False, "error": "Telegram Desktop window not found"}, None
        hwnd = int(win["hwnd"])
        parsed = parse_telegram_title(win.get("title") or "")
        active_chat = parsed["chat_name"]

        # Mandatory chat identity guard!
        req_chat = expect_chat or (target if target and not target.startswith(("tg://", "http://", "https://")) else None)
        if not req_chat:
            return {
                "ok": False,
                "error": f"BLOCKED: expect_chat is required for op={mode!r} (currently open: {active_chat!r})",
                "active_chat": active_chat,
            }, None
        if not _chat_name_matches(active_chat, req_chat):
            return {
                "ok": False,
                "error": f"BLOCKED_CHAT_MISMATCH: expected chat {req_chat!r}, but Telegram is currently on {active_chat!r}",
                "active_chat": active_chat,
            }, None

        # Draft-first guard: never send outside Saved Messages without explicit confirm_send=True!
        if is_send and (not parsed["is_saved_messages"]) and (not confirm_send):
            return {
                "ok": False,
                "error": (
                    f"BLOCKED_CONFIRM_REQUIRED: direct send to {active_chat!r} requires confirm_send=True "
                    f"(only after explicit user approval). Use op='draft' first to prepare without sending."
                ),
                "active_chat": active_chat,
            }, None

        has_files = bool(files)
        has_text = bool(text)
        has_caption = bool(caption)

        if has_files:
            cb_f = daemon_req("/clipboard", {"mode": "set_files", "paths": list(files)}, timeout=8.0)
            if not cb_f.get("ok"):
                return cb_f, None
            r_box = _click_telegram_edit_or_button(
                daemon_req, hwnd, ("Write a message...", "Написать сообщение...", "Broadcast...", "Написать..."),
                "Edit", fallback_rel=(0.55, 0.96), operator=operator,
            )
            if not r_box.get("ok"):
                return r_box, None
            r_att = daemon_req("/batch", {
                "actions": [{"op": "key", "keys": "ctrl+v"}, {"op": "wait", "ms": 550}],
                "description": f"Telegram: attach {len(files)} file(s)",
                "owner": f"telegram:{mode}",
                "shield": True,
                "min_glow_sec": 0.0,
            }, timeout=20.0, operator=operator)
            if not r_att.get("ok"):
                return r_att, None

            cap_text = caption if has_caption else (text if has_text else None)
            if cap_text:
                cb_c = daemon_req("/clipboard", {"mode": "set", "text": cap_text}, timeout=5.0)
                if not cb_c.get("ok"):
                    return cb_c, None
                r_cap = daemon_req("/batch", {
                    "actions": [
                        {"op": "key", "keys": "ctrl+a", "allow_select_all": True},
                        {"op": "key", "keys": "ctrl+v"},
                        {"op": "wait", "ms": 200},
                    ],
                    "description": "Telegram: paste file caption",
                    "owner": f"telegram:{mode}",
                    "shield": True,
                    "min_glow_sec": 0.0,
                }, timeout=12.0, operator=operator)
                if not r_cap.get("ok"):
                    return r_cap, None
        elif has_text:
            cb_t = daemon_req("/clipboard", {"mode": "set", "text": text}, timeout=5.0)
            if not cb_t.get("ok"):
                return cb_t, None
            r_box = _click_telegram_edit_or_button(
                daemon_req, hwnd, ("Write a message...", "Написать сообщение...", "Broadcast...", "Написать..."),
                "Edit", fallback_rel=(0.55, 0.96), operator=operator,
            )
            if not r_box.get("ok"):
                return r_box, None
            r_txt = daemon_req("/batch", {
                "actions": [{"op": "key", "keys": "ctrl+v"}, {"op": "wait", "ms": 200}],
                "description": f"Telegram: paste draft into {active_chat[:24]}",
                "owner": f"telegram:{mode}",
                "shield": True,
                "min_glow_sec": 0.0,
            }, timeout=15.0, operator=operator)
            if not r_txt.get("ok"):
                return r_txt, None

        if is_send:
            # Re-verify chat title one final time IMMEDIATELY before pressing Enter!
            win2 = _find_telegram_window(daemon_req)
            chat_now = parse_telegram_title((win2 or {}).get("title") or "")["chat_name"]
            if not _chat_name_matches(chat_now, req_chat):
                return {
                    "ok": False,
                    "error": f"BLOCKED_CHAT_CHANGED_BEFORE_SEND: expected {req_chat!r}, got {chat_now!r}",
                    "active_chat": chat_now,
                }, None
            r_snd = daemon_req("/batch", {
                "actions": [
                    {"op": "focus", "hwnd": hwnd},
                    {"op": "wait", "ms": 120},
                    {"op": "key", "keys": "enter"},
                    {"op": "wait", "ms": 420},
                ],
                "description": f"Telegram: send to {active_chat[:24]}",
                "owner": "telegram:send",
                "shield": True,
                "min_glow_sec": 0.0,
            }, timeout=15.0, operator=operator)
            if not r_snd.get("ok"):
                return r_snd, None

        jpg_bytes = None
        shot_meta = None
        snap_id = None
        if include_screenshot:
            shot = _capture_telegram_frame(daemon_req, hwnd, max_width=960, quality=62, inline=True, operator=operator)
            if shot.get("ok") and shot.get("jpeg_b64"):
                jpg_bytes = base64.b64decode(shot["jpeg_b64"])
                shot_meta = shot.get("meta")
                snap_id = shot.get("snapshot_id")

        return {
            "ok": True,
            "op": mode,
            "sent": is_send,
            "draft_ready": not is_send,
            "active_chat": active_chat,
            "files_count": len(files or []),
            "snapshot_id": snap_id,
            "meta": shot_meta,
        }, jpg_bytes

    return {"ok": False, "error": f"Unknown telegram op={op!r}; expected status|open|inspect_account|search|read|download|draft|send"}, None

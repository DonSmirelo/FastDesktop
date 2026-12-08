"""FastDesktop Recipes: compile a successful batch into a replayable, selector-based routine.

Idea: the first run of a task is driven by the model (slow: seconds per turn). Every successful /batch is
recorded. `recipe save` compiles the recorded batches into stable UIA selectors (name / automation_id /
control_type + process-scoped window) instead of short-lived snapshot mark_ids, and stores them in
recipes.json. `recipe run` replays them through the normal, fully validated /batch path (Esc, shield,
tracker guard, skip_if / wait_any all still apply) with zero model turns.

Fragile steps (raw screen coordinates, grid cells, pixels, password fields) are detected and refused by
default, because they silently break when a window moves or a layout changes.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import re
import tempfile
import threading
import time
from typing import Any, Callable

RECIPE_NAME_RE = re.compile(r"^[A-Za-z0-9А-Яа-яЁё_\-\. ]{1,64}$")
PASSWORD_BLOCK_PREFIX = "BLOCKED_PASSWORD:"
_UI_MARK_OPS = frozenset({"click_ui", "hover_ui", "scroll_ui", "invoke_ui", "type_ui", "wait_ui", "assert_ui"})
_COORD_OPS = frozenset({"click", "move", "phantom_move", "scroll", "drag"})
_MAX_RECIPE_BATCHES = 32


_HOST_PROCESSES = frozenset({"applicationframehost", "wwahost", "explorer"})


def _first_mark(d: dict[str, Any]) -> Any:
    for k in ("mark_id", "element_id", "id"):
        if d.get(k) is not None:
            return d[k]
    return None


def _strip_mark(act: dict[str, Any]) -> dict[str, Any]:
    a = dict(act)
    for k in ("mark_id", "element_id", "id", "snapshot_id", "grid_cell", "pixel", "hwnd"):
        a.pop(k, None)
    return a


def _strip_secret_fields(obj: dict[str, Any]) -> dict[str, Any]:
    a = dict(obj)
    for k in ("text", "value", "value_equals", "value_contains"):
        a.pop(k, None)
    return a


def _stable_window_selector(proc: str, title: str) -> tuple[str, str] | None:
    p = (proc or "").strip()
    if p.lower().endswith(".exe"):
        p = p[:-4]
    t = (title or "").strip()
    # UWP / shared host processes (e.g. ApplicationFrameHost for Calculator/Settings) must match by window title
    if p and p.lower() not in _HOST_PROCESSES:
        return ("process", p)
    if t:
        return ("title", t)
    if p:
        return ("process", p)
    return None


def _apply_window_selector(target: dict[str, Any], proc: str, title: str, *, window_key: str = "title") -> None:
    sel = _stable_window_selector(proc, title)
    if not sel:
        return
    kind, val = sel
    if kind == "process":
        if not target.get("process"):
            target["process"] = val
    elif not target.get(window_key) and not target.get("title"):
        target[window_key] = val


def _collect_cond_refs(cond: Any, refs: list[tuple[str, int]]) -> None:
    if not isinstance(cond, dict):
        return
    sid = cond.get("snapshot_id")
    if sid:
        mark = _first_mark(cond)
        refs.append((str(sid), int(mark) if mark is not None else -1))


def _compile_condition(
    cond: Any,
    desc: dict[str, dict[str, Any]],
    proc_for_hwnd: Callable[[int], str],
    ctx: str,
    fragile: list[str],
) -> Any:
    if not isinstance(cond, dict):
        return cond
    c = copy.deepcopy(cond)
    sid = c.get("snapshot_id")
    mark = _first_mark(c)
    if sid and mark is not None:
        d = desc.get(f"{sid}:{int(mark)}")
        if not d:
            fragile.append(f"{ctx}: snapshot {sid} expired before compile")
            return c
        if d.get("is_password"):
            fragile.append(f"{PASSWORD_BLOCK_PREFIX} {ctx}: password field is never stored in recipes")
            return _strip_secret_fields(c)
        if not (d.get("name") or d.get("automation_id")):
            fragile.append(f"{ctx}: element has no name/automation_id")
            return c
        c = _strip_mark(c)
        if d.get("automation_id"):
            c["automation_id"] = d["automation_id"]
        if d.get("name"):
            c["name"] = d["name"]
            c["exact_name"] = True
        if d.get("control_type"):
            c["control_type"] = d["control_type"]
        _apply_window_selector(c, d.get("process", ""), d.get("title", ""), window_key="title")
        return c
    if sid:
        c.pop("snapshot_id", None)
        c.pop("hwnd", None)
        d = desc.get(f"{sid}:*")
        if d and not c.get("title") and not c.get("window") and not c.get("process"):
            _apply_window_selector(c, d.get("process", ""), d.get("title", ""), window_key="window" if "state" in c else "title")
    for hwnd_key in ("hwnd", "window_hwnd"):
        if c.get(hwnd_key) is not None:
            if c.get("title") or c.get("window") or c.get("process"):
                c.pop(hwnd_key, None)
            else:
                proc = proc_for_hwnd(int(c[hwnd_key]))
                if proc and proc.lower() not in _HOST_PROCESSES:
                    c.pop(hwnd_key, None)
                    c["process"] = proc
                    if hwnd_key == "window_hwnd":
                        c.setdefault("state", "exists")
                else:
                    fragile.append(f"{ctx}: {hwnd_key} is not stable across runs")
    return c


def compile_actions(
    actions: list[dict[str, Any]],
    describe: Callable[[list[tuple[str, int]]], dict[str, dict[str, Any]]],
    proc_for_hwnd: Callable[[int], str],
    password_steps: set[int] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (compiled_actions, fragile_reasons). Never mutates the input."""
    if not isinstance(actions, list):
        raise ValueError("actions must be a list of action objects")
    pw_steps = password_steps or set()
    refs: list[tuple[str, int]] = []
    for idx, act in enumerate(actions):
        if not isinstance(act, dict):
            raise ValueError(f"step {idx}: action must be an object, got {type(act).__name__}")
        op = act.get("op")
        mark = _first_mark(act)
        if op in _UI_MARK_OPS and act.get("snapshot_id"):
            refs.append((str(act["snapshot_id"]), int(mark) if mark is not None else -1))
        if isinstance(act.get("skip_if"), dict):
            _collect_cond_refs(act["skip_if"], refs)
        if op == "wait_any" and isinstance(act.get("conditions"), list):
            for c in act["conditions"]:
                _collect_cond_refs(c, refs)
    desc = describe(refs) if refs else {}

    out: list[dict[str, Any]] = []
    fragile: list[str] = []
    for idx, raw in enumerate(actions):
        act = copy.deepcopy(raw)
        op = act.get("op")
        if isinstance(act.get("skip_if"), dict):
            act["skip_if"] = _compile_condition(act["skip_if"], desc, proc_for_hwnd, f"step {idx} (skip_if)", fragile)
        if op == "wait_any" and isinstance(act.get("conditions"), list):
            act["conditions"] = [
                _compile_condition(c, desc, proc_for_hwnd, f"step {idx} (wait_any[{ci}])", fragile)
                for ci, c in enumerate(act["conditions"])
            ]
        if idx in pw_steps:
            fragile.append(f"{PASSWORD_BLOCK_PREFIX} step {idx} ({op}): password field is never stored in recipes")
            out.append(_strip_secret_fields(act))
            continue
        mark = _first_mark(act)
        if op in _UI_MARK_OPS and mark is not None and act.get("snapshot_id"):
            d = desc.get(f"{act['snapshot_id']}:{int(mark)}")
            if not d:
                fragile.append(f"step {idx} ({op}): snapshot {act['snapshot_id']} expired before compile")
                out.append(act)
                continue
            if d.get("is_password"):
                fragile.append(f"{PASSWORD_BLOCK_PREFIX} step {idx} ({op}): password field is never stored in recipes")
                out.append(_strip_secret_fields(act))
                continue
            if not (d.get("name") or d.get("automation_id")):
                fragile.append(f"step {idx} ({op}): element has no name/automation_id (not addressable by selector)")
                out.append(act)
                continue
            new = _strip_mark(act)
            if d.get("automation_id"):
                new["automation_id"] = d["automation_id"]
            if d.get("name"):
                new["name"] = d["name"]
                new["exact_name"] = True
            if d.get("control_type"):
                new["control_type"] = d["control_type"]
            _apply_window_selector(new, d.get("process", ""), d.get("title", ""), window_key="title")
            out.append(new)
            continue
        if op in ("click_ui", "hover_ui", "scroll_ui") and (act.get("grid_cell") is not None or act.get("pixel") is not None):
            fragile.append(f"step {idx} ({op}): grid_cell/pixel depends on a past screenshot")
        elif op in _UI_MARK_OPS and act.get("snapshot_id"):
            # Selector-based op that also passed snapshot_id (no mark_id): strip stale snapshot_id/hwnd and bind window
            sid = str(act["snapshot_id"])
            act.pop("snapshot_id", None)
            act.pop("hwnd", None)
            d = desc.get(f"{sid}:*")
            if d and not act.get("title") and not act.get("process"):
                _apply_window_selector(act, d.get("process", ""), d.get("title", ""), window_key="title")
        elif op in _COORD_OPS:
            fragile.append(f"step {idx} ({op}): raw screen coordinates")
        if act.get("target_hwnd") is not None:
            fragile.append(f"step {idx} ({op}): target_hwnd is not stable across runs")
        if act.get("hwnd") is not None:
            if act.get("title") or act.get("process"):
                act.pop("hwnd", None)
            elif op in ("focus", "wait_window", "assert_window") or op in _UI_MARK_OPS:
                proc = proc_for_hwnd(int(act["hwnd"]))
                if proc and proc.lower() not in _HOST_PROCESSES:
                    act.pop("hwnd", None)
                    act["process"] = proc
                else:
                    fragile.append(f"step {idx} ({op}): hwnd is not stable across runs")
            else:
                fragile.append(f"step {idx} ({op}): hwnd is not stable across runs")
        out.append(act)
    return out, fragile


def has_password_block(fragile_reasons: list[str]) -> bool:
    return any(PASSWORD_BLOCK_PREFIX in str(r) for r in fragile_reasons)


class RecipeStore:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"schema_version": 1, "recipes": {}}
        except OSError as exc:
            raise RuntimeError(f"Failed to read recipes store {self.path}: {exc}") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise RuntimeError(f"Corrupted JSON in recipes store {self.path}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("recipes"), dict):
            raise RuntimeError(f"Invalid structure in recipes store {self.path}")
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".recipes-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load()
        out = []
        for name, r in sorted(data["recipes"].items()):
            out.append({
                "name": name,
                "description": r.get("description", ""),
                "batches": len(r.get("batches") or []),
                "steps": sum(len(b.get("actions") or []) for b in (r.get("batches") or [])),
                "runs": int(r.get("runs", 0)),
                "last_run_ok": r.get("last_run_ok"),
                "last_run_ms": r.get("last_run_ms"),
            })
        return out

    def get(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            return copy.deepcopy(self._load()["recipes"].get(name))

    def put(self, name: str, recipe: dict[str, Any], overwrite: bool = False) -> None:
        if not RECIPE_NAME_RE.fullmatch(name or ""):
            raise ValueError("recipe name must be 1..64 chars: letters, digits, space, _ - .")
        batches = recipe.get("batches") or []
        if not batches or len(batches) > _MAX_RECIPE_BATCHES:
            raise ValueError(f"recipe must contain 1..{_MAX_RECIPE_BATCHES} batches")
        with self._lock:
            data = self._load()
            if name in data["recipes"] and not overwrite:
                raise ValueError(f"recipe {name!r} already exists (pass overwrite=true)")
            recipe = dict(recipe)
            recipe.setdefault("created_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
            data["recipes"][name] = recipe
            self._save(data)

    def delete(self, name: str) -> bool:
        with self._lock:
            data = self._load()
            existed = data["recipes"].pop(name, None) is not None
            if existed:
                self._save(data)
            return existed

    def mark_run(self, name: str, ok: bool, total_ms: int) -> None:
        with self._lock:
            data = self._load()
            r = data["recipes"].get(name)
            if r is None:
                return
            r["runs"] = int(r.get("runs", 0)) + 1
            r["last_run_ok"] = bool(ok)
            r["last_run_ms"] = int(total_ms)
            r["last_run_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._save(data)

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
_UI_MARK_OPS = frozenset({"click_ui", "hover_ui", "scroll_ui", "invoke_ui", "type_ui", "wait_ui", "assert_ui"})
_COORD_OPS = frozenset({"click", "move", "phantom_move", "scroll", "drag"})
_MAX_RECIPE_BATCHES = 32


_HOST_PROCESSES = frozenset({"applicationframehost", "wwahost", "explorer"})


def _strip_mark(act: dict[str, Any]) -> dict[str, Any]:
    a = dict(act)
    for k in ("mark_id", "element_id", "id", "snapshot_id", "grid_cell", "pixel", "hwnd"):
        a.pop(k, None)
    return a


def _stable_window_title(proc: str, title: str) -> str:
    p = (proc or "").strip()
    if p.lower().endswith(".exe"):
        p = p[:-4]
    t = (title or "").strip()
    # UWP / shared host processes (e.g. ApplicationFrameHost for Calculator/Settings) must match by window title
    if p and p.lower() not in _HOST_PROCESSES:
        return p
    return t or p


def _collect_cond_refs(cond: Any, refs: list[tuple[str, int]]) -> None:
    if not isinstance(cond, dict):
        return
    sid = cond.get("snapshot_id")
    if sid:
        mark = cond.get("mark_id", cond.get("element_id", cond.get("id")))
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
    mark = c.get("mark_id", c.get("element_id", c.get("id")))
    if sid and mark is not None:
        d = desc.get(f"{sid}:{int(mark)}")
        if not d:
            fragile.append(f"{ctx}: snapshot {sid} expired before compile")
            return c
        if d.get("is_password"):
            fragile.append(f"{ctx}: password field is never stored in recipes")
            return c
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
        wt = _stable_window_title(d.get("process", ""), d.get("title", ""))
        if wt and not c.get("title"):
            c["title"] = wt
        return c
    if sid:
        c.pop("snapshot_id", None)
        c.pop("hwnd", None)
        d = desc.get(f"{sid}:*")
        if d and not c.get("title") and not c.get("window"):
            wt = _stable_window_title(d.get("process", ""), d.get("title", ""))
            if wt:
                c["title"] = wt
    if c.get("hwnd") is not None:
        if c.get("title") or c.get("window"):
            c.pop("hwnd", None)
        else:
            proc = proc_for_hwnd(int(c["hwnd"]))
            if proc and proc.lower() not in _HOST_PROCESSES:
                c.pop("hwnd", None)
                c["window" if "state" in c else "title"] = proc
            else:
                fragile.append(f"{ctx}: hwnd is not stable across runs")
    return c


def compile_actions(
    actions: list[dict[str, Any]],
    describe: Callable[[list[tuple[str, int]]], dict[str, dict[str, Any]]],
    proc_for_hwnd: Callable[[int], str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (compiled_actions, fragile_reasons). Never mutates the input."""
    refs: list[tuple[str, int]] = []
    for act in actions:
        op = act.get("op")
        mark = act.get("mark_id", act.get("element_id", act.get("id")))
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
        mark = act.get("mark_id", act.get("element_id", act.get("id")))
        if op in _UI_MARK_OPS and mark is not None and act.get("snapshot_id"):
            d = desc.get(f"{act['snapshot_id']}:{int(mark)}")
            if not d:
                fragile.append(f"step {idx} ({op}): snapshot {act['snapshot_id']} expired before compile")
                out.append(act)
                continue
            if d.get("is_password"):
                fragile.append(f"step {idx} ({op}): password field is never stored in recipes")
                out.append(act)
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
            wt = _stable_window_title(d.get("process", ""), d.get("title", ""))
            if wt:
                new["title"] = wt
            out.append(new)
            continue
        if op in ("click_ui", "hover_ui", "scroll_ui") and (act.get("grid_cell") is not None or act.get("pixel") is not None):
            fragile.append(f"step {idx} ({op}): grid_cell/pixel depends on a past screenshot")
        elif op in _UI_MARK_OPS and act.get("snapshot_id"):
            # Selector-based op that also passed snapshot_id (no mark_id): strip stale snapshot_id/hwnd and bind window title
            sid = str(act["snapshot_id"])
            act.pop("snapshot_id", None)
            act.pop("hwnd", None)
            d = desc.get(f"{sid}:*")
            if d and not act.get("title"):
                wt = _stable_window_title(d.get("process", ""), d.get("title", ""))
                if wt:
                    act["title"] = wt
        elif op in _COORD_OPS:
            fragile.append(f"step {idx} ({op}): raw screen coordinates")
        if act.get("hwnd") is not None:
            if act.get("title"):
                act.pop("hwnd", None)
            elif op in ("focus", "wait_window", "assert_window") or op in _UI_MARK_OPS:
                proc = proc_for_hwnd(int(act["hwnd"]))
                if proc and proc.lower() not in _HOST_PROCESSES:
                    act.pop("hwnd", None)
                    act["title"] = proc
                else:
                    fragile.append(f"step {idx} ({op}): hwnd is not stable across runs")
        out.append(act)
    return out, fragile


class RecipeStore:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("recipes"), dict):
                return data
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            pass
        return {"schema_version": 1, "recipes": {}}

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

"""Model-facing FastDesktop instructions and optional application guides."""
import ctypes
import os
import re
from pathlib import Path
from typing import Literal, TypedDict


def guide_language(requested: str | None = None, text: str = "") -> str:
    """Choose the language of the callout controls; leave user text untouched."""
    if requested not in (None, "", "auto", "en", "ru"):
        raise ValueError("language must be auto, en or ru")
    if requested in ("en", "ru"):
        return requested
    configured = os.environ.get("FASTDESKTOP_LANGUAGE", "").lower()
    if configured in ("en", "ru"):
        return configured
    russian = len(re.findall(r"[А-Яа-яЁё]", text))
    english = len(re.findall(r"[A-Za-z]", text))
    if russian or english:
        return "ru" if russian >= english else "en"
    return "ru" if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 1023 == 25 else "en"


class Operator(TypedDict, total=False):
    """Current caller's model ID and role, when supplied by its runtime."""

    model: str
    role: Literal["subagent", "main"]


def operator_label(operator: object) -> str:
    if not isinstance(operator, dict):
        operator = {}
    model = operator.get("model")
    model = " ".join(model.split())[:64] if isinstance(model, str) else ""
    role = operator.get("role")
    if guide_language() == "en":
        title = "Subagent" if role == "subagent" else "Main model" if role == "main" else "Operator"
        return f"{title} · {model or 'model unspecified'}"
    title = "Субагент" if role == "subagent" else "Основная модель" if role == "main" else "Исполнитель"
    return f"{title} · {model or 'модель не указана'}"


SKILL_DIR = Path(os.environ.get("FASTDESKTOP_SKILL_DIR") or (Path(__file__).resolve().parent / "skills" / "fast-desktop-screen"))
TOOL_HINT = (
    "Act directly with the current model and verify the result in the same call. "
    "One operator controls the screen at a time. Use guide for show-me requests."
)


def startup_instructions() -> str:
    try:
        contents = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return TOOL_HINT
    _, boundary, body = contents.partition("\n---\n")
    return body.strip() if boundary and body.strip() else TOOL_HINT


def app_guide(app: str = "") -> dict:
    """Get the desktop overview and list of application guides, or read a named guide."""
    directory = SKILL_DIR / "references"
    try:
        guides = {p.stem.casefold(): p for p in directory.glob("*.md") if p.is_file()}
        if not isinstance(app, str):
            return {"ok": False, "error": "Application name must be text", "available": sorted(guides)}
        key = app.strip().casefold()
        if not key:
            return {"ok": True, "overview": startup_instructions(), "available": sorted(guides)}
        if key not in guides:
            return {"ok": False, "error": "No guide for this application", "available": sorted(guides)}
        return {"ok": True, "app": key, "guide": guides[key].read_text(encoding="utf-8")}
    except (OSError, UnicodeError):
        return {"ok": False, "error": "Application guides are unavailable"}

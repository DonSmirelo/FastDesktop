"""Read visible text from an already redacted window image using the local Windows OCR engine."""
from __future__ import annotations

import atexit
import base64
import io
import json
from pathlib import Path
import queue
import subprocess
import threading
import time

from PIL import Image

_lock = threading.Lock()
_process: subprocess.Popen | None = None
_program = Path(__file__).with_name("ScreenText.exe")


def _close() -> None:
    global _process
    if _process is not None:
        if _process.poll() is None:
            _process.kill()
        _process.wait(timeout=1)
        _process.stdin.close()
        _process.stdout.close()
        _process = None


atexit.register(_close)


def read(image: Image.Image) -> dict:
    if not _lock.acquire(blocking=False):
        return {"error": "reader_busy"}
    try:
        global _process
        started = time.monotonic()
        if max(image.size) > 1600:
            image = image.copy()
            image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        encoded = io.BytesIO()
        image.convert("RGB").save(encoded, "JPEG", quality=86)
        request = base64.b64encode(encoded.getvalue()) + b"\n"
        if _process is None or _process.poll() is not None:
            _close()
            _process = subprocess.Popen(
                [str(_program)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        child = _process
        result = queue.Queue(maxsize=1)

        def exchange() -> None:
            try:
                child.stdin.write(request)
                child.stdin.flush()
                line = child.stdout.readline(262144)
                result.put(json.loads(line))
            except (OSError, ValueError):
                result.put({"error": "reader_unavailable"})

        threading.Thread(target=exchange, daemon=True).start()
        try:
            response = result.get(timeout=1.5)
        except queue.Empty:
            _close()
            return {"error": "reader_timeout"}
        if "lines" in response:
            # Keep neighboring labels in reading order without guessing their meaning.
            rows = []
            for span in sorted(response.pop("lines"), key=lambda item: (item["y"], item["x"])):
                if not rows or span["y"] - rows[-1][0] > 4:
                    rows.append((span["y"], []))
                rows[-1][1].append((span["x"], span["text"]))
            response["rows"] = [
                f"y={y} | " + " | ".join(f"{x}: {label}" for x, label in sorted(labels))
                for y, labels in rows
            ]
        response["size"] = list(image.size)
        response["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        return response
    except Exception:
        # OCR is supplemental. Even a malformed worker response must leave the image usable.
        return {"error": "reader_unavailable"}
    finally:
        _lock.release()

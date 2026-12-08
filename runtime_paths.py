"""Private per-user state, shared by local MCP clients."""
import ctypes
import ctypes.wintypes as wt
import os
from pathlib import Path

VERSION = "7.4.0"
HTTP_PORT = 17984
ORIGIN = f"127.0.0.1:{HTTP_PORT}"
STATE_DIR = Path(os.environ["LOCALAPPDATA"]) / "FastDesktop" / "state"
TOKEN_PATH = STATE_DIR / ".fast-desktop-token"


def current_session_id() -> int:
    """Return the Windows Terminal Services session ID for the current process (0 on non-Windows)."""
    if os.name != "nt":
        return 0
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.ProcessIdToSessionId.argtypes = (wt.DWORD, ctypes.POINTER(wt.DWORD))
        k32.ProcessIdToSessionId.restype = wt.BOOL
        sid = wt.DWORD(0)
        if k32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return -1

"""Private per-user state, shared by local MCP clients."""
import os
from pathlib import Path

VERSION = "7.4.0"
HTTP_PORT = 17984
ORIGIN = f"127.0.0.1:{HTTP_PORT}"
STATE_DIR = Path(os.environ["LOCALAPPDATA"]) / "FastDesktop" / "state"
TOKEN_PATH = STATE_DIR / ".fast-desktop-token"

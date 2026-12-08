"""Set up the plugin in this folder and print the MCP client settings."""
import json
from pathlib import Path
import struct
import subprocess
import sys
import venv

root = Path(__file__).resolve().parent
env_dir = root / ".venv"
python = env_dir / "Scripts" / "python.exe"
server = root / "server.py"


def main():
    if sys.platform != "win32" or sys.version_info[:2] not in {(3, 13), (3, 14)} or struct.calcsize("P") != 8:
        raise SystemExit("Install 64-bit Python 3.13 or 3.14 for Windows.")
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(env_dir)
    subprocess.run([str(python), "-m", "pip", "--disable-pip-version-check", "install",
                    "-r", str(root / "requirements.txt")], check=True)
    subprocess.run([str(python), "-c", "import server, daemon"], cwd=root, check=True)
    settings = {"mcpServers": {"fast-desktop": {"command": str(python), "args": [str(server)]}}}
    output = root / "mcp-settings.json"
    output.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f'MCP settings: {output}')
    print(f'Codex CLI: codex mcp add fast-desktop -- "{python}" "{server}"')


if __name__ == "__main__":
    main()

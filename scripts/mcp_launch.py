#!/usr/bin/env python3
"""Start the EVE-MIRO MCP server from a plugin install.

A plugin host runs this with whatever ``python3`` is on PATH. The
server's dependencies live in the repository's own environment
(``.venv``, created by ``make install``), so re-exec there when it
exists; otherwise run in place with ``src`` on the path.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    for rel in (".venv/bin/python", ".venv/Scripts/python.exe"):
        venv_python = ROOT / rel
        if venv_python.is_file() and Path(sys.executable).resolve() != venv_python.resolve():
            os.execv(str(venv_python), [str(venv_python), "-m", "eve_miro.mcp_server"])
    sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
    try:
        from eve_miro.mcp_server import main as server_main
    except ImportError as exc:
        print(f"eve-miro: cannot start ({exc}). Run `make install` in {ROOT}.", file=sys.stderr)
        return 1
    return server_main()


if __name__ == "__main__":
    raise SystemExit(main())

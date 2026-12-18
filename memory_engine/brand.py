"""Dynamic CLI branding and TYMIS_*/MYSELF_* environment resolution.

Keeps `memory_engine/` identical between the local personal workspace (`myself.py`)
and the public standalone distribution (`thymisou` / `tymis`).
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

PUBLIC_PACKAGE = 'thymisou'
PUBLIC_CLI = 'tymis'
LOCAL_SHIM = 'myself.py'
PUBLIC_SHIM = 'tymis.py'

_KNOWN_PROGS = (PUBLIC_CLI, PUBLIC_SHIM, PUBLIC_PACKAGE, LOCAL_SHIM)


def _engine_code_root() -> Path:
    return Path(__file__).resolve().parents[1]


def env_get(suffix: str, default: str = '') -> str:
    """Read `TYMIS_<suffix>` with fallback to `MYSELF_<suffix>`."""
    for prefix in ('TYMIS_', 'MYSELF_'):
        val = os.environ.get(f'{prefix}{suffix}', '').strip()
        if val:
            return val
    return default


def is_local_mode(c_root: Path | None = None) -> bool:
    """True inside a workspace carrying `personal_app/` or invoked via `myself.py`."""
    rc = (c_root or _engine_code_root()).resolve()
    if (rc / 'personal_app').is_dir():
        return True
    argv0 = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else ''
    return argv0 == LOCAL_SHIM


def cli_prog(c_root: Path | None = None) -> str:
    """Effective CLI command name for help text and user-facing hints."""
    argv0 = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else ''
    if argv0 in _KNOWN_PROGS:
        return argv0
    return LOCAL_SHIM if is_local_mode(c_root) else PUBLIC_CLI


def entry_command_parts(c_root: Path | None = None) -> list[str]:
    """Executable argv prefix written into generated agent hook and MCP configs."""
    rc = (c_root or _engine_code_root()).resolve()
    if (rc / 'personal_app').is_dir() and (rc / LOCAL_SHIM).is_file():
        return ['python3', str(rc / LOCAL_SHIM)]
    if (rc / PUBLIC_SHIM).is_file():
        sibling = Path(sys.executable).resolve().parent / PUBLIC_CLI
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return [str(sibling)]
        return ['python3', str(rc / PUBLIC_SHIM)]
    if (rc / LOCAL_SHIM).is_file():
        return ['python3', str(rc / LOCAL_SHIM)]
    sibling = Path(sys.executable).resolve().parent / PUBLIC_CLI
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return [str(sibling)]
    installed = shutil.which(PUBLIC_CLI)
    return [installed or PUBLIC_CLI]

"""Windows User-Level Startup Registration for F.R.I.D.A.Y. Local Workspace Agent.

Allows the workspace agent to launch automatically upon user login without
requiring Administrator or elevated system privileges.
"""

from __future__ import annotations

import logging
import os
import platform
import sys
from pathlib import Path

_LOG = logging.getLogger("friday.workspace_agent.startup")

BAT_FILENAME = "FridayWorkspaceAgent.bat"


def get_windows_startup_dir() -> Path:
    """Returns the user-level Windows Startup folder path."""
    appdata = os.getenv("APPDATA")
    if not appdata:
        raise RuntimeError("Environment variable APPDATA is not defined.")
    startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return startup_dir


def is_startup_installed() -> bool:
    """Returns True if the startup launcher script exists in the user's Startup folder."""
    if platform.system() != "Windows":
        return False
    try:
        startup_file = get_windows_startup_dir() / BAT_FILENAME
        return startup_file.exists()
    except Exception:
        return False


def install_startup(
    python_exe: str | None = None,
    script_path: str | None = None,
) -> tuple[bool, str]:
    """Installs a launcher script into the Windows User Startup folder.

    Does not require Administrator or elevated privileges.
    """
    if platform.system() != "Windows":
        return False, "Startup registration is only supported on Windows platforms."

    try:
        startup_dir = get_windows_startup_dir()
        startup_dir.mkdir(parents=True, exist_ok=True)
        startup_file = startup_dir / BAT_FILENAME

        py_bin = python_exe or sys.executable
        root_dir = Path(__file__).resolve().parent.parent
        target_script = script_path or str(root_dir / "friday_workspace_agent.py")

        batch_content = (
            f"@echo off\r\n"
            f"REM F.R.I.D.A.Y. Windows Local Workspace Agent Auto-Start\r\n"
            f"cd /d \"{root_dir}\"\r\n"
            f"start \"F.R.I.D.A.Y. Workspace Agent\" /min \"{py_bin}\" \"{target_script}\"\r\n"
        )

        startup_file.write_text(batch_content, encoding="utf-8")
        _LOG.info("Installed user startup script: %s", startup_file)
        return True, f"Successfully installed startup launcher at: {startup_file}"

    except Exception as exc:
        _LOG.exception("Failed to install Windows startup script: %s", exc)
        return False, f"Failed to install startup script: {exc}"


def uninstall_startup() -> tuple[bool, str]:
    """Removes the launcher script from the Windows User Startup folder."""
    if platform.system() != "Windows":
        return False, "Startup registration is only supported on Windows platforms."

    try:
        startup_file = get_windows_startup_dir() / BAT_FILENAME
        if startup_file.exists():
            startup_file.unlink()
            _LOG.info("Removed user startup script: %s", startup_file)
            return True, f"Successfully removed startup launcher: {startup_file}"
        return True, "Startup launcher was not installed."

    except Exception as exc:
        _LOG.exception("Failed to uninstall Windows startup script: %s", exc)
        return False, f"Failed to uninstall startup script: {exc}"

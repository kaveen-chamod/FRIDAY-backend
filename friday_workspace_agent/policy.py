"""Neutral security policy constants for F.R.I.D.A.Y. Workspace Agent and Self-Coding.

Contains Category C directory names and file patterns strictly forbidden from
inspection, modification, or inclusion in AI context.
No imports of handlers, router, or development engine are permitted here.
"""

from __future__ import annotations

import re

# Category C: Sensitive files and directories strictly forbidden from inspection/modification
_CATEGORY_C_DIR_NAMES = {
    ".git",
    "config",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "agent_storage",
    "backups",
    "security",
}
_CATEGORY_C_FILE_PATTERNS = [
    re.compile(r"^\.env(\..+)?$", re.IGNORECASE),
    re.compile(r"^.*\.key$", re.IGNORECASE),
    re.compile(r"^.*\.pem$", re.IGNORECASE),
    re.compile(r"^.*\.crt$", re.IGNORECASE),
    re.compile(r"^.*\.p12$", re.IGNORECASE),
    re.compile(r"^.*\.pfx$", re.IGNORECASE),
    re.compile(r"^.*\.vault\.enc$", re.IGNORECASE),
    re.compile(r"^.*\.session(?:-journal)?$", re.IGNORECASE),
    re.compile(r"^.*\.db(?:-wal|-shm|-journal)?$", re.IGNORECASE),
    re.compile(r"^.*\.sqlite3?(?:-wal|-shm|-journal)?$", re.IGNORECASE),
    re.compile(r"^.*credentials.*\.json$", re.IGNORECASE),
    re.compile(r"^.*secret.*\.json$", re.IGNORECASE),
    re.compile(r"^.*token.*\.json$", re.IGNORECASE),
    re.compile(r"^audit_log(?:\..*)?\.jsonl$", re.IGNORECASE),
]

__all__ = [
    "_CATEGORY_C_DIR_NAMES",
    "_CATEGORY_C_FILE_PATTERNS",
]

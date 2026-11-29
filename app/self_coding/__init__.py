"""F.R.I.D.A.Y. Secure Self-Coding & Maintenance Package.

Provides controlled, sandboxed, and cryptographically verified self-inspection,
patch staging, unified diffing, AST syntax validation, rollback snapshots,
and controlled Git operations.
"""

from app.self_coding.patch_engine import PatchEngine
from app.self_coding.git_manager import GitManager
from app.self_coding.router import router

__all__ = ["PatchEngine", "GitManager", "router"]

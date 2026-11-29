"""Workspace Context Builder for F.R.I.D.A.Y. Self-Coding Development Engine.

Gathers bounded, relevant source code context for AI development requests
while strictly excluding Category C secrets and protecting Category A files.
"""

from __future__ import annotations

import ast
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from app.self_coding.patch_engine import _CATEGORY_A_RELATIVE_PATHS
from friday_workspace_agent.policy import _CATEGORY_C_DIR_NAMES, _CATEGORY_C_FILE_PATTERNS
from friday_workspace_agent.protocol import redact_secrets

_LOG = logging.getLogger("friday.self_coding.context_builder")

# Maximum token and file limits to prevent context overflow
DEFAULT_MAX_FILES = 8
DEFAULT_MAX_FILE_BYTES = 40_000  # 40 KB per file
DEFAULT_MAX_TOTAL_CHARS = 120_000  # ~30k tokens


@dataclass
class WorkspaceContext:
    """Contains selected, sanitized source context for LLM generation."""
    request_text: str
    relevant_files: dict[str, str] = field(default_factory=dict)  # path -> content
    tree_summary: list[str] = field(default_factory=list)
    available_tests: list[str] = field(default_factory=list)
    detected_keywords: list[str] = field(default_factory=list)


class ContextBuilder:
    """Intelligently identifies and reads pertinent workspace files for a request."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root.resolve()

    def is_category_c(self, rel_path: str) -> bool:
        """Checks if a relative path matches Category C secret patterns."""
        clean = rel_path.replace("\\", "/").strip().lstrip("/")
        parts = clean.split("/")

        # Check directory parts
        for part in parts[:-1]:
            if part.lower() in _CATEGORY_C_DIR_NAMES:
                return True

        filename = parts[-1]
        if filename.lower() in _CATEGORY_C_DIR_NAMES:
            return True

        for pattern in _CATEGORY_C_FILE_PATTERNS:
            if pattern.match(filename):
                return True

        lower = clean.lower()
        if (
            lower.startswith(".env")
            or lower.startswith("config/")
            or lower.startswith(".git/")
            or lower.endswith(".key")
            or lower.endswith(".pem")
            or lower.endswith(".p12")
            or lower.endswith(".db")
            or lower.endswith(".sqlite")
            or lower.endswith(".sqlite3")
        ):
            return True

        return False

    def extract_keywords(self, request_text: str) -> list[str]:
        """Extracts significant tokens and identifiers from the user prompt."""
        # Find explicit code identifiers (camelCase, snake_case, paths)
        raw_tokens = re.findall(r"[a-zA-Z0-9_./\-]+", request_text.lower())
        stop_words = {
            "the", "a", "an", "and", "or", "to", "in", "for", "of", "with", "on", "at",
            "is", "it", "this", "that", "my", "your", "please", "can", "you", "fix",
            "add", "create", "make", "build", "update", "change", "new", "how", "what",
            "code", "file", "function", "endpoint", "api", "bug", "issue"
        }
        keywords = [t for t in raw_tokens if len(t) >= 3 and t not in stop_words]
        return list(dict.fromkeys(keywords))  # Deduplicate preserving order

    def scan_workspace_tree(
        self,
        file_lister: Optional[Callable[[str], list[str]]] = None,
    ) -> tuple[list[str], list[str]]:
        """Scans the workspace tree, returning (permitted_files, available_tests)."""
        if file_lister:
            all_files = file_lister("")
        else:
            all_files = []
            for root, dirs, files in os.walk(self.workspace_root):
                # Prune Category C directories
                dirs[:] = [
                    d for d in dirs
                    if d.lower() not in _CATEGORY_C_DIR_NAMES and not d.startswith(".")
                ]
                for file in files:
                    full_p = Path(root) / file
                    try:
                        rel = str(full_p.relative_to(self.workspace_root)).replace("\\", "/")
                        all_files.append(rel)
                    except ValueError:
                        continue

        permitted: list[str] = []
        tests: list[str] = []

        for p in all_files:
            if self.is_category_c(p):
                continue
            if p.startswith("tests/") and p.endswith(".py"):
                tests.append(p)
            permitted.append(p)

        return sorted(permitted), sorted(tests)

    def score_file_relevance(self, rel_path: str, keywords: list[str], prompt: str) -> int:
        """Scores how relevant a file is to the user prompt."""
        score = 0
        path_lower = rel_path.lower()
        filename_lower = Path(rel_path).name.lower()

        # Explicit path mentions in prompt
        if rel_path.lower() in prompt.lower() or filename_lower in prompt.lower():
            score += 100

        for kw in keywords:
            if kw in filename_lower:
                score += 30
            elif kw in path_lower:
                score += 15

        # Boost core application entry points if mentioned
        if "app/" in path_lower or "plugins/" in path_lower or "actions/" in path_lower:
            score += 5

        # Small penalty for test files unless user specifically asked for tests
        if rel_path.startswith("tests/") and "test" not in prompt.lower():
            score -= 10

        return score

    def build_context(
        self,
        request_text: str,
        file_reader: Optional[Callable[[str], str]] = None,
        file_lister: Optional[Callable[[str], list[str]]] = None,
        max_files: int = DEFAULT_MAX_FILES,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
    ) -> WorkspaceContext:
        """Builds a bounded, secret-sanitized workspace context."""
        keywords = self.extract_keywords(request_text)
        permitted_files, available_tests = self.scan_workspace_tree(file_lister)

        # Score and rank files
        scored = []
        for p in permitted_files:
            score = self.score_file_relevance(p, keywords, request_text)
            if score > 0:
                scored.append((score, p))

        scored.sort(key=lambda x: x[0], reverse=True)
        selected_paths = [p for _, p in scored[:max_files]]

        # Read contents
        files_content: dict[str, str] = {}
        total_chars = 0

        for path in selected_paths:
            if total_chars >= max_total_chars:
                break

            content = None
            if file_reader:
                try:
                    content = file_reader(path)
                except Exception as exc:
                    _LOG.warning("Could not read file %s via reader: %s", path, exc)
            else:
                full_path = self.workspace_root / path
                if full_path.is_file():
                    try:
                        # Size guard
                        if full_path.stat().st_size > max_file_bytes:
                            # Read first portion with truncation marker
                            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                                content = f.read(max_file_bytes) + "\n\n# ... [TRUNCATED DUE TO SIZE] ..."
                        else:
                            content = full_path.read_text(encoding="utf-8", errors="replace")
                    except Exception as exc:
                        _LOG.warning("Could not read file %s: %s", path, exc)

            if content is not None:
                # Sanitize any accidental secrets
                sanitized = redact_secrets(content)
                if len(sanitized) + total_chars > max_total_chars:
                    sanitized = sanitized[: max_total_chars - total_chars] + "\n# ... [TRUNCATED] ..."

                files_content[path] = sanitized
                total_chars += len(sanitized)

        # Provide a high-level summary of relevant project structure
        summary_sample = permitted_files[:80] if len(permitted_files) > 80 else permitted_files

        return WorkspaceContext(
            request_text=request_text,
            relevant_files=files_content,
            tree_summary=summary_sample,
            available_tests=available_tests[:20],
            detected_keywords=keywords,
        )

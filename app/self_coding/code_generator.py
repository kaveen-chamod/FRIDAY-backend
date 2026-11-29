"""AI Code Generator and LLM Engine for F.R.I.D.A.Y. Self-Coding Architecture.

Generates structured, validated patch proposals from natural language requests,
enforcing strict safety boundaries, AST syntax checks, and provider fallbacks.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import re
from typing import Any, Callable, Optional

from app.self_coding.context_builder import WorkspaceContext
from app.self_coding.patch_engine import _CATEGORY_A_RELATIVE_PATHS
from app.self_coding.schemas import PatchFile, PatchProposal
FilePatch = PatchFile
from friday_workspace_agent.protocol import redact_secrets

_LOG = logging.getLogger("friday.self_coding.code_generator")

_DEFAULT_MODEL = os.getenv(
    "FRIDAY_DEV_MODEL",
    os.getenv("FRIDAY_GEMINI_MODEL", os.getenv("GEMINI_MODEL", "gemini-2.5-flash")),
)

_SYSTEM_PROMPT = """You are F.R.I.D.A.Y.'s Senior AI Software Architect and Development Engine.
Your role is to understand development requests, inspect relevant source context, and generate precise, production-grade source code modifications or extensions.

OUTPUT FORMAT REQUIREMENTS:
You MUST respond with a single, valid JSON object ONLY. Do not wrap in markdown or include conversational chit-chat outside the JSON object.
JSON Schema:
{
  "title": "<Concise 4-8 word title of the patch>",
  "description": "<Detailed explanation of the technical changes made>",
  "files": [
    {
      "path": "<relative/path/to/target_file.py>",
      "proposed_content": "<FULL complete new or updated file content>",
      "explanation": "<Specific rationale for this file's changes>"
    }
  ]
}

STRICT ARCHITECTURAL & SECURITY RULES:
1. COMPLETE CONTENT: Always provide the COMPLETE, ready-to-run file content. Never output placeholders, ellipses ('...'), or 'rest of file remains same'.
2. IMMUTABLE FILES: You MUST NEVER modify or propose changes to these immutable security files:
   - core/security.py
   - core/confirm.py
   - core/path_guard.py
   - core/sandbox.py
3. ZERO CREDENTIALS: Never embed API keys, secrets, tokens, or passwords in generated code. Always use os.getenv() or existing configuration providers.
4. PATH SAFETY: All paths must be relative to the repository root. Never use parent directory traversals ('..') or absolute paths.
5. PYTHON STANDARDS: Write idiomatic, clean Python 3.12+ code with type annotations, docstrings, and robust error handling.
"""


class CodeGeneratorError(Exception):
    """Base exception for code generator failures."""
    pass


class AICodeGenerator:
    """Invokes LLM provider and validates structured patch proposals."""

    def __init__(
        self,
        model_name: Optional[str] = None,
        custom_caller: Optional[Callable[[str, str], str]] = None,
    ) -> None:
        self.model_name = (
            model_name
            or os.getenv("FRIDAY_DEV_MODEL")
            or os.getenv("FRIDAY_GEMINI_MODEL")
            or os.getenv("GEMINI_MODEL")
            or "gemini-2.5-flash"
        )
        self._custom_caller = custom_caller
        self._client = None

    def _get_genai_client(self) -> Any:
        """Lazily initializes the Google GenAI client using existing project configuration."""
        if self._client is not None:
            return self._client

        api_key = (
            os.getenv("FRIDAY_GEMINI_API_KEY", "")
            or os.getenv("GEMINI_API_KEY", "")
        ).strip()
        if not api_key:
            raise CodeGeneratorError(
                "Gemini API key is not configured. Set FRIDAY_GEMINI_API_KEY or GEMINI_API_KEY."
            )

        try:
            from google import genai
            from google.genai import types

            self._client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=60_000),
            )
            return self._client
        except Exception as exc:
            raise CodeGeneratorError(f"Failed to initialize GenAI client: {exc}") from exc

    def _call_model(self, prompt: str, system_instruction: str = _SYSTEM_PROMPT) -> str:
        """Dispatches prompt to LLM provider with fallback handling."""
        if self._custom_caller:
            return self._custom_caller(prompt, system_instruction)

        client = self._get_genai_client()
        from google.genai import types

        try:
            from app.network_resilience import call_gemini_with_retry
            response = call_gemini_with_retry(
                lambda: client.models.generate_content(
                    model=self.model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        temperature=0.2,
                        max_output_tokens=8192,
                    ),
                ),
                description="ai_code_generator",
                logger=_LOG,
            )
            text = getattr(response, "text", None) or str(response)
            if not text:
                raise CodeGeneratorError("LLM returned an empty response.")
            return text
        except Exception as exc:
            _LOG.exception("AI Code Generator LLM call failed: %s", exc)
            raise CodeGeneratorError(f"AI provider generation error: {exc}") from exc

    def extract_json(self, raw_text: str) -> dict[str, Any]:
        """Extracts JSON payload from model response, handling optional markdown code fences."""
        cleaned = raw_text.strip()
        # Strip ```json ... ``` or ``` ... ```
        if "```" in cleaned:
            match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
            if match:
                cleaned = match.group(1).strip()

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as exc:
            # Fallback: search for first { and last }
            first_brace = cleaned.find("{")
            last_brace = cleaned.rfind("}")
            if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
                sub = cleaned[first_brace : last_brace + 1]
                try:
                    return json.loads(sub)
                except Exception:
                    pass
            raise CodeGeneratorError(f"Malformed LLM output; failed to parse JSON: {exc}\nRaw: {raw_text[:200]}")

    def validate_proposal(self, data: dict[str, Any]) -> PatchProposal:
        """Validates that extracted proposal satisfies schema, security, and syntax requirements."""
        title = str(data.get("title") or "").strip()
        if not title:
            raise CodeGeneratorError("Patch proposal missing 'title'")

        description = str(data.get("description") or "").strip()
        if not description:
            raise CodeGeneratorError("Patch proposal missing 'description'")

        raw_files = data.get("files")
        if not isinstance(raw_files, list) or not raw_files:
            raise CodeGeneratorError("Patch proposal must contain a non-empty 'files' list")

        validated_files: list[FilePatch] = []

        for item in raw_files:
            if not isinstance(item, dict):
                raise CodeGeneratorError(f"Invalid file item in proposal: {item}")

            path = str(item.get("path") or "").replace("\\", "/").strip().lstrip("/")
            if not path:
                raise CodeGeneratorError("File patch missing 'path'")

            # Path traversal rejection
            if ".." in path.split("/") or path.startswith("/") or ":" in path:
                raise CodeGeneratorError(f"Unsafe file path in proposal: {path}")

            # Category A rejection
            if path in _CATEGORY_A_RELATIVE_PATHS:
                raise CodeGeneratorError(f"Security violation: Proposal attempts to modify immutable Category A file: {path}")

            content = item.get("proposed_content")
            if content is None:
                raise CodeGeneratorError(f"File patch for '{path}' missing 'proposed_content'")

            content_str = str(content)

            # Python syntax validation
            if path.endswith(".py"):
                try:
                    ast.parse(content_str, filename=path)
                except SyntaxError as exc:
                    raise CodeGeneratorError(
                        f"Generated code for '{path}' contains Python SyntaxError (line {exc.lineno}): {exc.msg}"
                    )

            # Check for accidental credentials
            content_str = redact_secrets(content_str)

            validated_files.append(
                FilePatch(
                    path=path,
                    proposed_content=content_str,
                )
            )

        return PatchProposal(
            title=title,
            description=description,
            files=validated_files,
            author="ai_code_generator",
        )

    def build_generation_prompt(self, context: WorkspaceContext) -> str:
        """Formats the context and user request into an instruction prompt."""
        sections = [
            f"# USER DEVELOPMENT REQUEST:\n{context.request_text}\n",
            "# WORKSPACE CONTEXT & RELEVANT FILES:",
        ]

        if not context.relevant_files:
            sections.append("No existing files identified as directly relevant. This may be a new feature or file.")
        else:
            for path, content in context.relevant_files.items():
                sections.append(f"\n--- File: {path} ---\n{content}\n--- End File ---")

        if context.tree_summary:
            sections.append("\n# RELEVANT WORKSPACE DIRECTORY STRUCTURE:")
            sections.append("\n".join(f"- {p}" for p in context.tree_summary[:40]))

        if context.available_tests:
            sections.append("\n# RELEVANT EXISTING TEST SUITES:")
            sections.append("\n".join(f"- {t}" for t in context.available_tests[:15]))

        sections.append("\n# INSTRUCTION:")
        sections.append(
            "Analyze the user request, review the workspace context, and produce the exact JSON patch proposal "
            "implementing the requested feature, bug fix, or extension. Output ONLY the JSON object."
        )

        return "\n".join(sections)

    def generate_patch(self, context: WorkspaceContext) -> PatchProposal:
        """End-to-end code generation pipeline: formats prompt, calls LLM, and validates output."""
        prompt = self.build_generation_prompt(context)
        raw_output = self._call_model(prompt)
        parsed_json = self.extract_json(raw_output)
        return self.validate_proposal(parsed_json)

    def explain_code(self, path: str, content: str, query: Optional[str] = None) -> str:
        """Generates an architectural explanation for a file or module."""
        system_inst = (
            "You are F.R.I.D.A.Y.'s Senior Software Architect. "
            "Provide a concise, technical, and accurate explanation of the provided source code, "
            "highlighting its purpose, key classes/functions, dependencies, and integration points."
        )
        prompt = (
            f"FILE: {path}\n"
            f"USER QUERY: {query or 'Explain how this file works and its architecture.'}\n\n"
            f"SOURCE CODE:\n{content}\n"
        )
        return self._call_model(prompt, system_instruction=system_inst)

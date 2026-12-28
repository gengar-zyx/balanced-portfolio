"""Structured CLI errors with stable exit codes and actionable fix hints."""

from __future__ import annotations

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 4


class CliError(Exception):
    """Error carrying a stable exit code, concise reason, and copy-pasteable fix."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = EXIT_RUNTIME,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.hint = hint

    def format_text(self) -> str:
        lines = [f"Error: {self.message}"]
        if self.hint:
            lines.append(f"Fix: {self.hint}")
        return "\n".join(lines)

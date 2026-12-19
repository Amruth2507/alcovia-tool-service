"""Standard error types and response envelopes for the tool service."""

from __future__ import annotations

from typing import Any

VALID_ERROR_CODES = frozenset(
    {"forbidden", "not_found", "invalid_request", "needs_clarification"}
)


class ToolError(Exception):
    """Domain error translated directly into the standard tool error envelope."""

    def __init__(self, code: str, message: str) -> None:
        if code not in VALID_ERROR_CODES:
            raise ValueError(f"Unsupported error code: {code!r}")
        super().__init__(message)
        self.code = code
        self.message = message


def ok_response(data: dict[str, Any]) -> dict[str, Any]:
    """Wrap a successful tool payload."""
    return {"ok": True, "data": data}


def error_response(code: str, message: str) -> dict[str, Any]:
    """Wrap a tool error payload."""
    if code not in VALID_ERROR_CODES:
        code = "invalid_request"
    return {"ok": False, "error": {"code": code, "message": message}}

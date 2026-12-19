"""Centralized authentication, role resolution, and student access control."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.errors import ToolError
from app.store import DataStore

VALID_ROLES = frozenset({"teen", "parent", "coach"})


@dataclass(frozen=True)
class CallerContext:
    """Verified identity and student access scope for a tool call."""

    caller_id: str
    role: str
    allowed_student_ids: frozenset[str]


def resolve_caller(caller_id: Any, role: Any, store: DataStore) -> CallerContext:
    """Validate role/caller_id and compute the exact set of authorized students."""
    if not isinstance(role, str) or role.strip().lower() not in VALID_ROLES:
        raise ToolError(
            "invalid_request",
            "Field 'role' must be one of: 'teen', 'parent', 'coach'.",
        )
    normalized_role = role.strip().lower()

    if not isinstance(caller_id, str) or not caller_id.strip():
        raise ToolError(
            "invalid_request",
            "Field 'caller_id' must be a non-empty string.",
        )
    cid = caller_id.strip().upper()

    if normalized_role == "teen":
        if cid not in store.students:
            raise ToolError(
                "forbidden",
                f"Caller '{cid}' is not a recognized teen account.",
            )
        return CallerContext(
            caller_id=cid,
            role="teen",
            allowed_student_ids=frozenset({cid}),
        )

    if normalized_role == "parent":
        parent = store.parents.get(cid)
        if parent is None:
            raise ToolError(
                "forbidden",
                f"Caller '{cid}' is not a recognized parent account.",
            )
        allowed = frozenset(
            sid
            for sid in parent["student_ids"]
            if sid in store.students and cid in store.students[sid]["parent_ids"]
        )
        return CallerContext(
            caller_id=cid,
            role="parent",
            allowed_student_ids=allowed,
        )

    coach = store.coaches.get(cid)
    if coach is None:
        raise ToolError(
            "forbidden",
            f"Caller '{cid}' is not a recognized coach account.",
        )
    allowed = frozenset(
        sid
        for sid in coach["student_ids"]
        if sid in store.students and store.students[sid]["coach_id"] == cid
    )
    return CallerContext(
        caller_id=cid,
        role="coach",
        allowed_student_ids=allowed,
    )


def require_student_access(
    ctx: CallerContext,
    raw_student_id: Any,
    store: DataStore,
) -> dict[str, Any]:
    """Authorize access to a student without leaking whether unauthorized students exist."""
    if raw_student_id is None or (isinstance(raw_student_id, str) and not raw_student_id.strip()):
        if len(ctx.allowed_student_ids) > 1:
            raise ToolError(
                "needs_clarification",
                "You have access to multiple students. Call list_students and specify the exact student_id.",
            )
        raise ToolError(
            "invalid_request",
            "Missing required argument 'student_id'.",
        )

    if not isinstance(raw_student_id, str):
        raise ToolError(
            "invalid_request",
            "Argument 'student_id' must be a string.",
        )

    cleaned = raw_student_id.strip()
    sid = cleaned.upper()
    if sid in ctx.allowed_student_ids:
        return store.students[sid]

    # Check only within the caller's authorized students if a name was supplied instead of an ID.
    name_query = " ".join(cleaned.lower().split())
    authorized_matches: list[dict[str, Any]] = []
    if len(name_query) >= 2:
        for allowed_sid in sorted(ctx.allowed_student_ids):
            student = store.students[allowed_sid]
            full_name = student["name"].lower()
            parts = full_name.split()
            if full_name.startswith(name_query) or any(
                part.startswith(name_query) for part in parts
            ):
                authorized_matches.append(student)
    if len(authorized_matches) > 1:
        options = ", ".join(f"{s['student_id']} ({s['name']})" for s in authorized_matches)
        raise ToolError(
            "needs_clarification",
            f"Multiple authorized students match '{cleaned}': {options}. Specify the exact student_id.",
        )
    if len(authorized_matches) == 1:
        match = authorized_matches[0]
        raise ToolError(
            "needs_clarification",
            f"Pass student_id '{match['student_id']}' for {match['name']} rather than a name.",
        )

    raise ToolError(
        "forbidden",
        "You are not authorized to access this student.",
    )

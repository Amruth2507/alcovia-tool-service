"""In-memory data store backed by an append-only write-ahead log (WAL).

Design principles (inspired by Kleppmann, *Designing Data-Intensive Applications*):
- Single source of truth: timezone comes from meta.json and scheduling rules
  (notice window, monthly limit, blackout dates) are derived from the latest
  deduplicated entries in faqs.json rather than hardcoded constants.
- Write-ahead durability & atomicity: mutations are flushed and fsynced to
  actions_log.jsonl *before* in-memory state is updated, so a failed disk write
  leaves zero partial state.
- Event-log replay: restarting the service without POST /reset replays valid
  events from actions_log.jsonl (ignoring any torn trailing line).
- Secondary indexes: O(1) lookup maps for students, sessions, mentors, and logs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("alcovia.store")

_MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_NOTICE_RE = re.compile(r"(\d+)\s+hours?(?:['’])?\s+notice", re.IGNORECASE)
_MONTHLY_LIMIT_RE = re.compile(
    r"up\s+to\s+(\d+)\s+sessions?\s+(?:a|per)\s+month", re.IGNORECASE
)
_BLACKOUT_RE = re.compile(
    r"no\s+sessions?\s+from\s+(\d{1,2})\s+([A-Za-z]+)\s+(?:to|through|-)\s+(\d{1,2})\s+([A-Za-z]+)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BlackoutRange:
    """Annual recurring inclusive month/day blackout window (supports year-wrap)."""

    start_month: int
    start_day: int
    end_month: int
    end_day: int
    label: str
    name: str = "blackout period"

    def contains(self, target_date: date) -> bool:
        md = (target_date.month, target_date.day)
        start = (self.start_month, self.start_day)
        end = (self.end_month, self.end_day)
        if start <= end:
            return start <= md <= end
        return md >= start or md <= end


_BLACKOUT_NAME_RE = re.compile(
    r"is\s+there\s+(?:a|an)\s+([^?]+?)\??$",
    re.IGNORECASE,
)


def _extract_blackout_name(question: str) -> str:
    match = _BLACKOUT_NAME_RE.search(question.strip())
    if match:
        return " ".join(match.group(1).strip().lower().split())
    return "blackout period"


@dataclass(frozen=True)
class ProgramPolicy:
    """Operational rules derived from the active (latest) FAQ entries."""

    reschedule_notice_hours: int = 12
    monthly_reschedule_limit: int = 3
    blackout_ranges: tuple[BlackoutRange, ...] = ()

    def find_blackout(self, dt_local: datetime) -> BlackoutRange | None:
        d = dt_local.date()
        for window in self.blackout_ranges:
            if window.contains(d):
                return window
        return None


def _derive_policy_from_faqs(faqs: list[dict[str, Any]]) -> ProgramPolicy:
    """Extract scheduling rules from the deduplicated latest FAQs (single source of truth)."""
    notice_hours = 12
    monthly_limit = 3
    found_notice = False
    found_limit = False
    blackouts: list[BlackoutRange] = []

    for faq in faqs:
        answer = faq["answer"]
        notice_match = _NOTICE_RE.search(answer)
        if notice_match:
            notice_hours = int(notice_match.group(1))
            found_notice = True

        limit_match = _MONTHLY_LIMIT_RE.search(answer)
        if limit_match:
            monthly_limit = int(limit_match.group(1))
            found_limit = True

        blackout_match = _BLACKOUT_RE.search(answer)
        if blackout_match:
            s_day = int(blackout_match.group(1))
            s_month_name = blackout_match.group(2)
            e_day = int(blackout_match.group(3))
            e_month_name = blackout_match.group(4)
            s_month = _MONTH_MAP.get(s_month_name.lower())
            e_month = _MONTH_MAP.get(e_month_name.lower())
            if s_month is not None and e_month is not None:
                label = f"{s_day} {s_month_name} to {e_day} {e_month_name}"
                blackouts.append(
                    BlackoutRange(
                        start_month=s_month,
                        start_day=s_day,
                        end_month=e_month,
                        end_day=e_day,
                        label=label,
                        name=_extract_blackout_name(faq.get("question", "")),
                    )
                )

    if not found_notice:
        logger.warning(
            "No FAQ matched reschedule notice pattern; using fallback default (%dh)",
            notice_hours,
        )
    if not found_limit:
        logger.warning(
            "No FAQ matched monthly reschedule limit pattern; using fallback default (%d/month)",
            monthly_limit,
        )

    return ProgramPolicy(
        reschedule_notice_hours=notice_hours,
        monthly_reschedule_limit=monthly_limit,
        blackout_ranges=tuple(blackouts),
    )


def _clean_student_name(raw_name: str) -> str:
    """Collapse extra whitespace and fix all-lowercase names without altering mixed case."""
    cleaned = " ".join(raw_name.strip().split())
    if cleaned == cleaned.lower():
        return " ".join(part.capitalize() for part in cleaned.split())
    return cleaned


def _clean_optional_text(value: Any) -> str | None:
    """Return stripped text or None for null/empty strings."""
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def parse_iso_datetime(raw: str, target_tz: tzinfo) -> datetime:
    """Parse an ISO-8601 timestamp (supporting Z or offsets) and convert to target_tz."""
    normalized = raw.strip()
    if normalized.endswith("Z") or normalized.endswith("z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=target_tz)
    return dt.astimezone(target_tz)


def format_iso(dt: datetime, target_tz: tzinfo) -> str:
    """Format a datetime in target_tz with its UTC offset and no microseconds."""
    return dt.astimezone(target_tz).replace(microsecond=0).isoformat()


def _resolve_timezone(meta: dict[str, Any]) -> tuple[str, tzinfo, datetime]:
    """Derive timezone and reference clock strictly from meta.json."""
    raw_now = str(meta["now"]).strip()
    if raw_now.endswith("Z") or raw_now.endswith("z"):
        raw_now = raw_now[:-1] + "+00:00"
    parsed_now = datetime.fromisoformat(raw_now)
    if parsed_now.tzinfo is None:
        raise ValueError("meta.json 'now' must include a UTC offset.")

    tz_name = str(meta.get("timezone") or "").strip()
    resolved_tz: tzinfo = parsed_now.tzinfo
    if tz_name:
        try:
            resolved_tz = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            logger.warning("ZoneInfo(%r) unavailable; falling back to offset from meta.now", tz_name)
    else:
        tz_name = str(parsed_now.tzinfo)

    return tz_name, resolved_tz, parsed_now.astimezone(resolved_tz)


def _parse_progress_date(raw_date: str) -> date:
    """Parse YYYY-MM-DD or day-first DD/MM/YYYY date strings."""
    value = raw_date.strip()
    if "/" in value:
        return datetime.strptime(value, "%d/%m/%Y").date()
    return date.fromisoformat(value)


def _parse_counter_suffix(identifier: str) -> int:
    match = re.search(r"(\d+)$", identifier)
    return int(match.group(1)) if match else 0


def _compute_idempotency_key(record: dict[str, Any]) -> str:
    """Deterministic fingerprint so downstream log consumers can deduplicate deliveries."""
    canonical = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class DataStore:
    """Thread-safe store with WAL durability, startup replay, and atomic reset."""

    def __init__(
        self,
        data_dir: Path,
        actions_log_path: Path,
        *,
        replay_log: bool = True,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.actions_log_path = Path(actions_log_path)
        self.lock = threading.RLock()

        self.now: datetime
        self.tz: tzinfo
        self.timezone_name: str
        self.policy: ProgramPolicy
        self.students: dict[str, dict[str, Any]]
        self.parents: dict[str, dict[str, Any]]
        self.coaches: dict[str, dict[str, Any]]
        self.roadmaps: dict[str, dict[str, Any]]
        self.sessions_by_id: dict[str, dict[str, Any]]
        self.sessions_by_student: dict[str, list[dict[str, Any]]]
        self.sessions_by_mentor: dict[str, list[dict[str, Any]]]
        self.progress_by_student: dict[str, list[dict[str, Any]]]
        self.faqs: list[dict[str, Any]]

        self.reschedule_counts: dict[tuple[str, int, int], int]
        self.task_counter: int
        self.feedback_counter: int
        self.event_seq: int

        self._load_state(replay_log=replay_log)

    def _read_json(self, filename: str) -> Any:
        with (self.data_dir / filename).open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def _build_base_snapshot(self) -> dict[str, Any]:
        """Build a clean, normalized snapshot in local variables for atomic swap."""
        meta = self._read_json("meta.json")
        tz_name, tz, now = _resolve_timezone(meta)

        students: dict[str, dict[str, Any]] = {}
        for row in self._read_json("students.json"):
            sid = str(row["student_id"]).strip().upper()
            students[sid] = {
                "student_id": sid,
                "name": _clean_student_name(str(row["name"])),
                "grade": int(row["grade"]),
                "coach_id": str(row["coach_id"]).strip().upper(),
                "parent_ids": [str(pid).strip().upper() for pid in row.get("parent_ids", [])],
                "status": str(row["status"]).strip().lower(),
                "joined_on": str(row["joined_on"]).strip(),
                "phone": row.get("phone"),
            }

        parents: dict[str, dict[str, Any]] = {}
        for row in self._read_json("parents.json"):
            pid = str(row["parent_id"]).strip().upper()
            parents[pid] = {
                "parent_id": pid,
                "name": str(row["name"]).strip(),
                "student_ids": [str(sid).strip().upper() for sid in row.get("student_ids", [])],
            }

        coaches: dict[str, dict[str, Any]] = {}
        for row in self._read_json("coaches.json"):
            cid = str(row["coach_id"]).strip().upper()
            coaches[cid] = {
                "coach_id": cid,
                "name": str(row["name"]).strip(),
                "student_ids": [str(sid).strip().upper() for sid in row.get("student_ids", [])],
            }

        roadmaps: dict[str, dict[str, Any]] = {}
        for row in self._read_json("roadmaps.json"):
            sid = str(row["student_id"]).strip().upper()
            roadmap = copy.deepcopy(row)
            roadmap["student_id"] = sid
            roadmaps[sid] = roadmap

        progress_by_student: dict[str, list[dict[str, Any]]] = {}
        for row in self._read_json("progress_logs.json"):
            sid = str(row["student_id"]).strip().upper()
            parsed_date = _parse_progress_date(str(row["date"]))
            entry = {
                "log_id": str(row["log_id"]).strip(),
                "student_id": sid,
                "date_obj": parsed_date,
                "date": parsed_date.isoformat(),
                "text": str(row["text"]).strip(),
                "logged_by": str(row.get("logged_by", "")).strip().upper(),
            }
            progress_by_student.setdefault(sid, []).append(entry)
        for entries in progress_by_student.values():
            entries.sort(key=lambda item: (item["date_obj"], item["log_id"]))

        sessions_by_id: dict[str, dict[str, Any]] = {}
        sessions_by_student: dict[str, list[dict[str, Any]]] = {}
        sessions_by_mentor: dict[str, list[dict[str, Any]]] = {}
        for row in self._read_json("sessions.json"):
            sess_id = str(row["session_id"]).strip().upper()
            if sess_id in sessions_by_id:
                continue
            sid = str(row["student_id"]).strip().upper()
            mid = str(row["mentor_id"]).strip().upper()
            start_dt = parse_iso_datetime(str(row["start"]), tz)
            session = {
                "session_id": sess_id,
                "student_id": sid,
                "mentor_id": mid,
                "mentor_name": str(row["mentor_name"]).strip(),
                "type": str(row["type"]).strip(),
                "start_dt": start_dt,
                "start": format_iso(start_dt, tz),
                "duration_min": int(row["duration_min"]),
                "status": str(row["status"]).strip().lower(),
                "internal_note": _clean_optional_text(row.get("internal_note")),
                "summary_for_family": _clean_optional_text(row.get("summary_for_family")),
            }
            sessions_by_id[sess_id] = session
            sessions_by_student.setdefault(sid, []).append(session)
            sessions_by_mentor.setdefault(mid, []).append(session)

        latest_faqs: dict[str, dict[str, Any]] = {}
        for row in self._read_json("faqs.json"):
            q_key = " ".join(str(row["question"]).strip().lower().split())
            updated_date = date.fromisoformat(str(row["updated_at"]).strip())
            faq = {
                "faq_id": str(row["faq_id"]).strip(),
                "question": str(row["question"]).strip(),
                "answer": str(row["answer"]).strip(),
                "category": str(row.get("category", "")).strip().lower(),
                "updated_at": str(row["updated_at"]).strip(),
                "updated_date": updated_date,
                "audience": str(row.get("audience", "all")).strip().lower(),
            }
            existing = latest_faqs.get(q_key)
            if existing is None or faq["updated_date"] > existing["updated_date"]:
                latest_faqs[q_key] = faq
        faqs = sorted(latest_faqs.values(), key=lambda item: item["faq_id"])
        policy = _derive_policy_from_faqs(faqs)

        return {
            "now": now,
            "tz": tz,
            "timezone_name": tz_name,
            "policy": policy,
            "students": students,
            "parents": parents,
            "coaches": coaches,
            "roadmaps": roadmaps,
            "sessions_by_id": sessions_by_id,
            "sessions_by_student": sessions_by_student,
            "sessions_by_mentor": sessions_by_mentor,
            "progress_by_student": progress_by_student,
            "faqs": faqs,
            "reschedule_counts": {},
            "task_counter": 0,
            "feedback_counter": 0,
            "event_seq": 0,
        }

    def _replay_log_into(self, snapshot: dict[str, Any]) -> None:
        """Replay durable WAL entries to recover state across restarts (ignores torn tail lines)."""
        if not self.actions_log_path.exists():
            return

        tz: tzinfo = snapshot["tz"]
        now: datetime = snapshot["now"]
        sessions_by_id: dict[str, dict[str, Any]] = snapshot["sessions_by_id"]
        reschedule_counts: dict[tuple[str, int, int], int] = snapshot["reschedule_counts"]

        # Note: sessions_by_id, sessions_by_student, and sessions_by_mentor intentionally
        # share the same session dict references, so in-place updates during replay stay in sync.
        raw_lines = self.actions_log_path.read_text(encoding="utf-8").splitlines()
        last_nonempty_idx = max(
            (i for i, line in enumerate(raw_lines) if line.strip()),
            default=-1,
        )
        seen_keys: set[str] = set()
        for idx, raw_line in enumerate(raw_lines):
            line_no = idx + 1
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                event = json.loads(stripped)
            except json.JSONDecodeError:
                if idx == last_nonempty_idx:
                    logger.warning("Ignoring torn trailing WAL line %d during replay", line_no)
                else:
                    logger.error("Ignoring corrupt mid-file WAL line %d during replay", line_no)
                continue
            if not isinstance(event, dict):
                continue

            seq = event.get("seq")
            if isinstance(seq, int):
                snapshot["event_seq"] = max(snapshot["event_seq"], seq)
            else:
                snapshot["event_seq"] += 1

            idem_key = event.get("idempotency_key")
            if isinstance(idem_key, str) and idem_key:
                if idem_key in seen_keys:
                    logger.warning(
                        "Skipping duplicate WAL event line %d (idempotency_key=%s)",
                        line_no,
                        idem_key,
                    )
                    continue
                seen_keys.add(idem_key)

            tool = event.get("tool")
            if tool == "reschedule_session":
                sess_id = str(event.get("session_id", "")).strip().upper()
                new_start = event.get("new_start")
                session = sessions_by_id.get(sess_id)
                if session is not None and isinstance(new_start, str):
                    try:
                        new_dt = parse_iso_datetime(new_start, tz)
                    except ValueError:
                        continue
                    session["start_dt"] = new_dt
                    session["start"] = format_iso(new_dt, tz)
                    event_ts = now
                    raw_ts = event.get("timestamp")
                    if isinstance(raw_ts, str):
                        try:
                            event_ts = parse_iso_datetime(raw_ts, tz)
                        except ValueError:
                            event_ts = now
                    month_key = (session["student_id"], event_ts.year, event_ts.month)
                    reschedule_counts[month_key] = reschedule_counts.get(month_key, 0) + 1
            elif tool == "escalate_to_coach":
                tid = str(event.get("task_id", ""))
                snapshot["task_counter"] = max(
                    snapshot["task_counter"] + 1, _parse_counter_suffix(tid)
                )
            elif tool == "log_feedback":
                fb_id = str(event.get("feedback_id", ""))
                snapshot["feedback_counter"] = max(
                    snapshot["feedback_counter"] + 1, _parse_counter_suffix(fb_id)
                )

    def _apply_snapshot(self, snapshot: dict[str, Any]) -> None:
        self.now = snapshot["now"]
        self.tz = snapshot["tz"]
        self.timezone_name = snapshot["timezone_name"]
        self.policy = snapshot["policy"]
        self.students = snapshot["students"]
        self.parents = snapshot["parents"]
        self.coaches = snapshot["coaches"]
        self.roadmaps = snapshot["roadmaps"]
        self.sessions_by_id = snapshot["sessions_by_id"]
        self.sessions_by_student = snapshot["sessions_by_student"]
        self.sessions_by_mentor = snapshot["sessions_by_mentor"]
        self.progress_by_student = snapshot["progress_by_student"]
        self.faqs = snapshot["faqs"]
        self.reschedule_counts = snapshot["reschedule_counts"]
        self.task_counter = snapshot["task_counter"]
        self.feedback_counter = snapshot["feedback_counter"]
        self.event_seq = snapshot["event_seq"]

    def _load_state(self, *, replay_log: bool) -> None:
        with self.lock:
            snapshot = self._build_base_snapshot()
            self.actions_log_path.parent.mkdir(parents=True, exist_ok=True)
            if replay_log and self.actions_log_path.exists():
                self._replay_log_into(snapshot)
            else:
                with self.actions_log_path.open("w", encoding="utf-8") as fh:
                    fh.flush()
                    os.fsync(fh.fileno())
            self._apply_snapshot(snapshot)

    def reset(self) -> None:
        """Atomically reload the original dataset and durably clear the WAL."""
        self._load_state(replay_log=False)

    def peek_next_task_id(self) -> str:
        """Preview the next task ID without mutating state until WAL commit succeeds."""
        return f"T-{self.task_counter + 1:04d}"

    def peek_next_feedback_id(self) -> str:
        """Preview the next feedback ID without mutating state until WAL commit succeeds."""
        return f"FB-{self.feedback_counter + 1:04d}"

    def write_wal_action(self, record: dict[str, Any]) -> dict[str, Any]:
        """Durably append an action event to the WAL (flush + fsync) before mutating memory."""
        with self.lock:
            next_seq = self.event_seq + 1
            enriched = {
                "seq": next_seq,
                "idempotency_key": _compute_idempotency_key(record),
                **record,
            }
            line = json.dumps(enriched, ensure_ascii=False)
            with self.actions_log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            self.event_seq = next_seq
            return enriched

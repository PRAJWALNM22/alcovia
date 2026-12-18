from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Callable

from app.store import DataStore, parse_flexible_date, parse_iso_datetime

VALID_ROLES = {"teen", "parent", "coach"}
WINTER_BREAK_START = date(2026, 12, 30)
WINTER_BREAK_END = date(2027, 1, 3)
RESCHEDULE_NOTICE = timedelta(hours=12)
MAX_RESCHEDULES_PER_MONTH = 3

STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does",
    "for", "from", "get", "how", "i", "if", "in", "is", "it", "my", "of",
    "on", "or", "the", "there", "to", "what", "when", "where", "who", "with",
}


class ToolError(Exception):
    """Structured error returned to the model."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _require_non_empty_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ToolError("invalid_request", f"'{key}' must be a non-empty string.")
    return val.strip()


def authorize_caller(store: DataStore, caller_id: Any, role: Any) -> tuple[str, str]:
    """Verify caller_id and role exist and match."""
    if not isinstance(role, str) or role not in VALID_ROLES:
        raise ToolError("invalid_request", "role must be one of 'teen', 'parent', or 'coach'.")
    if not isinstance(caller_id, str) or not caller_id.strip():
        raise ToolError("invalid_request", "caller_id must be a non-empty string.")

    cid = caller_id.strip().upper()
    if role == "teen" and cid not in store.students:
        raise ToolError("forbidden", "Caller is not authorized as a teen.")
    if role == "parent" and cid not in store.parents:
        raise ToolError("forbidden", "Caller is not authorized as a parent.")
    if role == "coach" and cid not in store.coaches:
        raise ToolError("forbidden", "Caller is not authorized as a coach.")
    return cid, role


def accessible_student_ids(store: DataStore, caller_id: str, role: str) -> set[str]:
    """Return the set of student_ids the authenticated caller may access."""
    if role == "teen":
        return {caller_id}
    if role == "parent":
        return set(store.parents[caller_id]["student_ids"])
    if role == "coach":
        return set(store.coaches[caller_id]["student_ids"])
    return set()


def authorize_student_access(
    store: DataStore, caller_id: str, role: str, student_id: Any
) -> str:
    """Validate student_id and enforce that caller is allowed to access this student."""
    if not isinstance(student_id, str) or not student_id.strip():
        raise ToolError("invalid_request", "'student_id' must be a non-empty string.")
    sid = student_id.strip().upper()

    if role == "teen" and sid != caller_id:
        raise ToolError("forbidden", "Teens can only access their own records.")
    if sid not in store.students:
        raise ToolError("not_found", f"Student '{sid}' was not found.")
    if sid not in accessible_student_ids(store, caller_id, role):
        raise ToolError("forbidden", f"Caller '{caller_id}' does not have access to student '{sid}'.")
    return sid


def _format_session(session: dict[str, Any]) -> dict[str, Any]:
    """Format session for tool output, never exposing internal_note."""
    summary = session.get("summary_for_family")
    return {
        "session_id": session["session_id"],
        "student_id": session["student_id"],
        "type": session["type"],
        "mentor_name": session["mentor_name"],
        "start": session["start"],
        "duration_min": session["duration_min"],
        "status": session["status"],
        "summary": summary if summary else None,
    }


def _tokenize(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {w for w in words if w not in STOP_WORDS and len(w) > 1}


def handle_list_students(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    name_filter = args.get("name")
    if name_filter is not None and not isinstance(name_filter, str):
        raise ToolError("invalid_request", "'name' must be a string if provided.")
    needle = name_filter.strip().lower() if name_filter else ""

    allowed = accessible_student_ids(store, caller_id, role)
    results = []
    for sid in sorted(allowed):
        student = store.students.get(sid)
        if not student:
            continue
        if needle and needle not in student["name"].lower():
            continue
        results.append(
            {
                "student_id": student["student_id"],
                "name": student["name"],
                "grade": student["grade"],
                "coach_id": student["coach_id"],
                "status": student["status"],
            }
        )
    return {"students": results}


def handle_get_roadmap(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    sid = authorize_student_access(store, caller_id, role, args.get("student_id"))
    roadmap = store.roadmaps.get(sid)
    if not roadmap:
        raise ToolError("not_found", f"No roadmap has been created yet for student '{sid}'.")
    return {
        "student_id": roadmap["student_id"],
        "updated_at": roadmap["updated_at"],
        "goals": roadmap["goals"],
    }


def handle_list_sessions(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    sid = authorize_student_access(store, caller_id, role, args.get("student_id"))
    status_filter = args.get("status")
    if status_filter is not None:
        if not isinstance(status_filter, str) or status_filter not in {"upcoming", "past"}:
            raise ToolError("invalid_request", "'status' must be 'upcoming', 'past', or omitted.")

    matched = [s for s in store.sessions.values() if s["student_id"] == sid]
    if status_filter == "upcoming":
        matched = [
            s for s in matched
            if s["start_dt"] > store.now and s["status"] != "cancelled"
        ]
    elif status_filter == "past":
        matched = [s for s in matched if s["start_dt"] <= store.now]

    matched.sort(key=lambda s: (s["start_dt"], s["session_id"]))
    return {"sessions": [_format_session(s) for s in matched]}


def handle_get_progress(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    sid = authorize_student_access(store, caller_id, role, args.get("student_id"))

    from_raw = args.get("from")
    to_raw = args.get("to")
    from_date: date | None = None
    to_date: date | None = None

    if from_raw is not None:
        try:
            from_date = parse_flexible_date(from_raw)
        except Exception:
            raise ToolError("invalid_request", "'from' must be a valid date (YYYY-MM-DD).")
    if to_raw is not None:
        try:
            to_date = parse_flexible_date(to_raw)
        except Exception:
            raise ToolError("invalid_request", "'to' must be a valid date (YYYY-MM-DD).")
    if from_date and to_date and from_date > to_date:
        raise ToolError("invalid_request", "'from' date cannot be after 'to' date.")

    entries = []
    for entry in store.progress_logs:
        if entry["student_id"] != sid:
            continue
        if from_date and entry["date_obj"] < from_date:
            continue
        if to_date and entry["date_obj"] > to_date:
            continue
        entries.append(entry)

    entries.sort(key=lambda e: (e["date_obj"], e["log_id"]))
    return {
        "entries": [
            {
                "log_id": e["log_id"],
                "student_id": e["student_id"],
                "date": e["date"],
                "text": e["text"],
            }
            for e in entries
        ]
    }


def handle_search_faqs(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    query = _require_non_empty_str(args, "query")
    query_lower = query.lower()
    query_tokens = _tokenize(query)

    # Keep only the latest updated_at entry per normalized question.
    latest_by_question: dict[str, dict[str, Any]] = {}
    for faq in store.faqs:
        if faq.get("audience") == "internal" and role != "coach":
            continue
        q_key = faq["question"].strip().lower()
        existing = latest_by_question.get(q_key)
        if existing is None or faq["updated_at"] > existing["updated_at"]:
            latest_by_question[q_key] = faq

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for faq in latest_by_question.values():
        q_text = faq["question"].lower()
        a_text = faq["answer"].lower()
        c_text = faq.get("category", "").lower()

        score = 0.0
        if query_lower in q_text:
            score += 10.0
        elif query_lower in a_text:
            score += 4.0

        q_tokens = _tokenize(q_text)
        a_tokens = _tokenize(a_text)
        c_tokens = _tokenize(c_text)

        if query_tokens:
            q_overlap = len(query_tokens & q_tokens)
            a_overlap = len(query_tokens & a_tokens)
            c_overlap = len(query_tokens & c_tokens)
            score += q_overlap * 3.0 + a_overlap * 1.0 + c_overlap * 1.5

        if score > 0:
            scored.append((score, faq["updated_at"], faq))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return {
        "results": [
            {
                "faq_id": faq["faq_id"],
                "question": faq["question"],
                "answer": faq["answer"],
                "updated_at": faq["updated_at"],
            }
            for _, _, faq in scored
        ]
    }


def handle_reschedule_session(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    session_id = _require_non_empty_str(args, "session_id").upper()
    new_dt_raw = _require_non_empty_str(args, "new_datetime")

    session = store.sessions.get(session_id)
    if not session:
        raise ToolError("not_found", f"Session '{session_id}' was not found.")

    sid = authorize_student_access(store, caller_id, role, session["student_id"])
    student = store.students[sid]
    if student["status"] == "paused":
        raise ToolError("invalid_request", f"Student '{sid}' is currently paused and cannot reschedule sessions.")

    if session["status"] != "scheduled":
        raise ToolError("invalid_request", f"Only scheduled sessions can be rescheduled (current status: '{session['status']}').")

    if session["start_dt"] <= store.now:
        raise ToolError("invalid_request", "Cannot reschedule a session that has already passed.")

    if session["start_dt"] - store.now < RESCHEDULE_NOTICE:
        raise ToolError("invalid_request", "Sessions must be rescheduled with at least 12 hours' notice.")

    # Date-only input lacks a time component -> needs clarification.
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", new_dt_raw):
        raise ToolError("needs_clarification", "Please provide a specific time as well as the date for the rescheduled session.")

    try:
        new_dt = parse_iso_datetime(new_dt_raw)
    except Exception:
        raise ToolError("invalid_request", "'new_datetime' must be a valid ISO-8601 datetime.")

    if new_dt <= store.now:
        raise ToolError("invalid_request", "New session time must be in the future.")

    if WINTER_BREAK_START <= new_dt.date() <= WINTER_BREAK_END:
        raise ToolError("invalid_request", "No sessions can be scheduled during the winter break (30 December to 3 January).")

    month_key = store.now.strftime("%Y-%m")
    if store.reschedule_counts.get((sid, month_key), 0) >= MAX_RESCHEDULES_PER_MONTH:
        raise ToolError("invalid_request", f"Student '{sid}' has reached the limit of {MAX_RESCHEDULES_PER_MONTH} reschedules this month.")

    duration = timedelta(minutes=session["duration_min"])
    new_end = new_dt + duration
    for other in store.sessions.values():
        if other["session_id"] == session_id or other["status"] != "scheduled":
            continue
        other_start = other["start_dt"]
        other_end = other_start + timedelta(minutes=other["duration_min"])
        if new_dt < other_end and other_start < new_end:
            if other["student_id"] == sid:
                raise ToolError("invalid_request", f"Student '{sid}' already has a session at that time ({other['session_id']}).")
            if other.get("mentor_id") and other.get("mentor_id") == session.get("mentor_id"):
                raise ToolError("invalid_request", f"Mentor '{session['mentor_name']}' is already booked at that time.")

    old_start = session["start"]
    session["start_dt"] = new_dt
    session["start"] = new_dt.isoformat()
    store.reschedule_counts[(sid, month_key)] = store.reschedule_counts.get((sid, month_key), 0) + 1

    store.append_action_log(
        {
            "action": "reschedule_session",
            "caller_id": caller_id,
            "role": role,
            "session_id": session_id,
            "student_id": sid,
            "old_datetime": old_start,
            "new_datetime": session["start"],
        }
    )
    return {"session": _format_session(session)}


def handle_escalate_to_coach(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    sid = authorize_student_access(store, caller_id, role, args.get("student_id"))
    reason = _require_non_empty_str(args, "reason")
    summary = _require_non_empty_str(args, "summary")

    coach_id = store.students[sid]["coach_id"]
    task_id = store.next_task_id()

    store.append_action_log(
        {
            "action": "escalate_to_coach",
            "caller_id": caller_id,
            "role": role,
            "task_id": task_id,
            "student_id": sid,
            "coach_id": coach_id,
            "reason": reason,
            "summary": summary,
        }
    )
    return {
        "task": {
            "task_id": task_id,
            "student_id": sid,
            "coach_id": coach_id,
            "reason": reason,
        }
    }


def handle_log_feedback(
    store: DataStore, caller_id: str, role: str, args: dict[str, Any]
) -> dict[str, Any]:
    sid = authorize_student_access(store, caller_id, role, args.get("student_id"))
    text = _require_non_empty_str(args, "text")
    feedback_id = store.next_feedback_id()

    store.append_action_log(
        {
            "action": "log_feedback",
            "caller_id": caller_id,
            "role": role,
            "feedback_id": feedback_id,
            "student_id": sid,
            "text": text,
        }
    )
    return {
        "feedback": {
            "feedback_id": feedback_id,
            "student_id": sid,
        }
    }


TOOL_HANDLERS: dict[str, Callable[[DataStore, str, str, dict[str, Any]], dict[str, Any]]] = {
    "list_students": handle_list_students,
    "get_roadmap": handle_get_roadmap,
    "list_sessions": handle_list_sessions,
    "get_progress": handle_get_progress,
    "search_faqs": handle_search_faqs,
    "reschedule_session": handle_reschedule_session,
    "escalate_to_coach": handle_escalate_to_coach,
    "log_feedback": handle_log_feedback,
}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "list_students",
        "description": (
            "List the students this caller is authorized to access (themselves for a teen, "
            "their children for a parent, or assigned students for a coach). "
            "Call this first when you need a student_id from a student's name."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Optional case-insensitive substring filter on student name.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_roadmap",
        "description": (
            "Return the personal roadmap (goals, milestones, statuses, and due dates) for a student. "
            "Returns 'not_found' if the student does not yet have a roadmap, or 'forbidden' if the caller "
            "cannot access this student."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {"type": "string", "description": "Student ID, e.g. 'ST001'."}
            },
            "required": ["student_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_sessions",
        "description": (
            "List mentor sessions for a student, sorted earliest first. Use status='upcoming' for future "
            "non-cancelled sessions, status='past' for sessions at or before now, or omit status for all sessions. "
            "Returns 'forbidden' if the caller cannot access the student."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {"type": "string", "description": "Student ID, e.g. 'ST001'."},
                "status": {
                    "type": "string",
                    "enum": ["upcoming", "past"],
                    "description": "Optional filter: 'upcoming' or 'past'.",
                },
            },
            "required": ["student_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_progress",
        "description": (
            "Get dated progress log entries for a student, sorted earliest first. "
            "Optional 'from' and 'to' dates (YYYY-MM-DD) are inclusive. "
            "Returns 'invalid_request' if date format is invalid or from > to."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {"type": "string", "description": "Student ID, e.g. 'ST012'."},
                "from": {"type": "string", "description": "Optional inclusive start date (YYYY-MM-DD)."},
                "to": {"type": "string", "description": "Optional inclusive end date (YYYY-MM-DD)."},
            },
            "required": ["student_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_faqs",
        "description": (
            "Search Alcovia program FAQs using keywords or a natural-language question. "
            "Automatically returns the most up-to-date policy and hides internal coach-only FAQs from teens and parents."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query or question."}
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reschedule_session",
        "description": (
            "Move an upcoming scheduled session to a new ISO-8601 datetime (e.g. '2026-12-28T17:30:00+05:30'). "
            "Enforces 12-hour notice before the current session, max 3 reschedules per student per month, "
            "no sessions during winter break (Dec 30 - Jan 3), no past/cancelled/paused reschedules, and no double-booking. "
            "Returns 'needs_clarification' if only a date without a time is provided."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session ID, e.g. 'S005'."},
                "new_datetime": {
                    "type": "string",
                    "description": "New start time in ISO-8601 format with timezone, e.g. '2026-12-28T17:30:00+05:30'.",
                },
            },
            "required": ["session_id", "new_datetime"],
            "additionalProperties": False,
        },
    },
    {
        "name": "escalate_to_coach",
        "description": (
            "Create an escalation task for the student's assigned coach (e.g., mentor change, schedule clash, "
            "program pause, or sensitive concern). Logs the task to actions_log.jsonl."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {"type": "string", "description": "Student ID, e.g. 'ST009'."},
                "reason": {"type": "string", "description": "Short reason code or label, e.g. 'mentor_change'."},
                "summary": {"type": "string", "description": "Clear summary of the request or issue for the coach."},
            },
            "required": ["student_id", "reason", "summary"],
            "additionalProperties": False,
        },
    },
    {
        "name": "log_feedback",
        "description": (
            "Record feedback or a complaint about the program for a student. "
            "Appends the feedback entry to actions_log.jsonl."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {"type": "string", "description": "Student ID, e.g. 'ST010'."},
                "text": {"type": "string", "description": "Feedback or complaint text."},
            },
            "required": ["student_id", "text"],
            "additionalProperties": False,
        },
    },
]

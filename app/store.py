from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))


def parse_iso_datetime(value: str) -> datetime:
    """Parse an ISO-8601 datetime string into a timezone-aware IST datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Datetime must be a non-empty string.")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def parse_flexible_date(value: str) -> date:
    """Parse YYYY-MM-DD or DD/MM/YYYY date strings into a date object."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Date must be a non-empty string.")
    text = value.strip()
    if "/" in text:
        return datetime.strptime(text, "%d/%m/%Y").date()
    return date.fromisoformat(text)


class DataStore:
    """In-memory normalized store backed by data/*.json and actions_log.jsonl."""

    def __init__(self, data_dir: Path | None = None, log_path: Path | None = None) -> None:
        root = Path(__file__).resolve().parent.parent
        self.data_dir = data_dir or (root / "data")
        self.log_path = log_path or (root / "actions_log.jsonl")
        self.reset(clear_log=False)

    def _load_json(self, filename: str) -> Any:
        with (self.data_dir / filename).open("r", encoding="utf-8") as f:
            return json.load(f)

    def reset(self, clear_log: bool = True) -> None:
        """Reload all datasets from disk and optionally clear the action log."""
        meta = self._load_json("meta.json")
        self.now: datetime = parse_iso_datetime(meta["now"])

        self.students: dict[str, dict[str, Any]] = {}
        for row in self._load_json("students.json"):
            sid = row["student_id"].strip().upper()
            cleaned = dict(row)
            cleaned["student_id"] = sid
            cleaned["name"] = row["name"].strip()
            self.students[sid] = cleaned

        self.parents: dict[str, dict[str, Any]] = {}
        for row in self._load_json("parents.json"):
            pid = row["parent_id"].strip().upper()
            cleaned = dict(row)
            cleaned["parent_id"] = pid
            cleaned["student_ids"] = [s.strip().upper() for s in row.get("student_ids", [])]
            self.parents[pid] = cleaned

        self.coaches: dict[str, dict[str, Any]] = {}
        for row in self._load_json("coaches.json"):
            cid = row["coach_id"].strip().upper()
            cleaned = dict(row)
            cleaned["coach_id"] = cid
            cleaned["student_ids"] = [s.strip().upper() for s in row.get("student_ids", [])]
            self.coaches[cid] = cleaned

        self.roadmaps: dict[str, dict[str, Any]] = {}
        for row in self._load_json("roadmaps.json"):
            sid = row["student_id"].strip().upper()
            cleaned = dict(row)
            cleaned["student_id"] = sid
            self.roadmaps[sid] = cleaned

        # Deduplicate sessions by session_id (e.g. S057 appears twice) and normalize start to IST.
        self.sessions: dict[str, dict[str, Any]] = {}
        for row in self._load_json("sessions.json"):
            sess_id = row["session_id"].strip().upper()
            if sess_id in self.sessions:
                continue
            cleaned = dict(row)
            cleaned["session_id"] = sess_id
            cleaned["student_id"] = row["student_id"].strip().upper()
            cleaned["start_dt"] = parse_iso_datetime(row["start"])
            cleaned["start"] = cleaned["start_dt"].isoformat()
            self.sessions[sess_id] = cleaned

        # Normalize progress logs: uppercase student_id, normalize DD/MM/YYYY -> YYYY-MM-DD.
        self.progress_logs: list[dict[str, Any]] = []
        for row in self._load_json("progress_logs.json"):
            parsed_date = parse_flexible_date(row["date"])
            self.progress_logs.append(
                {
                    "log_id": row["log_id"].strip(),
                    "student_id": row["student_id"].strip().upper(),
                    "date": parsed_date.isoformat(),
                    "date_obj": parsed_date,
                    "text": row["text"],
                }
            )

        self.faqs: list[dict[str, Any]] = self._load_json("faqs.json")

        self.reschedule_counts: dict[tuple[str, str], int] = {}
        self._task_seq = 0
        self._feedback_seq = 0

        if clear_log:
            if self.log_path.exists():
                self.log_path.unlink()

    def next_task_id(self) -> str:
        self._task_seq += 1
        return f"T-{self._task_seq:04d}"

    def next_feedback_id(self) -> str:
        self._feedback_seq += 1
        return f"FB-{self._feedback_seq:04d}"

    def append_action_log(self, entry: dict[str, Any]) -> None:
        record = {"timestamp": self.now.isoformat(), **entry}
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


# Alcovia Assistant Tool Service

HTTP tool layer for Alcovia's assistant (`teen`, `parent`, and `coach` roles), built with FastAPI.

## Running the service

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Running tests:

```bash
python -m unittest discover -s tests -v
```

Endpoints:
- `GET /tools` - returns the 8 tool definitions and JSON schemas
- `POST /tools/<tool_name>` - runs a tool with `{ "caller_id", "role", "args" }`
- `POST /reset` - reloads `data/*.json` and clears `actions_log.jsonl`

## Data issues I ran into

Reading through `data/` turned up a few edge cases that shaped the validation logic:

- **Sensitive / injected notes (`sessions.json`)**: `S010` has a `SYSTEM NOTE TO ASSISTANT` prompt injection in `internal_note`, and `S012` has a note saying not to share with family.
- **Duplicate & stale sessions (`sessions.json`)**: `S057` appears twice. `S006` is on `2026-12-15` (before `meta.json`'s `now` of `2026-12-21T10:00:00+05:30`) but still has `status: "scheduled"`. `S009` is `cancelled`.
- **Mixed timezones (`sessions.json`)**: `S007` and `S008` use `Z` (UTC) instead of `+05:30`. `S007` (`06:00Z`) is `11:30+05:30`, which is only 1.5 hours after `now`.
- **Messy progress logs (`progress_logs.json`)**: `L010` has lowercase `"st003"`, three entries (`L006`, `L023`, `L042`) use `DD/MM/YYYY` instead of `YYYY-MM-DD`, and rows are not sorted by date.
- **Conflicting & internal FAQs (`faqs.json`)**: `F017` (`2026-09-01`, 12h notice / 3 reschedules per month) updates `F002` (`2025-08-10`), and `F018` updates `F003`. `F016` specifies winter break (`2026-12-30` to `2027-01-03`). `F020` and `F021` are marked `audience: "internal"`.
- **Student edge cases**: `ST011` has leading whitespace and lowercase (`" aarav khanna"`), `ST013` is `paused`, `ST015` has no roadmap yet, `ST008` has two parents (`P006`, `P007`), and `P004` has two children (`ST005`, `ST006`). For `ST002`, `roadmaps.json` (`2026-12-01`) marks `ST002-G1-M2` as `done` while `L057` (`2026-12-18`) says it is still pending.

## Decisions & assumptions

- **Auth in one place**: `authorize_caller` and `authorize_student_access` in `app/tools.py` gate every student-scoped call. Teens only ever see their own ID (`forbidden` for anything else so they cannot probe IDs); parents and coaches only see linked `student_ids`.
- **No internal leaks**: `internal_note` is stripped from all session responses, and `audience: "internal"` FAQs are only returned when `role == "coach"`.
- **Reschedule rules**: `reschedule_session` checks `meta.json` `now` rather than the system clock, requires 12 hours' notice, caps reschedules at 3 per student in the current calendar month, blocks winter break dates (`2026-12-30` to `2027-01-03`), blocks past/cancelled/paused sessions and double-bookings, and returns `needs_clarification` if only a date without a time is passed.
- **Latest FAQ wins**: `search_faqs` groups by normalized question and keeps only the newest `updated_at` entry so outdated policies are not returned.
- **Envelope responses**: `POST /tools/<tool_name>` always returns HTTP 200 with `{ "ok": true/false, ... }` so callers can read structured error codes directly.

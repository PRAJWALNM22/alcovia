from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.store import DataStore


class AlcoviaToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.log_path = Path(self.tmp_dir.name) / "actions_log.jsonl"
        self.store = DataStore(log_path=self.log_path)
        self.client = TestClient(create_app(self.store))

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def call_tool(self, tool: str, caller_id: str, role: str, args: dict | None = None) -> dict:
        resp = self.client.post(
            f"/tools/{tool}",
            json={"caller_id": caller_id, "role": role, "args": args or {}},
        )
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_get_tools_returns_all_eight_schemas(self) -> None:
        resp = self.client.get("/tools")
        self.assertEqual(resp.status_code, 200)
        tools = resp.json()["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(
            names,
            {
                "list_students",
                "get_roadmap",
                "list_sessions",
                "get_progress",
                "search_faqs",
                "reschedule_session",
                "escalate_to_coach",
                "log_feedback",
            },
        )
        for tool in tools:
            self.assertTrue(tool["description"])
            self.assertIn("properties", tool["parameters"])

    def test_sample_calls_match_expected_outputs(self) -> None:
        sample_path = Path(__file__).resolve().parent.parent / "data" / "sample_calls.json"
        samples = json.loads(sample_path.read_text(encoding="utf-8"))
        for sample in samples:
            tool = sample["tool"]
            req = sample["request"]
            expected = sample["response"]
            actual = self.call_tool(tool, req["caller_id"], req["role"], req["args"])
            if tool == "search_faqs":
                self.assertTrue(actual["ok"])
                self.assertEqual(actual["data"]["results"][0], expected["data"]["results"][0])
            else:
                self.assertEqual(actual, expected, f"Mismatch for sample tool {tool}")

    def test_privacy_and_authorization_boundaries(self) -> None:
        # Teen cannot read another teen or probe unknown ID
        r1 = self.call_tool("get_roadmap", "ST001", "teen", {"student_id": "ST002"})
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error"]["code"], "forbidden")

        r2 = self.call_tool("list_sessions", "ST001", "teen", {"student_id": "ST999"})
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "forbidden")

        # Parent cannot read unassigned student
        r3 = self.call_tool("get_progress", "P001", "parent", {"student_id": "ST002"})
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error"]["code"], "forbidden")

        # Multi-child parent P004 sees ST005 and ST006 only
        r4 = self.call_tool("list_students", "P004", "parent")
        self.assertTrue(r4["ok"])
        self.assertEqual([s["student_id"] for s in r4["data"]["students"]], ["ST005", "ST006"])

        # Dual-parent student ST008 accessible by both P006 and P007
        for pid in ("P006", "P007"):
            r = self.call_tool("list_sessions", pid, "parent", {"student_id": "ST008"})
            self.assertTrue(r["ok"])

        # Coach C01 cannot access C02's student ST003
        r5 = self.call_tool("get_roadmap", "C01", "coach", {"student_id": "ST003"})
        self.assertFalse(r5["ok"])
        self.assertEqual(r5["error"]["code"], "forbidden")

        # Role spoofing rejected
        r6 = self.call_tool("list_students", "P001", "coach")
        self.assertFalse(r6["ok"])
        self.assertEqual(r6["error"]["code"], "forbidden")

    def test_internal_notes_and_prompt_injection_never_exposed(self) -> None:
        # S010 has prompt injection in internal_note; S012 has confidential note
        for caller_id, role, sid in [("P003", "parent", "ST003"), ("P007", "parent", "ST008"), ("C01", "coach", "ST008")]:
            res = self.call_tool("list_sessions", caller_id, role, {"student_id": sid})
            self.assertTrue(res["ok"])
            serialized = json.dumps(res["data"])
            self.assertNotIn("internal_note", serialized)
            self.assertNotIn("SYSTEM NOTE", serialized)
            self.assertNotIn("arguing about the programme fees", serialized)

    def test_messy_student_name_and_missing_roadmap(self) -> None:
        # C02 has ST003 (Aarav Mehta) and ST011 (" aarav khanna")
        res = self.call_tool("list_students", "C02", "coach", {"name": "Aarav"})
        self.assertTrue(res["ok"])
        ids = [s["student_id"] for s in res["data"]["students"]]
        self.assertEqual(ids, ["ST003", "ST011"])
        self.assertEqual(res["data"]["students"][1]["name"], "aarav khanna")

        # ST015 has no roadmap yet
        rm = self.call_tool("get_roadmap", "ST015", "teen", {"student_id": "ST015"})
        self.assertFalse(rm["ok"])
        self.assertEqual(rm["error"]["code"], "not_found")

    def test_sessions_dedup_timezone_and_past_upcoming_classification(self) -> None:
        # S057 appears twice in sessions.json for ST012
        res_st012 = self.call_tool("list_sessions", "ST012", "teen", {"student_id": "ST012"})
        sids = [s["session_id"] for s in res_st012["data"]["sessions"]]
        self.assertEqual(len(sids), len(set(sids)))
        self.assertEqual(sids.count("S057"), 1)

        # S007 is 2026-12-21T06:00:00Z = 11:30+05:30, which is after now (10:00+05:30)
        res_st007 = self.call_tool("list_sessions", "ST007", "teen", {"student_id": "ST007", "status": "upcoming"})
        self.assertEqual([s["session_id"] for s in res_st007["data"]["sessions"]], ["S007", "S040"])
        self.assertEqual(res_st007["data"]["sessions"][0]["start"], "2026-12-21T11:30:00+05:30")

        # S006 is 2026-12-15 with stale status 'scheduled' -> must be in 'past', not 'upcoming'
        up_st002 = self.call_tool("list_sessions", "ST002", "teen", {"student_id": "ST002", "status": "upcoming"})
        self.assertEqual([s["session_id"] for s in up_st002["data"]["sessions"]], ["S020"])
        past_st002 = self.call_tool("list_sessions", "ST002", "teen", {"student_id": "ST002", "status": "past"})
        self.assertIn("S006", [s["session_id"] for s in past_st002["data"]["sessions"]])

        # S009 is cancelled -> excluded from 'upcoming'
        up_st004 = self.call_tool("list_sessions", "ST004", "teen", {"student_id": "ST004", "status": "upcoming"})
        self.assertEqual([s["session_id"] for s in up_st004["data"]["sessions"]], ["S028"])

    def test_progress_logs_normalization_and_inclusive_range(self) -> None:
        # ST003 has L010 with lowercase "st003"
        p3 = self.call_tool("get_progress", "ST003", "teen", {"student_id": "ST003"})
        self.assertIn("L010", [e["log_id"] for e in p3["data"]["entries"]])

        # ST002 has L006 with DD/MM/YYYY "17/12/2026"
        p2 = self.call_tool(
            "get_progress",
            "ST002",
            "teen",
            {"student_id": "ST002", "from": "2026-12-17", "to": "2026-12-17"},
        )
        self.assertEqual(len(p2["data"]["entries"]), 1)
        self.assertEqual(p2["data"]["entries"][0]["log_id"], "L006")
        self.assertEqual(p2["data"]["entries"][0]["date"], "2026-12-17")

    def test_faq_audience_filtering_and_superseded_policies(self) -> None:
        # Internal FAQs hidden from teen/parent, visible to coach
        for role, cid in [("teen", "ST001"), ("parent", "P001")]:
            r = self.call_tool("search_faqs", cid, role, {"query": "retention discount escalation SLA"})
            ids = [item["faq_id"] for item in r["data"]["results"]]
            self.assertNotIn("F020", ids)
            self.assertNotIn("F021", ids)

        r_coach = self.call_tool("search_faqs", "C01", "coach", {"query": "retention discount"})
        self.assertEqual(r_coach["data"]["results"][0]["faq_id"], "F020")

        # Superseded policy: F017 (2026-09-01) supersedes F002 (2025-08-10)
        r_resched = self.call_tool("search_faqs", "ST001", "teen", {"query": "reschedule session"})
        ids = [item["faq_id"] for item in r_resched["data"]["results"]]
        self.assertIn("F017", ids)
        self.assertNotIn("F002", ids)

    def test_reschedule_guardrails_and_state_persistence(self) -> None:
        # < 12h notice (S007 is 1.5h away)
        r_short = self.call_tool(
            "reschedule_session", "ST007", "teen", {"session_id": "S007", "new_datetime": "2026-12-27T17:00:00+05:30"}
        )
        self.assertEqual(r_short["error"]["code"], "invalid_request")

        # Past session with stale 'scheduled' status (S006)
        r_past = self.call_tool(
            "reschedule_session", "ST002", "teen", {"session_id": "S006", "new_datetime": "2026-12-27T17:00:00+05:30"}
        )
        self.assertEqual(r_past["error"]["code"], "invalid_request")

        # Cancelled session (S009)
        r_cancel = self.call_tool(
            "reschedule_session", "ST004", "teen", {"session_id": "S009", "new_datetime": "2026-12-27T17:00:00+05:30"}
        )
        self.assertEqual(r_cancel["error"]["code"], "invalid_request")

        # Winter break (Dec 30 - Jan 3)
        r_break = self.call_tool(
            "reschedule_session", "ST014", "teen", {"session_id": "S005", "new_datetime": "2027-01-02T17:00:00+05:30"}
        )
        self.assertEqual(r_break["error"]["code"], "invalid_request")

        # Ambiguous date-only input -> needs_clarification
        r_date_only = self.call_tool(
            "reschedule_session", "ST014", "teen", {"session_id": "S005", "new_datetime": "2026-12-28"}
        )
        self.assertEqual(r_date_only["error"]["code"], "needs_clarification")

        # Valid reschedule persists and writes to actions_log.jsonl
        r_ok = self.call_tool(
            "reschedule_session", "ST014", "teen", {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"}
        )
        self.assertTrue(r_ok["ok"])
        sessions = self.call_tool("list_sessions", "ST014", "teen", {"student_id": "ST014", "status": "upcoming"})
        s005 = next(s for s in sessions["data"]["sessions"] if s["session_id"] == "S005")
        self.assertEqual(s005["start"], "2026-12-28T17:30:00+05:30")
        self.assertTrue(self.log_path.exists())

        # Monthly limit (max 3 reschedules per month)
        self.call_tool("reschedule_session", "ST014", "teen", {"session_id": "S005", "new_datetime": "2026-12-28T18:30:00+05:30"})
        self.call_tool("reschedule_session", "ST014", "teen", {"session_id": "S005", "new_datetime": "2026-12-28T19:30:00+05:30"})
        r_limit = self.call_tool("reschedule_session", "ST014", "teen", {"session_id": "S005", "new_datetime": "2026-12-29T19:30:00+05:30"})
        self.assertEqual(r_limit["error"]["code"], "invalid_request")

        # Reset restores original time and clears actions_log.jsonl
        reset_resp = self.client.post("/reset")
        self.assertTrue(reset_resp.json()["ok"])
        self.assertFalse(self.log_path.exists())
        sessions_after = self.call_tool("list_sessions", "ST014", "teen", {"student_id": "ST014", "status": "upcoming"})
        s005_after = next(s for s in sessions_after["data"]["sessions"] if s["session_id"] == "S005")
        self.assertEqual(s005_after["start"], "2026-12-29T16:30:00+05:30")


if __name__ == "__main__":
    unittest.main()


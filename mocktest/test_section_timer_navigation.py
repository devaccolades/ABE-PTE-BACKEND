"""Section-timer expiry must move the candidate forward, never back to answered questions.

These tests drive the API the way the exam frontend (ExamShell.jsx) does:
- normal navigation follows get-question/ pages and the `next` links;
- a timer expiry saves the current answer, then sends GET question/?session_id=..
  with the `timer-exceeded: true` header and loads the same page-less URL again.

Before the fix, get-question/ never moved current_mocktest_section, so the first timer
expiry after a normally finished Speaking section jumped "from Speaking to Writing" and
served the first writing task again, whatever section the candidate was really in.
"""
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from mocktest.models import (
    MockTest,
    MockTestSection,
    Question,
    Section,
    SubSection,
    UserMockTestSession,
)

PAPER = [
    ("Speaking", [("read_aloud", "RA1"), ("read_aloud", "RA2")]),
    ("Writing", [
        ("summarize_written_text", "SWT1"),
        ("write_essay", "ESSAY1"),
        ("summarize_written_text", "SWT2"),
    ]),
    ("Reading", [("mc_single", "R1"), ("mc_single", "R2"), ("mc_single", "R3")]),
    ("Listening", [("l_mc_single", "L1"), ("l_mc_single", "L2")]),
]


@patch("mocktest.views.dispatch_prepared_evaluation", return_value="evaluation")
class SectionTimerNavigationTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        mock_test = MockTest.objects.create(title="Timer navigation paper")
        for order, (section_name, items) in enumerate(PAPER, 1):
            section = Section.objects.create(name=section_name)
            mts = MockTestSection.objects.create(
                mock_test=mock_test, section=section, order=order, total_duration=600,
            )
            for sub_order, (sub_name, name) in enumerate(items, 1):
                sub = SubSection.objects.create(section=section, name=sub_name, order=sub_order)
                Question.objects.create(
                    mock_test_section=mts, subsection=sub, name=name,
                    text=f"Prompt {name}", answering_time=600,
                )
        MockTest.objects.filter(pk=mock_test.pk).update(is_active=True)
        response = self.client.post(
            "/mocktest/start-test/",
            {"name": "Candidate", "mocktest_id": str(mock_test.pk)},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.session_id = response.json()["session_id"]
        self.shown = []
        self.statuses = []
        self._load(f"/mocktest/get-question/?session_id={self.session_id}")

    # --- frontend actions -------------------------------------------------------
    def _load(self, url):
        data = self.client.get(url).json()
        results = data.get("results") or []
        self.current = results[0] if results else None
        self.next_url = data.get("next")
        self.shown.append(self.current["name"] if self.current else "[completed]")
        return data

    def _save_answer(self):
        payload = {"session_id": self.session_id, "question_name": self.current["name"]}
        if self.current["subsection"] == "read_aloud":
            payload["skipped"] = "true"
        else:
            payload["answer"] = "answer text"
        response = self.client.post("/mocktest/user-response/", payload)
        self.statuses.append(response.status_code)
        return response

    def next_click(self):
        self._save_answer()
        self._load(self.next_url)

    def timer_runs_out(self):
        self._save_answer()
        url = f"/mocktest/question/?session_id={self.session_id}"
        jump = self.client.get(url, HTTP_TIMER_EXCEEDED="true").json()
        if jump.get("is_completed") is not None and "results" not in jump:
            self.shown.append("[completed]")
            self.current = None
            return jump
        return self._load(url)

    def manifest(self, status):
        session = UserMockTestSession.objects.get(session_id=self.session_id)
        return [
            row.question_snapshot["name"]
            for row in session.question_manifest.filter(status=status).order_by("order")
        ]

    def walk(self, steps):
        for step in steps:
            getattr(self, step)()

    # --- scenarios from the browser reproduction ------------------------------------
    def test_essay_timer_moves_on_to_the_next_writing_task(self, _):
        self.walk(["next_click"] * 3)                  # RA1, RA2, SWT1 -> ESSAY1
        self.timer_runs_out()                          # essay timer

        self.assertEqual(self.shown, ["RA1", "RA2", "SWT1", "ESSAY1", "SWT2"])
        self.assertEqual(self.manifest("timed_out"), [])
        self.assertNotIn(409, self.statuses)

    def test_reading_timer_moves_to_listening_not_back_to_writing(self, _):
        self.walk(["next_click"] * 6)                  # through R1 -> R2
        self.timer_runs_out()                          # reading timer on R2

        self.assertEqual(self.shown[-2:], ["R2", "L1"])
        self.assertEqual(self.manifest("timed_out"), ["R3"])
        self.assertNotIn("SWT1", self.shown[3:])

    def test_reading_timer_on_last_reading_question_moves_to_listening(self, _):
        self.walk(["next_click"] * 7)                  # through R2 -> R3
        self.timer_runs_out()                          # R3 is saved, then the timer fires

        self.assertEqual(self.shown[-2:], ["R3", "L1"])
        self.assertEqual(self.manifest("timed_out"), [])
        self.assertEqual(self.manifest("pending"), ["L1", "L2"])

    def test_listening_timer_on_final_question_completes_the_exam(self, _):
        self.walk(["next_click"] * 9)                  # through L1 -> L2
        jump = self.timer_runs_out()

        self.assertEqual(self.shown[-1], "[completed]")
        self.assertIn("is_completed", jump)
        session = UserMockTestSession.objects.get(session_id=self.session_id)
        self.assertIsNotNone(session.submission_completed_at)
        self.assertEqual(self.manifest("pending"), [])

    def test_stale_timer_flag_on_later_writing_task_does_not_go_back(self, _):
        # The essay timer ran out while its save was slow, so the frontend's flag stayed
        # set and fires on the next writing task's Next click instead.
        self.walk(["next_click"] * 4)                  # through ESSAY1 -> SWT2
        self.timer_runs_out()

        self.assertEqual(self.shown[-2:], ["SWT2", "R1"])
        self.assertEqual(self.manifest("timed_out"), [])
        self.assertNotIn(409, self.statuses)

    def test_speaking_timer_closes_only_the_rest_of_speaking(self, _):
        self.timer_runs_out()                          # timer fires on RA1

        self.assertEqual(self.shown, ["RA1", "SWT1"])
        self.assertEqual(self.manifest("timed_out"), ["RA2"])

    def test_timer_before_any_answer_is_saved_closes_the_current_section(self, _):
        url = f"/mocktest/question/?session_id={self.session_id}"
        data = self.client.get(url, HTTP_TIMER_EXCEEDED="true").json()

        self.assertEqual(data["results"][0]["name"], "SWT1")
        self.assertEqual(self.manifest("timed_out"), ["RA1", "RA2"])

        data = self.client.get(url, HTTP_TIMER_EXCEEDED="true").json()

        # A writing task's timer covers that task only, so the essay still gets its turn.
        self.assertEqual(data["results"][0]["name"], "ESSAY1")
        self.assertEqual(self.manifest("timed_out"), ["RA1", "RA2", "SWT1"])

    def test_page_less_reload_never_serves_an_answered_question(self, _):
        self.walk(["next_click"] * 5)                  # through SWT2 -> R1
        data = self._load(f"/mocktest/question/?session_id={self.session_id}")

        self.assertEqual(data["results"][0]["name"], "R1")
        self.assertEqual(self.manifest("timed_out"), [])

    def test_timer_after_completion_changes_nothing(self, _):
        self.walk(["next_click"] * 9)
        self.timer_runs_out()                          # completes the exam
        before = self.manifest("answered")

        url = f"/mocktest/question/?session_id={self.session_id}"
        jump = self.client.get(url, HTTP_TIMER_EXCEEDED="true").json()

        self.assertNotIn("results", jump)
        self.assertEqual(self.manifest("answered"), before)

    def test_section_pointer_follows_the_served_question(self, _):
        self.walk(["next_click"] * 6)
        self.timer_runs_out()

        session = UserMockTestSession.objects.get(session_id=self.session_id)
        self.assertEqual(session.current_mocktest_section.section.name, "Listening")

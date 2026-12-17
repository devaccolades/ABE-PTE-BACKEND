import csv
import math
import tempfile
from io import StringIO
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from mocktest.models import (
    MockTest,
    MockTestSection,
    Question,
    Section,
    SubSection,
    UserMockTestSession,
    UserResponse,
)


class ExportPronunciationSamplesTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.media = self.root / "media"
        self.output = self.root / "samples"
        settings_override = override_settings(MEDIA_ROOT=str(self.media))
        settings_override.enable()
        self.addCleanup(settings_override.disable)

        self.mock_test = MockTest.objects.create(title="Samples")
        section = Section.objects.create(name="Speaking")
        mock_test_section = MockTestSection.objects.create(
            mock_test=self.mock_test, section=section, order=1,
        )
        subsection = SubSection.objects.create(
            section=section, name="repeat_sentence", order=1, evaluation_type="ai",
        )
        self.questions = [
            Question.objects.create(
                mock_test_section=mock_test_section, subsection=subsection, name=f"RS{number}",
                correct_answer=f"Let’s repeat sentence {number}", speaking_score_max=1,
            )
            for number in range(10)
        ]
        self.responses = [
            self._response(student, number, log_probability=-0.1 * (student + 1) - 0.01 * number)
            for student in range(4)
            for number in range(10)
        ]

    def _response(self, student, number, *, log_probability, version="speech-evidence-v3"):
        session, _ = UserMockTestSession.objects.get_or_create(
            session_id=f"session-{student}",
            defaults={"name": f"Secret Student {student}", "mock_test": self.mock_test},
        )
        return UserResponse.objects.create(
            user_session=session, question=self.questions[number], mock_test=self.mock_test,
            answer_audio=ContentFile(f"audio {student}-{number}".encode(), name="a.webm"),
            evaluated=True, evaluation_status="completed",
            transcribed_audio_data={
                "analysis_version": version,
                "transcription": {"text": "Let's repeat"},
                "pronunciation_analysis": {"average_log_probability": log_probability},
            },
            evaluation_result={"evaluation": {"scores": {"pronunciation": {"score": 3, "max": 5}}}},
        )

    def _run(self, **options):
        out = StringIO()
        call_command(
            "export_pronunciation_samples", output=str(options.pop("output", self.output)),
            stdout=out, **options,
        )
        return out.getvalue()

    def _rows(self, path):
        with open(path, encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def test_exports_blind_samples_across_the_whole_confidence_range(self):
        self._run(count=8)

        sheet = self._rows(self.output / "for_trainers" / "scores.csv")
        key = self._rows(self.output / "answer_key_do_not_share.csv")
        confidences = [float(row["confidence"]) for row in key]
        self.assertEqual(len(sheet), 8)
        self.assertEqual([row["sample"] for row in sheet], [row["sample"] for row in key])
        self.assertEqual(
            list(sheet[0]), ["sample", "file", "sentence", "pronunciation_out_of_5", "notes"],
        )
        self.assertTrue(all(row["pronunciation_out_of_5"] == "" for row in sheet))
        self.assertGreater(max(confidences), math.exp(-0.2))
        self.assertLess(min(confidences), math.exp(-0.4))
        self.assertNotEqual(confidences, sorted(confidences))

        by_id = {str(response.pk): response for response in self.responses}
        for shown, hidden in zip(sheet, key):
            response = by_id[hidden["response_id"]]
            copied = self.output / "for_trainers" / shown["file"]
            with response.answer_audio.open("rb") as original:
                self.assertEqual(copied.read_bytes(), original.read())
            self.assertEqual(shown["sentence"], response.question.correct_answer)

    def test_trainer_folder_never_names_a_student(self):
        self._run(count=8)

        for path in (self.output / "for_trainers").iterdir():
            self.assertNotIn("secret", path.name.lower())
            self.assertNotIn(b"secret student", path.read_bytes().lower())

    def test_samples_are_spread_over_students(self):
        self._run(count=8)

        key = self._rows(self.output / "answer_key_do_not_share.csv")
        ids = [row["response_id"] for row in key]
        self.assertEqual(len(set(ids)), 8)
        sessions = UserResponse.objects.filter(pk__in=ids).values_list("user_session_id", flat=True)
        self.assertEqual(len(set(sessions)), 4)

    def test_unusable_answers_are_left_out(self):
        UserResponse.objects.all().delete()
        good = self._response(0, 0, log_probability=-0.2)
        self._response(1, 1, log_probability=-0.3, version=None)
        missing = self._response(2, 2, log_probability=-0.4)
        Path(missing.answer_audio.path).unlink()

        output = self._run(count=8)

        key = self._rows(self.output / "answer_key_do_not_share.csv")
        self.assertEqual([row["response_id"] for row in key], [str(good.pk)])
        self.assertIn("1 of 1 usable", output)

    def test_database_is_not_changed(self):
        before = list(UserResponse.objects.order_by("pk").values())
        self._run(count=8)
        self.assertEqual(list(UserResponse.objects.order_by("pk").values()), before)

    def test_refuses_an_existing_or_public_folder(self):
        self.output.mkdir()
        with self.assertRaisesMessage(CommandError, "already exists"):
            self._run()
        with self.assertRaisesMessage(CommandError, "public media folder"):
            self._run(output=self.media / "samples")

    def test_reports_when_nothing_can_be_exported(self):
        UserResponse.objects.all().delete()
        with self.assertRaisesMessage(CommandError, "No usable"):
            self._run()
        self.assertFalse(self.output.exists())

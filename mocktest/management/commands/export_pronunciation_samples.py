import csv
import math
import random
from collections import Counter
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from mocktest.models import UserResponse


SPEAKING_TASKS = (
    "read_aloud",
    "repeat_sentence",
    "describe_image",
    "retell_lecture",
    "summarise_group_discussion",
    "respond_to_a_situation",
)
INSTRUCTIONS = """Pronunciation scoring

Listen to each recording and fill in pronunciation_out_of_5 in scores.csv.
Use whole numbers only. Please do not look up the system's own marks first.

5  Very clear. All sounds and word stress are easy to understand.
4  Clear. A few minor errors that never affect understanding.
3  Mostly clear. Some errors, and an occasional word is hard to catch.
2  Often unclear. Some effort is needed to understand.
1  Mostly hard to understand.
0  Cannot be understood.

Mark pronunciation only. Ignore wrong or missing words, pauses, speed and
background noise. If a recording is too quiet or noisy to judge, leave the mark
empty and say so in notes.

The recordings open in Chrome, Edge or Firefox.
"""


class Command(BaseCommand):
    help = (
        "Copy a spread of speaking recordings, without names or system marks, for "
        "trainers to score. Does not change the database."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--output",
            required=True,
            help="New folder to create. It must not be inside the public media folder.",
        )
        parser.add_argument("--task", choices=SPEAKING_TASKS, default="repeat_sentence")
        parser.add_argument("--count", type=int, default=30)

    def handle(self, *args, **options):
        if options["count"] < 1:
            raise CommandError("--count must be at least 1.")
        output = Path(options["output"]).expanduser().resolve()
        if output.is_relative_to(Path(settings.MEDIA_ROOT).resolve()):
            raise CommandError("--output is inside the public media folder.")
        if output.exists():
            raise CommandError(f"{output} already exists. Choose a new folder.")

        usable = self._usable_responses(options["task"])
        if not usable:
            raise CommandError("No usable recordings were found for this task.")
        chosen = self._spread(usable, options["count"])
        # A fixed shuffle, so the order says nothing about the expected mark.
        random.Random(0).shuffle(chosen)
        self._write(output, options["task"], chosen)

        self.stdout.write(self.style.SUCCESS(
            f"Exported {len(chosen)} of {len(usable)} usable recordings."
        ))
        self.stdout.write(f"Send to trainers: {output / 'for_trainers'}")
        self.stdout.write(f"Keep private:     {output / 'answer_key_do_not_share.csv'}")

    def _usable_responses(self, task):
        usable = []
        responses = (
            UserResponse.objects
            .filter(question__subsection__name=task, evaluated=True)
            .select_related("question")
            .order_by("pk")
        )
        for response in responses.iterator():
            confidence = self._confidence(response)
            audio = response.answer_audio
            if confidence is None or not audio or not audio.storage.exists(audio.name):
                continue
            usable.append((confidence, response))
        return sorted(usable, key=lambda item: (item[0], item[1].pk))

    @staticmethod
    def _confidence(response):
        """Recognition confidence as scored now, also for older stored evidence."""
        data = response.transcribed_audio_data
        if not isinstance(data, dict) or not str(
            data.get("analysis_version") or ""
        ).startswith("speech-evidence-"):
            return None
        evidence = data.get("pronunciation_analysis") or {}
        log_probability = evidence.get("average_log_probability")
        if log_probability is None:
            return None
        return math.exp(min(float(log_probability), 0.0))

    @staticmethod
    def _spread(usable, count):
        """One recording from each slice of the range, over as many students as possible."""
        count = min(count, len(usable))
        used = Counter()
        chosen = []
        for index in range(count):
            band = usable[index * len(usable) // count:(index + 1) * len(usable) // count]
            pick = min(band, key=lambda item: used[item[1].user_session_id])
            used[pick[1].user_session_id] += 1
            chosen.append(pick)
        return chosen

    def _write(self, output, task, chosen):
        trainers = output / "for_trainers"
        output.mkdir(mode=0o700, parents=True)
        trainers.mkdir()
        sheet, key = [], []
        for number, (confidence, response) in enumerate(chosen, start=1):
            sample = f"{number:02d}"
            extension = Path(response.answer_audio.name).suffix.lower() or ".webm"
            file_name = f"recording-{sample}{extension}"
            with response.answer_audio.open("rb") as source:
                (trainers / file_name).write_bytes(source.read())
            sheet.append({
                "sample": sample,
                "file": file_name,
                "sentence": self._sentence(task, response.question),
                "pronunciation_out_of_5": "",
                "notes": "",
            })
            scores = (
                (response.evaluation_result or {}).get("evaluation") or {}
            ).get("scores") or {}
            key.append({
                "sample": sample,
                "response_id": response.pk,
                "confidence": round(confidence, 4),
                "system_pronunciation": (scores.get("pronunciation") or {}).get("score", ""),
            })
        self._write_csv(trainers / "scores.csv", sheet)
        self._write_csv(output / "answer_key_do_not_share.csv", key)
        (trainers / "README.txt").write_text(INSTRUCTIONS, encoding="utf-8")

    @staticmethod
    def _sentence(task, question):
        if task == "repeat_sentence":
            return question.correct_answer or question.text or ""
        return question.text or "" if task == "read_aloud" else ""

    @staticmethod
    def _write_csv(path, rows):
        # utf-8-sig lets Excel show curly quotes correctly.
        with open(path, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

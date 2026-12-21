# Evaluation Scoring Contract

## Version

`pte-score-v2`

The default AI evaluation model is `gpt-5.4-mini`, configurable with
`OPENAI_EVALUATION_MODEL`. Transcription remains independently configurable with
`OPENAI_TRANSCRIPTION_MODEL` (default `whisper-1`). Evaluation cache entries are
scoped by both model and prompt hash; changing the evaluation model cannot reuse
an old Nano result. Previously completed responses are not automatically rescored.
Deployment must update any explicit `.env` or PM2 model override and restart Django
and Celery with the new environment. Verify account access with a small provider
request and compare tutor-reviewed samples before claiming improved grading accuracy.

This contract defines how already validated rubric criterion scores are converted
into fixed question-level PTE skill scores. It does not change question rubrics,
answer keys, question maxima, or stored historical results.

## Formula

For each skill independently:

```text
criterion ratio = sum(mapped criterion scores) / sum(mapped criterion maxima)
skill award = criterion ratio * configured question skill maximum
```

A criterion mapped to multiple skills contributes independently to each skill.
For example, a full-score criterion mapped to both reading and listening awards
the configured maximum for both skills.

### Client 6452 Golden Evidence

The seven scoring defects in `Evaluation feedback 6452.docx` are permanent
regression cases in `examinor.test_score_calculator`:

| Reported task | Validated evidence | Expected award |
|---|---:|---:|
| Repeat Sentence 4 | content 2/3, fluency 4/5, pronunciation 5/5 | Listening 1.00, Speaking 1.26; total 2.26/2.90 |
| Reading FIB Dropdown | 5/5 blanks | Reading 5/5 |
| Reorder Paragraphs | 3/3 adjacent pairs | Reading 3/3 |
| Reading FIB Drag and Drop | 4/5 blanks | Reading 4/5 |
| Listening FIB | 4/4 blanks | Listening 4/4 |
| Highlight Incorrect Words | full accuracy | Reading 5.5, Listening 4; total 9.5/9.5 |
| Write from Dictation | full accuracy | Writing 7, Listening 1; total 8/8 |

The assertions cover per-skill awards, combined awarded score, combined maximum,
and scoring version. They specifically prevent the old behavior that reduced a
raw task result such as 5/5 or 4/5 to a fractional score capped at one.

## Validation

AI evaluation requires a non-empty submitted answer or transcript. The evaluator
receives the candidate response separately from examiner-only source material.
Describe Image sends the uploaded question image through the
[Responses API image input](https://developers.openai.com/api/docs/guides/images-vision).
The actual image bytes are included in its cache identity, so replacing an image
cannot reuse the previous image's result. The image is retained during provider
validation repairs.

Retell Lecture, Summarise Group Discussion, and Summarize Spoken Text require a
source transcript, model answer, or reviewed key points in `Question.correct_answer`.
Runtime evaluation and publication checks reject missing references with
`missing_ai_reference`; the evaluator must not invent the original source content.
Unreadable or missing Describe Image files also stop evaluation before the AI call.
These are configuration failures, not candidate zero-score answers or transient
provider errors. They require question correction before retrying.

Each AI result stores `input_context` hashes for the candidate answer, reference,
and attached image. Prompt version `pte-evaluation-prompt-v5` prevents reuse of
pre-change cache results. The diagnostic `/exam/test/` endpoint accepts
`reference_answer` and a base64 `question_image` data URL, and applies the same
answer/context validation as exam evaluation. No external image URL is fetched.
Grammar/spelling repairs preserve previously valid content and form scores.

Compilation must fail rather than silently repair or cap evidence when:

- a criterion score or maximum is missing or non-numeric;
- a score or maximum is infinite or NaN;
- a score is negative or exceeds its criterion maximum;
- a criterion maximum is zero or negative;
- a criterion has no valid skill mapping;
- a mapped skill has no positive question maximum;
- a positive question maximum has no mapped criterion;
- a mapping or gate policy references an unknown criterion or skill.

### Grammar and spelling corrections

A correction whose suggestion equals the quoted text (ignoring spacing and
apostrophe style) is rejected. The evaluator is asked to repair it once; if it is
still unchanged it is dropped and recorded in `feedback.annotation_issues`.
Accepted corrections are narrowed to the words that change, keeping a neighbour
only when needed to show an added or removed word or to point at one place in the
answer. Dropping or narrowing a correction never changes the grammar score;
spelling is still capped by the number of spelling corrections that remain.
Prompt v9 tells the evaluator that a semicolon joining two complete clauses is
correct.

### Result PDF score table

Writing tasks with a word limit show the answer's word count and the limit,
counted as the strict Form policy counts them. An answer forced to zero by an
integrity rule shows the rule's reason and the marks it replaced.

The session PDF lists marks earned, marks available and the score out of 90 for
each skill, and the total. The overall score is total earned / total available x
90, not the average of the skill scores. The table is left out for older sessions
whose stored score does not match that calculation.

### Speech evidence guardrails

New audio evaluations store `speech-evidence-v4` analytics. Fluency is measured
from speech rate, timestamp gaps, fillers, immediate repetitions, restarts, and
continuous word runs. Pronunciation is capped by acoustic recognition confidence;
the system does not synthesize pronunciation evidence when confidence metadata is
unavailable. Read Aloud and Repeat Sentence content is additionally capped by
deterministic word-sequence alignment with the presented text. These caps can
reduce an AI criterion score but never increase it, and each reduction is stored
in `score_guardrails` with its reason and evidence.

Repeat Sentence content also has a minimum, the one place a guardrail can raise
an AI score. Counting the reference words repeated in order, all of them earns at
least 3, half or more earns at least 2, and any three earn at least 1, so three
words in order also pass the content gate. Common words count towards the three.
Hesitations, immediate repeats and
hyphens are ignored; a changed, missing or inserted word rules out the automatic
3. It is a minimum rather than the final score because a transcript can write a
correct word differently ("4" for "four"). Raises are stored with the reason
`reference_word_count`.

Curly and straight apostrophes are the same character when answers are compared
with a key (Read Aloud, Repeat Sentence, Write from Dictation, typed blanks).

British and American spellings count as the same word in those comparisons
(`spelling_key`): -ise/-ize and -isation/-ization, -our/-or, -re/-er, doubled or
single l (travelled, enrol) and a fixed list such as programme, defence and grey.
Words whose -ise is the only spelling (advise, exercise, surprise) and "prise"
are left alone. Prompt v10 tells the writing evaluator that both are correct.

## Gate Policy

There is no global `content=0` or `form=0` rule in the compiler. A zero-score gate
is applied only when the task's reviewed policy explicitly supplies that
criterion as a gate. This prevents one task's rubric behavior from silently
changing another task.

The task registry currently defines these gates:

| Gate | Subsections |
|---|---|
| `content` | Read Aloud, Repeat Sentence, Describe Image, Retell Lecture, Summarise Group Discussion, Respond to a Situation |
| `content`, `form` | Summarize Written Text, Write Essay, Summarize Spoken Text |
| none | Answer Short Question and every rule-scored objective task |

These policies preserve the task-specific zero-score rules instead of inferring
them merely because a model happened to return a field named `content` or
`form`. They were reviewed against the current [Pearson PTE Academic Test Taker
Score Guide](https://www.pearsonpte.com/content/dam/ELL/pte/pearsonpte/resources/PTE-Academic-Test-Taker-Score-Guide.pdf)
on 2026-08-04.

### Repetitive Answer Policy

Descriptive answers pass through one deterministic repetition check after the
provider result has passed rubric validation and before skill scores are
compiled. The common detector is used for both mock-test `UserResponse` and
single-question `SingleResponse` records.

The policy applies only to Describe Image, Retell Lecture, Summarise Group
Discussion, Respond to a Situation, Summarize Written Text, Write Essay, and
Summarize Spoken Text. It does not apply to objective tasks, fixed-answer tasks,
Read Aloud, Repeat Sentence, Answer Short Question, or Write from Dictation.

The detector combines repeated three-to-eight-word phrases, repeated sentence
openings, similar sentence structures, answer coverage, repeat frequency,
answer length, and moving lexical diversity. A phrase appearing twice cannot
cause a zero. Short answers cannot receive a repetition-based zero. Moderate
evidence is stored for review without changing the score. A hard-zero decision
requires the configured minimum length plus either dominant exact repetition or
multiple strong repetition signals.

Spoken answers (Describe Image, Respond to a Situation, Retell Lecture,
Summarise Group Discussion) are not zeroed for repeated phrases alone, because
describing a chart repeats its labels ("the market share of pet food ... of pet
toys"). They are still zeroed when most of the answer is the same words or its
sentences copy one structure; repeated phrases alone are recorded as `moderate`.
Written answers keep the full rule.

Evidence is stored at `evaluation_result.integrity_checks.repetition`. When the
hard threshold is crossed, every criterion award and the weighted score become
zero, while the original validated assessment is retained under
`evaluation_result.score_overrides` with code
`repetitive_template_answer`. No provider result or rubric maximum is silently
altered.

Defaults and task profiles live in
`examinor.services.repetitive_answer`. Deployments can override `defaults`,
individual `profiles`, and `answer_types` through
`REPETITIVE_ANSWER_CONFIG`, or disable the check with
`REPETITIVE_ANSWER_DETECTION_ENABLED=false`. Threshold changes require focused
regression tests against natural and template-heavy answers.

### Known Answer Template Policy

The full trainer/developer policy, including the source-grounded semantic gate,
is documented in [docs/TEMPLATE_ANSWER_POLICY.md](docs/TEMPLATE_ANSWER_POLICY.md).
The stricter company word-count/Form gate is documented separately in
[docs/STRICT_FORM_POLICY.md](docs/STRICT_FORM_POLICY.md); its thresholds deliberately
differ from Pearson's partial-credit ranges.

The same seven descriptive task types also pass through a deterministic known-
template check. Approved template definitions are managed in **Question bank >
Answer templates**. Fixed template wording is matched while text inside
`[[placeholders]]` is excluded from matching.

Using part of a framework is not an automatic offence. A hard zero requires all
of the configured conditions for the best matching template: enough matched
words, enough separate matching passages, sufficient coverage of the complete
answer, and no more than the permitted number of unmatched, question-specific
words. This allows a candidate to use familiar structure when the answer still
contains substantial original content.

Evidence is stored at `evaluation_result.integrity_checks.known_template`. A
hard zero retains the original validated assessment in `score_overrides` with
code `known_template_dominated`. The known-template and within-answer repetition
checks have independent feature switches, and both preserve the same original
provider assessment if they trigger together.

The initial library contains the evaluator-provided Describe Image, Retell
Lecture, Summarise Group Discussion, and Respond to a Situation frameworks.
Additional approved versions can be added without changing scoring code.
Set `KNOWN_TEMPLATE_DETECTION_ENABLED=false` to disable this gate globally.
After creating the `AnswerTemplate` schema, load or refresh the reviewed library
with `python manage.py load_known_answer_templates --expected-count 4 --confirm`.
The runtime health check reports the active-template count and fails when the
gate is enabled without any active templates.

Staff can test both deterministic gates without creating a response or calling
the AI provider through `POST /mocktest/answer-integrity-test/` with JSON fields
`answer_type` and `text`. The response reports the final pass/block decision,
the blocking gate, human-readable reasons, thresholds, and detector evidence.
`GET` on the same staff-only endpoint lists the supported descriptive answer
types. This endpoint intentionally does not estimate rubric scores or run gates
that depend on provider-generated criterion scores.

## Task And Answer Contracts

`examinor.scoring.task_contracts.TASK_CONTRACTS` is the source of truth for the
effective evaluator, answer shape, and gate policy of all 22 supported
subsections.

| Answer contract | Subsections |
|---|---|
| Response audio | Read Aloud, Repeat Sentence, Describe Image, Retell Lecture, Answer Short Question, Summarise Group Discussion, Respond to a Situation |
| Blank mapping | Reading FIB Dropdown, Reading FIB Drag and Drop |
| Ordered mapping | Reorder Paragraphs |
| Single option ID | Reading MCQ Single, Listening MCQ Single, Highlight Correct Summary, Select Missing Word |
| Multiple option IDs | Reading MCQ Multiple, Listening MCQ Multiple |
| Delimited text | Listening Fill in the Blanks |
| Highlighted words | Highlight Incorrect Words |
| Free text | Summarize Written Text, Write Essay, Summarize Spoken Text, Write from Dictation |

The effective evaluator is deterministic for objective questions and Write from
Dictation. Highlight Incorrect Words is also deterministic: `Question.correct_answer`
contains the reviewed source-audio transcript, and the evaluator aligns it with
the displayed passage to derive incorrect displayed-word positions. Current
submissions contain zero-based word positions and exact words; historical
comma-delimited word selections remain compatible. A correct highlight earns
one point, a wrong highlight removes one point, and the result cannot fall below
zero.

A displayed word that is absent from the audio remains selectable and is scored
as incorrect. Audio-only words are not selectable, so report application blocks
them until a reviewer normalizes the scoring transcript to the displayed token
boundary.

HIW transcript preparation is a reviewed two-phase operation. The
`prepare_highlight_incorrect_word_keys` command generates a read-only JSON report;
only entries explicitly marked `approved` can be applied with count guards.
`reevaluate_highlight_incorrect_word_responses` similarly runs as a dry run until
explicitly confirmed and never calls an AI evaluation provider.

Stored payloads are classified without modifying them:

- `canonical`: valid current structure;
- `legacy_compatible`: safely normalizable historical structure;
- `unanswered`: an explicitly empty non-audio response that is complete and
  receives zero;
- `invalid`: insufficient or ambiguous input that cannot be evaluated safely.

For audio answers, the original response audio is canonical. A non-empty stored
transcript without its audio is recoverable legacy evidence, while a text value
alone is not a substitute for a missing recording. Structural validation also
rejects malformed identifiers, duplicate option selections, ambiguous wrappers,
and invalid mappings. Missing response audio remains invalid rather than
unanswered because a failed upload cannot be distinguished safely from a
candidate skip after submission.

Empty non-audio responses now bypass both AI and deterministic evaluators. The
Celery task creates a validated system result with every rubric criterion set to
zero, marks the response completed, and includes `answer_status=unanswered` and
`evaluation_source=system`. This avoids provider spend and prevents legitimate
skips from blocking session completion.

### Missing Response Audio

The task registry is the source of truth for whether candidate response audio is
required. Editable `SubSection.ai_input_type` values cannot weaken or change that
contract. Question APIs expose the effective contract so the frontend records
audio for every speaking task even when a database setting is stale.

Missing original response audio with no stored transcript is a permanent input
failure, not a retryable provider failure. It is stored with:

- `code=response_audio_missing`;
- `retryable=false`;
- a message requiring replacement audio.

Celery, admin bulk actions, per-response controls, and management commands do not
futilely requeue these rows. The original session response can instead be
resubmitted with `answer_audio` through the existing user-response endpoint. The
backend locks and repairs that row, clears stale scores and evaluation output,
preserves the unique session/question identity, and then queues transcription.
The response returns HTTP 200 with `recovered_submission=true`.

No score is fabricated for missing audio. The session remains incomplete and
the final PDF remains unavailable until replacement evidence is evaluated.

A finished speaking question cannot record again, so an exam client left with no
recording (for example after a microphone failure, or when the section timer ends
during preparation) submits `skipped=true` without `answer_audio`, with an
optional `skip_reason` of `no_recording`, `empty_recording` or `recording_timeout`.
The backend creates no response, resolves the session question as `skipped`
(0 marks; its maximum still counts), logs the reason, and returns HTTP 200 with
`skipped=true` and the session completion state. An existing response still
returns 409, an attached recording is submitted normally, and questions that do
not take audio are refused with `skip_not_supported`.

Comma-delimited multiple-choice IDs such as `"1609,1607"` are classified as
legacy-compatible and normalized to `[1609, 1607]`. They are not interpreted as
one option ID. The deterministic evaluator uses the normalized IDs for negative
marking.

Canonical and legacy-compatible classification remains audit-only during Phase
1. The live task path uses only the explicit `unanswered` state for its
deterministic zero-score short circuit. Question-aware validation of option
ownership, blank ownership, and expected answer counts is the next boundary.

The privacy-safe production audit command is:

```bash
python manage.py audit_answer_payloads \
  --output /home/ubuntu/abe-phase0/answer-payload-audit.csv
```

It exports model and object IDs, subsection, classification, issue codes, media
presence, and evaluation status. It never exports candidate answer content.

## Targeted Legacy Repair

The production audit on 2026-08-04 found 18 Listening MCQ Multiple responses
stored as comma-delimited IDs. All selected IDs were verified to belong to their
questions. The old parser awarded zero because it treated the whole string as a
single integer. Twelve responses have a corrected non-zero score; six remain
zero after proper negative marking.

The repair command is dry-run by default:

```bash
python manage.py repair_delimited_multiple_choice_responses \
  --model user \
  --subsection l_mc_multiple
```

The confirmed form requires the exact eligible count observed during the dry
run:

```bash
python manage.py repair_delimited_multiple_choice_responses \
  --model user \
  --subsection l_mc_multiple \
  --confirm \
  --expected-count 18
```

Before writing, it revalidates payload shape and option ownership under a
transaction. It then stores canonical option-ID lists, recomputes only those
deterministic evaluations, and recalculates only affected sessions. It never
calls an AI provider.

### JSON-Encoded Rule Answers

The production audit on 2026-08-05 found another 42 deterministic answers stored
as JSON strings rather than JSON objects or arrays:

- 15 Reading FIB Dropdown responses;
- 12 Reading FIB Drag and Drop responses;
- 9 Reorder Paragraphs responses;
- 6 Reading MCQ Multiple responses.

All 42 normalized answers passed question, blank, and option-ownership checks.
The old parser evaluated them as empty and stored zero. Correct parsing changes
37 scores; five legitimately remain zero.

The evaluator now normalizes JSON-encoded mapping payloads before deterministic
scoring. Historical rows can be inspected without writes using:

```bash
python manage.py repair_json_encoded_rule_responses --model user
```

The confirmed command is guarded by the exact dry-run count:

```bash
python manage.py repair_json_encoded_rule_responses \
  --model user \
  --confirm \
  --expected-count 42
```

The command rejects unknown blank references, options assigned to the wrong
dropdown blank, and option IDs outside the question. A confirmed repair runs in
one transaction, stores canonical answers, recomputes only deterministic
results, and recalculates only affected sessions.

## Mock-Test Publication Gate

New mock tests are drafts by default. Changing `is_active` from false to true
requires the complete mock test to pass the same centralized question-bank
contract used by the audit command. The gate checks section structure, question
ownership, prompts, required media and storage availability, deterministic
answer keys, rubric traits, global pronunciation/fluency rubrics, trait-to-skill
maps, and question skill maxima.

The Django admin reports actionable question-level errors and refuses the
activation. `MockTest.save()` enforces the same transition check so ordinary
application code cannot bypass the admin gate. Existing active tests are not
automatically disabled during rollout; they can be audited together with:

```bash
python manage.py check_mock_test_publication --active
```

One draft can be checked by UUID or exact title. Media field requirements can be
audited without accessing storage by adding `--skip-media-check`.

## Precision

Calculations use decimal arithmetic. Scores are not rounded during compilation;
rounding belongs only at a final display or export boundary.

## Rollout

The v2 compiler is pure. Both `UserResponse` and `SingleResponse` call one shared
response-scoring service controlled by `EVALUATION_SCORING_MODE`:

- `legacy`: calculate and promote only `pte-score-v1`;
- `shadow` (default): promote the legacy score while storing the v2 result,
  per-skill delta, or v2 contract error inside `evaluation_result`, except for
  task contracts that require proportional scoring as a correctness boundary;
- `v2`: fail closed on a v2 contract error and promote `pte-score-v2`.

Shadow calculation makes no provider calls. It normally leaves the live awarded
score unchanged; task-specific correctness boundaries documented below may
promote their corrected calculation. The persisted evidence identifies both
versions, the promoted version, and the reason for an exceptional promotion.
Operations can produce a historical comparison without modifying responses or
sessions:

```bash
python manage.py report_scoring_v2_deltas \
  --output /home/ubuntu/abe-phase0/scoring-v2-deltas.csv
```

The report supports model, response, session, mock-test, and subsection filters.
It contains IDs, score values, deltas, and compile errors, but no candidate answer
content. Production remains in shadow mode until the delta report and unexplained
contract errors have been reviewed.

Each mock test has a rollout mode and defaults to `shadow`. Enabling V2 for a
mock test requires that it is active and passes the complete publication
contract. Inactive tests cannot start through the public API. A newly started
full mock-test session inherits its mock test's mode and pins it for the
session's lifetime. A standalone response pins the selected mock test's mode at
submission so retries remain deterministic.

Production promotion uses the guarded, dry-run-first command:

```bash
python manage.py rollout_mock_test_scoring_v2 "Mock Test Title"
```

Confirmation requires exact question, session, and evaluated-response counts.
Any question-weight reference differences or tasks without a universal reference
must be explicitly acknowledged after rubric-owner review. The command compiles
all stored evaluation evidence under V2, rejects stored promoted-score drift,
and changes only the mock test's mode. Existing and in-progress sessions remain
pinned to their previous mode, and no historical response or session is rescored.

Every initial evaluation, retry, repair, and confirmed question-maximum
correction for a `UserResponse` uses the session pin rather than the current
process environment. Operations may therefore canary V2 on one validated mock
test without changing other new exams, partially completed exams, or historical
sessions. Existing mock tests and sessions are backfilled as `shadow` during
rollout.

### Multiple-answer correction

Reading and Listening multiple-answer questions require proportional scoring in
both `shadow` and `v2` modes. Explicitly `legacy` sessions retain the old result
for historical reproducibility. The raw score is:

```text
max(correct selections - incorrect selections, 0)
```

The awarded skill contribution is:

```text
raw points / number of correct options * question skill maximum
```

The raw fraction is retained through score compilation and rounded only for
display. Evaluation evidence stores candidate-safe counts for correct selected,
incorrect selected, missed correct, raw points, and maximum raw points. It does
not expose hidden option IDs.

Historical completed responses are unchanged unless operations explicitly run
the guarded, deterministic repair command. It is dry-run by default and never
calls an AI provider:

```bash
python manage.py rescore_multiple_answer_responses --detail-limit 100
```

Confirmation requires both the eligible and score-changing counts observed in
the dry run.

### QA session replay

A finalized session can be replayed for controlled end-to-end comparison with:

```bash
python manage.py replay_mock_test_session \
  --source-session 175 \
  --name "QA Replay 6452 - scoring verification"
```

The command is dry-run by default. It validates complete manifest coverage and
every required source audio file before writing anything. Confirmation creates
a new session under the question paper's current scoring mode, copies answer
payloads and audio into independent records, clears prior transcripts and
results, and queues the normal transcription and evaluation pipeline. The
source session is never modified. Exact response, audio, and source-result
version counts are required for confirmation, and a duplicate replay name is
rejected.

Session-level impact can be reviewed without writes:

```bash
python manage.py report_scoring_v2_session_deltas \
  --output /home/ubuntu/abe-phase0/scoring-v2-session-deltas.csv
```

Incomplete sessions and sessions with V2 compile errors are not projected as
final results. The report also detects stale session aggregates and stored
response-versus-legacy mismatches.

## Question Skill Maximum Policy

Question skill maxima are no longer inferred from the sum of subsection rubric
bands. Rubric points describe criterion evidence; question maxima describe the
task's weighted contribution to each PTE skill within a particular exam version,
and the two values are not interchangeable.

Golden examples and objective-task raw point counts are audit references, not
universal maxima. Production evidence shows legitimate weights vary with exam
composition. A Repeat Sentence reference of speaking `1.4` and listening `1.5`,
for example, must not overwrite another reviewed exam version using `1.2` and
`1.25`.

Tasks without a reference are reported as `review_required`. Differences from a
reference are warnings requiring rubric-owner review. The Django admin and repair
commands never autofill or rewrite a question maximum from these references.

The publication validator enforces only universal maximum invariants: each
mapped skill requires a positive maximum, values must be finite and non-negative,
and a positive maximum cannot award a skill with no mapped rubric trait.

The read-only production audit is:

```bash
python manage.py audit_question_skill_maxima \
  --active \
  --output /home/ubuntu/abe-phase0/active-question-skill-maxima.csv
```

The CSV distinguishes reference matches, reference differences, and tasks
requiring policy approval. It never changes questions, responses, or session
scores. It also flags values at least three times above or below the median of
three or more same-exam, same-task, same-skill peers. Peer outliers are warnings,
not automatic corrections. Reference differences must be resolved against the
versioned exam weighting policy before v2 scoring is enabled.

### Confirmed Maximum Corrections

A confirmed one-question weighting defect is corrected with
`correct_question_skill_maximum`. The command is dry-run by default and requires
the current value. Its confirmed form additionally requires a reason and exact
evaluated `UserResponse` and `SingleResponse` counts observed in the dry run.

The write runs in one database transaction. It locks the question and affected
responses, changes only one skill maximum, recompiles stored criterion evidence
without calling an AI provider, recalculates affected sessions, and appends a
before/after record to `evaluation_result.score_corrections`. A changed current
maximum or response count aborts the operation without writes.

## Copied-question answers

Essay and Respond to a Situation reject answers that reproduce the question
instead of responding to it. The shared `prompt-copy-v1` check ignores case,
punctuation and HTML formatting. An exact match of at least four words, or an
answer of at least eight words with 90% or more covered by copied four-word
prompt fragments, receives zero across all criteria and skill contributions.
Ordinary topic overlap and quotations with substantial original content are
not blocked. This is a conservative copy check, not a semantic paraphrase detector.

The check runs before AI/cache lookup and again at score validation for full
exams and single-question practice. Evidence is stored under
`integrity_checks.prompt_copy`, with override code `copied_question_answer`.
Read Aloud, Repeat Sentence and other task types are unchanged. Historical
responses are not automatically modified; this change needs no migration.

## Minimum recording length

Company policy, not Pearson's: a Summarize Group Discussion recording shorter
than 50 seconds receives zero across all criteria and skill contributions. The
length is the recording's duration measured at transcription
(`audio_metadata.duration_seconds`), so silence before or after speaking counts.
An answer with no measured length is not zeroed by this check. The check runs
before AI/cache lookup and again at score validation. Evidence is stored under
`integrity_checks.minimum_duration`, with override code
`company_minimum_duration`. `MINIMUM_DURATION_POLICY_ENABLED=false` turns it
off. Historical responses are not automatically modified; this change needs no
migration.

## Speech timing and transcription reliability

`speech-evidence-v3` measures speaking pace between the first and last timed
words, including pauses between them. Leading/trailing recording padding is
excluded; the whole-recording rate remains available as `recording_rate_wpm`.
Absent/invalid word timing produces no measured fluency band. Existing heuristic
fluency thresholds are unchanged; they are application policy, not published
Pearson numeric cutoffs. Very slow or rushed delivery can cap oral fluency.

`speech-evidence-v4` removes the no-speech probability from the pronunciation
confidence, which is now the recognition probability alone. Silence or background
noise describes the recording, not the candidate's pronunciation. The probability
is still stored as evidence and still used by the reliability hold below. Answers
already marked keep their stored v2/v3 band.

The pronunciation thresholds (0.88/0.76/0.62/0.45) are not calibrated. Between 12
October and 15 December 2026 no Repeat Sentence answer scored above 3/5 with them.
`manage.py export_pronunciation_samples --output <new folder>` copies a spread of
recordings, without names or system marks, for trainers to score before the
thresholds are changed.

Speed alone does not change pronunciation. The current pronunciation band is
explicitly an ASR-confidence proxy, not phoneme-level pronunciation assessment;
clear fast speech must not be penalized for pronunciation merely for being fast.

Candidate Whisper requests specify English without supplying answer-key hints.
Digital silence is rejected before ASR. Segments with both `avg_logprob < -1.0`
and `no_speech_prob >= 0.8` hold the response for recording review. These joint
thresholds are conservative local policy, configurable via
`TRANSCRIPTION_MINIMUM_AVG_LOGPROB` and `TRANSCRIPTION_NO_SPEECH_THRESHOLD`.
Low recognition confidence alone does not block poorly pronounced real speech.
The candidate words and segment evidence are retained unchanged under
`transcription_quality`; flagged reports are stored in the failure result's
`transcription_report` with code `unreliable_transcription`. Both full and single
response tasks stop without automatic retries or awarding an artificial zero.

These safeguards do not guarantee verbatim transcription: a confident ASR error
can still pass. Real recording/tutor comparisons remain necessary. Existing
stored transcripts/results are unchanged; verifying the new timing/reliability
path requires retranscription from the original recording.

## Independent summary source fidelity

RL, SGD, SST and SWT now receive a separate source/answer meaning review in the
common orchestrator, on fresh grades and grading-cache hits. It is independent
of repetition/template matching and does not see the grader's awarded marks.
Evidence quotes are checked against both inputs. A high-confidence entirely
off-topic or meaning-reversed summary with no supported source point zeroes the
whole answer, preserving original marks under `source_fidelity_failed`.
Grounded/partially faithful summaries retain normal rubric grading. Uncertain or
unverifiable reviews keep normal grading and are flagged for review
(`status=review`); provider failures still fail the evaluation.

The audit has its own source/answer/model-bound cache and retained input snapshot.
Prompt v7 and new attempt/result metadata improve traceability. Existing saved
responses are not rewritten. Essay disagreement, WFD and other tasks are unchanged.
See `docs/SOURCE_FIDELITY_POLICY.md` for limits, cost, rollback and a non-saving
server diagnostic for SingleResponse 289. No migration is required.

## Pearson band calibration (prompt v8)

Scoring follows Pearson's PTE Academic Test Taker Score Guide (2025) where the
evaluator was measured to be more generous (see `mocktest/evaluation_cases`):

- Templates: a confident "template-dominated, does not address the task" verdict
  zeroes the answer when quoted generic words are at least twice the specific
  ones (`template-content-v3`), as Pearson scores memorised material Content 0.
- Prompt rules: a Respond to a Situation reply stating only the goal is band 1
  and one or two fragments cannot exceed 3; an essay missing a required view or
  part cannot exceed Content 4; a Describe Image whose main figures, rankings or
  trends contradict the image cannot exceed Content 3.
- Deterministic caps (`score_guardrails`): an essay without paragraph breaks
  has Development, Structure and Coherence capped at 3; spelling is capped by
  the number of annotated spelling errors (one error 1, more than one 0).
- Off-topic summaries flagged as templates are also reviewed for source
  fidelity, so the student is told the summary is off-topic.

These lower scores for the answers concerned. Stored results are not rewritten.

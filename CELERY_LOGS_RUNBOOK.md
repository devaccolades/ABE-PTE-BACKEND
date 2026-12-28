# Celery Logs Runbook

This project runs Celery through PM2 on the server.

## Check Celery process

```bash
pm2 list
pm2 show celery
pm2 show celery-beat
```

The Celery process should include these queues:

```bash
-Q default,evaluation,transcription
```

For MVP/single-token setup, prefer concurrency 1:

```bash
--concurrency=1
```

## Watch Celery logs

```bash
pm2 logs celery --lines 100
```

For more history:

```bash
pm2 logs celery --lines 500
```

Press `Ctrl+C` to stop watching logs. This does not stop Celery.

## What good logs look like

When an evaluation is picked up:

```text
Task mocktest.tasks.evaluate_user_response[...] received
Evaluation begins...
```

When OpenAI succeeds:

```text
HTTP Request: POST https://api.openai.com/v1/responses "HTTP/1.1 200 OK"
Task mocktest.tasks.evaluate_user_response[...] succeeded
```

## Answers are waiting for the AI service

When OpenAI cannot be reached, is overloaded, refuses the key or has no credits,
the answer waits instead of failing. The log shows:

```text
HTTP Request: POST https://api.openai.com/v1/responses "HTTP/1.1 429 Too Many Requests"
Task mocktest.tasks.evaluate_user_response[...] ignored
```

`ignored` means the answer went back in the queue. It is tried again after 1, 2 and
then every 5 minutes, and is marked as soon as OpenAI answers. Its state is:

```text
status=pending
stage=waiting_for_service
```

1. Open the staff dashboard at `/admin/`. It shows how many answers are waiting and why.
   Add credits or correct the key if that is the reason.
2. Run `python manage.py check_evaluation_runtime`.
3. Run `pm2 show celery-beat`. Celery Beat sends waiting answers again. If it is
   not online, they wait forever.

One damaged answer must not wait forever. An answer is marked as failed, so that staff
can look at it, when both of these are true:

- it timed out or got a server error at least 10 times in a row while the service was
  working for others. Failures during a full outage do not count;
- in at least 3 of the gaps between those tries, the service worked for most other
  answers. For marking, only the same question type counts.

When several answers are damaged at once, most answers seem to fail. So after a day of
this, it is enough that the service worked for any other answer in 3 of the gaps. When few
students are active, this can take a few days.

## Common failure: Redis/Celery unavailable during submission

The answer remains saved. Its evaluation state is recorded as:

```text
status=pending
stage=queueing
error=Evaluation queue unavailable (...)
```

Restore Redis, the Celery worker and Celery Beat, then run the runtime health check. The
answer is sent again automatically. The API returns `201 Created` with
`evaluation.queued=false` and `evaluation.retryable=true` because the answer was
accepted even though evaluation could not be queued.

## Common failure: Redis loses its messages

Redis can lose the messages it holds, for example when it restarts without saved data.
The answers stay `pending`, or `transcribing` if the message was lost after transcription,
and no error is shown. They are sent for marking again
automatically, and the Celery log shows:

```text
Sent 3 answer(s) for marking again: their message was lost.
```

This check runs every five minutes. It sends an answer again when both are true:

- its message was sent at least 20 minutes ago (`EVALUATION_STALE_AFTER_MINUTES`) and
  was not picked up. A task is stopped after 6 minutes, so a message that a worker has
  taken has started by then;
- the evaluation and transcription queues are empty. A message that is only waiting
  behind others is still in the queue, so a long queue is left alone.

To send them sooner, use `Requeue` on the answer or `Retry` on the session in Django admin.
Both work 20 minutes after the message was sent, even while the queue is busy. If the first
message was not lost, the answer is still marked once, but a recording may be transcribed
twice.

A retry can be lost in the same way. The answer then stays `failed` while its job says
`waiting_retry`. The same check sends it again, 20 minutes after the last try ended.

An answer that already has a mark is never sent again automatically. If staff requeue such
an answer and Redis loses the message, its session stays unfinished until staff press
`Requeue` or `Retry` again. The count below does not include these answers.

To count the answers that look lost, without sending anything:

```bash
python manage.py shell -c "from mocktest.models import *; from mocktest.services.evaluation_jobs import sent_but_never_started as lost; print(lost(UserResponse).count(), lost(SingleResponse).count())"
```

## Common failure: a worker crashes while marking

The Celery log shows `WorkerLostError`. No action is needed for one crash. The answer stays
`transcribing` or `evaluating`, and is tried again when the crashed try can no longer be
running. That is 6 minutes after it started (`EVALUATION_JOB_LEASE_SECONDS`). If the whole
worker went down, the five-minute check finds the answer after 20 minutes.

An answer that stops the worker 3 times in a row is marked as failed:

```text
Marking stopped unexpectedly 3 times in a row.
```

It is not tried again until staff requeue it, even if Redis still returns an old message
for it. Look for the cause first, for example low memory or a very long recording. Then
use `Requeue` in Django admin, which allows 3 more tries.

## Check runtime health

```bash
python manage.py check_evaluation_runtime
```

Healthy output should show:

```text
Redis broker: ok
Redis result backend: ok
Worker queues: default, evaluation, transcription
Evaluation runtime looks healthy.
```

## Inspect evaluation status

All responses:

```bash
python manage.py inspect_evaluations
```

One session:

```bash
python manage.py inspect_evaluations --session-id <session_id>
```

Failed responses:

```bash
python manage.py inspect_evaluations --status failed
```

Stuck evaluating responses:

```bash
python manage.py inspect_evaluations --status evaluating --older-than-minutes 10
```

## Retry evaluations

From admin:

- Open `Mocktest > User mock test sessions`
- Use the `Retry` button on a session row
- Or select sessions and run `Retry failed/pending evaluations for selected sessions`

From command line:

```bash
python manage.py requeue_pending_evaluations --session-id <session_id>
```

## Restart Celery

Use this command when updating the worker command:

```bash
pm2 delete celery
pm2 start /home/ubuntu/venv/bin/python --name celery -- -m celery -A abe_pte worker -l info -Q default,evaluation,transcription --concurrency=1
pm2 save
```

Then verify:

```bash
python manage.py check_evaluation_runtime
```

## Automatic recovery process

Celery Beat must also be online for stale evaluation recovery:

```bash
pm2 start /home/ubuntu/venv/bin/python --name celery-beat -- -m celery -A abe_pte beat -l info
pm2 save
pm2 logs celery-beat --lines 100
```

Run only one `celery-beat` process. It schedules a check every five minutes for
responses stuck in `transcribing` or `evaluating` for at least 20 minutes and for
messages that Redis lost, and a check every minute for answers waiting to be sent again.

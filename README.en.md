# Shifty — A serverless setup that automates deciding, recording, and contacting for alarm response

[日本語](README.md) | [한국어](README.ko.md) | **English**

In operations work, every time an alarm comes in, someone searches for the response instructions by hand, calls the person in charge if needed, and records the result.
Shifty automates this flow on AWS.

- Decides whether an alarm matches a registered **response instruction**, and **records the decision** together with its basis
- For alarms with no instruction (a human must decide), **calls** the person in charge with an **AI summary** of the situation
- Links the person's answer from the phone keypad (respond / watch / no input), or the fact that they did not pick up, to the same alarm's history and shares it on Slack
- Shares the same information with other operators on **Slack**
- For alarms with an instruction (can be handled by procedure), posts the instruction and a **"Done" button** to Slack; whoever handled it reports completion with the button

The goal is that "decide, contact, record" never gets skipped, even at night with few people on shift.

I used two AIs with separate roles. I set the problem, made the design decisions, and verified everything on AWS myself.

| AI | Role |
|---|---|
| Claude | Development (writing and fixing code, tests, documentation) |
| ChatGPT | Learning and understanding (explaining how things work), review (checking the finished code as an outside reviewer; I checked each finding against the code and tests myself) |

## Demo: the on-call phone rings and the person answers with a key press (50 s)

![Call demo](docs/demo/shifty_call_demo_en.gif)

The GIF is 2.5x speed with no sound. For the spoken summary, see the [MP4 (normal speed)](docs/demo/shifty_call_demo_en.mp4). The voice guidance is in Japanese, and the caller's number is hidden.

> Screenshots were taken in a Japanese environment (AWS console and Slack messages are in Japanese); the labels on the images are in English.

## Summary at a glance (the six pillars of AWS Well-Architected)

| Pillar | What Shifty does | Evidence |
|---|---|---|
| Security | Verifies signatures before recording external requests. Secrets in Secrets Manager. IAM allows only the actions each role needs | [IAM](#evidence-2-operations-and-safety) |
| Reliability | History cannot be overwritten. Records and their duplicate-prevention markers are saved together in a transaction. Retries of the same request never call twice. Failed alarms and Slack notices that couldn't be sent are retried, then kept in a DLQ | [DLQ](#evidence-2-operations-and-safety) |
| Operational excellence | An email is sent when Lambda errors put the alarm into ALARM. Safe checks with `dry_run`. Infrastructure managed with Terraform. No deploy zip unless tests pass | [Error alert](#evidence-2-operations-and-safety) |
| Performance efficiency | Query by key, no Scan. Processing time measured per stage | [History](#evidence-1-tracing-one-alarm-end-to-end-2026-12-07) |
| Cost optimization | Serverless, pay per use. Small AI model with an output cap. Fixed cost about $0.4/month | [Cost](#cost) |
| Sustainability | No always-on servers (serverless). A small AI model with short output. Resources are deleted after the portfolio period | [Cost](#cost) |

## Architecture

![Shifty architecture](docs/architecture.png)

Source: [docs/architecture.drawio](docs/architecture.drawio) (editable in draw.io)

## Main features

| Feature | Description |
|---|---|
| Decision and history | Matches instructions by host, alarm text, and validity period, and saves the result (`RULE_MATCHED` / `NO_APPLICABLE_RULE`) together with the alarm and instructions at that moment |
| History lookup | Newest first by alarm ID (`event_id`), with pagination. Lookups save nothing |
| Similar alarm search | Extracts identifiers such as the JOB name from the alarm text to build a search key, and finds past alarms of the same kind with different IDs (GSI) |
| Phone call | Calls the person in charge when there is no instruction, or when the instruction's `requires_call` is true. If `requires_call` has an unreadable value, it errs on the safe side (calls) and warns on Slack. Reads the summary with TwiML and waits for a key press |
| Key press result | 1 = respond, 2 = watch, no input — recorded in history and shared on Slack. 9 = repeat (not recorded). A resent answer for the same call is stored once |
| Call status | No answer, busy, not connected, or hung up before pressing a key are recorded from Twilio's StatusCallback, and Slack tells operators to make contact themselves. If the answer arrives later, a correction is shared |
| Call failure | If the call cannot be placed, records it and posts to Slack, then ends with an error so the error email and DLQ fire. No automatic redial |
| AI summary | Instructed to produce 3 sentences within 150 characters for reading on the phone (the code also cuts at 300). Uses up to 3 similar past cases as reference |
| Slack sharing | Posts the decision, summary, and call result. For alarms with an instruction, also posts the instruction. Notices that couldn't be sent are resent (2 Lambda retries → DLQ and error email) |
| Completion report | Reported with Slack's "Done" button. Records who completed which decision for which alarm (pressing twice still stores one record) |

Real calls and Slack posts are switched with environment variables (`NOTIFY_MODE` / `SLACK_MODE` = `off` / `dry_run` / `live`). Day to day I check with `dry_run` (builds the script and message without sending).

## Design decisions

- **The app cannot overwrite or delete history**
  The key is `event_id` (alarm) + `attempt_id` (each processing). `ConditionExpression` rejects overwriting the same key, and IAM allows only `PutItem` and `Query` (no Update or Delete).
- **No Scan**
  Everything is read with a Query on a key or GSI, so it doesn't get slower or more expensive as data grows. The tests fail if Scan is called.
- **One call per request, even on retry (idempotency)**
  Async retries arrive with the same request ID (`aws_request_id`), so a "started" marker is saved before processing and a "done" marker after, both write-once. If done, it exits without doing anything. If only "started" remains (the previous run stopped midway), it can't know whether a call went out, so it doesn't redo it automatically; it goes to the DLQ for a human to decide. The same alarm sent again as a different request is treated as separate processing.
- **Partial failures don't stop contact**
  AI is cut off at 8 seconds; on failure, the call uses a fixed message. If Slack fails, the call and history continue. The result records `summary_source` (`ai` / `fallback`).
- **Reporters never type an ID**
  The Slack button carries the alarm ID and decision ID. The person pressing it doesn't need to say which alarm it is, and reports don't get mixed up even when the same alarm happens many times.
- **Separate duplicate checks from sort order, and save the marker and the record together**
  Completion reports and phone answers are stored once even if they arrive twice. At first I prevented duplicates by fixing the record key itself, but then lookups were no longer in time order. So the "only once" marker now lives under a separate key, and record keys start with a timestamp (the same idea as the idempotency "started/done" markers).
  But if the marker and the record are saved separately, a failure in between leaves only the marker; pressing again then answers "already recorded" while the record is gone. So the marker and the record are written in one DynamoDB transaction (`TransactWriteItems`): both are saved, or neither is.
- **Never drop a notice that couldn't reach Slack**
  If sending to Slack fails, the function invokes itself asynchronously to resend. Async invocations are retried up to 2 times by Lambda; if they still fail, the event stays in the DLQ and an error email is sent. The mechanism built to avoid losing alarms is reused for notices.
- **End in the correct state even when events arrive out of order**
  Twilio's "call ended" notice can arrive before the key press has been processed (a cold start can take over 10 seconds). In that case "hung up before input" is shared, but when the answer arrives later it is shared as a correction, and the record notes which record it corrects. "Not in the DB yet" is never taken to mean "didn't answer". Whether an answer exists is checked by reading the "only once" marker directly rather than the whole history (so nothing is missed no matter how many pages the history has).
- **Split failures into "definitely not placed" and "unknown"**
  If Twilio rejected the call or settings are missing, it's `NOT_PLACED`; network errors or timeouts are `UNKNOWN` (the call may have gone out). Neither is redialed automatically; a human decides.
- **Separate values used for decisions from text people read**
  Previously the call decision depended on whether the instruction text contained "contact", so "no contact needed" still triggered a call. Instructions now have `requires_call` (true / false), and the text is only a human-readable description. An unreadable value such as `"tru"` is not taken as "don't call"; it errs on the safe side (calls) and leaves a warning in Slack and the history. Old instructions without the field call when "contact" appears and is not immediately followed by a negation ("連絡不要", "連絡しない", etc.); a "不要" (unnecessary) somewhere else in the sentence doesn't count.
- **Don't trust external requests**
  The function URL only receives key press and button results. Twilio requests are checked by signature (HMAC-SHA1), Slack by signature (HMAC-SHA256) plus a timestamp within 5 minutes, using `compare_digest`, before anything is recorded. Requests are also rejected when the signing key can't be read.
- **Don't store reporter names**
  Only the Slack user ID is saved; display is left to Slack mentions (usernames can contain part of an email address). Whether the alarm text itself contains personal data needs a separate check.
- **Limit what is sent to the AI**
  Only the needed fields are wrapped in tags and passed as "data", and instructions inside the alarm text are not followed (prompt injection countermeasure). Bedrock uses the `jp.` inference profile to keep AI processing in Japan (though the summary is also sent to Twilio and Slack, so the whole data flow is not domestic).

## Operational safeguards

| Safeguard | Setting | Purpose |
|---|---|---|
| Error alert | CloudWatch alarm (Lambda `Errors` sum, 5 min, ≥1) → SNS email. The email is sent when the state changes to ALARM (further errors while it stays in ALARM don't send another) | Notice when the monitoring system itself breaks. Individual failures are reported via Slack and the history |
| DLQ | Async invocations that still fail after 2 retries are kept in SQS for 14 days | Don't lose alarms; reprocess after fixing the cause |
| Slack resend | Notices that couldn't be sent are resent through an async invocation of this function (IAM allows invoking only this function) | A temporary Slack outage doesn't lose a notice. If it persists, DLQ and email |
| PITR | Enabled on both tables (restore to any point within 35 days) | Last line of defense against human error or accidents |
| Secrets | Twilio credentials, Slack webhook URL, and signing secret in Secrets Manager. Environment variables hold only the secret name | Secrets aren't visible on the settings screen. Logs show key names only |

I broke each one on purpose to confirm it works (error email received, message arrived in the DLQ).

## Terraform

21 AWS resources (the Lambda function and its URL, two DynamoDB tables, the IAM role and permissions, and the operational resources) were brought under code with `terraform import` ([terraform/](terraform/)).

- Existing console-created resources were registered with `import` blocks, not recreated.
- For stage 2 (Lambda, tables, IAM), the configuration draft was generated with `plan -generate-config-out`, then cleaned up by removing read-only and empty values ([generator script](scripts/tf_generate_config.sh), [official guide](https://developer.hashicorp.com/terraform/language/import/generating-configuration)).
- I confirmed `plan` showed 0 additions and 0 deletions before `apply`, and finally that `plan` returned **No changes** (stage 1 on 2026-12-06, stage 2 on 2026-12-07).
- Permission targets are written as resource references such as `aws_dynamodb_table.history.arn`, so a typo in a name cannot slip in.
- The tables, Lambda, SNS, the alarm, SQS, and the secret have `prevent_destroy`.
- Values that must not be public (account ID, function URL, phone numbers) are variables passed at run time; the phone numbers are `sensitive`. Secret values themselves are not handled by Terraform.
- During planning I found Terraform trying to reset a setting I hadn't written in code (SQS max message size) to an old default, and aligned the code with the real environment.
- Files follow the [official Terraform style guide](https://developer.hashicorp.com/terraform/language/style#file-names) (`terraform.tf`, `providers.tf`, `backend.tf`, `main.tf`, `variables.tf`, `outputs.tf`; larger parts split into `dynamodb.tf`, `iam.tf`, `operations.tf`). Inputs and outputs are described in [terraform/README.md](terraform/README.md) (Japanese).

Not yet managed in code: the Lambda code (the zip is uploaded in the console; Terraform manages only the settings), the layer, and the log group. 

State is stored in S3, and concurrent runs are blocked with the S3 lock file (`use_lockfile`) (2026-12-07). The bucket has versioning, public access block, and encryption enabled; its name contains the account ID, so it is not in code and is passed at `init`. DynamoDB-based locking is officially deprecated, so it is not used ([S3 backend](https://developer.hashicorp.com/terraform/language/backend/s3)).

## Tests

```bash
python -m unittest discover -s tests -v
```

Runs **92 tests** without connecting to AWS, using fake DynamoDB, Twilio, Slack, and AI (under 1 second). The fake table enforces the same write conditions and transactions (all or nothing) as the real one and fails if Scan is called. It can also simulate a temporary write failure and paginated results.
When fixing a bug, I first write a failing test that reproduces it, then fix it.
GitHub Actions runs the same tests on every push ([.github/workflows/tests.yml](.github/workflows/tests.yml)).

Fake tests alone can't catch differences from the real SDK, so for the DynamoDB transaction I also checked, with the same boto3 version as the layer, the exact request just before sending and how the real error is read, and finally verified it on AWS.

## Deploy

| What | How |
|---|---|
| Function code | `python scripts/build_zip.py <label>` → upload `build/shifty-function-<label>.zip` in the console. No zip is built if any test fails |
| Libraries (layer) | Install the versions in [requirements.txt](requirements.txt) with `pip install -r requirements.txt -t python/ --platform manylinux2014_x86_64 --python-version 3.15 --only-binary=:all:`, zip the `python/` folder, and register it as a layer (runtime Python 3.15 / x86_64) |
| Infrastructure (Lambda settings, tables, permissions, operational resources) | [terraform/](terraform/) (see "Terraform" below) |
| Permissions (IAM) | DynamoDB: only `PutItem` and `Query` on the history table, only `Query` on the instruction table (Puts inside a transaction use the `PutItem` permission). For Slack resends, only `lambda:InvokeFunction` on this function itself was added |

## Verified on AWS

- Decision: match / no match; processing the same alarm twice gives two history records
- History lookup and similar alarm search: pagination, Japanese text, alarms with no identifier, rejecting a typo in `action`
- Phone: real incoming call, recording keys 1/2 and no input, 9 to repeat, 403 for unsigned requests
- AI summary, Slack post, error email, message arriving in the DLQ
- Idempotency: sent an alarm that fails midway asynchronously; logs showed the same request ID arriving 3 times, with the 2nd and 3rd stopping at "the previous run stopped midway" and landing in the DLQ
- Done button: button shown on Slack for an alarm with an instruction → pressing it records completion and replies in the channel; a second press says "already recorded"
- Fixes after external review (2026-12-07): the assignee's answer is shared on Slack (with only one button), call failures notify operators and end with an error, history is in the order things happened, voicemail results in "no input"
- Fixes after the second review (2026-12-07): breaking the Slack destination queues the notice and the retry delivers it once fixed; a real call's answer and completion report are each recorded once via transactions

### Evidence 1: Tracing one alarm end to end (2026-12-07)

With the same alarm ID `evidence-call-001`, I confirmed the chain: decision → real call → assignee's key press → record → Slack. Phone numbers, account ID, call ID, URLs, etc. are blacked out.

**① Lambda decides and requests a call**

![Lambda result](docs/evidence/en/02_lambda_call_requested.png)

The alarm had no registered instruction (`NO_APPLICABLE_RULE`), so it requested a call to the assignee (`CALL_REQUESTED`) with an AI summary (`summary_source: ai`), and also posted to Slack (`SLACK_SENT`).

**② A real call arrives on the assignee's phone**

![Incoming call and in-call screen](docs/evidence/en/01_phone_incoming.png)

Left: incoming call from Twilio (a US number). Right: in-call screen. The call reads out the AI summary and waits for a key press.

**③ Twilio call log**

![Twilio call log](docs/evidence/en/03_twilio_call_completed.png)

The call placed through the API ran to completion (`Completed`).

**④ The assignee's key press is saved in the same alarm's history**

![DynamoDB history](docs/evidence/en/04_dynamodb_assignee_respond.png)

Query result by alarm ID. Row 1 is the decision, row 2 the call request, row 3 the assignee's "1 (respond)". Rows 2 and 3 are linked by the same call ID (blacked out).

**⑤ Alarms with an instruction get a "Done" button on Slack**

![Done button](docs/evidence/en/05_slack_done_button.png)

The top two are shares for alarms that triggered calls; the bottom one has an instruction. The instruction (here, "watch") is shown together with the "Done" button.

**⑥ Pressing the button reports it; pressing twice still gives one record**

![Report and double click](docs/evidence/en/06_slack_done_and_duplicate.png)

The channel gets a report that mentions who pressed it. Pressing the same button again replies "already recorded" and adds no record.

**⑦ One completion record per decision**

![Completion records](docs/evidence/en/07_dynamodb_operator_done.png)

The same alarm processed 3 times, with each button pressed. Each `shifty` (decision) has one `operator` (completion), and `related_attempt_id` shows which decision it completes.

### Evidence 2: Operations and safety

**Error alert: an email arrives when Lambda errors put the alarm into ALARM**

![Error alert email](docs/evidence/en/08_sns_error_mail.png)

I made it fail on purpose and confirmed the CloudWatch alarm (Lambda `Errors` ≥1 in 5 minutes) went to ALARM and SNS sent an email.

**DLQ: alarms that still fail after retries are kept**

![DLQ message](docs/evidence/en/09_sqs_dlq_message.png)

After 3 failed async attempts in total, the event landed in SQS as `RetriesExhausted`. No alarm is lost, and it can be reprocessed after fixing the cause.

**Least privilege: only PutItem and Query on the history table**

![IAM policy](docs/evidence/en/11_iam_least_privilege.png)

The Lambda's permissions. The instruction table is read-only (Query); the history table allows only adding (PutItem) and reading (Query) — no update or delete.

**Trial and error: Twilio error 11100**

![Twilio error](docs/evidence/en/10_twilio_error_11100.png)

The cause of the error message played after pressing a key: the URL in the environment variable had one trailing space, so Twilio treated it as invalid (see "Trial and error" below).

### Evidence 3: When a call fails (2026-12-07)

I deliberately changed the caller phone number to an invalid value so that the call could not be placed.

**① Record the type of failure and end the function with an error**

![Call failure](docs/evidence/en/12_call_failed_console.png)

Twilio rejected the call, so it was classified as "not placed" (`NOT_PLACED`). A network error with no response would be "unknown whether placed" (`UNKNOWN`). Both are recorded in history and Slack before ending with `CallFailed`, so failures never disappear silently.

**② Tell operators on Slack**

![Slack failure notice](docs/evidence/en/13_slack_call_failed.png)

The call didn't reach the assignee, so operators are told to contact them directly. This case can also be reported with the "Done" button.

**③ The error email arrives**

![Error email for call failure](docs/evidence/en/14_sns_mail_call_failed.png)

Because the function ended with an error, the CloudWatch alarm went to ALARM at the same time (17:30) and an email arrived. A console test is a synchronous invocation, so it does not go to the DLQ; real asynchronous invocations are kept in the DLQ as well.

**④ History is in the order things happened**

![Time-ordered history](docs/evidence/en/15_dynamodb_time_order.png)

Every record's processing ID (`attempt_id`) is built from the processing time, so records line up as decision → call → assignee's answer → completion report. Previously the completion report's ID was "decision ID + `#done`", which placed it right under the decision and broke the order. The duplicate-prevention marker is now stored in a separate row.

### Evidence 4: Notices are resent when Slack fails, and each record is saved once (2026-12-07, after the second review)

**① A notice that couldn't reach Slack is queued for resend**

![Slack resend queued](docs/evidence/en/16_slack_queued_console.png)

I ran it with the Slack destination deliberately set to a wrong URL. Sending failed with 404, but the notice was not dropped; it became `SLACK_QUEUED`.

**② The retry delivers the notice**

![Notice delivered by retry](docs/evidence/en/17_slack_resent_message.png)

After restoring the destination, the notice that failed at 19:22 arrived at 19:23 through Lambda's retry (its button works too).

**③ The failure is also visible through the error email**

![Email sent when the resend failed](docs/evidence/en/18_sns_mail_slack_down.png)

When the first resend failed, the CloudWatch alarm went to ALARM and an email arrived. If all retries fail, the event stays in the DLQ.

**④ A real call: the answer is shared, and completion is recorded once**

![Assignee answer and completion report](docs/evidence/en/19_slack_answer_done_once.png)

When the assignee pressed 1, the answer was shared with a button. Pressing "Done" twice gives "already recorded" the second time (the marker and the record are saved in one transaction).

**⑤ Four records in the order they happened**

![Four records in time order](docs/evidence/en/20_dynamodb_review2_order.png)

Decision → call → assignee's answer → completion report. The call-ended notice (completed) also arrived, but because the answer marker was checked directly, no false "hung up before input" record was created.

## Trial and error

- **Twilio error message after pressing a key**: From Twilio's error log (11100 Invalid URL) I tracked it down to a single trailing space in the URL environment variable. I wrote a failing test first, then prevented it with `.strip()`.
- **The AI summary error changed 6 times before it worked**: missing library → timeout → missing permission → 404 → terms not accepted → account-level 403. Each time I narrowed down the cause from the message, and finally switched only after confirming another model could be called.
- **Old code running after deployment**: Several editor tabs open in the browser were overwriting each other. Since then, I deploy the tested files as a single zip.
- **403 on the Slack button**: Because logs print key names only (never values), `keys=[..., 'Signing Secret', ...]` showed within a minute that I had used Slack's display label as the key name. It also confirmed the design of rejecting requests when the key can't be read works as intended.
- **Two Slack apps with the same name**: Neither had a webhook; messages were coming from a different app. Instead of tracing it, I rebuilt both the webhook and button handling in one app, so the "sending app" and the "button app" are the same.
- **History not found**: The DynamoDB console defaults to Scan and showed only the first 50 items. I queried by alarm ID instead (the same reason Scan is banned in the code).
- **Reproduced gaps from an external review with tests before fixing**: I had ChatGPT review the code and confirmed 5 of its 6 points were real (calling even when "no contact needed", phone answers not appearing on Slack, duplicate answers, unanswered calls not recorded, call failures not notified to anyone). I reproduced each with a failing test first. The sort-order test passed by accident at first (no call record in between), so I rebuilt the exact order from the review to reproduce it.
- **A display problem found by using it on AWS**: For alarms that triggered a call, both "called the assignee" and "assignee's answer" had a "Done" button, and pressing the second said "already recorded". It worked correctly but confused readers, so the button now appears only on the assignee's answer.
- **"No input" in the unanswered-call test**: Declining the call sent it to voicemail, which Twilio reports as completed (18 seconds). I confirmed on the real environment that a person and voicemail can't be told apart, and documented it as a limitation.
- **Second external review: the duplicate-prevention fix itself had a hole**: My first fix saved "marker → record" separately, so a failure in between left only the marker; pressing again answered "already recorded" while the record was lost. The cause was that my tests only asked "what if the same request comes again after success?", never "what if only the first save succeeds and the next step fails?". I made the fake DynamoDB able to inject a temporary write failure and pagination, reproduced all 6 points with failing tests (12 tests), then fixed them. Since a fake alone can't reveal differences from the real thing, I also checked the transaction with the same boto3 version as the layer: the request just before sending and how the real error is read.
- **Third external review: documented as limitations instead of fixing**: The remaining points were the gap between saving and sending to Slack, stale resent notices, and the answer and call end being processed at the same time. All can really happen, but fixing them means redesigning how notices are sent (an outbox) and how per-call state is stored. Rather than a half-done fix before the deadline, I chose to write down honestly when they occur and what the next design is, under known limitations. I also corrected an overstated claim that "the final record and display are correct".
- **Terraform drift**: I left out an SQS setting, so Terraform tried to reset it to the default. I now check `plan` numbers against the real environment's values.
- **The generated Terraform draft still had values that must not be public**: the generator script replaced the account ID, function URL, and phone numbers, but when I read the draft myself, the function URL ID (`url_id`) and the end of the secret ARN were still there. Instead of trusting the automatic replacement, the final code uses variables and resource references. Also, marking the phone numbers `sensitive` alone produced 1 change in `plan`, so I confirmed `The value is unchanged` before running `apply`.

## Known limitations and next steps

| Item | Current | Next |
|---|---|---|
| Idempotency markers | Started/done markers are never deleted | Auto-delete after a period with TTL |
| Cold start | 10–17 s after a long idle (about 1 s when warm). Measured the library import as the main cause | Test more memory, or call boto3 directly and drop the layer |
| Slack button response | Slack expects a response within 3 s. About 1 s when warm, but cold starts can exceed it (the record is still saved) | Shorten cold starts, or acknowledge first and process asynchronously |
| Report types | "Done" only | Options such as "can't handle" or "hand over", plus notes |
| Alarm input | Test events (synchronous) | Receive asynchronously from SNS / EventBridge (DLQ already in place) |
| Assignee | One phone number | Choose from an on-call schedule table |
| AI model | Haiku 4.5 due to an account-level restriction | Move to a newer model once lifted |
| Terraform | Main resources and state (S3) are managed. The Lambda code is still uploaded in the console, and runs are manual from CloudShell | Deploy the code with Terraform too; run plan automatically from GitHub Actions via OIDC |
| After a call failure | Failures are notified by email and DLQ, but contacting the assignee is manual | Automatically call a backup assignee (with the on-call schedule) |
| "Only once" markers | Like idempotency markers, never deleted | Auto-delete with TTL |
| Slack resend | "At least once" delivery. Rarely, the same notice can arrive twice (e.g., the send actually succeeded but timed out) | Put an "only once" marker on sent notices too |
| Order of answer and call end | If "call ended" arrives first, "hung up before input" is shown and then corrected. Rarely, though, (1) an old queued "hung up before input" notice can arrive after the correction, or (2) if the answer and the call end are processed almost at the same time, no correction is posted and two conflicting records remain | Keep one state item per call and decide the order with conditional writes. Check the current state before a resend and drop stale notices |
| Gap between saving and notifying | Saving the record and sending to Slack are separate steps. If Lambda stops right after saving, or both the Slack send and the resend request fail, the record is kept but no Slack notice goes out (an error is logged, but the error alarm does not fire) | Save a "pending notice" in the same transaction as the record and have a separate process (e.g., DynamoDB Streams) send it (outbox pattern) |
| Error alert email | Sent only when the state changes to ALARM. Further errors while it stays in ALARM don't send email (individual failures are reported via Slack and the history) | Send important failures one by one directly to SNS |
| `requires_call` on old instructions | Existing instructions on AWS don't have the field yet, so the text-based guess (fallback) is used | Set true / false on every instruction and reject instructions without it |
| Voicemail | If the assignee declines or is away and voicemail answers, Twilio reports "completed" and it's recorded as "no input" (can't tell a person from voicemail; the decision goes to operators, so contact isn't missed) | Distinguish with Twilio answering machine detection (AMD) |
| Who can report | Slack signatures are checked, but not the presser's permissions | Configure allowed users and channels |
| AI reference data | Uses past "decisions", but not how people actually responded (watch / respond / done) | Also pass past assignee answers to the AI |

## Cost

Mostly free tier or pay per use. The fixed cost is about $0.4/month for Secrets Manager. The AI summary is capped with `max_tokens`, and calls and Slack are normally checked with `dry_run`. Resources will be torn down after the portfolio period.

## Files

```
shifty/
├── src/         Function code (the 4 files are zipped and uploaded to Lambda)
├── tests/       Automated tests (no AWS access)
├── terraform/   Infrastructure code (see terraform/README.md)
├── scripts/     Builds the deploy zip only after the tests pass
├── docs/        Architecture diagram, screenshots, demo video
└── legacy/      Early experiments (separate from the current code)
```

To read the code, start from `lambda_handler` (the entry point) at the end of `src/lambda_function.py`; it shows how requests are routed.

| File | Role |
|---|---|
| `src/lambda_function.py` | Entry point. Decision and saving, idempotency, history lookup, similar search, call requests, handling phone and Slack button results |
| `src/phone.py` | Phone (Twilio), TwiML, signature verification, reading Secrets Manager |
| `src/ai_summary.py` | Summary with Bedrock (timeout and fallback to a fixed message) |
| `src/slack.py` | Slack posting (`dry_run` / `live`), "Done" button, signature check |
| `tests/test_lambda_function.py` | 92 automated tests |
| `tests/events/` | Test events for the Lambda console |
| `scripts/build_zip.py` | Runs the tests and builds the deploy zip only if they pass |
| `requirements.txt` | Libraries and versions in the layer |
| `.github/workflows/tests.yml` | Runs the automated tests on every push (CI) |
| `terraform/` | Terraform code for the Lambda function, tables, permissions, and operational resources (21 resources). Files are split as in the official style guide ([terraform/README.md](terraform/README.md)) |
| `docs/` | Architecture diagram (draw.io and PNG), screenshots in `evidence/` (masked; `ko/` and `en/` have translated labels), call demo video in `demo/` |
| `legacy/` | Early local experiments (separate from the current Lambda) |

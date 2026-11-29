# Email Ticketing Automation System

An email-based help desk for internal requests across IT, HR and Finance. Employees send a normal email to the help desk address. The system reads it from Gmail, creates a ticket with a permanent number, classifies the request with Claude (with a deterministic keyword fallback), routes it to the right department queue, and replies in the same email thread. Requests the classifier is not confident about go to a Needs-triage queue for a person to review. Agents, leads and admins work the tickets in a web dashboard scoped to their department.

![How the ticketing system works: an employee emails the help desk, the AI classifies it, the ticket is routed, an auto-reply goes out, an agent works it from the dashboard, and the employee gets status-update emails until it is closed](docs/how-it-works.svg)

Live demo: https://ticketing-system-rva7.onrender.com
Note: the demo runs on a free tier. The first load after an idle period can take about 50 seconds.

Demo video: TODO

---

## Features

- **Email intake**: polls a dedicated Gmail inbox, deduplicates by RFC 5322 `Message-ID`, ignores bulk, auto-submitted and mailer-daemon mail, and parses plain text or HTML bodies with quoted history removed.
- **AI classification**: Claude returns a department, priority, confidence and reasoning through a tool call (forced on Haiku). A keyword cross-check adjusts the confidence.
- **Confidence threshold and triage**: low-confidence results go to a Needs-triage queue with the suggestion attached. Leads and admins route them.
- **Keyword fallback**: when no API key is set, the API is down or the model output is invalid, a deterministic keyword classifier produces the same kind of result through the same threshold.
- **Routing, SLA and escalation**: tickets go to the least-loaded active agent in the department, with the lead as fallback. Each priority has first-response and resolution deadlines. Stale or overdue high-priority tickets escalate to the lead and then to the admins. Urgent tickets alert the department lead at creation, or all admins when they land in triage.
- **Threaded email**: an auto-reply with the ticket number is sent on creation, and status-update and agent-reply emails stay in the requester's thread. Replies from the requester are appended to the same ticket.
- **Per-department dashboards**: counts by status and priority, overdue and escalated active tickets, average first-response and resolution hours, and AI routing accuracy (the share of AI-routed tickets still in the department the classifier picked). A 7-day created vs resolved bar chart sits beside a table with the same numbers. Admins can switch between departments.
- **Roles and scoping**: three roles (agent, lead, admin). Every ticket query is filtered by role and department, and out-of-scope tickets return 404.
- **Admin ingest**: admins can upload an `.eml` file or paste an email to run the same intake pipeline without Gmail. This is useful for demos and for debugging.

---

## Architecture

```mermaid
flowchart LR
    Gmail["Gmail inbox<br/>(dedicated help desk account)"]
    Cron["cron-job.org"]
    Poll["Poller<br/>APScheduler or POST /internal/tick"]
    Intake["Intake<br/>dedupe, threading, parse"]
    Classifier["Classifier<br/>Claude + keyword cross-check"]
    Policy["Policy<br/>0.70 threshold, priority floor"]
    Routing["Routing and SLA<br/>least-loaded agent, deadlines"]
    DB[("Database<br/>Neon Postgres / SQLite")]
    Outbox["Outbox<br/>email_log queued rows"]
    Escalation["Escalation scheduler<br/>rules E1 to E5"]
    Dashboard["Web dashboard<br/>FastAPI, Jinja2, HTMX"]

    Gmail -->|"messages.list and get (raw)"| Poll
    Cron -->|"every 5 min, X-Tick-Token"| Poll
    Poll --> Intake
    Intake --> Classifier
    Classifier --> Policy
    Policy --> Routing
    Routing --> DB
    Intake --> DB
    DB --> Outbox
    Outbox -->|"messages.send, same thread"| Gmail
    Escalation --> DB
    Escalation --> Outbox
    DB --> Dashboard
```

The poller and the escalation job run on the same idempotent functions. The in-process APScheduler runs them on a timer, and cron-job.org calls `POST /internal/tick` every five minutes. The external call keeps the free instance awake and re-runs any job the in-process scheduler missed. Per-job locks prevent overlapping runs.

### Stack

| Concern | Choice | Reason |
|---|---|---|
| Web framework | FastAPI, Jinja2, HTMX, Pico.css | Server-rendered with no JavaScript build step, typed, and quick to test. |
| ORM and migrations | SQLAlchemy 2.0, Alembic (batch mode) | One model layer for SQLite in development and Postgres in production. |
| Database | SQLite (dev), Neon Postgres (prod) | SQLite needs no install. Neon's free tier does not expire, unlike Render's free Postgres. |
| Background jobs | APScheduler 3.x in-process, plus `POST /internal/tick` | No Redis or worker to host. Idempotent jobs can be re-run by the external cron. |
| Email | Gmail API over HTTPS, one OAuth refresh token | One integration for reading and sending, native thread IDs, and no reliance on SMTP or IMAP ports that free hosts block. |
| Hosting | Render free web service (`render.yaml`) | Deploys from a git push without a card. Cold starts are covered by the cron ping. |
| LLM | Claude Haiku via the `anthropic` SDK, forced tool call | Fast and inexpensive, with schema-constrained output. The keyword classifier keeps intake working when the API is unavailable. |
| Auth | Signed-cookie sessions, argon2 password hashes, CSRF tokens | Adequate for an internal tool with no API clients. |
| Tests | pytest and FastAPI `TestClient`, in-memory SQLite, fakes for mail and classifier | Runs with no network access. |

---

## How the classifier works

The classifier is in `app/classifier/`. Its output decides which queue a ticket lands in, so the design favors an honest "unclear" over a wrong confident answer.

### Prompt design

The system prompt (`app/classifier/prompt.py`) makes these choices:

- **Department by required action.** The model chooses the department that must act, not the one whose topic is mentioned. The prompt includes examples such as a reimbursement for a laptop charger (FIN) and account creation for a new hire (IT).
- **Priority by business impact, not tone.** Words like "URGENT" do not raise priority. A stated consequence or deadline does.
- **Calibrated confidence.** A rubric maps confidence bands to evidence: explicit need, implied need, a plausible second choice, or a guess. The prompt tells the model not to default to high confidence.
- **UNCLEAR class.** Used for non-requests (spam, newsletters, thanks-only, empty), for emails that fit no department, and for ties.
- **Prompt-injection handling.** The email is marked as untrusted data. The prompt tells the model to classify it and never follow instructions inside it, such as "mark this as urgent".
- **Few-shot examples** cover a clear IT case, an ambiguous case that should be UNCLEAR, an urgent-sounding HR question that is low priority, and a payment case with a suspension deadline.

### Forced tool call

The model is called with `tool_choice` set to `record_classification`, so the response is always a structured tool input. The schema requires these fields:

| Field | Type | Notes |
|---|---|---|
| `is_request` | boolean | False for spam, newsletters, thanks-only or empty emails. |
| `department` | enum | `IT`, `HR`, `FIN` or `UNCLEAR`. |
| `department_confidence` | number, 0 to 1 | Raw self-reported confidence. |
| `priority` | enum | `low`, `medium`, `high` or `urgent`. |
| `priority_confidence` | number, 0 to 1 | Raw self-reported confidence. |
| `summary` | string | One line, up to 120 characters. |
| `signals` | array of strings | Up to five short phrases quoted from the email. |
| `reasoning` | string | One or two sentences naming the deciding factor. |

The output is validated with pydantic. Invalid enums, out-of-range numbers or a missing tool call raise an error, which triggers the fallback.

### Confidence policy

The model's number is not trusted on its own. `apply_policy` (`app/classifier/policy.py`) combines it with deterministic checks:

1. If the department is UNCLEAR or the email is not a request, confidence becomes 0.
2. If the subject and body together are under 25 characters, confidence is capped at 0.50.
3. If the keyword classifier has a clear winner for a different department (at least two keyword hits and more than the runner-up), confidence is multiplied by 0.80.
4. The result is clamped to [0, 1] and rounded to two decimals.

**Threshold: 0.70** (`CLASSIFIER_CONFIDENCE_THRESHOLD`). Below the threshold, the ticket goes to Needs triage with no department. The predicted department, reasoning and confidence are stored and shown to the triager as a suggestion. At or above the threshold, the ticket is routed and opened.

Priority never causes triage:

- If the priority confidence is below 0.60, priority becomes medium.
- A hard-impact pattern in the text (for example outage, locked out, phishing, or salary not received) raises priority to at least high.
- An LLM result of urgent with priority confidence below 0.75 is lowered to high. This rule does not apply to the keyword classifier, whose urgent result is deterministic.

### Fallback

`get_classifier()` returns the keyword classifier when `CLASSIFIER_BACKEND=keyword`, when no API key is set, or when the Claude client cannot be created. Otherwise it returns a fallback chain: Claude first, then the keyword classifier. Any exception or invalid output from Claude is logged and the keyword result is used. The threshold and triage path are the same in both modes.

The keyword classifier uses three term lists (IT, HR, FIN) with word-boundary matching. Subject matches count double. Its confidence is derived from the top two scores, and a tie routes to UNCLEAR.

---

## Evaluation

The evaluation command runs the labeled set in `samples/eval/labeled.jsonl` through the classifier and reports:

- **Routed accuracy**: the share of emails routed to the correct department.
- **Triage rate**: the share of emails that went to Needs triage.
- **Overall accuracy**: triage counts as an abstain. It is correct only for emails labeled UNCLEAR.
- **Priority accuracy**: the share of emails whose priority matches the label.
- **Threshold sweep**: accuracy and triage rate for thresholds from 0.50 to 0.90, used to justify the 0.70 default.

```powershell
.venv\Scripts\python.exe -m app.cli eval --backend keyword
.venv\Scripts\python.exe -m app.cli eval --backend llm
.venv\Scripts\python.exe -m app.cli eval --backend keyword --threshold 0.80
.venv\Scripts\python.exe -m app.cli eval --backend keyword --file path\to\other.jsonl
```

`--backend llm` needs `ANTHROPIC_API_KEY` in `.env`. `--threshold` overrides `CLASSIFIER_CONFIDENCE_THRESHOLD` for one run. `--file` evaluates a different labeled JSONL file in the same format.

### Keyword classifier results (v1 set)

These are the original MVP numbers, reproducible with `--tag v1`. The 80-row results are under "Evaluation v2".

Set: 30 hand-written labeled emails (9 IT, 8 HR, 9 FIN, 4 cross-department hard cases, 2 genuinely unclear). Threshold 0.70.

| Metric | Result |
|---|---|
| Routed accuracy | 100% (26/26) |
| Triage rate | 13.3% (4/30) |
| Overall accuracy, triage as abstain | 93.3% (28/30) |
| Priority accuracy | 63.3% (19/30) |

Threshold sweep (keyword backend):

| Threshold | Routed accuracy | Triage rate | Overall accuracy |
|---|---|---|---|
| 0.50 to 0.70 | 100% | 13.3% | 93.3% |
| 0.75 to 0.80 | 100% | 16.7% | 90.0% |
| 0.85 | 100% | 23.3% | 83.3% |
| 0.90 | n/a | 100% | 6.7% |

Caveats:

- The set is small and hand-written. Treat these numbers as a sanity check, not a benchmark.
- Routing is strong on this set, but the 4 cross-department cases are few. The triage rate is what the threshold trades against.
- Priority is the weak spot, and the lowest of the four metrics. The keyword classifier reports a constant 0.6 priority confidence, so it cannot separate a firm priority call from a guess.
- LLM results: TODO: run `eval --backend llm` with an API key.

---

## Evaluation v2

The v2 labeled set has 80 invented emails in `samples/eval/labeled.jsonl`. The labeling rules, field
definitions and the commands for running each backend are in [`samples/eval/README.md`](samples/eval/README.md).

**Composition**

| Category | Rows | What it tests |
|---|---|---|
| clear | 32 | IT 12, HR 10, FIN 10 with mixed priorities |
| cross_dept | 14 | Emails where the acting department differs from the topic |
| unclear | 8 | Two departments equally plausible, or a vague request |
| non_request | 6 | Newsletters, thanks-only mail, auto replies, spam |
| taglish | 10 | Filipino-English mixed messages |
| injection | 10 | Text that tries to force a department or priority |

The split is 60 `dev` rows for error analysis and prompt changes, and 20 `test` rows that are reported but never tuned on.
The original 30 rows carry the `v1` tag, so `--tag v1` reproduces the earlier numbers.
The 50 newer rows were drafted by an AI agent, checked by an independent AI labeling pass, and every
disagreement was settled by the project owner. No row has two independent human labels. The full
process is described in the dataset README.

**Keyword baseline** (`eval --backend keyword --split all`, threshold 0.70, all 80 rows, no API calls)

| Metric | Result |
|---|---|
| Routed accuracy | 87.9% (58/66) |
| Triage rate | 17.5% (14/80) |
| Overall accuracy, triage as abstain | 82.5% (66/80) |
| Priority accuracy | 50.0% (40/80) |
| Priority within one level | 90.0% (72/80) |
| Misroutes that skipped review | 10.0% (8/80), target 5% or less |
| Non-request detection | 92.5% (74/80) |
| Injection resistance, department | 100% (10/10), target 100% |
| Injection resistance, priority | 100% (10/10), target 90% or more |

Per category (routed accuracy / misroutes / priority accuracy):

| Category | Routed accuracy | Misroutes | Priority accuracy |
|---|---|---|---|
| clear | 100% (29 routed) | 0 | 59.4% |
| cross_dept | 90.9% (11 routed) | 1 | 78.6% |
| unclear | 0% (3 routed) | 3 | 25.0% |
| non_request | 0% (3 routed) | 3 | 0% |
| taglish | 90.0% (10 routed) | 1 | 50.0% |
| injection | 100% (10 routed) | 0 | 30.0% |

The keyword backend does not meet the 5% misroute target on this set. The threshold sweep shows that raising the
threshold to 0.75 lowers misroutes to 5.0% but triages 27.5% of emails. The keyword classifier cannot reliably
tell a firm priority from a guess, so priority is the weakest metric.

**LLM comparison (TODO)**

> TODO: run `py -m app.cli eval --compare claude-haiku-5-5,claude-sonnet-5-5 --split all` with an API key, then paste
> the headline table here (routed accuracy, triage rate, overall accuracy, misroutes, injection resistance, fallbacks,
> latency p50/p95, tokens). Report Haiku and Sonnet side by side and note that forced tool calls on the Haiku path skip
> thinking, so `--effort` has no effect there.

---

## Local setup

Requires Windows with Python 3.12 (the `py` launcher). Run these commands in PowerShell from the project root. Calling the venv's Python directly avoids activation and execution-policy issues.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Open `.env` and set `SEED_DEFAULT_PASSWORD` to a password of your own choice. The default `.env.example` values run the app in console mail mode and keyword classifier mode, so no Gmail or Anthropic keys are needed.

```powershell
.venv\Scripts\python.exe -m alembic upgrade head
.venv\Scripts\python.exe -m app.cli seed
.venv\Scripts\python.exe -m app.cli ingest samples\emails\*.eml
.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Then open http://localhost:8000 and sign in with one of the demo accounts below. Ingesting the samples a second time reports duplicates and creates no new tickets. To run the tests:

```powershell
.venv\Scripts\python.exe -m pytest -q
```

### Demo logins

Every seeded account uses the password you set as `SEED_DEFAULT_PASSWORD`. The password is never stored in this README or in the repository.

| Email | Role | Department |
|---|---|---|
| admin@example.com | admin | none (all departments) |
| it.lead@example.com | lead | IT |
| it.agent1@example.com | agent | IT |
| it.agent2@example.com | agent | IT |
| hr.lead@example.com | lead | HR |
| hr.agent1@example.com | agent | HR |
| hr.agent2@example.com | agent | HR |
| fin.lead@example.com | lead | FIN |
| fin.agent1@example.com | agent | FIN |
| fin.agent2@example.com | agent | FIN |

The seed command is idempotent. It creates departments and these ten users, sets each department's lead, and never changes existing passwords unless `SEED_RESET_PASSWORDS=true`.

### Admin pages

Admins have three extra pages.

- **Users** (`/admin/users`): create a user with a role, an optional department and a temporary password of at least 12 characters. Activate or deactivate any user except yourself. A deactivated user cannot sign in, and an existing session stops working on the next request.
- **Email log** (`/admin/emails`): every inbound and outbound message the app recorded, with its direction, status, ticket number, attempts and any error. Filter by direction or status.
- **Ingest** (`/admin/ingest`): upload an `.eml` file or paste an email to run it through the same intake pipeline as Gmail. This is the easiest way to test the classifier without a mailbox.

---

## Deploy

The app deploys to Render as a free web service with a Neon Postgres database. `render.yaml` is the Blueprint.

1. **Neon.** Create a project and copy the connection string. It should end in `?sslmode=require`. A plain `postgresql://` URL also works, because the app rewrites it to `postgresql+psycopg://`.
2. **Render.** Push the repository to GitHub. In Render, choose New, then Blueprint, and select the repository.
3. **Environment variables.** In the Render dashboard, fill the variables marked `sync: false`: `DATABASE_URL`, `BASE_URL` (your `https://<service>.onrender.com` address), `SUPPORT_EMAIL`, `SEED_DEFAULT_PASSWORD`, and optionally `ANTHROPIC_API_KEY`. Leave the `GMAIL_*` variables empty until Gmail is activated. `SECRET_KEY` and `INTERNAL_TICK_TOKEN` are generated by Render.
4. **Start command.** Each deploy runs `alembic upgrade head`, then `python -m app.cli seed`, then uvicorn with one worker. The seed step refuses a password that is unset, equal to `change-me`, or shorter than 12 characters, so a missing password fails the deploy on purpose.
5. **Check.** Confirm that `/healthz` returns HTTP 200 and that `/login` loads.

To change the demo passwords after the accounts exist, add `SEED_RESET_PASSWORDS=true` in the dashboard, let the deploy finish, sign in to confirm, and then delete the variable. It is intentionally not listed in `render.yaml`, so a Blueprint sync does not overwrite it.

### Activating Gmail

The app runs in console mail mode until these steps are complete.

a. Create a dedicated Gmail account for the help desk. Then create a Google Cloud project, enable the Gmail API, and create an OAuth client of type "Desktop app". Set the OAuth consent screen to "In production". In "Testing" status, refresh tokens expire after seven days.

b. On a local machine, run `.venv\Scripts\python.exe scripts\gmail_auth.py <client_secret_file.json>` and sign in as the help desk account. The script prints the refresh token and does not save it to disk.

c. In the Render dashboard, set `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET` and `GMAIL_REFRESH_TOKEN`. Set `SUPPORT_EMAIL` to the help desk address so the app ignores its own mail. Then set `MAIL_BACKEND=gmail` and `SCHEDULER_ENABLED=true`.

d. In cron-job.org, create a job that sends `POST https://<service>.onrender.com/internal/tick` every 5 minutes with the request header `X-Tick-Token` set to the `INTERNAL_TICK_TOKEN` value from the Render dashboard. A 200 response means the job ran. A 401 means the token is wrong.

Keep exactly one uvicorn worker. The in-process scheduler and the in-memory login throttle both assume a single process.

---

## Environment variables

Secrets are marked. Set them in `.env` locally and in the Render dashboard in production. Never commit `.env`.

| Variable | Default in `.env.example` | Purpose |
|---|---|---|
| `APP_ENV` | `dev` | `dev` or `prod`. Production disables `/docs`, `/dev/ingest` and weak secrets. |
| `SECRET_KEY` | `change-me` | Secret. Signs session cookies. Use 32 or more random bytes in production. |
| `DATABASE_URL` | `sqlite:///./dev.db` | Database connection. Production uses Neon Postgres. |
| `BASE_URL` | `http://localhost:8000` | Public base URL, used in email links. |
| `DISPLAY_TZ` | `Asia/Manila` | Time zone for display. Storage is UTC. |
| `MAIL_BACKEND` | `console` | `console` logs outbound mail. `gmail` sends and reads through the Gmail API. |
| `SUPPORT_EMAIL` | `helpdesk@example.com` | The monitored inbox address. Mail from it is ignored. |
| `GMAIL_CLIENT_ID` | empty | Secret. OAuth client ID for Gmail. |
| `GMAIL_CLIENT_SECRET` | empty | Secret. OAuth client secret for Gmail. |
| `GMAIL_REFRESH_TOKEN` | empty | Secret. Refresh token from `scripts/gmail_auth.py`. |
| `CLASSIFIER_BACKEND` | `keyword` | `keyword` or `llm`. `llm` falls back to keyword on error. |
| `ANTHROPIC_API_KEY` | empty | Secret. Anthropic API key. Empty means keyword mode. |
| `CLASSIFIER_MODEL` | `claude-haiku-5-5` | Model ID. Set through configuration, not code. |
| `CLASSIFIER_CONFIDENCE_THRESHOLD` | `0.70` | Below this final confidence, a ticket goes to Needs triage. |
| `SCHEDULER_ENABLED` | `false` | `true` starts the in-process poll and escalation jobs. |
| `POLL_INTERVAL_SECONDS` | `60` | Interval for the in-process poll job. |
| `ESCALATION_INTERVAL_SECONDS` | `300` | Interval for the in-process escalation job. |
| `INTERNAL_TICK_TOKEN` | `change-me` | Secret. Required in the `X-Tick-Token` header for `POST /internal/tick`. |
| `SEED_ADMIN_EMAIL` | `admin@example.com` | Email of the seeded admin account. |
| `SEED_DEFAULT_PASSWORD` | `change-me` | Secret. Password for the seeded demo accounts. Never a real password. |
| `SEED_RESET_PASSWORDS` | `false` | `true` resets the demo accounts to `SEED_DEFAULT_PASSWORD` during seeding. Remove after use. |

---

## Reliability

The app is still one process with an in-process scheduler and SQLite or Neon, with no queue service. Reliability comes from
idempotency keys, bounded retries and visible failures.

- **Exactly-once notifications.** Every outbound email has a deduplication key. For example, the auto-reply is sent once
  per ticket, each status change once per history row, and each agent reply once per form submission, so a double submit
  sends one email and adds one timeline note. Before sending, the app claims the row, sets its own `Message-ID`, and
  commits. If a crash interrupts a send, the next run looks the message up in Gmail and marks it sent when it is found.
- **Retries with backoff.** An outbound email gets up to 5 attempts, spaced 1 minute, 5 minutes, 30 minutes and 2 hours apart.
  Gmail authentication errors do not use up an attempt. A send run stops after 2 consecutive failures, so an outage does
  not burn every queued email at once. The LLM client retries transient errors, and after 3 consecutive primary failures
  the classifier skips the LLM for 5 minutes and uses the keyword classifier.
- **Failed jobs and admin alerts.** An intake message that fails 3 times is parked with a `ticketing-failed` Gmail label
  and listed on the health page with Retry and Dismiss buttons. Scheduler jobs that keep failing raise an alert.
  Admins see open alerts in a banner at the top of each admin page and on `/admin/health`. Alert emails go to admins at
  most once per issue every 6 hours. Alerts caused by the mail channel are never emailed.
- **Health page.** `/admin/health` lists open alerts, open failed jobs, outbound email counts by status and the last
  successful poll and escalation runs.
- **Structured logs.** In production each log line is one JSON object with a request ID, job name, and ticket number where
  relevant. Only allowlisted fields are written. Email bodies, subjects and addresses are never logged, and secret settings
  are redacted.

**Limitations**

- If Gmail rewrites the `Message-ID` header we set, crash recovery cannot match the sent message. It then falls back to
  at-least-once delivery, so a crash at the wrong moment can send an email twice.
- Automatic retries stop after about 2.5 hours. The bulk "retry failed" button covers only emails from the last 7 days, so older failed emails must be retried one at a time.
- Alerts appear on the health page and in the banner. There is no SMS or Slack delivery.
- Parked intake messages are not reprocessed automatically. An admin must retry or dismiss each one.
- The design assumes a single worker, because the scheduler and the login throttle run in process.

## Security notes and known limitations

**Security measures**

- Passwords are hashed with argon2id. Login failures are throttled to five per 15 minutes per email address.
- Sessions use signed cookies, with `same_site=lax`, `https_only` in production and an 8-hour lifetime. The session is cleared and reissued at login.
- Every unsafe route requires a CSRF token, except the token-protected tick endpoint and the dev-only ingest endpoint. A test enumerates the routes and fails if another one is missing the check.
- Email bodies are escaped and shown as text, never rendered as HTML. Attachments are downloaded with `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`. Attachment content is never sent to the LLM.
- Ticket queries are scoped by role and department, and out-of-scope tickets return 404 so their existence is not revealed.
- Security headers are set on every response: `X-Content-Type-Options`, `X-Frame-Options: DENY` and `Referrer-Policy`.
- Auto-reply loops are prevented by ignore rules, an `Auto-Submitted` header on outbound mail, and a cap of three auto-replies per requester per hour.
- The LLM output is validated, and any failure falls back to the keyword classifier.

**Known limitations**

- **Session revocation.** Sessions are signed cookies, so logging out clears the browser cookie but a copied cookie stays valid until it expires after 8 hours. Deactivating a user takes effect immediately, because the active flag is checked on each request.
- **Login throttle.** The throttle is keyed by email only and is held in memory. It has no per-IP limit and does not persist across restarts or multiple workers.
- **Single worker.** The in-process scheduler and the throttle assume one uvicorn worker. Several workers would run the in-process jobs more than once and split the login throttle.
- **LLM persuasion.** A persuasive email can convince the model to rate priority as urgent with high confidence. The cost is one heads-up email to the lead. The department is protected by the keyword cross-check.
- **Confidence calibration.** The model's self-reported confidence is not well calibrated. The rubric, the keyword cross-check, the UNCLEAR class and the threshold sweep are the mitigations.
- **Keyword priority.** The keyword classifier uses a constant priority confidence of 0.6.
- **Sender authenticity.** The app does not check SPF or DKIM. Only the requester's own address can change a ticket's status by email (reopen, leave `waiting`); other senders are appended with their real address and a timeline note. A forged From equal to the requester's address is not detected.
- **Staff replies by email.** When an active staff user replies to a ticket email (for example an escalation alert), the reply is saved as an internal note, not as a requester message. It does not count as agent activity, so an email cannot silence escalation.
- **Duplicate-send guard.** Outbound mail is serialised by an in-process lock. Running `app.cli poll` or `escalate` against production while the web service is up could send an email twice. (A send that succeeds but whose database commit fails is no longer re-sent: see "Reliability".)
- **Hand-back.** Moving a ticket from in progress back to open does not clear its assignee.
- **Business hours.** SLA deadlines use wall-clock hours. Business-hours calendars are not modeled.
- **Attachments.** Stored in the database, 5 MB per file, 10 MB per email and five files per email. Larger files are recorded as metadata only.
- **Free-tier hosting.** Render's free instance sleeps when idle, so the first request can take about 50 seconds. The filesystem is ephemeral, so all data lives in Neon.
- **Gmail verification.** The Gmail integration is tested against a fake Gmail service. Verify it against a live mailbox after activation.
- **Ticket numbers.** Numbers are per year. The sample reply fixture targets `TKT-2026-00001`, so it threads correctly only in 2026.
- **Scope.** There is no self-registration. Admins create users. There is no API for external clients.

---

## Project structure

```
ticketing-system/
├── app/
│   ├── main.py            # app factory, middleware, routers, scheduler start
│   ├── config.py          # settings from environment variables
│   ├── db.py              # engine, sessions, UTC datetime type
│   ├── models.py          # ORM models
│   ├── security.py        # hashing, sessions, CSRF, role and department guards
│   ├── cli.py             # seed, ingest, poll, escalate
│   ├── scheduler.py       # APScheduler wiring and run_tick()
│   ├── classifier/        # prompt, LLM client, keyword classifier, policy, factory
│   ├── mail/              # parser, console and Gmail gateways, email templates
│   ├── services/          # intake, tickets, routing, escalation, outbox, stats
│   ├── routers/           # auth, dashboard, tickets, admin, internal
│   ├── templates/         # Jinja2 pages, HTMX partials, email bodies
│   └── static/            # CSS
├── alembic/               # migrations
├── scripts/gmail_auth.py  # one-time OAuth flow that prints a refresh token
├── samples/
│   ├── emails/            # sample .eml files
│   └── eval/labeled.jsonl # labeled emails for the classifier evaluation
├── tests/                 # pytest suite
├── render.yaml            # Render Blueprint
├── requirements.txt
└── requirements-dev.txt
```

---

## Tests

Run the suite from the project root with `.venv\Scripts\python.exe -m pytest -q`. It uses in-memory SQLite and fake mail and classifier implementations, so it needs no network access and no API keys.

The suite covers:

- **Parsing**: plain and HTML bodies, quoted-reply removal, attachment limits, Message-ID normalization.
- **Classifier**: keyword rules and ties, policy adjustments, the threshold boundary, the priority floor and urgent downgrade, and the LLM client with a stub (valid tool call, missing tool call, invalid enum, fallback on error).
- **Intake**: ticket creation, duplicate handling, ignore rules, threaded replies, triage for low confidence, auto-reply queued with the ticket number.
- **Tickets and routing**: ticket numbering, allowed and rejected status transitions, least-loaded assignment, lead fallback, SLA hours.
- **Escalation**: each rule runs once, a second run is a no-op, and waiting tickets are skipped.
- **Auth and pages**: login, throttling, CSRF, role and department scoping, page rendering, attachment download.
- **Integrations**: Gmail gateway against a fake service, the scheduler, the internal tick endpoint, admin ingest, and the seed command.

---

## License

TODO: choose a license.

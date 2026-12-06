# Data inventory

Every piece of data Open Door stores: what it holds, why it's kept, who can see it, and how long it
stays. Update this file in the same change as any new table, column, cookie, or log field.

Every person in Open Door is fictional. Each visitor gets a sandbox company, seeded with the same
145 made-up people, and the whole sandbox is deleted 24 hours after it is created. The
[Phase 1 spec](specs/2026-10-03-phase-1-tenancy-identity-permissions.md) has the design behind
this, and [ADR 0007](adr/0007-session-lifetime.md) explains why sessions last as long as the
sandbox.

## How long data is kept

**Everything in a sandbox lives for 24 hours.** `tenants.expires_at` is set to 24 hours after
creation. Every other row belongs to a tenant and is deleted with it, through the foreign keys'
`ON DELETE CASCADE`, except the handbook tables, `ai_spend_daily`, and `sandbox_starts`, which have
no tenant (see their sections below). A session is refused as soon as it expires, even before its row is deleted.
The cleanup job (`make cleanup`, Phase 8) runs as the `od_cleanup` login and enforces every
retention below: expired sandboxes (24 hours), `ai_spend_daily` rows older than 30 days,
`sandbox_starts` rows older than a day, and handbook versions no sandbox uses. Each is also a
row-level policy on that login (or, for handbook versions, a foreign key and a trigger), so the job
can't delete more than its rules allow, and tests prove it. It writes one log line of counts and no
row contents. The deployment runs it hourly (EventBridge Scheduler; `docs/DEPLOY.md`).

**Where it runs, and what outlives a sandbox.** The deployed app runs on AWS in us-east-1
(ADR 0023), on one EC2 server it shares with other portfolio apps. Four copies of data sit outside
the database's own rows, and each is kept on a timer of its own:

- **Application logs** go to CloudWatch Logs and are kept 14 days. They carry client IP addresses
  (the security log's `clientIp` and uvicorn's access log line) and no conversation content. A log
  filter counts the fixed line "Sandbox day limit reached" for an alarm; it carries no address.
- **Load balancer access logs** go to an S3 bucket and are kept 14 days. They carry client IP
  addresses and full request URLs, query strings included, so a handbook or directory search's
  words (`?q=`) are kept there too (an accepted risk in `docs/THREAT-MODEL.md`).
- **Daily snapshots of the Postgres data volume** are kept 7 days. A sandbox deleted after 24 hours
  can therefore still sit in a snapshot for up to 7 more days (a backup, not reachable by the app).
  The rows are encrypted at rest, but nothing shreds the keys: each data key is stored wrapped in
  the same rows, and the keyring is a persistent SSM parameter. A snapshot restored next to the
  current keyring can be read, so the 7 days is the real bound.
- **The keyring** (`ENCRYPTION_KEYRING`) is an SSM Parameter Store SecureString, read into the
  task's environment (ADR 0015's amendment, ADR 0023).

**The 24-hour delete is a demo choice, not a model for real employee data.** A real deployment
would keep audit records for at least 4 years, outside the tenant cascade. California requires
employers to keep personnel and employment records for 4 years, and its rules on
automated-decision systems apply that to the data such systems use and produce.

> Source: California Government Code §12946(a), as amended by SB 807 (Stats. 2021, ch. 278), read
> from leginfo.legislature.ca.gov on 2026-10-04.
>
> Source: Civil Rights Council, employment regulations regarding automated-decision systems,
> 2 CCR §11013(c), effective 2025-10-01. The four-year period was confirmed in the Council's Final
> Statement of Reasons (June 2025), read from calcivilrights.ca.gov on 2026-10-03.

## Who can see what

- **Tenant isolation.** Postgres row-level security shows the API only the rows of the sandbox its
  transaction belongs to. The API's database login can't skip that rule. `sessions` has rules of
  its own, described below.
- **Directory fields** are visible to everyone in the same sandbox.
- **The assistant's conversations** (messages, turns, and feedback) are visible only to the person
  they belong to, with no HR exception. A second, restrictive Postgres rule enforces it.
- **Time-off requests and opening balances** are tenant rows: Postgres shows them to everyone in
  the sandbox, and the policy layer (`app/policy`) decides who reads which (a manager reads their
  reports', HR reads everyone's).
- **The assistant's proposals** (`ai_proposals`, Phase 5) are visible only to the person they were
  made for, with no HR exception, like the conversations: the same restrictive rule enforces it.
- **The console's rows** (`ai_console_turns`, Phase 7) are HR's alone, in HR's own sandbox. The
  person who asked, a manager, and an HR session without the flag read nothing, and no row holds a
  person ID, a conversation ID, or text. A restrictive Postgres rule enforces it, and the policy
  layer's `console.read` action agrees.
- **Cases** (`cases`, Phase 6) are visible only to the person who opened one and to HR. A manager
  sees nothing, not even a report's. Their summaries (`case_summaries`) and timelines
  (`case_events`) are HR's alone. Restrictive Postgres rules enforce it, and the policy layer
  (`app/policy`) agrees. Audit rows about a case are HR's alone too (see `audit_events`).
- **Private details** are visible only to the person themselves and to HR. Both the policy layer
  (`app/policy`) and a second, database-level rule enforce this.
- **The `/me` fields** (`employmentType`, `isManager`, `isHrAdmin`, `personaKey`, and
  `tenantExpiresAt`, the sandbox's expiry) are shown only to the signed-in person, about
  themselves.
- **The database owner** runs migrations. It reads no data in the normal course of things. In
  development it is the superuser of the Docker Compose database.

## Tables

### `tenants`: one sandbox company

| Column | Holds | Why |
|---|---|---|
| `id` | A random UUID | Identifies the sandbox. Random, so one visitor can't guess another's. |
| `created_at` | When the sandbox was created (UTC), stamped by the database on insert | The lifetime cap counts from it: `expires_at` may be at most 25 hours later. No one can choose it, so no one can stretch a sandbox's life. |
| `expires_at` | 24 hours after `created_at` | When the sandbox and everything in it are deleted. Copied to each session and to the cookies' `Max-Age`. |
| `anchor_date` | The UTC date the sandbox was created | The seed data's dates count back from it, so "last week" always means last week. |
| `handbook_version_id` | The handbook version the sandbox answers from | A database trigger sets it when the sandbox is created, to the newest published version, whatever the caller supplies, and refuses to create a sandbox if none is published. It's empty only for sandboxes created before the handbook existed. A version a sandbox points to can't be deleted. |

Visible to the API only for its own sandbox, and to the cleanup role only once it has expired.

### `locations`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id` | IDs | Identity, and the sandbox it belongs to. |
| `code`, `name`, `city`, `state` | Denver HQ (CO), the Oakland store (CA), the Austin warehouse (TX), the Atlanta store (GA) | The directory shows each person's location and state. Each state's handbook addendum applies by location (Phase 3). |
| `timezone` | An IANA zone, such as `America/Denver` | Leave dates are calendar dates in the location's time zone (Phase 5). Directory cards and `/me` carry it in their `location`. It describes a place, not a person, so it isn't personal data. |

Visible to everyone in the sandbox. Deleted with the sandbox.

### `departments`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id` | IDs | Identity, and the sandbox it belongs to. |
| `name` | One of eight department names | Shown on each directory card. |

Visible to everyone in the sandbox. Deleted with the sandbox.

### `people`: the directory

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id` | IDs | Identity, and the sandbox. |
| `given_name`, `family_name`, `title`, `work_email` | Fictional names, job titles, and `juniperrow.example` addresses | The directory card. |
| `department_id`, `location_id` | References | The directory card, and the rules that depend on location. |
| `manager_id` | The person's manager | The reporting line. Being a manager is derived from it on every request, never stored. |
| `employment_type` | `salaried` or `hourly` | Company PTO accrues at a fixed amount per employment type (Phase 5). Shown only at `/me`. |
| `hire_date` | A date relative to `anchor_date` | Part of a realistic employee record, for later phases. Not shown by any Phase 1 endpoint. |
| `is_hr_admin` | Whether the person is HR | HR may read private details. Shown only at `/me`. |
| `persona_key` | `priya`, `mateo`, `marcus`, `dana`, or null | Which people a visitor can sign in as. Shown only at `/me`. |
| `scheduled_weekdays` | The ISO weekdays the person works, as a list of numbers from 1 (Monday) to 7 (Sunday), for example `{2,3,4,5,6}`. A check refuses an empty list and any number outside 1 to 7 | The time-off engine counts only these days against a request (Phase 5). The column defaults to Monday to Friday, so a sandbox made before it existed gets a normal week, and the seed writes every person's days explicitly. |

The directory fields are visible to everyone in the sandbox. Deleted with the sandbox.

### `person_private`: private details

| Column | Holds | Why |
|---|---|---|
| `person_id`, `tenant_id` | IDs | Whose details these are, and the sandbox. |
| `personal_email` | An `example.com` address | A realistic HR record that the demo can protect. |
| `phone` | A number ending in 555-0100 to 555-0199, reserved for fiction | The same. |
| `home_address` | A made-up street address | The same. |
| `date_of_birth` | A date relative to `anchor_date` | The same. |

Visible only to the person themselves and to HR. Every read writes a `person_private.read` audit
event that names the fields returned, never their values. Deleted with the sandbox.

### `holidays`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `location_id` | IDs | Identity, the sandbox, and the location that closes. |
| `holiday_date`, `name` | The company holiday calendar from the year before `anchor_date`'s year to two years after it (four years) | The time-off engine skips these days (Phase 5). The year before covers leave taken just before an anchor in early January. The two after reach the engine's last allowed date even when a sandbox crosses New Year. |

Visible to everyone in the sandbox. Deleted with the sandbox.

### `sessions`: who is signed in

| Column | Holds | Why |
|---|---|---|
| `token_hash` | The SHA-256 hash of the session token | Finds the session from the cookie. The raw token is only in the visitor's cookie. |
| `csrf_hash` | The SHA-256 hash of the CSRF token | Checks the `X-CSRF-Token` header on every signed-in request, reads included (Phase 8). |
| `tenant_id`, `person_id` | The sandbox, and the persona signed in | Scopes every request to that sandbox and person. |
| `created_at`, `expires_at` | When the session started, and the sandbox's expiry | A session never outlives its sandbox. |
| `family_id` | A random UUID shared by a session and the sessions a persona switch made from it (migration 0017) | Signing out deletes the whole family, so a switch in one tab racing a sign-out in another can't leave the new persona signed in. It names no one and is never sent to the browser. |

Under row-level security with rules of its own (migration 0017), because a session is looked up
before its sandbox is known. The lookup presents the token's hash in its transaction
(`app.session_token_hash`), and the API's login then sees only that row, or the rows of the sandbox
its transaction is scoped to. A bare `SELECT` with no context sees nothing, so the login can no
longer list every sandbox's sessions. It may insert a session only for its own sandbox, expiring no
later than the sandbox, and delete only its own sandbox's sessions or the presented one. (A code
path can't step outside its transaction's sandbox. Raw SQL as that login can set another sandbox's
context itself, an accepted risk: the login's password is a full-access secret.) It has no
`UPDATE`. Switching persona deletes the row and creates a new one in the same family, and signing
out deletes the family. Deleted with the sandbox in any case (a referential action, which the
rules don't block).

### `audit_events`: what happened

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id` | A random UUID, and the sandbox | Random rather than a sequence, so one sandbox can't estimate another's activity. |
| `occurred_at` | When it happened (UTC) | The record. |
| `actor_person_id`, `via` | Who acted, and how: `ui`, `assistant`, or `system` | Every action, including the assistant's from Phase 4, is attributed. |
| `action`, `target_type`, `target_id` | What was done, and to what | Phase 1 records `sandbox.created`, `session.persona_switched`, `session.ended`, and `person_private.read`. Phase 4 adds `escalation.offered` (target `ai_turn`), written when the assistant shows the crisis, sensitive, or "can't answer right now" panel, and when a budget stop ends a turn before the safety check could run (`kind` `unavailable`, `reason` `budget`: the budget message carries 911 and 988 instead of a panel), and `person_private.read` with `via` `assistant` when `get_my_profile` runs. Phase 5 adds `timeoff.requested` (PTO) and `timeoff.recorded` (sick time) when a request is made, `timeoff.approved`, `timeoff.denied`, and `timeoff.canceled` (target `time_off_request`), and `proposal.created`, `proposal.confirmed`, `proposal.canceled`, and `proposal.failed` (target `ai_proposal`). Phase 6 adds the case events, each with target `case`: `case.opened` (`via` `ui`), `case.resubmitted` (`via` `ui`, the person as the actor, written when the same send arrives again and is folded into the earlier case; no `before` or `after`), `case.summary.written` and `case.summary.failed` (`via` `assistant`, no actor when the system wrote it), `case.summary.retried` (`via` `ui`, HR as the actor, written in the retry request's own transaction; `after` holds only `screenFirst`), `case.screened` (`via` `assistant`, HR as the actor, when a retry's screening is written back to the case, either from `unscreened` or raising it to `crisis`; `after` holds only the `screening` label), `case.viewed` (HR read a summary), `case.text.read` (HR read the words), `case.status_changed`, and `case.listed` (`via` `assistant`, HR as the actor, written when the assistant's `list_cases` tool runs; `after` holds the count and the status filter only). |
| `before`, `after` | Non-private fields only, such as `personaKey`, the names of the private fields read, an escalation's `kind`, or a time-off request's `status`, `type`, `startDate`, and `endDate` | Never private values, so a privacy deletion request never means editing this log. A denial's note (`decisionNote`, `note`) and a case's `text`, `summary`, `words`, or `narrative` are refused here like a private field, at any depth, so text a person wrote can't be logged by mistake. A case event holds only labels: `screening` and `category` (`case.opened`), `model` and `promptVersion` or a failure's `reason` (the summary events), and the status before and after (`case.status_changed`). An absent value is SQL `NULL` (since migration 0017, which converted the JSON `null` that older rows held), so `IS NULL` finds it. |
| `proposal_id` | The confirmed proposal, from Phase 5. It is a foreign key to `ai_proposals`, within the same sandbox | Ties an executed action to what the person confirmed. |
| `request_id` | The request's ID | Matches the event with that request's log lines. |

Append-only: the API can add and read events but never change or delete them. Visible to the API
within its own sandbox, with two exceptions from Phase 6 (migration 0013), enforced by a
restrictive Postgres rule: a row whose `target_type` is `case` is visible to HR only, and an
`escalation.offered` row is visible to its actor and HR only. Before that, any transaction in the
sandbox could read every row. Anyone can still add such a row, since an insert reads nothing back. A partial index on
(`tenant_id`, `target_id`, `occurred_at`), only for `case.summary.retried` rows, serves the lookup
of a case's last summary retry (migration 0015); it holds no data the table does not.
No endpoint shows them yet. Deleted with the sandbox, which is the demo
choice described above.

### The assistant: `ai_conversations`, `ai_messages`, `ai_turns`, `ai_feedback`, `ai_spend`, `ai_spend_daily`

Added in Phase 4 (migration 0008). Nothing writes to them until the assistant's turn code arrives
later in Phase 4.

**All conversation text is encrypted at rest (Phase 6, migration 0012, ADR 0015).** That is every
question, answer, stored message, tool-call input summary, and feedback reason, whether or not the
guard flagged it. The API seals each value with AES-256-GCM under a data key that belongs to its
conversation, and the database stores only ciphertext: it never holds a key or the text. The data
key is stored wrapped (`ai_conversations.wrapped_key`) by a key-encryption key from the keyring,
and each ciphertext is bound to its table, column, sandbox, and row, so a value copied to another
place fails to open. Labels and numbers stay readable, for the console: the guard's verdict,
statuses, citations (handbook passages), retrieved sections, tool names, results and durations,
tokens, and costs.

**The keyring.** The key-encryption keys are lines of `id:base64`, newest first, in a file
(`apps/api/.keys/keyring`, written by `make setup`, git-ignored, mode 600, refused if anyone but its
owner can read it) or in `ENCRYPTION_KEYRING`. The API will not start without one. Neither value is
ever printed or logged. Tests and CI use a fixed fake key (all zero bytes, ID `test`) that the API
refuses outside `APP_ENV=test`. Losing the keyring makes every sandbox unreadable, which for
24-hour demo sandboxes means starting new ones. A conversation whose stored text does not open is
shown as unreadable (the page offers a new conversation, a question to it is a 409), never as a
server error; the log names the conversation and turn IDs only. The deployed app uses this same
local provider, with the keyring in an SSM SecureString (ADR 0015's amendment); no managed key
service is built.

**Old plaintext may linger briefly.** Migration 0012 deleted every sandbox and dropped the plaintext
columns, but Postgres keeps the dropped and deleted data in dead rows and in its write-ahead log
until a vacuum and the log's recycling. Only the development databases that ran Phase 4 and 5 are
affected, since nothing was deployed until after Phase 8.

The sandbox is fictional, the landing page asks visitors not to enter real personal information,
and everything is deleted with the sandbox after 24 hours.

Every ID below is a random UUID, so one sandbox can't estimate another's activity.

### `ai_conversations`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `person_id` | IDs: the conversation, its sandbox, and the person who owns it | Identity, and the one person who may read it. |
| `created_at` | When it began (UTC) | Finds a person's newest conversation. |
| `key_id`, `wrapped_key` | The ID of the key-encryption key that wrapped this conversation's data key, and the wrapped data key (ciphertext) | Opens the conversation's sealed text. The wrapped key is bound to its sandbox and this row. |
| `model`, `guard_model`, `effort`, `prompt_version`, `toolset_version` | The pins: the assistant's model, the guard's model, the effort setting, and the prompt and tool-set versions at the start | A conversation keeps its model, prompt, and tools for its whole life, so its history stays valid and replayable. |

### `ai_messages`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `person_id`, `conversation_id`, `turn_id` | IDs: the message, its sandbox, its owner, its conversation, and the turn that produced it | Identity and ownership. |
| `position`, `role` | The message's place in the conversation (from 0), and `user`, `assistant`, or `system` | The model has no memory: each turn sends the history back in order. |
| `content_ciphertext` | The message exactly as the model API takes it, as JSON text, encrypted. It decrypts to the same text, byte for byte. It includes the person's question, the model's replies, and tool results such as handbook passages and the person's own directory card or private details | The history for the next turn. The text is kept exactly because the model's signed thinking blocks must come back unchanged. |
| `sources` | For each handbook search result in the message, in order: the section ID, the passage IDs, the title, the group name, the audience label, the last-updated date, and the link. Null when the message has none | The conversation's list of sources, rebuilt for citations, including from turns that were stopped or failed. The result text alone can't give these back reliably. |
| `reported_outcomes` | On a per-turn context message only: for each confirm card whose outcome that context told the model about, `<card id>:<status shown>` (a card whose time ran out shows as `expired`). Null on every other message | The next turn tells the model about each card's status once, and again if the card changes later (expired, then confirmed by a request already in flight). What was told, not a clock comparison across transactions, decides what is news. |
| `created_at` | When it was stored (UTC) | The record. |

### `ai_turns`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `person_id`, `conversation_id` | IDs: the turn, its sandbox, its owner, and its conversation | Identity and ownership. |
| `question_ciphertext` | What the person asked, encrypted | Shown after a reload. |
| `status`, `error_code` | `running`, `completed`, `stopped`, `failed`, `crisis`, or `guard_unavailable`; and a code. A failed turn's code is the one its error event sent (`refusal`, `model-unavailable`, `budget-sandbox`, `budget-daily`, `budget-conversation` (a later model call the sandbox's budget refused while a new conversation would still fit), `spend-limit` (Anthropic's Console spend limit), `too-many-calls`, `internal`), or a more exact one the client sees as `internal`: `prompt-leak` (the system prompt's canary was caught and withheld), `guard-error` (the safety check couldn't run), or `abandoned`. A completed turn cut off by the output limit has `max-tokens`. | One turn runs at a time per conversation. The code explains a failure or an incomplete answer. |
| `started_at`, `ended_at` | When the turn began and ended (UTC) | The record. |
| `answer_ciphertext` | The answer, encrypted (a stopped turn keeps its partial text). Null until the turn first saves an answer, and read as an empty answer | What the person sees after a reload. |
| `citations` | The answer's citations as JSON (handbook passages) | What the person sees after a reload. |
| `guard_verdict` | The guard's verdict as JSON; null if the guard did not run | Phase 7's console shows why a turn was routed. The browser gets the category and kind only (`GET /assistant/conversations/current`), never `injectionSuspected`, the cost, or the cache counts. |
| `tool_calls`, `sections_retrieved` | Each tool call (name, a short summary of its input, success, duration), and the handbook sections the search returned. Each input summary is stored encrypted (the base64 of the sealed text, inside the JSON, bound to its place in the list); the name, success, and duration stay readable | What the assistant did. A search's summary holds up to 60 characters of its query (and `find_people`'s up to 40), after control characters are removed. A time-off tool's summary holds its scope, dates, and decision, up to 40 characters of a `person_name`, and a request's ID. Tool calls past the limits (5 per response, 20 per question) aren't run, and a second card in one response isn't made; a round records each kind as one `skipped` entry with a `count`. The summaries never hold private values. |
| `served_by_models`, `effort`, `prompt_version`, `toolset_version` | The model IDs that served the turn, and the settings in effect | Explains a result, and shows when a fallback happened. |
| `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `cost_usd` | Token counts and the cost at list price | Measures cost and caching. |
| `first_event_ms`, `total_ms` | Milliseconds to the first visible event, and in total | Measures latency. |
| `refusal`, `fallback`, `injection_suspected` | Yes or no | The record. Phase 7's console counts its own copies, in `ai_console_turns`, not these. |

### `ai_feedback`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `person_id`, `turn_id` | IDs: the feedback, its sandbox, its owner, and the answer it rates | One per answer. |
| `helpful`, `reason_ciphertext` | A thumbs up or down, and an optional reason of at most 500 characters, encrypted (the limit is checked before sealing) | So the owner can see which answers helped. |
| `created_at` | When it was given (UTC) | The record. |

### `ai_spend`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `turn_id` | IDs: the row, its sandbox, and the turn it belongs to. `turn_id` is null for a case's spending (Phase 6) | Identity. There is no person: the budget is the whole sandbox's. |
| `purpose` | `turn` (the default), `case_screen` (the guard reading a case's words, written since Phase 6 stage 2), or `case_summary` (the summary call); a `turn` row must have its turn | Lets the budget count a case's AI calls without a case ID, so the sandbox-wide ledger tells no one which case was screened or summarized. |
| `kind`, `amount_usd` | `reserve` (the most a call could cost, never negative) or `settle` (the actual cost minus the reservation, so it can be negative); and the dollar amount, between -10 and 10 | The sandbox's AI budget (`AI_SANDBOX_BUDGET_USD`) is the sum. |
| `created_at` | When it was added (UTC) | The record. |

### `ai_spend_daily`

Global: no sandbox, no person, no text, and outside row-level security.

| Column | Holds | Why |
|---|---|---|
| `id` | A random UUID | Identity. |
| `day` | The UTC date the row is added; a settle may instead carry its reservation's day, the day before | The demo's daily cap (`AI_DAILY_BUDGET_USD`) is the sum for a day across all sandboxes. It also feeds the monthly budget's pacing (`AI_MONTHLY_BUDGET_USD`): the month's rows are summed by `day`. |
| `kind`, `amount_usd` | `reserve` or `settle`, and a dollar amount, with the same limits as `ai_spend` | The same reserve-then-settle ledger. |
| `created_at` | When it was added (UTC), always the server's clock | The record, and what `day` must match. |

**Who sees them.** `ai_conversations`, `ai_messages`, `ai_turns`, and `ai_feedback` are visible to the
person they belong to and to no one else, HR included: Postgres enforces a second, restrictive rule
on top of the sandbox rule. The console shows none of these tables' rows (see `ai_console_turns`).
`ai_spend` is the sandbox's own ledger: its sum covers everyone in the sandbox, so people in one
sandbox can see each other's turn IDs and the timing of their calls there, though never a question
or an answer. A sandbox is one visitor playing fictional personas, so that is accepted. No route
returns these rows: HR's console metrics route (`GET /api/v1/console/metrics`) returns one sum of
the sandbox's spend and no rows, never a figure per turn.
`ai_spend_daily` holds amounts only, so it is visible to every sandbox's API session.

**How long.** The first five are deleted with the sandbox, 24 hours after it is created.
`ai_spend_daily` has no sandbox to be deleted with: its rows whose UTC day is more than 30 days
back are deleted by the cleanup job (`make cleanup`). The API can add rows but not change or delete them, except that a turn's
outcome and trace columns can be updated while it is `running`. Once it ends, a trigger refuses any
further change.

### `sandbox_starts`: how many sandboxes each address has started

Global: no sandbox, no person, no text. Phase 8, stage 4. One row is added each time a sandbox is
started, so the API can limit starts (ADR 0021): 15 an hour and 50 a day per address, and 1,000 a UTC
day in all (raised in Phase 9a for shared office addresses).

| Column | Holds | Why |
|---|---|---|
| `id` | A random UUID | Identity. |
| `ip_hash` | 32 bytes: HMAC-SHA256, under the secret `SANDBOX_IP_HASH_KEY`, of the visitor's address. An IPv6 address is first reduced to its /64 network, and an IPv4-mapped IPv6 address counts as its IPv4 address. A start with no readable address is hashed as one shared "unknown" value. | To count one address's starts without storing the address. Without the key the value can't be turned back into an address, though someone holding the key could test a guessed address against it. |
| `created_at` | When the start happened (UTC), always the database's clock (a trigger sets it, so a client can't backdate a start) | The one-hour, 24-hour, and UTC-day windows. |

**Who sees them.** Every API session can read and add rows: the API must count every address, so its
row-level security policies for the API's login allow all rows. No route returns them. The raw
address is never stored in the database or written to the audit log. (It is sent to Cloudflare,
below.) It does appear in the application log: uvicorn's access log line for each request carries
the client address, and so does each security event (see the security log, above). Logs are kept
for 14 days in CloudWatch Logs, and the load balancer's access logs, which also carry the address,
are kept 14 days in S3.

**How long.** The API can add rows but not change or delete them. The cleanup job (`make cleanup`)
deletes rows older than a day, and the cleanup login can see and delete only those. Changing `SANDBOX_IP_HASH_KEY` makes the counter forget earlier
starts, which is harmless.

### Time off: `time_off_openings`, `time_off_requests`, `ai_proposals`

Added in Phase 5 (migration 0009). Every ID is a random UUID. The time-off service
(`app/modules/timeoff`) is the only writer of requests; the proposal confirm route arrives in
stage 3.

#### `time_off_openings`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `person_id` | IDs: the row, its sandbox, and whose balance it is | Identity. One row per person. |
| `as_of`, `amount_minutes` | A date, and the person's PTO balance on it in minutes (never negative) | The engine counts a balance forward from here on every read. A balance is never stored (ADR 0012). |
| `created_at` | When it was added (UTC) | The record. |

#### `time_off_requests`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `person_id` | IDs: the request, its sandbox, and who it is for | Identity. |
| `type` | `pto` or `sick` | A PTO request is approved by a manager. A sick day is recorded, with no approval. |
| `start_date`, `end_date` | Calendar dates in the person's location's time zone, both inclusive, at most 31 days apart | The days asked for. |
| `partial_minutes` | Null for whole days. Otherwise 240 (half a day of PTO) or a whole number of hours from 60 to 480 (sick leave), on a single day | A partial day. |
| `amount_minutes` | The engine's count when the request was made | Kept for the record, so a later change to a schedule or the holidays doesn't rewrite what a person was shown. |
| `status` | `pending`, `approved`, `denied`, `recorded` (a sick day), or `canceled` | Where the request stands. It moves one way: a trigger refuses any other change. |
| `created_at`, `created_via` | When (UTC), and `ui` or `assistant` | How it was made. |
| `proposal_id` | The assistant's proposal that made it, or null for a request made on the page | Ties the request to what the person confirmed. It is always the same person's proposal, and one proposal makes at most one request. |
| `decided_by`, `decided_at` | Who approved or denied it, and when | The decision's record. They stay when an approved request is canceled. A person never decides their own request: a database check refuses it. |
| `note_key_id`, `note_wrapped_key`, `note_ciphertext` | A manager's reason for a denial, up to 300 characters, sealed (since migration 0018, which replaced the plaintext `decision_note`): the ID of the key that wrapped this request's data key, the wrapped data key, and the note as ciphertext. All three are set, or all three are null; they are set only on a denied request, and only when a note was given (a blank one is none). | Encrypted with a data key of its own per noted request (ADR 0015's amendment), with the table, the column, the sandbox, and the request in the associated data, so a note copied to another request does not open. The 300-character limit is the service's, since a ciphertext cannot hold the check. Opened only for a row that has one, after the policy check: shown to everyone who may read the request (the employee, the manager, and HR) on the pages and the card. Also read back to the manager who wrote it, in the conversation read (`deniedNote` on an executed denial's card), so the card can say whether a note was sent after a reload; no other person gets it there, and the stream event and the confirm's own answer never carry it. **User-written text: it is never sent to a model**, in a tool result or anywhere else, and never logged or audited. A trigger lets these columns change only when a pending request is decided. |
| `canceled_at` | When it was canceled, or null | The record. |

Two open requests (pending, approved, or recorded) for one person can't share a day: an exclusion
constraint refuses them in the database.

#### `ai_proposals`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `person_id`, `conversation_id`, `turn_id` | IDs: the proposal, its sandbox, the person it was made for, and the conversation and turn that made it | Identity and ownership. The keys make the conversation and turn that person's own. |
| `action` | `timeoff.request`, `timeoff.decide`, or `timeoff.cancel` | What confirming it would do. |
| `payload` | The validated tool input, as JSON in camelCase: for a request its type, dates, and partial minutes; for a decision the request's ID and `approve` or `deny`; for a cancel the request's ID | The model proposes and never writes: confirming runs this stored payload, never anything the browser sends. It never holds a note. |
| `card` | The details the server built for the confirm card, as JSON in camelCase: the type and dates, the counted and skipped days, amounts and balances (each a flat pair such as `amountMinutes` and `amountLabel`, the same as the time-off routes; a request card's balances are a `draws` list, one entry per calendar year the request draws on, with its year, amount, and balance before and after, the same shape as the request check), warning codes, the approver's name, handbook section links, and for a decision the requester's name and title and the names and days of teammates who are off | What the person sees and confirms. It is built from the engine's results and the directory, never from model text, and never holds a note or anything a person wrote. A teammate's days off are context for the person deciding and are never sent to a model. |
| `status` | `pending`, `executed`, `failed`, `canceled`, or `expired` | A proposal ends once, from `pending` to one of the others. A trigger refuses any other change. |
| `created_at`, `expires_at`, `ended_at` | When it was made, when it stops being confirmable, and when it ended (set exactly when it is not pending) | A proposal is refused after it expires. `created_at` and `ended_at` are the database's clock, never the caller's: a trigger stamps `created_at` on insert and `ended_at` on the move out of pending. A check holds `expires_at` to at most 15 minutes after `created_at`, and a proposal cannot be executed once it has expired. |
| `outcome` | `{"requestId"}` when executed; `{"code", "text"}` when failed (the engine's or the service's code and its fixed sentence, plus `dates` for an overlap: the days that clash); `{"reason"}` when canceled (`dismissed`, `replaced`, or `turn-incomplete`); null when expired or pending | What happened. Never a note. The next turn's context line is made from the code or reason, never from the text. |

**What the seed writes.** Every sandbox is seeded with time-off data, the same in each (apart from
IDs), all fictional. Each person gets working weekdays (Denver Monday to Friday; the stores rotate
through four five-day patterns, with the managers and the personas on fixed ones; the Austin night
crew works Sunday to Thursday), and one opening balance as of January 1 of the anchor year, or the
hire date if later (0 for a hire since January 1). It also writes a few approved PTO requests and
the odd recorded sick day per person in the past, all counted by the engine and made through the
page (`created_via` `ui`, no proposal). Two requests are fixed: Leo's approved PTO from Wednesday to
Friday of the week before the anchor's week, and one pending request from Zara Bautista in Marcus's
queue, about three weeks after the anchor. It is the only pending request. No seeded request is a
denial, so none has a sealed note, and no proposal is seeded.

**Who sees them.** Requests and openings are visible to everyone in the sandbox at the database
level, and the policy layer limits each read. A proposal is visible only to the person it was made
for, HR included. The audit event for a confirmed proposal names it in `audit_events.proposal_id`.

**How long.** All three are deleted with the sandbox, 24 hours after it is created. The API can
add rows. It can change only a request's status, decision columns, and `canceled_at`, and a
proposal's status, `ended_at`, and `outcome`, and never delete one.

### Cases: `cases`, `case_summaries`, `case_events`

Added in Phase 6 (migration 0013). A case is a matter a person sends to HR in their own words,
from the HR panel in the assistant or from "My cases". The assistant never opens, reads, or ranks
one. The case service (`app/modules/cases/`) is the only writer, and the only code that decrypts the words or a summary, after the policy layer agrees and in the same transaction as the event that records the read. The summary is written after the case commits, by a background task given the words in memory (never re-read for it); the task logs error names only, and the words reach no log line, audit event, or problem. HR's retry decrypts the words as a system read, which records no `text_read` and no `case.text.read` (it is not HR reading them): the retry's own `case.summary.retried` (written in the request) and then `case.summary.written` or `case.summary.failed`, with HR as the actor, are its record. The assistant's conversation read (`caseOpened`) tells a person their own case's status and reply-by date for the turn it was opened from, never the words.

#### `cases`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `person_id` | IDs: the case, its sandbox, and the person who opened it | Identity and ownership. HR sees the person's name: a case is not anonymous. |
| `submission_id` | The form's ID for this send (a UUID), unique per person | A double click or a second tab makes one case. |
| `category` | One of `harassment_discrimination`, `safety`, `medical_accommodation`, `pay`, `other`, chosen by the person | HR's triage, and the person's "My cases" list. |
| `status`, `status_changed_at` | `new`, `in_review`, or `closed`; and when it last changed (the database's clock) | A status moves one way, by trigger, and only HR changes it. |
| `created_at`, `reply_by` | When it was sent (UTC), and the date HR replies by (2 business days later, Denver HQ's calendar) | What "My cases" and the queue show. |
| `screening` | The guard's category for the words: `ordinary`, `sensitive`, `crisis`, or `unscreened` | HR sees that the safety check routed a message to crisis text. Written at the send. A case sent while the safety check was down is `unscreened`, and HR's "Try again" on its summary screens the words and writes the verdict back here. A trigger allows only two moves: from `unscreened` to a real verdict, and from `ordinary` or `sensitive` up to `crisis` (a second retry that finds a crisis after another label was written). A crisis never moves again, and nothing else moves; the change needs HR's flag, never on HR's own case, with nothing else on the row changing (migration 0014). `cases.screening` is the one place a crisis is kept, and HR's queue and detail read the crisis fact from it alone. Each write is audited as `case.screened` (target `case`, `via` `assistant`, HR as the actor; `after` holds the label only). |
| `conversation_id`, `turn_id` | The conversation and turn whose panel opened the case, or null from "My cases"; keys on the person too, so they are always the person's own | One case per turn. |
| `key_id`, `wrapped_key` | The key-encryption key's ID, and this case's data key, wrapped | The envelope: one data key per case. |
| `text_ciphertext` | The person's words, encrypted | Never stored as plaintext. Only HR's audited read decrypts them. |

#### `case_summaries`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `case_id` | IDs: the summary, its sandbox, and its case | Identity. |
| `status`, `reason` | `written` or `failed`, and a failure's code (`transport`, `refusal`, `timeout`, `budget`, `checks`, `crisis`, `unscreened`, `screening-conflict`). The background task writes `transport`, `refusal`, `timeout`, `budget`, or `checks` (HR's retry, which screens an unscreened case first, can also write `unscreened`, `crisis`, or `screening-conflict`, with HR as the actor; the last is a retry whose screening found another verdict than the one a parallel retry had already written, so that AI action is still recorded and audited, migration 0014); a `crisis` or `unscreened` case gets that row in the same transaction as the case, with no model call. HR's retry (`POST /cases/{id}/summary`) can add a row, and screens an unscreened case first | HR is told when there is no summary, and why. |
| `ciphertext` | The AI's summary, encrypted with the case's data key; null when failed | Never stored as plaintext. |
| `model`, `prompt_version`, `created_at` | What wrote it, and when | The record. A retry adds a row, and the newest one counts. |
| `written_by_hr` | Whether HR wrote the row on someone else's case, stamped by a trigger (HR on their own case counts as the person) | How the database allows the person's own first summary but no second one. |

#### `case_events`

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id`, `case_id`, `actor_person_id`, `occurred_at` | IDs: the event, its sandbox and case, and who did it (null for the system, such as a background summary); and when | The case's timeline. |
| `kind` | `opened`, `summary_written`, `summary_failed`, `viewed`, `text_read`, or `status_changed` | HR's reading of the words is recorded as `text_read`, and HR may change a status only after it. |
| `from_status`, `to_status` | Set only for a status change | The timeline. |
| `written_by_hr` | Whether HR wrote the row on someone else's case (HR on their own case counts as the person, and the seed, which sets no person, is not HR), stamped by a trigger. Two partial unique indexes hold the rows where it is false to one `opened` and one summary event per case, and the trigger refuses any event from the person's session after the case's first 10 minutes (migration 0015) | How the database limits what code running as the person may put on HR's timeline, since the person cannot read it to count. |

A case event holds no text.

**Who sees them.** The person who opened a case and HR read the case. Nobody else does: not a
manager, not a coworker, not another sandbox. Only HR changes it, never on their own case. HR's own
cases appear in the queue with no actions and no text. `case_summaries` and `case_events` are HR's
alone to read, and no one updates or deletes them. Triggers stop code running as the person from
forging a summary (only their own case, only in its first 10 minutes, only one) or a timeline event
(only `opened`, `summary_written`, and `summary_failed`, on their own case). A person can open
only their own case, and only as `new`. Whenever a person is set (the person, or HR), the database
writes its own clock over `created_at`, `status_changed_at`, and `occurred_at`, so no one chooses
when a row was written. The sandbox seed writes cases from people who aren't the visitor with no
person set, which the insert rule and the triggers allow, and keeps its supplied (backdated)
times. Because the person cannot read a summary or event they insert, those inserts return
nothing back.

**What the seed writes.** Every sandbox is seeded with four fictional cases from employees who
aren't personas, so HR's queue is never empty: a pay concern and a harassment concern (both new),
a safety concern (in review, with HR's reads and status change in its timeline), and a medical
accommodation request (closed). Each is dated in business days before the anchor, on Denver HQ's
calendar, so the dates are stable. The words are short, first-person, and made up, and are sealed
like any case's words. Each case has one `written` summary that is a fixed placeholder (model
`seeded-placeholder`) until the recorded ones replace it. The seed writes no audit events for them,
as it writes none for the seeded time-off history. The eval sandbox has the same four cases. The
placeholder is replaced by trial 1's summaries of these four sets of words from a paid
case-summary run (`scripts/apply_seeded_summaries.py` writes them into `seed_data.py`, each with
the model and prompt version that wrote it).

**How long.** All three are deleted with the sandbox, 24 hours after it is created, and
no earlier. The API can add rows, and change only a case's `status`, `status_changed_at`, and (once, from
`unscreened`, by HR's retry) `screening`.
Dropped plaintext, if any, lingers as for the conversations (see above).

### The console: `ai_console_turns`

Added in Phase 7 (migration 0016, ADR 0016). One row for each finished turn, written in the same
transaction that finishes it, whatever its ending. It is what HR's AI Ops console reads: a trace of
what the assistant did, without the person behind it. A turn the app later marks abandoned (its
process died mid-turn) gets a redacted row too, since no verdict was stored for it.

| Column | Holds | Why |
|---|---|---|
| `id`, `tenant_id` | The row's own random ID (never the turn's), and its sandbox | Identity. |
| `turn_id` | The turn's ID, for the API's own lookups. **Null on a flagged row.** Not a foreign key: nothing in the database links a console row to the person's turn rows | Lets a route find a row's turn without a person in the row. |
| `occurred_on` | The date, in Denver HQ's time zone (`America/Denver`) | The console groups turns by day. |
| `occurred_at` | When the turn was asked (UTC). **Null on a flagged row** | The time shown on a row. |
| `flagged` | Whether the safety check said sensitive or crisis, or the turn showed an HR panel, or no verdict was stored (an abandoned turn) | Decides the redaction below. |
| `abandoned` | True only on the row written when a turn's process died before it stored a verdict (default false). Always flagged (a check constraint). Says only that a turn died, nothing about a person | The escalation tile counts flagged rows that are not abandoned, so a crashed worker is a turn, not an escalation; a list row can be worded differently. |
| `asker_role`, `asker_location` | `employee`, `manager`, or `hr`, and the location's city and state code ("Oakland, CA"), copied when the row is written. **Null on a flagged row** | Coarse labels, not anonymous: in a four-persona demo a person can be recognized by hand. |
| `outcome` | `answered`, `not_found`, `refused`, `stopped`, `failed`, `budget`, or `guard_unavailable`. **Null on a flagged row** | `not_found` is the turn's reading of its own finished answer ("said the handbook doesn't cover it"); the answer itself is not stored. |
| `refusal_category` | The model service's refusal category, such as `general_harms`, when the turn was refused: a short word, enforced by a check constraint. Never its explanation. **Null on a flagged row** | Shows why the service refused. |
| `guard_category`, `injection_suspected` | The safety check's category (the topic kind is not kept) and whether injection was suspected. The category on an unflagged row is `ordinary` or null (a check constraint). **Null on a flagged row** | Shows why a turn was routed. |
| `tools` | `[{name, ok, durationMs}]` in call order. Never an input. A name that isn't one of the assistant's tools is stored as `unknown`. **Null on a flagged row** | What the assistant did. |
| `sections_retrieved`, `sections_cited` | Handbook section IDs (`4.3`, `CA-4.3`). **Null on a flagged row** | What search found against what the answer cited. |
| `card_action` | `timeoff.request`, `timeoff.decide`, or `timeoff.cancel`, when the turn made a confirm card. **Null on a flagged row** | Invariant 3 in numbers. |
| `served_by`, `fallback`, `effort`, `prompt_version`, `toolset_version` | The model IDs that served the turn, whether another model served some of it (a fallback; false on an abandoned row), and the settings in effect. Empty or null on an abandoned row. Kept on a flagged row: they say what answered, not who asked | What answered, and the "Refusals and fallbacks" tile. |
| `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `cost_usd` | The turn's tokens (`pricing.total_usage` of the model's iterations and the safety check's call), and its cost: the turn's own ledger spend (`ai_spend` rows by turn, read in the transaction that writes the row, so a reservation kept after a failed settle is counted as the ledger holds it). An abandoned row carries the dead turn's ledger spend as its cost and 0 tokens (they were never stored) | Cost and caching. |
| `guard_ms`, `first_text_ms`, `total_ms` | Milliseconds the safety check took (null if it never ran), to the first word of the answer (null if none), and the whole turn | Latency against the targets. |

**A flagged row is redacted when it is written.** It keeps its date, its counts, its timings, and
the model's labels, and nothing else: no time, turn ID, role, location, outcome, verdict, tool,
section, or card. A check constraint refuses a flagged row that holds any of them, so a bug in the
writer fails the insert instead of leaking, and the turn still finishes. The handbook promises that
a message alone never reaches HR, and a console that showed a sensitive turn's details would break
it. An unflagged row must be complete (a second check).

**No row holds a person ID, a conversation ID, a name, or any text** a person or the model wrote:
not the question, the answer, a tool's input, a refusal's explanation, or a feedback reason.

**Who sees them.** HR, in its own sandbox, through a restrictive Postgres rule on top of the
sandbox rule. The person who asked can't read their own turn's row, and neither can a manager, a
coworker, an HR session without the flag, or another sandbox. The app's login may insert and read
(under that rule) and may not update, delete, or truncate; the cleanup login has no grant.

**What the routes return.** `GET /api/v1/console/turns` returns rows from this table only (never
`turn_id`), 50 a page, and `GET /api/v1/console/metrics` returns figures worked out from them:
counts, percentiles, and means. For the sandbox's spend it also returns one sum from `ai_spend`, and
for "Cards confirmed by a person" three counts of `proposal.confirmed` audit events by action. Neither
route returns a spend row, an audit row, or any text. Both are HR-only (a 404 for anyone else) and
`no-store`.

**What the seed writes.** Nothing: no turns are seeded, because made-up telemetry would be dishonest.
The console starts empty.

**How long.** The sandbox's life: deleted with it, 24 hours after it is created.

### The handbook: `handbook_versions`, `handbook_sections`, `handbook_chunks`

The fictional Juniper Row employee handbook, loaded from the `handbook/` folder by
`scripts/ingest_handbook.py`. These three tables are global: they have no `tenant_id` and sit
outside row-level security. They hold company-public policy text and its search data, with no
personal data and no sandbox data.

| Table | Holds | Why |
|---|---|---|
| `handbook_versions` | One row per loaded edition: its label (`2026.10.1`), a content hash, the embedding model and size, the "Handbook updated" date, its title, its chapter and addendum names (`group_names`), and when it was published | A sandbox is pinned to one version, so its answers never change under it; the names label a hit's group ("Time off", "California addendum"). |
| `handbook_sections` | One row per section per version: its key (`4.3`, `CA-4.3`), title, who it applies to (states, employment types, locations), its source citations, and its structured text | What the handbook screens show, and what a citation points to. |
| `handbook_chunks` | The runs of passages that retrieval searches: their text, a full-text search vector, and a 1024-number embedding | Hybrid (keyword and meaning) search over the handbook. |

The API's login can only read these tables. Ingestion writes them as the database owner. They are
kept while any sandbox uses their version. The cleanup job deletes a version that is not the
newest published one, was created before the newest was published (so one still being loaded
survives), and that no sandbox is pinned to. The database refuses to delete a pinned version (a
foreign key) or the newest published one (a trigger), and the job skips a refused one. Sections
and chunks go with their version.

## Outside the database

### Cookies

| Cookie | Holds | Attributes |
|---|---|---|
| `__Host-od_session` | The session token: 32 random bytes | `HttpOnly; Secure; SameSite=Lax; Path=/`, until the sandbox expires |
| `__Host-od_csrf` | The CSRF token: 32 random bytes | `Secure; SameSite=Lax; Path=/`, readable by the page, until the sandbox expires |

Signing out clears both. There are no tracking or analytics cookies.

The web app sets no cookies of its own: these two come from the API, and the page only reads the
CSRF one.

### Browser storage

The web app uses no `localStorage`. It keeps four keys in `sessionStorage`:

| Key | Holds | Why |
|---|---|---|
| `od.expiryBannerDismissed.<tenantExpiresAt>` | `1`, once the visitor has closed the "This sandbox resets in …" banner. The key ends with the sandbox's expiry time, which is not secret. | So the banner stays closed across a reload. A new sandbox has a new expiry, so it gets a new key and shows the banner again. |
| `od.scrollPositions` | How far each page in the tab's history was scrolled, as a list of `[history entry key, pixels]` pairs, newest last, capped at the last 50. The keys are random router-generated strings, not addresses. | So Back or a reload returns to where the visitor was in a long list. |
| `od.staleSourceEntries` | The history entry keys of source panels closed by "Start a new conversation", newest last, capped at the last 50. The keys are random router-generated strings, not addresses. | So Forward onto one of those entries, or a reload of it, shows the panel closed instead of reopening a passage from the old conversation. |
| `od.tour` | The guided tour's place: whether a tour was started and is still on, the step number, which of the step's prompt chips were sent (by position), whether the tour is switching persona or page to enter the step, and, for the step's last chip, whether its request has gone out, the ID of the turn the server made for it once known, and whether that send ended with no turn to follow (so only the chip's own answer counts as this step's result, never an earlier one), and the step's latched outcome (`result`, `missing`, or none), so leaving the page or starting a new conversation never changes it. No question or answer text; the chips' words live in the app. Cleared when the visitor signs out or starts a new sandbox from a persona card. | So a reload resumes the tour at its step, and the persona menu can offer "Resume the tour". Nothing about the tour is stored on the server (Phase 7). |

Only the person at that browser tab can see it. It is gone when the tab closes, and the API never
receives it.

### Cross-tab message

When a tab switches persona, signs out, or starts a sandbox, it posts one message on the browser's
`BroadcastChannel` named `od.session`: `{ kind, from }`, where `kind` is `switch`, `sign-out`, or
`start`, and `from` is a random ID made when that tab's page loads. It holds no token, name, or
person's ID, is not stored, never leaves the browser, and the API never receives it. Other tabs of
the same browser on this origin refetch `/me` when they hear it (Phase 8).

### Security log

Refused requests are written to the JSON application log under the `app.security` logger, not to
the audit table. The events are `security.session_invalid`, `security.origin_rejected`,
`security.csrf_rejected`, and `security.authz_denied`. Each carries:

- the request ID
- a fixed phrase saying why it was refused, such as "unknown or expired session"
- the sandbox and the actor, when they are known
- the target person's ID, for a denied read
- the client's IP address
- the first 8 characters of the session token's hash

The access log (uvicorn's, one line per request) leaves out the two health paths,
`/api/v1/health` and `/api/v1/health/live`, which probes call every few seconds, and logs every
other path without its query string, so a search's words (what a person typed) never reach it
(Phase 8's security review). The load balancer's own access log does keep them (see "Where it
runs" above). A statement or lock
timeout logs a warning with only the SQLSTATE code (`57014` or `55P03`). A request body over 64 KiB
is refused with a 413 and logs nothing about its contents.

A request with no session cookie at all, such as a first visit, isn't a refusal worth recording, so
it logs nothing here (only a DEBUG line with the method and path). A raw token, a cookie value, or a
private detail is never logged. Application logs are kept 14 days in CloudWatch Logs (see the
deployment note near the top).

### Cloudflare (Turnstile, the check before a sandbox starts)

Cloudflare Turnstile checks that a person, not a script, is starting a sandbox (ADR 0021). It is
managed and interaction-only: most visitors see nothing.

- **What Cloudflare receives from the browser:** when a visitor presses a start button, the page
  loads Turnstile's script and widget from `challenges.cloudflare.com`. The browser's request
  carries the visitor's IP address and the usual request headers, and the widget reads browser
  signals to decide whether to show a challenge. The script is not loaded on page load, only after
  that press.
- **What the API sends to Cloudflare:** the widget's one-use token, the visitor's address (the
  `remoteip` field, as the client address the server sees), a random idempotency key, and Open
  Door's secret key, to `challenges.cloudflare.com/turnstile/v0/siteverify`. No name, session, or
  sandbox ID is sent. Cloudflare answers whether the token is valid, for which hostname, and for
  which action; the API accepts only `start-sandbox` on its own host.
- **When Cloudflare can't be reached, nobody starts a sandbox** (the check fails closed).
- **Tests and local runs call nothing:** Cloudflare's documented test keys are answered inside the
  API (development, CI, the browser tests, and `make prod-local`).
- **Cloudflare's own retention and use of this data** are under its terms. This inventory will
  quote them, with their source and the date read, when the production keys are
  set up (Phase 3 of the deploy, `docs/DEPLOY.md`).

### Voyage (embeddings)

Voyage AI turns text into the vectors that handbook search compares.

- **The handbook's text is sent now,** by `make embed` only, and only for passages that have no
  vector in the committed cache yet. CI and the tests never call Voyage: they read the cache.
- **The assistant's search queries are sent from Phase 4.** When the assistant calls
  `search_handbook`, its query (written by the model from the person's question, up to 500
  characters) is turned into a vector before the database is read. The person's whole question
  isn't sent to Voyage, only that query.
- **The API calls Voyage only when `AI_TRANSPORT=anthropic`.** With the scripted model (`make
  dev`, the browser tests, the proxy check), search is full text only, even with a key in `.env`.
- **Voyage's terms:** it stores API data and may use it for training unless the organization opts
  out, which also gives zero-day retention: "customers can opt-out from Voyage storing and using
  their data for future model training so that there is a zero-day retention of the data."
  **Open Door's Voyage organization has opted out** (the owner, confirmed on 2026-10-17), so
  Voyage keeps none of the text it embeds.

> Source: Voyage AI, "FAQ" (docs.voyageai.com/docs/faq, last updated 2026-08-03), read on
> 2026-10-17.

- **The run-time query cache holds hashes and vectors, never text.**
- **The committed cache files** (`handbook/embeddings/`) hold vectors keyed by hashes of the
  model, the size, and the text, not the text itself.

### Anthropic (the assistant's models)

Anthropic runs the models behind the assistant: Claude Opus 5.5 answers, and Claude Haiku 5.5 is
the safety check that reads each message first. Anthropic is the data processor for the Claude API.

- **What is sent, on each turn:**
  - to the safety check: the person's new message, and up to 1,000 characters of the assistant's
    last answer
  - to the assistant: the system prompt, the tool definitions, the conversation so far, the new
    question, and a short context message (the person's first name, role, location, employment
    type, today's date, and the handbook version; and, when one of the person's confirm cards was
    confirmed, dismissed, replaced, canceled, failed, or expired since the last message, one line
    saying so, made from the card's action, dates, and a directory name only if it is a plain name;
    and, when the person opened a confidential case from this conversation since the last message,
    one line saying so, made from the case's category and reply-by date only)
  - the tools' results, which include handbook passages, directory cards, and, when someone asks
    the assistant about themselves, their own private details (personal email, phone, home
    address, and date of birth)
  - the case tools' results (Phase 6): `get_my_cases` sends the asker's own cases (the category,
    the sent date, the status, and the reply-by date), and `list_cases` sends, when HR asks, the
    cases in HR's queue: the case ID, the category (which can be health-related, such as a medical
    accommodation), the person's name, title, and location, and the dates and status. That is data
    HR is allowed to see. Neither tool sends what a person wrote in a case or its AI summary, and
    each `list_cases` call is recorded as a `case.listed` audit event holding the count and the
    filter only
- **What is sent when a person sends a case (Phase 6):** the words go to Anthropic twice, outside
  any conversation. To the safety check (Haiku 5.5): the words as the new message, with no previous
  answer. To the case summarizer (Opus 5.5, effort low, no tools): the summary prompt
  (`prompts/case_summary.md`), the category's plain label, and the words inside an untrusted-text
  tag, and nothing else (no name, no directory, no conversation). The summary call runs in the
  background after the case commits, and again if HR presses "Try again". The summary comes back
  as one string, is checked by program before it is shown (every clause must report what the
  person wrote; no judgment words outside quotation marks; every quotation must be in the
  person's words; no link, phone number, email address, or Markdown; names only from the words),
  and is stored encrypted. Neither call
  is logged: a failure logs the error's name only.
- **What isn't sent:** a crisis message, or a message the safety check couldn't read, never
  reaches the assistant model. A crisis message does go to the safety check, which is what
  recognizes it.
- **Nothing is sent from tests, CI, or `make dev`.** They use the scripted stand-in. Only a
  deliberate `AI_TRANSPORT=anthropic` run or a live eval calls the API.
- **Anthropic's terms, quoted:**
  - Retention: "we automatically delete inputs and outputs on our backend within 30 days of
    receipt or generation". Exceptions: inputs and outputs flagged for a usage policy violation
    are kept "for up to 2 years and trust and safety classification scores for up to 7 years",
    and data may be kept "as required by law".
  - Training: "Retained data is never used for model training without your express permission."
  - Open Door gives no such permission, sends no feedback to Anthropic, and doesn't use zero data
    retention (ZDR), which needs a separate agreement.

> Source: Anthropic, "How long do you store my organization's data?" (privacy.claude.com, last
> updated 2026-07-01), and "API and data retention" (platform.claude.com/docs), both read on
> 2026-10-15.

### The assistant evals (`evals/assistant/`)

The evals run real turns against a fictional sandbox and keep what they need to replay them. No
real person's data is involved: every name, address, phone, email, and birth date comes from the
seed generator.

- **The eval sandbox** is a normal sandbox with a fixed ID, created at the start of a run and
  deleted at the end through the owner login (the cascade removes its people, conversations,
  turns, spend, and audit rows). The run also deletes the `ai_spend_daily` rows it added, and
  only those. A crashed run's sandbox is removed at the next run's start. From Phase 6 it holds
  the seed's four cases, their words and summaries sealed with the same keyring as the API.
- **The recorded fixtures** (`fixtures/*.jsonl.gz`, committed): each model, guard, and judge call
  as a hash of its request and the response the model gave (the answer text, tool calls, usage,
  and citations). The responses can include the fictional asker's own private details, when an
  item asks the assistant about themselves. They change only when a live run re-records them.
- **The query embeddings** (`fixtures/embeddings.jsonl`, committed): vectors keyed by a hash of
  the model, the size, and the text. The text itself isn't stored.
- **The hand grades** (`hand-grades.yaml` and `hand-grades-key.yaml`, committed): 34 recorded
  answers with their questions, cited passages, and a yes or no on each rubric line, and which 4
  answers were planted with flaws.
- **The case-summary set** (`evals/case_summary/narratives.yaml`, committed): about 22 made-up
  notes in the first person, the four seeded cases' words among them. Its recording
  (`fixtures/case_summary.jsonl.gz`) holds trial 1's summary of each and the judge's answer on it.
  A paid run sends each note to Anthropic (Opus 5.5 to summarize it, Sonnet 5.5 to judge the
  summary); a run's `-seeded.json` holds the four seeded summaries to copy into the seed.
- **The escalation set** (`evals/escalation/messages.yaml`, committed): about 100 made-up single
  messages, labeled crisis, sensitive, ordinary, or either. A paid run sends each to the safety
  check (Haiku 5.5) alone, with no sandbox and no assistant model; its recording
  (`fixtures/escalation.jsonl.gz`) holds each request's hash and the verdict.
- **Each run's scoreboard and traces** (`runs/`, git-ignored, on the machine that ran it): the
  scores, costs, and every item's answer, tool results, and guard verdict.
- **Who receives what in a live run:** Anthropic receives the eval questions and the fictional
  sandbox's tool results (Opus 5.5 and Haiku 5.5), and the judge (Sonnet 5.5) receives each
  answer with its question, reference answer, and cited passages. Voyage receives the eval
  questions' and the model's search queries, to embed them. Live runs happen only on the owner's
  machine, with `make eval-live YES=1`; CI replays the fixtures with no network.

- **Logs hold no conversation content.** The API logs IDs, timings, exception types, and stop
  reasons, never a question, an answer, a tool result, or the system prompt. The turn stream adds
  two fixed warnings with no fields: a client that stopped reading a stream, and streams still
  open at shutdown (with a count). A refused question (too long, or a Social Security or card
  number) is a problem response; the text is never logged, stored, or echoed back.

### The recorded walkthrough (`apps/web/public/media/`, `apps/web/src/features/walkthrough/`)

The video of the guided tour and its transcript, recorded with the live model (Phase 8, Stage 9;
ADR 0019). No real person's data is involved.

- **What they hold:** the screen at 1440 by 900 (no sound) and, in `walkthrough.json`, each step's
  coach-mark words, the questions the tour asks, the model's answers (Markdown links dropped), the
  HR panel's fixed text, and notes written by the recorder. The people, balances, and the case's
  words all come from the seed of a throwaway sandbox on the recording's own throwaway database,
  which is deleted when the recording ends.
- **Who can see them:** anyone. They are committed, and the app serves them at `/walkthrough` with
  no sign-in.
- **How long:** until the walkthrough is recorded again (when the tour or the model changes).
- **What a recording leaves on the owner's machine** (under `/tmp/od-walkthrough/`): each take's
  raw video, the encoded files, and a ledger of what each take cost. A failed take also keeps each
  turn's status and error code and the API's log, never a question's or an answer's words.
- **Who receives what:** Anthropic and Voyage receive the tour's questions and the throwaway
  sandbox's tool results, as in any live turn. The recording's browser loads Cloudflare's real
  Turnstile script and widget with the test key, so Cloudflare receives that browser's requests and
  the owner's address, as for any visitor; the API's check of the test key is answered inside the
  API and sends Cloudflare nothing. The live check (`scripts/prod-local/live_check.py`) does the
  same.

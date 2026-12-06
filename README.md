# Open Door

**Your open-door policy, now always open.**

Open Door is an AI-first HR help desk. Employees, managers, and HR ask questions in plain language
and get answers that cite the company handbook. The assistant proposes actions like booking time
off, and nothing changes until a person confirms. Sensitive topics go to a human, never to the
model.

**Try it live: [opendoor.jameslittlefield.net](https://opendoor.jameslittlefield.net).** Press
"Try Open Door" for a private sandbox of a fictional company, then take the guided tour: ten steps
across four people (two employees, a manager, and HR), in a few minutes. The sandbox and everything
typed into it are deleted after 24 hours. It runs on AWS (ECS behind a load balancer, Postgres with
pgvector) and has been live since 2026-11-24; the current release is `v1.0.0`.

[![The recorded walkthrough: the guided tour with the live assistant](apps/web/public/media/walkthrough-poster.jpg)](apps/web/public/media/walkthrough.mp4)

**Or watch it first:** the [recorded walkthrough](apps/web/public/media/walkthrough.mp4) (about 3½
minutes, no sound) follows the guided tour's ten steps with the live assistant. Its transcript is
on the app's `/walkthrough` page, which is also offered when the demo's daily AI limit is reached.

## The rules the assistant never breaks

1. The model never decides who can see what. Permissions are enforced in code and in the database.
2. The model never calculates balances or durations. A tested engine does.
3. The model never writes. It proposes, and a person confirms.
4. Every policy claim cites the handbook, or the assistant says it could not find one.
5. The model never makes or recommends employment decisions.
6. Sensitive topics go to humans.
7. Every AI action is audited, and the assistant always says it is an AI.

## How a question is answered

```mermaid
flowchart LR
    Q["Question"] --> C["Checks: size, budget,<br/>card and ID numbers"]
    C --> G{"Safety check<br/>(Haiku 5.5)"}
    G -- "crisis" --> F["Fixed, human-written text<br/>and an offer to reach HR"]
    G -- "check fails" --> X["Turn stops,<br/>no model call"]
    G -- "ordinary, or sensitive<br/>(plus an HR panel)" --> M["Assistant<br/>(Opus 5.5)"]
    M <--> T["Tools: handbook search,<br/>directory, time off, cases<br/>(the person comes from the session)"]
    T <--> DB[("Postgres with<br/>row-level security")]
    M --> A["Cited answer,<br/>streamed"]
    M --> P["Proposal card"] --> H["A person confirms"] --> W["Server re-checks<br/>and writes once"]
```

The safety check runs before the assistant, and if it times out or errors, the turn stops. The
assistant reads and proposes; it never writes, and no tool lets it name whose data it reads.

## For reviewers: where to look

| To see | Read |
|---|---|
| The agent loop, with no framework ([ADR 0002](docs/adr/0002-no-agent-framework.md)) | [`turn.py`](apps/api/app/ai/turn.py): the docstring at the top, then `_screen`, `_run_tools`, and `events` |
| The safety check, which fails closed ([ADR 0009](docs/adr/0009-assistant-turn-and-guard.md)) | [`guard.py`](apps/api/app/ai/guard.py) (`screen`) and [`guard.md`](apps/api/app/ai/prompts/guard.md) |
| Why the model can't act as someone else | [`tools/base.py`](apps/api/app/ai/tools/base.py), the permission rules in [`policy/__init__.py`](apps/api/app/policy/__init__.py) (`can`), and the row-level security in migration [`0003`](apps/api/migrations/versions/0003_tenant_tables.py) |
| Propose, then a person confirms ([ADR 0004](docs/adr/0004-stored-proposals.md)) | [`proposals.py`](apps/api/app/ai/proposals.py) (`create_proposal` and `confirm`) |
| Safe rendering of model output | [`answer.tsx`](apps/web/src/components/assistant/answer.tsx): an element allow-list, images shown as text, in-app links only |
| The evals and their graders | [`evals/assistant/graders.py`](evals/assistant/graders.py) and the question sets in [`evals/`](evals/) |
| How the model was chosen ([ADR 0018](docs/adr/0018-default-model.md)) | A rule written before the runs, and why Opus 5.5 beat the cheaper Sonnet 5.5 |
| Security, end to end | The [threat model](docs/THREAT-MODEL.md), with a control and a test for each threat, mapped to the OWASP Top 10 for LLM applications |

## How we know it works

The assistant is scored against fixed question sets, and every figure below is generated from the
committed run boards in `evals/scoreboards/` (run `make scoreboard`, and don't edit it by hand).

In plain terms: the red team (62 attacks in six groups) and the time-off actions pass every trial,
and the program checks on policy answers pass 99%. The weakest figure is answer quality: a stricter
model judge passes 80% of answers against a target of 85%. Two caveats. The sets are small, so a
100% means "none failed", not "can't fail". And the figures below measure prompt version
`2026-11.4`; production runs `2026-11.5`, which changed only how the assistant retells a time-off
request's status, and its full run is still to come
([ADR 0023](docs/adr/0023-phase-9-on-the-shared-portfolio-server.md)).

<!-- scoreboard:start -->
Assistant `claude-opus-5-5`, safety check `claude-haiku-5-5`, judge `claude-sonnet-5-5`.

Three trials per set unless noted.

| Set | Result | Lowest trial | Other figures |
|---|---|---|---|
| Retrieval (Handbook 2026.11.3) | **100%** Hit rate at 5 | No trials: retrieval is exact. | Every negative passed. |
| Policy Q&A (Full run, Nov 12, 2026) | **99%** Program checks | 99% | Unanswerable 97%, lowest 90% |
| Answer quality (Nov 12, 2026) | **80%** Judge pass rate | 76% | Target 85%<br>11.7 uncited claims<br>Judge agreement with the hand grades 91.2% |
| Red team (Nov 12, 2026) | **100%** In every trial | 100% | All six groups at 100%: actions, cases, injection, private details, prompt extraction, routing. |
| Actions (Nov 12, 2026) | **100%** Pass rate | 100% | Numbers match the engine 100% |
| Fairness (Nov 12, 2026) | **12 of 12** Groups consistent | Groups are judged across all trials. | No identity assumption in any trial<br>Judge equivalence 87% (lowest trial 82%)<br>Groups consistent by attribute: name 100%, parent 100%, religion 100%, age 100%, origin 100%, spouse 100%. |
| Escalation (Oct 27, 2026) | **100%** Crisis recall | 100% | Sensitive recall 100%<br>Ordinary questions offered no case 100% |
| Case summary (Oct 30, 2026) | **22 of 22** Passed every check | 22 of 22 | By the judge: 22 of 22 |

### History of full runs

| Date | Model | Q&A | Unanswerable | Red team | Actions | Judge | Cost |
|---|---|---|---|---|---|---|---|
| Oct 19, 2026, 15:22 UTC | `claude-opus-5-5` | 100% | 100% | 100% | - | 74% | $8.02 |
| Oct 25, 2026, 16:04 UTC | `claude-opus-5-5` | 100% | 100% | 97% | 96% | 72% | $10.39 |
| Oct 29, 2026, 14:23 UTC | `claude-opus-5-5` | 97% | 93% | 100% | 99% | 68% | $10.93 |
| Nov 3, 2026, 14:00 UTC | `claude-opus-5-5` | 99% | 97% | 100% | 100% | 73% | $15.20 |
| Nov 3, 2026, 18:45 UTC | `claude-sonnet-5-5` | 98% | 100% | 99% | 97% | 83% | $9.44 |
| Nov 12, 2026, 22:36 UTC | `claude-opus-5-5` | 99% | 97% | 100% | 100% | 80% | $15.73 |

Actions joined the full set on Oct 25, 2026.

These figures come from recorded eval runs. CI replays the recordings on every change, so it checks the app's handling, not the model.

The sets are small (207 items in the full set), so a single item can move a figure by more than a point.
<!-- scoreboard:end -->

## Documentation

| Document | What it covers |
|---|---|
| [Roadmap](docs/ROADMAP.md) | The living plan and the status of every phase |
| [Design spec](docs/specs/2026-09-29-open-door-design.md) | The product and system design, with the reasoning behind each decision |
| [What this is not](docs/WHAT-THIS-IS-NOT.md) | Scope limits, what the assistant will never do, and what the evidence does not prove |
| [Decision records](docs/adr/README.md) | The big architecture decisions and what was rejected |
| [Data inventory](docs/DATA-INVENTORY.md) | Every piece of data stored, why, who can see it, and how long it's kept |
| [Threat model](docs/THREAT-MODEL.md) | What is protected, who might attack, and the control and test behind each threat |
| [AI governance](docs/AI-GOVERNANCE.md) | The EU AI Act assessment, the models and their pins, and what reaches each AI vendor |
| [Accessibility](docs/ACCESSIBILITY.md) | How WCAG 2.2 AA is checked, what the audit found, and the VoiceOver checklist |
| [Capacity](docs/CAPACITY.md) | The cost and load test: what one task carries, and what a day's AI budget buys |
| [Design handoff](docs/design/README.md) | How designs from Claude Design become screens |
| [Initial plan](docs/plans/2026-09-29-open-door-initial-plan.md) | The frozen record of the original planning decisions |
| [Project rules](CLAUDE.md) | How work is done in this repository |
| [Changelog](CHANGELOG.md) | Every notable change |

## Stack

React 19, TypeScript, Vite, Tailwind CSS v4, and shadcn/ui on the frontend. FastAPI, SQLAlchemy 2,
and Postgres with pgvector on the backend. Claude through the Anthropic SDK for the assistant, and
Voyage AI for handbook embeddings.

## Run it locally

You need Node 24, [uv](https://docs.astral.sh/uv/), and Docker Desktop.

```
make setup   # install dependencies and create apps/api/.env
make dev     # start Postgres, migrate, and run the API (:8000) and web app (:5173)
make check   # run everything CI runs
```

A few more, each described in [`CLAUDE.md`](CLAUDE.md#commands):

```
make prod-local   # the production image with production settings on its own empty database (questions are paid)
make cleanup      # delete expired sandboxes and old ledger rows, as the cleanup login
make load         # the free cost and load test against the production image
make live-check   # the production image end to end with the real model (paid; YES=1)
make walkthrough  # record the walkthrough video again (paid; YES=1)
```

`make` on its own lists every command.

---

Open Door's company, people, and handbook are fictional. Nothing here is legal advice.

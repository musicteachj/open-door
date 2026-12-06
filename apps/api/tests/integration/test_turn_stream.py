"""The turn stream: the checks that refuse before it opens, and the events, headers, and heartbeat
of one that does.

The sync test client reads a whole response before returning, which is right for these. The tests
that need a client to disconnect, a write to stall, or two requests to overlap are in
`test_turn_stream_connection.py`, which drives the ASGI app directly.
"""

import contextlib
import json
import logging
from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.ai.admission import HISTORY_REFUSE_TOKENS
from app.ai.conversations import Pins, create_conversation
from app.ai.fixed_texts import (
    BUDGET_CONVERSATION_TEXT,
    BUDGET_DAILY_TEXT,
    BUDGET_SANDBOX_TEXT,
    PERSONAL_DATA_TEXT,
    STILL_ANSWERING_TEXT,
    TOO_MANY_RUNNING_TEXT,
)
from app.ai.prompts.versions import TOOLSET_VERSION
from app.ai.scripted import DECLINE_TEXT, NOT_FOUND_TEXT, WORKING_NOTE_TEXT, ScriptedTransport
from app.ai.turn import ConversationNotFound
from app.db.models import AiConversation, AiMessage, AiSpend, AiTurn, HandbookVersion
from app.db.tenancy import TenantContext, tenant_session
from app.modules.assistant.routes import MAX_RUNNING_TURNS
from app.modules.assistant.sse import StreamTracker
from app.modules.handbook.search import pinned_version_id
from app.modules.identity.actor import load_actor
from tests.integration.conftest import (
    TEST_KEYS,
    Browser,
    OpenBrowser,
    OpenBrowserWith,
    OpenTurn,
    begin_turn,
    message_row,
    open_turns,
)
from tests.integration.test_assistant_routes import add_spend, new_conversation, sign_in

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("daily_ledger_untouched"),
]

BASE = "/api/v1/assistant"
SICK = "How much paid sick leave do I get?"
SSN = "My number is 078-05-1120, can you check it?"
CARD = "Use my card 4111 1111 1111 1111 for this"


def turns_url(conversation_id: str) -> str:
    return f"{BASE}/conversations/{conversation_id}/turns"


def ask(browser: Browser, conversation_id: str, question: str = SICK, **kwargs: Any) -> Any:
    return browser.client.post(
        turns_url(conversation_id), json={"question": question}, headers=browser.csrf, **kwargs
    )


def parse_sse(body: str) -> tuple[list[tuple[str, dict[str, Any]]], list[str]]:
    """The events as (name, data) and the comment lines, in the order they arrived."""
    events: list[tuple[str, dict[str, Any]]] = []
    comments: list[str] = []
    for block in body.split("\n\n"):
        if not block:
            continue
        lines = block.split("\n")
        if all(line.startswith(":") for line in lines):
            comments.extend(lines)
            continue
        assert lines[0].startswith("event: "), block
        assert lines[1].startswith("data: "), block
        assert len(lines) == 2, block
        events.append(
            (lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: ")))
        )
    return events, comments


async def turn_rows(engine: AsyncEngine, tenant_id: UUID, person_id: UUID) -> list[OpenTurn]:
    async with tenant_session(engine, TenantContext(tenant_id, person_id)) as db:
        rows = list((await db.scalars(select(AiTurn).order_by(AiTurn.started_at))).all())
        return await open_turns(db, rows)


# --- The checks, before the stream opens ----------------------------------------------------


async def test_another_persons_conversation_and_an_unknown_one_are_404(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    tenant_id, priya = sign_in(browser, "priya")
    conversation_id = new_conversation(browser)["id"]
    browser.client.put("/api/v1/session/persona", json={"persona": "dana"}, headers=browser.csrf)

    theirs = ask(browser, conversation_id)
    unknown = ask(browser, "00000000-0000-0000-0000-000000000000")

    assert (theirs.status_code, unknown.status_code) == (404, 404)
    assert theirs.headers["content-type"] == "application/problem+json"
    assert theirs.json()["detail"] == unknown.json()["detail"]
    assert await turn_rows(app_engine, tenant_id, priya) == []


@pytest.mark.parametrize("question", [SICK, ""])
async def test_a_conversation_pinned_to_an_old_prompt_is_409_conversation_outdated(
    browser: Browser, app_engine: AsyncEngine, question: str
) -> None:
    """Even for a question that would be a 422: the conversation is judged first."""
    tenant_id, person_id = sign_in(browser)
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        actor = await load_actor(db, tenant_id, person_id)
        assert actor is not None
        old = await create_conversation(
            db,
            actor,
            Pins("claude-opus-5-5", "claude-haiku-5-5", "low", "2020-01.0", TOOLSET_VERSION),
            TEST_KEYS,
        )

    response = ask(browser, str(old.id), question)

    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "conversation-outdated"
    assert await turn_rows(app_engine, tenant_id, person_id) == []


@pytest.mark.parametrize(
    ("question", "status_code", "problem"),
    [
        (SICK, 409, "history-too-long"),
        # The question is judged before the history's length, as the spec orders the checks.
        (SSN, 422, "personal-data"),
        ("   ", 422, None),
    ],
)
async def test_a_history_past_80000_tokens_is_refused_as_history_too_long(
    browser: Browser,
    app_engine: AsyncEngine,
    question: str,
    status_code: int,
    problem: str | None,
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        conversation = await db.get(AiConversation, UUID(conversation_id))
        assert conversation is not None
        earlier = await begin_turn(db, conversation, "earlier")
        db.add(
            message_row(
                conversation,
                earlier.id,
                position=0,
                role="user",
                content=[{"type": "text", "text": "y" * (HISTORY_REFUSE_TOKENS * 2 + 100)}],
            )
        )
        await db.flush()
        await db.execute(
            update(AiTurn)
            .where(AiTurn.id == earlier.id)
            .values(status="stopped", ended_at=text("now()"))
        )

    response = ask(browser, conversation_id, question)

    assert response.status_code == status_code
    if problem is not None:
        assert response.json()["type"] == problem
    assert len(await turn_rows(app_engine, tenant_id, person_id)) == 1  # Only the earlier one.


@pytest.mark.parametrize(
    "question",
    ["", "   \n\t ", "x" * 2001, "a\u0000b", "lone \ud800 surrogate"],
)
async def test_a_question_that_is_not_1_to_2000_characters_is_422(
    browser: Browser, app_engine: AsyncEngine, question: str
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    response = browser.client.post(
        turns_url(conversation_id),
        content=json.dumps({"question": question}),
        headers={**browser.csrf, "Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert await turn_rows(app_engine, tenant_id, person_id) == []


async def test_a_question_is_measured_after_trimming(browser: Browser) -> None:
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    padded = "  " + "x" * 2000 + "  "

    response = ask(browser, conversation_id, padded)

    assert response.status_code == 200


@pytest.mark.parametrize("question", [SSN, CARD, "My SSN is 078\u00a005\u00a01120"])
async def test_personal_data_is_refused_as_a_problem_and_never_stored_or_logged(
    browser: Browser,
    app_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    question: str,
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    caplog.set_level(logging.DEBUG)

    response = ask(browser, conversation_id, question)

    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "personal-data"
    assert response.json()["detail"] == PERSONAL_DATA_TEXT
    for number in ("078-05-1120", "4111 1111 1111 1111"):
        assert number not in response.text
    assert await turn_rows(app_engine, tenant_id, person_id) == []
    # The message and any extra fields a log call added, but not the record's own timing and
    # process fields: a timestamp such as relativeCreated=411106.6 holds "4111" by chance.
    builtin = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}
    logged = " ".join(
        f"{r.getMessage()} {[(k, v) for k, v in vars(r).items() if k not in builtin]}"
        for r in caplog.records
    )
    assert "078-05-1120" not in logged
    assert "4111" not in logged
    # Nothing of it was stored in any table the person can read.
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        stored = await db.scalar(select(func.count()).select_from(AiMessage))
    assert stored == 0


async def test_a_turn_already_running_is_409_turn_running(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        conversation = await db.get(AiConversation, UUID(conversation_id))
        assert conversation is not None
        await begin_turn(db, conversation, "still going")

    response = ask(browser, conversation_id)

    assert response.status_code == 409
    assert response.json()["type"] == "turn-running"
    assert response.json()["detail"] == STILL_ANSWERING_TEXT
    assert len(await turn_rows(app_engine, tenant_id, person_id)) == 1


@contextlib.contextmanager
def open_streams_for(browser: Browser, tenant_id: UUID, count: int) -> Iterator[StreamTracker]:
    """Count `count` open streams for the sandbox in the app's own tracker, as running turns would,
    and close them again after, so the app's shutdown has nothing to wait for."""
    streams = browser.client.app.state.streams  # type: ignore[attr-defined]
    assert isinstance(streams, StreamTracker)
    opened = 0
    try:
        for _ in range(count):
            assert streams.try_open(tenant_id, MAX_RUNNING_TURNS)
            opened += 1
        yield streams
    finally:
        for _ in range(min(opened, streams.open_count_of(tenant_id))):
            streams.closed(tenant_id)


async def test_two_open_streams_is_409_too_many_running(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    """One visitor can't hold many streams at once by opening new conversations."""
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    with open_streams_for(browser, tenant_id, MAX_RUNNING_TURNS) as streams:
        response = ask(browser, conversation_id)

        assert response.status_code == 409
        assert response.json()["type"] == "too-many-running"
        assert response.json()["detail"] == TOO_MANY_RUNNING_TEXT
        assert await turn_rows(app_engine, tenant_id, person_id) == []
        # The refusal counted nothing, and a closed stream makes room again.
        assert streams.open_count_of(tenant_id) == MAX_RUNNING_TURNS
        streams.closed(tenant_id)
        assert ask(browser, conversation_id).status_code == 200
        assert streams.open_count_of(tenant_id) == MAX_RUNNING_TURNS - 1


async def test_a_turn_row_left_running_by_a_dead_process_does_not_count(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    """After a restart, rows still `running` in other conversations block nothing new."""
    tenant_id, person_id = sign_in(browser)
    busy = [new_conversation(browser)["id"] for _ in range(MAX_RUNNING_TURNS)]
    conversation_id = new_conversation(browser)["id"]
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        for busy_id in busy:
            conversation = await db.get(AiConversation, UUID(busy_id))
            assert conversation is not None
            await begin_turn(db, conversation, "left running")

    assert ask(browser, conversation_id).status_code == 200


async def test_switching_personas_does_not_get_past_the_running_limit(browser: Browser) -> None:
    """Every persona in a sandbox is the same visitor, so they share the two."""
    tenant_id, _ = sign_in(browser, "priya")
    with open_streams_for(browser, tenant_id, MAX_RUNNING_TURNS):
        switched = browser.client.put(
            "/api/v1/session/persona", json={"persona": "dana"}, headers=browser.csrf
        )
        assert switched.status_code == 200, switched.text
        assert browser.client.get("/api/v1/me").json()["personaKey"] == "dana"
        conversation_id = new_conversation(browser)["id"]

        response = ask(browser, conversation_id)

        assert (response.status_code, response.json()["type"]) == (409, "too-many-running")


async def test_another_sandbox_has_its_own_running_limit(browser: Browser) -> None:
    tenant_id, _ = sign_in(browser)
    other = uuid4()
    streams = browser.client.app.state.streams  # type: ignore[attr-defined]
    assert streams.try_open(other, MAX_RUNNING_TURNS)
    assert streams.try_open(other, MAX_RUNNING_TURNS)
    try:
        assert ask(browser, new_conversation(browser)["id"]).status_code == 200
    finally:
        streams.closed(other)
        streams.closed(other)
    assert tenant_id != other


async def test_a_running_turn_older_than_ten_minutes_is_abandoned_and_does_not_block(
    browser: Browser, app_engine: AsyncEngine, owner_engine: AsyncEngine
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        conversation = await db.get(AiConversation, UUID(conversation_id))
        assert conversation is not None
        old = await begin_turn(db, conversation, "died")
    async with owner_engine.begin() as connection:
        await connection.execute(
            text("UPDATE ai_turns SET started_at = now() - interval '11 minutes' WHERE id = :id"),
            {"id": old.id},
        )

    response = ask(browser, conversation_id)

    assert response.status_code == 200
    rows = await turn_rows(app_engine, tenant_id, person_id)
    assert [(r.status, r.error_code) for r in rows] == [
        ("failed", "abandoned"),
        ("completed", None),
    ]


async def test_a_sandbox_without_room_is_429_budget_sandbox_and_starts_no_turn(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        conversation = await db.get(AiConversation, UUID(conversation_id))
        assert conversation is not None
        earlier = await begin_turn(db, conversation, "earlier")
        await db.execute(
            update(AiTurn)
            .where(AiTurn.id == earlier.id)
            .values(status="stopped", ended_at=text("now()"))
        )
    # $0.10 left: not zero, but under what the guard and a model call could cost.
    await add_spend(app_engine, tenant_id, person_id, earlier.id, "0.90")

    response = ask(browser, conversation_id)

    assert response.status_code == 429
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "budget-sandbox"
    assert response.json()["detail"] == BUDGET_SANDBOX_TEXT
    # A sandbox's own limit never resets, so there is nothing to wait for.
    assert "retry-after" not in response.headers
    # Checked before the turn's row is added: nothing was left `running`.
    rows = await turn_rows(app_engine, tenant_id, person_id)
    assert [r.status for r in rows] == ["stopped"]
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        spent = await db.scalars(select(AiSpend.amount_usd))
        assert sum(spent, Decimal(0)) == Decimal("0.90")


async def seed_big_history(
    app_engine: AsyncEngine, tenant_id: UUID, person_id: UUID, conversation_id: str, spent: str
) -> None:
    """A stopped earlier turn with a history under the 80,000-token refusal but costly to resend
    (about $0.58 for the next turn, against about $0.21 for an empty conversation), and `spent`
    of the sandbox's $1.00 already used."""
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        conversation = await db.get(AiConversation, UUID(conversation_id))
        assert conversation is not None
        earlier = await begin_turn(db, conversation, "earlier")
        db.add(
            message_row(
                conversation,
                earlier.id,
                position=0,
                role="user",
                content=[{"type": "text", "text": "y" * 140_000}],
            )
        )
        await db.flush()
        await db.execute(
            update(AiTurn)
            .where(AiTurn.id == earlier.id)
            .values(status="stopped", ended_at=text("now()"))
        )
    await add_spend(app_engine, tenant_id, person_id, earlier.id, spent)


async def test_a_conversation_too_big_for_what_is_left_is_429_budget_conversation(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    # $0.30 left: a new conversation's first turn fits, this one with its history does not.
    await seed_big_history(app_engine, tenant_id, person_id, conversation_id, "0.70")

    response = ask(browser, conversation_id)

    assert response.status_code == 429
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "budget-conversation"
    assert response.json()["detail"] == BUDGET_CONVERSATION_TEXT
    assert "retry-after" not in response.headers
    rows = await turn_rows(app_engine, tenant_id, person_id)
    assert [r.status for r in rows] == ["stopped"]


async def test_a_sandbox_that_cannot_fit_even_an_empty_conversation_stays_budget_sandbox(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    await seed_big_history(app_engine, tenant_id, person_id, conversation_id, "0.90")

    response = ask(browser, conversation_id)

    assert response.status_code == 429
    assert response.json()["type"] == "budget-sandbox"
    assert response.json()["detail"] == BUDGET_SANDBOX_TEXT


async def test_a_day_without_room_is_429_budget_daily(open_browser_with: OpenBrowserWith) -> None:
    browser = open_browser_with(ai_daily_budget_usd=Decimal("0.05"))
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    response = ask(browser, conversation_id)

    assert response.status_code == 429
    assert response.json()["type"] == "budget-daily"
    assert response.json()["detail"] == BUDGET_DAILY_TEXT
    # Whole seconds to the next UTC midnight, when the day's budget resets.
    retry_after = int(response.headers["retry-after"])
    assert 1 <= retry_after <= 86_400


async def test_the_checks_run_in_the_specs_order(browser: Browser, app_engine: AsyncEngine) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        conversation = await db.get(AiConversation, UUID(conversation_id))
        assert conversation is not None
        running = await begin_turn(db, conversation, "running")
    await add_spend(app_engine, tenant_id, person_id, running.id, "0.95")

    # A turn is running AND the budget is short AND the text is a number: the question is judged
    # first, then the running turn, then the budget.
    personal = ask(browser, conversation_id, SSN)
    busy = ask(browser, conversation_id)
    empty = ask(browser, conversation_id, "  ")

    assert (personal.status_code, personal.json()["type"]) == (422, "personal-data")
    assert (busy.status_code, busy.json()["type"]) == (409, "turn-running")
    assert empty.status_code == 422


def test_the_stream_needs_the_csrf_token_and_the_same_origin_check(browser: Browser) -> None:
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    with browser.without_csrf():
        no_csrf = browser.client.post(turns_url(conversation_id), json={"question": SICK})
    cross_site = browser.client.post(
        turns_url(conversation_id),
        json={"question": SICK},
        headers={**browser.csrf, "Sec-Fetch-Site": "cross-site"},
    )

    assert (no_csrf.status_code, cross_site.status_code) == (403, 403)
    assert no_csrf.headers["content-type"] == "application/problem+json"


# --- The stream -----------------------------------------------------------------------------


def names(events: list[tuple[str, dict[str, Any]]]) -> list[str]:
    """The event names with consecutive repeats collapsed."""
    collapsed: list[str] = []
    for name, _ in events:
        if not collapsed or collapsed[-1] != name:
            collapsed.append(name)
    return collapsed


async def test_a_plain_question_streams_the_events_in_order_and_is_saved(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    with browser.client.stream(
        "POST", turns_url(conversation_id), json={"question": SICK}, headers=browser.csrf
    ) as response:
        body = "".join(response.iter_text())
        headers = response.headers
        status_code = response.status_code

    assert status_code == 200
    events, comments = parse_sse(body)
    assert comments == []  # Nothing was quiet for 15 seconds.
    assert names(events) == [
        "turn.started",
        "status",
        "tool.started",
        "tool.finished",
        "text.delta",
        "citation",
        "text.delta",
        "citation",
        "turn.completed",
    ]
    assert headers["content-type"] == "text/event-stream; charset=utf-8"
    assert headers["cache-control"] == "no-store, no-transform"
    assert headers["x-accel-buffering"] == "no"
    assert headers["content-encoding"] == "identity"
    assert headers["x-request-id"]
    [turn] = await turn_rows(app_engine, tenant_id, person_id)
    assert events[0] == ("turn.started", {"turnId": str(turn.id), "aiGenerated": True})
    completed = events[-1][1]
    assert set(completed) == {"turnId", "servedBy", "usage"}
    assert set(completed["usage"]) == {"inputTokens", "outputTokens"}
    assert turn.status == "completed"
    assert turn.answer_text == "".join(d["text"] for n, d in events if n == "text.delta")
    # The page, after a reload, shows what the stream showed.
    [shown] = browser.client.get(f"{BASE}/conversations/current").json()["turns"]
    assert shown["answerText"] == turn.answer_text


async def test_an_event_carries_its_name_on_one_line_and_its_data_on_the_next(
    browser: Browser,
) -> None:
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    lines = ask(browser, conversation_id).text.split("\n")

    assert lines[0] == "event: turn.started"
    assert lines[1].startswith('data: {"turnId":"')
    assert lines[2] == ""


async def test_a_working_note_is_taken_back_with_a_retraction_before_its_status_line(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    events, _ = parse_sse(ask(browser, conversation_id, "scripted working note").text)

    sequence = [name for name, _ in events]
    first_text = sequence.index("text.delta")
    retracted = sequence.index("text.retracted")
    assert first_text < retracted
    # The note shows as a status line right after it is taken back, and the answer follows.
    assert events[retracted][1] == {}
    assert events[retracted + 1][0] == "status"
    assert events[retracted + 1][1]["text"] == WORKING_NOTE_TEXT
    assert sequence.index("citation") > retracted
    answer = "".join(d["text"] for n, d in events[retracted + 1 :] if n == "text.delta")
    [turn] = await turn_rows(app_engine, tenant_id, person_id)
    assert turn.answer_text == answer
    assert WORKING_NOTE_TEXT not in turn.answer_text


def quiet_app(open_browser_with: OpenBrowserWith, heartbeat_seconds: int) -> Browser:
    browser = open_browser_with(ai_heartbeat_seconds=heartbeat_seconds)
    # The scripted silence scenario is 45 seconds; shorten it. The routes read the transport from
    # the app's state, so replacing it there is what a deployment's own setting would do.
    browser.client.app.state.transport = ScriptedTransport(silence_seconds=2.6)  # type: ignore[attr-defined]
    return browser


async def test_a_quiet_turn_gets_keep_alive_comments(open_browser_with: OpenBrowserWith) -> None:
    browser = quiet_app(open_browser_with, heartbeat_seconds=1)
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    body = ask(browser, conversation_id, "scripted silence").text

    events, comments = parse_sse(body)
    assert comments.count(": keep-alive") >= 2
    assert names(events)[-1] == "turn.completed"
    # The comments came while the model was silent: after the turn started, before it finished.
    assert body.index(": keep-alive") > body.index("event: turn.started")
    assert body.rindex(": keep-alive") < body.index("event: turn.completed")


async def test_with_the_heartbeat_off_no_comment_is_sent(
    open_browser_with: OpenBrowserWith,
) -> None:
    browser = quiet_app(open_browser_with, heartbeat_seconds=0)
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    body = ask(browser, conversation_id, "scripted silence").text

    events, comments = parse_sse(body)
    assert comments == []
    assert names(events)[-1] == "turn.completed"


async def test_the_budget_threshold_agrees_with_what_a_real_turn_reserves(
    browser: Browser, app_engine: AsyncEngine
) -> None:
    """The room check is an upper bound on the guard's and first call's reservations."""
    from datetime import UTC, datetime

    from app.ai.admission import room_needed_usd
    from app.ai.context import actor_view
    from app.modules.people.queries import get_me

    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        actor = await load_actor(db, tenant_id, person_id)
        assert actor is not None
        me = await get_me(db, actor, datetime.now(UTC))
        label = (
            await db.scalars(
                select(HandbookVersion.label).where(
                    HandbookVersion.id == await pinned_version_id(db)
                )
            )
        ).one()
    needed = room_needed_usd(
        model="claude-opus-5-5",
        guard_model="claude-haiku-5-5",
        effort="low",
        history=[],
        question=SICK,
        actor_view=actor_view(me),
        handbook_label=label,
        now=datetime.now(UTC),
    )

    assert ask(browser, conversation_id).status_code == 200

    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        reserves = list(
            await db.scalars(
                select(AiSpend.amount_usd)
                .where(AiSpend.kind == "reserve")
                .order_by(AiSpend.created_at)
            )
        )
    guard, first_call = reserves[0], reserves[1]
    # An upper bound, and a tight one: it differs only by the longer notes and previous answer.
    assert needed >= guard + first_call
    assert needed - (guard + first_call) < Decimal("0.01")


@pytest.mark.parametrize("error", [KeyError("bug"), IndexError("bug")])
async def test_a_lookup_bug_in_the_start_is_a_500_not_a_misleading_404(
    open_browser: OpenBrowser, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    browser = open_browser(raise_server_exceptions=False)
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr("app.ai.turn.TurnRun.begin", broken)

    response = ask(browser, conversation_id)

    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"


async def test_a_conversation_lost_between_the_checks_and_the_start_is_a_404(
    browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    async def lost(*args: Any, **kwargs: Any) -> None:
        raise ConversationNotFound

    monkeypatch.setattr("app.modules.assistant.routes.start_turn_run", lost)

    response = ask(browser, conversation_id)

    assert response.status_code == 404
    assert browser.client.app.state.streams.open_count == 0  # type: ignore[attr-defined]


async def test_the_assistants_query_embeddings_are_not_shared_between_sandboxes(
    browser: Browser,
) -> None:
    from app.ai.embeddings import QueryEmbeddingLru
    from tests.test_embeddings import CountingEmbedder

    inner = CountingEmbedder()
    browser.client.app.state.embedder = QueryEmbeddingLru(inner)  # type: ignore[attr-defined]

    sign_in(browser)  # Sandbox one.
    assert ask(browser, new_conversation(browser)["id"]).status_code == 200
    sign_in(browser)  # Sandbox two asks the same question.
    second = new_conversation(browser)["id"]
    assert ask(browser, second).status_code == 200
    reached_voyage = len(inner.calls)
    assert ask(browser, second).status_code == 200  # The same sandbox again.

    assert reached_voyage == 2
    assert len(inner.calls) == 2


async def test_a_question_in_a_sandbox_without_a_handbook_version_is_a_404(
    browser: Browser, owner_engine: AsyncEngine
) -> None:
    tenant_id, _ = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    async with owner_engine.begin() as connection:
        await connection.execute(
            text("UPDATE tenants SET handbook_version_id = NULL WHERE id = :id"), {"id": tenant_id}
        )

    response = ask(browser, conversation_id)

    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"


# --- What the page shows after a turn: the HR team's title and place, and the not-found card ----


def current(browser: Browser) -> dict[str, Any]:
    body: dict[str, Any] = browser.client.get(f"{BASE}/conversations/current").json()
    return body


async def test_the_streamed_escalation_carries_the_hr_contacts_title_and_location(
    browser: Browser,
) -> None:
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    events, _ = parse_sse(ask(browser, conversation_id, "My coworker keeps harassing me").text)

    [escalation] = [data for name, data in events if name == "escalation"]
    [dana] = escalation["hrContact"]
    assert dana["name"] == "Dana Whitfield"
    assert (dana["jobTitle"], dana["locationName"]) == ("HR Business Partner", "Denver HQ")


async def test_a_question_the_handbook_cannot_answer_is_not_found_with_the_hr_team_to_ask(
    browser: Browser,
) -> None:
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]

    events, _ = parse_sse(ask(browser, conversation_id, "Is there a parking garage?").text)

    assert "citation" not in names(events)
    body = current(browser)
    [turn] = body["turns"]
    assert turn["answerText"] == NOT_FOUND_TEXT
    assert turn["notFound"] is True
    assert turn["escalation"] is None
    [dana] = body["hrContacts"]
    assert (dana["jobTitle"], dana["locationName"]) == ("HR Business Partner", "Denver HQ")


async def test_a_cited_answer_and_a_decline_that_never_searched_are_not_not_found(
    browser: Browser,
) -> None:
    sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    ask(browser, conversation_id)
    ask(browser, conversation_id, "What is Leo's home address?")

    body = current(browser)

    cited, declined = body["turns"]
    assert cited["citations"]
    assert declined["answerText"] == DECLINE_TEXT
    assert [cited["notFound"], declined["notFound"]] == [False, False]
    assert body["hrContacts"] == []


# --- A ciphertext that does not open ----------------------------------------------------------


async def test_a_ciphertext_moved_between_messages_makes_the_conversation_unreadable(
    open_browser: OpenBrowser, app_engine: AsyncEngine, owner_engine: AsyncEngine
) -> None:
    browser = open_browser(raise_server_exceptions=False)
    tenant_id, person_id = sign_in(browser)
    conversation_id = new_conversation(browser)["id"]
    async with tenant_session(app_engine, TenantContext(tenant_id, person_id)) as db:
        conversation = await db.get(AiConversation, UUID(conversation_id))
        assert conversation is not None
        earlier = await begin_turn(db, conversation, "earlier")
        for position, role in enumerate(("user", "assistant")):
            db.add(
                message_row(
                    conversation,
                    earlier.id,
                    position=position,
                    role=role,
                    content=[{"type": "text", "text": f"message {position}"}],
                )
            )
        await db.flush()
        await db.execute(
            update(AiTurn)
            .where(AiTurn.id == earlier.id)
            .values(status="stopped", ended_at=text("now()"))
        )
    async with owner_engine.begin() as connection:
        await connection.execute(
            text(
                "UPDATE ai_messages SET content_ciphertext = (SELECT content_ciphertext"
                " FROM ai_messages WHERE position = 0 AND conversation_id = :c)"
                " WHERE position = 1 AND conversation_id = :c"
            ),
            {"c": UUID(conversation_id)},
        )

    response = ask(browser, conversation_id)
    reading = browser.client.get(f"{BASE}/conversations/current")

    # Not a 500 any more: the question is a 409 and the read says the conversation is unreadable.
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "conversation-unreadable"
    assert reading.status_code == 200
    assert (reading.json()["unreadable"], reading.json()["turns"]) == (True, [])
    for refused in (response, reading):
        # No word of ciphertexts, keys, or the text.
        assert "decrypt" not in refused.text.lower()
        assert "message 0" not in refused.text
    # Admission failed before the turn's row was added: only the earlier turn is there.
    assert [t.question for t in await turn_rows(app_engine, tenant_id, person_id)] == ["earlier"]

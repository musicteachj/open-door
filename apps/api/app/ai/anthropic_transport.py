"""The real transport: streams the assistant model and runs the guard through the Anthropic SDK.

This is the only module that turns the SDK's types into the transport's (app/ai/transport.py). The
rest of the API sees `StatusNote`, `TextDelta`, `TextBlockEnd`, `ToolCall`, and `Finished`, and the
typed errors, and never an SDK object.

The SDK is built on httpx2, not httpx: anything handed to it (a client, a transport, a timeout)
must come from httpx2.
"""

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable
from typing import Any, Literal

import anyio
import httpx2
from anthropic import (
    APIConnectionError,
    APIError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    AsyncAnthropic,
    Timeout,
)
from anthropic.lib.streaming import ParsedBetaMessageStreamEvent
from anthropic.types import Usage as ApiUsage
from anthropic.types.beta import (
    BetaFallbackMessageIterationUsage,
    BetaMessageIterationUsage,
    BetaUsage,
)
from anthropic.types.beta.parsed_beta_message import ParsedBetaMessage
from pydantic import SecretStr

from app.ai.case_summary import (
    SummaryAnswer,
    SummaryRefused,
    SummaryRequest,
    SummaryUnavailable,
    summary_api_kwargs,
)
from app.ai.pricing import IterationUsage, Usage, dearer_model
from app.ai.prompts.versions import CASE_SUMMARY_PROMPT_VERSION
from app.ai.transport import (
    GUARD_TIMEOUT_SECONDS,
    Finished,
    GuardRequest,
    GuardResult,
    GuardUnavailable,
    InvalidToolInput,
    ModelEvent,
    ModelRequest,
    ModelUnavailable,
    SearchResultCitation,
    SpendLimitReached,
    StatusNote,
    TextBlockEnd,
    TextDelta,
    ToolCall,
    guard_api_kwargs,
    parse_guard_output,
)
from app.core.config import Settings

# One attempt per reservation (spec 5.2). The SDK's own retries (twice by default) would send up to
# three requests under one reservation, and a failure the provider doesn't bill could not be told
# from one it does. The turn makes its one retry itself, under a new reservation (turn.py).
#
# The SDK's default timeout is 10 minutes. A turn running longer than 10 minutes is treated as
# abandoned and a second one may start while the first is still billing, so every wait is bounded.
# The read timeout is the longest gap between stream events we tolerate. It resets with each event,
# so it bounds a stall, not a long answer: a call that fails to connect or stalls gives up within
# 10 s connect + 90 s read = 100 s, but a slow, steady stream has no total limit here. The turn's
# own deadline, below the 10 minutes, is what bounds the whole turn (Stage 2's loop).
MODEL_MAX_RETRIES = 0
MODEL_CONNECT_TIMEOUT_SECONDS = 10
MODEL_READ_TIMEOUT_SECONDS = 90
MODEL_WRITE_TIMEOUT_SECONDS = 30
MODEL_POOL_TIMEOUT_SECONDS = 10
# Closing the stream is shielded from cancellation (see `_close_quietly`); this bounds the wait.
STREAM_CLOSE_TIMEOUT_SECONDS = 5

logger = logging.getLogger(__name__)

# What a call the provider refused before any work used.
NO_USAGE = Usage(0, 0, 0, 0)

# A spend limit set in the Console arrives as a 400 whose message starts like this: the plain
# (organization) form, or the workspace form. The "organization" spelling is kept as well, in case
# the API names it.
# Source: Anthropic rate limits page (https://platform.claude.com/docs/en/api/rate-limits, "Setting
# your own spend limit"), read on 2026-11-19: "You have reached your specified API usage limits"
# and "You have reached your specified workspace API usage limits". The errors page
# (https://platform.claude.com/docs/en/api/errors), read the same day, says the API returns a 400
# for an organization or workspace limit and a 402 `billing_error` for a billing problem. The tier
# spend cap is a 429 with `error.details.error_code` "enforced_spend_limit_reached".
SPEND_LIMIT_MESSAGE = re.compile(
    r"You have reached your specified (?:(?:workspace|organization) )?API usage limits"
)
# An account whose prepaid credit has run out gets a 400 with this message, matched at the start.
# The portfolio design spec (5.2) lists it among the failures that cost nothing. The errors page
# (https://platform.claude.com/docs/en/api/errors), read on 2026-11-19, doesn't quote its wording.
CREDIT_BALANCE_MESSAGE = re.compile(r"Your credit balance is too low")
SPEND_LIMIT_ERROR_CODE = "enforced_spend_limit_reached"

# What a failed call means for the budget: "spend-limit" stops the assistant with the spend-limit
# text; "unbilled" was refused before any work, so it costs nothing; "unknown" may have been billed.
type ApiFailure = Literal["spend-limit", "unbilled", "unknown"]
# Error texts are fixed, never the SDK's own message: that can quote the raw tool input or response
# body, which can hold the person's words, and nothing logs a question, an answer, or a tool result.
# The SDK's message stays on the chained cause. Only exception types, status codes, and request IDs
# go into the text.
INVALID_TOOL_INPUT_TEXT = "the model's tool input was not valid JSON"
UNREADABLE_RESPONSE_TEXT = "the model API sent a response that could not be read"
SPEND_LIMIT_TEXT = "the Anthropic Console spend limit has been reached"
# When a response stops at max_tokens, the API leaves this in place of the unfinished work.
INTERRUPTED_NOTE = "This part of the response was interrupted before it finished."
# What the SDK says when it can't parse a tool input at all (anthropic 1.x, lib/streaming).
UNPARSABLE_TOOL_INPUT_PREFIX = "Unable to parse tool parameter JSON"
# Blocks that can't be echoed back once a fallback model has taken over: they are tied to the
# model that wrote them, and the API refuses a request that carries them across the boundary.
_NOT_ECHOED_BEFORE_A_FALLBACK = frozenset({"thinking", "redacted_thinking", "tool_use"})


class AnthropicTransport:
    def __init__(self, client: AsyncAnthropic) -> None:
        self.client = client

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        # Tool calls are held until the stream ends. One that comes before a fallback block was
        # written by the model that declined, and it is not in the message we store (see
        # `_echoable_content`), so running it would answer a call the history never made.
        pending_tools: list[ToolCall] = []
        final: ParsedBetaMessage[Any] | None = None
        try:
            async with self.client.beta.messages.stream(**request.to_api_kwargs()) as stream:
                events = aiter(stream)
                try:
                    while True:
                        try:
                            raw = await _sdk_read(anext(events))
                        except StopAsyncIteration:
                            break
                        except ValueError as error:
                            # This try wraps only the SDK reading the stream, so every
                            # ValueError here is the SDK's, never ours. Unparsable tool JSON is
                            # the one the loop can recover from; any other (an event that fails
                            # to decode, say) means the stream was not readable, and the typed
                            # API errors are caught below.
                            if str(error).startswith(UNPARSABLE_TOOL_INPUT_PREFIX):
                                raise InvalidToolInput(INVALID_TOOL_INPUT_TEXT) from error
                            raise ModelUnavailable(
                                f"{UNREADABLE_RESPONSE_TEXT} ({type(error).__name__})"
                            ) from error
                        for event in _translate(raw, pending_tools):
                            yield event
                    final = await _sdk_read(stream.get_final_message())
                finally:
                    # Closed here, shielded: a cancel unwinding this generator would otherwise cut
                    # the SDK's own close short, and the upstream call would keep generating (and
                    # billing) tokens nobody reads.
                    await _close_quietly(stream, completed=final is not None)
        except APIStatusError as error:
            raise _unavailable_or_spend_limit(error) from error
        except APIConnectionError as error:
            # A timeout is a connection error to the SDK.
            raise ModelUnavailable(
                f"the model API could not be reached ({type(error).__name__})"
            ) from error
        except httpx2.HTTPError as error:
            # The SDK wraps errors from opening the request, but not one raised while reading an
            # open stream (a dropped connection behind a proxy), which arrives as httpx2's own.
            raise ModelUnavailable(
                f"the model API stream broke ({type(error).__name__})"
            ) from error
        except APIError as error:
            # Any other error the SDK raises while opening or reading the stream.
            raise ModelUnavailable(f"the model API failed ({type(error).__name__})") from error
        # A call that stopped for any other reason (max_tokens, refusal) may hold a tool_use with a
        # truncated input. It is never handed on, so it can't be run.
        if final.stop_reason == "tool_use":
            for call in pending_tools:
                yield call
        yield _finished(final, requested_model=request.model)

    async def classify(self, request: GuardRequest) -> GuardResult:
        try:
            async with asyncio.timeout(GUARD_TIMEOUT_SECONDS):
                # The same plain data a replay fingerprints (`guard_api_kwargs`), so the call that
                # is recorded is the call that is sent.
                response = await self.client.messages.create(**guard_api_kwargs(request))
        except TimeoutError:
            raise GuardUnavailable("the guard did not answer in time") from None
        except APIStatusError as error:
            # The same limits the assistant call reports, so they aren't hidden as a broken guard.
            kind = classify_status_error(error)
            if kind == "spend-limit":
                raise SpendLimitReached(SPEND_LIMIT_TEXT) from error
            raise GuardUnavailable(
                f"the guard's call failed (status {error.status_code}, {error.type})",
                usage=NO_USAGE if kind == "unbilled" else None,
                unbilled=kind == "unbilled",
                status_code=error.status_code,
            ) from error
        except (APIError, httpx2.HTTPError, json.JSONDecodeError) as error:
            # Connection errors, a body that failed validation, and a 200 whose body is broken JSON
            # all leave the guard with no answer. Nothing was reported, so there is no usage.
            raise GuardUnavailable(f"the guard's call failed ({type(error).__name__})") from error
        try:
            # Haiku has no fallback, so a refusal is final. A response can begin with thinking
            # blocks, so the answer is found by type, never by position.
            usage = usage_from_sdk(response.usage)
            if response.stop_reason != "end_turn":
                raise GuardUnavailable(
                    f"the guard stopped with {response.stop_reason!r}", usage=usage
                )
            answer = "".join(block.text for block in response.content if block.type == "text")
            served_by = response.model
        except (AttributeError, TypeError) as error:
            # A 200 that isn't a message at all (an error page): the SDK hands back the raw text.
            raise GuardUnavailable(
                f"the guard's response could not be read ({type(error).__name__})"
            ) from error
        return parse_guard_output(answer, usage=usage, served_by=served_by)


class AnthropicSummarizer:
    """The case summary through the Anthropic SDK: one call, no tools, structured output.

    It sends exactly `summary_api_kwargs(request)`, the plain data a replay fingerprints. Every
    failure is a typed error with a fixed text: the SDK's message can quote the request, which holds
    the person's words, so it stays on the chained cause and is never logged. A refusal or an answer
    that cannot be used carries its usage (the model ran and was billed); a failure that reports
    none carries `None`. A call the SDK gives up on as slow raises `TimeoutError` (the job
    records it as `timeout`); the overall time limit is the caller's (`generate_summary`), the same
    for every summarizer.
    """

    def __init__(self, client: AsyncAnthropic) -> None:
        self.client = client

    async def summarize(self, request: SummaryRequest) -> SummaryAnswer:
        try:
            # No time limit here: `generate_summary` bounds every summarizer with the same one.
            response = await self.client.messages.create(**summary_api_kwargs(request))
        except APITimeoutError as error:
            # The SDK's own limit (a slow call): the job records it as `timeout`, not `transport`.
            raise TimeoutError("the summary's call timed out") from error
        except APIStatusError as error:
            kind = classify_status_error(error)
            if kind == "spend-limit":
                raise SpendLimitReached(SPEND_LIMIT_TEXT) from error
            raise SummaryUnavailable(
                f"the summary's call failed (status {error.status_code}, {error.type})",
                usage=NO_USAGE if kind == "unbilled" else None,
                unbilled=kind == "unbilled",
            ) from error
        except (APIError, httpx2.HTTPError, json.JSONDecodeError) as error:
            raise SummaryUnavailable(
                f"the summary's call failed ({type(error).__name__})"
            ) from error
        try:
            usage = usage_from_sdk(response.usage)
            stop_reason = response.stop_reason
            served_by = response.model
            text = "".join(block.text for block in response.content if block.type == "text")
        except (AttributeError, TypeError) as error:
            # A 200 that isn't a message at all (an error page): the SDK hands back the raw text.
            raise SummaryUnavailable(
                f"the summary's response could not be read ({type(error).__name__})"
            ) from error
        if stop_reason == "refusal":
            raise SummaryRefused("the model declined to write the summary", usage=usage)
        if stop_reason != "end_turn":
            raise SummaryUnavailable(f"the summary stopped with {stop_reason!r}", usage=usage)
        return SummaryAnswer(
            text=_summary_text(text, usage), model=served_by,
            prompt_version=CASE_SUMMARY_PROMPT_VERSION, usage=usage,
        )  # fmt: skip


def _summary_text(answer: str, usage: Usage) -> str:
    """The `summary` string in the structured answer, or `SummaryUnavailable` when the answer is
    not exactly `{"summary": <string>}`. Nothing of the answer goes into the error."""
    try:
        data = json.loads(answer)
    except ValueError:
        raise SummaryUnavailable("the summary's answer was not JSON", usage=usage) from None
    if (
        not isinstance(data, dict)
        or set(data) != {"summary"}
        or not isinstance(data["summary"], str)
    ):
        raise SummaryUnavailable("the summary's answer was not the expected shape", usage=usage)
    return data["summary"]


def _api_key(settings: Settings) -> SecretStr:
    if settings.anthropic_api_key is None:
        raise ValueError("the anthropic transport needs ANTHROPIC_API_KEY")
    return settings.anthropic_api_key


def require_an_api_key(settings: Settings) -> None:
    """Refuse a missing key. The app calls this at boot, so a missing key fails there and not at
    the first request. Raises ValueError."""
    _api_key(settings)


def from_settings(settings: Settings) -> AnthropicTransport:
    key = _api_key(settings)
    # The SDK's retries are off: one attempt per reservation (see `MODEL_MAX_RETRIES`).
    return AnthropicTransport(
        AsyncAnthropic(
            api_key=key.get_secret_value(),
            max_retries=MODEL_MAX_RETRIES,
            timeout=Timeout(
                connect=MODEL_CONNECT_TIMEOUT_SECONDS,
                read=MODEL_READ_TIMEOUT_SECONDS,
                write=MODEL_WRITE_TIMEOUT_SECONDS,
                pool=MODEL_POOL_TIMEOUT_SECONDS,
            ),
        )
    )


async def _close_quietly(stream: Any, *, completed: bool) -> None:
    """Close the SDK's stream, shielded from cancellation and with a short bound. After a normal
    completion the SDK has closed its response itself, so that is all there is to do."""
    try:
        with anyio.CancelScope(shield=True), anyio.move_on_after(STREAM_CLOSE_TIMEOUT_SECONDS):
            await stream.close()
            if completed:
                return
            # The SDK closes its response when a read is canceled, but that close is itself
            # canceled partway (the response is marked closed first, so `close()` above does
            # nothing then). Closing the response's byte stream again, shielded, finishes it.
            await stream.response.stream.aclose()
    except Exception as error:
        logger.warning("Closing the model stream failed (%s)", type(error).__name__)


async def _sdk_read[T](read: Awaitable[T]) -> T:
    """Await one read of the SDK's stream, and only that.

    A 200 that is not a stream we can read (a proxy's error page, an empty body, an event the SDK
    can't decode, or events out of order) fails in the SDK with errors it doesn't type. They are
    caught around its reads alone: a RuntimeError or AssertionError from our own code must stay what
    it is, not be reported to the person as the model being down.
    """
    try:
        return await read
    except (
        APIResponseValidationError,
        json.JSONDecodeError,
        RuntimeError,
        AssertionError,
    ) as error:
        raise ModelUnavailable(f"{UNREADABLE_RESPONSE_TEXT} ({type(error).__name__})") from error


def _unavailable_or_spend_limit(error: APIStatusError) -> Exception:
    kind = classify_status_error(error)
    if kind == "spend-limit":
        return SpendLimitReached(SPEND_LIMIT_TEXT)
    # An `event: error` partway through a stream is raised with the stream's own 200 status, which
    # says nothing about the failure, so only a real error status is reported.
    status = error.status_code if error.status_code >= 400 else None
    return ModelUnavailable(
        f"the model API failed ({status or 'in the stream'}, {error.type or 'unknown error'})",
        status_code=status,
        request_id=error.request_id,
        unbilled=kind == "unbilled",
    )


def classify_status_error(error: APIStatusError) -> ApiFailure:
    """What a failed API call means for the budget.

    A spend limit (400 with the Console's message, 402, or the enforced-limit 429) stops the
    assistant. A refusal before any work (a plain 429, 401, 403, or 529 status) isn't billed. An
    `overloaded_error` event inside a 200 stream, a 500, and the rest stay unknown, because output
    may have been billed.
    """
    status = error.status_code
    if status >= 400 and _is_spend_limit_failure(error):
        return "spend-limit"
    if status in (401, 403, 429, 529) or (status >= 400 and error.type == "overloaded_error"):
        return "unbilled"
    return "unknown"


def _is_spend_limit_failure(error: APIStatusError) -> bool:
    status = error.status_code
    if status == 402:
        return True
    detail = _error_detail(error.body)
    if status == 400:
        message = detail.get("message")
        return isinstance(message, str) and (
            SPEND_LIMIT_MESSAGE.match(message) is not None
            or CREDIT_BALANCE_MESSAGE.match(message) is not None
        )
    if status == 429:
        details = detail.get("details")
        codes = (
            details.get("error_code") if isinstance(details, dict) else None,
            detail.get("error_code"),
        )
        return SPEND_LIMIT_ERROR_CODE in codes
    return False


def _error_detail(body: object) -> dict[str, Any]:
    if isinstance(body, dict):
        detail = body.get("error")
        if isinstance(detail, dict):
            return detail
    return {}


def _translate(
    raw: ParsedBetaMessageStreamEvent, pending_tools: list[ToolCall]
) -> list[ModelEvent]:
    """One SDK event as zero or more of ours.

    Text streams from the helper's `text` events. Everything else waits for its block to stop, when
    the SDK's accumulated block is complete: a progress note is a whole thinking block, and a
    citation is on the text block it belongs to.
    """
    if raw.type == "text":
        return [TextDelta(raw.text)]
    if raw.type == "content_block_start":
        if raw.content_block.type == "fallback":
            # Everything the declined model wrote before this point is gone from the history.
            pending_tools.clear()
        return []
    if raw.type != "content_block_stop":
        return []
    block = raw.content_block
    if block.type == "thinking":
        note = block.thinking.strip()
        # Empty thinking is reasoning, kept but never shown. The interrupted sentence is the API's
        # stand-in for unfinished work, not something the model said.
        if note and note != INTERRUPTED_NOTE:
            return [StatusNote(note)]
    elif block.type == "text":
        return [TextBlockEnd(tuple(_search_result_citations(block.citations or [])))]
    elif block.type == "tool_use":
        pending_tools.append(ToolCall(block.id, block.name, dict(block.input)))
    return []


def _search_result_citations(citations: list[Any]) -> list[SearchResultCitation]:
    """Our `search_result_location` citations. Any other kind isn't ours and is ignored."""
    return [
        SearchResultCitation(
            search_result_index=citation.search_result_index,
            start_block_index=citation.start_block_index,
            end_block_index=citation.end_block_index,
            source=citation.source,
            title=citation.title,
            cited_text=citation.cited_text,
        )
        for citation in citations
        if citation.type == "search_result_location"
    ]


def _finished(final: ParsedBetaMessage[Any], *, requested_model: str) -> Finished:
    if final.stop_reason is None:
        raise ModelUnavailable("the model API ended the stream without a stop reason")
    blocks = [
        block.model_dump(mode="json", exclude_none=True, by_alias=True) for block in final.content
    ]
    usage = usage_from_sdk(final.usage)
    entries = [
        item
        for item in final.usage.iterations or ()
        # Compaction and advisor entries don't occur here, and aren't this call's model usage.
        if isinstance(item, BetaMessageIterationUsage | BetaFallbackMessageIterationUsage)
    ]
    # Only the API's own signals say a fallback happened: a `fallback_message` entry (it names the
    # model that served) or a `fallback` block. Comparing model names would call the same model in
    # another form (a dated snapshot ID) a fallback.
    served = [item.model for item in entries if isinstance(item, BetaFallbackMessageIterationUsage)]
    fell_back = bool(served) or any(block["type"] == "fallback" for block in blocks)
    serving_model = served[-1] if served else final.model
    # A `message` entry may name no model, which means the requested one. After a fallback the SDK
    # does not say whether the serving hop's earlier loop iterations name theirs, so one with no
    # name could be either model. It is counted at the dearer: better to count too much than too
    # little.
    unlabeled = dearer_model(requested_model, serving_model) if fell_back else requested_model
    iterations = tuple(
        IterationUsage(item.model or unlabeled, usage_from_sdk(item)) for item in entries
    ) or (
        # No breakdown: the whole call is one attempt. It is priced as asked unless the API
        # signaled a fallback, because the model name it echoes can be a dated ID that has no
        # pinned price, and that would be charged at the dearest rates.
        IterationUsage(serving_model if fell_back else requested_model, usage),
    )
    stop_details = (
        final.stop_details.model_dump(
            mode="json", exclude_none=True, exclude={"fallback_credit_token"}
        )
        if final.stop_details is not None
        else None
    )
    return Finished(
        message={"role": "assistant", "content": _echoable_content(blocks)},
        stop_reason=final.stop_reason,
        stop_details=stop_details,
        usage=usage,
        iterations=iterations,
        served_by=serving_model,
        fell_back=fell_back,
    )


def _echoable_content(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The content to store and send back, after a fallback and without blank text.

    When a fallback model finishes what another began, the thinking and tool calls written before
    the last fallback block can't go back to the API. Text before it stays, and everything after it
    is kept as written. The fallback blocks are only markers and are dropped. This is applied once,
    here, because the history is append-only and a stored message can't be fixed later.

    A text block that is blank (the model can write two newlines before a tool call) carries
    nothing, and the API refuses it when it is sent back, so it is dropped here too. Thinking
    blocks are not text: an empty, signed one is normal and must be kept as it is.
    """
    boundary = max((i for i, block in enumerate(blocks) if block["type"] == "fallback"), default=-1)
    return [
        block
        for index, block in enumerate(blocks)
        if block["type"] != "fallback"
        and not (block["type"] == "text" and not str(block.get("text", "")).strip())
        and not (index < boundary and block["type"] in _NOT_ECHOED_BEFORE_A_FALLBACK)
    ]


def usage_from_sdk(
    usage: ApiUsage | BetaUsage | BetaMessageIterationUsage | BetaFallbackMessageIterationUsage,
) -> Usage:
    """The tokens a response used, with cache counts the API leaves out (None) as zero."""
    return Usage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_input_tokens or 0,
        cache_write_tokens=usage.cache_creation_input_tokens or 0,
    )

"""Runner model requests through the job's Worker relay, with bounded retries.

Transitions::
    waiting -> requesting | failed | cancelled
    requesting -> backoff | succeeded | failed | cancelled
    backoff -> requesting | failed | cancelled
    succeeded/failed/cancelled -> terminal
    access: available -> refused; refused -> refused (retain first reason)

Each request has at most max_retries + 1 attempts and capped backoff. Connection
failures and selected HTTP statuses retry; uncertain read timeouts do not, nor
do streamed answers that break off. A model too busy to take a request has not
failed it: that is waited out, up to BUSY_RETRIES times, on top of the attempts.
Where the Gateway says not to repeat a request, a model may have run and been
paid for, so it is repeated once and no more.
Access is checked before dispatch, after semaphore acquisition and on response.
A new job scope owns a new access latch; nested scopes share the outer latch.
"""

import asyncio
import json
import logging
import random
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any

import httpx

from app.config import DEFAULT_LLM_MAX_REQUEST_BYTES
from app.services.thread_work import to_thread
from app.services.vision_requests import bound_vision_request

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
DEFAULT_MAX_BACKOFF_SECONDS = 60.0
# Tries after a model says it is too busy. Requests wait their turn at a pace it
# accepts, so being refused this often means the service is down.
BUSY_RETRIES = 10
_RPM_WINDOW_SECONDS = 60.0


# How far apart requests to a model go after it first refuses one, and how long
# until that distance has halved again.
_FIRST_GAP_SECONDS = 0.5
_GAP_HALVES_SECONDS = 10.0


class _Turns:
    """A lock that jobs take in turn, each in the order of its own requests.

    A job can have dozens of requests waiting. First come, first served would
    put another job's single request behind all of them.
    """

    def __init__(self) -> None:
        self._taken = False
        self._waiting: dict[int, deque[asyncio.Future[None]]] = {}

    @asynccontextmanager
    async def turn(self, job: int) -> AsyncIterator[None]:
        if self._taken:
            mine: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._waiting.setdefault(job, deque()).append(mine)
            try:
                await mine
            except asyncio.CancelledError:
                if not mine.cancelled():  # cancelled just as its turn came
                    self._pass_on()
                raise
        self._taken = True
        try:
            yield
        finally:
            self._pass_on()

    def _pass_on(self) -> None:
        while self._waiting:
            job = next(iter(self._waiting))
            line = self._waiting.pop(job)
            mine = line.popleft()
            if line:
                self._waiting[job] = line  # behind the other jobs
            if not mine.done():
                mine.set_result(None)
                return
        self._taken = False


class _ModelRatePacer:
    """Gives each request to one model its turn, over every job in the process.

    Jobs take turns. When the model refuses a request, nothing goes out for as
    long as it asked, and after that requests go out one at a time, twice as far
    apart as before. The distance shrinks with time, so the pace settles near
    what the model accepts without anyone having to know its limit.
    ``rpm_limit`` sets a pace from the start.
    """

    def __init__(self) -> None:
        self._turns = _Turns()
        self._dispatches: deque[float] = deque()
        self._blocked_until: float = 0.0
        self._next_turn: float = 0.0
        self._gap: float = 0.0
        self._slowed_at: float = float("-inf")

    def _gap_at(self, now: float) -> float:
        if not self._gap:
            return 0.0
        return self._gap * 0.5 ** ((now - self._slowed_at) / _GAP_HALVES_SECONDS)

    async def acquire(self, rpm_limit: int, job: int = 0) -> float:
        """Wait for this job's turn, and say when it came."""
        async with self._turns.turn(job):
            while True:
                now = time.monotonic()
                ready = max(self._blocked_until, self._next_turn)
                if rpm_limit > 0:
                    while self._dispatches and self._dispatches[0] <= now - _RPM_WINDOW_SECONDS:
                        self._dispatches.popleft()
                    if len(self._dispatches) >= rpm_limit:
                        ready = max(ready, self._dispatches[0] + _RPM_WINDOW_SECONDS)
                if ready <= now:
                    break
                await asyncio.sleep(ready - now)
                _raise_if_refused()
            if rpm_limit > 0:
                self._dispatches.append(now)
            self._next_turn = now + self._gap_at(now)
            return now

    def pause(self, delay_seconds: float) -> None:
        self._blocked_until = max(self._blocked_until, time.monotonic() + delay_seconds)

    def slow_down(self, sent_at: float) -> None:
        """A request sent at this time was refused for coming too soon. Several
        sent before the pace last changed say nothing about the new one."""
        if sent_at < self._slowed_at:
            return
        now = time.monotonic()
        self._gap = max(_FIRST_GAP_SECONDS, 2 * self._gap_at(now))
        self._slowed_at = now


_MODEL_PACERS: dict[tuple[int, str, str], _ModelRatePacer] = {}


def _pacer_for(capability_scope: str, model: str) -> _ModelRatePacer:
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, capability_scope, model)
    pacer = _MODEL_PACERS.get(key)
    if pacer is None:
        pacer = _ModelRatePacer()
        _MODEL_PACERS[key] = pacer
    return pacer


def reset_model_pacers() -> None:
    """Clear process-wide model rate pacers (for tests)."""
    _MODEL_PACERS.clear()
_ACTIVE_USAGE_RECORDER: ContextVar["LlmUsageRecorder | None"] = ContextVar(
    "active_llm_usage_recorder",
    default=None,
)


@dataclass
class LlmUsageRecorder:
    request_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    # The one this was opened within, which counts the same calls. What it has
    # is still there when an error ends the work this one was opened for.
    within: "LlmUsageRecorder | None" = None

    def record(
        self,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        self.request_count += 1
        self.prompt_tokens += max(0, int(prompt_tokens))
        self.completion_tokens += max(0, int(completion_tokens))
        self.total_tokens += max(0, int(total_tokens))
        self.cost_usd += max(0.0, float(cost_usd))
        if self.within is not None:
            self.within.record(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost_usd=cost_usd,
            )


def active_llm_usage() -> LlmUsageRecorder | None:
    return _ACTIVE_USAGE_RECORDER.get()


@contextmanager
def track_llm_usage():
    recorder = LlmUsageRecorder(within=active_llm_usage())
    token = _ACTIVE_USAGE_RECORDER.set(recorder)
    try:
        yield recorder
    finally:
        _ACTIVE_USAGE_RECORDER.reset(token)


@dataclass(frozen=True)
class ModelEndpoint:
    """Where a job's model calls go and the headers that authorize them."""

    base_url: str
    headers: dict[str, str] = field(default_factory=dict)
    # Calls with the same scope reach the same Gateway, so a model's format
    # capabilities learned in one job hold for the next. Empty means base_url.
    capability_scope: str = ""
    # What carries a conversation's name there. This is the Gateway's own header.
    conversation_header: str = "x-cail-session-id"


def settings_model_endpoint(settings: Any) -> ModelEndpoint:
    token = str(settings.llm_api_key or "").strip()
    return ModelEndpoint(
        base_url=settings.llm_base_url,
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )


class ModelAccessRefused(Exception):
    """The Gateway refused the job's credential, so no later call can succeed.

    401 means the credential was not accepted, 403 that the person's access no
    longer covers model use, and a 429 marked ``x-should-retry: false`` that the
    person's budget or the Lab's ceiling is used up, or, from the Worker, that
    the time for models to work on this PDF is over. ``budget_left`` is what the
    person had left in dollars, if known, as the Gateway doesn't say whose limit it was.
    """

    def __init__(
        self, status_code: int, code: str, provider_message: str, budget_left: float | None = None
    ):
        self.budget_left = budget_left
        self.status_code = status_code
        self.code = code
        self.provider_message = provider_message
        super().__init__(self.user_message)

    @property
    def ended(self) -> bool:
        """Whether models could be used until then, and what they did is worth
        keeping. Otherwise the PDF is no longer this runner's to work on."""
        return self.code not in {"lease_lost", "runner_auth"}

    @property
    def out_of_time(self) -> bool:
        return self.code == "job_time_limit"

    @property
    def runner_refused(self) -> bool:
        """Whether the runner itself was refused, which no person can put right."""
        return self.code in {"lease_lost", "runner_auth"}

    @property
    def user_message(self) -> str:
        if self.code == "lease_lost":
            return "The runner no longer holds this PDF processing task."
        if self.code == "runner_auth":
            return "The processing service could not authenticate its runner."
        if self.out_of_time:
            return (
                "This PDF reached the time limit, so it could not be finished. "
                "Splitting it into shorter PDFs may help."
            )
        if self.status_code == 401:
            return (
                "The CAIL Gateway did not accept this job's sign-in. "
                "Sign in again and upload the PDF again."
            )
        if self.status_code == 403:
            return (
                "Your CUNY AI Lab access no longer covers model use, so this PDF "
                "could not be finished."
            )
        if self.budget_left is not None and round(self.budget_left, 2) == 0:
            return (
                "Your CUNY AI Lab model budget is used up for now, so this PDF could "
                "not be finished. Upload it again after your budget resets."
            )
        # The count of what someone has spent runs behind, so money left makes
        # the Lab's limit likely, and not certain.
        left = "" if self.budget_left is None else (
            f" At the last count you had about ${self.budget_left:.2f} of your own budget left."
        )
        return (
            "A CUNY AI Lab spending limit was reached, so this PDF could not be finished. It is "
            f"either your own budget or the limit everyone in the Lab shares.{left} "
            "Upload the PDF again later."
        )


class ModelAccessState(Enum):
    AVAILABLE = "available"
    REFUSED = "refused"


class ModelAccess:
    """A refusal is terminal within one job; a new scope creates new access."""

    def __init__(self, endpoint: ModelEndpoint | None = None):
        self.endpoint = endpoint
        self._refusal: ModelAccessRefused | None = None
        # Set once what the models did is worth finishing without them. Their
        # calls are still refused, but the job is not stopped for it.
        self.goes_on_without = False

    @property
    def state(self) -> ModelAccessState:
        return ModelAccessState.REFUSED if self._refusal else ModelAccessState.AVAILABLE

    @property
    def refusal(self) -> ModelAccessRefused | None:
        return self._refusal

    @refusal.setter
    def refusal(self, reason: ModelAccessRefused) -> None:
        self.refuse(reason)

    def refuse(self, reason: ModelAccessRefused) -> ModelAccessRefused:
        if not isinstance(reason, ModelAccessRefused):
            raise ValueError("Illegal model access transition: refusal requires a reason")
        # Multiple in-flight requests may be refused; retain the first reason.
        if self.state is ModelAccessState.AVAILABLE:
            self._refusal = reason
        return self._refusal


class RequestState(Enum):
    WAITING = "waiting"
    REQUESTING = "requesting"
    BACKOFF = "backoff"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


_REQUEST_TRANSITIONS = {
    RequestState.WAITING: {RequestState.REQUESTING, RequestState.FAILED, RequestState.CANCELLED},
    RequestState.REQUESTING: {
        RequestState.BACKOFF, RequestState.SUCCEEDED, RequestState.FAILED, RequestState.CANCELLED,
    },
    RequestState.BACKOFF: {RequestState.REQUESTING, RequestState.FAILED, RequestState.CANCELLED},
    RequestState.SUCCEEDED: set(),
    RequestState.FAILED: set(),
    RequestState.CANCELLED: set(),
}


@dataclass
class RequestAttempt:
    max_attempts: int
    state: RequestState = RequestState.WAITING
    attempts: int = 0
    # Times the model was too busy to take it. Those don't count as attempts.
    turned_away: int = 0

    def transition(self, state: RequestState) -> None:
        if state not in _REQUEST_TRANSITIONS[self.state]:
            raise ValueError(f"Illegal LLM request transition: {self.state.value} -> {state.value}")
        if state is RequestState.REQUESTING:
            if self.attempts >= self.max_attempts:
                raise ValueError("LLM request attempt limit reached")
            self.attempts += 1
        self.state = state

    def was_turned_away(self) -> None:
        self.attempts -= 1
        self.turned_away += 1


def go_on_without_models() -> None:
    access = _MODEL_ACCESS.get()
    if access is not None:
        access.goes_on_without = True


def refuse_model_access(reason: ModelAccessRefused) -> ModelAccessRefused:
    access = _MODEL_ACCESS.get()
    return access.refuse(reason) if access is not None else reason


_MODEL_ACCESS: ContextVar[ModelAccess | None] = ContextVar("job_model_access", default=None)


@contextmanager
def job_model_access(endpoint: ModelEndpoint | None = None):
    """Scope model calls to one job; nested scopes share the outer one.

    Child tasks and threads copy the context, so a refusal seen in any of them
    is seen by all.
    """
    current = _MODEL_ACCESS.get()
    if current is not None and endpoint is None:
        yield current
        return
    access = ModelAccess(endpoint=endpoint)
    token = _MODEL_ACCESS.set(access)
    try:
        yield access
    finally:
        _MODEL_ACCESS.reset(token)


def current_model_endpoint(settings: Any) -> ModelEndpoint:
    access = _MODEL_ACCESS.get()
    if access is not None and access.endpoint is not None:
        return access.endpoint
    return settings_model_endpoint(settings)


def raise_if_model_access_refused() -> None:
    """Stop the job if its model access is gone, unless it goes on without."""
    access = _MODEL_ACCESS.get()
    if access is None or not access.goes_on_without:
        _raise_if_refused()


def _raise_if_refused() -> None:
    access = _MODEL_ACCESS.get()
    if access is not None and access.refusal is not None:
        raise access.refusal


def _refusal_from(response: httpx.Response) -> ModelAccessRefused | None:
    status = response.status_code
    runner_error = response.headers.get("x-pdf-runner-error")
    if (status, runner_error) in {(401, "runner_auth"), (409, "lease_lost")}:
        return ModelAccessRefused(status, str(runner_error), "")
    if status == 429 and response.headers.get("x-should-retry", "").lower() != "false":
        return None
    if status not in {401, 403, 429}:
        return None
    try:
        payload = response.json()
        error = payload.get("error") if isinstance(payload, dict) else None
    except ValueError:
        error = None
    code = str(error.get("code") or error.get("type") or "") if isinstance(error, dict) else ""
    try:
        budget_left = float(response.headers["x-pdf-budget-left-usd"])  # worker/src/runner-api.ts
    except (KeyError, ValueError):
        budget_left = None
    return ModelAccessRefused(status, code or str(status), _error_message(response), budget_left)


def _model_left_catalog(response: httpx.Response) -> bool:
    """The Gateway's 404 for a model missing from its live catalog.

    The catalog follows the providers' listings, and a model it serves can
    drop out for moments (24 requests in a row, December 2026). No model ran.
    """
    if response.status_code != 404:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    return isinstance(error, dict) and error.get("code") == "model_not_found"


def _may_have_run(exc: BaseException) -> bool:
    """Whether the Gateway says a model may have run, and been paid for, though
    no answer came, as after an upstream timeout."""
    return (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.headers.get("x-should-retry", "").lower() == "false"
    )


def _is_retryable(exc: BaseException) -> bool:
    # Repeat only a request that never reached the provider. After a read
    # timeout the model may have run, and been paid for, anyway.
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS_CODES or _model_left_catalog(exc.response)
    return False


def is_retryable_llm_exception(exc: BaseException) -> bool:
    """Return True when an LLM failure is transient and retry-oriented."""
    return _is_retryable(exc)


def model_service_failure(exc: BaseException) -> dict[str, object] | None:
    """The error class and status when the model service, not the model, failed.

    A transport failure, a 429/5xx or a model missing from the catalog after
    this client's retries means no model answered; a later run may succeed. The exception text is not kept:
    it can carry the relay URL or provider wording.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in RETRYABLE_STATUS_CODES or status >= 500 or _model_left_catalog(exc.response):
            return {"error": type(exc).__name__, "status": status}
        return None
    if isinstance(exc, httpx.TransportError):
        return {"error": type(exc).__name__, "status": None}
    return None


def _retry_after_seconds(exc: BaseException) -> float | None:
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    retry_after = (exc.response.headers.get("Retry-After") or "").strip()
    if not retry_after:
        return None
    try:
        seconds = float(retry_after)
    except ValueError:
        try:
            retry_after_dt = parsedate_to_datetime(retry_after)
        except (TypeError, ValueError, IndexError):
            return None
        if retry_after_dt.tzinfo is None:
            retry_after_dt = retry_after_dt.replace(tzinfo=UTC)
        seconds = (retry_after_dt - datetime.now(UTC)).total_seconds()
    return max(0.0, seconds)


def _retry_delay_seconds(
    exc: BaseException,
    *,
    attempt_number: int,
    retry_backoff_base: float,
    max_backoff_seconds: float,
) -> float:
    retry_after_seconds = _retry_after_seconds(exc)
    if retry_after_seconds is not None:
        return min(retry_after_seconds, max_backoff_seconds)
    delay = retry_backoff_base ** max(0, attempt_number - 1)
    return random.uniform(0.5, 1.0) * min(delay, max_backoff_seconds)


def _usage_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _usage_float(value) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _record_response_usage(response_json: dict, price: tuple[float, float, float] | None = None) -> None:
    """Count a response's tokens and cost. ``price`` is dollars a million tokens
    to read, to read from the cache and to write, for a provider that gives no
    cost of its own."""
    recorder = _ACTIVE_USAGE_RECORDER.get()
    if recorder is None or not isinstance(response_json, dict):
        return
    usage = response_json.get("usage")
    if not isinstance(usage, dict):
        return
    prompt_tokens = _usage_int(
        usage.get("prompt_tokens", usage.get("input_tokens", 0))
    )
    completion_tokens = _usage_int(
        usage.get("completion_tokens", usage.get("output_tokens", 0))
    )
    total_tokens = _usage_int(usage.get("total_tokens", prompt_tokens + completion_tokens))
    details = usage.get("prompt_tokens_details")
    cached_tokens = _usage_int(details.get("cached_tokens")) if isinstance(details, dict) else 0
    cached_tokens = min(max(0, cached_tokens), prompt_tokens)
    cost_usd = _usage_float(usage.get("cost", usage.get("total_cost", 0.0)))
    if not cost_usd and price is not None:
        read, read_again, write = price
        cost_usd = (
            (prompt_tokens - cached_tokens) * read + cached_tokens * read_again + completion_tokens * write
        ) / 1_000_000
    recorder.record(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_usd=cost_usd,
    )


class StillThinking(Exception):
    """A model used up its time to think with nothing of its answer begun."""


async def _read_to_the_end(lines: AsyncIterator[str]) -> None:
    """Leaving a stream before it ends closes its connection, and the next request
    has to open another."""
    try:
        async for _ in lines:
            pass
    except httpx.TransportError:
        pass  # The answer was whole already.


async def _read_stream(response: httpx.Response, thinking_seconds: float) -> dict[str, Any]:
    """An answer read as it is written, as the API gives it when it isn't
    streamed. Only the thinking before it has a time limit."""
    answer: dict[str, Any] = {"role": "assistant", "content": ""}
    calls: dict[int, dict[str, Any]] = {}
    ended, usage = None, None
    until = time.monotonic() + thinking_seconds
    lines = response.aiter_lines()
    async for line in lines:
        if not line.startswith("data:"):
            continue
        if (data := line.removeprefix("data:").strip()) == "[DONE]":
            await _read_to_the_end(lines)
            break
        event = json.loads(data)
        if error := event.get("error"):
            told = error.get("message") if isinstance(error, dict) else error
            raise httpx.RemoteProtocolError(str(told)[:300], request=response.request)
        usage = event.get("usage") or usage
        for choice in event.get("choices") or []:
            ended = choice.get("finish_reason") or ended
            for key, value in (choice.get("delta") or {}).items():
                if key == "tool_calls":
                    for part in value or []:
                        call = calls.setdefault(
                            part.get("index", 0),
                            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        call["id"] = part.get("id") or call["id"]
                        for name, text in (part.get("function") or {}).items():
                            call["function"][name] = call["function"].get(name, "") + (text or "")
                elif key != "role" and isinstance(value, str):
                    answer[key] = answer.get(key, "") + value
        if not calls and not answer["content"].strip() and time.monotonic() > until:
            raise StillThinking
    if ended is None:
        raise httpx.RemoteProtocolError("The answer broke off", request=response.request)
    if calls:
        answer["tool_calls"] = [calls[index] for index in sorted(calls)]
    return {"choices": [{"index": 0, "message": answer, "finish_reason": ended}], "usage": usage}


class LlmClient:
    """Thin wrapper around a chat-completions API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: int = 120,
        max_retries: int = 3,
        retry_backoff_base: float = 2.0,
        max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS,
        max_concurrency: int = 2,
        headers: dict[str, str] | None = None,
        max_request_bytes: int = DEFAULT_LLM_MAX_REQUEST_BYTES,
        capability_scope: str = "",
        json_schema: bool = True,
        cache_breakpoints: bool = False,
        rpm_limit: int = 0,
        thinking_seconds: float | None = None,
        conversation_header: str = ModelEndpoint.conversation_header,
        price: tuple[float, float, float] | None = None,
    ):
        if headers is None:
            token = api_key.strip()
            headers = {"Authorization": f"Bearer {token}"} if token else {}

        self.price = price
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_base = max(1.0, float(retry_backoff_base))
        self.max_backoff_seconds = max(1.0, float(max_backoff_seconds))
        self.max_concurrency = max(1, int(max_concurrency))
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self.client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=timeout,
            limits=httpx.Limits(
                max_connections=self.max_concurrency,
                max_keepalive_connections=self.max_concurrency,
            ),
        )
        self.base_url = base_url.rstrip("/")
        self.capability_scope = capability_scope.rstrip("/") or self.base_url
        # Whether structured requests start with response_format json_schema.
        self.json_schema = json_schema
        self.cache_breakpoints = cache_breakpoints
        self.conversation_header = conversation_header
        self.model = model
        self.max_request_bytes = max_request_bytes
        self.rpm_limit = max(0, int(rpm_limit))
        # With this, answers are streamed, and one that is still being thought
        # about after so long is given up with StillThinking.
        self.thinking_seconds = thinking_seconds

    async def prepare_request(self, messages: list[dict], **kwargs) -> dict:
        return await to_thread(
            bound_vision_request,
            {"model": self.model, "messages": messages, **kwargs},
            self.max_request_bytes,
        )

    async def chat_completion(
        self, messages: list[dict], *, conversation: str | None = None, **kwargs
    ) -> dict:
        """One answer. Requests that name the same ``conversation`` are sent to the
        same copy of the model where they can be, which has already read what they
        begin with and charges less to read it again."""
        attempt = RequestAttempt(self.max_retries + 1)
        try:
            _raise_if_refused()
            prepared = await self.prepare_request(messages, **kwargs)
            messages = prepared.pop("messages")
            prepared.pop("model")
            repeated_though_paid = False
            while True:
                _raise_if_refused()
                attempt.transition(RequestState.REQUESTING)
                try:
                    response = await self._do_chat_completion(
                        messages, conversation=conversation, **prepared
                    )
                except Exception as exc:
                    busy = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
                    if busy:
                        if attempt.turned_away >= BUSY_RETRIES:
                            raise
                        attempt.was_turned_away()
                    elif not _is_retryable(exc) or attempt.attempts >= attempt.max_attempts:
                        raise
                    if _may_have_run(exc):
                        if repeated_though_paid:
                            raise
                        repeated_though_paid = True
                    attempt.transition(RequestState.BACKOFF)
                    delay = _retry_delay_seconds(
                        exc,
                        attempt_number=attempt.attempts + attempt.turned_away,
                        retry_backoff_base=self.retry_backoff_base,
                        max_backoff_seconds=self.max_backoff_seconds,
                    )
                    if busy:
                        _pacer_for(self.capability_scope, self.model).pause(delay)
                    logger.warning("LLM request failed (%s), retrying in %.1fs [%s/%s, turned away %s]",
                                   type(exc).__name__, delay, attempt.attempts, attempt.max_attempts,
                                   attempt.turned_away)
                    await asyncio.sleep(delay)
                    continue
                attempt.transition(RequestState.SUCCEEDED)
                return response
        except asyncio.CancelledError:
            attempt.transition(RequestState.CANCELLED)
            raise
        except Exception:
            attempt.transition(RequestState.FAILED)
            raise

    async def _do_chat_completion(
        self, messages: list[dict], *, conversation: str | None = None, **kwargs
    ) -> dict:
        _raise_if_refused()
        async with self._semaphore:
            _raise_if_refused()
            pacer = _pacer_for(self.capability_scope, self.model)
            # Everything a job asks shares its access; without one, a client is a job.
            sent_at = await pacer.acquire(self.rpm_limit, id(_MODEL_ACCESS.get() or self))
            body = {"model": self.model, "messages": messages, **kwargs}
            headers = {} if conversation is None else {self.conversation_header: conversation}
            if self.thinking_seconds is None:
                response = await self.client.post("/chat/completions", json=body, headers=headers)
                return self._taken(response, pacer, sent_at)
            body |= {"stream": True, "stream_options": {"include_usage": True}}
            async with self.client.stream("POST", "/chat/completions", json=body, headers=headers) as response:
                streamed = response.headers.get("content-type", "").startswith("text/event-stream")
                if response.is_error or not streamed:
                    await response.aread()
                    return self._taken(response, pacer, sent_at)
                payload = await _read_stream(response, self.thinking_seconds)
                _record_response_usage(payload, self.price)
                return payload

    def _taken(self, response: httpx.Response, pacer: _ModelRatePacer, sent_at: float) -> dict:
        """The answer in a response that came whole."""
        if response.is_error:
            logger.warning(
                "LLM request to %s refused (%s): %s",
                self.model,
                response.status_code,
                _error_message(response),
            )
        refusal = _refusal_from(response)
        if refusal is not None:
            # One person's budget says nothing about how busy the model is.
            raise refuse_model_access(refusal)
        if response.status_code == 429:
            pacer.slow_down(sent_at)
        _raise_if_refused()
        response.raise_for_status()
        payload = response.json()
        _record_response_usage(payload, self.price)
        return payload

    async def close(self):
        await self.client.aclose()


def _error_message(response: httpx.Response) -> str:
    """The provider's own explanation of a refused request, if it gave one."""
    try:
        payload = response.json()
        error = payload.get("error") if isinstance(payload, dict) else None
    except ValueError:
        return response.text[:300]
    if isinstance(error, dict):
        return str(error.get("message") or error)[:300]
    return str(error or response.text)[:300]


def make_llm_client(settings: Any) -> LlmClient:
    return make_llm_client_with_overrides(settings)


def make_llm_client_with_overrides(
    settings: Any,
    *,
    model: str | None = None,
    timeout: int | None = None,
    max_retries: int | None = None,
    retry_backoff_base: float | None = None,
    max_backoff_seconds: float | None = None,
    max_concurrency: int | None = None,
    thinking_seconds: float | None = None,
) -> LlmClient:
    endpoint = current_model_endpoint(settings)
    resolved_model = settings.llm_model if model is None else model
    return LlmClient(
        base_url=endpoint.base_url,
        api_key="",
        headers=endpoint.headers,
        capability_scope=endpoint.capability_scope,
        conversation_header=endpoint.conversation_header,
        json_schema=bool(getattr(settings, "llm_json_schema", False)),
        cache_breakpoints=bool(getattr(settings, "llm_cache_breakpoints", False)),
        model=resolved_model,
        max_request_bytes=getattr(settings, "llm_max_request_bytes", DEFAULT_LLM_MAX_REQUEST_BYTES),
        timeout=settings.llm_timeout if timeout is None else timeout,
        max_retries=settings.llm_max_retries if max_retries is None else max_retries,
        retry_backoff_base=(
            settings.llm_retry_backoff_base if retry_backoff_base is None else retry_backoff_base
        ),
        max_backoff_seconds=(
            settings.llm_retry_max_backoff_seconds
            if max_backoff_seconds is None
            else max_backoff_seconds
        ),
        max_concurrency=settings.llm_max_concurrency if max_concurrency is None else max_concurrency,
        rpm_limit=int(getattr(settings, "llm_model_rpm_limit", 0) or 0),
        thinking_seconds=thinking_seconds,
        price=getattr(settings, "llm_prices", {}).get(resolved_model),
    )

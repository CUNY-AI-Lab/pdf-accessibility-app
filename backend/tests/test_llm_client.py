import asyncio
import contextlib
import json
from types import SimpleNamespace

import httpx
import pytest

from app.services import llm_client
from app.services.llm_client import (
    LlmClient,
    ModelAccessRefused,
    ModelEndpoint,
    StillThinking,
    _record_response_usage,
    job_model_access,
    make_llm_client,
    model_service_failure,
    track_llm_usage,
)


def _ok_response(request: httpx.Request, payload: dict | None = None) -> httpx.Response:
    return httpx.Response(200, json=payload or {"choices": [{"message": {"content": "{}"}}]}, request=request)


def test_llm_client_honors_retry_after_header(monkeypatch):
    client = LlmClient(
        base_url="https://tools.ailab.gc.cuny.edu/v1",
        api_key="test",
        model="qwen3-vl-235b-a22b-instruct",
        max_retries=1,
        max_concurrency=1,
    )
    attempts = {"count": 0}
    sleeps: list[float] = []

    async def fake_post(path, json, headers):
        attempts["count"] += 1
        request = client.client.build_request("POST", path, json=json)
        if attempts["count"] == 1:
            response = httpx.Response(
                503,
                headers={"Retry-After": "7"},
                request=request,
            )
            raise httpx.HTTPStatusError("retry later", request=request, response=response)
        return _ok_response(request)

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(client.client, "post", fake_post)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = asyncio.run(client.chat_completion([{"role": "user", "content": "hi"}]))
    asyncio.run(client.close())

    assert result["choices"][0]["message"]["content"] == "{}"
    assert attempts["count"] == 2
    assert sleeps == [7.0]


@pytest.mark.parametrize(("code", "answers"), [("model_not_found", [404, 404, 200]), ("not_found", [404])])
def test_a_model_missing_from_the_catalog_is_asked_again(monkeypatch, code, answers):
    """The Gateway's live catalog can lose a model for moments; any other 404
    is a wrong address and is not repeated."""
    client = LlmClient(
        base_url="https://tools.ailab.gc.cuny.edu/v1", api_key="test", model="inkling-2-small", max_retries=3,
    )
    remaining = list(answers)

    async def fake_post(path, json, headers):
        request = client.client.build_request("POST", path, json=json)
        if (status := remaining.pop(0)) == 200:
            return _ok_response(request)
        return httpx.Response(status, json={"error": {"code": code, "message": "missing"}}, request=request)

    async def no_sleep(_delay):
        pass

    monkeypatch.setattr(client.client, "post", fake_post)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    call = client.chat_completion([{"role": "user", "content": "hi"}])
    if answers[-1] == 200:
        assert asyncio.run(call)["choices"][0]["message"]["content"] == "{}"
    else:
        with pytest.raises(httpx.HTTPStatusError) as raised:
            asyncio.run(call)
        assert model_service_failure(raised.value) is None
    assert remaining == []


def test_a_model_that_stays_missing_is_a_service_failure():
    request = httpx.Request("POST", "https://tools.ailab.gc.cuny.edu/v1/chat/completions")
    response = httpx.Response(404, json={"error": {"code": "model_not_found"}}, request=request)
    failure = model_service_failure(httpx.HTTPStatusError("missing", request=request, response=response))
    assert failure == {"error": "HTTPStatusError", "status": 404}


def test_llm_client_retries_transport_error_then_succeeds(monkeypatch):
    client = LlmClient(
        base_url="https://tools.ailab.gc.cuny.edu/v1",
        api_key="test",
        model="qwen3-vl-235b-a22b-instruct",
        max_retries=2,
        retry_backoff_base=2.0,
        max_concurrency=1,
    )
    attempts = {"count": 0}
    sleeps: list[float] = []

    async def fake_post(path, json, headers):
        attempts["count"] += 1
        request = client.client.build_request("POST", path, json=json)
        if attempts["count"] < 3:
            raise httpx.ConnectError("connect failed", request=request)
        return _ok_response(request)

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(client.client, "post", fake_post)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = asyncio.run(client.chat_completion([{"role": "user", "content": "hi"}]))
    asyncio.run(client.close())

    assert result["choices"][0]["message"]["content"] == "{}"
    assert attempts["count"] == 3
    assert len(sleeps) == 2
    assert 0.5 <= sleeps[0] <= 1 and 1 <= sleeps[1] <= 2


def test_llm_client_limits_concurrency(monkeypatch):
    client = LlmClient(
        base_url="https://tools.ailab.gc.cuny.edu/v1",
        api_key="test",
        model="qwen3-vl-235b-a22b-instruct",
        max_retries=0,
        max_concurrency=2,
    )
    state = {"active": 0, "max_seen": 0}

    async def fake_post(path, json, headers):
        state["active"] += 1
        state["max_seen"] = max(state["max_seen"], state["active"])
        try:
            await asyncio.sleep(0.01)
            request = client.client.build_request("POST", path, json=json)
            return _ok_response(request)
        finally:
            state["active"] -= 1

    monkeypatch.setattr(client.client, "post", fake_post)

    async def _run():
        await asyncio.gather(
            *[
                client.chat_completion([{"role": "user", "content": f"hi-{idx}"}])
                for idx in range(5)
            ]
        )
        await client.close()

    asyncio.run(_run())

    assert state["max_seen"] == 2


def test_llm_client_tracks_usage_cost(monkeypatch):
    client = LlmClient(
        base_url="https://tools.ailab.gc.cuny.edu/v1",
        api_key="test",
        model="qwen3-vl-235b-a22b-instruct",
        max_retries=0,
        max_concurrency=1,
    )

    async def fake_post(path, json, headers):
        request = client.client.build_request("POST", path, json=json)
        return _ok_response(
            request,
            {
                "choices": [{"message": {"content": "{}"}}],
                "usage": {
                    "prompt_tokens": 123,
                    "completion_tokens": 45,
                    "total_tokens": 168,
                    "cost": 0.01234,
                },
            },
        )

    monkeypatch.setattr(client.client, "post", fake_post)

    async def _run():
        with track_llm_usage() as usage:
            await client.chat_completion([{"role": "user", "content": "hi"}])
            snapshot = usage
        await client.close()
        return snapshot

    usage = asyncio.run(_run())

    assert usage.request_count == 1
    assert usage.prompt_tokens == 123
    assert usage.completion_tokens == 45
    assert usage.total_tokens == 168
    assert usage.cost_usd == 0.01234


@pytest.mark.parametrize(
    ("given", "cost"),
    [
        ({"prompt_tokens_details": {"cached_tokens": 800_000}}, 0.06 + 0.08 + 0.05),
        ({}, 0.30 + 0.05),
        ({"prompt_tokens_details": None}, 0.30 + 0.05),
        ({"cost": 0.5}, 0.5),
    ],
)
def test_a_cost_the_provider_does_not_give_is_worked_out_from_the_tokens(given, cost):
    with track_llm_usage() as usage:
        _record_response_usage(
            {"usage": {"prompt_tokens": 1_000_000, "completion_tokens": 50_000, **given}}, (0.30, 0.10, 1.00)
        )
        assert usage.cost_usd == pytest.approx(cost)
        _record_response_usage({"usage": {"prompt_tokens": 1000}})  # a model with no price
    assert usage.cost_usd == pytest.approx(cost)


def test_a_read_timeout_is_not_repeated(monkeypatch):
    client = LlmClient(
        base_url="https://tools.example.test/v1",
        api_key="test",
        model="vision-model",
        max_retries=3,
        max_concurrency=1,
    )
    attempts = {"count": 0}

    async def fake_post(path, json, headers):
        attempts["count"] += 1
        request = client.client.build_request("POST", path, json=json)
        raise httpx.ReadTimeout("no answer in time", request=request)

    monkeypatch.setattr(client.client, "post", fake_post)

    with pytest.raises(httpx.ReadTimeout):
        asyncio.run(client.chat_completion([{"role": "user", "content": "hi"}]))
    asyncio.run(client.close())

    # The model may have run and been charged; the request is not sent again.
    assert attempts["count"] == 1


def _refusing_client(monkeypatch, response: httpx.Response, *, max_retries: int = 2):
    client = LlmClient(
        base_url="https://gateway.test/v1",
        api_key="test",
        model="vision-model",
        max_retries=max_retries,
        max_concurrency=1,
    )
    posts: list[str] = []

    async def fake_post(path, json, headers):
        posts.append(path)
        response.request = client.client.build_request("POST", path, json=json)
        return response

    async def fake_sleep(delay):
        return None

    monkeypatch.setattr(client.client, "post", fake_post)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return client, posts


@pytest.mark.parametrize(
    ("status", "headers", "code"),
    [
        (401, {}, "invalid_credential"),
        (403, {}, "insufficient_scope"),
        (429, {"x-should-retry": "false"}, "quota_exceeded"),
        (429, {"x-should-retry": "false"}, "job_time_limit"),
    ],
)
def test_refused_credential_ends_the_jobs_model_calls(monkeypatch, status, headers, code):
    response = httpx.Response(
        status,
        headers=headers,
        json={"error": {"code": code, "message": "refused"}},
    )
    client, posts = _refusing_client(monkeypatch, response)

    async def run():
        with job_model_access() as access:
            with pytest.raises(ModelAccessRefused) as first:
                await client.chat_completion([{"role": "user", "content": "hi"}])
            with pytest.raises(ModelAccessRefused):
                await client.chat_completion([{"role": "user", "content": "again"}])
            return first.value, access.refusal

    refusal, recorded = asyncio.run(run())
    asyncio.run(client.close())

    assert posts == ["/chat/completions"]
    assert recorded is refusal
    assert refusal.status_code == status
    assert refusal.code == code
    assert "refused" not in str(refusal)


def test_a_busy_model_is_waited_out_and_is_not_a_refusal(monkeypatch):
    response = httpx.Response(
        429,
        headers={"x-should-retry": "true", "retry-after": "0"},
        json={"error": {"code": "upstream_rate_limited", "message": "busy"}},
    )
    monkeypatch.setattr(llm_client, "_FIRST_GAP_SECONDS", 0.0)
    client, posts = _refusing_client(monkeypatch, response, max_retries=0)

    async def run():
        with job_model_access() as access:
            with pytest.raises(httpx.HTTPStatusError):
                await client.chat_completion([{"role": "user", "content": "hi"}])
            return access.refusal

    assert asyncio.run(run()) is None
    asyncio.run(client.close())
    assert len(posts) == 1 + llm_client.BUSY_RETRIES


async def test_a_person_with_money_left_is_not_told_that_it_is_used_up():
    async def told(left: dict[str, str]) -> str:
        client = LlmClient("https://worker.test/v1", "", "shared")
        await client.client.aclose()
        client.client = httpx.AsyncClient(
            base_url=client.base_url,
            transport=httpx.MockTransport(lambda request: httpx.Response(
                429, headers={"x-should-retry": "false", **left}, json={"error": {"code": "quota_exceeded"}},
            )),
        )
        with job_model_access(), pytest.raises(ModelAccessRefused) as refused:
            await client.chat_completion([])
        await client.close()
        return refused.value.user_message

    used_up = await told({"x-pdf-budget-left-usd": "0"})
    money_left = await told({"x-pdf-budget-left-usd": "3.75"})
    unknown = await told({})  # as from a Worker that doesn't say
    assert "$3.75" in money_left
    assert used_up not in (money_left, unknown)


def test_one_person_out_of_budget_does_not_slow_the_others():
    def answer(request: httpx.Request) -> httpx.Response:
        if request.headers["authorization"] == "Bearer spent":
            return httpx.Response(
                429, headers={"x-should-retry": "false"}, json={"error": {"code": "quota_exceeded"}}, request=request
            )
        return _ok_response(request)

    async def run() -> float:
        spent, good = (LlmClient("https://gateway.test/v1", "", "shared") for _ in range(2))
        for client, key in ((spent, "spent"), (good, "good")):
            await client.client.aclose()
            client.client = httpx.AsyncClient(
                transport=httpx.MockTransport(answer), base_url=client.base_url,
                headers={"authorization": f"Bearer {key}"},
            )
        for _ in range(3):
            with job_model_access(), pytest.raises(ModelAccessRefused):
                await spent.chat_completion([])
        started = asyncio.get_running_loop().time()
        for _ in range(3):
            await good.chat_completion([])
        return asyncio.get_running_loop().time() - started

    assert asyncio.run(run()) < llm_client._FIRST_GAP_SECONDS


def test_jobs_take_turns_however_many_requests_each_has():
    async def run() -> list[str]:
        turns, went = llm_client._Turns(), []

        async def request(job: int, name: str) -> None:
            async with turns.turn(job):
                went.append(name)
                await asyncio.sleep(0)

        async with turns.turn(1):
            waiting = [asyncio.create_task(request(1, f"big {n}")) for n in range(4)]
            waiting += [asyncio.create_task(request(2, f"small {n}")) for n in range(2)]
            await asyncio.sleep(0)
            waiting[1].cancel()
        # Cancelled as its turn comes: the turn goes on to the next.
        waiting[0].cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
        async with turns.turn(3):
            went.append("later")
        return went

    assert asyncio.run(run()) == ["small 0", "small 1", "big 2", "big 3", "later"]


def test_job_endpoint_replaces_the_settings_key():
    settings = SimpleNamespace(
        llm_base_url="https://gateway.test/v1",
        llm_api_key="sk-app",
        llm_model="vision-model",
        llm_timeout=30,
        llm_max_retries=0,
        llm_retry_backoff_base=2.0,
        llm_retry_max_backoff_seconds=60.0,
        llm_max_concurrency=1,
    )
    relay = ModelEndpoint(
        base_url="https://worker.test/pdf-accessibility/runner/tasks/job-1/v1",
        headers={"x-pdf-runner-token": "host", "x-pdf-job-token": "lease"},
    )

    app_client = make_llm_client(settings)
    with job_model_access(relay):
        job_client = make_llm_client(settings)

    assert str(app_client.client.base_url) == "https://gateway.test/v1/"
    assert app_client.client.headers["authorization"] == "Bearer sk-app"
    assert str(job_client.client.base_url) == relay.base_url + "/"
    assert "authorization" not in job_client.client.headers
    assert job_client.client.headers["x-pdf-job-token"] == "lease"
    asyncio.run(app_client.close())
    asyncio.run(job_client.close())


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking_seconds", [None, 5])
async def test_a_conversation_is_named_to_the_gateway_and_not_to_the_model(thinking_seconds):
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append((request.headers.get("x-cail-session-id"), json.loads(request.content)))
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client = LlmClient("https://gw.example/v1", "", "writer", thinking_seconds=thinking_seconds)
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="https://gw.example/v1")
    await client.chat_completion([], conversation="page 3", temperature=1)
    await client.chat_completion([], temperature=1)
    await client.close()

    assert [name for name, _ in sent] == ["page 3", None]
    assert sent[0][1] == sent[1][1] and "conversation" not in sent[0][1]


def _streaming_client(events: list[tuple[float, dict | str]], thinking_seconds: float) -> LlmClient:
    """A client whose model sends each event after a wait."""

    class Written(httpx.AsyncByteStream):
        async def __aiter__(self):
            for wait, event in events:
                await asyncio.sleep(wait)
                yield f"data: {event if isinstance(event, str) else json.dumps(event)}\n\n".encode()

    def answer(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        assert sent["stream"] and sent["stream_options"] == {"include_usage": True}
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Written(), request=request)

    client = LlmClient("https://gw.example/v1", "", "writer", max_retries=0, thinking_seconds=thinking_seconds)
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="https://gw.example/v1")
    return client


def _delta(ended: str | None = None, **delta: object) -> dict:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": ended}]}


def _call_part(index: int, arguments: str, name: str = "") -> dict:
    begun = {"id": f"call-{index}", "type": "function"} if name else {}
    function = {"arguments": arguments} | ({"name": name} if name else {})
    return _delta(tool_calls=[begun | {"index": index, "function": function}])


@pytest.mark.asyncio
async def test_an_answer_that_has_begun_may_take_longer_than_the_time_to_think():
    client = _streaming_client(
        [
            (0, _delta(role="assistant", content="")),
            (0, _delta(reasoning="Two ")),
            (0, _delta(reasoning="tables.")),
            (0, _call_part(0, '{"html": ', "write_table")),
            (0.1, _call_part(0, '"<table>"}')),
            (0.1, _call_part(1, "{}", "finish")),
            (0, _delta(ended="tool_calls")),
            (0, {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 9}}),
            (0, "[DONE]"),
        ],
        thinking_seconds=0.05,
    )
    with track_llm_usage() as usage:
        answer = await client.chat_completion([{"role": "user", "content": "Write them"}])
    await client.close()

    [choice] = answer["choices"]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["reasoning"] == "Two tables."
    assert [(c["id"], c["function"]["name"], json.loads(c["function"]["arguments"])) for c in choice["message"]["tool_calls"]] == [
        ("call-0", "write_table", {"html": "<table>"}), ("call-1", "finish", {}),
    ]
    assert answer["usage"]["completion_tokens"] == 9 and usage.completion_tokens == 9


@pytest.mark.asyncio
async def test_streamed_answers_share_one_connection():
    opened = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal opened
        opened += 1
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
                await reader.readexactly(int(head.split("content-length:")[1].split("\r\n")[0]))
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
                for event in (json.dumps(_delta(ended="stop", content="OK")), "[DONE]"):
                    line = f"data: {event}\n\n".encode()
                    writer.write(f"{len(line):x}\r\n".encode() + line + b"\r\n")
                await writer.drain()
                await asyncio.sleep(0)
                writer.write(b"0\r\n\r\n")
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = LlmClient(f"http://127.0.0.1:{port}/v1", "", "writer", thinking_seconds=5)
    for _ in range(3):
        answer = await client.chat_completion([{"role": "user", "content": "Write them"}])
        assert answer["choices"][0]["message"]["content"] == "OK"
    await client.close()
    server.close()
    assert opened == 1


@pytest.mark.asyncio
async def test_an_answer_is_kept_when_the_connection_drops_after_it():
    class Dropped(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps(_delta(ended='stop', content='OK'))}\n\ndata: [DONE]\n\n".encode()
            raise httpx.ReadError("dropped")

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Dropped(), request=request)

    client = LlmClient("https://gw.example/v1", "", "writer", max_retries=0, thinking_seconds=5)
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="https://gw.example/v1")
    whole = await client.chat_completion([{"role": "user", "content": "Write them"}])
    await client.close()
    assert whole["choices"][0]["message"]["content"] == "OK"


@pytest.mark.asyncio
@pytest.mark.parametrize(("told", "sent"), [({"x-should-retry": "false"}, 2), ({"x-should-retry": "true"}, 6), ({}, 6)])
async def test_a_request_a_model_may_have_run_is_repeated_once(monkeypatch, told, sent):
    asked = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        return httpx.Response(504, headers=told, json={"error": {"code": "upstream_timeout"}})

    async def no_sleep(_delay):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    client = LlmClient("https://gw.example/v1", "", "writer", max_retries=5)
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="https://gw.example/v1")
    with pytest.raises(httpx.HTTPStatusError):
        await client.chat_completion([{"role": "user", "content": "Write them"}])
    await client.close()
    assert asked == sent


@pytest.mark.asyncio
async def test_a_model_that_only_thinks_is_given_up():
    client = _streaming_client([(0.03, _delta(reasoning="Wait. ")) for _ in range(20)], thinking_seconds=0.05)
    with pytest.raises(StillThinking):
        await client.chat_completion([{"role": "user", "content": "Write them"}])
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("last", [_delta(content="and"), {"error": {"message": "The model stopped"}}])
async def test_an_answer_that_breaks_off_is_not_taken_for_a_whole_one(last):
    client = _streaming_client([(0, _delta(content="Boats ")), (0, last)], thinking_seconds=5)
    with pytest.raises(httpx.RemoteProtocolError):
        await client.chat_completion([{"role": "user", "content": "Write them"}])
    await client.close()


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://tools.test/v1/chat/completions")
    return httpx.HTTPStatusError(
        "error", request=request, response=httpx.Response(status, request=request),
    )


@pytest.mark.parametrize(
    "exc,expected",
    [
        (_status_error(500), {"error": "HTTPStatusError", "status": 500}),
        (_status_error(429), {"error": "HTTPStatusError", "status": 429}),
        (httpx.ReadTimeout("slow"), {"error": "ReadTimeout", "status": None}),
        # A rejected request or an unreadable answer is not an outage.
        (_status_error(400), None),
        (ValueError("Unexpected LLM response format"), None),
    ],
)
def test_only_an_unanswered_request_is_a_service_failure(exc, expected):
    assert model_service_failure(exc) == expected

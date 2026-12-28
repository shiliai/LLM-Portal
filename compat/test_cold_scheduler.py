"""Issue #240 admission, protocol, upstream cancellation, and async lifecycle."""
import asyncio
import hashlib
import json
import math
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
from starlette.applications import Starlette

import compat_proxy as cp
from cold_scheduler import JobError, Limits, Scheduler, prompt_from_body, read_segments

OPENAI = "/v1/chat/completions"
ANTHROPIC = "/v1/messages"
MODEL = "local-long"
SECRET = "fixture-key-private"
PRIVATE_PROMPT = "prompt-fixture-private "
HEADERS = {"Authorization": f"Bearer {SECRET}"}
DEFAULT = Limits(mode="enforce", models=frozenset({MODEL}))
OPENAI_FIRST = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
OPENAI_DONE = b'data: [DONE]\n\n'
ANTHROPIC_FIRST = b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":"ok"}}\r\n\r\n'
ANTHROPIC_DONE = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
OPENAI_RESULT = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
ANTHROPIC_RESULT = {"type": "message", "content": [{"type": "text", "text": "ok"}]}


def payload(content="short", *, model=MODEL, stream=False, **options):
    return {"model": model, "messages": [{"role": "user", "content": content}], "stream": stream, **options}


def test_segment_estimate_and_recent_prefix_isolation():
    now = [0]
    limits = replace(DEFAULT, segments=read_segments("100:1000,1000:100,*:50"),
                     bytes_per_token=1, prefix_credit=0.9)
    scheduler = Scheduler(limits, clock=lambda: now[0])
    scope = ("key-1", "openai", MODEL)
    base = payload(PRIVATE_PROMPT * 56, tools=[{"name": "one"}])
    prompt = prompt_from_body(base, limits.bytes_per_token)
    assert limits.seconds(1000) == pytest.approx(limits.base_seconds + 0.1 + 9)
    assert limits.seconds(1050, 900) == pytest.approx(limits.base_seconds + 1 + 1)
    assert scheduler.prefix.estimate(scope, prompt).common == 0
    scheduler.prefix.success(scope, prompt)
    follow_up = {**base, "messages": [*base["messages"], {"role": "user", "content": "follow up"}], "stream": True}
    new = prompt_from_body(follow_up, 1)
    estimate = scheduler.prefix.estimate(scope, new)
    assert estimate.common > 1000
    assert estimate.cold > new.tokens - estimate.common
    assert estimate.seconds == limits.seconds(new.tokens, new.tokens - estimate.cold)
    for other in (("key-2", "openai", MODEL), ("key-1", "anthropic", MODEL), ("key-1", "openai", "other")):
        assert scheduler.prefix.estimate(other, new).common == 0
    for change in ({"tools": [{"name": "two"}]}, {"system": "new"}, {
        "messages": [*base["messages"], {"role": "developer", "content": "new"}],
    }):
        assert scheduler.prefix.estimate(scope, prompt_from_body({**base, **change}, 1)).common == 0
    now[0] = limits.prefix_ttl
    assert scheduler.prefix.estimate(scope, new).common == 0
    assert PRIVATE_PROMPT not in repr(scheduler.prefix.records)


def test_slots_budget_boundary_and_bounded_startup_probe():
    from cold_scheduler import Estimate
    now = [0]
    scope = ("key-1", "openai", MODEL)
    limits = replace(DEFAULT, short_tokens=100, probe_tokens=1000, observe_seconds=30)
    scheduler = Scheduler(limits, clock=lambda: now[0])
    assert scheduler.mode(MODEL) == "observe"
    now[0] = 30
    assert scheduler.mode(MODEL) == "enforce"
    assert scheduler.mode("other") == "off"
    assert scheduler.try_sync(scope, Estimate(1000, 0, 1000, 40), 40) == "long"
    assert scheduler.try_sync(scope, Estimate(1000, 990, 50, 10), 59) == "short"
    assert scheduler.try_sync(scope, Estimate(150, 0, 150, 5), 59) == "async_required"
    scheduler.release("short")
    scheduler.release("long")
    assert scheduler.try_sync(scope, Estimate(1001, 0, 1001, 61), 60) == "async_required"
    assert scheduler.try_sync(scope, Estimate(1000, 0, 1000, 61), 60) == "long"
    scheduler.release("long")
    assert scheduler.try_sync(scope, Estimate(1000, 0, 1000, 61), 60) == "async_required"


def history(n, branch="a"):
    return {"model": MODEL, "stream": True, "messages": [
        {"role": "assistant" if i % 2 else "user", "content": branch * (714 if i < 1024 else 841)}
        for i in range(n)
    ]}


@pytest.mark.parametrize("n", [1234, 4098])
def test_long_history_continuation_and_late_divergence(n):
    scope = ("one", "openai", MODEL)
    scheduler = Scheduler(replace(DEFAULT, short_tokens=24576))
    base = prompt_from_body(history(n), 3)
    scheduler.prefix.success(scope, base)
    for i in range(20):
        scheduler.prefix.success(scope, prompt_from_body(payload(str(i)), 3))
    other = prompt_from_body(history(1300, "b"), 3)
    scheduler.prefix.success(scope, other)
    body = history(n + 2)
    next_turn = prompt_from_body(body, 3)
    estimate = scheduler.prefix.estimate(scope, next_turn)
    assert 0 < estimate.total - estimate.common < 1000
    scheduler.long = 1
    assert scheduler.try_sync(scope, estimate, 59) == "short"
    scheduler.prefix.success(scope, next_turn)
    assert scheduler.prefix.estimate(scope, other).common > 300000
    assert len(scheduler.prefix.records[scope]) == 10
    body["messages"][1050]["content"] = "rewritten"
    divergent = scheduler.prefix.estimate(scope, prompt_from_body(body, 3))
    assert 250000 < divergent.common < 270000
    assert scheduler.try_sync(scope, divergent, 59) == "async_required"
    assert scheduler.prefix.estimate(scope, prompt_from_body({**body, "tools": [{"name": "x"}]}, 3)).common == 0


def test_prefix_history_global_bytes_bound(monkeypatch):
    import cold_scheduler as cs
    now = [0]
    scheduler = Scheduler(DEFAULT, clock=lambda: now[0])
    monkeypatch.setattr(cs, "PREFIX_BYTES", cs.ENTRY.size * 5)
    prompt = prompt_from_body(history(2), 3)
    for i in range(3):
        now[0] += 1
        scheduler.prefix.success((str(i), "openai", MODEL), prompt)
    scheduler.prefix.success(("oversized", "openai", MODEL), prompt_from_body(history(6), 3))
    assert list(scheduler.prefix.records) == [("1", "openai", MODEL), ("2", "openai", MODEL)]


def test_history_probe_scoped_rate_limit_and_cold_guard():
    now = [0]
    limits = replace(DEFAULT, history_probe_tokens=500000)
    scheduler = Scheduler(limits, clock=lambda: now[0])
    scope = ("one", "openai", MODEL)
    body = history(1234)
    prompt = prompt_from_body(body, 3)
    estimate = scheduler.prefix.estimate(scope, prompt)
    fingerprint = prompt.history_probe(body, limits)
    assert fingerprint and prompt.history_probe(body, DEFAULT) is None
    assert not prompt.history_probe({**body, "stream": False}, limits)
    assert not prompt.history_probe(body, replace(limits, history_probe_tokens=300000))
    for cold in [payload("x" * 900000, stream=True), history(10),
                 {**body, "messages": body["messages"] + [payload("x"*30000)["messages"][0]]}]:
        assert not prompt_from_body(cold, 3).history_probe(cold, limits)
    scheduler.long = 1
    assert scheduler.try_sync(scope, estimate, 59, fingerprint) == "async_required"
    scheduler.long = 0
    for branch in "abc":
        variant = history(1236, branch)
        ident = prompt_from_body(variant, 3).history_probe(variant, limits)
        assert scheduler.try_sync(scope, estimate, 59, ident) == "long"
        scheduler.release("long")
        assert scheduler.try_sync(scope, estimate, 59, ident) == "async_required"
    assert scheduler.try_sync(scope, estimate, 59, fingerprint) == "async_required"
    assert scheduler.try_sync(scope, estimate, 59, b"fourth") == "async_required"
    now[0] += limits.prefix_ttl
    assert scheduler.try_sync(scope, estimate, 59, fingerprint) == "long"


def test_history_probe_timeout_does_not_learn_or_retry(monkeypatch):
    async def test():
        calls = []

        async def upstream(req):
            calls.append(1)
            await asyncio.sleep(5)

        async with gateway(monkeypatch, upstream, history_probe_tokens=500000,
                           sync_seconds=0.2) as (http, scheduler, _):
            response = await http.post(OPENAI, json=history(64), headers=HEADERS)
            assert response.status_code == 504 and not scheduler.prefix.records
            assert scheduler.long == 0
            repeat = await http.post(OPENAI, json=history(66), headers=HEADERS)
            assert repeat.status_code == 400 and calls == [1]

    asyncio.run(test())


def test_streaming_history_probe_learns_only_after_success(monkeypatch):
    async def test():
        calls = []

        async def upstream(req):
            calls.append(len(json.loads(req.content)["messages"]))
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=OPENAI_FIRST + OPENAI_DONE)

        async with gateway(monkeypatch, upstream, history_probe_tokens=700000) as (http, scheduler, _):
            cold = await http.post(OPENAI, json=payload("a" * 900000, stream=True), headers=HEADERS)
            assert cold.status_code == 400 and not calls
            r = await http.post(OPENAI, json=history(1234), headers=HEADERS)
            assert r.status_code == 200 and scheduler.prefix.records
            scheduler.long = 1
            r = await http.post(OPENAI, json=history(1236), headers=HEADERS)
            assert r.status_code == 200 and calls == [1234, 1236]

    asyncio.run(test())


@asynccontextmanager
async def gateway(monkeypatch, upstream, **config):
    scheduler = Scheduler(replace(DEFAULT, **config))
    monkeypatch.setattr(cp, "SCHEDULER", scheduler)
    monkeypatch.setattr(cp, "schedule_capture", lambda **_kwargs: None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as ll:
        monkeypatch.setattr(cp, "client", ll)
        app = Starlette(routes=cp.ROUTES)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            try:
                yield http, scheduler, app
            finally:
                await scheduler.stop()


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, iterator):
        self.iterator = iterator
        self.closed = asyncio.Event()

    def __aiter__(self):
        return self.iterator()

    async def aclose(self):
        self.closed.set()


async def until(check):
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(0.002)


def result_for(path):
    return ANTHROPIC_RESULT if path == ANTHROPIC else OPENAI_RESULT


@pytest.mark.parametrize("path", (OPENAI, ANTHROPIC))
def test_cold_rejects_and_short_nonstream_stays_protocol_native(monkeypatch, capsys, path):
    async def test():
        calls = []
        captures = []

        async def upstream(req):
            calls.append(json.loads(req.content))
            return httpx.Response(200, json=result_for(path))

        async with gateway(monkeypatch, upstream, base_seconds=0, segments=((math.inf, 10),)) as (http, _, app):
            monkeypatch.setattr(cp, "schedule_capture", lambda **kwargs: captures.append(kwargs))
            rejected = await http.post(path, json=payload(PRIVATE_PROMPT * 200), headers=HEADERS)
            assert rejected.status_code == 400
            assert rejected.headers["x-portal-error-code"] == "async_required"
            assert rejected.headers["x-should-retry"] == "false"
            if path == ANTHROPIC:
                assert rejected.json()["type"] == "error"
            else:
                assert rejected.json()["error"]["code"] == "async_required"
            assert not calls and not captures

            ok = await http.post(path, json=payload(num_retries=99, max_retries=99,
                                                   disable_fallbacks=False, fallback_models=["elsewhere"],
                                                   model_group_retry_policy={"x": {"TimeoutErrorRetries": 99}},
                                                   stream_timeout=120, timeout=300), headers=HEADERS)
            assert ok.json() == result_for(path)
            assert len(calls) == len(captures) == 1
            assert (calls[0]["num_retries"], calls[0]["max_retries"], calls[0]["disable_fallbacks"]) == (0, 0, True)
            assert calls[0]["model_group_retry_policy"] == {}
            assert calls[0]["fallbacks"] == [] and "fallback_models" not in calls[0]
            assert "stream_timeout" not in calls[0] and "timeout" not in calls[0]

        logs = capsys.readouterr().out
        assert "compat.scheduler.first_output" in logs
        assert PRIVATE_PROMPT not in logs and SECRET not in logs

    asyncio.run(test())


@pytest.mark.parametrize("path", (OPENAI, ANTHROPIC))
def test_stream_first_waits_for_useful_content_but_tail_has_no_sync_deadline(monkeypatch, path):
    async def test():
        if path == ANTHROPIC:
            preface = b'event: ping\ndata: {"type":"ping"}\n\nevent: message_start\ndata: {"type":"message_start"}\n\n'
            first, end = ANTHROPIC_FIRST, ANTHROPIC_DONE
        else:
            preface = b': ping\n\ndata: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n'
            first, end = OPENAI_FIRST, OPENAI_DONE
        release_first = asyncio.Event()
        release_tail = asyncio.Event()
        preface_sent = asyncio.Event()
        downstream_started = asyncio.Event()

        async def upstream_stream():
            yield preface
            preface_sent.set()
            await release_first.wait()
            yield first[:12]
            yield first[12:]
            await release_tail.wait()
            yield end

        stream = ByteStream(upstream_stream)

        async def upstream(_request):
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)

        async with gateway(monkeypatch, upstream, sync_seconds=0.12, base_seconds=0, segments=((math.inf, 1e6),)) as (_, _, app):
            task = asyncio.create_task(invoke(app, path, payload(stream=True), on_response=downstream_started.set))
            await preface_sent.wait()
            assert not downstream_started.is_set()
            release_first.set()
            async with asyncio.timeout(0.12):
                await downstream_started.wait()
            await asyncio.sleep(0.15)
            assert not task.done()
            release_tail.set()
            messages = await task
            assert messages[0]["status"] == 200
            assert b"".join(msg.get("body", b"") for msg in messages) == preface + first + end
            assert stream.closed.is_set()

    asyncio.run(test())


@pytest.mark.parametrize("timing", ["pending_headers", "prelude", "nonstream_body", "after_content"])
def test_disconnect_cancels_compat_upstream_and_releases_slot(monkeypatch, timing):
    async def test():
        entered = asyncio.Event()
        disconnect = asyncio.Event()
        cancelled_headers = asyncio.Event()

        async def body():
            if timing in {"prelude", "after_content"}:
                yield OPENAI_FIRST if timing == "after_content" else b": ping\n\n"
            entered.set()
            await asyncio.Event().wait()
            yield b""

        stream = ByteStream(body)

        async def upstream(_request):
            if timing == "pending_headers":
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled_headers.set()
            return httpx.Response(200, headers={
                "Content-Type": "application/json" if timing == "nonstream_body" else "text/event-stream"
            }, stream=stream)

        async with gateway(monkeypatch, upstream) as (_, scheduler, app):
            task = asyncio.create_task(invoke(app, OPENAI, payload(stream=timing != "nonstream_body"),
                                              disconnect=disconnect))
            await entered.wait()
            assert scheduler.short == 1
            disconnect.set()
            await task
            assert (cancelled_headers if timing == "pending_headers" else stream.closed).is_set()
            assert scheduler.short == 0 and not scheduler.prefix.records

    asyncio.run(test())


@pytest.mark.parametrize("streaming", [True, False])
def test_deadline_ignores_prelude_and_waits_for_complete_nonstream(monkeypatch, streaming):
    async def test():
        calls = []

        async def body():
            yield b": ping\n\n" if streaming else b'{"choices":['
            await asyncio.Event().wait()
            yield b""

        upstream_stream = ByteStream(body)

        async def upstream(req):
            calls.append(req)
            return httpx.Response(200, headers={
                "Content-Type": "text/event-stream" if streaming else "application/json"
            }, stream=upstream_stream)

        async with gateway(monkeypatch, upstream, sync_seconds=0.03, base_seconds=0,
                           segments=((math.inf, 1e6),)) as (http, scheduler, _):
            result = await http.post(OPENAI, json=payload(stream=streaming), headers=HEADERS)
            assert result.status_code == 504
            assert result.headers["x-portal-error-code"] == "first_output_timeout"
            assert upstream_stream.closed.is_set() and len(calls) == 1
            assert scheduler.short == 0 and not scheduler.prefix.records

    asyncio.run(test())


async def invoke(app, path, body, *, on_response=lambda: None, disconnect=None, user_agent=b"test"):
    disconnect = disconnect or asyncio.Event()
    sent_request = False
    captured = []

    async def receive():
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        captured.append(message)
        if message["type"] == "http.response.start":
            on_response()

    await app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
               "http_version": "1.1", "method": "POST", "scheme": "http", "path": path,
               "raw_path": path.encode(), "query_string": b"", "root_path": "",
               "headers": [(b"authorization", HEADERS["Authorization"].encode()),
                           (b"user-agent", user_agent),
                           (b"content-type", b"application/json")],
               "client": ("127.0.0.1", 32000), "server": ("test", 8400)}, receive, send)
    return captured


def submit_headers(key=SECRET, idem="job-1"):
    return {"authorization": f"Bearer {key}", "x-portal-job-action": "submit", "idempotency-key": idem}


def control_headers(job_id, action, key=SECRET):
    return {"authorization": f"Bearer {key}", "x-portal-job-action": action, "x-portal-job-id": job_id}


DSH = {**HEADERS, "user-agent": "deepseek-harness/0.2"}
WARM = frozenset({MODEL + ":" + hashlib.sha256(SECRET.encode()).hexdigest()})


def test_auto_cold_then_hot_and_retry(monkeypatch):
    async def test():
        calls = []

        async def upstream(req):
            if req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": MODEL}]})
            calls.append(json.loads(req.content)["messages"])
            return httpx.Response(200, json=OPENAI_RESULT)
        headers = {**submit_headers(), "x-portal-job-action": "auto"}
        cold = payload("x" * 410000)
        async with gateway(monkeypatch, upstream) as (http, _, _):
            assert (await http.post(OPENAI, headers=headers, json=cold)).status_code == 400
        async with gateway(monkeypatch, upstream, auto_models=frozenset({MODEL})) as (http, sched, _):
            bad = await http.post(OPENAI, headers={**HEADERS, "x-portal-job-action": "auto"}, json=cold)
            assert bad.status_code == 400 and not calls
            pending = await http.post(OPENAI, headers=headers, json=cold)
            assert pending.status_code == 202
            job_id = pending.json()["job_id"]
            await until(lambda: sched.jobs[job_id].state == "succeeded")
            again = await http.post(OPENAI, headers=headers, json=cold)
            assert again.json()["job_id"] == job_id
            assert (await http.post(OPENAI, headers=headers, json=payload())).status_code == 409
            assert calls == [cold["messages"]]
            follow = {**cold, "messages": [*cold["messages"], {"role": "user", "content": "go"}]}
            hot = await http.post(OPENAI, headers={**headers, "idempotency-key": "hot"}, json=follow)
            assert hot.status_code == 200 and len(calls) == 2
            sched.jobs[job_id].expires = 0
            after_expiry = await http.post(OPENAI, headers=headers, json=cold)
            assert after_expiry.status_code == 200 and job_id not in sched.jobs and len(calls) == 3
            sched.long = 1
            queued = await http.post(OPENAI, headers={**headers, "idempotency-key": "busy"}, json=payload("b" * 50000))
            assert queued.status_code == 202 and len(calls) == 3
            assert (await http.post(OPENAI, headers={**headers, "idempotency-key": "short"}, json=payload())).status_code == 200
    asyncio.run(test())


def test_warm_retry_eta():
    from cold_scheduler import Job
    job = Job("id", ("key", "openai", MODEL), "idem", b"", 900, 0, None, 0, warm_seconds=470.596)
    assert job.warm_retry_after(120) == 471
    job.started = 120
    assert job.warm_retry_after(120) == 471
    assert job.warm_retry_after(420) == 171
    assert job.warm_retry_after(589) == 15
    assert job.warm_retry_after(620) == 45
    assert job.warm_retry_after(1000) == 180
    job.warm_seconds = 810
    assert job.warm_retry_after(120) == 600
    assert job.warm_retry_after(720) == 210


@pytest.mark.parametrize("warm_mode", ["legacy", "model_history", "model_single"])
def test_dsh_prewarm_dedup_and_resume(monkeypatch, capsys, warm_mode):
    async def test():
        release = asyncio.Event()
        calls = []

        async def upstream(req):
            assert req.headers["authorization"] == HEADERS["Authorization"]
            assert "x-portal-warm-retry" not in req.headers
            if req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": MODEL}]})
            body = json.loads(req.content)
            calls.append(body["messages"])
            if not body["stream"]:
                assert body["max_tokens"] == body["n"] == 1 and body["num_retries"] == 0
                assert "stream_options" not in body and "max_completion_tokens" not in body
                assert req.headers["x-litellm-enable-message-redaction"] == "true"
                await release.wait()
                return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "warm-only"}}],
                                                  "usage": {"prompt_tokens": 175029, "completion_tokens": 1}})
            assert body["max_completion_tokens"] == 64
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=OPENAI_FIRST + OPENAI_DONE)

        settings = (dict(dsh_warm=WARM, history_probe_tokens=750000) if warm_mode == "legacy"
                    else dict(dsh_warm_models=frozenset({MODEL})))
        async with gateway(monkeypatch, upstream, **settings, per_key=1,
                           sync_seconds=0.2, segments=((math.inf, 200000),), base_seconds=0) as (http, sched, _):
            request = payload("x" * 900000, stream=True) if warm_mode == "model_single" else history(1234)
            request.update(max_completion_tokens=64, stream_options={"include_usage": True})
            continuation = {**request, "messages": [*request["messages"], *history(2)["messages"]]}
            if warm_mode != "legacy":
                def reject_optimizer(*_args):
                    pytest.fail("automatic Harness prefill must preserve context")
                monkeypatch.setattr(cp.OPTIMIZER, "transform", reject_optimizer)
            pending = await http.post(OPENAI, json=request, headers=DSH)
            assert pending.status_code == 503 and pending.headers["retry-after"] == "15"
            assert pending.headers["x-portal-error-code"] == "prefix_warming"
            assert b"warm-only" not in pending.content
            jid = pending.headers["x-portal-job-id"]
            assert "job_id" not in pending.json()["error"]
            polling = await http.post(OPENAI, json=continuation, headers={**DSH, "X-Portal-Warm-Retry": "status-v1"})
            assert polling.json()["error"]["job_id"] == polling.headers["x-portal-job-id"] == jid
            assert int(polling.headers["content-length"]) == len(polling.content)
            await asyncio.sleep(0.22)
            sched.jobs[jid].warm_seconds = 470.596
            repeat = await http.post(OPENAI, json=continuation, headers={**DSH, "X-Portal-Warm-Retry": "eta-v1"})
            delay = int(repeat.headers["retry-after"])
            assert 460 <= delay <= 471 and f"after {delay} seconds" in repeat.json()["error"]["message"]
            assert repeat.headers["x-portal-job-id"] == jid
            assert calls == [request["messages"]] and not sched.prefix.records and sched.long == 1
            assert (await http.post(OPENAI, headers=control_headers(jid, "status", "other"))).status_code == 404
            release.set()
            await until(lambda: sched.long == 0)
            assert sched.jobs[jid].state == "succeeded" and sched.jobs[jid].operation is None
            result = await http.post(OPENAI, headers=control_headers(jid, "result"))
            assert result.status_code == 204 and not result.content
            follow = await http.post(OPENAI, json=continuation, headers=DSH)
            assert follow.status_code == 200 and follow.content == OPENAI_FIRST + OPENAI_DONE
            assert calls == [request["messages"], continuation["messages"]]
            assert sched.retained == len(sched.jobs[jid].warm_prompt.messages)
            if warm_mode != "legacy":
                sched.prefix.records.clear()
                cache_miss = await http.post(OPENAI, json=request, headers=DSH)
                assert cache_miss.status_code == 400 and cache_miss.headers["x-should-retry"] == "false"
                distinct = await http.post(OPENAI, json=payload("y" * 900000, stream=True), headers=DSH)
                assert distinct.status_code == 503 and distinct.headers["x-portal-error-code"] == "prefix_warming"
                assert distinct.headers["x-portal-job-id"] != jid
                await until(lambda: sched.long == 0)
                assert len(sched.jobs) == 2 and len(calls) == 3
            for job in sched.jobs.values():
                job.expires = 0
            sched.sweep()
            assert sched.retained == 0
        logs = capsys.readouterr().out
        assert SECRET not in logs and jid not in logs and "compat.scheduler.warmed" in logs

    asyncio.run(test())


def test_warm_retry_with_two_conversations_and_large_tool_definitions(monkeypatch):
    async def test():
        release = asyncio.Event()
        posts = []

        async def upstream(req):
            if req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": MODEL}]})
            posts.append(json.loads(req.content)["messages"])
            await release.wait()
            return httpx.Response(200, json={**OPENAI_RESULT, "usage": {"prompt_tokens": 250000}})

        async with gateway(monkeypatch, upstream, dsh_warm_models={MODEL}, per_key=2,
                           short_tokens=24576, sync_seconds=10) as (http, sched, _):
            tools = [{"type": "function", "function": {"name": "search", "description": "x" * 100000}}]
            a = {**history(1234), "tools": tools}
            b = {**history(1234, "b"), "tools": tools}
            first = await http.post(OPENAI, json=a, headers=DSH)
            second = await http.post(OPENAI, json=b, headers=DSH)
            assert first.headers["x-portal-job-id"] != second.headers["x-portal-job-id"]
            for original, pending in [(a, first), (b, second)]:
                messages = [*original["messages"], {"role": "user", "content": "retry"}]
                messages[3] = {"role": "assistant", "content": "refreshed"}
                retry = {**original, "messages": messages}
                response = await http.post(OPENAI, json=retry, headers=DSH)
                assert response.status_code == 503
                assert response.headers["x-portal-job-id"] == pending.headers["x-portal-job-id"]
            assert sched.long == 1 and len(sched.jobs) == 2 and not sched.prefix.records
            for change in ({"tools": []}, {"messages": [*history(1, "z")["messages"], *a["messages"][1:]]},
                           {"messages": [*a["messages"], *payload("z" * 80000)["messages"]]}):
                refused = await http.post(OPENAI, json={**a, **change}, headers=DSH)
                assert refused.status_code == 429 and "x-portal-job-id" not in refused.headers
            release.set()
            await until(lambda: sched.long == 0)
            assert posts == [a["messages"], b["messages"]]
            scope = sched.jobs[second.headers["x-portal-job-id"]].scope
            modified = prompt_from_body(retry, 3)
            assert sched.warm_match(scope, modified) is None
            assert sched.prefix.estimate(scope, modified).common < 1000

    asyncio.run(test())


def test_dsh_stale_prefix_timeout_then_one_shared_rewarm(monkeypatch):
    async def test():
        calls, release = [], asyncio.Event()

        async def upstream(req):
            if req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": MODEL}]})
            body = json.loads(req.content)
            calls.append(body["stream"])
            if len(calls) == 1:
                await asyncio.sleep(5)
            if not body["stream"]:
                await release.wait()
                return httpx.Response(200, json={**OPENAI_RESULT, "usage": {
                    "prompt_tokens": 162299, "completion_tokens": 1}})
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=OPENAI_FIRST + OPENAI_DONE)

        async with gateway(monkeypatch, upstream, dsh_warm_models={MODEL}, sync_seconds=0.25,
                           base_seconds=0, segments=((math.inf, 200000),)) as (http, sched, _):
            scope = (hashlib.sha256(SECRET.encode()).hexdigest(), "openai", MODEL)
            body = payload("a" * 550000, stream=True)
            sched.prefix.success(scope, prompt_from_body(body, 3))
            body["messages"].append({"role": "user", "content": "b" * 60000})
            headers = {**DSH, "X-Portal-Warm-Retry": "status-v1"}
            prompt = prompt_from_body(body, 3)
            assert (await http.post(OPENAI, json=body, headers=headers)).status_code == 504
            assert sched.needs_rewarm(scope, prompt)
            assert not sched.needs_rewarm(("other", *scope[1:]), prompt)
            assert not sched.needs_rewarm(scope, prompt_from_body(payload("other"), 3))
            first = await http.post(OPENAI, json=body, headers=headers)
            second = await http.post(OPENAI, json=body, headers=headers)
            assert first.status_code == second.status_code == 503
            assert first.json()["error"]["job_id"] == second.json()["error"]["job_id"]
            release.set()
            await until(lambda: sched.long == 0)
            assert not sched.needs_rewarm(scope, prompt)
            assert (await http.post(OPENAI, json=body, headers=headers)).status_code == 200
            assert calls == [True, False, True]
            sched.mark_warm_miss(scope, prompt)
            assert sched.warm_match(scope, prompt) is None
            sched.clock = lambda: math.inf
            assert not sched.needs_rewarm(scope, prompt)

    asyncio.run(test())


def test_harness_disconnect_only_detaches_waiter(monkeypatch):
    async def test():
        started, release, disconnect = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []

        async def upstream(req):
            if req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": MODEL}]})
            calls.append(json.loads(req.content)["stream"])
            if calls[-1]:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=OPENAI_FIRST + OPENAI_DONE)
            started.set()
            await release.wait()
            return httpx.Response(200, json={**OPENAI_RESULT, "usage": {
                "prompt_tokens": 150000, "completion_tokens": 1}})

        async with gateway(monkeypatch, upstream, dsh_warm_models={MODEL}) as (_, sched, app):
            task = asyncio.create_task(invoke(app, OPENAI, payload("x" * 500000, stream=True),
                                              disconnect=disconnect, user_agent=DSH["user-agent"].encode()))
            await asyncio.wait_for(started.wait(), 2)
            disconnect.set()
            assert await asyncio.wait_for(task, 2) == []
            assert sched.long == 1
            follow = payload("x" * 500000, stream=True)
            follow["messages"].append({"role": "user", "content": "next"})
            waiter = asyncio.create_task(invoke(app, OPENAI, follow, user_agent=DSH["user-agent"].encode()))
            await asyncio.sleep(0.05)
            assert not waiter.done()
            release.set()
            await until(lambda: sched.long == 0)
            assert (await waiter)[0]["status"] == 200
            assert calls == [False, True] and sched.prefix.records

    asyncio.run(test())


@pytest.mark.parametrize("headers", [DSH, {**DSH, "X-Portal-Warm-Retry": "eta-v1"}])
def test_harness_confirmed_large_prefill_resumes_without_client_retry(monkeypatch, headers):
    async def test():
        calls = []

        async def upstream(req):
            if req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": MODEL}]})
            body = json.loads(req.content)
            calls.append(body["stream"])
            if not body["stream"]:
                return httpx.Response(200, json={**OPENAI_RESULT, "usage": {
                    "prompt_tokens": 431980, "completion_tokens": 1}})
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=OPENAI_FIRST + OPENAI_DONE)

        async with gateway(monkeypatch, upstream, dsh_warm_models={MODEL}, sync_seconds=59) as (http, sched, _):
            body = payload("a" * 5600000, stream=True, tools=[{"description": "b" * 40000}])
            response = await http.post(OPENAI, json=body, headers=headers)
            assert response.status_code == 200 and response.content == OPENAI_FIRST + OPENAI_DONE
            scope = next(iter(sched.jobs.values())).scope
            body["messages"].append({"role": "user", "content": "continue"})
            current = prompt_from_body(body, 3)
            estimate = sched.prefix.estimate(scope, current)
            assert estimate.common == 431980 and 431980 < estimate.total < 432010
            assert estimate.seconds < 15
            assert (await http.post(OPENAI, json=body, headers=DSH)).status_code == 200
            assert calls == [False, True, True]
            for changed in (dict(body, tools=[]), payload("z" * 5600000, tools=body["tools"])):
                assert sched.prefix.estimate(scope, prompt_from_body(changed, 3)).common == 0
            assert sched.prefix.estimate(("other", *scope[1:]), current).common == 0
            sched.prefix.clock = lambda: math.inf
            assert sched.prefix.estimate(scope, current).common == 0

    asyncio.run(test())


def test_warm_eviction_preserves_active_and_explicit_jobs():
    async def test():
        sched = Scheduler(replace(DEFAULT, max_jobs=2, max_bytes=128, per_key=1))
        scope = ("owner", "openai", MODEL)
        sched.long = 1
        prompt = prompt_from_body(payload("input"), 3)
        explicit = sched.submit(scope, "regular", b"r", 20, None)
        sched.cancel(explicit)
        warm = sched.submit(scope, "warm", b"w", 50, None, warm_prompt=prompt)
        with pytest.raises(JobError, match="capacity"):
            sched.submit(scope, "busy", b"b", 50, None)
        sched.cancel(warm)
        with pytest.raises(JobError, match="capacity"):
            sched.submit(scope, "huge", b"h", 129, None)
        assert sched.lookup(warm.id, *scope[:2]) is warm
        new = sched.submit(scope, "new", b"n", 100, None, warm_prompt=prompt)
        assert sched.retained == 100 and sched.jobs == {explicit.id: explicit, new.id: new}
        assert (scope, "warm") not in sched.ids
        assert sched.submit(scope, "regular", b"r", 20, None) is explicit

    asyncio.run(test())


@pytest.mark.parametrize("failure", ["denied", "context", "unconfirmed", "cancel"])
def test_dsh_prewarm_does_not_credit_failure(monkeypatch, failure):
    async def test():
        async def upstream(req):
            if req.method == "GET":
                return httpx.Response(403 if failure == "denied" else 200, json={"data": [{"id": MODEL}]})
            if failure == "context":
                return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
            if failure == "cancel":
                await asyncio.sleep(30)
            return httpx.Response(200, json=OPENAI_RESULT)

        async with gateway(monkeypatch, upstream, dsh_warm=WARM, history_probe_tokens=750000) as (http, sched, _):
            request = history(1234)
            r = await http.post(OPENAI, json=request, headers=DSH)
            if failure == "denied":
                assert r.status_code == 403 and not sched.jobs
                return
            jid = r.headers["x-portal-job-id"]
            if failure == "cancel":
                await http.post(OPENAI, headers=control_headers(jid, "cancel"))
            await until(lambda: sched.long == 0)
            repeat = await http.post(OPENAI, json=request, headers=DSH)
            assert repeat.status_code == (400 if failure == "context" else 502)
            assert not sched.prefix.records and len(sched.jobs) == 1
    asyncio.run(test())


def test_dsh_prewarm_requires_exact_scope_and_history(monkeypatch):
    async def test():
        async def upstream(req):
            raise AssertionError("no upstream")
        async with gateway(monkeypatch, upstream, dsh_warm=WARM, history_probe_tokens=750000) as (http, sched, _):
            sched.long = 1
            for headers, data in [(HEADERS, history(1234)), ({**DSH, "Authorization": "Bearer other"}, history(1234)),
                                  (DSH, payload("a" * 900000, stream=True)), (DSH, {**history(1234), "stream": False})]:
                r = await http.post(OPENAI, json=data, headers=headers)
                assert r.status_code == 400 and not sched.jobs
    asyncio.run(test())


def test_dsh_warm_models_only_admits_authorized_openai_streams(monkeypatch):
    monkeypatch.setenv("COMPAT_SCHEDULER_MODE", "enforce")
    monkeypatch.setenv("COMPAT_SCHEDULER_MODELS", MODEL)
    assert not Limits.from_env().dsh_warm_models
    monkeypatch.setenv("COMPAT_SCHEDULER_DSH_WARM_MODELS", f" {MODEL} , unconfigured-model ")
    warm_models = Limits.from_env().dsh_warm_models
    assert warm_models == {MODEL}

    async def test():
        incoming = []

        async def upstream(req):
            incoming.append((req.method, req.url.path))
            assert req.method == "GET" and req.headers["authorization"] == "Bearer denied"
            return httpx.Response(200, json={"data": []})

        request = payload("z" * 410000, stream=True)
        async with gateway(monkeypatch, upstream, dsh_warm_models=warm_models) as (http, sched, _):
            for path, headers, data in [(OPENAI, HEADERS, request), (OPENAI + "?extra=1", DSH, request),
                                        (ANTHROPIC, DSH, request), (OPENAI, DSH, {**request, "stream": False})]:
                refused = await http.post(path, json=data, headers=headers)
                assert refused.status_code == 400 and refused.headers["x-portal-error-code"] == "async_required"
            assert not incoming and not sched.jobs
            refused = await http.post(OPENAI, json=request, headers={**DSH, "Authorization": "Bearer denied"})
            assert refused.status_code == 403 and refused.headers["x-portal-error-code"] == "job_model_denied"
            assert incoming == [("GET", "/v1/models")] and not sched.jobs

    asyncio.run(test())


@pytest.mark.parametrize("path", (OPENAI, ANTHROPIC))
@pytest.mark.parametrize("action", ("submit", "auto"))
def test_async_job_lossless_auth_dedup_and_stream_retrieval(monkeypatch, capsys, path, action):
    def headers(key=SECRET):
        return {**submit_headers(key), "x-portal-job-action": action}

    async def test():
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []
        original = PRIVATE_PROMPT * 7500 + "random-check: vShU3fOgB"
        first, end = (OPENAI_FIRST, OPENAI_DONE) if path == OPENAI else (ANTHROPIC_FIRST, ANTHROPIC_DONE)

        async def chunks():
            entered.set()
            await release.wait()
            yield first + end

        async def upstream(request):
            key = request.headers.get("authorization")
            if request.method == "GET":
                assert request.url.path == "/v1/models"
                if key == "Bearer invalid":
                    return httpx.Response(401, json={})
                if key == "Bearer no-model":
                    return httpx.Response(200, json={"data": []})
                return httpx.Response(200, json={"data": [{"id": MODEL}]})
            assert key in {f"Bearer {SECRET}", "Bearer other-tenant"}
            calls.append(json.loads(request.content))
            assert "x-portal-job-action" not in request.headers and "idempotency-key" not in request.headers
            assert request.headers.get("x-litellm-enable-message-redaction") == "true"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=ByteStream(chunks))

        async with gateway(monkeypatch, upstream, auto_models=frozenset({MODEL}), sync_seconds=10) as (http, scheduler, _):
            for key, code in (("invalid", 401), ("no-model", 403)):
                refused = await http.post(path, json=payload(original), headers=headers(key))
                assert refused.status_code == code
            assert not scheduler.jobs and not calls
            name = "fixture_user_tool_name"
            schema = {"type": "object"}
            if path == ANTHROPIC:
                tools = [{"name": name, "input_schema": schema}]
                choice = {"type": "any"}
            else:
                tools = [{"type": "function", "function": {"name": name, "parameters": schema}}]
                choice = "required"
            req = payload(original, stream=True, tools=tools, tool_choice=choice)
            pending = await http.post(path, json=req, headers=headers())
            assert pending.status_code == 202
            job_id = pending.json()["job_id"]
            await entered.wait()
            repeat = await http.post(path, json=req, headers=headers())
            assert repeat.json()["job_id"] == job_id
            changed = await http.post(path, json={**req, "temperature": 0.42}, headers=headers())
            assert changed.status_code == 409
            for action in ("status", "result", "cancel"):
                assert (await http.post(path, headers=control_headers(job_id, action, "other-tenant"))).status_code == 404
            alternate_path = OPENAI if path == ANTHROPIC else ANTHROPIC
            assert (await http.post(alternate_path, headers=control_headers(job_id, "result"))).status_code == 404
            pending_result = await http.post(path, headers=control_headers(job_id, "result"))
            assert pending_result.status_code == 202
            release.set()
            await until(lambda: scheduler.jobs[job_id].state == "succeeded")
            recovered = await http.post(path, headers=control_headers(job_id, "result"))
            assert recovered.status_code == 200 and recovered.content == first + end
            assert recovered.headers["content-type"] == "text/event-stream"
            assert len(calls) == 1
            assert calls[0]["messages"] == req["messages"] and calls[0]["tools"] == req["tools"]
            assert calls[0]["num_retries"] == 0 and calls[0]["timeout"] == scheduler.limits.job_seconds
            assert scheduler.jobs[job_id].operation is None and scheduler.prefix.records
            assert name not in capsys.readouterr().out

    asyncio.run(test())


def test_jobs_queue_cancellation_ttl_and_bounded_reuse():
    async def test():
        now = [0]
        scheduler = Scheduler(replace(DEFAULT, max_jobs=4, per_key=2, queue_seconds=5,
                                      result_seconds=10, max_bytes=32, max_request=16, max_result=8),
                              clock=lambda: now[0])
        scope = ("owner", "openai", MODEL)
        cancelled = asyncio.Event()

        async def blocking(_send):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        one = scheduler.submit(scope, "1", b"one", 4, blocking)
        await asyncio.sleep(0)
        two = scheduler.submit(scope, "2", b"two", 4, blocking)
        assert scheduler.submit(scope, "2", b"two", 4, blocking) is two
        with pytest.raises(JobError, match="capacity"):
            scheduler.submit(scope, "3", b"three", 4, blocking)
        other = scheduler.submit(("other", "openai", MODEL), "2", b"other", 4, blocking)
        assert other is not two
        scheduler.cancel(other)
        assert other.state == "cancelled" and scheduler.retained == 8
        now[0] = 5
        scheduler.sweep()
        assert two.state == "failed" and two.error == "job_queue_expired"
        scheduler.cancel(one)
        await until(lambda: one.state == "cancelled")
        assert cancelled.is_set() and scheduler.long == 0 and scheduler.retained == 0
        now[0] = 15
        scheduler.sweep()
        assert not scheduler.jobs and not scheduler.ids
        await scheduler.stop()

    asyncio.run(test())


def test_fast_running_cancellation_before_first_instruction_releases_slot():
    async def test():
        scheduler = Scheduler(DEFAULT)
        scope = ("owner", "openai", MODEL)

        async def unexpected(_send):
            raise AssertionError("cancelled before dispatch")

        job = scheduler.submit(scope, "1", b"x", 1, unexpected)
        scheduler.cancel(job)
        await until(lambda: job.state == "cancelled")
        assert scheduler.long == 0 and scheduler.retained == 0
        await scheduler.stop()

    asyncio.run(test())


def test_non_targets_and_count_tokens_are_transparent_and_observe_warms(monkeypatch):
    async def test():
        calls = []

        async def upstream(request):
            calls.append((request.url.path, request.content))
            if request.url.path == "/v1/messages/count_tokens":
                async def count():
                    yield b'{"input_tokens":18}'
                return httpx.Response(200, headers={"content-type": "application/json"}, stream=ByteStream(count))
            return httpx.Response(200, json=OPENAI_RESULT)

        for enabled in ("enforce", "off", "observe"):
            async with gateway(monkeypatch, upstream, mode=enabled, base_seconds=0,
                               segments=((math.inf, 1),)) as (http, scheduler, _):
                other = b'{"model":"cloud","messages":[{"role":"user","content":"x"}]}'
                assert (await http.post(OPENAI, content=other, headers=HEADERS)).status_code == 200
                assert calls[-1] == (OPENAI, other)
                count = json.dumps(payload(PRIVATE_PROMPT * 100)).encode()
                assert (await http.post("/v1/messages/count_tokens", content=count, headers=HEADERS)).status_code == 200
                assert calls[-1] == ("/v1/messages/count_tokens", count)
                if enabled == "enforce":
                    for path, body in ((OPENAI + "?model=" + MODEL, {"model": "other"}),
                                       (OPENAI, {"model": f"other,{MODEL}"}),
                                       (OPENAI, payload(api_base="http://elsewhere.invalid"))):
                        assert (await http.post(path, json=body, headers=HEADERS)).status_code == 400
                    assert calls[-1] == ("/v1/messages/count_tokens", count)
                    continue
                disabled = await http.post(OPENAI, json=payload(), headers=submit_headers())
                assert disabled.headers["x-portal-error-code"] == "jobs_disabled"
                assert calls[-1] == ("/v1/messages/count_tokens", count)
                assert (await http.post(OPENAI, content=count, headers=HEADERS)).status_code == 200
                assert calls[-1] == (OPENAI, count)
                assert bool(scheduler.prefix.records) is (enabled == "observe")

    asyncio.run(test())


@pytest.mark.parametrize("failure", ["too_large", "timeout"])
def test_async_result_limit_and_execution_timeout_close_upstream(monkeypatch, failure):
    async def test():
        async def chunks():
            if failure == "too_large":
                yield b"x" * 4096
            else:
                await asyncio.Event().wait()
                yield b""

        stream = ByteStream(chunks)

        async def upstream(request):
            if request.method == "GET":
                return httpx.Response(200, json={"data": [{"id": MODEL}]})
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=stream)

        async with gateway(monkeypatch, upstream, max_result=512, job_seconds=0.025) as (http, scheduler, _):
            submitted = await http.post(OPENAI, json=payload(), headers=submit_headers())
            job = scheduler.jobs[submitted.json()["job_id"]]
            await until(lambda: job.task is None)
            assert stream.closed.is_set()
            assert job.state == "failed" and job.operation is None
            assert job.error == {"too_large": "job_result_too_large", "timeout": "job_timeout"}[failure]
            assert scheduler.retained == 0 and scheduler.long == 0 and not scheduler.prefix.records

    asyncio.run(test())


def test_million_estimate_recent_followup_uses_free_short_lane():
    limits = replace(DEFAULT, bytes_per_token=3)
    scheduler = Scheduler(limits)
    scope = ("key-1", "openai", MODEL)
    exact = payload("abc" * 1_000_000)
    snapshot = prompt_from_body(exact, limits.bytes_per_token)
    assert snapshot.tokens >= 1_000_000
    cold = scheduler.prefix.estimate(scope, snapshot)
    assert scheduler.try_sync(scope, cold, 60) == "async_required"
    scheduler.prefix.success(scope, snapshot)
    extended = {**exact, "messages": [*exact["messages"], {"role": "user", "content": "follow-up"}]}
    warm = scheduler.prefix.estimate(scope, prompt_from_body(extended, limits.bytes_per_token))
    scheduler.long = limits.long_slots
    assert warm.seconds <= 30 and warm.cold > 30000
    assert scheduler.try_sync(scope, warm, 60) == "short"


@pytest.mark.parametrize(("path", "empty", "useful"), [
    (OPENAI, {"choices": [{"message": {}, "finish_reason": "length"}]},
     {"choices": [{"message": {"refusal": "I can't provide that."}, "finish_reason": "stop"}]}),
    (OPENAI, {"choices": [{"message": {"content": "  ", "tool_calls": [{"id": "call"}]}}]},
     {"choices": [{"message": {"tool_calls": [{"function": {"name": "get_data"}}]}}]}),
    (ANTHROPIC, {"type": "message", "content": [], "stop_reason": "max_tokens"},
     {"type": "message", "content": [{"type": "thinking", "thinking": "reasoning"}]}),
    (ANTHROPIC, {"type": "message", "content": [{"type": "text", "text": " "}]},
     {"type": "message", "content": [{"type": "tool_use", "name": "get_data", "input": {}}]}),
])
@pytest.mark.parametrize("mode", ["enforce", "observe"])
def test_empty_complete_json_preserves_protocol_without_prefix_credit(monkeypatch, capsys, path, empty, useful, mode):
    async def test():
        replies = iter((empty, useful))

        async def chunks(body):
            yield json.dumps(body).encode()

        async def upstream(_request):
            result = next(replies)
            return httpx.Response(200, headers={"Content-Type": "application/json"},
                                  stream=ByteStream(lambda: chunks(result)))

        async with gateway(monkeypatch, upstream, mode=mode) as (http, scheduler, _):
            response = await http.post(path, json=payload(), headers=HEADERS)
            assert response.status_code == 200 and response.json() == empty
            assert not scheduler.prefix.records
            assert "compat.scheduler.first_output" not in capsys.readouterr().out
            response = await http.post(path, json=payload(), headers=HEADERS)
            assert response.status_code == 200 and response.json() == useful
            assert scheduler.prefix.records
            assert "compat.scheduler.first_output" in capsys.readouterr().out

    asyncio.run(test())

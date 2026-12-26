"""In-process admission and bounded async jobs for explicitly configured local models."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Awaitable, Callable

MIB = 1024 * 1024
MAX_PREFIX_MESSAGES = 1024
Scope = tuple[str, str, str]
Send = Callable[[dict], Awaitable[None]]


def env_number(name, default, minimum, maximum, cast=int):
    value = cast(os.environ.get(f"COMPAT_SCHEDULER_{name}", str(default)))
    if not minimum <= value <= maximum:
        raise ValueError(f"COMPAT_SCHEDULER_{name} must be between {minimum} and {maximum}")
    return value


def read_segments(raw: str) -> tuple[tuple[float, float], ...]:
    segments = []
    for entry in raw.split(","):
        end, rate = entry.strip().split(":")
        end = math.inf if end == "*" else int(end)
        rate = float(rate)
        if end <= (segments[-1][0] if segments else 0) or not 0 < rate < math.inf:
            raise ValueError("invalid COMPAT_SCHEDULER_RATE_SEGMENTS")
        segments.append((end, rate))
    if segments[-1][0] != math.inf:
        raise ValueError("COMPAT_SCHEDULER_RATE_SEGMENTS must end with *:rate")
    return tuple(segments)


@dataclass(frozen=True)
class Limits:
    mode: str = "off"
    models: frozenset[str] = frozenset()
    sync_seconds: float = 60
    observe_seconds: int = 0
    base_seconds: float = 2
    segments: tuple[tuple[float, float], ...] = ((16384, 2200), (131072, 1800), (math.inf, 1200))
    bytes_per_token: float = 3
    prefix_credit: float = 0.97
    prefix_ttl: int = 900
    short_tokens: int = 8192
    probe_tokens: int = 0
    short_slots: int = 8
    long_slots: int = 1
    job_seconds: int = 1200
    queue_seconds: int = 900
    result_seconds: int = 900
    max_jobs: int = 24
    per_key: int = 2
    max_request: int = 12 * MIB
    max_result: int = 8 * MIB
    max_bytes: int = 64 * MIB

    @classmethod
    def from_env(cls):
        mode = os.environ.get("COMPAT_SCHEDULER_MODE", "off").strip().lower()
        models = frozenset(s.strip() for s in os.environ.get("COMPAT_SCHEDULER_MODELS", "").split(",") if s.strip())
        if mode not in {"off", "observe", "enforce"}:
            raise ValueError("COMPAT_SCHEDULER_MODE must be off, observe, or enforce")
        if mode == "off" or not models:
            return cls()
        number = env_number
        return cls(
            mode=mode, models=models,
            sync_seconds=number("SYNC_SECONDS", 60, 0.01, 60, float),
            observe_seconds=number("OBSERVE_SECONDS", 0, 0, 86400),
            base_seconds=number("BASE_SECONDS", 2, 0, 60, float),
            segments=read_segments(os.environ.get("COMPAT_SCHEDULER_RATE_SEGMENTS", "16384:2200,131072:1800,*:1200")),
            bytes_per_token=number("BYTES_PER_TOKEN", 3, 1, 6, float),
            prefix_credit=number("PREFIX_CREDIT", 0.97, 0, 0.98, float),
            prefix_ttl=number("PREFIX_TTL", 900, 1, 3600),
            short_tokens=number("SHORT_TOKENS", 8192, 1, 1000000),
            probe_tokens=number("PROBE_TOKENS", 0, 0, 1000000),
            short_slots=number("SHORT_SLOTS", 8, 1, 64),
            long_slots=number("LONG_SLOTS", 1, 1, 8),
            job_seconds=number("JOB_SECONDS", 1200, 1, 7200),
            queue_seconds=number("QUEUE_SECONDS", 900, 1, 7200),
            result_seconds=number("RESULT_SECONDS", 900, 1, 7200),
            max_jobs=number("MAX_JOBS", 24, 1, 128),
            per_key=number("PER_KEY", 2, 1, 16),
            max_request=number("MAX_REQUEST_BYTES", 12 * MIB, 1, 64 * MIB),
            max_result=number("MAX_RESULT_BYTES", 8 * MIB, 1, 64 * MIB),
            max_bytes=number("MAX_BYTES", 64 * MIB, 1, 256 * MIB),
        )

    def seconds(self, tokens: int, start: int = 0) -> float:
        estimated = self.base_seconds
        previous = 0
        for end, rate in self.segments:
            estimated += max(0, min(end, tokens) - max(previous, start)) / rate
            if tokens <= end:
                break
            previous = end
        return estimated


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def token_cost(value, bytes_per_token: float) -> int:
    # Count actual UTF-8 bytes before JSON escaping. Canonical JSON determines
    # identity, but escapes would otherwise inflate CJK or emoji estimates.
    return math.ceil(len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8", errors="surrogatepass"
    )) / bytes_per_token)


@dataclass(frozen=True)
class Prompt:
    root: bytes
    messages: tuple[tuple[bytes, int], ...]
    tokens: int


def prompt_from_body(body: dict, bytes_per_token: float, inline_system: bytes = b'') -> Prompt:
    messages = body.get("messages")
    if not isinstance(messages, list):
        messages = []
    # All non-message inputs invalidate the credit if changed, except options
    # that only affect delivery or output sampling/length.
    output_options = {
        "stream", "stream_options", "temperature", "top_p", "top_k", "max_tokens",
        "max_completion_tokens", "stop", "stop_sequences", "seed", "frequency_penalty",
        "presence_penalty", "logprobs", "top_logprobs", "n",
    }
    head = {key: value for key, value in body.items() if key not in output_options and key != "messages"}
    system = [
        m for m in messages if isinstance(m, dict) and m.get("role") in ("system", "developer")
    ]
    entries = []
    # Include every input field (tool arguments/results and image payloads as
    # well as text), and bound the retained fingerprint array.
    total = token_cost({key: value for key, value in body.items() if key not in output_options}, bytes_per_token)
    for message in messages[:MAX_PREFIX_MESSAGES]:
        entries.append((hashlib.sha256(canonical(message)).digest(), token_cost(message, bytes_per_token)))
    return Prompt(hashlib.sha256(canonical([head, system]) + inline_system).digest(), tuple(entries), total)


def echoed_assistant(body: dict, proto: str) -> dict | None:
    """Use the exact assistant message when the protocol exposes it without inference."""
    if proto == "anthropic":
        content = body.get("content")
        return {"role": "assistant", "content": content} if isinstance(content, list) and content else None
    choices = body.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    if isinstance(message, dict) and message.get("role") == "assistant":
        return {key: value for key, value in message.items() if value is not None}
    return None


def extended_prompt(prompt: Prompt, assistant: dict | None, bytes_per_token: float) -> Prompt:
    if not assistant or len(prompt.messages) == MAX_PREFIX_MESSAGES:
        return prompt
    size = token_cost(assistant, bytes_per_token)
    return Prompt(prompt.root, (*prompt.messages, (hashlib.sha256(canonical(assistant)).digest(), size)),
                  prompt.tokens + size)


@dataclass(frozen=True)
class Estimate:
    total: int
    common: int
    cold: int
    seconds: float


class PrefixHistory:
    """Content-free LRU, scoped to the exact credential, protocol, and public alias."""

    def __init__(self, limits: Limits, clock):
        self.limits = limits
        self.clock = clock
        self.records: OrderedDict[Scope, list[tuple[float, Prompt]]] = OrderedDict()

    def estimate(self, scope: Scope, prompt: Prompt) -> Estimate:
        recent = self.records.get(scope, [])
        common = 0
        for saved_at, observed in recent:
            if self.clock() - saved_at >= self.limits.prefix_ttl or observed.root != prompt.root:
                continue
            overlap = 0
            for (expected, _), (actual, size) in zip(observed.messages, prompt.messages):
                if expected != actual:
                    break
                overlap += size
            common = max(common, overlap)
        credited = min(prompt.tokens, int(common * self.limits.prefix_credit))
        return Estimate(prompt.tokens, common, prompt.tokens - credited, self.limits.seconds(prompt.tokens, credited))

    def success(self, scope: Scope, prompt: Prompt, assistant=None):
        recent = self.records.pop(scope, [])
        unique = (item for item in recent if item[1] != prompt)
        self.records[scope] = [(self.clock(), extended_prompt(prompt, assistant, self.limits.bytes_per_token)),
                               *list(unique)[:2]]
        while len(self.records) > 128:
            self.records.popitem(last=False)


@dataclass
class JobResult:
    status: int
    headers: list[tuple[bytes, bytes]]
    body: bytes

    @property
    def size(self):
        return len(self.body) + sum(len(name) + len(value) for name, value in self.headers)


JobOperation = Callable[[Send], Awaitable[bool]]


@dataclass
class Job:
    id: str
    scope: Scope
    idem: str
    fingerprint: bytes
    expires: float
    retained_bytes: int
    operation: JobOperation | None
    submitted: float
    started: float | None = None
    state: str = "queued"
    result: JobResult | None = None
    task: asyncio.Task | None = None
    error: str | None = None

    def public(self) -> dict:
        out = {"job_id": self.id, "status": self.state}
        if self.error:
            out["error_code"] = self.error
        return out


class JobError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class Scheduler:
    """All state transitions run on the compat worker's event loop."""

    def __init__(self, limits: Limits, clock=time.monotonic, report=None):
        self.limits = limits
        self.report = report
        self.clock = clock
        self.enforce_at = clock() + limits.observe_seconds
        self.prefix = PrefixHistory(limits, clock)
        self.probes: OrderedDict[Scope, float] = OrderedDict()
        self.jobs: dict[str, Job] = {}
        self.ids: dict[tuple[Scope, str], str] = {}
        self.retained = 0
        self.short = self.long = 0
        self.sweeper: asyncio.Task | None = None
        self.stopping = False

    def mode(self, model) -> str:
        if not isinstance(model, str) or model not in self.limits.models:
            return "off"
        if self.limits.mode == "enforce" and self.clock() < self.enforce_at:
            return "observe"
        return self.limits.mode

    def start(self):
        if self.limits.mode != "off" and self.sweeper is None:
            self.stopping = False
            self.sweeper = asyncio.create_task(self._sweep())

    async def _sweep(self):
        while True:
            await asyncio.sleep(1)
            self.sweep()

    async def stop(self):
        self.stopping = True
        tasks = [job.task for job in self.jobs.values() if job.task is not None]
        if self.sweeper is not None:
            tasks.append(self.sweeper)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.sweeper = None
        self.jobs.clear()
        self.ids.clear()
        self.retained = 0

    def try_sync(self, scope: Scope, estimate: Estimate, remaining: float) -> str:
        # A recent matching prefix still carries a miss reserve in the time
        # estimate. The ordinary lane admits small additions to that prefix.
        fresh = estimate.total - estimate.common if self.limits.prefix_credit else estimate.total
        heavy = fresh > self.limits.short_tokens
        if remaining <= 0:
            return "timeout"
        if estimate.seconds > remaining:
            probe = self.limits.probe_tokens and estimate.total <= self.limits.probe_tokens
            last = self.probes.get(scope, -math.inf)
            if not probe or self.clock() - last < self.limits.prefix_ttl or self.long >= self.limits.long_slots:
                return "async_required"
            self.probes.pop(scope, None)
            self.probes[scope] = self.clock()
            while len(self.probes) > 512:
                self.probes.popitem(last=False)
            heavy = True
        if heavy:
            if self.long >= self.limits.long_slots:
                return "async_required"
            self.long += 1
            return "long"
        if self.short >= self.limits.short_slots:
            return "busy"
        self.short += 1
        return "short"

    def release(self, lane: str):
        if lane == "short":
            self.short -= 1
        else:
            self.long -= 1
            self.sweep()

    def submit(self, scope: Scope, idem: str, fingerprint: bytes, size: int, operation: JobOperation):
        self.sweep()
        prior_id = self.ids.get((scope, idem))
        if prior_id is not None:
            previous = self.jobs[prior_id]
            if previous.fingerprint != fingerprint:
                raise JobError(409, "idempotency_conflict", "Use a new Idempotency-Key for a different request.")
            return previous
        if size > self.limits.max_request:
            raise JobError(413, "job_request_too_large", "The submitted request exceeds the async request byte limit.")
        if (self.stopping or len(self.jobs) >= self.limits.max_jobs
                or sum(job.scope[0] == scope[0] and job.state in {"queued", "running", "cancelling"}
                       for job in self.jobs.values()) >= self.limits.per_key
                or self.retained + size > self.limits.max_bytes):
            raise JobError(429, "job_queue_full", "Async capacity is full. Poll an existing job or try again later.")
        now = self.clock()
        job = Job(secrets.token_urlsafe(24), scope, idem, fingerprint, now + self.limits.queue_seconds,
                  size, operation, now)
        self.jobs[job.id] = job
        self.ids[(scope, idem)] = job.id
        self.retained += size
        self.dispatch()
        return job

    def lookup(self, job_id: str, owner: str, proto: str) -> Job:
        self.sweep()
        job = self.jobs.get(job_id)
        if job is None or job.scope[:2] != (owner, proto):
            raise JobError(404, "job_not_found", "No async job is available for this key and endpoint.")
        return job

    def cancel(self, job: Job):
        if job.state == "queued":
            self.finish(job, "cancelled")
            self.dispatch()
        elif job.state == "running":
            job.state = "cancelling"
            job.task.cancel()

    def finish(self, job: Job, state: str, *, result=None, error=None):
        self.retained -= job.retained_bytes
        job.retained_bytes = result.size if result else 0
        self.retained += job.retained_bytes
        job.operation = None
        job.state, job.result, job.error = state, result, error
        now = self.clock()
        job.expires = now + self.limits.result_seconds
        if self.report is not None:
            self.report("compat.scheduler.job_finished", protocol=job.scope[1], model=job.scope[2],
                        outcome=state, error_code=error,
                        queue_ms=round(1000 * ((job.started if job.started is not None else now) - job.submitted)),
                        execution_ms=round(1000 * (now - job.started)) if job.started is not None else None,
                        result_bytes=len(result.body) if result is not None else 0)

    def sweep(self):
        now = self.clock()
        for job in list(self.jobs.values()):
            if job.task is not None or job.expires > now:
                continue
            if job.state == "queued":
                self.finish(job, "failed", error="job_queue_expired")
            else:
                self.retained -= job.retained_bytes
                self.ids.pop((job.scope, job.idem))
                del self.jobs[job.id]
        self.dispatch()

    def dispatch(self):
        if self.stopping:
            return
        for job in self.jobs.values():
            if self.long >= self.limits.long_slots:
                break
            if job.state == "queued":
                self.long += 1
                job.state = "running"
                job.started = self.clock()
                job.task = asyncio.create_task(self.run(job))
                # A task cancelled before its first instruction still releases its slot.
                job.task.add_done_callback(lambda task, job=job: self.job_done(task, job))

    async def run(self, job: Job):
        status = 0
        headers = []
        body = bytearray()

        async def collect(message):
            nonlocal status, headers
            if message["type"] == "http.response.start":
                status, headers = message["status"], message.get("headers", [])
            else:
                chunk = message.get("body", b"")
                if (len(body) + len(chunk) > self.limits.max_result
                        or self.retained + len(chunk) > self.limits.max_bytes):
                    raise JobError(413, "job_result_too_large", "The async result exceeded its memory limit.")
                self.retained += len(chunk)
                job.retained_bytes += len(chunk)
                body.extend(chunk)

        try:
            async with asyncio.timeout(self.limits.job_seconds):
                success = await job.operation(collect)
            result = JobResult(status, headers, bytes(body))
            room = self.retained - job.retained_bytes + result.size <= self.limits.max_bytes
            if status and room and (success or not 200 <= status < 300):
                self.finish(job, "succeeded" if success else "failed", result=result)
            else:
                self.finish(job, "failed", error="job_incomplete" if room else "job_result_too_large")
        except TimeoutError:
            self.finish(job, "failed", error="job_timeout")
        except JobError as exc:
            self.finish(job, "failed", error=exc.code)
        except Exception:
            self.finish(job, "failed", error="job_upstream_error")

    def job_done(self, task: asyncio.Task, job: Job):
        job.task = None
        if task.cancelled():
            self.finish(job, "cancelled")
        else:
            task.result()
        self.release("long")

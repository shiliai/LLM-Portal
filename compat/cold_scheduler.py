"""In-process admission and bounded async jobs for explicitly configured local models."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import secrets
import struct
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable

MIB = 1024 * 1024
# 每条消息只保留摘要和长度。按总字节淘汰，不在会话中途截断。
ENTRY = struct.Struct("!32sI")
PREFIX_BYTES = 16 * MIB
PER_LANE_HISTORY = 8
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
    auto_models: frozenset[str] = frozenset()
    sync_seconds: float = 60
    observe_seconds: int = 0
    base_seconds: float = 2
    segments: tuple[tuple[float, float], ...] = ((16384, 2200), (131072, 1800), (math.inf, 1200))
    bytes_per_token: float = 3
    prefix_credit: float = 0.97
    prefix_ttl: int = 900
    short_tokens: int = 8192
    probe_tokens: int = 0
    history_probe_tokens: int = 0
    dsh_warm: frozenset[str] = frozenset()
    dsh_warm_models: frozenset[str] = frozenset()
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
            auto_models=frozenset(s.strip() for s in os.environ.get("COMPAT_SCHEDULER_AUTO_MODELS", "").split(",")
                                  if s.strip() in models),
            sync_seconds=number("SYNC_SECONDS", 60, 0.01, 60, float),
            observe_seconds=number("OBSERVE_SECONDS", 0, 0, 86400),
            base_seconds=number("BASE_SECONDS", 2, 0, 60, float),
            segments=read_segments(os.environ.get("COMPAT_SCHEDULER_RATE_SEGMENTS", "16384:2200,131072:1800,*:1200")),
            bytes_per_token=number("BYTES_PER_TOKEN", 3, 1, 6, float),
            prefix_credit=number("PREFIX_CREDIT", 0.97, 0, 0.98, float),
            prefix_ttl=number("PREFIX_TTL", 900, 1, 3600),
            short_tokens=number("SHORT_TOKENS", 8192, 1, 1000000),
            probe_tokens=number("PROBE_TOKENS", 0, 0, 1000000),
            history_probe_tokens=number("HISTORY_PROBE_TOKENS", 0, 0, 1048576),
            dsh_warm=frozenset(v.strip() for v in os.environ.get("COMPAT_SCHEDULER_DSH_WARM", "").split(",") if v.strip()),
            dsh_warm_models=frozenset(s.strip() for s in os.environ.get("COMPAT_SCHEDULER_DSH_WARM_MODELS", "").split(",")
                                      if s.strip() in models),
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
    messages: bytes
    tokens: int
    message_bytes: int
    system_bytes: int
    first_user: bytes | None
    # Difference between wire-size estimate and confirmed prefill usage.
    calibration: int | None = None

    def overlap_bytes(self, other: Prompt) -> int:
        common = 0
        for left, right in zip(ENTRY.iter_unpack(self.messages), ENTRY.iter_unpack(other.messages)):
            if left != right:
                break
            common += left[1] + 1
        return common

    def warm_overlap(self, other: Prompt, limits: Limits) -> int:
        """Rank near-identical in-flight retries only. Never use this for KV credit."""
        # Harness may refresh an earlier message and append a failure/continuation.
        # Compare aligned digests, excluding shared tools and system text from the
        # denominator so they neither inflate the delta nor identify a conversation.
        if self.first_user is None or self.first_user != other.first_user:
            return 0
        total = max(self.message_bytes, other.message_bytes) - self.system_bytes
        if total <= 0:
            return 0
        common = sum(left[1] + 1 for left, right in zip(
            ENTRY.iter_unpack(self.messages), ENTRY.iter_unpack(other.messages)
        ) if left == right) - self.system_bytes
        if common >= 0.9 * total and total - common <= limits.short_tokens * limits.bytes_per_token:
            return common
        return 0

    def history_probe(self, body: dict, limits: Limits) -> bytes | None:
        # 只探测多轮流式续写，不把单条大输入或刚追加的大文件送去试算。
        if not limits.history_probe_tokens or self.tokens > limits.history_probe_tokens:
            return None
        messages = body.get("messages")
        if body.get("stream") is not True or not isinstance(messages, list) or len(messages) < 64:
            return None
        if sum(isinstance(m, dict) and m.get("role") == "assistant" for m in messages) < 8:
            return None
        if ENTRY.unpack_from(self.messages, len(self.messages) - ENTRY.size)[1] > limits.short_tokens * limits.bytes_per_token:
            return None
        return hashlib.sha256(self.root + self.messages[:32 * ENTRY.size]).digest()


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
    entries = bytearray()
    total = token_cost({key: value for key, value in body.items() if key not in output_options}, bytes_per_token)
    message_bytes = system_bytes = 0
    first_user = None
    for message in messages:
        size = token_cost(message, 1)
        digest = hashlib.sha256(canonical(message)).digest()
        entries.extend(ENTRY.pack(digest, size))
        message_bytes += size + 1
        if first_user is None and isinstance(message, dict) and message.get("role") == "user":
            first_user = digest
        if isinstance(message, dict) and message.get("role") in ("system", "developer"):
            system_bytes += size + 1
    return Prompt(hashlib.sha256(canonical([head, system]) + inline_system).digest(), bytes(entries),
                  total, message_bytes, system_bytes, first_user)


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
    if not assistant:
        return prompt
    size = token_cost(assistant, 1)
    return Prompt(prompt.root, prompt.messages + ENTRY.pack(hashlib.sha256(canonical(assistant)).digest(), size),
                  prompt.tokens + math.ceil(size / bytes_per_token), prompt.message_bytes + size + 1,
                  prompt.system_bytes, prompt.first_user)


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
        confirmed = None
        for saved_at, observed in recent:
            if self.clock() - saved_at >= self.limits.prefix_ttl or observed.root != prompt.root:
                continue
            if (self.limits.prefix_credit and observed.calibration is not None
                    and prompt.messages.startswith(observed.messages)
                    and (confirmed is None or len(observed.messages) > len(confirmed.messages))):
                confirmed = observed
            common = max(common, prompt.overlap_bytes(observed))
        if confirmed is not None:
            # Same tools/system and entire ordered message prefix. Only the
            # appended bytes are new; never extrapolate a compression ratio.
            common = confirmed.tokens - confirmed.calibration
            total = common + max(0, prompt.tokens - confirmed.tokens)
            credited = int(common * self.limits.prefix_credit)
            return Estimate(total, common, total - credited, self.limits.seconds(total, credited))
        common = min(math.floor(common / self.limits.bytes_per_token), prompt.tokens)
        credited = min(prompt.tokens, int(common * self.limits.prefix_credit))
        return Estimate(prompt.tokens, common, prompt.tokens - credited, self.limits.seconds(prompt.tokens, credited))

    def success(self, scope: Scope, prompt: Prompt, assistant=None, *, measured_tokens=None):
        saved = extended_prompt(prompt, assistant, self.limits.bytes_per_token)
        if len(saved.messages) > PREFIX_BYTES:
            return
        now = self.clock()
        recent = self.records.pop(scope, [])
        if measured_tokens is not None:
            saved = replace(saved, calibration=prompt.tokens - measured_tokens)
        else:
            # Preserve calibration when a successful streamed continuation
            # replaces the ancestor. Never inherit from a merely similar job.
            for at, old in recent:
                if (old.calibration is not None and now - at < self.limits.prefix_ttl
                        and old.root == prompt.root and prompt.messages.startswith(old.messages)):
                    saved = replace(saved, calibration=old.calibration)
                    break
        # 续写替换祖先；长短会话分别保留名额，避免同 Key 的短任务冲掉长前缀。
        keep = [(now, saved)]
        counts = [0, 0]
        counts[saved.tokens > self.limits.short_tokens] += 1
        for at, old in recent:
            lane = old.tokens > self.limits.short_tokens
            if now - at >= self.limits.prefix_ttl or counts[lane] >= PER_LANE_HISTORY:
                continue
            if old.root == saved.root and saved.messages.startswith(old.messages):
                continue
            keep.append((at, old))
            counts[lane] += 1
        self.records[scope] = keep
        while len(self.records) > 128:
            self.records.popitem(last=False)
        retained = sum(len(p.messages) for group in self.records.values() for _, p in group)
        while retained > PREFIX_BYTES:
            oldest = min(self.records, key=lambda key: self.records[key][-1][0])
            group = self.records[oldest]
            retained -= len(group.pop()[1].messages)
            if not group:
                del self.records[oldest]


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
    warm_prompt: Prompt | None = None
    warm_seconds: float = 0
    finished: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    error: str | None = None

    def warm_retry_after(self, now: float) -> int:
        # A queued job has not spent any of its own prefill budget yet.
        # Once past the ETA, back off rather than burning retries in a burst.
        if self.started is None:
            return min(600, max(180, math.ceil(self.warm_seconds)))
        remaining = self.warm_seconds - (now - self.started)
        if remaining < 0:
            return min(180, 15 + math.ceil(-remaining))
        return min(600, max(15, math.ceil(remaining)))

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
        self.history_probes: OrderedDict[Scope, dict[bytes, float]] = OrderedDict()
        self.warm_misses: OrderedDict[tuple[Scope, bytes], float] = OrderedDict()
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

    def try_sync(self, scope: Scope, estimate: Estimate, remaining: float, history_id: bytes | None = None) -> str:
        # A recent matching prefix still carries a miss reserve in the time
        # estimate. The ordinary lane admits small additions to that prefix.
        fresh = estimate.total - estimate.common if self.limits.prefix_credit else estimate.total
        heavy = fresh > self.limits.short_tokens
        if remaining <= 0:
            return "timeout"
        if estimate.seconds > remaining:
            if self.long >= self.limits.long_slots:
                return "async_required"
            probe = self.limits.probe_tokens and estimate.total <= self.limits.probe_tokens
            now = self.clock()
            if history_id is not None and estimate.total <= self.limits.history_probe_tokens:
                recent = {k: t for k, t in self.history_probes.get(scope, {}).items()
                          if now - t < self.limits.prefix_ttl}
                if history_id in recent or len(recent) >= 3:
                    return "async_required"
                recent[history_id] = now
                self.history_probes[scope] = recent
                self.history_probes.move_to_end(scope)
                while len(self.history_probes) > 512:
                    self.history_probes.popitem(last=False)
            elif probe and now - self.probes.get(scope, -math.inf) >= self.limits.prefix_ttl:
                self.probes[scope] = now
                self.probes.move_to_end(scope)
                while len(self.probes) > 512:
                    self.probes.popitem(last=False)
            else:
                return "async_required"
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

    def submit(self, scope: Scope, idem: str, fingerprint: bytes, size: int, operation: JobOperation,
               *, warm_prompt: Prompt | None = None, warm_seconds: float = 0):
        self.sweep()
        prior_id = self.ids.get((scope, idem))
        if prior_id is not None:
            previous = self.jobs[prior_id]
            if previous.fingerprint != fingerprint:
                raise JobError(409, "idempotency_conflict", "Use a new Idempotency-Key for a different request.")
            return previous
        if size > self.limits.max_request:
            raise JobError(413, "job_request_too_large", "The submitted request exceeds the async request byte limit.")
        active = sum(job.scope[0] == scope[0] and job.state in {"queued", "running", "cancelling"}
                     for job in self.jobs.values())
        if self.stopping or active >= self.limits.per_key or not self._make_room(size):
            raise JobError(429, "job_queue_full", "Async capacity is full. Poll an existing job or try again later.")
        now = self.clock()
        job = Job(secrets.token_urlsafe(24), scope, idem, fingerprint, now + self.limits.queue_seconds,
                  size, operation, now, warm_prompt=warm_prompt, warm_seconds=warm_seconds)
        self.jobs[job.id] = job
        self.ids[(scope, idem)] = job.id
        self.retained += size
        self.dispatch()
        return job

    def _make_room(self, size: int) -> bool:
        # Only warm metadata is expendable. Keep explicit results and their
        # idempotency records intact, and don't evict anything on a rejected submit.
        count, retained = len(self.jobs), self.retained + size
        victims = []
        for job in self.jobs.values():
            if count < self.limits.max_jobs and retained <= self.limits.max_bytes:
                break
            if job.warm_prompt is not None and job.task is None and job.state in {"succeeded", "failed", "cancelled"}:
                victims.append(job)
                count -= 1
                retained -= job.retained_bytes
        if count >= self.limits.max_jobs or retained > self.limits.max_bytes:
            return False
        for job in victims:
            self._forget(job)
        return True

    def _forget(self, job: Job):
        self.retained -= job.retained_bytes
        self.ids.pop((job.scope, job.idem))
        del self.jobs[job.id]

    def lookup(self, job_id: str, owner: str, proto: str) -> Job:
        self.sweep()
        job = self.jobs.get(job_id)
        if job is None or job.scope[:2] != (owner, proto):
            raise JobError(404, "job_not_found", "No async job is available for this key and endpoint.")
        return job

    def mark_warm_miss(self, scope: Scope, prompt: Prompt):
        # Only the exact timed-out request loses its optimistic admission.
        # Keep siblings, active work and explicit async results intact.
        key = (scope, hashlib.sha256(prompt.root + prompt.messages).digest())
        self.warm_misses[key] = self.clock() + self.limits.prefix_ttl
        self.warm_misses.move_to_end(key)
        while len(self.warm_misses) > 512:
            self.warm_misses.popitem(last=False)
        prior = self.ids.get((scope, "warm:" + key[1].hex()))
        if prior and self.jobs[prior].state == "succeeded" and self.jobs[prior].task is None:
            self._forget(self.jobs[prior])

    def needs_rewarm(self, scope: Scope, prompt: Prompt) -> bool:
        key = (scope, hashlib.sha256(prompt.root + prompt.messages).digest())
        return self.warm_misses.get(key, -math.inf) > self.clock()

    def warm_match(self, scope: Scope, prompt: Prompt) -> Job | None:
        # Harness 会在重发时追加报错或新消息。近似匹配仅合并预热，不授予前缀信用。
        self.sweep()
        similar, best = None, 0
        for job in reversed(self.jobs.values()):
            old = job.warm_prompt
            if job.scope != scope or old is None or old.root != prompt.root:
                continue
            if old.messages == prompt.messages:
                return job
            if job.state in {"queued", "running"}:
                overlap = old.warm_overlap(prompt, self.limits)
                if overlap > best:
                    similar, best = job, overlap
        return similar

    def cancel(self, job: Job):
        if job.state == "queued":
            self.finish(job, "cancelled")
            self.dispatch()
        elif job.state == "running":
            job.state = "cancelling"
            job.task.cancel()

    def finish(self, job: Job, state: str, *, result=None, error=None):
        self.retained -= job.retained_bytes
        job.retained_bytes = (result.size if result else 0) + (
            len(job.warm_prompt.messages) if job.warm_prompt is not None else 0)
        self.retained += job.retained_bytes
        job.operation = None
        job.state, job.result, job.error = state, result, error
        job.finished.set()
        now = self.clock()
        retention = self.limits.result_seconds
        if job.warm_prompt is not None:
            retention = max(retention, self.limits.prefix_ttl)
        job.expires = now + retention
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
                self._forget(job)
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

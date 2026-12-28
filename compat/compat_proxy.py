#!/usr/bin/env python3
"""private-llm 协议兼容层（issue #9 / US-13 us13-v1）。

链路：nginx → compat-proxy(:8400) → litellm:4000，仅代理三条路径：
  /v1/messages  /v1/messages/count_tokens  /v1/chat/completions
其余路径不经本服务；内部容器（mcp-hub/onboardd/console）仍直连 litellm。

只做协议层确定性修复，鉴权/路由/记账仍归 LiteLLM：
  1. Anthropic 内联 system 规范化（US-13 v1）：/messages 与 /count_tokens 共用同一
     纯函数 normalize_anthropic_messages，每条内联 system 的结构化内容块合并进最近
     前一条 user 消息，无前置 user 时原地转合成 user；顶层 system、消息顺序、
     tool_use/tool_result ID、cache_control、thinking 块全部不动。
  2. 强制工具选择：单工具 required/any 改写为指定该工具（上游实测可完整恢复）；
     多工具返回稳定 400，不静默删参、不代客户端选第一个。
  3. OpenAI 流式 finish_reason 修正：已观察到 tool_calls fragments 的 choice 最终
     报 stop 时规范化为 tool_calls（仅重写该行，其余字节原样）。
  4. 上下文优化 canary（#127/#142）与图片历史裁剪（#166，吸收 #98）：策略与
     Key 白名单见 context_optimizer；图片裁剪两档——guard（全量 Key，仅当图片数
     超过模型组上限、必 400 时最旧优先裁到上限）与 canary（白名单 Key 裁到
     keep_last）。最后一条 user 消息的图片不动，除非留着仍会超上限；占位符走
     `[IMAGE_EVICTED: …]` 约定；`/count_tokens` 同规则；裁剪发生时响应带
     x-portal-images-pruned 计数头，指标记 compat.image_evict。
  5. 输出上限钳制（COMPAT_MAX_TOKENS_CAPS）：配置了上限的模型组，请求的输出 token
     上限超出即压到上限；钳制发生时响应带 x-portal-max-tokens-capped，指标记
     compat.max_tokens_clamped。未超上限的请求不受影响。
  6. 思考预算注入（COMPAT_THINKING_BUDGETS）：配置了预算的模型组，请求不带预算或
     带得更大时设为预算（上游思考到预算即被强制结束、接着作答，失控的思考循环因此
     能自行收场而不是耗尽输出上限）；客户端自带更小预算时以客户端为准。注入发生时
     响应带 x-portal-thinking-budget，指标记 compat.thinking_budget_applied。
  7. dsh 兼容预裁剪（COMPAT_DSH_PRUNE_KEYS，issue #220）：User-Agent 为 deepseek-harness
     且 key 在名单内的请求，超长工具结果按 dsh pruner 完全相同的规则提前裁好，使 dsh
     压缩时自己的裁剪不再改变后端看到的前缀；指标记 compat.dsh_prune。
  8. 前缀分歧诊断（COMPAT_PREFIX_DIAG=1，issue #220）：只读，同一 key 的连续请求发生
     中途改写时记录第一个分歧点，指标记 compat.prefix_divergence（只含长度与哈希）。

原则：请求不命中任何规则 → 原始字节透传（保护 prompt cache 前缀与上游语义）；
SSE 逐行流式转发、绝不缓冲完整响应；指标脱敏——只记规则版本/索引/哈希，
不记 API key、头值或消息正文。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
import re
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx
import uvicorn
try:
    from conversation_monitor import MONITOR, extract_credential, max_capture_bytes, schedule_capture
except ModuleNotFoundError:  # local `python compat_proxy.py` from the compat directory
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from conversation_monitor import MONITOR, extract_credential, max_capture_bytes, schedule_capture
try:
    from context_optimizer import ContextOptimizer
except ModuleNotFoundError:  # local package import from the repository root
    from compat.context_optimizer import ContextOptimizer
try:
    from dsh_prune import DshPruneConfig, apply_dsh_prune
    from prefix_diag import PrefixTracker
    from cold_scheduler import (JobError, Limits, Scheduler, canonical, echoed_assistant,
                                prompt_from_body)
    from scheduler_stream import (DisconnectAwareResponse, SSE_START_BYTES, StreamProgress,
                                  completed_json, json_object, useful_json_output)
except ModuleNotFoundError:  # local package import from the repository root
    from compat.dsh_prune import DshPruneConfig, apply_dsh_prune
    from compat.prefix_diag import PrefixTracker
    from compat.cold_scheduler import (JobError, Limits, Scheduler, canonical, echoed_assistant,
                                       prompt_from_body)
    from compat.scheduler_stream import (DisconnectAwareResponse, SSE_START_BYTES, StreamProgress,
                                         completed_json, json_object, useful_json_output)
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.middleware import Middleware
from live_requests import LiveRequests, LiveRequestsMiddleware

LITELLM_BASE = os.environ.get("LITELLM_BASE", "http://litellm:4000").rstrip("/")
COMPAT_PORT = int(os.environ.get("COMPAT_PORT", "8400"))
US13_VERSION = "us13-v1"
PROXY_PATHS = ("/v1/messages", "/v1/messages/count_tokens", "/v1/chat/completions")
OPTIMIZER = ContextOptimizer(policy_provider=MONITOR.context_optimization_policy)
LIVE_REQUESTS = LiveRequests(os.environ.get("LIVE_REQUESTS_DB") or MONITOR.db_path.with_name("live-requests.db"))


def parse_group_ints(raw: str) -> dict[str, int]:
    """`group:65536,other:32768,*:4096` → mapping；畸形条目丢弃（输出上限与思考预算共用）。"""
    values: dict[str, int] = {}
    for item in (raw or "").split(","):
        name, sep, value = item.strip().rpartition(":")
        name = name.strip()
        if not sep or not name:
            continue
        try:
            limit = int(value.strip())
        except ValueError:
            continue
        if limit >= 1:
            values[name] = limit
    return values


MAX_TOKENS_CAPS = parse_group_ints(os.environ.get("COMPAT_MAX_TOKENS_CAPS", ""))
THINKING_BUDGETS = parse_group_ints(os.environ.get("COMPAT_THINKING_BUDGETS", ""))
DSH_PRUNE = DshPruneConfig.from_env(os.environ.get("COMPAT_DSH_PRUNE_KEYS", ""),
                                    os.environ.get("COMPAT_DSH_PRUNE_PARAMS", ""))
PREFIX_TRACKER = PrefixTracker() if os.environ.get("COMPAT_PREFIX_DIAG", "0") == "1" else None

# 逐跳头 + 交给 httpx 按目标重建的头（Host/Content-Length/Accept-Encoding）；
# Authorization、x-api-key、anthropic-version、anthropic-beta、X-Forwarded-For 等一律原样透传
REQ_DROP = {
    "host", "content-length", "connection", "keep-alive", "transfer-encoding",
    "te", "trailers", "upgrade", "proxy-authenticate", "proxy-authorization", "accept-encoding",
}
RESP_DROP = {
    "content-length", "connection", "keep-alive", "transfer-encoding",
    "te", "trailers", "upgrade", "proxy-authenticate", "proxy-authorization",
}

MULTI_TOOL_MESSAGE = (
    "forced tool_choice (required / {\"type\":\"any\"}) with multiple tools is not supported "
    "by the upstream model stack: the gateway will not silently drop the directive nor pick "
    "a tool on the client's behalf. Use tool_choice auto/none, name a specific tool, "
    f"or send exactly one tool. (compat {US13_VERSION}, issue #9)"
)
UPSTREAM_MESSAGE = (
    "gateway compatibility proxy could not reach the LLM upstream; "
    "the request was not processed. Retry shortly."
)


class CompatReject(Exception):
    """协议层稳定拒绝（多工具 forced 等）：携带对客户端可判读的错误码。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def metric(event: str, **fields: Any) -> None:
    """脱敏指标行（stdout → docker logs）。绝不输出 API key、头值或消息正文。"""
    print(json.dumps({"ts": dt.datetime.now(dt.timezone.utc).isoformat(), "event": event, **fields}, ensure_ascii=False), flush=True)


SCHEDULER = Scheduler(Limits.from_env(), report=metric)


def _blocks(content: Any) -> list[Any]:
    """内容 → 结构化块列表（字符串包成 text 块；不做模糊字符串拼接）。"""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return content
    return []


def normalize_anthropic_messages(body: dict) -> dict | None:
    """US-13 v1 内联 system 规范化（纯函数、确定性：同输入逐字节同输出）。

    就地修改 body["messages"] 并返回指标；未命中（无内联 system）返回 None，
    调用方据此保持原始请求字节透传。
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return None
    if not any(isinstance(m, dict) and m.get("role") == "system" for m in messages):
        return None
    out: list[Any] = []
    merged: list[int] = []
    synthetic: list[int] = []
    last_user_at: int | None = None  # out 中的下标
    for i, msg in enumerate(messages):
        if not (isinstance(msg, dict) and msg.get("role") == "system"):
            out.append(msg)
            if isinstance(msg, dict) and msg.get("role") == "user":
                last_user_at = len(out) - 1
            continue
        blocks = _blocks(msg.get("content"))
        if last_user_at is not None:
            target = out[last_user_at]
            # 合并到最近前一条 user：保留其原块顺序，system 块按会话顺序追加在后
            target["content"] = _blocks(target.get("content")) + blocks
            merged.append(i)
        else:
            out.append({"role": "user", "content": blocks})
            last_user_at = len(out) - 1
            synthetic.append(i)
    body["messages"] = out
    canonical = json.dumps(out, separators=(",", ":"), ensure_ascii=False)
    return {
        "merged": merged,
        "synthetic": synthetic,
        # 规范化后消息的短哈希：/messages 与 /count_tokens 同输入应一致（可对账）
        "norm_hash": hashlib.sha256(canonical.encode()).hexdigest()[:12],
    }


def _single_tool_name(body: dict, proto: str) -> str | None:
    tools = body.get("tools")
    if not isinstance(tools, list) or len(tools) != 1 or not isinstance(tools[0], dict):
        return None
    tool = tools[0]
    name = (tool.get("function") or {}).get("name") if proto == "openai" else tool.get("name")
    return name if isinstance(name, str) and name else None


def rewrite_forced_tool_choice(body: dict, proto: str) -> dict | None:
    """强制工具选择兼容：单工具改写为指定该工具；多工具稳定 400。

    返回改写指标；未命中（非 forced / 工具数非 1 / 结构异常）返回 None，
    结构异常交 LiteLLM/上游按原生语义报错，不在本层发明行为。
    """
    tc = body.get("tool_choice")
    forced = tc == "required" if proto == "openai" else isinstance(tc, dict) and tc.get("type") == "any"
    if not forced:
        return None
    tools = body.get("tools")
    if not isinstance(tools, list):
        return None
    if len(tools) > 1:
        raise CompatReject(400, "forced_tool_choice_unsupported", MULTI_TOOL_MESSAGE)
    if len(tools) != 1:
        return None
    name = _single_tool_name(body, proto)
    if name is None:
        return None
    if proto == "openai":
        body["tool_choice"] = {"type": "function", "function": {"name": name}}
    else:
        rewritten = {"type": "tool", "name": name}
        if isinstance(tc, dict) and "disable_parallel_tool_use" in tc:
            rewritten["disable_parallel_tool_use"] = tc["disable_parallel_tool_use"]
        body["tool_choice"] = rewritten
    return {"from": "required" if proto == "openai" else "any", "to": name, "tools": len(tools)}


def clamp_max_tokens(body: dict, proto: str, caps: dict[str, int]) -> dict | None:
    """输出上限钳制：配置了上限的模型组，请求的输出 token 上限超出即压到上限。

    背景（2026-12-09）：DeepSeek-V4.1-Flash 在约 17 万 token 上下文里思考打转，客户端
    给的 131072 输出上限被全部烧在 reasoning 上，每次约 24 分钟才以 length 收场；
    钳到 65536 让同类失控在约 12 分钟内结束。思考是否失控由模型决定，本层只限定
    单次回复最长能跑多久。就地修改并返回 {model, capped, requested: {字段: 原值}}；
    未命中（组未配置 / 未超出 / 取值不是正整数）返回 None，调用方保持原始字节透传。
    """
    model = body.get("model")
    if not isinstance(model, str) or not model or not caps:
        return None
    cap = caps.get(model) or caps.get("*")
    if not cap:
        return None
    requested: dict[str, int] = {}
    for name in (("max_tokens", "max_completion_tokens") if proto == "openai" else ("max_tokens",)):
        value = body.get(name)
        # bool 是 int 的子类；0/负数/小数/字符串交 LiteLLM 与上游按原生语义报错
        if isinstance(value, bool) or not isinstance(value, int) or value <= cap:
            continue
        body[name] = cap
        requested[name] = value
    return {"model": model, "capped": cap, "requested": requested} if requested else None


def apply_thinking_budget(body: dict, proto: str, budgets: dict[str, int]) -> dict | None:
    """思考预算注入：配置了预算的模型组，请求不带预算或带得更大时设为预算。

    背景（2026-12-09）：DeepSeek-V4.1-Flash 思考打转时，输出上限钳制只能让它更快以
    length 收场；上游（TensorFold）支持按请求 thinking_budget——思考到预算即被强制
    结束、模型接着作答（finish=stop），对话得以自行延续。预算 ≤0 等同不限。

    落点：OpenAI 协议写顶层 thinking_budget（经 LiteLLM 直通）；Anthropic 协议写
    extra_body——顶层字段会被 Anthropic→OpenAI 转换丢弃，实测只有 extra_body 到达上游。
    客户端自带更小预算时以客户端为准；取值类型非法（非整数）时不碰，交 LiteLLM 与
    上游按原生语义报错。就地修改并返回 {model, budget, requested}（requested 为客户端
    原值，未带或原值不限时为 None）；未命中返回 None，调用方保持原始字节透传。
    """
    model = body.get("model")
    if not isinstance(model, str) or not model or not budgets:
        return None
    budget = budgets.get(model) or budgets.get("*")
    if not budget:
        return None
    extra = body.get("extra_body")
    containers = [] if proto == "anthropic" else [body]
    if isinstance(extra, dict):
        containers.append(extra)
    for container in containers:
        current = container.get("thinking_budget")
        if isinstance(current, bool):
            return None
        if isinstance(current, int):
            if 0 < current <= budget:
                return None
            container["thinking_budget"] = budget
            return {"model": model, "budget": budget, "requested": current if current > 0 else None}
        if current is not None:
            return None
    if proto == "anthropic":
        if extra is None:
            extra = {}
            body["extra_body"] = extra
        if not isinstance(extra, dict):
            return None  # extra_body 非对象：不覆盖客户端的取值
        extra["thinking_budget"] = budget
    else:
        body["thinking_budget"] = budget
    return {"model": model, "budget": budget, "requested": None}


# DeepSeek 原生 DSML 工具调用标记：forced（指定函数）路径下 vLLM 会把裸标记文本放进
# function.arguments（auto 路径则是干净 JSON）。回传历史时 vLLM 解析 arguments 期望 JSON → 400。
_DSML_INVOKE = re.compile(r"<｜DSML｜invoke name=\"([^\"]+)\">(.*?)</｜DSML｜invoke>", re.DOTALL)
_DSML_PARAM = re.compile(r"<｜DSML｜parameter name=\"([^\"]+)\"(?:\s+string=\"(true|false)\")?>(.*?)</｜DSML｜parameter>", re.DOTALL)


def parse_dsml_arguments(text: str) -> list[dict] | None:
    """DSML invoke 标记 → 参数 dict 列表（每 invoke 一个）；非 DSML 结构返回 None，绝不猜测。"""
    invokes = _DSML_INVOKE.findall(text)
    if not invokes:
        return None
    parsed: list[dict] = []
    for _name, body in invokes:
        args: dict[str, Any] = {}
        for pname, is_string, value in _DSML_PARAM.findall(body):
            value = value.strip()
            if is_string == "false":
                try:
                    args[pname] = json.loads(value)
                except ValueError:
                    args[pname] = value
            else:
                args[pname] = value
        parsed.append(args)
    return parsed


def _normalize_dsml_arguments(arguments: Any) -> str | None:
    """非法 JSON 的 arguments 若为 DSML → 紧凑 JSON；合法 JSON / 非 DSML 原样返回 None。"""
    if not isinstance(arguments, str) or "<｜DSML｜" not in arguments:
        return None
    try:
        json.loads(arguments)
        return None
    except ValueError:
        pass
    parsed = parse_dsml_arguments(arguments)
    if not parsed:
        return None
    return json.dumps(parsed[0], separators=(",", ":"), ensure_ascii=False)


def normalize_dsml_history(body: dict) -> dict | None:
    """请求侧：assistant 历史 tool_calls 中的 DSML arguments → JSON（流式响应拼回/历史遗留同样治）。"""
    changed = 0
    messages = body.get("messages")
    if not isinstance(messages, list):
        return None
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        calls = msg.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict):
                continue
            fixed = _normalize_dsml_arguments(function.get("arguments"))
            if fixed is not None:
                function["arguments"] = fixed
                changed += 1
    return {"calls": changed} if changed else None


def normalize_dsml_response(value: dict) -> bool:
    """响应侧（OpenAI 非流式）：message.tool_calls 的 DSML arguments → JSON，客户端免解析标记。"""
    changed = False
    choices = value.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        message = choice.get("message") if isinstance(choice, dict) else None
        calls = message.get("tool_calls") if isinstance(message, dict) else None
        if not isinstance(calls, list):
            continue
        for call in calls:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict):
                continue
            fixed = _normalize_dsml_arguments(function.get("arguments"))
            if fixed is not None:
                function["arguments"] = fixed
                changed = True
    return changed


class OpenAIStreamFixer:
    """OpenAI SSE finish_reason 修正状态机（逐 choice）。

    vLLM 实测：产生 tool_calls fragments 后最终 chunk 仍报 finish_reason=stop；
    该 choice 一旦见过 fragments 且最终为 stop → 改写为 tool_calls。未修改行字节原样。
    """

    def __init__(self) -> None:
        self.saw_fragments: set[int] = set()
        self.fixed: list[int] = []

    def process_line(self, raw: bytes, endpoint: str = "") -> bytes:
        stripped = raw.rstrip(b"\r\n")
        if not stripped.startswith(b"data:"):
            return raw
        data = stripped[5:].strip()
        if not data or data == b"[DONE]":
            return raw
        try:
            obj = json.loads(data)
        except ValueError:
            return raw
        choices = obj.get("choices") if isinstance(obj, dict) else None
        if not isinstance(choices, list) or not choices:
            return raw
        changed = False
        for idx, choice in enumerate(choices):
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict) and delta.get("tool_calls"):
                self.saw_fragments.add(idx)
            if choice.get("finish_reason") == "stop" and idx in self.saw_fragments:
                choice["finish_reason"] = "tool_calls"
                changed = True
                self.fixed.append(idx)
        if not changed:
            return raw
        if endpoint:
            metric("compat.finish_reason_fix", endpoint=endpoint, choices=sorted(set(self.fixed)))
        terminator = b"\r\n" if raw.endswith(b"\r\n") else (b"\n" if raw.endswith(b"\n") else b"")
        return b"data: " + json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode() + terminator


class _LineSplitter:
    """字节流 → 带换行符的行（SSE 逐行转发，跨 chunk 断行安全）。"""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf.extend(chunk)
        lines: list[bytes] = []
        while True:
            i = self._buf.find(b"\n")
            if i < 0:
                break
            lines.append(bytes(self._buf[: i + 1]))
            del self._buf[: i + 1]
        return lines

    def flush(self) -> bytes | None:
        if not self._buf:
            return None
        out = bytes(self._buf)
        self._buf.clear()
        return out


async def _passthrough(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    async for chunk in chunks:
        yield chunk


async def _captured_stream(chunks: AsyncIterator[bytes], *, request_id: str,
                           request_raw: bytes, headers: Any, path: str,
                           status_code: int, model: str, protocol: str,
                           started: float, credential: str,
                           response_content_type: str, observed=None) -> AsyncIterator[bytes]:
    """Tee a completed upstream stream into capture without delaying chunks."""
    captured = bytearray()
    capture_limit = max_capture_bytes()
    truncated = False
    try:
        async for chunk in chunks:
            if len(captured) < capture_limit:
                room = capture_limit - len(captured)
                captured.extend(chunk[:room])
                truncated = truncated or len(chunk) > room
            else:
                truncated = True
            if observed is not None:
                observed.feed(chunk)
            yield chunk
        if observed is not None:
            observed.finish()
    finally:
        schedule_capture(request_id=request_id, request_raw=request_raw,
                         response_raw=bytes(captured), headers=headers, path=path,
                         status_code=status_code, model=model, protocol=protocol,
                         started=started, credential=credential,
                         response_content_type=response_content_type,
                         response_truncated=truncated)


async def _openai_sse_rewritten(chunks: AsyncIterator[bytes], endpoint: str) -> AsyncIterator[bytes]:
    fixer = OpenAIStreamFixer()
    splitter = _LineSplitter()
    async for chunk in chunks:
        for line in splitter.feed(chunk):
            yield fixer.process_line(line, endpoint)
    tail = splitter.flush()
    if tail is not None:
        yield fixer.process_line(tail, endpoint)


def error_response(reject: CompatReject, proto: str) -> Response:
    """按协议族返回稳定错误体：OpenAI error.code / Anthropic error.type 可判读。"""
    err_type = "invalid_request_error" if reject.status == 400 else "api_error"
    if proto == "anthropic":
        payload: dict[str, Any] = {"type": "error", "error": {"type": err_type, "message": reject.message}}
    else:
        payload = {"error": {"message": reject.message, "type": err_type, "code": reject.code}}
    return Response(
        json.dumps(payload, ensure_ascii=False),
        status_code=reject.status,
        media_type="application/json",
        headers={"x-compat-rule": US13_VERSION},
    )


def forwarded_headers(headers: Any, request_id: str) -> list[tuple[str, str]]:
    """Copy request headers and establish the LiteLLM request correlation ID."""
    fwd = [(k, v) for k, v in headers.items() if k.lower() not in REQ_DROP]
    if not any(k.lower() == "x-request-id" for k, _ in fwd):
        fwd.append(("x-request-id", request_id))
    fwd.append(("accept-encoding", "identity"))
    return fwd


SCHEDULER_AUTH_HEADERS = {
    "authorization", "x-api-key", "x-litellm-api-key", "api-key", "x-goog-api-key",
    "ocp-apim-subscription-key",
}
SCHEDULED_HEADERS = {
    "content-type", "accept", "accept-encoding", "authorization", "x-api-key",
    "anthropic-version", "anthropic-beta", "openai-beta", "user-agent",
    "x-request-id", "x-forwarded-for", "x-forwarded-proto", "x-real-ip", "traceparent", "tracestate",
}
SCHEDULED_ROUTE_OVERRIDES = {
    "api_base", "base_url", "api_key", "azure_ad_token", "custom_llm_provider",
    "user_config", "router_config", "router_settings_override", "model_list",
    "deployment", "deployment_id", "specific_deployment", "fastest_response",
    "headers", "extra_headers", "extra_body", "proxy_server_request", "litellm_logging_obj",
    "litellm_credential_name", "prompt_id", "prompt_version", "prompt_variables", "prompt_template",
    "mock_response", "mock_timeout", "prompt", "model_info",
}
JOB_IDEMPOTENCY = re.compile(r"[!-~]{1,128}\Z")
JOB_ID = re.compile(r"[a-zA-Z0-9_-]{32}\Z")


def scheduler_error(exc: JobError, proto: str) -> Response:
    error_type = {
        400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
        404: "not_found_error", 409: "invalid_request_error", 413: "request_too_large",
        429: "rate_limit_error",
    }.get(exc.status, "api_error")
    error = {"type": error_type, "message": exc.message}
    if proto == "anthropic":
        payload = {"type": "error", "error": error}
    else:
        payload = {"error": {**error, "code": exc.code}}
    return JSONResponse(payload, status_code=exc.status, headers={
        "x-portal-error-code": exc.code, "x-should-retry": "false", "Cache-Control": "no-store",
    })


def scheduler_identity(request: Request) -> tuple[str, list[tuple[str, str]]]:
    auth = [(name, value) for name, value in request.headers.items() if name in SCHEDULER_AUTH_HEADERS]
    if len(auth) != 1 or auth[0][0] not in {"authorization", "x-api-key"}:
        raise JobError(401, "job_auth_required", "Send one LiteLLM credential in Authorization or x-api-key.")
    name, value = auth[0]
    if name == "authorization" and not value.lower().startswith("bearer "):
        raise JobError(401, "job_auth_required", "Send a bearer LiteLLM credential.")
    credential = value[7:].strip() if name == "authorization" else value.strip()
    if not credential or any(ch.isspace() or ch == "," for ch in credential):
        raise JobError(401, "job_auth_required", "Send one LiteLLM credential.")
    return hashlib.sha256(credential.encode()).hexdigest(), auth


async def authorize_job(key_headers: list[tuple[str, str]], model: str):
    # This is LiteLLM's filtered catalog, fetched using only the submitting
    # caller's credential. The actual POST repeats LiteLLM generation auth.
    try:
        async with asyncio.timeout(5):
            catalog = await client.get(f"{LITELLM_BASE}/v1/models", headers=key_headers)
    except (TimeoutError, httpx.HTTPError):
        raise JobError(503, "job_auth_unavailable", "LiteLLM authorization is temporarily unavailable.") from None
    if catalog.status_code in (401, 403):
        raise JobError(catalog.status_code, "job_auth_denied", "LiteLLM denied access to async jobs.")
    data = json_object(catalog.content).get("data")
    if catalog.status_code != 200 or not isinstance(data, list):
        raise JobError(503, "job_auth_unavailable", "LiteLLM authorization is temporarily unavailable.")
    if not any(isinstance(entry, dict) and entry.get("id") == model for entry in data):
        raise JobError(403, "job_model_denied", "The model is unavailable to this LiteLLM credential.")


async def limited_job_body(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise JobError(413, "job_request_too_large", "The submitted request exceeds the async request byte limit.")
        body.extend(chunk)
    return bytes(body)


async def job_control(request: Request, proto: str, action: str) -> Response:
    if action not in {"status", "result", "cancel"}:
        raise JobError(400, "invalid_job_action", "Use X-Portal-Job-Action submit, status, result or cancel.")
    owner, key_headers = scheduler_identity(request)
    job_id = request.headers.get("x-portal-job-id", "")
    if not JOB_ID.fullmatch(job_id):
        raise JobError(404, "job_not_found", "No async job is available for this key and endpoint.")
    if await limited_job_body(request, 2):
        raise JobError(400, "invalid_job_body", "Leave the body empty on async status, result and cancel.")
    job = SCHEDULER.lookup(job_id, owner, proto)
    await authorize_job(key_headers, job.scope[2])
    job = SCHEDULER.lookup(job_id, owner, proto)
    headers = {"Cache-Control": "no-store", "x-portal-job-status": job.state}
    if action == "cancel":
        SCHEDULER.cancel(job)
        headers["x-portal-job-status"] = job.state
    if action != "result":
        return JSONResponse(job.public(), headers=headers)
    if job.result is not None:
        result = Response(job.result.body, status_code=job.result.status, headers=headers)
        result.raw_headers.extend(job.result.headers)
        return result
    if job.state in {"queued", "running", "cancelling"}:
        return JSONResponse(job.public(), status_code=202, headers=headers)
    raise JobError(409, job.error or "job_cancelled", "The async job finished without an available result.")


def validate_scheduled_body(body: dict):
    if not isinstance(body.get("messages"), list) or not body["messages"]:
        raise JobError(400, "invalid_scheduled_messages", "Provide a non-empty messages array for the configured model.")
    if SCHEDULED_ROUTE_OVERRIDES.intersection(body):
        raise JobError(400, "scheduled_model_override", "Provider, prompt-template, and deployment overrides are unavailable for this model.")


class SchedulerObservation:
    def __init__(self, scope, body, started, mode, inline_system=b""):
        self.scope, self.started, self.mode = scope, started, mode
        self.prompt = prompt_from_body(body, SCHEDULER.limits.bytes_per_token, inline_system)
        self.estimate = SCHEDULER.prefix.estimate(scope, self.prompt)
        self.progress = None
        self.response = None
        self.json_overflow = False

    def mark(self, name, **fields):
        _, proto, model = self.scope
        metric(f"compat.scheduler.{name}", protocol=proto, model=model, mode=self.mode,
               elapsed_ms=round(1000 * (time.monotonic() - self.started)), **fields)

    def decision(self, outcome):
        self.mark("decision", outcome=outcome, input_tokens_estimate=self.estimate.total,
                  prefix_tokens_estimate=self.estimate.common, cold_tokens_estimate=self.estimate.cold,
                  prefill_seconds_estimate=round(self.estimate.seconds, 3),
                  long_active=SCHEDULER.long, short_active=SCHEDULER.short,
                  queued=sum(job.state == "queued" for job in SCHEDULER.jobs.values()))

    def first(self):
        self.mark("first_output")

    def complete_json(self, body: dict | None) -> bool:
        if not isinstance(body, dict) or not completed_json(body, self.scope[1]):
            return False
        if useful_json_output(body, self.scope[1]):
            self.first()
            self.success(body)
        return True

    def success(self, body=None):
        assistant = echoed_assistant(body, self.scope[1]) if body is not None else None
        SCHEDULER.prefix.success(self.scope, self.prompt, assistant)
        self.mark("complete")

    def attach(self, content_type, status):
        if status != 200:
            return None
        if content_type == "text/event-stream":
            self.progress = StreamProgress(self.scope[1], self.first)
        elif content_type == "application/json":
            self.response = bytearray()
        return self

    def feed(self, chunk):
        if self.progress is not None:
            self.progress.feed(chunk)
        elif self.response is not None and not self.json_overflow:
            if len(self.response) + len(chunk) <= SCHEDULER.limits.max_result:
                self.response.extend(chunk)
            else:
                self.json_overflow = True
                self.response.clear()

    def finish(self):
        if self.progress is not None and self.progress.useful and self.progress.complete and not self.progress.failed:
            self.success()
        elif self.response is not None and not self.json_overflow:
            self.complete_json(json_object(self.response))


async def warm_input(send, url, content, headers, scope, prompt):
    # 预热不执行工具、不返回生成结果。只有后端确认实际处理了输入才记指纹。
    async with client.stream("POST", url, headers=headers, content=content) as response:
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > 256 * 1024:
                raise JobError(502, "warm_response_too_large", "Unexpected prefill response.")
            data.extend(chunk)
        if response.status_code != 200:
            if response.status_code in (400, 413, 422) and re.search(
                    rb"context_length_exceeded|context window|maximum context|exceeds.{0,60}context|too many tokens",
                    data, re.I):
                raise JobError(400, "context_length_exceeded", "Input exceeds the model context.")
            raise JobError(502, "warm_upstream_error", "Prefill failed.")
        value = json_object(data)
        usage = value.get("usage")
        if not (completed_json(value, "openai") and isinstance(usage, dict)
                and type(usage.get("prompt_tokens")) is int and usage["prompt_tokens"] > 0
                and usage.get("completion_tokens") == 1):
            raise JobError(502, "warm_unconfirmed", "Prefill usage was not confirmed.")
    SCHEDULER.prefix.success(scope, prompt, measured_tokens=usage["prompt_tokens"])
    SCHEDULER.warm_misses.pop((scope, hashlib.sha256(prompt.root + prompt.messages).digest()), None)
    metric("compat.scheduler.warmed", model=scope[2], prompt_tokens=usage["prompt_tokens"])
    await emit_response(send, 204, [], b"")
    return True


async def prefix_ready(send):
    err = scheduler_error(JobError(503, "prefix_ready", "Input cache updated. Retry now."), "openai")
    err.headers["retry-after"] = "1"
    err.headers["x-should-retry"] = "true"
    await emit_response(send, err.status_code, err.raw_headers, err.body)
    return True


async def enqueue_warm(send, observation, url, wire, headers, key_headers, deadline, *, retry_mode):
    scope, prompt = observation.scope, observation.prompt
    limits = SCHEDULER.limits
    try:
        async with asyncio.timeout_at(deadline):
            await authorize_job(key_headers, scope[2])
        job = SCHEDULER.warm_match(scope, prompt)
        estimate = SCHEDULER.prefix.estimate(scope, prompt)
        forced = SCHEDULER.needs_rewarm(scope, prompt)
        if not forced and estimate.seconds <= deadline - asyncio.get_running_loop().time():
            observation.estimate = estimate
            return False
        if not forced and estimate.seconds < observation.estimate.seconds and estimate.seconds <= limits.sync_seconds:
            return await prefix_ready(send)
        new_warm = job is None
        if new_warm:
            wire = dict(wire)
            for key in ("stream_options", "max_completion_tokens", "stop", "stop_sequences", "best_of"):
                wire.pop(key, None)
            wire.update(stream=False, n=1, max_tokens=1, timeout=limits.job_seconds)
            content = json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode()
            headers = [(k, v) for k, v in headers if k not in ("accept", "x-request-id")]
            headers.extend([("accept", "application/json"), ("x-litellm-enable-message-redaction", "true")])
            size = len(content) + len(prompt.messages) + len(url) + sum(len(k)+len(v) for k, v in headers) + 1024
            if len(content) > limits.max_request:
                raise JobError(413, "job_request_too_large", "Input exceeds prefill size limit.")
            async def perform(collect):
                return await warm_input(collect, url, content, headers, scope, prompt)

            digest = hashlib.sha256(prompt.root + prompt.messages).digest()
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            job = SCHEDULER.submit(scope, "warm:" + digest.hex(), digest, size, perform,
                                   warm_prompt=prompt, warm_seconds=limits.seconds(prompt.tokens) if forced else estimate.seconds)
        # Join queued and running jobs, including appended turns. A fuzzy
        # deduplication match is never evidence of a cached prefix.
        if (scope[2] in limits.dsh_warm_models and job.state in ("queued", "running")
                and prompt.messages.startswith(job.warm_prompt.messages)):
            grace = min(12 if new_warm or retry_mode in ("eta-v1", "status-v1") else 40,
                        deadline - asyncio.get_running_loop().time() - 15)
            if grace > 0:
                try:
                    await asyncio.wait_for(job.finished.wait(), timeout=grace)
                except TimeoutError:
                    pass
                if job.state == "succeeded":
                    refreshed = SCHEDULER.prefix.estimate(scope, prompt)
                    if refreshed.seconds <= deadline - asyncio.get_running_loop().time():
                        observation.estimate = refreshed
                        return False
                    if refreshed.seconds <= limits.sync_seconds:
                        return await prefix_ready(send)
        if job.state in ("queued", "running"):
            delay = job.warm_retry_after(SCHEDULER.clock()) if retry_mode == "eta-v1" else 15
            err = scheduler_error(JobError(503, "prefix_warming",
                                  f"Local input cache is warming. Retry this conversation after {delay} seconds."), "openai")
            err.headers["retry-after"] = str(delay)
            err.headers["x-should-retry"] = "true"
            err.headers["x-portal-job-id"] = job.id
            err.headers["x-portal-job-status"] = job.state
            if retry_mode == "status-v1":
                # Harness 0.2 exposes the error JSON but drops response headers.
                payload = json.loads(err.body)
                payload["error"]["job_id"] = job.id
                del err.headers["content-length"]
                err = JSONResponse(payload, status_code=503, headers=err.headers)
        elif job.error == "context_length_exceeded":
            err = scheduler_error(JobError(400, job.error, "Input exceeds the model context."), "openai")
        elif job.state == "succeeded":
            err = scheduler_error(JobError(400, "async_required", "The remaining input exceeds the synchronous budget."), "openai")
        else:
            err = scheduler_error(JobError(502, job.error or "warm_cancelled", "Local prefill did not complete."), "openai")
    except TimeoutError:
        err = scheduler_error(JobError(504, "first_output_timeout", "The synchronous first-output budget expired."), "openai")
    except JobError as exc:
        err = scheduler_error(exc, "openai")
    await emit_response(send, err.status_code, err.raw_headers, err.body)
    return True


async def emit_response(send, status, headers, body):
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def emit_scheduler_error(send, proto, status, code, message):
    err = scheduler_error(JobError(status, code, message), proto)
    await emit_response(send, err.status_code, err.raw_headers, err.body)


def scheduled_proxy(request, url, proto, body, original, forwarded, headers, additions, started, owner,
                    key_headers, job_action, credential, request_id, inline_system, dsh_warm_mode):
    model = body["model"]
    scope = (owner, proto, model)
    async_job = job_action == "submit"
    scheduled_headers = [(key, value) for key, value in headers if key in SCHEDULED_HEADERS]
    try:
        observation = SchedulerObservation(scope, body, started, "async" if async_job else "enforce", inline_system)
    except (ValueError, RecursionError):
        return scheduler_error(JobError(400, "invalid_scheduled_body", "Provide valid JSON for the configured model."),
                               proto)
    if job_action == "auto":
        auto_key = request.headers.get("idempotency-key", "")
        if not JOB_IDEMPOTENCY.fullmatch(auto_key):
            return scheduler_error(JobError(400, "job_idempotency_required", "Supply a valid Idempotency-Key."), proto)
        # A completed job can itself make this retry look hot. Preserve its
        # identity and run the normal fingerprint and authorization checks.
        SCHEDULER.sweep()
        existing = (scope, hashlib.sha256(auto_key.encode()).hexdigest()) in SCHEDULER.ids
        estimate = observation.estimate
        remaining = SCHEDULER.limits.sync_seconds - (time.monotonic() - started)
        fresh = estimate.total - estimate.common if SCHEDULER.limits.prefix_credit else estimate.total
        occupied = fresh > SCHEDULER.limits.short_tokens and SCHEDULER.long >= SCHEDULER.limits.long_slots
        async_job = existing or estimate.seconds > remaining or occupied
        if async_job:
            observation.mode = "async"
    wire = dict(body)
    wire.update(num_retries=0, max_retries=0, disable_fallbacks=True, model_group_retry_policy={},
                fallbacks=[], context_window_fallbacks=[], content_policy_fallbacks=[])
    for key in ("timeout", "stream_timeout", "request_timeout", "retry_policy", "fallback_models"):
        wire.pop(key, None)
    if async_job:
        scheduled_headers.append(("x-litellm-enable-message-redaction", "true"))
        wire.update(timeout=SCHEDULER.limits.job_seconds, stream_timeout=SCHEDULER.limits.job_seconds)
    try:
        content = json.dumps(wire, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, RecursionError):
        return scheduler_error(JobError(400, "invalid_scheduled_body", "Provide valid UTF-8 JSON."), proto)
    wants_stream = body.get("stream") is True

    if async_job:
        # Snapshot only compact request data for the queued callback. Names
        # and query values are hashed with the transformed body for dedupe.
        semantic_headers = [(key, value) for key, value in scheduled_headers
                            if key in {"content-type", "anthropic-version", "anthropic-beta", "openai-beta"}]
        fingerprint = hashlib.sha256(canonical([hashlib.sha256(forwarded).hexdigest(), request.url.query,
                                                sorted(semantic_headers)])).digest()
        idem_value = request.headers.get("idempotency-key", "")
        if not JOB_IDEMPOTENCY.fullmatch(idem_value):
            return scheduler_error(JobError(400, "job_idempotency_required",
                                            "Supply an Idempotency-Key of 1–128 visible ASCII characters."), proto)
        idem = hashlib.sha256(idem_value.encode()).hexdigest()
        size = (len(content) + len(url) + sum(len(key) + len(value) for key, value in scheduled_headers)
                + len(observation.prompt.messages) + 1024)
        async def perform(send):
            return await execute_scheduled(send, url, content, scheduled_headers, additions, wants_stream,
                                           observation, deadline=None, result_limit=SCHEDULER.limits.max_result)

        async def submit(send):
            try:
                await authorize_job(key_headers, model)
                job = SCHEDULER.submit(scope, idem, fingerprint, size, perform)
                observation.decision(f"job_{job.state}")
                response = JSONResponse(job.public(), status_code=202,
                                        headers={"Cache-Control": "no-store", "x-portal-job-status": job.state})
            except JobError as exc:
                observation.decision(exc.code)
                response = scheduler_error(exc, proto)
            await emit_response(send, response.status_code, response.raw_headers, response.body)

        return DisconnectAwareResponse(submit)

    remaining = SCHEDULER.limits.sync_seconds - (time.monotonic() - started)
    deadline = asyncio.get_running_loop().time() + remaining
    live_id = request.scope.get("live_request_id")

    async def synchronous(send):
        history_id = observation.prompt.history_probe(body, SCHEDULER.limits)
        remaining = deadline - asyncio.get_running_loop().time()
        can_warm = dsh_warm_mode == "dsh_warm" or (dsh_warm_mode == "history_warm" and history_id is not None)
        if (can_warm and remaining > 0 and (remaining < observation.estimate.seconds
                or SCHEDULER.needs_rewarm(scope, observation.prompt))):
            observation.decision(dsh_warm_mode)
            retry_mode = request.headers.get("x-portal-warm-retry")
            if await enqueue_warm(send, observation, url, wire, scheduled_headers, key_headers, deadline,
                                  retry_mode=retry_mode):
                return
            remaining = deadline - asyncio.get_running_loop().time()
        lane = SCHEDULER.try_sync(scope, observation.estimate, remaining, history_id)
        probing = lane == "long" and observation.estimate.seconds > remaining
        observation.decision("probe" if probing else lane)
        if lane == "async_required":
            await emit_scheduler_error(send, proto, 400, lane,
                                       "The synchronous budget is unavailable for this request. "
                                       "Submit it as an async job with X-Portal-Job-Action: submit and an Idempotency-Key.")
        elif lane == "busy":
            await emit_scheduler_error(send, proto, 429, "scheduler_busy", "The ordinary request slots are busy.")
        elif lane == "timeout":
            await emit_scheduler_error(send, proto, 504, "first_output_timeout", "The synchronous first-output budget expired.")
        else:
            captured = bytearray()
            capture_limit = max_capture_bytes()
            truncated = False
            status = None
            content_type = ""

            async def forward(message):
                nonlocal status, content_type, truncated
                if message["type"] == "http.response.start":
                    supplied = Headers(raw=message["headers"])
                    if "x-portal-error-code" not in supplied:
                        status = message["status"]
                        content_type = supplied.get("content-type", "").split(";", 1)[0]
                elif status is not None:
                    chunk = message.get("body", b"")
                    room = capture_limit - len(captured)
                    captured.extend(chunk[:room])
                    truncated |= len(chunk) > room
                await send(message)

            try:
                await execute_scheduled(forward, url, content, scheduled_headers, additions, wants_stream,
                                        observation, deadline=deadline, result_limit=None, live_id=live_id,
                                        rewarm_on_timeout=can_warm)
            except asyncio.CancelledError:
                observation.mark("cancelled")
                raise
            finally:
                SCHEDULER.release(lane)
                if status is not None:
                    schedule_capture(request_id=request_id, request_raw=original, response_raw=bytes(captured),
                                     headers=request.headers, path=request.url.path, status_code=status,
                                     model=model, protocol=proto, started=started, credential=credential,
                                     response_content_type=content_type, response_truncated=truncated)

    return DisconnectAwareResponse(synchronous)


async def execute_scheduled(send, url, content, headers, additions, wants_stream, observation, *, deadline,
                            result_limit, live_id=None, rewarm_on_timeout=False):
    proto = observation.scope[1]
    upstream = None
    started_response = False
    try:
        async with asyncio.timeout_at(deadline) as first_budget:
            outgoing = client.build_request("POST", url, headers=headers, content=content)
            upstream = await client.send(outgoing, stream=True)
            status = upstream.status_code
            content_type = upstream.headers.get("content-type", "").split(";", 1)[0].strip()
            response_headers = [(key, value) for key, value in upstream.headers.raw
                                if key.decode().lower() not in (RESP_DROP | {"content-encoding", "cache-control"})]
            if result_limit is not None:
                response_headers = [(key, value) for key, value in response_headers
                                    if key.lower() in {b"content-type", b"x-request-id"}]
            response_headers.extend(additions)
            chunks = upstream.aiter_bytes()
            if not 200 <= status < 300 or (content_type != "text/event-stream" and not wants_stream):
                data = bytearray()
                async for chunk in chunks:
                    if result_limit is not None and len(data) + len(chunk) > result_limit:
                        raise JobError(413, "job_result_too_large", "The async result exceeded its memory limit.")
                    data.extend(chunk)
                value = json_object(data)
                success = status == 200 and completed_json(value, proto)
                if status == 200 and not success:
                    await emit_scheduler_error(send, proto, 502, "ineffective_upstream_response",
                                               "LiteLLM returned no usable completion.")
                    return False
                first_budget.reschedule(None)
                useful = success and useful_json_output(value, proto)
                if useful:
                    observation.first()
                if success:
                    LIVE_REQUESTS.usage(live_id, value)
                    if proto == "openai" and normalize_dsml_response(value):
                        data = json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()
                await emit_response(send, status, response_headers, bytes(data))
                if useful:
                    observation.success(value)
                return success
            if content_type != "text/event-stream":
                await emit_scheduler_error(send, proto, 502, "ineffective_upstream_response",
                                           "LiteLLM did not return the requested SSE stream.")
                return False

            if proto == "openai":
                chunks = _openai_sse_rewritten(chunks, "/v1/chat/completions")
            progress = StreamProgress(proto, observation.first)
            pending = bytearray()
            async for chunk in chunks:
                progress.feed(chunk)
                if not started_response:
                    if progress.failed or (progress.complete and not progress.useful):
                        break
                    if not progress.useful:
                        if len(pending) + len(chunk) > SSE_START_BYTES:
                            break
                        pending.extend(chunk)
                        continue
                    first_budget.reschedule(None)
                    await send({"type": "http.response.start", "status": status, "headers": response_headers})
                    started_response = True
                    if pending:
                        await send({"type": "http.response.body", "body": bytes(pending), "more_body": True})
                        pending.clear()
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            if not started_response:
                await emit_scheduler_error(send, proto, 502, "ineffective_upstream_response",
                                           "LiteLLM returned no effective SSE output.")
                return False
            await send({"type": "http.response.body", "body": b""})
            success = progress.complete and not progress.failed
            if success:
                observation.success()
            return success
    except TimeoutError:
        if deadline is None:
            raise
        rewarm = (rewarm_on_timeout and not started_response and
                  observation.prompt.tokens > SCHEDULER.limits.short_tokens)
        if rewarm:
            SCHEDULER.mark_warm_miss(observation.scope, observation.prompt)
        observation.mark("first_output_timeout", rewarm_on_retry=rewarm)
        await emit_scheduler_error(send, proto, 504, "first_output_timeout",
                                   "The synchronous first-output budget expired. Use async submission for long inputs.")
        return False
    except httpx.HTTPError as exc:
        observation.mark("upstream_error", error=type(exc).__name__)
        if not started_response:
            await emit_scheduler_error(send, proto, 502, "scheduler_upstream_error", "LiteLLM did not complete this request.")
        else:
            await send({"type": "http.response.body", "body": b""})
        return False
    finally:
        if upstream is not None:
            await upstream.aclose()


async def compat_proxy(request: Request) -> Response:
    path = request.url.path
    query = request.url.query
    proto = "anthropic" if path.startswith("/v1/messages") else "openai"
    url = LITELLM_BASE + path + (f"?{query}" if query else "")
    started = time.monotonic()
    is_generation = request.method == "POST" and not path.endswith("/count_tokens")
    job_action = request.headers.get("x-portal-job-action", "") if is_generation else ""
    if job_action and (SCHEDULER.limits.mode != "enforce" or SCHEDULER.clock() < SCHEDULER.enforce_at):
        return scheduler_error(JobError(503, "jobs_disabled", "Async jobs are unavailable while scheduling is disabled or observing."),
                               proto)
    try:
        if job_action in ("submit", "auto"):
            raw = await limited_job_body(request, SCHEDULER.limits.max_request)
        elif job_action:
            return await job_control(request, proto, job_action)
        else:
            raw = await request.body()
    except JobError as exc:
        return scheduler_error(exc, proto)
    credential = extract_credential(request.headers)
    request_id = request.headers.get("x-request-id") or request.headers.get("x-litellm-call-id") or request.scope.get("live_request_id") or f"req_{time.time_ns()}"

    out_body = raw
    images_pruned = 0
    cap_info = None
    budget_info = None
    try:
        parsed = json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        parsed = None
    model = parsed.get("model") if isinstance(parsed, dict) else None
    mode = SCHEDULER.mode(model) if is_generation else "off"
    if job_action == "auto" and (mode != "enforce" or model not in SCHEDULER.limits.auto_models):
        return scheduler_error(JobError(400, "job_model_unavailable", "Automatic jobs are disabled for this model."), proto)
    if mode != "enforce" and job_action == "submit":
        return scheduler_error(JobError(400, "job_model_unavailable",
                                        "Async jobs require an explicitly enabled local model."), proto)
    if is_generation:
        query_models = request.query_params.getlist("model")
        batch = isinstance(model, str) and "," in model and any(
            SCHEDULER.mode(alias.strip()) == "enforce" for alias in model.split(",")
        )
        if batch or (query_models and (mode == "enforce" or any(
                SCHEDULER.mode(value) == "enforce" for value in query_models))):
            return scheduler_error(JobError(400, "scheduled_model_override",
                                            "Use one model in the request body and omit the model query parameter."), proto)
    if mode == "enforce":
        try:
            owner, key_headers = scheduler_identity(request)
            validate_scheduled_body(parsed)
        except JobError as exc:
            return scheduler_error(exc, proto)
    dsh_warm_mode = None
    if (mode == "enforce" and not job_action and proto == "openai" and not query and parsed.get("stream") is True
            and request.headers.get("user-agent", "").lower().startswith("deepseek-harness/")):
        if model in SCHEDULER.limits.dsh_warm_models:
            dsh_warm_mode = "dsh_warm"
        elif f"{model}:{owner}" in SCHEDULER.limits.dsh_warm:
            dsh_warm_mode = "history_warm"
    await LIVE_REQUESTS.describe(request.scope.get("live_request_id"),
                                 model=parsed.get("model") if isinstance(parsed, dict) else "",
                                 streaming=isinstance(parsed, dict) and parsed.get("stream") is True,
                                 body=parsed if isinstance(parsed, dict) else None, request_bytes=len(raw))
    inline_system = b""
    if isinstance(parsed, dict):
        if mode != "off" and proto == "anthropic" and isinstance(parsed.get("messages"), list):
            system_messages = [item for item in parsed["messages"]
                               if isinstance(item, dict) and item.get("role") in ("system", "developer")]
            inline_system = hashlib.sha256(canonical(system_messages)).digest()
        try:
            tc_info = rewrite_forced_tool_choice(parsed, proto)
        except CompatReject as exc:
            metric("compat.reject", endpoint=path, reason=exc.code, tools=len(parsed.get("tools") or []))
            return error_response(exc, proto)
        sys_info = normalize_anthropic_messages(parsed) if proto == "anthropic" else None
        dsml_info = normalize_dsml_history(parsed) if proto == "openai" else None
        dsh_info = None
        preserve_input = job_action or dsh_warm_mode == "dsh_warm"
        if not preserve_input and DSH_PRUNE.enabled_for(credential, request.headers.get("user-agent")):
            dsh_info = apply_dsh_prune(parsed, proto, DSH_PRUNE)
        optimization_info = {"enabled": False}
        if not preserve_input:
            parsed, optimization_info = OPTIMIZER.transform(parsed, credential)
        cap_info = clamp_max_tokens(parsed, proto, MAX_TOKENS_CAPS)
        # count_tokens 不生成，没有思考可限
        if not path.endswith("/count_tokens"):
            budget_info = apply_thinking_budget(parsed, proto, THINKING_BUDGETS)
        if tc_info or sys_info or dsml_info or cap_info or budget_info or dsh_info:
            out_body = json.dumps(parsed, separators=(",", ":"), ensure_ascii=False).encode()
            if tc_info:
                if mode != "off":
                    tc_info.pop("to", None)
                metric("compat.tool_choice_rewrite", endpoint=path, **tc_info)
            if sys_info:
                metric("compat.transform", rule=US13_VERSION, endpoint=path, **sys_info)
            if dsml_info:
                metric("compat.dsml_args_normalized", endpoint=path, side="request", **dsml_info)
            if cap_info:
                metric("compat.max_tokens_clamped", endpoint=path, model=cap_info["model"],
                       capped=cap_info["capped"], requested=cap_info["requested"])
            if budget_info:
                metric("compat.thinking_budget_applied", endpoint=path, model=budget_info["model"],
                       budget=budget_info["budget"], requested=budget_info["requested"])
            if dsh_info:
                metric("compat.dsh_prune", endpoint=path, model=parsed.get("model"), **dsh_info)
        if optimization_info["enabled"] and optimization_info["changed"]:
            out_body = json.dumps(parsed, separators=(",", ":"), ensure_ascii=False).encode()
            if optimization_info["mode"] != "off":
                metric("compat.context_optimized", endpoint=path,
                       mode=optimization_info["mode"], bytes_saved=optimization_info["bytes_saved"],
                       tool_result_bytes_saved=optimization_info["tool_result_bytes_saved"],
                       fallback_never_worse=optimization_info["fallback_never_worse"],
                       rule_hits=optimization_info["rule_hits"])
        image_evict = optimization_info.get("image_evict") if isinstance(optimization_info, dict) else None
        if isinstance(image_evict, dict) and image_evict.get("active") and image_evict.get("pruned"):
            images_pruned = int(image_evict["pruned"])
            # 独立事件：图片字节是 MB 级，混进 context_optimized 会淹没文本压缩对照
            metric("compat.image_evict", endpoint=path,
                   tier=image_evict.get("tier"), model=image_evict.get("model"),
                   max_images=image_evict.get("max_images"), target=image_evict.get("target"),
                   total=image_evict.get("total"), pruned=images_pruned,
                   kept=image_evict.get("kept"),
                   last_user_degraded=image_evict.get("last_user_degraded"),
                   bytes_removed=image_evict.get("bytes_removed", 0))

    if not job_action and PREFIX_TRACKER is not None and isinstance(parsed, dict) and not path.endswith("/count_tokens"):
        try:
            divergence = PREFIX_TRACKER.observe(hashlib.sha256(credential.encode()).hexdigest()[:12], parsed, proto)
        except Exception:  # 诊断绝不影响转发
            divergence = None
        if divergence:
            metric("compat.prefix_divergence", endpoint=path, model=parsed.get("model"), **divergence)

    live_row = LIVE_REQUESTS.rows.get(request.scope.get("live_request_id"))
    if live_row is not None:
        live_row["forwarded_request_bytes"] = len(out_body)
    fwd = forwarded_headers(request.headers, request_id)
    additions = []
    if images_pruned:
        additions.append((b"x-portal-images-pruned", str(images_pruned).encode()))
    if cap_info:
        additions.append((b"x-portal-max-tokens-capped", str(cap_info["capped"]).encode()))
    if budget_info:
        additions.append((b"x-portal-thinking-budget", str(budget_info["budget"]).encode()))
    if mode == "enforce":
        return scheduled_proxy(request, url, proto, parsed, raw, out_body, fwd, additions, started,
                               owner, key_headers, job_action, credential, request_id, inline_system, dsh_warm_mode)
    observer = None
    if mode == "observe":
        try:
            owner, _ = scheduler_identity(request)
            observer = SchedulerObservation((owner, proto, model), parsed, started, "observe", inline_system)
            observer.decision("observe")
        except (JobError, ValueError, RecursionError):
            pass
    upstream_request = client.build_request(request.method, url, headers=fwd, content=out_body)
    try:
        upstream = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        metric("compat.upstream_error", endpoint=path, error=type(exc).__name__)
        return error_response(CompatReject(502, "upstream_unavailable", UPSTREAM_MESSAGE), proto)

    header_pairs = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in upstream.headers.items() if k.lower() not in RESP_DROP]
    headers = Headers(raw=header_pairs + additions)
    content_type = upstream.headers.get("content-type", "").split(";")[0].strip()
    # OpenAI 非流式响应：forced 路径下 vLLM 会回 DSML 标记文本作 arguments——读转 JSON 再回客户端。
    # 非流式响应本就要完整到达，读改写不引入缓冲延迟；流式仍走逐行转发不受影响。
    if path == "/v1/chat/completions" and upstream.status_code == 200 and content_type == "application/json":
        raw_response = await upstream.aread()
        await upstream.aclose()
        try:
            value = json.loads(raw_response)
        except ValueError:
            value = None
        if observer is not None:
            observer.complete_json(value)
        LIVE_REQUESTS.usage(request.scope.get("live_request_id"), value)
        if isinstance(value, dict) and normalize_dsml_response(value):
            metric("compat.dsml_args_normalized", endpoint=path, side="response", calls=1)
            raw_response = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
        capture_limit = max_capture_bytes()
        schedule_capture(request_id=request_id, request_raw=raw, response_raw=raw_response[:capture_limit],
                         headers=request.headers, path=path, status_code=upstream.status_code,
                         model=str((parsed or {}).get("model") or ""), protocol=proto,
                         started=started, credential=credential,
                         response_content_type=content_type,
                         response_truncated=len(raw_response) > capture_limit)
        return Response(raw_response, status_code=upstream.status_code, headers=headers)
    if content_type == "text/event-stream" and path == "/v1/chat/completions":
        body_stream = _captured_stream(
            _openai_sse_rewritten(upstream.aiter_raw(), path), request_id=request_id,
            request_raw=raw, headers=request.headers, path=path,
            status_code=upstream.status_code, model=str((parsed or {}).get("model") or ""),
            protocol=proto, started=started, credential=credential,
            response_content_type=content_type,
            observed=observer.attach(content_type, upstream.status_code) if observer is not None else None)
    else:
        body_stream = _captured_stream(
            _passthrough(upstream.aiter_raw()), request_id=request_id,
            request_raw=raw, headers=request.headers, path=path,
            status_code=upstream.status_code, model=str((parsed or {}).get("model") or ""),
            protocol=proto, started=started, credential=credential,
            response_content_type=content_type,
            observed=observer.attach(content_type, upstream.status_code) if observer is not None else None)
    return StreamingResponse(
        body_stream,
        status_code=upstream.status_code,
        headers=headers,
        background=BackgroundTask(upstream.aclose),
    )


async def conversation_monitor_stream(request: Request) -> Response:
    """Collector-only SSE endpoint; OPF/redaction remains outside Portal."""
    if not MONITOR.authorize_sse(request.headers):
        return JSONResponse({"error": "conversation monitor collector authorization required"}, status_code=401)
    return StreamingResponse(
        MONITOR.sse(request.headers.get("last-event-id", "") or request.query_params.get("last_event_id", "")),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


client = httpx.AsyncClient(
    # read 3600s 对齐 nginx /v1/ 超时；透明代理不重试不跟随重定向
    timeout=httpx.Timeout(connect=5.0, read=3600.0, write=120.0, pool=10.0),
    follow_redirects=False,
)

ROUTES = [
    Route(p, compat_proxy, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
    for p in PROXY_PATHS
]
ROUTES.append(Route("/api/v1/conversation-monitor/stream", conversation_monitor_stream, methods=["GET"]))


@asynccontextmanager
async def _lifespan(_: Any) -> AsyncIterator[None]:
    await LIVE_REQUESTS.start()
    SCHEDULER.start()
    try:
        yield
    finally:
        await SCHEDULER.stop()
        await LIVE_REQUESTS.stop()
        await client.aclose()


app = Starlette(routes=ROUTES, lifespan=_lifespan,
                middleware=[Middleware(LiveRequestsMiddleware, tracker=LIVE_REQUESTS)])

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=COMPAT_PORT, log_level="info", timeout_keep_alive=120)

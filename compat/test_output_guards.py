"""输出守护（COMPAT_MAX_TOKENS_CAPS / COMPAT_THINKING_BUDGETS）：解析/规则纯函数 + 经代理的端到端；无网络。"""
import asyncio
import json

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

import compat_proxy as cp
from context_optimizer import ContextOptimizer, OptimizerConfig
from live_requests import LiveRequests


def scope(path="/v1/chat/completions"):
    return {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "POST", "scheme": "http", "path": path,
            "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(b"content-type", b"application/json"),
                        (b"authorization", b"Bearer sk-guard-private"),
                        (b"x-request-id", b"guard-request-id")],
            "client": ("127.0.0.1", 123), "server": ("localhost", 8400)}


CAPS = {"DeepSeek-V4.1-Flash-1017": 65536}
BUDGETS = {"DeepSeek-V4.1-Flash-1017": 16384}
GROUP = "DeepSeek-V4.1-Flash-1017"
CHAT = "/v1/chat/completions"


@pytest.fixture
def proxied(tmp_path, monkeypatch):
    """桩上游：记录 compat 实际转发的请求字节；返回 (调用函数, 转发记录, 指标记录)。

    默认只配 max_tokens 上限；思考预算由用例自行开启。
    """
    monkeypatch.setattr(cp, "LIVE_REQUESTS", LiveRequests(tmp_path / "live.db"))
    monkeypatch.setattr(cp, "schedule_capture", lambda **kw: None)
    monkeypatch.setattr(cp, "MAX_TOKENS_CAPS", CAPS)
    monkeypatch.setattr(cp, "THINKING_BUDGETS", {})
    forwarded, metrics = [], []
    monkeypatch.setattr(cp, "metric", lambda event, **fields: metrics.append((event, fields)))
    payload = json.dumps({"id": "test-completion", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}).encode()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield payload

    async def upstream(request):
        forwarded.append(request.content)
        # /v1/messages 走流式转发分支，桩响应必须是可迭代字节流而非已读入的 content
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=Body())

    async def call(path, raw):
        messages = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw, "more_body": False}
            await asyncio.Event().wait()  # 流式响应的断连监听会一直等这里

        async def send(message):
            messages.append(message)

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            monkeypatch.setattr(cp, "client", client)
            app = Starlette(routes=[Route(path, cp.compat_proxy, methods=["POST"])])
            await app(scope(path), receive, send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        return start["status"], {k.decode().lower(): v.decode() for k, v in start["headers"]}

    return (lambda path, raw: asyncio.run(call(path, raw))), forwarded, metrics


# ── 配置解析 ────────────────────────────────────────────────────────────────

def test_parse_group_ints_keeps_valid_entries_and_wildcard():
    assert cp.parse_group_ints(f"{GROUP}:65536, qwen3.8-27b:32768 , *: 4096") == {
        GROUP: 65536, "qwen3.8-27b": 32768, "*": 4096}


@pytest.mark.parametrize("raw", [
    "", None, "nominal", ":5", f"{GROUP}:", "x:0", "x:-1", "x:1.5", "x:abc", "x:65536.0", ",",
])
def test_parse_group_ints_drops_malformed_entries(raw):
    assert cp.parse_group_ints(raw) == {}


# ── 输出上限钳制：纯函数 ────────────────────────────────────────────────────

@pytest.mark.parametrize("proto, field", [
    ("openai", "max_tokens"), ("openai", "max_completion_tokens"), ("anthropic", "max_tokens"),
])
def test_clamp_over_cap(proto, field):
    body = {"model": GROUP, field: 131072, "messages": [{"role": "user", "content": "x"}]}
    info = cp.clamp_max_tokens(body, proto, CAPS)
    assert body[field] == 65536
    assert body["messages"] == [{"role": "user", "content": "x"}]  # 其余内容不动
    assert info == {"model": GROUP, "capped": 65536, "requested": {field: 131072}}


def test_clamp_reports_every_clamped_field():
    body = {"model": GROUP, "max_tokens": 131072, "max_completion_tokens": 999999}
    info = cp.clamp_max_tokens(body, "openai", CAPS)
    assert body["max_tokens"] == body["max_completion_tokens"] == 65536
    assert info["requested"] == {"max_tokens": 131072, "max_completion_tokens": 999999}


@pytest.mark.parametrize("body, proto", [
    ({"model": GROUP, "max_tokens": 65536}, "openai"),  # 恰等于上限
    ({"model": GROUP, "max_tokens": 512}, "openai"),
    ({"model": "other-model", "max_tokens": 131072}, "openai"),  # 组未配置
    ({"model": GROUP, "max_completion_tokens": 131072}, "anthropic"),  # Anthropic 协议无此字段
    ({"model": GROUP, "max_tokens": None}, "anthropic"),
    ({"max_tokens": 131072}, "openai"),  # 无 model
    *[({"model": GROUP, "max_tokens": value}, "openai") for value in (0, -5, 1.5, "131072", True, 1e9)],
])
def test_clamp_not_hit_leaves_body_untouched(body, proto):
    before = json.dumps(body, sort_keys=True)
    assert cp.clamp_max_tokens(body, proto, CAPS) is None
    assert json.dumps(body, sort_keys=True) == before


def test_clamp_wildcard_default_and_unconfigured():
    caps = {"*": 8192, GROUP: 65536}
    named = {"model": GROUP, "max_tokens": 131072}
    other = {"model": "anything", "max_tokens": 131072}
    assert cp.clamp_max_tokens(named, "openai", caps)["capped"] == 65536  # 具名优先于通配
    assert cp.clamp_max_tokens(other, "openai", caps)["capped"] == 8192
    assert cp.clamp_max_tokens(dict(other), "openai", {}) is None  # 全未配置=不钳制


# ── 思考预算注入：纯函数 ────────────────────────────────────────────────────

def test_budget_injected_at_top_level_for_openai():
    body = {"model": GROUP, "messages": [{"role": "user", "content": "x"}]}
    info = cp.apply_thinking_budget(body, "openai", BUDGETS)
    assert body == {"model": GROUP, "messages": [{"role": "user", "content": "x"}], "thinking_budget": 16384}
    assert info == {"model": GROUP, "budget": 16384, "requested": None}


def test_budget_injected_into_extra_body_for_anthropic():
    body = {"model": GROUP, "max_tokens": 64}
    assert cp.apply_thinking_budget(body, "anthropic", BUDGETS)["budget"] == 16384
    assert body["extra_body"] == {"thinking_budget": 16384}
    # 已有 extra_body：合并而不是覆盖
    body = {"model": GROUP, "extra_body": {"top_k": 5}}
    cp.apply_thinking_budget(body, "anthropic", BUDGETS)
    assert body["extra_body"] == {"top_k": 5, "thinking_budget": 16384}
    # Anthropic 协议下顶层字段到不了上游：客户端已有的顶层值不动，预算仍写 extra_body
    body = {"model": GROUP, "thinking_budget": 4}
    cp.apply_thinking_budget(body, "anthropic", BUDGETS)
    assert body == {"model": GROUP, "thinking_budget": 4, "extra_body": {"thinking_budget": 16384}}


def test_budget_client_smaller_or_equal_wins():
    for proto in ("openai", "anthropic"):
        for value in (2048, 16384):
            body = {"model": GROUP, "extra_body": {"thinking_budget": value}}
            before = json.dumps(body, sort_keys=True)
            assert cp.apply_thinking_budget(body, proto, BUDGETS) is None
            assert json.dumps(body, sort_keys=True) == before


@pytest.mark.parametrize("proto", ["openai", "anthropic"])
def test_budget_client_larger_is_lowered(proto):
    holder = {"model": GROUP} if proto == "openai" else {"model": GROUP, "extra_body": {}}  # 顶层对 Anthropic 协议无效
    slot = holder if proto == "openai" else holder["extra_body"]
    slot["thinking_budget"] = 131072
    info = cp.apply_thinking_budget(holder, proto, BUDGETS)
    assert slot["thinking_budget"] == 16384
    assert info == {"model": GROUP, "budget": 16384, "requested": 131072}


def test_budget_reads_extra_body_on_openai_too():
    body = {"model": GROUP, "extra_body": {"thinking_budget": 131072}}
    cp.apply_thinking_budget(body, "openai", BUDGETS)
    assert body["extra_body"] == {"thinking_budget": 16384} and "thinking_budget" not in body


@pytest.mark.parametrize("value", [0, -5, None])
def test_budget_unlimited_values_are_replaced(value):
    body = {"model": GROUP, "thinking_budget": value}  # ≤0 / null 等同不限
    info = cp.apply_thinking_budget(body, "openai", BUDGETS)
    assert body["thinking_budget"] == 16384
    assert info["requested"] is None


@pytest.mark.parametrize("value", [True, False, "16384", 1.5, [1]])
def test_budget_invalid_types_left_to_upstream(value):
    body = {"model": GROUP, "thinking_budget": value}
    before = json.dumps(body, sort_keys=True)
    assert cp.apply_thinking_budget(body, "openai", BUDGETS) is None
    assert json.dumps(body, sort_keys=True) == before


@pytest.mark.parametrize("body, proto, budgets", [
    ({"model": GROUP, "max_tokens": 1}, "openai", {}),  # 未配置
    ({"model": "other-model"}, "openai", BUDGETS),  # 组未配置
    ({"max_tokens": 1}, "openai", BUDGETS),  # 无 model
    ({"model": GROUP, "extra_body": "not-an-object"}, "anthropic", BUDGETS),  # extra_body 非对象不覆盖
])
def test_budget_not_hit_leaves_body_untouched(body, proto, budgets):
    before = json.dumps(body, sort_keys=True)
    assert cp.apply_thinking_budget(body, proto, budgets) is None
    assert json.dumps(body, sort_keys=True) == before


def test_budget_wildcard_default():
    budgets = {"*": 4096, GROUP: 16384}
    assert cp.apply_thinking_budget({"model": GROUP}, "openai", budgets)["budget"] == 16384  # 具名优先
    assert cp.apply_thinking_budget({"model": "anything"}, "openai", budgets)["budget"] == 4096


# ── 经代理：输出上限钳制 ────────────────────────────────────────────────────

def test_proxy_clamps_forwarded_body_and_flags_response(proxied):
    send, forwarded, metrics = proxied
    raw = json.dumps({"model": GROUP, "max_tokens": 131072, "stream": True,
                      "messages": [{"role": "user", "content": "private prompt marker"}]}).encode()
    status, headers = send(CHAT, raw)
    assert status == 200
    body = json.loads(forwarded[0])
    assert body["max_tokens"] == 65536
    assert body["stream"] is True and body["messages"] == [{"role": "user", "content": "private prompt marker"}]
    assert headers["x-portal-max-tokens-capped"] == "65536"
    assert metrics == [("compat.max_tokens_clamped", {
        "endpoint": CHAT, "model": GROUP, "capped": 65536, "requested": {"max_tokens": 131072}})]
    # 指标脱敏：不带 API key、不带消息正文
    dumped = json.dumps(metrics, ensure_ascii=False)
    assert "sk-guard-private" not in dumped and "private prompt marker" not in dumped


def test_proxy_within_cap_is_raw_byte_passthrough(proxied):
    send, forwarded, metrics = proxied
    raw = b'{ "model" : "DeepSeek-V4.1-Flash-1017" , "max_tokens":4096 , "messages":[] }'  # 非紧凑排版
    status, headers = send(CHAT, raw)
    assert status == 200
    assert forwarded[0] == raw  # 原始字节透传，保护 prompt cache 前缀
    assert "x-portal-max-tokens-capped" not in headers and "x-portal-thinking-budget" not in headers
    assert metrics == []


def test_proxy_leaves_unlisted_model_alone(proxied):
    send, forwarded, metrics = proxied
    raw = json.dumps({"model": "other-model", "max_tokens": 131072, "messages": []}).encode()
    status, headers = send(CHAT, raw)
    assert status == 200
    assert forwarded[0] == raw
    assert "x-portal-max-tokens-capped" not in headers
    assert metrics == []


def test_proxy_clamps_anthropic_messages(proxied):
    send, forwarded, metrics = proxied
    raw = json.dumps({"model": GROUP, "max_tokens": 200000,
                      "messages": [{"role": "user", "content": "hi"}]}).encode()
    status, headers = send("/v1/messages", raw)
    assert status == 200
    assert json.loads(forwarded[0])["max_tokens"] == 65536
    assert headers["x-portal-max-tokens-capped"] == "65536"
    assert [m[0] for m in metrics] == ["compat.max_tokens_clamped"]
    assert metrics[0][1]["endpoint"] == "/v1/messages"


# ── 经代理：思考预算注入 ────────────────────────────────────────────────────

def test_proxy_injects_budget_for_openai(proxied, monkeypatch):
    send, forwarded, metrics = proxied
    monkeypatch.setattr(cp, "THINKING_BUDGETS", BUDGETS)
    raw = json.dumps({"model": GROUP, "max_tokens": 4096,
                      "messages": [{"role": "user", "content": "private prompt marker"}]}).encode()
    status, headers = send(CHAT, raw)
    assert status == 200
    body = json.loads(forwarded[0])
    assert body["thinking_budget"] == 16384  # 顶层
    assert body["max_tokens"] == 4096 and body["messages"] == [{"role": "user", "content": "private prompt marker"}]
    assert headers["x-portal-thinking-budget"] == "16384"
    assert "x-portal-max-tokens-capped" not in headers
    assert metrics == [("compat.thinking_budget_applied", {
        "endpoint": CHAT, "model": GROUP, "budget": 16384, "requested": None})]
    dumped = json.dumps(metrics, ensure_ascii=False)
    assert "sk-guard-private" not in dumped and "private prompt marker" not in dumped


def test_proxy_injects_budget_into_extra_body_for_anthropic(proxied, monkeypatch):
    send, forwarded, metrics = proxied
    monkeypatch.setattr(cp, "THINKING_BUDGETS", BUDGETS)
    raw = json.dumps({"model": GROUP, "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}).encode()
    status, headers = send("/v1/messages", raw)
    assert status == 200
    body = json.loads(forwarded[0])
    assert body["extra_body"] == {"thinking_budget": 16384} and "thinking_budget" not in body
    assert headers["x-portal-thinking-budget"] == "16384"
    assert [m[0] for m in metrics] == ["compat.thinking_budget_applied"]
    assert metrics[0][1]["endpoint"] == "/v1/messages"


def test_proxy_leaves_count_tokens_alone(proxied, monkeypatch):
    send, forwarded, metrics = proxied
    monkeypatch.setattr(cp, "THINKING_BUDGETS", BUDGETS)
    raw = json.dumps({"model": GROUP, "messages": [{"role": "user", "content": "hi"}]}).encode()
    status, headers = send("/v1/messages/count_tokens", raw)
    assert status == 200
    assert forwarded[0] == raw  # 不生成，没有思考可限：原始字节透传
    assert "x-portal-thinking-budget" not in headers
    assert metrics == []


def test_proxy_respects_smaller_client_budget(proxied, monkeypatch):
    send, forwarded, metrics = proxied
    monkeypatch.setattr(cp, "THINKING_BUDGETS", BUDGETS)
    raw = json.dumps({"model": GROUP, "max_tokens": 4096, "thinking_budget": 2048, "messages": []}).encode()
    status, headers = send(CHAT, raw)
    assert status == 200
    assert forwarded[0] == raw  # 客户端预算更小：以客户端为准，字节原样
    assert "x-portal-thinking-budget" not in headers
    assert metrics == []


def test_proxy_applies_cap_and_budget_together(proxied, monkeypatch):
    send, forwarded, metrics = proxied
    monkeypatch.setattr(cp, "THINKING_BUDGETS", BUDGETS)
    raw = json.dumps({"model": GROUP, "max_tokens": 131072, "thinking_budget": 131072,
                      "messages": [{"role": "user", "content": "x"}]}).encode()
    status, headers = send(CHAT, raw)
    assert status == 200
    body = json.loads(forwarded[0])
    assert body["max_tokens"] == 65536 and body["thinking_budget"] == 16384  # 一次重序列化，两条规则都落上
    assert headers["x-portal-max-tokens-capped"] == "65536"
    assert headers["x-portal-thinking-budget"] == "16384"
    assert metrics == [
        ("compat.max_tokens_clamped", {"endpoint": CHAT, "model": GROUP, "capped": 65536,
                                       "requested": {"max_tokens": 131072}}),
        ("compat.thinking_budget_applied", {"endpoint": CHAT, "model": GROUP, "budget": 16384,
                                            "requested": 131072}),
    ]


def test_guards_survive_optimizer_reserialization(proxied, monkeypatch):
    """canary 命中时请求体由优化器重序列化——两条守护必须都落在最终转发的体上。"""
    send, forwarded, metrics = proxied
    monkeypatch.setattr(cp, "THINKING_BUDGETS", BUDGETS)
    monkeypatch.setattr(cp, "OPTIMIZER", ContextOptimizer(
        config=OptimizerConfig(mode="safe", key_hashes=frozenset({"*"})), policy_provider=None))
    raw = json.dumps({"model": GROUP, "max_tokens": 131072, "messages": [
        {"role": "tool", "content": "line \x1b[31mred\x1b[0m end"}]}).encode()
    status, headers = send(CHAT, raw)
    assert status == 200
    body = json.loads(forwarded[0])
    assert body["messages"][0]["content"] == "line red end"  # 优化器确实改写了请求体
    assert body["max_tokens"] == 65536 and body["thinking_budget"] == 16384
    assert sorted(m[0] for m in metrics) == [
        "compat.context_optimized", "compat.max_tokens_clamped", "compat.thinking_budget_applied"]

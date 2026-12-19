"""dsh 兼容预裁剪与前缀分歧诊断（issue #220）：纯函数 + 经代理的端到端；无网络。"""
import asyncio
import hashlib
import json

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

import compat_proxy as cp
from context_optimizer import ContextOptimizer, OptimizerConfig
from dsh_prune import PRUNE_MARKER, DshPruneConfig, apply_dsh_prune, prune_blocks, prune_text
from live_requests import LiveRequests
from prefix_diag import PrefixTracker
from test_fixtures_dsh import ASCII, FIXTURES, _text

# 金标准：由真实 dsh pruner（@deepseek-ai/dsh-compaction-tool-result-pruner，默认 8192/4096/1024）
# 对 FIXTURES 运行 `pruneContent` 得到的输出，取 sha256(json.dumps(out, sort_keys=True, ensure_ascii=False))[:16]。
# None 表示 dsh 判定无需裁剪。升级 dsh 后若规则变化，用同样方法重新生成。
GOLDEN = {
    "under_threshold": None,
    "just_over": "922f0fdc6754787b",
    "large_ascii": "b4006cac85a277c9",
    "large_cjk": "1cbbb39545b98587",
    "surrogates": "11d2d602e8c98905",
    "multi_block": "6d72b2843f52f7b8",
    "boundary_at_head": "a484d52740bdb07b",
    "rich_block": "0fc74817d27f3438",
}
CFG = DshPruneConfig(keys=frozenset({"*"}))
DSH_UA = "deepseek-harness/0.2.1-rc.2 (+https://github.com/deepseek-ai/deepseek-harness)"


def _h(value):
    return None if value is None else hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


@pytest.mark.parametrize("fixture", FIXTURES, ids=[f["name"] for f in FIXTURES])
def test_matches_real_dsh_pruner_output(fixture):
    assert _h(prune_blocks(fixture["blocks"], CFG)) == GOLDEN[fixture["name"]]


def test_marker_and_defaults_match_dsh():
    assert PRUNE_MARKER == "\n\n[... tool result middle pruned ...]\n\n"
    assert (CFG.threshold, CFG.head, CFG.tail) == (8192, 4096, 1024)


def test_string_equals_joined_blocks():
    # dsh DeepSeek 适配器把文本块 join('') 上线；按块裁剪再拼接必须等于直接裁拼接后的字符串
    for f in FIXTURES:
        if all(b["type"] == "text" for b in f["blocks"]):
            joined = "".join(b["text"] for b in f["blocks"])
            blocks = prune_blocks(f["blocks"], CFG)
            assert prune_text(joined, CFG) == (None if blocks is None else "".join(b["text"] for b in blocks))


def test_idempotent():
    once = prune_text(_text(30000, 21, ASCII), CFG)
    assert once is not None and prune_text(once, CFG) is None


def test_config_parsing_and_invalid_budgets_fall_back():
    k = "a" * 64
    cfg = DshPruneConfig.from_env(f" {k} ,not-a-hash,*", "16384/8192/2048")
    assert cfg.keys == {k, "*"} and (cfg.threshold, cfg.head, cfg.tail) == (16384, 8192, 2048)
    # head + 标记 + tail 超过阈值无法幂等，回退默认值
    bad = DshPruneConfig.from_env(k, "1000/900/900")
    assert (bad.threshold, bad.head, bad.tail) == (8192, 4096, 1024)
    assert DshPruneConfig.from_env("", "").keys == frozenset()


def test_gating_by_key_and_user_agent():
    key = "sk-test-dsh"
    cfg = DshPruneConfig(keys=frozenset({hashlib.sha256(key.encode()).hexdigest()}))
    assert cfg.enabled_for(key, DSH_UA)
    assert not cfg.enabled_for("sk-other", DSH_UA)
    assert not cfg.enabled_for(key, "opencode/1.0")
    assert not cfg.enabled_for(key, None)
    assert not DshPruneConfig().enabled_for(key, DSH_UA)  # 未配置 = 关闭


def test_apply_openai_only_touches_tool_messages():
    big = _text(20000, 22, ASCII)
    body = {"messages": [
        {"role": "system", "content": big},
        {"role": "user", "content": big},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read", "arguments": json.dumps({"x": big})}}]},
        {"role": "tool", "tool_call_id": "c1", "content": big},
        {"role": "tool", "tool_call_id": "c2", "content": "short"},
    ]}
    info = apply_dsh_prune(body, "openai", CFG)
    assert info["pruned"] == 1 and info["chars_removed"] == 20000 - (4096 + len(PRUNE_MARKER) + 1024)
    assert body["messages"][0]["content"] == big and body["messages"][1]["content"] == big
    assert json.loads(body["messages"][2]["tool_calls"][0]["function"]["arguments"])["x"] == big
    assert body["messages"][3]["content"] == prune_text(big, CFG)
    assert body["messages"][4]["content"] == "short"
    assert apply_dsh_prune(body, "openai", CFG) is None  # 第二遍无事可做


def test_apply_anthropic_tool_result_blocks():
    big = _text(20000, 23, ASCII)
    body = {"messages": [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": big}]},
        {"type": "tool_result", "tool_use_id": "t2", "content": big},
        {"type": "text", "text": big},
    ]}]}
    info = apply_dsh_prune(body, "anthropic", CFG)
    blocks = body["messages"][0]["content"]
    assert info["pruned"] == 2
    assert blocks[0]["content"] == [{"type": "text", "text": prune_text(big, CFG)}]
    assert blocks[1]["content"] == prune_text(big, CFG) and blocks[2]["text"] == big


# ── 前缀分歧诊断 ──────────────────────────────────────────────────────────────

def _conv(results):
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
    for i, r in enumerate(results):
        msgs += [{"role": "assistant", "content": None,
                  "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": f"c{i}", "content": r}]
    return {"model": "m", "messages": msgs}


def test_diag_append_is_silent_and_rewrite_is_reported():
    t = PrefixTracker()
    results = [_text(20000, 30 + i, ASCII) for i in range(4)]
    assert t.observe("k", _conv(results[:2]), "openai") is None
    assert t.observe("k", _conv(results[:3]), "openai") is None  # 追加
    pruned = [prune_text(r, CFG) for r in results[:3]]
    report = t.observe("k", _conv(pruned + [results[3]]), "openai")
    assert report["kind"] == "rewrite" and report["first_divergent"] == 3
    assert report["role_prev"] == report["role_new"] == "tool" and report["fields_changed"] == ["content"]
    assert report["trimmed_prev"] is False and report["trimmed_new"] is True
    assert report["later_changed"] == 2 and report["common_chars"] == len("sys") + len("go")


def test_diag_separates_conversations_and_keys():
    t = PrefixTracker()
    t.observe("k", _conv(["a" * 10, "b" * 10]), "openai")
    other = {"model": "m", "messages": [{"role": "system", "content": "other"}, {"role": "user", "content": "x"}]}
    assert t.observe("k", other, "openai") is None   # 另一条对话：公共前缀不足
    assert t.observe("k2", _conv(["z"]), "openai") is None
    # 原对话继续追加仍能匹配到自己的上一条
    assert t.observe("k", _conv(["a" * 10, "b" * 10, "c"]), "openai") is None


def test_diag_scopes_history_by_model_and_protocol():
    tracker = PrefixTracker(max_keys=3, per_key=1)
    tracker.observe("k", _conv(["original"]), "openai")
    changed = _conv(["changed"])
    assert tracker.observe("k", dict(changed, model="FA-m"), "openai") is None
    assert tracker.observe("k", changed, "anthropic") is None
    assert tracker.observe("k", changed, "openai")["kind"] == "rewrite"
    tracker.observe("k", dict(changed, model="other"), "openai")
    assert tracker.observe("k", dict(_conv(["new"]), model="FA-m"), "openai") is None


def test_diag_reports_tools_change():
    t = PrefixTracker()
    body = _conv(["a"])
    t.observe("k", dict(body, tools=[{"type": "function", "function": {"name": "f"}}]), "openai")
    report = t.observe("k", dict(body, tools=[{"type": "function", "function": {"name": "g"}}]), "openai")
    assert report["kind"] == "head_changed"


# ── 经代理端到端：提前裁 与 dsh 事后自己裁，后端收到的请求体逐字节相同 ──────────

def _scope(ua):
    return {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions", "query_string": b"", "root_path": "",
            "headers": [(b"content-type", b"application/json"), (b"authorization", b"Bearer sk-dsh-test"),
                        (b"user-agent", ua.encode())],
            "client": ("127.0.0.1", 123), "server": ("localhost", 8400)}


@pytest.fixture
def proxied(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "LIVE_REQUESTS", LiveRequests(tmp_path / "live.db"))
    monkeypatch.setattr(cp, "schedule_capture", lambda **kw: None)
    monkeypatch.setattr(cp, "MAX_TOKENS_CAPS", {})
    monkeypatch.setattr(cp, "THINKING_BUDGETS", {})
    monkeypatch.setattr(cp, "DSH_PRUNE", DshPruneConfig(keys=frozenset({hashlib.sha256(b"sk-dsh-test").hexdigest()})))
    monkeypatch.setattr(cp, "PREFIX_TRACKER", PrefixTracker())
    forwarded, metrics = [], []
    monkeypatch.setattr(cp, "metric", lambda event, **fields: metrics.append((event, fields)))
    payload = json.dumps({"id": "x", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                                   "finish_reason": "stop"}]}).encode()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield payload

    async def upstream(request):
        forwarded.append(request.content)
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=Body())

    async def call(raw, ua):
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw, "more_body": False}
            await asyncio.Event().wait()

        async def send(message):
            pass

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            monkeypatch.setattr(cp, "client", client)
            app = Starlette(routes=[Route("/v1/chat/completions", cp.compat_proxy, methods=["POST"])])
            await app(_scope(ua), receive, send)

    return (lambda raw, ua=DSH_UA: asyncio.run(call(raw, ua))), forwarded, metrics


@pytest.mark.parametrize("optimizer_mode", ["off", "bounded"])
def test_proxy_prepruned_equals_client_pruned(proxied, monkeypatch, optimizer_mode):
    monkeypatch.setattr(cp, "OPTIMIZER", ContextOptimizer(OptimizerConfig(mode=optimizer_mode, key_hashes=frozenset({"*"}))))
    call, forwarded, metrics = proxied
    results = [_text(30000, 40 + i, ASCII) + "\x1b[31mred\x1b[0m" for i in range(3)]
    call(json.dumps(_conv(results)).encode())                                     # dsh 尚未压缩：原文
    call(json.dumps(_conv([prune_text(r, CFG) for r in results])).encode())       # dsh 自己裁过之后
    # 后端解析 JSON 后渲染 prompt：比较解析结果（未改写的请求按原始字节透传，空白可能不同）
    assert json.loads(forwarded[0]) == json.loads(forwarded[1])
    assert [e for e, _ in metrics].count("compat.dsh_prune") == 1
    assert "compat.prefix_divergence" not in [e for e, _ in metrics]


def test_proxy_non_dsh_user_agent_untouched(proxied, monkeypatch):
    monkeypatch.setattr(cp, "OPTIMIZER", ContextOptimizer(OptimizerConfig(mode="off")))
    call, forwarded, metrics = proxied
    raw = json.dumps(_conv([_text(30000, 50, ASCII)])).encode()
    call(raw, "opencode/1.0")
    assert forwarded[0] == raw and not [e for e, _ in metrics if e == "compat.dsh_prune"]


def test_proxy_reports_client_rewrite_when_prune_disabled(proxied, monkeypatch):
    monkeypatch.setattr(cp, "OPTIMIZER", ContextOptimizer(OptimizerConfig(mode="off")))
    monkeypatch.setattr(cp, "DSH_PRUNE", DshPruneConfig())
    call, forwarded, metrics = proxied
    results = [_text(30000, 60 + i, ASCII) for i in range(2)]
    call(json.dumps(_conv(results)).encode())
    call(json.dumps(_conv([prune_text(r, CFG) for r in results])).encode())
    events = [f for e, f in metrics if e == "compat.prefix_divergence"]
    assert len(events) == 1 and events[0]["first_divergent"] == 3 and events[0]["trimmed_new"] is True

#!/usr/bin/env python3
"""console.py 核心单测（issue #10，无网络/docker/真实 LiteLLM）。

覆盖：登录成功后 sessions.db 只落 sha256 哈希（无完整 Key 明文）、管理员登录
不落 master key、旧 schema（`key` 列）import 时自动迁移为哈希、POST 缺
X-Requested-With → 403、未登录访问管理 API → 401、会话 cookie HMAC 签名被篡改
→ 401。LiteLLM 回环一律经 testutil.install_litellm_stub 桩替身。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from testutil import install_litellm_stub, load_service

CONSOLE_DIR = Path(__file__).parent
MASTER_KEY = "sk-master-unit-test-0001"
USER_KEY = "sk-user-abcdef-1234"          # 桩 LiteLLM 认可的用户虚拟 Key
ADMIN_EMAIL = "admin" + "@test.local"
ADMIN_PASSWORD = "test-pass-1"
XRW = {"X-Requested-With": "XMLHttpRequest"}
MCP_TEST_CREDENTIAL = "Bearer-" + "unit-token-1234"


class _FakeMcpClient:
    def __init__(self, tools=None, error: Exception | None = None):
        self.tools = tools if tools is not None else []
        self.error = error

    async def __aenter__(self):
        if self.error is not None:
            raise self.error
        return self

    async def __aexit__(self, *args):
        return False

    async def list_tools(self):
        if self.error is not None:
            raise self.error
        return self.tools


class _PreflightError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _mcp_client_factory(tools=None, error: Exception | None = None, calls=None):
    def factory(url, api_key, timeout):
        if calls is not None:
            calls.append((url, api_key, timeout))
        return _FakeMcpClient(tools=tools, error=error)
    return factory


def _deep_schema(depth: int) -> dict:
    schema = {}
    for _ in range(depth):
        schema = {"x": schema}
    return schema


def _handler(method, path, bearer, json_body):
    """桩 LiteLLM：/key/info 认 USER_KEY，/global/spend 认 master，其余端点给空数据。"""
    if path == "/key/info":
        if bearer == USER_KEY:
            return 200, {"key_info": {"key_alias": "unit-user", "metadata": {"group": "default"},
                                      "models": [], "is_disabled": False}}
        return 401, {"error": "invalid key"}
    if path == "/global/spend":
        if bearer == MASTER_KEY:
            return 200, {}
        return 401, {"error": "not allowed"}
    if path == "/key/list":
        return 200, {"keys": [{"token": hashlib.sha256(USER_KEY.encode()).hexdigest(),
                               "key_alias": "unit-user", "metadata": {"group": "default"}}]}
    if path == "/spend/logs":
        return 200, {"data": []}
    if path in ("/model/info", "/v1/models"):
        return 200, {"data": []}
    return 404, {"error": f"unexpected stub path {path}"}


def _load(tmp_path: Path, extra_env: dict | None = None):
    env = {
        "CONSOLE_DATA": str(tmp_path / "cdata"),
        "LITELLM_MASTER_KEY": MASTER_KEY,
        "ONBOARD_ADMIN_TOKEN": "tok-onboard-unit",
        "LITELLM_BASE": "http://litellm-stub.invalid",   # 桩接管 httpx，地址仅占位
        "MCP_VISION_CONF": str(tmp_path / "vision-mcp.json"),
        "MCP_VISION_MODEL": "",
    }
    env.update(extra_env or {})
    return load_service(CONSOLE_DIR / "console.py", env)


def _cookie_of(resp) -> str:
    """从 Set-Cookie 头抠出 pll_session=sid.sig（secure cookie，不走客户端 jar 更稳）。"""
    for value in resp.headers.get_list("set-cookie"):
        if value.startswith("pll_session="):
            return value.split(";", 1)[0]
    return ""


@pytest.fixture
def console(tmp_path):
    """未配置 ADMIN_EMAIL/ADMIN_PASSWORD 的实例（master key 仍可登录的旧形态）。"""
    return _load(tmp_path)


@pytest.fixture
def console_admin(tmp_path):
    """配置了 ADMIN_EMAIL/ADMIN_PASSWORD 的实例（master key 不再作网页登录）。"""
    return _load(tmp_path, {"ADMIN_EMAIL": ADMIN_EMAIL, "ADMIN_PASSWORD": ADMIN_PASSWORD})


@pytest.fixture
def mcp_console(monkeypatch, tmp_path):
    mod = _load(tmp_path, {
        "EXTERNAL_MCP_CONF": str(tmp_path / "external-mcp.json"),
        "MCP_RESTART_CMD": "true",
    })

    async def ready(_expected_sha256, _expected_owners=None):
        return True

    mod.mcp_hub_ready = ready
    monkeypatch.setattr(mod, "mcp_client", _mcp_client_factory([
        SimpleNamespace(name="ping", description="Health check", inputSchema={"type": "object"}),
    ]))
    return mod


def _rows(mod) -> list[tuple]:
    db = sqlite3.connect(mod.SESSIONS_DB)
    rows = db.execute("SELECT sid, role, key_hash, key_last4, exp FROM sessions").fetchall()
    db.close()
    return rows


# ---------------------------------------------------------------- 用户登录只落哈希

def test_user_login_stores_hash_not_plaintext(console, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console.app) as client:
        resp = client.post("/console/api/login", json={"key": USER_KEY}, headers=XRW)
    assert resp.status_code == 200
    assert resp.json()["role"] == "user"

    rows = _rows(console)
    assert len(rows) == 1
    sid, role, key_hash, key_last4, exp = rows[0]
    assert role == "user"
    assert key_last4 == USER_KEY[-4:]
    # key_hash 是完整 Key 的 sha256（64 位 hex），不是明文
    assert key_hash == hashlib.sha256(USER_KEY.encode()).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", key_hash)
    # 库文件字节级不含任何 sk- 前缀字符串 / 完整 Key
    raw = Path(console.SESSIONS_DB).read_bytes()
    assert USER_KEY.encode() not in raw
    assert b"sk-" not in raw


def test_master_key_login_keeps_admin_row_empty(console, monkeypatch):
    """未配置管理员账号时 master key 可登录（旧行为兜底），但 admin 会话不存任何密钥。"""
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console.app) as client:
        resp = client.post("/console/api/login", json={"key": MASTER_KEY}, headers=XRW)
    assert resp.status_code == 200
    assert resp.json()["role"] == "admin"
    _, role, key_hash, key_last4, _ = _rows(console)[0]
    assert (role, key_hash, key_last4) == ("admin", "", "")
    assert MASTER_KEY.encode() not in Path(console.SESSIONS_DB).read_bytes()


def test_admin_login_session_db_has_no_master_key(console_admin, monkeypatch):
    """ADMIN_EMAIL/ADMIN_PASSWORD 配置时经 /admin-login 登录，sessions.db 不含 master key。"""
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console_admin.app) as client:
        resp = client.post("/console/api/admin-login",
                           json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=XRW)
    assert resp.status_code == 200
    assert resp.json()["role"] == "admin"

    _, role, key_hash, key_last4, _ = _rows(console_admin)[0]
    assert (role, key_hash, key_last4) == ("admin", "", "")
    raw = Path(console_admin.SESSIONS_DB).read_bytes()
    assert MASTER_KEY.encode() not in raw          # master key 不落会话库
    assert ADMIN_PASSWORD.encode() not in raw      # 登录口令同样不落库


def test_session_cookie_is_secure_by_default(console_admin, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console_admin.app) as client:
        resp = client.post("/console/api/admin-login",
                           json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=XRW)
    assert "secure" in resp.headers["set-cookie"].lower()


def test_session_cookie_can_support_explicit_intranet_http(tmp_path, monkeypatch):
    mod = _load(tmp_path, {
        "ADMIN_EMAIL": ADMIN_EMAIL,
        "ADMIN_PASSWORD": ADMIN_PASSWORD,
        "SESSION_COOKIE_SECURE": "false",
    })
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(mod.app) as client:
        resp = client.post("/console/api/admin-login",
                           json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=XRW)
        assert "secure" not in resp.headers["set-cookie"].lower()
        assert client.get("/console/api/me").status_code == 200


def test_admin_login_wrong_credentials(console_admin, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console_admin.app) as client:
        wrong_pw = client.post("/console/api/admin-login",
                               json={"email": ADMIN_EMAIL, "password": "nope"}, headers=XRW)
        wrong_mail = client.post("/console/api/admin-login",
                                 json={"email": "other@x.y", "password": ADMIN_PASSWORD}, headers=XRW)
    assert wrong_pw.status_code == 401
    assert wrong_mail.status_code == 401
    assert _rows(console_admin) == []              # 失败登录不产生会话


def test_master_key_not_web_login_when_admin_configured(console_admin, monkeypatch):
    """管理员账号配置后，master key 不再能从 /login 以用户身份进（/key/info 不认它）。"""
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console_admin.app) as client:
        resp = client.post("/console/api/login", json={"key": MASTER_KEY}, headers=XRW)
    assert resp.status_code == 401
    assert "invalid key" in resp.json()["error"]
    assert _rows(console_admin) == []


# ---------------------------------------------------------------- 旧 schema 迁移

def test_old_schema_migrated_to_hash_on_import(tmp_path):
    data = tmp_path / "cdata"
    data.mkdir()
    old_user_key = "sk-legacy-user-fullkey-9999"
    db = sqlite3.connect(data / "sessions.db")
    db.execute("CREATE TABLE sessions (sid TEXT PRIMARY KEY, role TEXT NOT NULL, "
               "key TEXT NOT NULL, exp REAL NOT NULL)")
    db.execute("INSERT INTO sessions VALUES ('sid-legacy-user', 'user', ?, ?)",
               (old_user_key, time.time() + 3600))
    db.execute("INSERT INTO sessions VALUES ('sid-legacy-admin', 'admin', ?, ?)",
               (MASTER_KEY, time.time() + 3600))
    db.commit()
    db.close()

    mod = _load(tmp_path)

    # 新 schema：key 列消失，key_hash/key_last4 就位
    db = sqlite3.connect(mod.SESSIONS_DB)
    cols = {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
    rows = {r[0]: r for r in db.execute("SELECT sid, role, key_hash, key_last4 FROM sessions")}
    db.close()
    assert "key" not in cols
    assert {"sid", "role", "key_hash", "key_last4", "exp"} <= cols
    # 用户会话 → sha256 哈希 + 尾 4 位；管理员会话 → 全空
    u = rows["sid-legacy-user"]
    assert u[1] == "user"
    assert u[2] == hashlib.sha256(old_user_key.encode()).hexdigest()
    assert u[3] == old_user_key[-4:]
    a = rows["sid-legacy-admin"]
    assert a[1:] == ("admin", "", "")
    # 完整密钥（用户 Key 与 master key）不再出现在库文件字节里
    raw = Path(mod.SESSIONS_DB).read_bytes()
    assert old_user_key.encode() not in raw
    assert MASTER_KEY.encode() not in raw


def test_fresh_state_dir_gets_new_schema(tmp_path):
    mod = _load(tmp_path)
    db = sqlite3.connect(mod.SESSIONS_DB)
    cols = {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
    db.close()
    assert cols == {"sid", "role", "key_hash", "key_last4", "exp"}


# ---------------------------------------------------------------- CSRF / 未登录门禁

def test_post_without_xrw_header_403(console_admin, monkeypatch):
    """登录类 POST 缺 X-Requested-With 头 → 403（CSRF 门禁先于凭据校验）。"""
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console_admin.app) as client:
        login = client.post("/console/api/login", json={"key": USER_KEY})
        admin_login = client.post("/console/api/admin-login",
                                  json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    assert login.status_code == 403
    assert "X-Requested-With" in login.json()["error"]
    assert admin_login.status_code == 403


def test_logged_in_post_without_xrw_403(console_admin, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console_admin.app) as client:
        ok = client.post("/console/api/admin-login",
                         json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=XRW)
        assert ok.status_code == 200
        cookie = _cookie_of(ok)
        assert cookie
        blocked = client.post("/console/api/keys/block", json={"key": "ab" * 32},
                              headers={"Cookie": cookie})     # 无 X-Requested-With
    assert blocked.status_code == 403


def test_admin_api_requires_session(console_admin, monkeypatch):
    """未登录访问管理 API → 401（GET 不需要 CSRF 头，直接打会话门禁）。"""
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console_admin.app) as client:
        for path in ("/console/api/keys", "/console/api/overview", "/console/api/me"):
            resp = client.get(path)
            assert resp.status_code == 401, path
        post = client.post("/console/api/keys/block", json={"key": "ab" * 32}, headers=XRW)
        assert post.status_code == 401


# ---------------------------------------------------------------- 会话 cookie 签名

def test_tampered_cookie_signature_rejected(console_admin, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console_admin.app) as client:
        ok = client.post("/console/api/admin-login",
                         json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=XRW)
        cookie = _cookie_of(ok)                       # pll_session=<sid>.<sig>
        assert cookie
        # 正常 cookie 可用
        assert client.get("/console/api/me", headers={"Cookie": cookie}).status_code == 200

        sid, _, sig = cookie.split("=", 1)[1].partition(".")
        # 替换字符刻意取自字母表之外（sid 是 urlsafe、sig 是 hex），保证篡改后必不等于原值
        forged = [
            f"pll_session={sid[:-2]}~~.{sig}",        # 改 sid，沿用旧签名
            f"pll_session={sid}.{sig[:-2]}zz",        # 改签名
            f"pll_session={sid}",                     # 无签名段
            f"pll_session={sid}X.{sig}",              # 别的 sid 配旧签名
        ]
        for bad in forged:
            resp = client.get("/console/api/me", headers={"Cookie": bad})
            assert resp.status_code == 401, bad


def test_user_role_cannot_access_admin_api(console, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console.app) as client:
        ok = client.post("/console/api/login", json={"key": USER_KEY}, headers=XRW)
        assert ok.status_code == 200
        cookie = _cookie_of(ok)
        me = client.get("/console/api/me", headers={"Cookie": cookie})
        assert me.status_code == 200
        assert me.json()["role"] == "user"            # 用户会话可用（role=any 端点）
        admin_api = client.get("/console/api/keys", headers={"Cookie": cookie})
        assert admin_api.status_code == 403           # 管理端点按角色拒绝


# ---------------------------------------------------------------- MCP 分组分发（issue #51）

def _mcp_handler(method, path, bearer, json_body):
    if path == "/mcp/usage":
        return 401, {"error": "invalid or missing key"}
    if path == "/global/spend" and bearer == MASTER_KEY:
        return 200, {}
    if path == "/key/list":
        return 200, {"keys": [{"token": "hash-home", "metadata": {"group": "home"}}]}
    if path == "/model/info":
        return 200, {"data": []}
    if path == "/onboard/admin/list":
        return 200, {"sites": []}
    return 404, {"error": f"unexpected stub path {path}"}


def _mcp_only_handler(method, path, bearer, json_body):
    if path == "/key/list":
        return 200, {"keys": []}
    return _mcp_handler(method, path, bearer, json_body)


def test_mcp_usage_api_filters_selected_range_and_keeps_key_private(tmp_path, monkeypatch):
    usage_db = tmp_path / "mcp-usage.db"
    with sqlite3.connect(usage_db) as db:
        db.execute("CREATE TABLE usage (key_hash TEXT, tool TEXT, ts INTEGER)")
        now = int(time.time())
        cst_midnight = ((now + 8 * 3600) // 86400) * 86400 - 8 * 3600
        db.executemany("INSERT INTO usage VALUES (?,?,?)", [
            ("a" * 16, "svc_ping", now - 60),
            ("a" * 16, "svc_ping", cst_midnight - 60),
            ("a" * 16, "svc_ping", cst_midnight - 8 * 86400),
        ])
    mod = _load(tmp_path, {"MCP_USAGE_DB": str(usage_db), "ADMIN_EMAIL": ADMIN_EMAIL,
                           "ADMIN_PASSWORD": ADMIN_PASSWORD})

    async def keys():
        return [{"token": "a" * 64, "key_alias": "team-a"}]

    monkeypatch.setattr(mod, "key_list_full", keys)
    client = TestClient(mod.app)
    login = client.post("/console/api/admin-login",
                        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=XRW)
    assert login.status_code == 200
    hdr = {"Cookie": _cookie_of(login)}
    today = client.get("/console/api/mcp/usage?days=1", headers=hdr)
    week = client.get("/console/api/mcp/usage?days=7", headers=hdr)
    assert today.status_code == week.status_code == 200
    assert today.json()["keys"] == [{"key_hash": "a" * 16, "alias": "team-a",
                                      "tools": {"svc_ping": 1}, "total": 1}]
    assert week.json()["keys"] == [{"key_hash": "a" * 16, "alias": "team-a",
                                     "tools": {"svc_ping": 2}, "total": 2}]
    assert USER_KEY not in today.text


VISION_DEPLOYMENTS = [{
    "model_name": "qwen3.8-27b",
    "litellm_params": {"model": "openai/qwen3.8-27b-mtp2"},
    "model_info": {"id": "vision-dep"},
}, {
    "model_name": "deepseek-v4-flash",
    "litellm_params": {"model": "openai/deepseek-v4-flash-0731"},
    "model_info": {"id": "text-dep"},
}, {
    "model_name": "private-vlm",
    "litellm_params": {"model": "openai/private-vlm-build7"},
    "model_info": {"id": "private-dep"},
}]

MODELS_DEV_FIXTURE = {
    "alibaba/qwen3.8-27b": {
        "id": "alibaba/qwen3.8-27b", "name": "Qwen3.8 27B",
        "modalities": {"input": ["text", "image", "video"], "output": ["text"]},
    },
    "deepseek/deepseek-v4-flash": {
        "id": "deepseek/deepseek-v4-flash", "name": "DeepSeek V4 Flash",
        "modalities": {"input": ["text"], "output": ["text"]},
    },
}


def _vision_handler(method, path, bearer, json_body):
    if path == "/global/spend" and bearer == MASTER_KEY:
        return 200, {}
    if path == "/model/info":
        return 200, {"data": VISION_DEPLOYMENTS}
    if path == "/models.json":
        return 200, MODELS_DEV_FIXTURE
    if path == "/v1/chat/completions" and json_body and json_body.get("model") == "private-vlm":
        return 200, {"choices": [{"message": {"content": "red"}}]}
    return 404, {"error": f"unexpected stub path {path}"}


def test_mcp_vision_lists_registered_models_with_catalog_capabilities(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _vision_handler)
    client, hdr = _admin_client(mcp_console)
    response = client.get("/console/api/mcp/vision", headers=hdr)
    assert response.status_code == 200
    candidates = {item["model"]: item for item in response.json()["candidates"]}
    assert candidates["qwen3.8-27b"]["capability"] == "image"
    assert candidates["qwen3.8-27b"]["catalog_matches"][0]["id"] == "alibaba/qwen3.8-27b"
    assert candidates["deepseek-v4-flash"]["capability"] == "text_only"
    assert candidates["private-vlm"]["capability"] == "unknown"


def test_mcp_vision_saves_models_dev_verified_selection(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _vision_handler)
    client, hdr = _admin_client(mcp_console)
    response = client.post("/console/api/mcp/vision", headers=hdr, json={
        "model": "qwen3.8-27b", "catalog_id": "alibaba/qwen3.8-27b"})
    assert response.status_code == 200
    stored = json.loads(mcp_console.MCP_VISION_CONF.read_text())
    assert stored["model"] == "qwen3.8-27b"
    assert stored["catalog_id"] == "alibaba/qwen3.8-27b"
    assert stored["source"] == "models.dev"


def test_mcp_vision_rejects_unrelated_catalog_override(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _vision_handler)
    client, hdr = _admin_client(mcp_console)
    response = client.post("/console/api/mcp/vision", headers=hdr, json={
        "model": "deepseek-v4-flash", "catalog_id": "alibaba/qwen3.8-27b"})
    assert response.status_code == 400
    assert "does not match" in response.json()["error"]


def test_mcp_vision_rejects_cataloged_text_only_model(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _vision_handler)
    client, hdr = _admin_client(mcp_console)
    response = client.post("/console/api/mcp/vision", headers=hdr,
                           json={"model": "deepseek-v4-flash"})
    assert response.status_code == 400
    assert "without image input" in response.json()["error"]
    assert not mcp_console.MCP_VISION_CONF.exists()


def test_mcp_vision_probes_unknown_private_model_before_saving(mcp_console, monkeypatch):
    calls = install_litellm_stub(monkeypatch, _vision_handler)
    client, hdr = _admin_client(mcp_console)
    response = client.post("/console/api/mcp/vision", headers=hdr,
                           json={"model": "private-vlm"})
    assert response.status_code == 200
    assert response.json()["selected"]["source"] == "live_probe"
    probe = next(call for call in calls if call["path"] == "/v1/chat/completions")
    content = probe["json"]["messages"][0]["content"]
    assert content[0]["image_url"]["url"].startswith("data:image/png;base64,")


def test_mcp_vision_uses_stale_catalog_when_refresh_fails(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _vision_handler)
    client, hdr = _admin_client(mcp_console)
    assert client.get("/console/api/mcp/vision", headers=hdr).status_code == 200

    def unavailable_catalog(method, path, bearer, json_body):
        if path == "/models.json":
            return 503, {"error": "offline"}
        return _vision_handler(method, path, bearer, json_body)

    install_litellm_stub(monkeypatch, unavailable_catalog)
    response = client.get("/console/api/mcp/vision?refresh=1", headers=hdr)
    assert response.status_code == 200
    assert response.json()["catalog"]["status"] == "stale"
    candidates = {item["model"]: item for item in response.json()["candidates"]}
    assert candidates["qwen3.8-27b"]["capability"] == "image"


def test_mcp_register_and_update_groups(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_handler)
    client, hdr = _admin_client(mcp_console)
    created = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "svc", "url": "https://mcp.invalid/mcp", "api_key": "secret-1234",
        "prefix": "svc_", "groups": ["home"],
    })
    assert created.status_code == 200
    assert created.json()["tools"] == [{
        "name": "ping", "description": "Health check", "input_schema": {"type": "object"},
    }]
    assert json.loads(mcp_console.EXTERNAL_MCP_CONF.read_text())[0]["groups"] == ["home"]

    listed = client.get("/console/api/mcp", headers=hdr)
    assert listed.status_code == 200
    assert listed.json()["external"][0]["groups"] == ["home"]
    assert listed.json()["groups"] == ["home"]

    updated = client.post("/console/api/mcp/groups", headers=hdr,
                          json={"name": "svc", "groups": []})
    assert updated.status_code == 200
    assert json.loads(mcp_console.EXTERNAL_MCP_CONF.read_text())[0]["groups"] == []


def test_mcp_register_preflight_uses_bearer_client_and_returns_tools(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_handler)
    calls = []
    monkeypatch.setattr(mcp_console, "mcp_client", _mcp_client_factory([
        SimpleNamespace(name="lookup", description="Find a record", inputSchema={"type": "object", "properties": {}}),
    ], calls=calls))
    client, hdr = _admin_client(mcp_console)
    response = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "svc", "url": "https://mcp.invalid/mcp", "api_key": MCP_TEST_CREDENTIAL,
        "prefix": "svc_", "groups": [],
    })
    assert response.status_code == 200
    assert calls == [("https://mcp.invalid/mcp", MCP_TEST_CREDENTIAL, mcp_console.MCP_PREFLIGHT_TIMEOUT)]
    assert response.json()["tools"][0]["name"] == "lookup"
    assert MCP_TEST_CREDENTIAL not in response.text


@pytest.mark.parametrize(("error", "category", "status"), [
    (_PreflightError("upstream returned 401 " + MCP_TEST_CREDENTIAL, 401), "auth", 401),
    (_PreflightError("connection timeout " + MCP_TEST_CREDENTIAL), "timeout", 504),
    (_PreflightError("TLS certificate failed " + MCP_TEST_CREDENTIAL), "tls", 502),
    (_PreflightError("invalid JSON-RPC protocol " + MCP_TEST_CREDENTIAL), "protocol", 422),
    (_PreflightError("connection refused " + MCP_TEST_CREDENTIAL), "network", 502),
])
def test_mcp_register_preflight_failure_preserves_registry_and_never_restarts(
        mcp_console, monkeypatch, error, category, status):
    install_litellm_stub(monkeypatch, _mcp_handler)
    original = b'[{"name":"old","url":"https://old.invalid","groups":[]}]\n'
    mcp_console.EXTERNAL_MCP_CONF.write_bytes(original)
    mcp_console.EXTERNAL_MCP_CONF.chmod(0o640)
    restarts = []
    monkeypatch.setattr(mcp_console, "mcp_client", _mcp_client_factory(error=error))
    monkeypatch.setattr(mcp_console, "restart_mcp_hub", lambda: restarts.append(1) or "ok")
    client, hdr = _admin_client(mcp_console)
    response = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "svc", "url": "https://mcp.invalid/mcp", "api_key": MCP_TEST_CREDENTIAL,
        "prefix": "svc_", "groups": [],
    })
    assert response.status_code == status
    assert response.json()["category"] == category
    assert MCP_TEST_CREDENTIAL not in response.text
    assert mcp_console.EXTERNAL_MCP_CONF.read_bytes() == original
    assert mcp_console.EXTERNAL_MCP_CONF.stat().st_mode & 0o777 == 0o600
    assert restarts == []


def test_mcp_register_zero_tools_preserves_registry_and_never_restarts(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_handler)
    original = b'[{"name":"old","url":"https://old.invalid","groups":[]}]\n'
    mcp_console.EXTERNAL_MCP_CONF.write_bytes(original)
    mcp_console.EXTERNAL_MCP_CONF.chmod(0o640)
    restarts = []
    monkeypatch.setattr(mcp_console, "mcp_client", _mcp_client_factory([]))
    monkeypatch.setattr(mcp_console, "restart_mcp_hub", lambda: restarts.append(1) or "ok")
    client, hdr = _admin_client(mcp_console)
    response = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "svc", "url": "https://mcp.invalid/mcp", "prefix": "svc_", "groups": [],
    })
    assert response.status_code == 422
    assert response.json()["category"] == "zero_tools"
    assert mcp_console.EXTERNAL_MCP_CONF.read_bytes() == original
    assert mcp_console.EXTERNAL_MCP_CONF.stat().st_mode & 0o777 == 0o600
    assert restarts == []


def test_mcp_register_rejects_builtin_and_inter_entry_tool_collisions(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_handler)
    client, hdr = _admin_client(mcp_console)
    monkeypatch.setattr(mcp_console, "mcp_client", _mcp_client_factory([
        SimpleNamespace(name="image", description="", inputSchema={}),
    ]))
    builtin = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "bad", "url": "https://mcp.invalid/mcp", "prefix": "analyze_", "groups": [],
    })
    assert builtin.status_code == 422 and builtin.json()["category"] == "collision"
    assert not mcp_console.EXTERNAL_MCP_CONF.exists()

    mcp_console.write_mcp_conf([{"name": "old", "url": "https://old.invalid/mcp", "api_key": "",
                                  "prefix": "svc_", "groups": []}])
    monkeypatch.setattr(mcp_console, "mcp_client", _mcp_client_factory([
        SimpleNamespace(name="ping", description="", inputSchema={}),
    ]))
    collision = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "new", "url": "https://new.invalid/mcp", "prefix": "svc_", "groups": [],
    })
    assert collision.status_code == 422 and collision.json()["category"] == "collision"
    assert [entry["name"] for entry in mcp_console.read_mcp_conf()] == ["old"]


def test_mcp_attestation_failure_restores_same_inode_without_success(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_handler)
    original = b'[{"name":"old","url":"https://old.invalid","groups":[]}]\n'
    mcp_console.EXTERNAL_MCP_CONF.write_bytes(original)
    mcp_console.EXTERNAL_MCP_CONF.chmod(0o600)
    inode = mcp_console.EXTERNAL_MCP_CONF.stat().st_ino
    readiness = iter([False, True])
    restarts = []

    async def attestation_fails_then_prior_state(_sha, _owners=None):
        return next(readiness)

    monkeypatch.setattr(mcp_console, "mcp_hub_ready", attestation_fails_then_prior_state)
    monkeypatch.setattr(mcp_console, "restart_mcp_hub", lambda: restarts.append(1) or "ok")
    client, hdr = _admin_client(mcp_console)
    response = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "svc", "url": "https://mcp.invalid/mcp", "prefix": "svc_", "groups": [],
    })
    assert response.status_code == 502
    assert response.json()["error"].startswith("mcp-hub")
    assert mcp_console.EXTERNAL_MCP_CONF.read_bytes() == original
    assert mcp_console.EXTERNAL_MCP_CONF.stat().st_ino == inode
    assert mcp_console.EXTERNAL_MCP_CONF.stat().st_mode & 0o777 == 0o600
    assert len(restarts) == 2


def test_mcp_registry_rejects_symlink_and_bootstraps_mode_0600(mcp_console, tmp_path):
    target = tmp_path / "target.json"
    target.write_text("[]\n")
    mcp_console.EXTERNAL_MCP_CONF.symlink_to(target)
    with pytest.raises(mcp_console.MCPRegistryError):
        mcp_console._registry_snapshot()

    mcp_console.EXTERNAL_MCP_CONF.unlink()
    mcp_console.write_mcp_conf([])
    assert mcp_console.EXTERNAL_MCP_CONF.is_file()
    assert not mcp_console.EXTERNAL_MCP_CONF.is_symlink()
    assert mcp_console.EXTERNAL_MCP_CONF.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("tools", [
    [SimpleNamespace(name=f"tool{i}", description="", inputSchema={}) for i in range(65)],
    [SimpleNamespace(name="deep", description="", inputSchema=_deep_schema(13))],
    [SimpleNamespace(name="wide", description="", inputSchema={"blob": "x" * (16 * 1024)})],
])
def test_mcp_metadata_bounds_reject_before_mutation(mcp_console, tools):
    with pytest.raises(mcp_console.MCPMetadataError):
        mcp_console.mcp_tool_metadata(tools)


def test_mcp_preflight_walks_wrapped_failures_without_reflecting_credentials(mcp_console):
    credential = MCP_TEST_CREDENTIAL
    auth = _PreflightError("wrapped failure " + credential)
    auth.status_code = 403
    grouped = ExceptionGroup("outer", [RuntimeError("timed out " + credential), auth])
    category, status, message = mcp_console.mcp_preflight_failure(grouped)
    assert (category, status) == ("auth", 401)
    assert credential not in message

    timeout = RuntimeError("outer")
    timeout.__cause__ = TimeoutError("timed out " + credential)
    category, status, message = mcp_console.mcp_preflight_failure(timeout)
    assert (category, status) == ("timeout", 504)
    assert credential not in message


def test_mcp_mutation_coordinator_serializes_register_and_group_rename(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_handler)
    mcp_console.write_mcp_conf([{"name": "svc", "url": "https://mcp.invalid/mcp", "api_key": "",
                                  "prefix": "svc_", "groups": ["home"]}])

    async def require_admin(_request, role="admin"):
        return {"role": role}

    async def snapshot():
        return {"groups": {"home": {}}, "sites": [], "keys": []}

    async def apply(entries, _owners=None):
        await asyncio.sleep(0.01)
        mcp_console.write_mcp_conf(entries)
        return True, "ok"

    async def request_json(body):
        raw = json.dumps(body).encode()
        sent = False
        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.request", "body": b"", "more_body": False}
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)

    monkeypatch.setattr(mcp_console, "require", require_admin)
    monkeypatch.setattr(mcp_console, "group_snapshot", snapshot)
    monkeypatch.setattr(mcp_console, "apply_mcp_conf", apply)

    async def run_overlap():
        register, rename = await asyncio.gather(
            request_json({"name": "other", "url": "https://other.invalid/mcp", "prefix": "other_", "groups": []}),
            request_json({"from": "home", "to": "family"}),
        )
        return await asyncio.gather(mcp_console.api_mcp_register(register), mcp_console.api_groups_rename(rename))

    first, second = asyncio.run(run_overlap())
    assert first.status_code == 200 and second.status_code == 200
    final = {entry["name"]: entry for entry in mcp_console.read_mcp_conf()}
    assert set(final) == {"svc", "other"}
    assert final["svc"]["groups"] == ["family"]


def test_mcp_register_rejects_unknown_group(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_handler)
    client, hdr = _admin_client(mcp_console)
    resp = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "svc", "url": "https://mcp.invalid/mcp", "prefix": "svc_",
        "groups": ["unknown"],
    })
    assert resp.status_code == 400
    assert "unknown groups" in resp.json()["error"]
    assert not mcp_console.EXTERNAL_MCP_CONF.exists()


@pytest.mark.parametrize("groups", [None, False, 0, "", {}, [""], [0]])
def test_mcp_register_rejects_present_malformed_groups(mcp_console, monkeypatch, groups):
    install_litellm_stub(monkeypatch, _mcp_handler)
    client, hdr = _admin_client(mcp_console)
    resp = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "svc", "url": "https://mcp.invalid/mcp", "prefix": "svc_",
        "groups": groups,
    })
    assert resp.status_code == 400
    assert not mcp_console.EXTERNAL_MCP_CONF.exists()


def test_mcp_config_restored_when_restart_fails(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_handler)
    original = b'[{"name":"old","url":"https://old.invalid","groups":[]}]\n'
    mcp_console.EXTERNAL_MCP_CONF.write_bytes(original)
    mcp_console.EXTERNAL_MCP_CONF.chmod(0o640)
    monkeypatch.setattr(mcp_console, "restart_mcp_hub", lambda: "exit 1")
    client, hdr = _admin_client(mcp_console)
    resp = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "svc", "url": "https://mcp.invalid/mcp", "prefix": "svc_", "groups": []})
    assert resp.status_code == 502
    assert mcp_console.EXTERNAL_MCP_CONF.read_bytes() == original
    assert mcp_console.EXTERNAL_MCP_CONF.stat().st_mode & 0o777 == 0o600


def test_mcp_config_restored_when_readiness_fails(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_handler)
    mcp_console.write_mcp_conf([])
    original = mcp_console.EXTERNAL_MCP_CONF.read_bytes()
    calls = []
    monkeypatch.setattr(mcp_console, "restart_mcp_hub", lambda: calls.append(1) or "ok")

    readiness = iter([False, True])

    async def not_ready_then_restored(_expected_sha256, _expected_owners=None):
        return next(readiness)

    monkeypatch.setattr(mcp_console, "mcp_hub_ready", not_ready_then_restored)
    client, hdr = _admin_client(mcp_console)
    resp = client.post("/console/api/mcp/register", headers=hdr, json={
        "name": "svc", "url": "https://mcp.invalid/mcp", "prefix": "svc_", "groups": []})
    assert resp.status_code == 502
    assert mcp_console.EXTERNAL_MCP_CONF.read_bytes() == original
    assert len(calls) == 2


def test_mcp_hub_ready_waits_for_delayed_candidate_and_rollback_attestation(tmp_path, monkeypatch):
    mod = _load(tmp_path)
    clock = [0.0]
    attempts = [0]
    state = {}
    ready_state = {}
    timeouts = []

    class Response:
        status_code = 200
        def json(self):
            return state

    class DelayedClient:
        def __init__(self, timeout):
            timeouts.append(timeout)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, _url):
            attempts[0] += 1
            if attempts[0] < 4:
                state.update({"sha256": "not-ready", "ok": False, "tools": {}})
            else:
                state.update(ready_state)
            return Response()

    async def advance(seconds):
        clock[0] += seconds

    monkeypatch.setattr(mod.httpx, "AsyncClient", DelayedClient)
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mod.asyncio, "sleep", advance)
    mod.MCP_HUB_READY_TIMEOUT = 2.0
    mod.MCP_HUB_READY_POLL_INTERVAL = 0.25

    candidate_owners = {"analyze_image": "builtin", "zai_search_webSearchPrime": "zai-search"}
    ready_state.update({"sha256": "candidate", "ok": True, "tools": candidate_owners})
    assert asyncio.run(mod.mcp_hub_ready("candidate", candidate_owners)) is True
    assert attempts[0] == 4

    attempts[0] = 0
    ready_state.update({"sha256": "previous", "ok": True, "tools": {"analyze_image": "builtin"}})
    assert asyncio.run(mod.mcp_hub_ready("previous")) is True
    assert attempts[0] == 4
    assert all(timeout <= 2.0 for timeout in timeouts)


@pytest.mark.parametrize(("raw", "expected"), [
    ("inf", 45.0), ("-inf", 45.0), ("nan", 45.0), ("invalid", 45.0), ("60", 60.0),
])
def test_mcp_readiness_timeout_requires_finite_seconds(tmp_path, raw, expected):
    mod = _load(tmp_path, {"MCP_HUB_READY_TIMEOUT": raw})
    assert mod.MCP_HUB_READY_TIMEOUT == expected


def test_restart_timeout_is_reported(mcp_console, monkeypatch):
    def timeout(*args, **kwargs):
        raise mcp_console.subprocess.TimeoutExpired(args[0], 60)

    monkeypatch.setattr(mcp_console.subprocess, "run", timeout)
    assert mcp_console.restart_mcp_hub() == "restart timed out"


def test_groups_snapshot_counts_mcp_and_blocks_delete(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_only_handler)
    mcp_console.write_mcp_conf([{
        "name": "svc", "url": "https://mcp.invalid/mcp", "api_key": "",
        "prefix": "svc_", "groups": ["home"],
    }])
    client, hdr = _admin_client(mcp_console)
    rows = client.get("/console/api/groups", headers=hdr).json()["groups"]
    assert next(row for row in rows if row["name"] == "home")["mcps"] == 1
    blocked = client.post("/console/api/groups/delete", headers=hdr, json={"name": "home"})
    assert blocked.status_code == 409
    assert "MCP" in blocked.json()["error"]


def test_group_rename_updates_mcp_bindings(mcp_console, monkeypatch):
    install_litellm_stub(monkeypatch, _mcp_only_handler)
    mcp_console.write_mcp_conf([{
        "name": "svc", "url": "https://mcp.invalid/mcp", "api_key": "",
        "prefix": "svc_", "groups": ["home"],
    }])
    client, hdr = _admin_client(mcp_console)
    resp = client.post("/console/api/groups/rename", headers=hdr,
                       json={"from": "home", "to": "family"})
    assert resp.status_code == 200
    assert resp.json()["mcps_rebound"] == 1
    assert json.loads(mcp_console.EXTERNAL_MCP_CONF.read_text())[0]["groups"] == ["family"]


def test_group_rename_rolls_back_keys_before_mcp_on_partial_failure(mcp_console, monkeypatch):
    keys = [
        {"token": "a" * 64, "metadata": {"group": "home"}},
        {"token": "b" * 64, "metadata": {"group": "home"}},
    ]
    updates = []

    def handler(method, path, bearer, body):
        if path == "/global/spend":
            return 200, {}
        if path == "/key/list":
            return 200, {"keys": keys}
        if path == "/model/info":
            return 200, {"data": []}
        if path == "/onboard/admin/list":
            return 200, {"sites": []}
        if path == "/key/update":
            updates.append(body)
            if body["key"] == "b" * 64:
                return 500, {"error": "failed"}
            return 200, {"ok": True}
        return 404, {"error": path}

    install_litellm_stub(monkeypatch, handler)
    original = [{"name": "svc", "url": "https://mcp.invalid/mcp", "groups": ["home"]}]
    mcp_console.write_mcp_conf(original)
    client, hdr = _admin_client(mcp_console)
    resp = client.post("/console/api/groups/rename", headers=hdr,
                       json={"from": "home", "to": "family"})
    assert resp.status_code == 502
    assert json.loads(mcp_console.EXTERNAL_MCP_CONF.read_text()) == original
    assert updates[-1] == {"key": "a" * 64, "metadata": {"group": "home"}}


@pytest.mark.parametrize("models", [
    ["DeepSeek-V4.1-Flash-1017"],
    ["qwen3.8-27b", "a" * 64],
    ["legacy-model"],
    [],
])
def test_key_update_accepts_model_names_and_clearing(console, monkeypatch, models):
    updates = []

    def handler(method, path, bearer, body):
        if path == "/key/update":
            updates.append(body)
            return 200, {"ok": True}
        return _handler(method, path, bearer, body)

    install_litellm_stub(monkeypatch, handler)
    client, hdr = _admin_client(console)
    token = hashlib.sha256(USER_KEY.encode()).hexdigest()
    resp = client.post("/console/api/keys/update", headers=hdr,
                       json={"key": token, "alias": "mao", "models": models})
    assert resp.status_code == 200, resp.text
    assert updates == [{"key": token, "key_alias": "mao", "models": models}]


@pytest.mark.parametrize("models", [
    "DeepSeek-V4.1-Flash-1017", {}, False, 0, "", None,
    [123], [None], [{}], [""], ["a" * 65], ["model name"], ["model\n"],
])
def test_key_update_rejects_invalid_models_without_forwarding(console, monkeypatch, models):
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_client(console)
    resp = client.post("/console/api/keys/update", headers=hdr,
                       json={"key": "a" * 64, "models": models})
    assert resp.status_code == 400
    assert resp.json()["error"] == "bad models list"


def test_historic_key_import_requires_matching_live_key(console, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    token = hashlib.sha256(USER_KEY.encode()).hexdigest()
    client, hdr = _admin_client(console)
    bad = client.post("/console/api/keys/import", headers=hdr,
                      json={"key": token, "plaintext": "sk-wrong"})
    assert bad.status_code == 400
    assert console.vault_get(token) == ""
    ok = client.post("/console/api/keys/import", headers=hdr,
                     json={"key": token, "plaintext": USER_KEY})
    assert ok.status_code == 200
    assert ok.json()["key"] == USER_KEY
    assert console.vault_get(token) == USER_KEY


def test_mcp_use_config_never_contains_placeholder_and_binds_reveal_generation():
    source = (CONSOLE_DIR / "static" / "mcp.html").read_text()
    assert "sk-（请选择用户 Key）" not in source
    assert "generation !== revealGeneration" in source
    assert "'/keys/import'" in source
    assert "id=\"vision-model\"" in source
    assert "'/mcp/vision'" in source
    assert "catalog_id: catalog.value" in source


def test_mcp_usage_overview_has_ranges_states_refresh_and_stale_protection():
    source = (CONSOLE_DIR / "static" / "mcp.html").read_text()
    for required in (
            "mcp-tab-tools", "mcp-tab-external", "mcp-tab-usage", "mcp-tab-config",
            "工具与模型", "外部服务", "调用用量", "接入配置",
            "aria-controls=\"mcp-pane-usage\"", "aria-labelledby=\"mcp-tab-usage\"",
            "data-mcp-main-tab=\"usage\"", "data-mcp-main-pane=\"usage\"",
            "按 Key 调用", "id=\"filter-mcp-usage-days\"", "value=\"1\"", "value=\"7\"",
            "value=\"30\"", "今天", "最近 7 天", "最近 30 天", "↻ 刷新",
            "↻ 刷新中…", "正在加载", "数据已刷新", "暂无 MCP 工具调用", "MCP 工具调用加载失败",
            "window.pfErr(message)", "flex-wrap:wrap", "mcpUsageRequest",
            "request !== mcpUsageRequest", "'/mcp/usage?days=' + mcpUsageDays",
            "renderUsageStats(total, keys.length, Object.keys(allTools).length)",
            "mcp-usage-table-wrap", "Asia/Shanghai", "data-mcp-client-tab=\"codex\""):
        assert required in source
    assert 'id="mcp-tab-usage" role="tab" aria-selected="true"' in source
    assert "失败率" not in source
    assert "失败数" not in source
    assert "最后调用" not in source
    assert "mcp-usage-table-wrap { overflow-x:auto; min-height" in source
    assert "data-pf-bound=\"1\"" in source


def test_context_optimization_wildcard_policy_is_not_shown_as_one_key():
    """回归（2026-12-16）：策略 keys=["*"] 时概览显示「1 个 Key」、计数显示「已选 0/N」，
    看起来只有一个 Key 在优化；实际全量 Key 生效。概览与计数都要按通配显示。"""
    source = (CONSOLE_DIR / "static" / "usage.html").read_text()
    assert "(wildcard ? '全量 Key' : fmt((policy.keys || []).length) + ' 个 Key')" in source
    assert "$('ug-opt-all-keys').checked\n        ? '全量 Key 生效（共 ' + a.length + ' 个，单项勾选已停用）'" in source
    # 切换「全量 Key」时计数随之刷新
    assert "input.disabled = $('ug-opt-all-keys').checked; }); update(); });" in source


def test_usage_filters_refresh_from_full_selected_range():
    """issue #106 用量页：筛选语义在服务端（query 参数），下拉随范围重填、失效选择复位。"""
    source = (CONSOLE_DIR / "static" / "usage.html").read_text()
    assert "function fillDimOptions()" in source
    assert "await window.pfApi('GET', '/usage' + sumQuery())" in source
    assert "if (Array.from(el.options).some(function (o) { return o.value === old; })) el.value = old;" in source
    # 明细：服务端过滤参数 + 客户端分页/导出
    assert "'&limit=2000'" in source
    assert "['key', rl.key], ['model', rl.model], ['node', rl.node], ['endpoint', rl.ep], ['status', rl.status], ['q', rl.q]" in source
    assert "function exportCsv()" in source
    # 明细下拉同样随数据重填
    assert "function fillRecFilters()" in source


def test_usage_logs_api_passes_filters_to_database(console_admin, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    seen = {}

    async def filtered_logs(days, cursor, limit, key_suffix="", model="", filters=None,
                            status="", q="", range_from=None, range_to=None):
        seen.update(days=days, cursor=cursor, limit=limit, key_suffix=key_suffix, model=model,
                    status=status, q=q)
        return [], None

    monkeypatch.setattr(console_admin, "usage_logs", filtered_logs)
    with TestClient(console_admin.app) as client:
        login = client.post("/console/api/admin-login",
                            json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=XRW)
        response = client.get(
            "/console/api/usage/logs?days=30&limit=20&key=a1b2&model=qwen&status=failure&q=timeout",
            headers={"Cookie": _cookie_of(login)})

    assert response.status_code == 200
    assert seen == {"days": 30.0, "cursor": "", "limit": 20, "key_suffix": "a1b2", "model": "qwen",
                    "status": "failure", "q": "timeout"}


def test_key_label_separates_deleted_from_never_issued_keys(console_admin):
    """回归（2026-12-16 公网扫描器撞库）：不在有效 Key 表的哈希过去一律显示「已删除密钥」，
    把外部 Key 误标成我们自己删过的 Key。现在只有 DeletedVerificationToken 里的才算已删除。"""
    aliases = {"a" * 64: "unit-user"}
    deleted = {"b" * 64: "old-laptop", "c" * 64: ""}
    label = console_admin.key_label
    assert label("a" * 64, aliases, deleted) == "unit-user"
    assert label("litellm_proxy_master_key", aliases, deleted) == "管理员（master key）"
    assert label("b" * 64, aliases, deleted) == "已删除密钥（old-laptop）"
    assert label("c" * 64, aliases, deleted) == "已删除密钥"
    assert label("d" * 64, aliases, deleted) == "无效密钥"


def test_usage_logs_label_deleted_and_unknown_keys(console_admin, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    active = hashlib.sha256(USER_KEY.encode()).hexdigest()
    deleted, unknown = "b" * 64, "e" * 64

    def row(ak, status):
        return {"api_key": ak, "api_base": "", "call_type": "", "startTime": "2026-12-16T08:20:43+00:00",
                "status": status, "model": "?"}

    async def fake_logs(days, cursor, limit, key_suffix="", model="", filters=None,
                        status="", q="", range_from=None, range_to=None):
        return [row(active, "success"), row(deleted, "failure"), row(unknown, "failure")], None

    async def fake_deleted():
        return {deleted: "old-laptop"}

    monkeypatch.setattr(console_admin, "usage_logs", fake_logs)
    monkeypatch.setattr(console_admin, "usage_deleted_keys_db", fake_deleted)
    monkeypatch.setattr(console_admin, "_usage_alias_cache", (0, {}))
    monkeypatch.setattr(console_admin, "_usage_deleted_cache", (0, {}))
    client, hdr = _admin_login(console_admin)
    resp = client.get("/console/api/usage/logs?days=1", headers=hdr)
    assert resp.status_code == 200
    assert [r["alias"] for r in resp.json()["logs"]] == ["unit-user", "已删除密钥（old-laptop）", "无效密钥"]


def test_usage_deleted_keys_falls_back_when_database_unavailable(console_admin, monkeypatch):
    async def broken():
        raise OSError("usage database down")

    monkeypatch.setattr(console_admin, "usage_deleted_keys_db", broken)
    monkeypatch.setattr(console_admin, "_usage_deleted_cache", (0, {"f" * 64: "kept"}))
    # 查库失败不拖垮用量页：沿用上一次的表（冷启动时为空表，标签退化为「无效密钥」）
    assert asyncio.run(console_admin.usage_deleted_keys()) == {"f" * 64: "kept"}


def test_mcp_registration_uses_accessible_page_confirmation_without_native_dialogs():
    source = (CONSOLE_DIR / "static" / "mcp.html").read_text()
    assert "confirm(" not in source
    assert 'id="modal-mcp-confirm"' in source
    assert 'role="dialog"' in source
    assert 'aria-modal="true"' in source
    assert "openMcpConfirm" in source
    assert "submitMcpConfirm" in source
    assert "sourceModal: 'modal-newmcp'" in source
    assert "sourceModal: 'modal-mcpgroups'" in source
    assert "setMcpConfirmInert" in source
    assert "aria-live=\"assertive\"" in source
    assert "e.key === 'Escape'" in source


def test_mcp_runbook_documents_bigmodel_batch_and_safe_backup_receipts():
    source = (CONSOLE_DIR.parent / "docs" / "runbook.md").read_text()
    for required in (
            "zai-search", "https://open.bigmodel.cn/api/mcp/web_search_prime/mcp", "zai_search_", "webSearchPrime",
            "zai-reader", "https://open.bigmodel.cn/api/mcp/web_reader/mcp", "zai_reader_", "webReader",
            "zai-zread", "https://open.bigmodel.cn/api/mcp/zread/mcp", "zai_zread_",
            "search_doc", "get_repo_structure", "read_file", "不绑定任何 groups", "每次只注册一项",
            "绝不包含 JSON", "外部凭据"):
        assert required in source


def test_pi_and_dsh_use_config_contracts():
    source = (CONSOLE_DIR / "static" / "keys.html").read_text()

    assert "pi-settings-json" in source
    assert "api: 'openai-completions'" in source
    assert "supportsReasoningEffort: true" in source
    assert "requiresReasoningContentOnAssistantMessages: true" in source
    assert "defaultThinkingLevel: 'high'" in source
    assert "enabledModels:" in source
    assert "'private-llm/deepseek-v4-flash-0731:high'" in source
    assert "'private-llm/qwen3.8-27b:low'" in source
    for level in ("off", "minimal", "low", "medium", "xhigh"):
        assert f"{level}: null" in source
    assert "high: 'high'" in source
    assert "max: 'max'" in source

    assert "dsh-credentials-yaml" in source
    assert "dsh-settings-yaml" in source
    assert "apiKeyEnv: LLM_PORTAL_API_KEY" in source
    assert "contextWindow: 1048576" in source
    assert "maxTokens: 32768" in source
    assert "reasoningEfforts:" in source
    assert "agent-default-model:" in source
    assert "provider: private-llm" in source
    assert "reasoningEffort: high" in source
    assert "thinkingFormat:" not in source

    # models.dev advertises video too, but Pi's models.json schema only accepts
    # text/image inputs. Do not inherit unsupported catalog modalities or
    # DeepSeek's provider-specific high/max effort mapping.
    assert "id: qwen3.8-27b" in source
    assert "name: \"Private Qwen3.8 27B\"" in source
    assert "contextWindow: 262144" in source
    assert "id: 'qwen3.8-27b'" in source
    assert "input: ['text', 'image']" in source
    assert "input: ['text', 'image', 'video']" not in source
    assert "contextWindow: 262144," in source

    # The addition must not change the established DeepSeek default contract.
    assert "model: deepseek-v4-flash-0731" in source
    assert "defaultModel: 'deepseek-v4-flash-0731'" in source
    assert "defaultThinkingLevel: 'high'" in source


def test_logout_removes_session(console, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console.app) as client:
        ok = client.post("/console/api/login", json={"key": USER_KEY}, headers=XRW)
        cookie = _cookie_of(ok)
        assert client.post("/console/api/logout", headers={"Cookie": cookie, **XRW}).status_code == 200
        assert client.get("/console/api/me", headers={"Cookie": cookie}).status_code == 401
    assert _rows(console) == []                       # 会话行已删


# ---------------------------------------------------------------- 思考强度提取

def test_row_effort_prefers_spend_logs_metadata(console):
    # 生产实际落库形态：LiteLLM 1.96.2 写库白名单只保留 spend_logs_metadata
    assert console.row_effort({"metadata": {"spend_logs_metadata": {"effort": "high"}}}) == "high"
    assert console.row_effort({"metadata": {"spend_logs_metadata": {"effort": "budget:8192"}}}) == "budget:8192"


def test_row_effort_fallback_shapes(console):
    assert console.row_effort({"metadata": {"requester_metadata": {"effort": "low"}}}) == "low"
    assert console.row_effort({"metadata": {"effort": "medium"}}) == "medium"   # 形态兜底
    assert console.row_effort({"metadata": {"usage_object": {}}}) == ""        # 历史行/未携带
    assert console.row_effort({}) == ""


# ---------------------------------------------------------------- issue #46 直通白名单

def test_rebuild_deployments_carry_allowed_openai_params(console, monkeypatch):
    """retag_site / 别名克隆都靠「/model/new 重建 + /model/delete 删旧」改 deployment——
    重建 payload 必须带 allowed_openai_params，否则一次分组改写就把 reasoning_effort
    直通（issue #46）洗掉。"""
    import asyncio

    dep = {"model_name": "m1",
           "litellm_params": {"model": "openai/m1", "api_base": "http://10.77.0.21:8890/v1",
                              "tags": ["home"], "connect_timeout": 5, "timeout": 600},
           "model_info": {"id": "dep-1"}}

    def handler(method, path, bearer, json_body):
        if path == "/model/info":
            return 200, {"data": [dep]}
        if path in ("/model/new", "/model/delete"):
            return 200, {"ok": True}
        if path == "/global/spend" and bearer == MASTER_KEY:   # master key 网页登录的探活
            return 200, {}
        return 404, {"error": f"unexpected stub path {path}"}

    calls = install_litellm_stub(monkeypatch, handler)
    assert asyncio.run(console.retag_site("10.77.0.21", ["lab"])) == []
    lp = [c for c in calls if c["path"] == "/model/new"][0]["json"]["litellm_params"]
    assert lp["allowed_openai_params"] == ["reasoning_effort"]
    assert lp["tags"] == ["lab"]                      # retag 既有语义不变

    calls.clear()
    with TestClient(console.app) as client:           # 别名克隆走正式路由（需登录会话）
        ok = client.post("/console/api/login", json={"key": MASTER_KEY}, headers=XRW)
        cookie = _cookie_of(ok)
        resp = client.post("/console/api/models/alias",
                           headers={"Cookie": cookie, **XRW},
                           json={"alias": "m1-copy", "target": "m1"})
    assert resp.status_code == 200
    lp = [c for c in calls if c["path"] == "/model/new"][0]["json"]["litellm_params"]
    assert lp["allowed_openai_params"] == ["reasoning_effort"]
    assert lp["model"] == "openai/m1"


# ---------------------------------------------------------------- 站点模型管理（探测/添加/刷新/删除）

SM_SITE = {"name": "workstation", "pubkey": "PUBKEY0", "wg_ip": "10.77.0.14",
           "models": "[]", "groups": '["home"]', "status": "active", "created_at": 1700000000}
UPSTREAM_IDS = ["qwen3.8-27b-mtp2"]                 # 站点上游 /v1/models 实际在服务的 id


def _sm_handler(deps=None, upstream_ids=None):
    """桩 LiteLLM + onboardd + 站点上游。站点上游探测的 /v1/models 不带
    Authorization 头，据此与网关自身 /v1/models（master key）区分。"""
    deps = [] if deps is None else deps
    upstream_ids = UPSTREAM_IDS if upstream_ids is None else upstream_ids

    def handler(method, path, bearer, json_body):
        if path == "/onboard/admin/list":
            return 200, {"sites": [dict(SM_SITE)]}
        if path == "/v1/models" and not bearer:
            return 200, {"data": [{"id": i, "owned_by": "llamacpp"} for i in upstream_ids]}
        if path == "/model/info":
            return 200, {"data": deps}
        if path in ("/model/new", "/model/delete", "/onboard/admin/models"):
            return 200, {"ok": True}
        if path == "/global/spend" and bearer == MASTER_KEY:
            return 200, {}
        return 404, {"error": f"unexpected stub path {path}"}

    return handler


def _admin_client(console):
    client = TestClient(console.app)
    ok = client.post("/console/api/login", json={"key": MASTER_KEY}, headers=XRW)
    return client, {"Cookie": _cookie_of(ok), **XRW}


def test_sites_probe_returns_upstream_ids(console, monkeypatch):
    install_litellm_stub(monkeypatch, _sm_handler(upstream_ids=["b", "a"]))
    client, hdr = _admin_client(console)
    resp = client.get("/console/api/sites/probe?site=workstation&port=8004", headers=hdr)
    assert resp.status_code == 200
    body = resp.json()
    assert [m["id"] for m in body["models"]] == ["b", "a"]   # 去重保序
    assert body["api_base"] == "http://10.77.0.14:8004/v1"
    # 未知站点 / 坏端口 / 用户角色
    assert client.get("/console/api/sites/probe?site=ghost&port=8004", headers=hdr).status_code == 404
    assert client.get("/console/api/sites/probe?site=workstation&port=abc", headers=hdr).status_code == 400


def test_sites_probe_rejects_user_role(console, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    with TestClient(console.app) as client:
        ok = client.post("/console/api/login", json={"key": USER_KEY}, headers=XRW)
        resp = client.get("/console/api/sites/probe?site=x&port=1",
                          headers={"Cookie": _cookie_of(ok)})
    assert resp.status_code == 403


def test_sites_models_add(console, monkeypatch):
    dep = {"model_name": "deepseek-v4-flash-0731",
           "litellm_params": {"model": "openai/deepseek-v4-flash-0731",
                              "api_base": "http://10.77.0.14:8890/v1", "tags": ["home"]},
           "model_info": {"id": "dep-ds"}}
    calls = install_litellm_stub(monkeypatch, _sm_handler(deps=[dep]))
    client, hdr = _admin_client(console)
    resp = client.post("/console/api/sites/models", headers=hdr,
                       json={"site": "workstation", "name": "qwen3.8-27b",
                             "port": 8004, "upstream_model": "qwen3.8-27b-mtp2"})
    assert resp.status_code == 200
    assert resp.json()["upstream_model"] == "qwen3.8-27b-mtp2"
    new = [c for c in calls if c["path"] == "/model/new"][0]["json"]
    assert new["model_name"] == "qwen3.8-27b"                 # 对外名（带点号，MODEL_RE 放行）
    lp = new["litellm_params"]
    assert lp["model"] == "openai/qwen3.8-27b-mtp2"           # 上游真名
    assert lp["api_base"] == "http://10.77.0.14:8004/v1"
    assert lp["tags"] == ["home"]                             # 分组沿站点现状
    assert lp["allowed_openai_params"] == ["reasoning_effort"]
    sync = [c for c in calls if c["path"] == "/onboard/admin/models"][0]["json"]
    assert {"name": "qwen3.8-27b", "port": 8004,
            "upstream_model": "qwen3.8-27b-mtp2"} in sync["models"]


def test_sites_models_add_duplicate_409(console, monkeypatch):
    dep = {"model_name": "qwen3.8-27b",
           "litellm_params": {"model": "openai/qwen3.8-27b-mtp2",
                              "api_base": "http://10.77.0.14:8004/v1"},
           "model_info": {"id": "dep-1"}}
    install_litellm_stub(monkeypatch, _sm_handler(deps=[dep]))
    client, hdr = _admin_client(console)
    resp = client.post("/console/api/sites/models", headers=hdr,
                       json={"site": "workstation", "name": "qwen3.8-27b", "port": 8004})
    assert resp.status_code == 409


def test_sites_models_refresh_rebuilds_upstream(console, monkeypatch):
    """换模型场景：对外名/api_base/tags/限流保留，仅换上游 model id；先建新后删旧。"""
    dep = {"model_name": "qwen3.6-35b-fp8",
           "litellm_params": {"model": "openai/qwen3.6-35b-fp8",
                              "api_base": "http://10.77.0.14:8004/v1",
                              "tags": ["home"], "rpm": 7},
           "model_info": {"id": "dep-q"}}
    calls = install_litellm_stub(monkeypatch, _sm_handler(deps=[dep]))
    client, hdr = _admin_client(console)
    resp = client.post("/console/api/sites/models/refresh", headers=hdr,
                       json={"site": "workstation", "name": "qwen3.6-35b-fp8",
                             "port": 8004, "upstream_model": "qwen3.8-27b-mtp2"})
    assert resp.status_code == 200
    body = resp.json()
    assert (body["previous"], body["upstream_model"]) == ("qwen3.6-35b-fp8", "qwen3.8-27b-mtp2")
    seq = [c["path"] for c in calls if c["path"] in ("/model/new", "/model/delete")]
    assert seq == ["/model/new", "/model/delete"]             # 不留零 deployment 窗口
    new = [c for c in calls if c["path"] == "/model/new"][0]["json"]
    assert new["model_name"] == "qwen3.6-35b-fp8"             # 对外名不变，订阅方无感
    lp = new["litellm_params"]
    assert lp["model"] == "openai/qwen3.8-27b-mtp2"
    assert lp["rpm"] == 7 and lp["tags"] == ["home"]
    assert [c for c in calls if c["path"] == "/model/delete"][0]["json"] == {"id": "dep-q"}
    sync = [c for c in calls if c["path"] == "/onboard/admin/models"][0]["json"]
    assert sync["models"] == [{"name": "qwen3.6-35b-fp8", "port": 8004,
                               "upstream_model": "qwen3.8-27b-mtp2"}]


def test_sites_models_refresh_unchanged_and_unknown(console, monkeypatch):
    dep = {"model_name": "m1",
           "litellm_params": {"model": "openai/qwen3.8-27b-mtp2",
                              "api_base": "http://10.77.0.14:8004/v1"},
           "model_info": {"id": "dep-1"}}
    install_litellm_stub(monkeypatch, _sm_handler(deps=[dep]))
    client, hdr = _admin_client(console)
    same = client.post("/console/api/sites/models/refresh", headers=hdr,
                       json={"site": "workstation", "name": "m1",
                             "port": 8004, "upstream_model": "qwen3.8-27b-mtp2"})
    assert same.status_code == 200 and same.json()["unchanged"] is True
    missing = client.post("/console/api/sites/models/refresh", headers=hdr,
                          json={"site": "workstation", "name": "nope",
                                "port": 8004, "upstream_model": "x"})
    assert missing.status_code == 404


def test_sites_models_delete(console, monkeypatch):
    dep = {"model_name": "qwen3.6-35b-fp8",
           "litellm_params": {"model": "openai/qwen3.6-35b-fp8",
                              "api_base": "http://10.77.0.14:8004/v1"},
           "model_info": {"id": "dep-q"}}
    calls = install_litellm_stub(monkeypatch, _sm_handler(deps=[dep]))
    client, hdr = _admin_client(console)
    resp = client.post("/console/api/sites/models/delete", headers=hdr,
                       json={"site": "workstation", "name": "qwen3.6-35b-fp8", "port": 8004})
    assert resp.status_code == 200
    assert [c for c in calls if c["path"] == "/model/delete"][0]["json"] == {"id": "dep-q"}
    sync = [c for c in calls if c["path"] == "/onboard/admin/models"][0]["json"]
    assert sync["models"] == []                               # 登记簿同步清空


def test_sites_lists_known_ports(console, monkeypatch):
    """/sites 返回 known_ports（deployment ∪ 登记簿端口）——前端「添加模型」的
    端口下拉数据源，杜绝手打端口拼错 api_base。"""
    dep = {"model_name": "qwen3.6-35b-fp8",
           "litellm_params": {"model": "openai/qwen3.6-35b-fp8",
                              "api_base": "http://10.77.0.14:8004/v1"},
           "model_info": {"id": "dep-1"}}

    def handler(method, path, bearer, json_body):
        if path == "/onboard/admin/list":
            # 登记簿里另有一个端口 9000（尚无 deployment）也应出现在已知端口里
            site = dict(SM_SITE, models='[{"name": "m2", "port": 9000}]')
            return 200, {"sites": [site]}
        if path == "/model/info":
            return 200, {"data": [dep]}
        if path == "/global/spend" and bearer == MASTER_KEY:
            return 200, {}
        return 404, {"error": f"unexpected stub path {path}"}

    install_litellm_stub(monkeypatch, handler)
    client, hdr = _admin_client(console)
    resp = client.get("/console/api/sites", headers=hdr)
    assert resp.status_code == 200
    row = resp.json()["sites"][0]
    assert row["known_ports"] == [8004, 9000]      # deployment 端口 ∪ 登记簿端口
    assert row["deps"][0]["port"] == 8004


def test_sites_token_accepts_dotted_model_names(console, monkeypatch):
    """注册表单允许 qwen3.8-27b 一类带点号模型名（此前 NAME_RE 误拒，MODEL_RE 放行）。"""
    seen = []

    def handler(method, path, bearer, json_body):
        if path == "/onboard/admin/tokens":
            seen.append(json_body)
            return 200, {"token": "t", "expires_in": 900, "install_command": "cmd"}
        if path == "/global/spend" and bearer == MASTER_KEY:
            return 200, {}
        return 404, {"error": f"unexpected stub path {path}"}

    install_litellm_stub(monkeypatch, handler)
    client, hdr = _admin_client(console)
    resp = client.post("/console/api/sites/token", headers=hdr,
                       json={"site": "s1", "models": [{"name": "qwen3.8-27b", "port": 8004}]})
    assert resp.status_code == 200
    assert seen[0]["models"][0]["name"] == "qwen3.8-27b"


def test_direct_site_adopts_matching_qwen_deployment(console, monkeypatch):
    """The deployed dell endpoint is adopted by normalized api_base + model identity, not duplicated."""
    dep = {"model_name": "qwen3.8-27b", "litellm_params": {
        "model": "openai/qwen3.8-27b", "api_base": "http://192.168.100.55:8005/v1"},
        "model_info": {"id": "qwen-dep"}}

    def handler(method, path, bearer, json_body):
        if path == "/model/info": return 200, {"data": [dep]}
        if path == "/v1/models": return 200, {"data": [{"id": "qwen3.8-27b"}]}
        if path == "/onboard/admin/direct": return 200, {"ok": True}
        if path == "/global/spend" and bearer == MASTER_KEY: return 200, {}
        return 404, {"error": f"unexpected stub path {path}"}

    calls = install_litellm_stub(monkeypatch, handler)
    client, hdr = _admin_client(console)
    response = client.post("/console/api/sites/direct", headers=hdr, json={
        "site": "dell-local", "address": "http://192.168.100.55:8005/v1/",
        "models": [{"name": "qwen3.8-27b", "upstream_model": "qwen3.8-27b"}]})
    assert response.status_code == 200
    assert response.json()["adopted"] == 1
    assert not [c for c in calls if c["path"] == "/model/new"]
    registration = [c for c in calls if c["path"] == "/onboard/admin/direct"][0]["json"]
    assert registration["address"] == "http://192.168.100.55:8005/v1"


def test_direct_site_rejects_public_and_unprobed_models(console, monkeypatch):
    install_litellm_stub(monkeypatch, lambda method, path, bearer, json_body:
                         (200, {}) if path == "/global/spend" and bearer == MASTER_KEY else
                         (404, {"error": "unexpected"}))
    client, hdr = _admin_client(console)
    public = client.post("/console/api/sites/direct/probe", headers=hdr,
                         json={"address": "http://8.8.8.8:8005/v1"})
    assert public.status_code == 400

    async def models(_site, _port):
        return [{"id": "served", "owned_by": ""}], ""
    monkeypatch.setattr(console, "fetch_upstream_models", models)
    response = client.post("/console/api/sites/direct", headers=hdr, json={
        "site": "local", "address": "http://127.0.0.1:8005/v1",
        "models": [{"name": "visible", "upstream_model": "not-served"}]})
    assert response.status_code == 400


DIRECT_SITE = {"name": "direct", "pubkey": None, "wg_ip": None, "transport": "direct",
               "address": "http://192.168.100.55:8005/v1", "models": '[{"name":"m1","port":8005,"upstream_model":"m1"}]',
               "groups": '[]', "status": "active", "created_at": 1, "latest_probe": None}


def _direct_group_handler(deps):
    def handler(method, path, bearer, body):
        if path == "/onboard/admin/list": return 200, {"sites": [dict(DIRECT_SITE)]}
        if path == "/model/info": return 200, {"data": deps}
        if path == "/key/list": return 200, {"keys": []}
        if path in ("/model/new", "/model/delete", "/onboard/admin/groups"): return 200, {"ok": True}
        if path == "/global/spend" and bearer == MASTER_KEY: return 200, {}
        return 404, {"error": f"unexpected {path}"}
    return handler


def _direct_dep(tags):
    return {"model_name": "m1", "litellm_params": {"model": "openai/m1", "api_base": DIRECT_SITE["address"], "tags": tags}, "model_info": {"id": "direct-1"}}


def test_direct_group_create_retags_by_address(console, monkeypatch):
    calls = install_litellm_stub(monkeypatch, _direct_group_handler([_direct_dep([])]))
    client, hdr = _admin_client(console)
    response = client.post("/console/api/groups/create", headers=hdr, json={"name": "lab", "sites": ["direct"]})
    assert response.status_code == 200
    new = [c for c in calls if c["path"] == "/model/new"][0]["json"]
    assert new["litellm_params"]["api_base"] == DIRECT_SITE["address"]
    assert new["litellm_params"]["tags"] == ["lab"]


def test_direct_group_rename_retags_by_address(console, monkeypatch):
    calls = install_litellm_stub(monkeypatch, _direct_group_handler([_direct_dep(["old"])]))
    client, hdr = _admin_client(console)
    response = client.post("/console/api/groups/rename", headers=hdr, json={"from": "old", "to": "new"})
    assert response.status_code == 200
    assert [c for c in calls if c["path"] == "/model/new"][0]["json"]["litellm_params"]["tags"] == ["new"]


def test_direct_group_delete_retags_by_address_and_groups_api_is_safe(console, monkeypatch):
    calls = install_litellm_stub(monkeypatch, _direct_group_handler([_direct_dep(["old"])]))
    client, hdr = _admin_client(console)
    listed = client.get("/console/api/groups", headers=hdr)
    response = client.post("/console/api/groups/delete", headers=hdr, json={"name": "old"})
    assert listed.status_code == 200 and listed.json()["sites"][0]["transport"] == "direct"
    assert response.status_code == 200
    assert [c for c in calls if c["path"] == "/model/new"][0]["json"]["litellm_params"]["tags"] == []


def test_direct_list_and_overview_use_probe_health(console, monkeypatch):
    bad = dict(DIRECT_SITE, name="down", address="http://192.168.100.56:8005/v1")
    deps = [_direct_dep([])]
    def handler(method, path, bearer, body):
        if path == "/onboard/admin/list": return 200, {"sites": [dict(DIRECT_SITE), bad]}
        if path == "/model/info": return 200, {"data": deps}
        if path in ("/onboard/admin/probe", "/global/spend"): return 200, {"data": []}
        if path in ("/key/list", "/spend/logs"): return 200, {"keys": [], "data": []}
        return 404, {"error": path}
    install_litellm_stub(monkeypatch, handler)
    async def probe(site, _port):
        return ([{"id": "m1"}], "") if site["name"] == "direct" else ([], "unreachable")
    monkeypatch.setattr(console, "fetch_upstream_models", probe)
    client, hdr = _admin_client(console)
    sites = client.get("/console/api/sites", headers=hdr).json()["sites"]
    overview = client.get("/console/api/overview", headers=hdr).json()["sites"]
    assert {s["name"]: s["online"] for s in sites} == {"direct": True, "down": False}
    assert next(s for s in sites if s["name"] == "direct")["latest_probe"] is not None
    assert next(s for s in sites if s["name"] == "down")["status"] == "offline"
    assert overview["online"] == 1


def test_direct_rejects_duplicate_selection_and_wrong_port(console, monkeypatch):
    install_litellm_stub(monkeypatch, _direct_group_handler([_direct_dep([])]))
    async def probe(_site, _port): return [{"id": "m1"}], ""
    monkeypatch.setattr(console, "fetch_upstream_models", probe)
    client, hdr = _admin_client(console)
    duplicate = client.post("/console/api/sites/direct", headers=hdr, json={"site": "new", "address": DIRECT_SITE["address"],
        "models": [{"name": "m1", "upstream_model": "m1"}, {"name": "m1", "upstream_model": "m1"}]})
    wrong_port = client.post("/console/api/sites/models", headers=hdr,
        json={"site": "direct", "name": "m2", "port": 9000, "upstream_model": "m2"})
    assert duplicate.status_code == 400
    assert wrong_port.status_code == 400


def test_direct_rejects_an_address_owned_by_another_site(console, monkeypatch):
    install_litellm_stub(monkeypatch, _direct_group_handler([]))
    client, hdr = _admin_client(console)
    response = client.post("/console/api/sites/direct", headers=hdr, json={
        "site": "duplicate", "address": DIRECT_SITE["address"],
        "models": [{"name": "m1", "upstream_model": "m1"}]})
    assert response.status_code == 409


# ---------------------------------------------------------------- issue #106 观测原型落地

def test_finish_metrics_maps_aliases_and_derives_ratios(console_admin):
    vals = {
        "llamacpp:predicted_tokens_seconds": 45.2,
        "llamacpp:prompt_tokens_seconds": 210.0,
        "llamacpp:requests_processing": 3,
        "llamacpp:requests_deferred": 1,
        "llamacpp:spec_decode_num_accepted_tokens_total": 62,
        "llamacpp:spec_decode_num_draft_tokens_total": 100,
        "llamacpp:prompt_tokens_cached_total": 6400,
        "llamacpp:prompt_tokens_total": 10000,
        "DCGM_FI_DEV_GPU_UTIL": 82.0,
        "DCGM_FI_DEV_GPU_TEMP": 64.0,
        "DCGM_FI_DEV_POWER_USAGE": 285.0,
    }
    out = console_admin._finish_metrics(vals)
    assert out["output_tok_s"] == 45.2
    assert out["input_tok_s"] == 210.0
    assert out["requests_running"] == 3
    assert out["requests_waiting"] == 1
    assert out["spec_accept_pct"] == pytest.approx(62.0)
    assert out["cache_hit_pct"] == pytest.approx(39.0)
    assert out["gpu_util_pct"] == 82.0
    assert out["gpu_temp_c"] == 64.0
    assert out["power_w"] == 285.0
    assert out["runtime"] == "llamacpp"
    assert "kv_cache_pct" not in out          # llama.cpp 无 KV 占用量表 → 缺失不伪造


def test_finish_metrics_requires_both_sides_of_ratio(console_admin):
    out = console_admin._finish_metrics({"llamacpp:spec_decode_num_accepted_tokens_total": 62})
    assert "spec_accept_pct" not in out


def test_finish_metrics_accepts_legacy_llamacpp_cache_counter_name(console_admin):
    out = console_admin._finish_metrics({
        "llamacpp:prompt_tokens_cached": 250,
        "llamacpp:prompt_tokens_total": 1000,
    })
    assert out["cache_hit_pct"] == pytest.approx(20.0)


def test_site_metrics_aggregates_distinct_upstream_endpoints(console_admin, monkeypatch):
    class _Resp:
        def __init__(self, text):
            self.status_code = 200
            self.text = text

    host = "test-node"
    metrics = {
        f"http://{host}:8004/metrics": """\
llamacpp:requests_processing 1
llamacpp:requests_deferred 0
llamacpp:predicted_tokens_seconds 10
llamacpp:prompt_tokens_seconds 20
llamacpp:prompt_tokens_cached_total 10
llamacpp:prompt_tokens_total 10
""",
        f"http://{host}:8890/metrics": """\
vllm:num_requests_running{model_name="m1"} 2
vllm:num_requests_waiting{model_name="m1"} 3
generation_tokens_per_second 30
prompt_tokens_per_second 40
""",
    }
    calls = []

    class _Client:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url, **kwargs):
            calls.append(url)
            return _Resp(metrics[url])

    monkeypatch.setattr(console_admin, "VM_URL", "")
    monkeypatch.setattr(console_admin.httpx, "AsyncClient", _Client)
    site = {"name": "gb10", "transport": "wireguard", "wg_ip": host}
    deps = [
        {"litellm_params": {"api_base": f"http://{host}:8004/v1"}},
        # Same endpoint under another model name must only be scraped once.
        {"litellm_params": {"api_base": f"http://{host}:8004/v1"}},
        {"litellm_params": {"api_base": f"http://{host}:8890/v1"}},
    ]
    out = asyncio.run(console_admin.site_metrics(site, deps))
    assert out["requests_running"] == 3
    assert out["requests_waiting"] == 3
    assert out["output_tok_s"] == 40
    assert out["input_tok_s"] == 60
    assert out["cache_hit_pct"] == pytest.approx(50.0)
    assert calls == [f"http://{host}:8004/metrics", f"http://{host}:8890/metrics"]


def test_site_metrics_keeps_vm_snapshot_consistent_with_trends(console_admin, monkeypatch):
    class _Resp:
        status_code = 200
        text = """\
llamacpp:requests_processing 1
llamacpp:requests_deferred 0
llamacpp:predicted_tokens_seconds 10
llamacpp:prompt_tokens_seconds 20
"""

    class _Client:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url, **kwargs):
            return _Resp()

    async def fake_vm(_site):
        return {"output_tok_s": 42.0, "input_tok_s": 43.0,
                "requests_running": 2.0, "requests_waiting": 3.0,
                "gpu_util_pct": 88.0, "runtime": "llamacpp"}

    monkeypatch.setattr(console_admin, "VM_URL", "http://vm-stub.invalid")
    monkeypatch.setattr(console_admin.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(console_admin, "vm_site_metrics", fake_vm)
    site = {"name": "workstation", "transport": "wireguard", "wg_ip": "test-node"}
    deps = [{"litellm_params": {"api_base": "http://test-node:18001/v1"}}]

    out = asyncio.run(console_admin.site_metrics(site, deps))

    assert out["output_tok_s"] == 42.0
    assert out["input_tok_s"] == 43.0
    assert out["requests_running"] == 2.0
    assert out["requests_waiting"] == 3.0
    assert out["gpu_util_pct"] == 88.0


def test_workstation_display_name_is_x570(console_admin):
    assert console_admin.site_display_name("workstation") == "x570"
    assert console_admin.site_display_name("m2s2NasUbuntuVM-shili-dev") == "m2s2NasUbuntuVM-shili-dev"


def test_vm_site_matcher_accepts_llm_suffix_and_bare_name(console_admin):
    m = console_admin.vm_site_matcher("gb10")
    assert 'site=~"^gb10(-llm)?$"' in m
    assert "DCGM_FI_DEV_[A-Z_0-9]+" in m


def _admin_login(mod):
    """console_admin 实例（配置了管理员账号）的登录客户端 + 请求头。"""
    client = TestClient(mod.app)
    ok = client.post("/console/api/admin-login",
                     json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=XRW)
    assert ok.status_code == 200
    return client, {"Cookie": _cookie_of(ok), **XRW}


def test_metrics_range_rejects_unknown_metric_and_hours(console_admin, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_login(console_admin)
    bad_metric = client.get("/console/api/metrics/range?metric=free_form&site=gb10&hours=1", headers=hdr)
    bad_hours = client.get("/console/api/metrics/range?metric=output_tok_s&site=gb10&hours=3", headers=hdr)
    bad_site = client.get("/console/api/metrics/range?metric=output_tok_s&site=&hours=1", headers=hdr)
    assert bad_metric.status_code == 400
    assert bad_hours.status_code == 400
    assert bad_site.status_code == 400


def test_metrics_range_returns_points_from_vm(console_admin, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    seen = []

    class _Resp:
        status_code = 200
        def json(self):
            return {"status": "success", "data": {"result": [
                {"metric": {"__name__": "llamacpp:predicted_tokens_seconds"}, "values": [[1, "41.5"], [2, "43.0"]]},
                {"metric": {"__name__": "llamacpp:predicted_tokens_seconds", "instance": "gb10-worker"},
                 "values": [[1, "40.0"], [2, "44.0"]]},
            ]}}

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, params=None):
            seen.append((url, params))
            return _Resp()

    monkeypatch.setattr(console_admin, "VM_URL", "http://vm-stub.invalid")
    monkeypatch.setattr(console_admin.httpx, "AsyncClient", _Client)
    client, hdr = _admin_login(console_admin)
    resp = client.get("/console/api/metrics/range?metric=output_tok_s&site=gb10&hours=1", headers=hdr)
    assert resp.status_code == 200
    body = resp.json()
    assert body["points"] == [[1, 40.75], [2, 43.5]]   # 双实例均值
    assert len(seen) == 1
    assert seen[0][1]["step"] == 10
    query = seen[0][1]["query"]
    # The adapter interval gauge is the primary source. Counter irate fragments
    # are queried only when that source has no samples.
    assert query == "avg(llamacpp:predicted_tokens_seconds{__name__=~\"(llamacpp:[a-z_0-9]+|vllm:[a-z_0-9]+|tensorfold(_health)?:[a-z_0-9]+|DCGM_FI_DEV_[A-Z_0-9]+)\",site=~\"^gb10(-llm)?$\"})"


def test_usage_api_returns_node_endpoint_group_dimensions(console_admin, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    token = hashlib.sha256(USER_KEY.encode()).hexdigest()

    async def fake_aggregate(start, end, step=3600, filters=None):
        totals = {"requests": 2, "prompt_tokens": 100, "completion_tokens": 50,
                  "cached_tokens": 10, "failures": 0, "avg_ms": 1200, "avg_tft": 300}
        buckets = []
        rows = [{"api_key": token, "model": "qwen3.8-27b", "api_base": "http://10.77.0.11:8890/v1",
                 "call_type": "acompletion", "requests": 2, "failures": 0,
                 "prompt_tokens": 100, "completion_tokens": 50, "cached_tokens": 10, "avg_ms": 1200}]
        errors = []
        return totals, buckets, rows, errors

    async def fake_sites():
        return [{"name": "gb10", "transport": "wireguard", "wg_ip": "10.77.0.11", "status": "active",
                 "address": None, "pubkey": "pk", "models": [], "groups": []}]

    async def fake_deps():
        return [{"model_name": "qwen3.8-27b", "model_info": {"id": "m1"},
                 "litellm_params": {"api_base": "http://10.77.0.11:8890/v1"}}]

    monkeypatch.setattr(console_admin, "usage_aggregate", fake_aggregate)
    monkeypatch.setattr(console_admin, "onboard_sites", fake_sites)
    monkeypatch.setattr(console_admin, "litellm_deployments", fake_deps)
    client, hdr = _admin_login(console_admin)
    resp = client.get("/console/api/usage?days=1", headers=hdr)
    assert resp.status_code == 200
    body = resp.json()
    row = body["rows"][0]
    assert row["node"] == "gb10"
    assert row["endpoint"] == "/v1/chat/completions"
    assert row["group"] == "default"
    assert row["alias"] == "unit-user"
    assert len(body["hourly"]) == 24          # days=1 → 今天 24 个小时桶铺满


def test_usage_trend_buckets_align_on_step_grid(console_admin, monkeypatch):
    """回归（nasubuntu 趋势图全零）：滚动 24h 窗口起点不在整点（14:51）时，
    补桶键必须落在与 usage_db._epoch_floor 相同的整点网格上，否则 SQL 桶
    （:00）永远查不中、趋势全部渲染成 0。"""
    install_litellm_stub(monkeypatch, _handler)

    fixed_start = datetime(2026, 9, 18, 14, 51, 28)   # naive UTC，:51 分
    fixed_end = datetime(2026, 9, 19, 14, 51, 28)

    def fake_window(days, now=None, today=False):
        return fixed_start, fixed_end

    async def fake_aggregate(start, end, step=3600, filters=None):
        totals = {"requests": 34, "prompt_tokens": 10333036, "completion_tokens": 1000,
                  "cached_tokens": 0, "failures": 0, "avg_ms": 0, "avg_tft": 300}
        buckets = [{"b": "2026-09-18T14:00:00+00:00", "reqs": 34, "in": 10333036,
                    "out": 1000, "cache": 0, "avg_tft": 300}]
        return totals, buckets, [], []

    monkeypatch.setattr(console_admin, "usage_window", fake_window)
    monkeypatch.setattr(console_admin, "usage_aggregate", fake_aggregate)
    client, hdr = _admin_login(console_admin)
    resp = client.get("/console/api/usage?days=0.9999", headers=hdr)
    assert resp.status_code == 200
    hourly = resp.json()["hourly"]
    assert hourly[0]["label"] == "22:00"       # 起点向下取整到 UTC 14:00 → 上海 22:00
    hit = [x for x in hourly if x["in"]]
    assert len(hit) == 1
    assert hit[0]["label"] == "22:00" and hit[0]["reqs"] == 34 and hit[0]["in"] == 10333036


def test_cloud_account_lifecycle_encrypted_and_isolated(console, monkeypatch):
    monkeypatch.setattr(console, 'CLOUD_FORWARD_TOKEN', 'internal-fake-token')
    deployments = []
    sequence = [0]

    async def fake_ll(method, path, **kwargs):
        payload = kwargs.get('json') or {}
        if path == '/model/new':
            sequence[0] += 1
            row = {**payload, 'model_info': {'id': str(sequence[0])}}
            deployments.append(row)
            return 200, row
        if path == '/model/delete':
            deployments[:] = [d for d in deployments if d['model_info']['id'] != payload['id']]
            return 200, {}
        if path == '/model/info':
            return 200, {'data': list(deployments)}
        return 200, {}

    monkeypatch.setattr(console, 'll_json', fake_ll)
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_client(console)
    payload = {'name': 'cloud-one', 'provider': 'openai', 'key': 'fake-official-secret',
               'models': [{'name': 'gpt-test', 'upstream_model': 'gpt-test'}], 'groups': ['lab'],
               'proxy_type': 'http', 'proxy_host': 'proxy.local', 'proxy_port': 8080,
               'proxy_username': 'fake-user', 'proxy_password': 'fake-proxy-password'}
    response = client.post('/console/api/cloud', headers=hdr, json=payload)
    assert response.status_code == 200, response.text
    ident = response.json()['account']['id']
    first_token = deployments[0]['litellm_params']['api_key']
    assert first_token == console.cloud_forward_token(ident) and first_token != 'internal-fake-token'
    assert deployments[0]['litellm_params']['tags'] == ['lab']
    assert 'fake-official-secret' not in response.text and 'fake-proxy-password' not in response.text
    data = (console.STATE_DIR / 'cloud-accounts.db').read_bytes()
    assert b'fake-official-secret' not in data and b'fake-proxy-password' not in data
    listed = client.get('/console/api/cloud', headers=hdr)
    assert 'fake-official-secret' not in listed.text and 'fake-proxy-password' not in listed.text
    assert client.get(f'/internal/cloud/{ident}/v1/models').status_code == 401
    rotated = client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'key': 'fake-new-key'})
    assert rotated.status_code == 200
    assert len(deployments) == 1
    assert console._cloud_store.get(ident)['proxy_password'] == 'fake-proxy-password'
    seen = []
    async def fake_probe(account, method, path, query, headers, body):
        seen.append((account.provider, account.key, account.proxy_url, method, path))
        return console.JSONResponse({'data': []})
    monkeypatch.setattr(console, 'cloud_forward', fake_probe)
    probe = client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'action': 'probe'})
    assert probe.json()['ok'] and seen == [('openai', 'fake-new-key', 'http://fake-user:fake-proxy-password@proxy.local:8080', 'GET', '/v1/models')]
    second = client.post('/console/api/cloud', headers=hdr, json={
        'name': 'cloud-two', 'provider': 'anthropic', 'key': 'fake-anthropic-key',
        'models': [{'name': 'claude-test', 'upstream_model': 'claude-test'}], 'groups': ['lab']})
    assert second.status_code == 200
    second_id = second.json()['account']['id']
    assert deployments[-1]['litellm_params']['model'] == 'anthropic/claude-test'
    assert 'fake-anthropic-key' not in str(deployments)
    second_token = deployments[-1]['litellm_params']['api_key']
    assert second_token == console.cloud_forward_token(second_id) and second_token != first_token
    assert client.get(f'/internal/cloud/{second_id}/v1/models', headers={'x-api-key': first_token}).status_code == 401
    assert client.get(f'/internal/cloud/{ident}/v1/models', headers={'Authorization': 'Bearer ' + second_token}).status_code == 401
    assert client.get(f'/internal/cloud/{ident}/v1/models', headers={'Authorization': 'Bearer internal-fake-token'}).status_code == 401
    assert client.get(f'/internal/cloud/{ident}/v1/models', headers={'Authorization': 'Bearer ' + first_token}).status_code == 200
    forwarded = client.get(f'/internal/cloud/{second_id}/v1/models', headers={'x-api-key': second_token})
    assert forwarded.status_code == 200 and seen[-1][:2] == ('anthropic', 'fake-anthropic-key')
    assert 'internal-fake-token' not in str(deployments) and first_token not in client.get('/console/api/cloud', headers=hdr).text
    changed_groups = client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'groups': ['team']})
    assert changed_groups.status_code == 200
    assert next(d for d in deployments if d['model_name'] == 'gpt-test')['litellm_params']['tags'] == ['team']
    assert next(d for d in deployments if d['model_name'] == 'gpt-test')['litellm_params']['api_key'] == first_token
    alias_response = client.post('/console/api/models/alias', headers=hdr, json={'alias': 'alias-test', 'target': 'gpt-test'})
    assert alias_response.status_code == 200
    assert next(d for d in deployments if d['model_name'] == 'alias-test')['litellm_params']['api_key'] == first_token
    assert client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'provider': 'anthropic'}).status_code == 400
    moved = client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'proxy_host': 'other.local'})
    assert moved.status_code == 200
    assert console._cloud_store.get(ident)['proxy_password'] == ''
    disabled = client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'enabled': False})
    assert disabled.status_code == 200 and len(deployments) == 1
    assert client.get(f'/internal/cloud/{ident}/v1/models', headers={'Authorization': 'Bearer ' + first_token}).status_code == 404
    enabled = client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'enabled': True})
    assert enabled.status_code == 200 and len(deployments) == 3
    assert any(d['model_name'] == 'alias-test' for d in deployments)
    deleted = client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'action': 'delete'})
    assert deleted.status_code == 200 and len(deployments) == 1 and console._cloud_store.get(ident) is None
    assert client.post('/console/api/cloud', headers=hdr, json={'id': second_id, 'action': 'delete'}).status_code == 200
    assert not deployments


def test_cloud_named_proxies_are_shared_dynamic_and_fail_closed(console, monkeypatch):
    monkeypatch.setattr(console, 'CLOUD_FORWARD_TOKEN', 'fake-forward-root')
    deployments = []
    async def fake_ll(method, path, **kwargs):
        body = kwargs.get('json') or {}
        if path == '/model/new':
            row = {**body, 'model_info': {'id': str(len(deployments) + 1)}}
            deployments.append(row)
            return 200, row
        if path == '/model/info':
            return 200, {'data': list(deployments)}
        if path == '/model/delete':
            deployments[:] = [d for d in deployments if d['model_info']['id'] != body['id']]
        return 200, {}
    monkeypatch.setattr(console, 'll_json', fake_ll)
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_client(console)
    proxy = client.post('/console/api/cloud/proxies', headers=hdr, json={
        'name': 'shared-proxy', 'proxy_type': 'http', 'proxy_host': 'proxy.local',
        'proxy_port': 8080, 'proxy_username': 'fake-user', 'proxy_password': 'fake-password'})
    assert proxy.status_code == 200
    proxy_id = proxy.json()['proxy']['id']
    assert 'fake-user' not in proxy.text and 'fake-password' not in proxy.text
    assert b'fake-password' not in (console.STATE_DIR / 'cloud-proxies.db').read_bytes()
    assert 'fake-user' not in client.get('/console/api/cloud/proxies', headers=hdr).text
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'id': proxy_id, 'name': 'renamed'}).status_code == 200
    assert console._cloud_proxy_store.get(proxy_id)['proxy_password'] == 'fake-password'
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'id': proxy_id, 'clear_auth': True}).status_code == 200
    assert console._cloud_proxy_store.get(proxy_id)['proxy_password'] == ''
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'id': proxy_id, 'proxy_username': 'fake-user', 'proxy_password': 'fake-password'}).status_code == 200
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'name': 'renamed', 'proxy_type': 'http', 'proxy_host': 'p', 'proxy_port': 1}).status_code == 409
    ids = []
    for provider in ('openai', 'anthropic'):
        res = client.post('/console/api/cloud', headers=hdr, json={'name': provider, 'provider': provider,
            'key': 'fake-key-' + provider, 'models': [{'name': provider + '-model', 'upstream_model': 'model'}],
            'proxy_id': proxy_id})
        assert res.status_code == 200, res.text
        ids.append(res.json()['account']['id'])
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'id': proxy_id, 'action': 'delete'}).status_code == 409
    seen = []
    async def fake_forward(account, method, path, query, headers, body):
        seen.append((account.provider, account.proxy_url))
        return console.JSONResponse({'ok': True})
    monkeypatch.setattr(console, 'cloud_forward', fake_forward)
    for ident in ids:
        result = client.get(f'/internal/cloud/{ident}/v1/models', headers={'Authorization': 'Bearer ' + console.cloud_forward_token(ident)})
        assert result.status_code == 200
    assert seen == [('openai', 'http://fake-user:fake-password@proxy.local:8080'), ('anthropic', 'http://fake-user:fake-password@proxy.local:8080')]
    update = client.post('/console/api/cloud/proxies', headers=hdr, json={'id': proxy_id, 'proxy_type': 'socks5', 'proxy_host': 'new.local', 'proxy_port': 1080})
    assert update.status_code == 200
    for ident in ids:
        result = client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'action': 'probe'})
        assert result.status_code == 200 and result.json()['ok']
    assert seen[-2:] == [('openai', 'socks5://new.local:1080'), ('anthropic', 'socks5://new.local:1080')]
    assert console._cloud_proxy_store.get(proxy_id)['proxy_password'] == ''
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'id': proxy_id, 'enabled': False}).status_code == 200
    before = len(seen)
    assert client.post('/console/api/cloud', headers=hdr, json={'id': ids[0], 'action': 'probe'}).status_code == 503
    assert client.get(f'/internal/cloud/{ids[1]}/v1/models', headers={'x-api-key': console.cloud_forward_token(ids[1])}).status_code == 503
    assert len(seen) == before
    invalid = client.post('/console/api/cloud', headers=hdr, json={'name': 'invalid', 'provider': 'openai', 'key': 'fake', 'models': [{'name': 'm', 'upstream_model': 'm'}], 'proxy_id': proxy_id})
    assert invalid.status_code == 400
    assert client.post('/console/api/cloud', headers=hdr, json={'id': ids[0], 'proxy_id': ''}).status_code == 200
    assert console.cloud_account_proxy_url(console._cloud_store.get(ids[0])) is None
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'id': proxy_id, 'action': 'delete'}).status_code == 409
    assert client.post('/console/api/cloud', headers=hdr, json={'id': ids[0], 'proxy_id': None}).status_code == 400
    console._cloud_proxy_store.delete(proxy_id)
    assert client.get(f'/internal/cloud/{ids[1]}/v1/models', headers={'Authorization': 'Bearer ' + console.cloud_forward_token(ids[1])}).status_code == 503
    assert len(seen) == before
    assert client.post('/console/api/cloud', headers=hdr, json={'id': ids[1], 'proxy_id': ''}).status_code == 200
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'name': 'disposable', 'proxy_type': 'http', 'proxy_host': 'fake', 'proxy_port': 123}).status_code == 200
    disposable = next(p['id'] for p in client.get('/console/api/cloud/proxies', headers=hdr).json()['proxies'] if p['name'] == 'disposable')
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'id': disposable, 'action': 'delete'}).status_code == 200


def test_cloud_proxy_probe_uses_fixed_tls_targets_without_api_keys(console, monkeypatch):
    seen = []
    class FakeClient:
        def __init__(self, **kwargs):
            seen.append(kwargs)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url, headers):
            seen.append((url, headers))
            return SimpleNamespace(status_code=401 if 'openai' in url else 403)
    monkeypatch.setattr(console.httpx, 'AsyncClient', FakeClient)
    result = asyncio.run(console.cloud_probe_proxy({'proxy_type': 'http', 'proxy_host': 'fake.local', 'proxy_port': 8080,
                                                    'proxy_username': 'fake-user', 'proxy_password': 'fake-password'}))
    assert result == [{'provider': 'openai', 'reachable': True, 'status': 401, 'auth_required': True}, {'provider': 'anthropic', 'reachable': True, 'status': 403, 'auth_required': False}]
    assert all(row['proxy'] == 'http://fake-user:fake-password@fake.local:8080' and row['trust_env'] is False and row['follow_redirects'] is False for row in seen if isinstance(row, dict))
    requests = [row for row in seen if isinstance(row, tuple)]
    assert requests == [('https://api.openai.com/v1/models', {}), ('https://api.anthropic.com/v1/models', {'anthropic-version': '2023-06-01'})]
    async def fail_request(self, url, headers):
        raise console.httpx.ConnectError('fake proxy credentials must not escape')
    monkeypatch.setattr(FakeClient, 'get', fail_request)
    failed = asyncio.run(console.cloud_probe_proxy({'proxy_type': 'http', 'proxy_host': 'fake.local', 'proxy_port': 8080,
                                                    'proxy_username': 'fake-user', 'proxy_password': 'fake-password'}))
    assert all(not r['reachable'] and r['status'] is None and not r['auth_required'] for r in failed)


def test_cloud_proxy_preview_is_unsaved_and_uses_effective_credentials(console, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_client(console)
    seen = []
    async def fake_probe(proxy):
        seen.append(proxy)
        return [{'provider': 'openai', 'reachable': True, 'status': 401, 'auth_required': True},
                {'provider': 'anthropic', 'reachable': False, 'status': None, 'auth_required': False}]
    monkeypatch.setattr(console, 'cloud_probe_proxy', fake_probe)
    fields = {'action': 'probe_preview', 'name': '香港代理', 'proxy_type': 'socks5',
              'proxy_host': 'example.test', 'proxy_port': 1080,
              'proxy_username': 'user@name', 'proxy_password': 'pass:/@'}
    result = client.post('/console/api/cloud/proxies', headers=hdr, json=fields)
    assert result.status_code == 200 and len(result.json()['results']) == 2
    assert 'pass:/@' not in result.text and 'user@name' not in result.text
    assert console.cloud_proxy_url(seen[0]['proxy_type'], seen[0]['proxy_host'], seen[0]['proxy_port'],
                                   seen[0]['proxy_username'], seen[0]['proxy_password']) == 'socks5://user%40name:pass%3A%2F%40@example.test:1080'
    assert console._cloud_proxy_store.all() == []
    saved = client.post('/console/api/cloud/proxies', headers=hdr, json={**fields, 'action': 'save'})
    assert saved.status_code == 200 and saved.json()['proxy']['name'] == '香港代理'
    ident = saved.json()['proxy']['id']
    before = console._cloud_proxy_store.get(ident)
    preview = client.post('/console/api/cloud/proxies', headers=hdr, json={'action': 'probe_preview', 'id': ident})
    assert preview.status_code == 200 and seen[-1]['proxy_password'] == 'pass:/@'
    assert console._cloud_proxy_store.get(ident) == before
    preview = client.post('/console/api/cloud/proxies', headers=hdr, json={'action': 'probe_preview', 'id': ident,
        'replace_auth': True, 'proxy_username': '', 'proxy_password': ''})
    assert preview.status_code == 200 and seen[-1]['proxy_password'] == '' and seen[-1]['proxy_username'] == ''
    assert console._cloud_proxy_store.get(ident) == before
    no_csrf = {k: v for k, v in hdr.items() if k.lower() != 'x-requested-with'}
    assert client.post('/console/api/cloud/proxies', headers=no_csrf, json=fields).status_code == 403


def test_cloud_proxy_validation_returns_chinese_field_errors(console, monkeypatch):
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_client(console)
    base = {'name': '香港代理', 'proxy_type': 'http', 'proxy_host': 'proxy.example', 'proxy_port': 8080}
    cases = [({'proxy_host': 'proxy.example:'}, 'proxy_host', '冒号'),
             ({'proxy_port': 0}, 'proxy_port', '端口'),
             ({'name': ''}, 'name', '名称'),
             ({'proxy_password': 'fake-secret'}, 'proxy_password', '用户名')]
    for override, field, word in cases:
        response = client.post('/console/api/cloud/proxies', headers=hdr, json={**base, **override})
        assert response.status_code == 400 and response.json()['field'] == field
        assert word in response.json()['error'] and 'fake-secret' not in response.text
    first = client.post('/console/api/cloud/proxies', headers=hdr, json=base)
    assert first.status_code == 200
    duplicate = client.post('/console/api/cloud/proxies', headers=hdr, json=base)
    assert duplicate.status_code == 409 and duplicate.json()['field'] == 'name'
    assert '名称' in duplicate.json()['error']


@pytest.mark.parametrize('provider,cursor_param', [('openai', 'after'), ('anthropic', 'after_id')])
def test_cloud_models_preview_paginates_without_persisting(console, monkeypatch, provider, cursor_param):
    monkeypatch.setattr(console, 'CLOUD_FORWARD_TOKEN', 'fake-internal-root')
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_client(console)
    saved = client.post('/console/api/cloud/proxies', headers=hdr, json={
        'name': 'selected', 'proxy_type': 'http', 'proxy_host': 'proxy.example', 'proxy_port': 8080,
        'proxy_username': 'fake-proxy-user', 'proxy_password': 'fake-proxy-password'})
    proxy_id = saved.json()['proxy']['id']
    requests = []
    long_id = 'ft:gpt-' + 'x' * 90 + ':org:custom:identifier'
    first = ['model-' + str(i) for i in range(140)] + [long_id]
    class FakeClient:
        def __init__(self, **kwargs):
            requests.append(('client', kwargs))
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url, headers, params):
            requests.append((url, dict(headers), dict(params)))
            if cursor_param not in params:
                return SimpleNamespace(status_code=200, json=lambda: {'data': [{'id': x} for x in first], 'has_more': True, 'last_id': long_id})
            return SimpleNamespace(status_code=200, json=lambda: {'data': [{'id': long_id}, {'id': 'last-model'}], 'has_more': False})
    monkeypatch.setattr(console.httpx, 'AsyncClient', FakeClient)
    before = console._cloud_store.all()
    response = client.post('/console/api/cloud', headers=hdr, json={'action': 'models_preview', 'provider': provider,
        'key': 'fake-official-secret', 'proxy_id': proxy_id})
    assert response.status_code == 200, response.text
    assert response.json()['models'] == first + ['last-model']
    assert console._cloud_store.all() == before == []
    assert 'fake-official-secret' not in response.text and 'fake-proxy-password' not in response.text
    assert response.headers['cache-control'] == 'no-store'
    assert requests[0][1]['proxy'] == 'http://fake-proxy-user:fake-proxy-password@proxy.example:8080'
    assert requests[0][1]['trust_env'] is False and requests[0][1]['follow_redirects'] is False
    assert requests[1][0] == f'https://api.{provider}.com/v1/models'
    assert requests[2][2][cursor_param] == long_id
    if provider == 'openai':
        assert requests[1][1] == {'Authorization': 'Bearer fake-official-secret'}
    else:
        assert requests[1][1] == {'x-api-key': 'fake-official-secret', 'anthropic-version': '2023-06-01'}
    assert client.post('/console/api/cloud/proxies', headers=hdr, json={'id': proxy_id, 'enabled': False}).status_code == 200
    count = len(requests)
    refused = client.post('/console/api/cloud', headers=hdr, json={'action': 'models_preview', 'provider': provider,
        'key': 'fake-official-secret', 'proxy_id': proxy_id})
    assert refused.status_code == 400 and len(requests) == count


def test_cloud_models_preview_uses_existing_key_and_legacy_exit(console, monkeypatch):
    monkeypatch.setattr(console, 'CLOUD_FORWARD_TOKEN', 'fake-internal-root')
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_client(console)
    account = console.cloud_account_input({'name': 'old', 'provider': 'openai', 'key': 'fake-old-key',
        'models': [{'name': 'alias', 'upstream_model': 'model-1'}], 'proxy_type': 'http',
        'proxy_host': 'legacy.example', 'proxy_port': 8080, 'proxy_username': 'user', 'proxy_password': 'pass'})
    console._cloud_store.put(account)
    seen = []
    async def fake_fetch(candidate):
        seen.append((candidate['key'], console.cloud_account_proxy_url(candidate)))
        return ['model-1', 'model-2']
    monkeypatch.setattr(console, 'cloud_fetch_models', fake_fetch)
    response = client.post('/console/api/cloud', headers=hdr, json={'action': 'models_preview', 'id': account['id'], 'key': ''})
    assert response.status_code == 200 and response.json()['models'] == ['model-1', 'model-2']
    assert seen == [('fake-old-key', 'http://user:pass@legacy.example:8080')]
    assert console._cloud_store.get(account['id']) == account


@pytest.mark.parametrize('failure', ['auth', 'network', 'loop', 'redirect'])
def test_cloud_models_preview_fails_without_leaking_or_persisting(console, monkeypatch, failure):
    monkeypatch.setattr(console, 'CLOUD_FORWARD_TOKEN', 'fake-internal-root')
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_client(console)
    class FakeClient:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def get(self, url, headers, params):
            if failure == 'network': raise console.httpx.ConnectError('fake-official-secret')
            if failure == 'auth': return SimpleNamespace(status_code=401)
            if failure == 'redirect': return SimpleNamespace(status_code=302)
            return SimpleNamespace(status_code=200, json=lambda: {'data': [{'id': 'model-1'}], 'has_more': True, 'last_id': 'model-1'})
    monkeypatch.setattr(console.httpx, 'AsyncClient', FakeClient)
    response = client.post('/console/api/cloud', headers=hdr, json={'action': 'models_preview', 'provider': 'anthropic',
        'key': 'fake-official-secret', 'proxy_id': ''})
    assert response.status_code == (400 if failure == 'auth' else 502)
    assert 'fake-official-secret' not in response.text and console._cloud_store.all() == []


def test_cloud_models_batch_save_retains_existing_alias(console, monkeypatch):
    monkeypatch.setattr(console, 'CLOUD_FORWARD_TOKEN', 'fake-internal-root')
    install_litellm_stub(monkeypatch, _handler)
    client, hdr = _admin_client(console)
    deployments, sequence = [], [0]
    async def fake_ll(method, path, **kwargs):
        payload = kwargs.get('json') or {}
        if path == '/model/new':
            sequence[0] += 1
            row = {**payload, 'model_info': {'id': str(sequence[0])}}
            deployments.append(row)
            return 200, row
        if path == '/model/delete':
            deployments[:] = [d for d in deployments if d['model_info']['id'] != payload['id']]
            return 200, {}
        if path == '/model/info': return 200, {'data': list(deployments)}
        return 200, {}
    monkeypatch.setattr(console, 'll_json', fake_ll)
    long_id = 'ft:gpt-' + 'x' * 90 + ':org:custom:identifier'
    models = [{'name': 'model-' + str(i), 'upstream_model': 'model-' + str(i)} for i in range(150)]
    models += [{'name': long_id, 'upstream_model': long_id}]
    result = client.post('/console/api/cloud', headers=hdr, json={'name': 'batch', 'provider': 'openai',
        'key': 'fake-official-secret', 'proxy_id': '', 'models': models})
    assert result.status_code == 200 and len(deployments) == 151
    ident = result.json()['account']['id']
    alias = client.post('/console/api/models/alias', headers=hdr, json={'alias': 'saved-alias', 'target': 'model-0'})
    assert alias.status_code == 200
    result = client.post('/console/api/cloud', headers=hdr, json={'id': ident, 'models': models + [{'name': 'extra', 'upstream_model': 'extra'}]})
    assert result.status_code == 200 and len(deployments) == 153
    assert any(d['model_name'] == 'saved-alias' and d['litellm_params']['model'] == 'openai/model-0' for d in deployments)
    assert any(d['model_name'] == long_id for d in deployments)


def test_billing_gateway_internal_cloud_reservation_and_settlement(console, monkeypatch):
    ident = 'a' * 32
    account = {'id': ident, 'provider': 'openai', 'enabled': True, 'key': 'official-key',
               'proxy_type': 'direct', 'proxy_host': '', 'proxy_port': 0, 'proxy_username': '', 'proxy_password': ''}
    monkeypatch.setattr(console, '_cloud_store', SimpleNamespace(get=lambda key: account if key == ident else None))
    monkeypatch.setattr(console, 'CLOUD_FORWARD_TOKEN', 'internal-token')
    reservations, forwarded = [], []
    class Billing:
        def reserve(self, actual_account, path, body):
            record = [actual_account['id'], path, body, None]
            reservations.append(record)
            class Ticket:
                def finish(self, status, usage, reason): record[3] = (status, usage, reason)
            return Ticket()
    monkeypatch.setattr(console, 'billing', Billing(), raising=False)
    async def fake_forward(forward_account, method, path, query, headers, body):
        forwarded.append((method, path, body))
        async def stream():
            yield b'{"usage":{"prompt_tokens":12,"completion_tokens":3,"prompt_tokens_details":{"cached_tokens":4}}}'
        return console.StreamingResponse(stream(), media_type='application/json')
    monkeypatch.setattr(console, 'cloud_forward', fake_forward)
    client = TestClient(console.app)
    headers = {'Authorization': 'Bearer ' + console.cloud_forward_token(ident)}
    result = client.post(f'/internal/cloud/{ident}/v1/chat/completions', headers=headers, content=b'{"model":"actual-model"}')
    assert result.status_code == 200 and result.json()['usage']['completion_tokens'] == 3
    assert reservations == [[ident, '/v1/chat/completions', b'{"model":"actual-model"}', ('settled', {'prompt_tokens': 12, 'completion_tokens': 3, 'prompt_tokens_details': {'cached_tokens': 4}}, 'complete')]]
    assert client.get(f'/internal/cloud/{ident}/v1/models', headers=headers).status_code == 200
    assert client.post(f'/internal/cloud/{ident}/v1/messages/count_tokens', headers=headers, content=b'{}').status_code == 200
    assert len(reservations) == 1
    class Denied:
        def reserve(self, *args): raise ValueError('private')
    monkeypatch.setattr(console, 'billing', Denied())
    result = client.post(f'/internal/cloud/{ident}/v1/chat/completions', headers=headers, content=b'{}')
    assert result.status_code == 402 and 'private' not in result.text and len(forwarded) == 3
    monkeypatch.delattr(console, 'billing')
    result = client.post(f'/internal/cloud/{ident}/v1/chat/completions', headers=headers, content=b'{}')
    assert result.status_code == 503 and len(forwarded) == 3


def test_billing_gateway_native_route_reserves_rewritten_model(console, monkeypatch):
    import sys
    import httpx
    monkeypatch.setitem(sys.modules, console.__name__, console)
    account = {'id': 'native-account', 'enabled': True, 'provider': 'openai', 'groups': ['default'],
               'models': [{'name': 'alias', 'upstream_model': 'gpt-real'}], 'key': 'upstream-key'}
    monkeypatch.setattr(console, '_cloud_store', SimpleNamespace(all=lambda: [account]))
    monkeypatch.setattr(console, 'cloud_account_proxy_url', lambda account: None)
    async def ll(method, path, **kwargs):
        return 200, {'info': {'models': ['alias'], 'metadata': {'group': 'default'}}}
    monkeypatch.setattr(console, 'll_json', ll)
    records = []
    class Billing:
        def reserve(self, account, path, body):
            row = [path, body, None]
            records.append(row)
            class Ticket:
                def finish(self, status, usage, reason): row[2] = (status, usage, reason)
            return Ticket()
    monkeypatch.setattr(console, 'billing', Billing(), raising=False)
    real_client = httpx.AsyncClient
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"usage":{"input_tokens":8,"output_tokens":2,"input_tokens_details":{"cached_tokens":3}}}'
    async def upstream(req):
        assert req.content == b'{"model":"gpt-real"}'
        return httpx.Response(200, stream=Stream(), headers={'content-type': 'application/json'})
    monkeypatch.setattr(console.native_api.httpx, 'AsyncClient', lambda **kw: real_client(transport=httpx.MockTransport(upstream)))
    client = TestClient(console.app)
    response = client.post('/native/v1/responses', headers={'Authorization': 'Bearer virtual-key'}, content=b'{"model":"alias"}')
    assert response.status_code == 200
    assert records == [['/v1/responses', b'{"model":"gpt-real"}', ('settled', {'input_tokens': 8, 'output_tokens': 2, 'input_tokens_details': {'cached_tokens': 3}}, 'complete')]]
    class Denied:
        def reserve(self, *args): raise ValueError('private')
    monkeypatch.setattr(console, 'billing', Denied())
    response = client.post('/native/v1/responses', headers={'Authorization': 'Bearer virtual-key'}, content=b'{"model":"alias"}')
    assert response.status_code == 402 and 'private' not in response.text
    monkeypatch.delattr(console, 'billing')
    response = client.post('/native/v1/responses', headers={'Authorization': 'Bearer virtual-key'}, content=b'{"model":"alias"}')
    assert response.status_code == 503 and len(records) == 1

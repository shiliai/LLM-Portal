"""consoled：网关管理控制台后端（设计 §3.6，US-P9 修订/US-P14）。

静态页面挂 /console/（高保真原型接线落地），API 挂 /console/api/*：
  POST /console/api/login {key}        用户登录：有效虚拟 Key→用户（仅 /my）
  POST /console/api/admin-login        管理员登录 {email, password, totp}（console.env
                                       的 ADMIN_EMAIL/ADMIN_PASSWORD[/_TOTP_SECRET]）；
                                       配置后 master key 不再作为网页登录方式
  GET  /console/api/2fa                2FA 状态（是否启用 + 来源 state/env）
  POST /console/api/2fa/setup          生成新密钥（pending）+ otpauth URI + 二维码
  POST /console/api/2fa/confirm        {code} 校验 pending 密钥并启用（页面生成优先于 env 预置）
  POST /console/api/2fa/disable        {password, code} 停用页面启用的 2FA
  POST /console/api/logout             注销
  GET  /console/api/me                 会话信息（角色 + 导航裁剪）
  GET  /console/api/overview           仪表盘：今日聚合 + 站点隧道 + deployment 健康 + 近期错误
  GET  /console/api/sites              站点清单（onboardd + wg 握手 + deployment 数/明细）
  POST /console/api/sites/token        签发一次性安装命令（转 onboardd）
  POST /console/api/sites/revoke       吊销站点（转 onboardd）
  POST /console/api/sites/groups       调整站点分组（deployment retag + onboardd 同步）
  GET  /console/api/sites/probe        探测站点上游 /v1/models（自动抓取可用 model id）
  POST /console/api/sites/models       手动向已注册站点添加模型（写 LiteLLM + 同步登记簿）
  POST /console/api/sites/models/refresh  刷新 deployment 上游 model id（对外名不变，订阅方无感）
  POST /console/api/sites/models/delete   删除站点单个模型 deployment
  GET  /console/api/groups             分组清单（tags ∪ key 绑定；成员/绑定数）
  POST /console/api/groups/create      新建分组（带初始成员站点，retag）
  POST /console/api/groups/rename      改名（retag + 批量改 Key 绑定 + onboardd 同步）
  POST /console/api/groups/delete      删除（有 Key 绑定则拒绝）
  GET  /console/api/models             模型与 deployment（直选/别名判定）
  POST /console/api/models/alias       新建别名（克隆目标全部 deployment）
  GET  /console/api/keys               Key 清单（/key/list 全对象）
  POST /console/api/keys/create        建 Key（一次性返回全文；明文入加密保险库，可再查）
  POST /console/api/keys/reveal        管理员查看 Key 明文（保险库解密；旧 Key 未入库则 404）
  POST /console/api/keys/update        改备注名/分组/模型白名单（/key/update）
  POST /console/api/keys/block         禁用（/key/block）
  POST /console/api/keys/unblock       启用（/key/unblock）
  POST /console/api/keys/delete        删除（/key/delete）
  GET  /console/api/usage?days=N       用量聚合（/spend/logs 本地聚合）
  GET  /console/api/usage/logs?days=N  逐请求明细（时间/Key/模型/token/延迟/状态/request_id）
  GET  /console/api/my                 用户自查（/key/info + /mcp/usage 代查）
  GET  /console/api/mcp                外部 MCP 注册清单（脱敏）
  GET  /console/api/mcp/vision         已注册模型的视觉能力与当前 Vision MCP 选择
  POST /console/api/mcp/vision         保存 Vision MCP 模型（models.dev 校验；未知模型实测）
  POST /console/api/mcp/register       注册外部 MCP（写配置 + 重启 MCP 服务）
  POST /console/api/mcp/groups         更新外部 MCP 的分组绑定
  POST /console/api/mcp/remove         移除（写配置 + 重启 MCP 服务）
  GET  /console/api/mcp/tools          聚合 tools/list 预览（直连各外部 MCP）
  GET  /console/api/mcp/usage?days=N   按 Key 工具调用计数（usage.db）
  GET/PUT /console/api/context-optimization/policy  Key 级 safe/bounded canary 策略

会话：sqlite 落盘（容器重建/重部署不掉线；cookie 只放 sid+HMAC）；会话表只存
Key 的 sha256 哈希与尾 4 位——完整用户 Key 与 master key 均不落 sessions.db
（管理员会话不含任何密钥，管理面回环一律用进程 env 里的 master key）；
登录限速；变更类请求要求 X-Requested-With 头。LiteLLM 1.96.2 语义（设计 §12 r6 spike 结论）：
/key/list 需 return_full_object、禁用字段 blocked、tags 在 litellm_params、
/spend/logs 过滤参数不可靠故全量拉取本地聚合。
"""

import asyncio
import base64
import functools
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import shlex
import sqlite3
import stat
import struct
import subprocess
import sys
import threading
import time
import weakref
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import asynccontextmanager, suppress

import httpx
import segno
import uvicorn
from usage_db import aggregate as usage_aggregate, deleted_keys as usage_deleted_keys_db, logs as usage_logs, window as usage_window
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route
from urllib.parse import quote
from urllib.parse import urlsplit, urlunsplit
try:
    from conversation_monitor import MONITOR
except ModuleNotFoundError:  # local `python console.py` from the console directory
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from conversation_monitor import MONITOR

from live_requests import read_snapshot, read_history, prune_expired

LIVE_REQUESTS_DB = Path(os.environ.get("LIVE_REQUESTS_DB") or MONITOR.db_path.with_name("live-requests.db"))
LITELLM_BASE = os.environ.get("LITELLM_BASE", "http://127.0.0.1:4000")
ONBOARD_URL = os.environ.get("ONBOARDD_URL", "http://127.0.0.1:8100")
MCP_HUB_URL = os.environ.get("MCP_HUB_URL", "http://127.0.0.1:8200")
VM_URL = os.environ.get("VM_URL", "http://127.0.0.1:8428")
LITELLM_MASTER_KEY = os.environ["LITELLM_MASTER_KEY"]
ONBOARD_ADMIN_TOKEN = os.environ["ONBOARD_ADMIN_TOKEN"]
# 管理员网页登录凭据（console.env，deploy.sh 从 vps/.env 生成）：邮箱 + 密码 + 可选 TOTP。
# 未配置 ADMIN_EMAIL 时回退旧行为（master key 可网页登录），兼容未迁移部署
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ADMIN_TOTP_SECRET = os.environ.get("ADMIN_TOTP_SECRET", "").strip()
MCP_VISION_MODEL = os.environ.get("MCP_VISION_MODEL", "").strip()
EXTERNAL_MCP_CONF = Path(os.environ.get("EXTERNAL_MCP_CONF", "/etc/private-llm/external-mcp.json"))
MCP_VISION_CONF = Path(os.environ.get("MCP_VISION_CONF", "/etc/private-llm/vision/config.json"))
MCP_USAGE_DB = Path(os.environ.get("MCP_USAGE_DB", "/var/lib/private-llm/mcp-hub/usage.db"))
MODELS_DEV_URL = os.environ.get("MODELS_DEV_URL", "https://models.dev/models.json")
MCP_PREFLIGHT_TIMEOUT = 10
MCP_MAX_DISCOVERED_TOOLS = 64
MCP_MAX_SCHEMA_DEPTH = 12
MCP_MAX_SCHEMA_BYTES = 16 * 1024
MCP_MAX_METADATA_BYTES = 96 * 1024
PORTAL_VERSION = os.environ.get("PORTAL_VERSION", "dev")
PORTAL_BUILD = os.environ.get("PORTAL_BUILD", os.environ.get("GIT_COMMIT", "unknown"))


def positive_seconds_env(name: str, default: float, minimum: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value >= minimum else default


def boolean_env(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


MCP_HUB_READY_TIMEOUT = positive_seconds_env("MCP_HUB_READY_TIMEOUT", 45.0, 1.0)
MCP_HUB_READY_POLL_INTERVAL = positive_seconds_env("MCP_HUB_READY_POLL_INTERVAL", 0.5, 0.05)
SESSION_COOKIE_SECURE = boolean_env("SESSION_COOKIE_SECURE", True)
WG_IFACE = os.environ.get("WG_IFACE", "wg0")
# 宿主机操作命令前缀（#7 容器化）：默认保留宿主机直跑语义；容器模式由 compose 注入
# docker.sock 版本（挂载 /var/run/docker.sock 的容器 ≈ 宿主机 root，见 runbook §7 取舍）
WG_EXEC = shlex.split(os.environ.get("WG_EXEC", "wg"))
MCP_RESTART_CMD = shlex.split(os.environ.get("MCP_RESTART_CMD", "systemctl restart mcp-hub"))
STATIC_DIR = Path(__file__).parent / "static"
STATE_DIR = Path(os.environ.get("CONSOLE_DATA", "/var/lib/private-llm/console"))
SECRET_PATH = STATE_DIR / "console.secret"
# 页面启用的 2FA 密钥（#8）：{enabled, secret, pending}；优先于 env 预置
TOTP_STATE_PATH = STATE_DIR / "totp.json"
# Key 明文保险库（管理员可再查）：明文经 Fernet 加密落 sqlite，密钥文件独立 0600。
# 安全边界变化见 runbook §7——网关成为密钥保管者，VPS 失陷即密钥失陷；轮换 = 删库重签
VAULT_DB = STATE_DIR / "keyvault.db"
VAULT_KEY_PATH = STATE_DIR / "keyvault.key"
MODELS_DEV_CACHE = STATE_DIR / "models-dev-cache.json"
MODELS_DEV_CACHE_TTL = 24 * 3600
SESSION_TTL = 8 * 3600
LOGIN_FAIL_LIMIT, LOGIN_WINDOW = 5, 60
HANDSHAKE_ONLINE = 180  # 最近握手 3 分钟内视为在线
# issue #46：drop_params=true 下通用 openai/ deployment 会静默丢弃 reasoning_effort
# （supported 列表不含、vLLM 上游实际支持）——retag/别名克隆重建 deployment 时
# 必须带上，否则一次分组改写就把直通配置洗掉
PASS_THROUGH_OPENAI_PARAMS = ["reasoning_effort"]
USAGE_KEY_CACHE_TTL = 60
_usage_alias_cache: tuple[float, dict[str, str]] = (0, {})
_usage_deleted_cache: tuple[float, dict[str, str]] = (0, {})
_MCP_CONFIG_LOCK_GUARD = threading.Lock()
_MCP_CONFIG_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _mcp_config_lock() -> asyncio.Lock:
    """Return a lock bound lazily to the currently running event loop."""
    loop = asyncio.get_running_loop()
    with _MCP_CONFIG_LOCK_GUARD:
        lock = _MCP_CONFIG_LOCKS.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _MCP_CONFIG_LOCKS[loop] = lock
        return lock


def serialized_mcp_mutation(fn):
    """Keep all registry reads through rollback in one ordered critical section."""
    @functools.wraps(fn)
    async def wrapped(*args, **kwargs):
        async with _mcp_config_lock():
            return await fn(*args, **kwargs)
    return wrapped

STATE_DIR.mkdir(parents=True, exist_ok=True)
if SECRET_PATH.exists():
    _SECRET = SECRET_PATH.read_bytes()
else:
    _SECRET = secrets.token_bytes(32)
    SECRET_PATH.write_bytes(_SECRET)
    os.chmod(SECRET_PATH, 0o600)

SESSIONS_DB = STATE_DIR / "sessions.db"            # 会话落盘：容器重建/重部署不掉线
with sqlite3.connect(SESSIONS_DB) as _conn:
    _cols = {r[1] for r in _conn.execute("PRAGMA table_info(sessions)")}
    if not _cols:                                  # 全新部署
        _conn.execute("CREATE TABLE sessions ("
                      "sid TEXT PRIMARY KEY, role TEXT NOT NULL, "
                      "key_hash TEXT NOT NULL DEFAULT '', key_last4 TEXT NOT NULL DEFAULT '', "
                      "exp REAL NOT NULL)")
    elif "key" in _cols:                           # 旧schema 存完整 Key → 迁移为哈希
        _rows = _conn.execute("SELECT sid, role, key, exp FROM sessions").fetchall()
        _conn.execute("DROP TABLE sessions")
        _conn.execute("CREATE TABLE sessions ("
                      "sid TEXT PRIMARY KEY, role TEXT NOT NULL, "
                      "key_hash TEXT NOT NULL DEFAULT '', key_last4 TEXT NOT NULL DEFAULT '', "
                      "exp REAL NOT NULL)")
        _conn.executemany(
            "INSERT INTO sessions (sid, role, key_hash, key_last4, exp) VALUES (?,?,?,?,?)",
            [(sid, role,
              "" if role == "admin" else hashlib.sha256(key.encode()).hexdigest(),
              "" if role == "admin" else key[-4:], exp)
             for sid, role, key, exp in _rows])
        print(f"!! sessions.db 已迁移：{len(_rows)} 个会话的完整密钥清除（仅保留哈希），"
              "建议轮换曾有会话落盘的 Key", file=sys.stderr)
    else:
        _conn.execute("CREATE TABLE IF NOT EXISTS sessions ("
                      "sid TEXT PRIMARY KEY, role TEXT NOT NULL, "
                      "key_hash TEXT NOT NULL DEFAULT '', key_last4 TEXT NOT NULL DEFAULT '', "
                      "exp REAL NOT NULL)")
os.chmod(SESSIONS_DB, 0o600)                       # 显式收紧：会话库含哈希，不随 umask 走
_login_fails: dict[str, list] = {}      # ip -> [window_start, fail_count]
_totp_used: dict[int, float] = {}       # TOTP timestep -> 使用时刻（防同一动态码重放）
NAME_RE = re.compile(r"[a-zA-Z0-9_-]{1,32}")
GROUP_RE = re.compile(r"[a-zA-Z0-9_-]{1,32}")
# 模型名/上游 model id 允许点号（qwen3.8-27b 一类版本号命名，站点名仍用 NAME_RE）
MODEL_RE = re.compile(r"[a-zA-Z0-9_.-]{1,64}")
# Official model IDs can contain fine-tune separators and exceed site name limits.
CLOUD_MODEL_RE = re.compile(r"[a-zA-Z0-9_.:/+\-]{1,256}")


# ---------------------------------------------------------------- 基础设施

def jerr(msg: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=status)


async def ll(method: str, path: str, *, key: str = LITELLM_MASTER_KEY, **kw) -> httpx.Response:
    """回环调 LiteLLM；异常转 502 可判读错误。"""
    async with httpx.AsyncClient(timeout=30) as client:
        return await client.request(method, f"{LITELLM_BASE}{path}",
                                    headers={"Authorization": f"Bearer {key}"}, **kw)


async def ll_json(method: str, path: str, *, key: str = LITELLM_MASTER_KEY, **kw) -> tuple[int, object]:
    try:
        r = await ll(method, path, key=key, **kw)
    except httpx.HTTPError as exc:
        return 502, {"error": f"litellm unreachable: {exc}"}
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {"error": r.text[:300]}


async def onboard(method: str, path: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30) as client:
        return await client.request(method, f"{ONBOARD_URL}{path}",
                                    headers={"x-admin-token": ONBOARD_ADMIN_TOKEN}, **kw)


def sign(sid: str) -> str:
    return hmac.new(_SECRET, sid.encode(), hashlib.sha256).hexdigest()[:32]


def session_of(request: Request) -> dict | None:
    raw = request.cookies.get("pll_session", "")
    if not raw or "." not in raw:
        return None
    sid, _, sig = raw.partition(".")
    if not hmac.compare_digest(sign(sid), sig):
        return None
    with sqlite3.connect(SESSIONS_DB) as conn:
        row = conn.execute("SELECT role, key_hash, key_last4, exp FROM sessions WHERE sid=?",
                           (sid,)).fetchone()
    if row is None or row[3] < time.time():
        return None
    return {"role": row[0], "key_hash": row[1], "key_last4": row[2]}


def client_ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


async def require(request: Request, role: str = "admin") -> dict | JSONResponse:
    """会话校验 + 角色 + CSRF 头；返回 session 或错误响应。"""
    sess = session_of(request)
    if sess is None:
        return jerr("not logged in", 401)
    if role != "any" and sess["role"] != role:
        return jerr("admin only", 403)
    if request.method == "POST" and request.headers.get("x-requested-with") != "XMLHttpRequest":
        return jerr("missing X-Requested-With", 403)
    return sess


# ---------------------------------------------------------------- 登录 / 会话

def _str_eq(a: str, b: str) -> bool:
    """时序安全字符串比较（compare_digest 对非 ASCII str 会抛 TypeError，先过 sha256）。"""
    return hmac.compare_digest(hashlib.sha256(a.encode()).digest(),
                               hashlib.sha256(b.encode()).digest())


def _b32_key(secret_b32: str) -> bytes | None:
    s = "".join(secret_b32.split()).upper()
    try:
        return base64.b32decode(s + "=" * (-len(s) % 8))
    except (ValueError, TypeError):
        return None


def totp_verify(secret_b32: str, code: str) -> bool:
    """RFC 6238 TOTP（SHA1 / 6 位 / 30s），容忍 ±1 步时钟漂移；同一步长动态码仅可用一次。"""
    key = _b32_key(secret_b32)
    if key is None:
        return False
    code = (code or "").strip()
    if not (code.isdigit() and len(code) == 6):
        return False
    step_now = int(time.time()) // 30
    for off in (-1, 0, 1):
        step = step_now + off
        mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
        o = mac[-1] & 0xF
        val = (struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000
        if hmac.compare_digest(f"{val:06d}", code):
            if step in _totp_used:
                return False
            for stale in [k for k in _totp_used if k < step_now - 2]:
                _totp_used.pop(stale, None)
            _totp_used[step] = time.time()
            return True
    return False


if ADMIN_TOTP_SECRET and _b32_key(ADMIN_TOTP_SECRET) is None:
    print("!! ADMIN_TOTP_SECRET 不是合法 base32，管理员 2FA 校验将一律失败，请修正 console.env",
          file=sys.stderr)


def _totp_state() -> dict:
    try:
        st = json.loads(TOTP_STATE_PATH.read_text())
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_totp_state(st: dict) -> None:
    TOTP_STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n")
    os.chmod(TOTP_STATE_PATH, 0o600)


def active_totp() -> tuple[str, str]:
    """(secret, source)：安全设置页启用（state）优先于 console.env 预置（env）。"""
    st = _totp_state()
    if st.get("enabled") and st.get("secret"):
        return st["secret"], "state"
    return (ADMIN_TOTP_SECRET, "env") if ADMIN_TOTP_SECRET else ("", "")


# ---------------------------------------------------------------- Key 明文保险库

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:            # 容器镜像经 fastmcp 传递依赖必有；本地裸跑提示
    Fernet = None
    InvalidToken = ValueError

if Fernet is not None:
    if VAULT_KEY_PATH.exists():
        _vault_fernet = Fernet(VAULT_KEY_PATH.read_bytes().strip())
    else:
        _vault_key = Fernet.generate_key()
        VAULT_KEY_PATH.write_bytes(_vault_key + b"\n")
        os.chmod(VAULT_KEY_PATH, 0o600)
        _vault_fernet = Fernet(_vault_key)
    with sqlite3.connect(VAULT_DB) as _conn:
        _conn.execute("CREATE TABLE IF NOT EXISTS keys ("
                      "token TEXT PRIMARY KEY, cipher TEXT NOT NULL, created_at INTEGER NOT NULL)")
    os.chmod(VAULT_DB, 0o600)
else:
    _vault_fernet = None
    print("!! cryptography 未安装，Key 明文保险库不可用（reveal 将一律 404）", file=sys.stderr)


def vault_store(token_hash: str, plaintext: str) -> None:
    if _vault_fernet is None:
        return
    with sqlite3.connect(VAULT_DB) as conn:
        conn.execute("INSERT OR REPLACE INTO keys (token, cipher, created_at) VALUES (?,?,?)",
                     (token_hash, _vault_fernet.encrypt(plaintext.encode()).decode(), int(time.time())))


def vault_get(token_hash: str) -> str:
    if _vault_fernet is None:
        return ""
    try:
        with sqlite3.connect(VAULT_DB) as conn:
            row = conn.execute("SELECT cipher FROM keys WHERE token=?", (token_hash,)).fetchone()
    except sqlite3.Error:
        return ""
    if row is None:
        return ""
    try:
        return _vault_fernet.decrypt(row[0].encode()).decode()
    except Exception:           # 密钥文件轮换后旧密文不可解
        return ""


def _start_session(role: str, key_hash: str = "", key_last4: str = "") -> Response:
    sid = secrets.token_urlsafe(24)
    exp = time.time() + SESSION_TTL
    with sqlite3.connect(SESSIONS_DB) as conn:
        conn.execute("DELETE FROM sessions WHERE exp < ?", (time.time() - 3600,))   # 顺手清过期
        conn.execute("INSERT INTO sessions (sid, role, key_hash, key_last4, exp) VALUES (?,?,?,?,?)",
                     (sid, role, key_hash, key_last4, exp))
    resp = JSONResponse({"ok": True, "role": role})
    resp.set_cookie("pll_session", f"{sid}.{sign(sid)}", max_age=SESSION_TTL,
                    httponly=True, secure=SESSION_COOKIE_SECURE, samesite="lax", path="/console")
    return resp


async def api_admin_login_state(request: Request) -> Response:
    """登录页据此决定是否展示 2FA 输入框（只暴露开关，不暴露账号信息）。"""
    return JSONResponse({"configured": bool(ADMIN_EMAIL), "totp": bool(active_totp()[0])})


async def api_admin_login(request: Request) -> Response:
    ip = client_ip(request)
    now = time.time()
    win = _login_fails.get(ip)
    if win and now - win[0] < LOGIN_WINDOW and win[1] >= LOGIN_FAIL_LIMIT:
        return jerr("尝试过于频繁，请一分钟后再试", 429)
    if request.headers.get("x-requested-with") != "XMLHttpRequest":
        return jerr("missing X-Requested-With", 403)
    if not ADMIN_EMAIL or not ADMIN_PASSWORD:
        return jerr("管理员账号未配置（在 console.env 设 ADMIN_EMAIL / ADMIN_PASSWORD 后重启 console）", 503)
    try:
        body = await request.json()
        email, password, totp = body.get("email", ""), body.get("password", ""), body.get("totp", "")
    except (ValueError, AttributeError):
        return jerr("bad request", 400)
    # 统一报错文案，不区分错在哪一项；2FA 只在口令正确时校验（省计算，语义不变）
    ok = _str_eq(email.strip().lower(), ADMIN_EMAIL) and _str_eq(password, ADMIN_PASSWORD)
    totp_secret, _ = active_totp()
    if ok and totp_secret:
        ok = totp_verify(totp_secret, totp)
    if not ok:
        if not win or now - win[0] >= LOGIN_WINDOW:
            _login_fails[ip] = [now, 1]
        else:
            win[1] += 1
        return jerr("邮箱、密码或动态码错误", 401)
    _login_fails.pop(ip, None)
    # 管理接口本就以服务端 env 里的 master key 回环调 LiteLLM；管理会话不存任何密钥
    return _start_session("admin")


# ---------------------------------------------------------------- 2FA 管理（#8，admin）

async def api_2fa(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    secret, source = active_totp()
    return JSONResponse({"enabled": bool(secret), "source": source,
                         "pending": bool(_totp_state().get("pending"))})


async def api_2fa_setup(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    totp_seed = base64.b32encode(os.urandom(20)).decode()
    st = _totp_state()
    st["pending"] = totp_seed
    _write_totp_state(st)
    label = quote(f"private-llm:{ADMIN_EMAIL or 'admin'}")
    uri = (f"otpauth://totp/{label}?secret={totp_seed}&issuer=private-llm"
           "&algorithm=SHA1&digits=6&period=30")
    qr = segno.make(uri, error="m").svg_data_uri(scale=4)
    return JSONResponse({"secret": totp_seed, "otpauth": uri, "qr": qr})


async def api_2fa_confirm(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        code = ((await request.json()).get("code") or "")
    except ValueError:
        return jerr("bad request", 400)
    st = _totp_state()
    pending = st.get("pending") or ""
    if not pending:
        return jerr("请先生成密钥", 400)
    if not totp_verify(pending, code):
        return jerr("动态码不正确", 401)
    # 已启用时这是密钥轮换：confirm 通过即切换（需持有新密钥的认证器）
    st.pop("pending", None)
    st["enabled"], st["secret"] = True, pending
    _write_totp_state(st)
    return JSONResponse({"ok": True})


async def api_2fa_disable(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    secret, source = active_totp()
    if not secret:
        return jerr("2FA 未启用", 400)
    if source == "env":
        return jerr("2FA 由 console.env 预置（ADMIN_TOTP_SECRET），如需停用请清空该变量并重启 console", 409)
    try:
        body = await request.json()
    except ValueError:
        return jerr("bad request", 400)
    if not (_str_eq(body.get("password", ""), ADMIN_PASSWORD) and totp_verify(secret, body.get("code") or "")):
        return jerr("密码或动态码错误", 401)
    _write_totp_state({})
    return JSONResponse({"ok": True})


async def api_login(request: Request) -> Response:
    ip = client_ip(request)
    now = time.time()
    win = _login_fails.get(ip)
    if win and now - win[0] < LOGIN_WINDOW and win[1] >= LOGIN_FAIL_LIMIT:
        return jerr("too many attempts, retry in a minute", 429)
    if request.headers.get("x-requested-with") != "XMLHttpRequest":
        return jerr("missing X-Requested-With", 403)
    try:
        key = (await request.json()).get("key", "").strip()
    except (ValueError, KeyError):
        return jerr("bad request", 400)
    role = None
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            # 管理员账号已配置时 master key 不再作为网页登录（改走 /admin-login），
            # 未配置则保留旧行为兜底
            if not ADMIN_EMAIL:
                r = await client.get(f"{LITELLM_BASE}/global/spend",
                                     headers={"Authorization": f"Bearer {key}"})
                if r.status_code == 200:
                    role = "admin"
            if role is None:
                r = await client.get(f"{LITELLM_BASE}/key/info",
                                     headers={"Authorization": f"Bearer {key}"})
                if r.status_code == 200:
                    role = "user"
    except httpx.HTTPError as exc:
        return jerr(f"gateway unreachable: {exc}", 502)
    if role is None:
        if not win or now - win[0] >= LOGIN_WINDOW:
            _login_fails[ip] = [now, 1]
        else:
            win[1] += 1
        return jerr("invalid key", 401)
    _login_fails.pop(ip, None)
    # 会话只落哈希 + 尾 4 位（展示用）；后续自查经 master key + 哈希对账
    kh = hashlib.sha256(key.encode()).hexdigest() if role == "user" else ""
    return _start_session(role, kh, key[-4:] if role == "user" else "")


async def api_logout(request: Request) -> Response:
    raw = request.cookies.get("pll_session", "")
    if "." in raw:
        with sqlite3.connect(SESSIONS_DB) as conn:
            conn.execute("DELETE FROM sessions WHERE sid=?", (raw.partition(".")[0],))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("pll_session", path="/console")
    return resp


async def api_me(request: Request) -> Response:
    sess = await require(request, role="any")
    if isinstance(sess, JSONResponse):
        return sess
    alias, group = "", ""
    if sess["role"] == "user":
        for k in await key_list_full():
            if k.get("token") == sess["key_hash"]:
                alias = k.get("key_alias") or ""
                group = (k.get("metadata") or {}).get("group") or "default"
                break
    return JSONResponse({"role": sess["role"], "alias": alias, "group": group,
                         "key_last4": sess["key_last4"] or "—",
                         "version": PORTAL_VERSION, "build": PORTAL_BUILD})


# ---------------------------------------------------------------- 数据源辅助

def _logs_rows(body) -> list[dict]:
    if isinstance(body, dict):
        return body.get("data") or []
    return body or []


async def fetch_logs() -> list[dict]:
    _, body = await ll_json("GET", "/spend/logs")
    return _logs_rows(body) if isinstance(body, (list, dict)) else []


def _local_dt(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except (ValueError, AttributeError):
        return None


def logs_since(logs: list[dict], days: float) -> list[dict]:
    cutoff = datetime.now().astimezone() - timedelta(days=days)
    out = []
    for r in logs:
        dt = _local_dt(r.get("startTime") or "")
        if dt and dt >= cutoff:
            out.append(r)
    return out


def valid_usage_row(row: dict) -> bool:
    """Match usage view filtering so dashboard totals use billed callers only."""
    ak = str(row.get("api_key") or "")
    return ak == "litellm_proxy_master_key" or (len(ak) == 64 and all(c in "0123456789abcdef" for c in ak))

def logs_today_calendar(logs: list[dict]) -> list[dict]:
    """Use the same Asia/Shanghai calendar-day window as the usage SQL view."""
    today = datetime.now(_CST).date()
    out = []
    for row in logs:
        dt = _aware_dt(row.get("startTime") or "")
        if dt and dt.astimezone(_CST).date() == today:
            out.append(row)
    return out


# 展示时区固定 Asia/Shanghai(+08)：LiteLLM 日志时间为 UTC；容器无 tzdata，用固定偏移零依赖
_CST = timezone(timedelta(hours=8))


def _aware_dt(iso: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def iso_to_cst(iso: str) -> str:
    dt = _aware_dt(iso)
    return dt.astimezone(_CST).strftime("%Y-%m-%dT%H:%M:%S") if dt else (iso or "")[:19]


def row_tft_ms(row: dict) -> int:
    """首 token 时延 = completionStartTime - startTime（生产实测 100% 可算）。"""
    d1, d2 = _aware_dt(row.get("startTime") or ""), _aware_dt(row.get("completionStartTime") or "")
    return max(0, int((d2 - d1).total_seconds() * 1000)) if (d1 and d2) else 0


def wg_handshakes() -> dict[str, int]:
    """pubkey -> 距上次握手秒数（0=从未）。dump: interface 行 + peer 行。"""
    try:
        r = subprocess.run(WG_EXEC + ["show", WG_IFACE, "dump"], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return {}
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = {}
    for line in r.stdout.strip().splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 6:
            continue
        ts = int(f[4] or 0)
        out[f[0]] = -1 if ts == 0 else max(0, int(time.time()) - ts)
    return out


async def onboard_sites() -> list[dict]:
    try:
        r = await onboard("GET", "/onboard/admin/list")
        sites = r.json().get("sites", []) if r.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        sites = []
    for s in sites:
        s["models"] = json.loads(s.get("models") or "[]") if isinstance(s.get("models"), str) else (s.get("models") or [])
        s["groups"] = json.loads(s.get("groups") or "[]") if isinstance(s.get("groups"), str) else (s.get("groups") or [])
    return sites


async def litellm_deployments() -> list[dict]:
    _, body = await ll_json("GET", "/model/info")
    return body.get("data", []) if isinstance(body, dict) else []


def dep_tags(dep: dict) -> list[str]:
    return (dep.get("litellm_params") or {}).get("tags") or []


def dep_of_site(dep: dict, wg_ip: str) -> bool:
    return str((dep.get("litellm_params") or {}).get("api_base", "")).startswith(f"http://{wg_ip}:")


def direct_address(raw: object) -> str:
    """Canonicalize the only Direct targets this portal is allowed to reach.

    IP literals avoid DNS rebinding entirely.  Do not broaden this to arbitrary
    hostnames without a resolver/transport that pins the validated address.
    """
    if not isinstance(raw, str) or len(raw) > 256:
        raise ValueError("bad direct address")
    try:
        p = urlsplit(raw.strip())
        ip = ipaddress.ip_address(p.hostname or "")
    except ValueError as exc:
        raise ValueError("direct address must use a literal IP address") from exc
    if p.scheme not in ("http", "https") or p.username or p.password or p.query or p.fragment:
        raise ValueError("direct address must be http(s) without credentials, query, or fragment")
    cgnat = isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10")
    if not (ip.is_loopback or ip.is_private or cgnat) or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        raise ValueError("direct address must be loopback, RFC1918/ULA, or CGNAT (not link-local/multicast)")
    if p.path.rstrip("/") not in ("", "/v1"):
        raise ValueError("direct address must end at /v1")
    host = f"[{ip.compressed}]" if ip.version == 6 else ip.compressed
    if p.port:
        host += f":{p.port}"
    return urlunsplit((p.scheme, host, "/v1", "", ""))


def site_api_base(site: dict, port: int | None = None) -> str:
    if site.get("transport", "wireguard") == "direct":
        return str(site.get("address") or "").rstrip("/")
    return f"http://{site['wg_ip']}:{port}/v1"


def dep_of_site_row(dep: dict, site: dict) -> bool:
    base = str((dep.get("litellm_params") or {}).get("api_base", "")).rstrip("/")
    if site.get("transport", "wireguard") == "direct":
        return base == site_api_base(site)
    return dep_of_site(dep, site.get("wg_ip") or "#")


async def key_list_full() -> list[dict]:
    """全量 Key（1.96.2 上限 size=100；MVP 规模足够，超出再加分页）。"""
    _, body = await ll_json("GET", "/key/list", params={"return_full_object": "true", "size": 100})
    if isinstance(body, dict):
        keys = body.get("keys") or []
        return [k for k in keys if isinstance(k, dict)]
    return [k for k in (body or []) if isinstance(k, dict)]


async def retag_site(site: dict | str, new_groups: list[str]) -> list[str]:
    """站点全部 deployment 换 tags：先 /model/new 建新、后 /model/delete 删旧（只用已验证端点）。"""
    # Keep the helper's old private signature for callers/tests outside this
    # module while all production paths pass the richer site row.
    if isinstance(site, str):
        site = {"transport": "wireguard", "wg_ip": site}
    deps = [d for d in await litellm_deployments() if dep_of_site_row(d, site)]
    errors = []
    for dep in deps:
        src = dep.get("litellm_params") or {}
        info = dep.get("model_info") or {}
        params = {
            "model": src.get("model"),
            "api_base": src.get("api_base"),
            "api_key": "none",                      # /model/info 读回不含 api_key，重建按上游无鉴权口径
            "tags": sorted(set(new_groups) - {"default"}),
            "allowed_openai_params": PASS_THROUGH_OPENAI_PARAMS,
            "connect_timeout": src.get("connect_timeout", 5),
            "timeout": src.get("timeout", 600),
        }
        for lim in ("rpm", "tpm"):
            if src.get(lim) is not None:
                params[lim] = src[lim]
            elif info.get(lim) is not None:
                params[lim] = info[lim]
        code, body = await ll_json("POST", "/model/new", json={
            "model_name": dep.get("model_name"), "litellm_params": params})
        if code != 200:
            errors.append(f"create {dep.get('model_name')}: {str(body)[:150]}")
            continue
        code, body = await ll_json("POST", "/model/delete", json={"id": info.get("id")})
        if code != 200:
            errors.append(f"delete old {dep.get('model_name')}: {str(body)[:150]}")
    return errors


async def sync_onboard_group(site_name: str, groups: list[str]) -> None:
    await onboard("POST", "/onboard/admin/groups", json={"site": site_name, "groups": groups})


async def fetch_upstream_models(site: dict, port: int) -> tuple[list[dict], str]:
    """网关侧探测站点上游的 OpenAI 兼容 /v1/models（自动抓取 model id）。

    WG 站点 URL 由注册表 IP + 受校验端口拼出；Direct 站点地址在创建时只允许
    私网 IP 字面量，禁用重定向，避免 DNS rebinding / redirect SSRF。
    返回 ([{id, owned_by}], "") 或 ([], 可判读错误)。
    """
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{site_api_base(site, port)}/models", follow_redirects=False)
    except httpx.HTTPError as exc:
        return [], f"上游不可达（隧道断开或服务未启动？）：{exc}"
    if 300 <= r.status_code < 400:
        return [], "上游重定向被拒绝"
    if r.status_code != 200:
        return [], f"上游返回 HTTP {r.status_code}"
    try:
        data = r.json().get("data") or []
    except ValueError:
        return [], "上游响应不是 JSON（确认该端口是 OpenAI 兼容服务）"
    seen, models = set(), []
    for m in data:
        mid = str(m.get("id") or "")
        if mid and mid not in seen:
            seen.add(mid)
            models.append({"id": mid, "owned_by": m.get("owned_by") or ""})
    return models, ""


async def probe_direct_site(site: dict) -> bool:
    """Bounded health probe that never lets one Direct host fail a page load."""
    try:
        _, error = await fetch_upstream_models(site, 0)
        if error:
            return False
        await onboard("POST", "/onboard/admin/probe", json={"site": site["name"]})
        return True
    except (httpx.HTTPError, KeyError):
        return False


async def direct_health(sites: list[dict]) -> dict[str, bool]:
    direct = [s for s in sites if s.get("transport", "wireguard") == "direct" and s.get("status") != "revoked"]
    results = await asyncio.gather(*(probe_direct_site(s) for s in direct), return_exceptions=True)
    now = int(time.time())
    for site, result in zip(direct, results):
        if result is True:
            site["latest_probe"] = now
    return {s["name"]: value is True for s, value in zip(direct, results)}


# 观测指标体系（issue #106 原型落地）：
# - 直连抓取：节点 /metrics（llama.cpp / vLLM 导出器）
# - VM 回退：node-agent(vmagent+DCGM) remote_write 的中央库，带 site/instance 外部标签
# 缺失指标一律不进结果 dict，前端渲染 "—"，绝不用 0 伪造。
_VM_METRIC_RE = r"(llamacpp:[a-z_0-9]+|vllm:[a-z_0-9]+|tensorfold(_health)?:[a-z_0-9]+|DCGM_FI_DEV_[A-Z_0-9]+)"

# Keep the historical registration key usable while showing the hardware's
# actual name in the dashboard. The key is still used for API filters and VM
# label matching, so existing deployments do not need a destructive rename.
SITE_DISPLAY_NAMES = {"workstation": "x570"}


def site_display_name(name: str) -> str:
    return SITE_DISPLAY_NAMES.get(str(name), str(name))

# vmagent 每 15 秒抓取一次节点指标。吞吐使用 irate 读取最近两个采样点，
# 1 分钟只作为容错回看范围（允许一次抓取延迟/丢失），不再对过去 5 分钟做平滑平均。
# 趋势查询的逻辑名 → PromQL 片段列表（{M} 为标签匹配占位符）。适配器的
# interval gauge 先按站点聚合成一个无标签序列，再用历史计数器速率兜底；
# 这样同一站点不会把「真实 gauge」和缺失计数器的 0 一起返回给前端均值。
_TPS_RATE_FUNCTION = "irate"
_TPS_RATE_WINDOW = "1m"


def _tps_rate(metric: str) -> str:
    return f"sum({_TPS_RATE_FUNCTION}({metric}{{M}}[{_TPS_RATE_WINDOW}]))"


LOGICAL_RANGE_METRICS: dict[str, list[str]] = {
    "output_tok_s": ["avg(llamacpp:predicted_tokens_seconds{M})",
                     _tps_rate("llamacpp:tokens_predicted_total"),
                     _tps_rate("vllm:generation_tokens_total")],
    "input_tok_s": ["avg(llamacpp:prompt_tokens_seconds{M})",
                    _tps_rate("llamacpp:prompt_tokens_total"),
                    _tps_rate("vllm:prompt_tokens_total")],
    "requests_running": ["avg(llamacpp:requests_processing{M})",
                         "avg(vllm:num_requests_running{M})"],
    "requests_waiting": ["avg(llamacpp:requests_deferred{M})",
                         "avg(vllm:num_requests_waiting{M})"],
    "requests_active": ["sum(llamacpp:requests_processing{M} or llamacpp:requests_deferred{M})",
                        "sum(vllm:num_requests_running{M} or vllm:num_requests_waiting{M})"],
    "kv_cache_pct": ["avg(vllm:kv_cache_usage_perc{M})"],
    "gpu_util_pct": ["avg(DCGM_FI_DEV_GPU_UTIL{M})"],
    "gpu_temp_c": ["avg(DCGM_FI_DEV_GPU_TEMP{M})"],
    "power_w": ["avg(DCGM_FI_DEV_POWER_USAGE{M})"],
}


def _ratio(vals: dict, num: str, den: str) -> float | None:
    d = vals.get(den)
    n = vals.get(num)
    if not d or n is None:
        return None
    v = n / d * 100
    return v if 0 <= v <= 100 else None


def _derive_metrics(vals: dict) -> dict:
    """从原始导出器计数/量表推导百分比类指标；任一缺失即 None 不输出。"""
    out: dict = {}
    spec = _ratio(vals, "llamacpp:spec_decode_num_accepted_tokens_total",
                  "llamacpp:spec_decode_num_draft_tokens_total")
    if spec is None:
        spec = _ratio(vals, "vllm:spec_decode_num_accepted_tokens_total",
                      "vllm:spec_decode_num_draft_tokens_total")
    if spec is None:
        spec = _ratio(vals, "tensorfold:mtp_accepted_total",
                      "tensorfold:mtp_drafted_total")
    if spec is None:
        spec = _ratio(vals, "tensorfold_mtp_accepted_total",
                      "tensorfold_mtp_drafted_total")
    if spec is not None:
        out["spec_accept_pct"] = round(spec, 1)
    cached = vals.get("llamacpp:prompt_tokens_cached_total")
    uncached = vals.get("llamacpp:prompt_tokens_total")
    if cached is None:
        # Older llama.cpp builds used the short cached-token name.
        cached = vals.get("llamacpp:prompt_tokens_cached")
    # llama.cpp's prompt_tokens_total excludes cached tokens, so the hit
    # denominator is cached + uncached prompt tokens.
    hit = (cached / (cached + uncached) * 100
           if cached is not None and uncached is not None and cached + uncached > 0 else None)
    if hit is None:
        hit = _ratio(vals, "vllm:prefix_cache_hits_total", "vllm:prefix_cache_queries_total")
    if hit is None:
        hit = _ratio(vals, "tensorfold_cached_tokens_total", "tensorfold_prompt_tokens_total")
    if hit is None:
        hit = _ratio(vals, "tensorfold:cached_tokens_total", "tensorfold:prompt_tokens_total")
    if hit is None:
        hit = _ratio(vals, "tensorfold_health:cached_tokens_total", "tensorfold:prompt_tokens_total")
    if hit is None:
        hit = _ratio(vals, "tensorfold_health_cached_tokens_total", "tensorfold_prompt_tokens_total")
    if hit is not None:
        out["cache_hit_pct"] = round(hit, 1)
    return out


def _finish_metrics(vals: dict) -> dict:
    """原始值表 → 对外 metrics dict（别名映射 + 派生比率 + runtime 标识）。"""
    aliases = {
        "generation_tokens_per_second": "output_tok_s",
        "prompt_tokens_per_second": "input_tok_s",
        "vllm:gpu_cache_usage_perc": "kv_cache_pct",
        "vllm:kv_cache_usage_perc": "kv_cache_pct",
        "vllm:num_requests_running": "requests_running",
        "vllm:num_requests_waiting": "requests_waiting",
        # TensorFold profile exporters changed from underscore names to
        # Prometheus namespace names.  Accept both at the Portal boundary so
        # a profile switch cannot blank the activity and queue cards.
        "tensorfold:requests_running": "requests_running",
        "tensorfold_requests_running": "requests_running",
        "tensorfold:requests_waiting": "requests_waiting",
        "tensorfold_requests_waiting": "requests_waiting",
        "tensorfold:kv_cache_usage_ratio": "kv_cache_pct",
        "tensorfold_kv_cache_usage_ratio": "kv_cache_pct",
        # TensorFold's native endpoint remains the LiteLLM target (:8890).
        # Recognize its gauges directly while the VM adapter supplies the
        # richer counter-derived throughput contract.
        "tensorfold_requests_inflight": "requests_running",
        "tensorfold_requests_stalled": "requests_waiting",
        "vllm:gpu_utilization": "gpu_util_pct",
        "llamacpp:predicted_tokens_seconds": "output_tok_s",
        "llamacpp:prompt_tokens_seconds": "input_tok_s",
        "llamacpp:requests_processing": "requests_running",
        "llamacpp:requests_deferred": "requests_waiting",
        "DCGM_FI_DEV_GPU_UTIL": "gpu_util_pct",
        "DCGM_FI_DEV_GPU_TEMP": "gpu_temp_c",
        "DCGM_FI_DEV_POWER_USAGE": "power_w",
    }
    additive = {"output_tok_s", "input_tok_s", "requests_running", "requests_waiting"}
    stable_activity = {
        "vllm:num_requests_running", "vllm:num_requests_waiting",
        "llamacpp:requests_processing", "llamacpp:requests_deferred",
    }
    out: dict[str, float] = {}
    for src, dst in aliases.items():
        if src not in vals:
            continue
        # The adapter keeps raw TensorFold samples in the response for
        # diagnostics while also emitting the stable vllm:* contract.  Do
        # not add the same activity gauge twice when both are present.
        if src.startswith("tensorfold") and dst in {"requests_running", "requests_waiting"} \
                and any(name in vals for name in stable_activity):
            continue
        value = vals[src] * (100 if dst == "kv_cache_pct" and vals[src] <= 1 else 1)
        # A site may expose llama.cpp and vLLM endpoints at the same time.
        # Their additive gauges must be combined; otherwise a zero-valued
        # llama.cpp alias later in this mapping hides active vLLM requests.
        if dst in additive and dst in out:
            out[dst] += value
        else:
            out[dst] = value
    out = {key: round(value, 2) for key, value in out.items()}
    out.update(_derive_metrics(vals))
    if out:
        out["runtime"] = "vllm" if any(k.startswith("vllm:") for k in vals) else \
            ("llamacpp" if any(k.startswith("llamacpp:") for k in vals) else \
             ("tensorfold" if any(k.startswith("tensorfold") for k in vals) else ""))
    return out


async def site_metrics(site: dict, deps: list[dict]) -> dict:
    """Best-effort Prometheus metrics for private deployments.

    Nodes may expose vLLM/TGI style metrics at ``/metrics``.  Collection is
    bounded and optional so an unavailable exporter never affects the dashboard.
    DCGM(GPU 温度/功耗/利用率)只经 VictoriaMetrics；内存/显存类指标当前
    exporter 不提供，前端按缺失渲染 —（issue #106 验收条款 3）。
    """
    bases = [str((d.get("litellm_params") or {}).get("api_base") or "")
             for d in deps if dep_of_site_row(d, site)]
    if site.get("transport", "wireguard") == "direct" and site.get("address"):
        bases.insert(0, str(site["address"]))
    # Several model deployments can share one upstream endpoint (for example
    # multiple model names on a single llama.cpp port).  Fetch each endpoint
    # once, then aggregate all distinct endpoints belonging to this site.  The
    # old first-success break made requests on a later deployment invisible in
    # the activity/queue tiles.
    seen_urls: set[str] = set()
    direct_vals: dict[str, float] = {}
    out: dict = {}
    for base in bases:
        url = base.rstrip("/")
        if url.endswith("/v1"):
            url = url[:-3]
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        try:
            async with httpx.AsyncClient(timeout=2, follow_redirects=False) as client:
                r = await client.get(url + "/metrics")
            if r.status_code != 200:
                continue
            vals = {}
            for line in r.text.splitlines():
                if line.startswith("#") or " " not in line:
                    continue
                name, raw = line.split(None, 1)
                try:
                    metric_name = name.split("{")[0]
                    # Prometheus samples may carry an inline comment.  Keep
                    # parsing tolerant so profile exporters can add HELP
                    # metadata without hiding the actual gauge value.
                    sample_value = raw.split("#", 1)[0].strip()
                    direct_vals[metric_name] = direct_vals.get(metric_name, 0.0) + float(sample_value)
                except ValueError:
                    continue
        except (httpx.HTTPError, ValueError):
            pass
    if direct_vals:
        out = _finish_metrics(direct_vals)
    # Use one source for each field when VM has it.  Mixing a low-latency direct
    # gauge with a VM sample makes a card internally inconsistent (for example
    # direct input=0 beside a non-zero VM output or activity count).  VM is also
    # the source used by the trend endpoint, so it is the canonical dashboard
    # snapshot; direct metrics remain the fallback for fields VM does not have.
    if VM_URL:
        vm_out = await vm_site_metrics(str(site.get("name") or "").strip())
        if vm_out:
            merged = dict(out or {})
            for key, value in vm_out.items():
                # A VM response containing only DCGM fields has no runtime
                # identity; preserve the direct exporter identity in that case.
                if key == "runtime" and not value:
                    continue
                merged[key] = value
            return merged
    return out or {}


async def vm_query_instant(query: str, timeout: float = 3) -> dict[str, float]:
    """一次 instant 查询，返回 {__name__: 跨序列均值}（DCGM 多 GPU / 双 vmagent 实例取均值）。"""
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.get(VM_URL.rstrip("/") + "/api/v1/query", params={"query": query})
    if r.status_code != 200:
        return {}
    result = (r.json().get("data") or {}).get("result") or []
    acc: dict[str, list[float]] = {}
    for s in result:
        name = str((s.get("metric") or {}).get("__name__") or "")
        try:
            acc.setdefault(name, []).append(float(s.get("value", [0, 0])[1]))
        except (TypeError, ValueError):
            continue
    return {k: sum(v) / len(v) for k, v in acc.items()}


def vm_site_matcher(site_name: str) -> str:
    """portal 站点名 → VM 标签匹配：约定 NODE_INSTANCE=<site>-llm，兼容裸站点名
    （gb10 双 DGX 共用 site=gb10、instance=gb10-head/gb10-worker）。
    站点名只允许 [A-Za-z0-9_-]（与 NAME_RE 同口径）；不做 re.escape——Go 正则
    （VictoriaMetrics）不认 \\- 这类转义，遇连字符会整条查询 400。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", site_name or ""):
        return '{__name__="__none__"}'
    return '{__name__=~"' + _VM_METRIC_RE + '",site=~"^{name}(-llm)?$"}'.replace("{name}", site_name)


async def vm_site_metrics(site_name: str) -> dict:
    if not site_name:
        return {}
    matcher = vm_site_matcher(site_name)
    try:
        vals = await vm_query_instant(matcher)
        if not vals:
            # 兜底：实例标签=站点名（如 instance="gb10-head" 的非 -llm 命名）
            vals = await vm_query_instant(
                '{__name__=~"' + _VM_METRIC_RE + '",instance=~"^{name}(-llm)?$"}'.replace("{name}", site_name))
        # 用计数器最近两个采样点的即时速率作为 VM 吞吐，避免 llama.cpp
        # 的滚动 gauge 在采集间隔内归零造成卡片和曲线看起来没有变化。
        if vals and "llamacpp:tokens_predicted_total" in vals:
            rate = await vm_query_instant(
                "sum(" + _TPS_RATE_FUNCTION + "(llamacpp:tokens_predicted_total" +
                matcher[matcher.index("{"):] + "[" + _TPS_RATE_WINDOW + "]))")
            if rate:
                vals["llamacpp:predicted_tokens_seconds"] = next(iter(rate.values()))
        if vals and "vllm:generation_tokens_total" in vals:
            rate = await vm_query_instant(
                "sum(" + _TPS_RATE_FUNCTION + "(vllm:generation_tokens_total" +
                matcher[matcher.index("{"):] + "[" + _TPS_RATE_WINDOW + "]))")
            if rate:
                vals["generation_tokens_per_second"] = next(iter(rate.values()))
        if vals and "llamacpp:prompt_tokens_total" in vals:
            rate_in = await vm_query_instant(
                "sum(" + _TPS_RATE_FUNCTION + "(llamacpp:prompt_tokens_total" +
                matcher[matcher.index("{"):] + "[" + _TPS_RATE_WINDOW + "]))")
            if rate_in:
                vals["llamacpp:prompt_tokens_seconds"] = next(iter(rate_in.values()))
        if vals and "vllm:prompt_tokens_total" in vals:
            rate_in = await vm_query_instant(
                "sum(" + _TPS_RATE_FUNCTION + "(vllm:prompt_tokens_total" +
                matcher[matcher.index("{"):] + "[" + _TPS_RATE_WINDOW + "]))")
            if rate_in:
                vals["prompt_tokens_per_second"] = next(iter(rate_in.values()))
        # During a profile rollout vmagent may contain the raw TensorFold
        # counters before the adapter has been refreshed.  Keep the same
        # low-latency rate fallback for that window so activity and throughput
        # do not disappear between the two deployments.
        raw_output_counter = next((name for name in (
            "tensorfold:generation_tokens_total",
            "tensorfold_health:completion_tokens_total") if name in vals), None)
        if raw_output_counter:
            rate = await vm_query_instant(
                "sum(" + _TPS_RATE_FUNCTION + "(" + raw_output_counter +
                matcher[matcher.index("{"):] + "[" + _TPS_RATE_WINDOW + "]))")
            if rate:
                vals["generation_tokens_per_second"] = next(iter(rate.values()))
        raw_prompt_counter = "tensorfold:prompt_tokens_total" if \
            "tensorfold:prompt_tokens_total" in vals else None
        if raw_prompt_counter:
            rate_in = await vm_query_instant(
                "sum(" + _TPS_RATE_FUNCTION + "(" + raw_prompt_counter +
                matcher[matcher.index("{"):] + "[" + _TPS_RATE_WINDOW + "]))")
            if rate_in:
                vals["prompt_tokens_per_second"] = next(iter(rate_in.values()))
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return {}
    return _finish_metrics(vals)


def _dep_port(dep: dict) -> int:
    """从 api_base（http://wg_ip:port/v1）解出端口；解析失败给 0。"""
    tail = str((dep.get("litellm_params") or {}).get("api_base") or "").rsplit(":", 1)[-1]
    digits = tail.split("/")[0]
    return int(digits) if digits.isdigit() else 0


def _site_models_from_deps(deps: list[dict]) -> list[dict]:
    """LiteLLM deployment → onboardd 登记簿口径的模型清单（[{name, port, upstream_model}]），
    供手动加/刷新/删后全量回写（权威数据在 LiteLLM，登记簿只求与之一致）。"""
    return [{"name": d.get("model_name"), "port": _dep_port(d),
             "upstream_model": str((d.get("litellm_params") or {}).get("model") or "")
                               .removeprefix("openai/")}
            for d in deps]


def _dep_params(src: dict, info: dict, *, model: str, api_base: str, tags) -> dict:
    """重建/新建 deployment 的 litellm_params，口径对齐 retag_site 与 onboardd confirm：
    api_key 按上游无鉴权；直通白名单必须带，否则一次重建就洗掉 issue #46 的直通配置。"""
    params = {"model": model, "api_base": api_base, "api_key": "none",
              "tags": sorted({t for t in tags if t != "default"}),
              "allowed_openai_params": PASS_THROUGH_OPENAI_PARAMS,
              "connect_timeout": src.get("connect_timeout", 5),
              "timeout": src.get("timeout", 600)}
    for lim in ("rpm", "tpm"):
        if src.get(lim) is not None:
            params[lim] = src[lim]
        elif info.get(lim) is not None:
            params[lim] = info[lim]
    return params


async def sync_onboard_models(site_name: str, models: list[dict]) -> None:
    await onboard("POST", "/onboard/admin/models", json={"site": site_name, "models": models})


# ---------------------------------------------------------------- 仪表盘 / 用量

def err_text(row: dict) -> str:
    md = row.get("metadata") or {}
    return str(row.get("exception") or md.get("error_str") or md.get("status_code") or "failure")[:160]


def key_last4(row: dict) -> str:
    ak = str(row.get("api_key") or "")
    return f"…{ak[-4:]}" if len(ak) >= 8 else (ak or "—")


def row_cached(row: dict) -> int:
    """缓存读取 token（vLLM/OpenAI：prompt_tokens_details.cached_tokens；Anthropic：cache_read_input_tokens）。"""
    uo = (row.get("metadata") or {}).get("usage_object") or {}
    ptd = uo.get("prompt_tokens_details") or {}
    return int(ptd.get("cached_tokens") or uo.get("cache_read_input_tokens") or 0)


def row_effort(row: dict) -> str:
    """请求实际携带的思考强度（group_routing 钩子注入，经 metadata.spend_logs_metadata
    落库——LiteLLM 1.96.2 写库白名单不含 requester_metadata；requester_metadata/顶层
    仅作形态兜底）。历史日志为空。"""
    md = row.get("metadata") or {}
    sl = md.get("spend_logs_metadata") or {}
    rm = md.get("requester_metadata") or {}
    return str(sl.get("effort") or rm.get("effort") or md.get("effort") or "")


async def api_overview(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    deps, sites, hs = await litellm_deployments(), await onboard_sites(), wg_handshakes()
    health = await direct_health(sites)
    metrics = await asyncio.gather(*(site_metrics(s, deps) for s in sites), return_exceptions=True)
    # KPI 使用本地只读账本聚合，避免每次刷新从 LiteLLM 下载约 17 MB 的全量 spend logs。
    # 账本暂不可用时保留旧回退路径，兼容迁移中的部署。
    filters = await _usage_dims(request)
    today, errors, usage_rows = [], [], []
    try:
        usage_start, usage_end = usage_window(1, today=True)
        totals, _buckets, usage_rows, errors = await usage_aggregate(usage_start, usage_end, 3600, filters)
        totals = {"requests": int(totals.get("requests", 0)),
                  "prompt_tokens": int(totals.get("prompt_tokens", 0)),
                  "completion_tokens": int(totals.get("completion_tokens", 0)),
                  "cached_tokens": int(totals.get("cached_tokens", 0)),
                  "errors": int(totals.get("failures", 0))}
    except Exception:
        logs = await fetch_logs()
        today = [r for r in logs_today_calendar(logs) if valid_usage_row(r)]
        totals = {"requests": len(today),
                  "prompt_tokens": sum(int(r.get("prompt_tokens") or 0) for r in today),
                  "completion_tokens": sum(int(r.get("completion_tokens") or 0) for r in today),
                  "cached_tokens": sum(row_cached(r) for r in today),
                  "errors": sum(1 for r in today if r.get("status") == "failure")}
    site_rows = []
    for s, metric in zip(sites, metrics):
        if not isinstance(metric, dict):
            metric = {}
        direct = s.get("transport", "wireguard") == "direct"
        ago = None if direct else hs.get(s.get("pubkey") or "", -1)
        n_deps = sum(1 for d in deps if dep_of_site_row(d, s))
        online = (s["status"] in ("active", "partial") and health.get(s["name"], False)) if direct else \
                 s["status"] in ("active", "partial") and 0 <= ago < HANDSHAKE_ONLINE
        status = "offline" if direct and s["status"] in ("active", "partial") and not online else \
                 "online" if online else s["status"]
        site_rows.append({"name": s["name"], "display_name": site_display_name(s["name"]),
                          "transport": "direct" if direct else "wireguard",
                          "address": s.get("address") if direct else None, "wg_ip": None if direct else s["wg_ip"], "handshake": ago,
                          "deployments": n_deps, "status": status, "metrics": metric})
    per_dep = {}
    dep_source = today or usage_rows
    for r in dep_source:
        if "requests" in r and "model" in r:
            k = (r.get("model") or "?", r.get("model") or "?")
            # usage_db rows are already grouped; retain the aggregate directly.
            per_dep[k] = {"requests": int(r.get("requests") or 0), "failures": int(r.get("failures") or 0)}
            continue
        k = (r.get("model_id") or r.get("api_base") or "?", r.get("model_group") or "?")
        agg = per_dep.setdefault(k, {"requests": 0, "failures": 0})
        agg["requests"] += 1
        agg["failures"] += 1 if r.get("status") == "failure" else 0
    dep_rows = []
    for d in deps:
        k = ((d.get("model_info") or {}).get("id") or "?", d.get("model_name") or "?")
        agg = per_dep.get(k) or per_dep.get((d.get("model_name") or "?", d.get("model_name") or "?"),
                                             {"requests": 0, "failures": 0})
        state = "无流量" if agg["requests"] == 0 else ("近期异常" if agg["failures"] > 0 else "健康")
        dep_rows.append({"model": d.get("model_name"),
                         "api_base": (d.get("litellm_params") or {}).get("api_base"),
                         "rpm": (d.get("model_info") or {}).get("rpm"),
                         "tpm": (d.get("model_info") or {}).get("tpm"),
                         "state": state, **agg})
    if errors:
        recent_errors = [{"time": iso_to_cst(str(r.get("startTime") or "")),
                          "key": key_last4({"api_key": r.get("api_key")}),
                          "model": r.get("model") or "?", "detail": r.get("detail") or "failure"}
                         for r in errors[:5]]
    else:
        failures = [r for r in today if r.get("status") == "failure"]
        recent_errors = [{"time": (r.get("startTime") or "")[:19], "key": key_last4(r),
                          "model": r.get("model_group") or r.get("model") or "?", "detail": err_text(r)}
                         for r in failures[-5:]][::-1]
    online_sites = sum(1 for x in site_rows if x["status"] == "online")
    healthy_deps = sum(1 for x in dep_rows if x["state"] == "健康")
    return JSONResponse({"version": PORTAL_VERSION, "build": PORTAL_BUILD,
                         "totals": totals,
                         "sites": {"online": online_sites, "total": len([s for s in sites if s["status"] != "revoked"]),
                                   "rows": site_rows},
                         "deployments": {"healthy": healthy_deps, "total": len(dep_rows), "rows": dep_rows},
                         "recent_errors": recent_errors,
                         "note": "近期错误仅覆盖已入账请求（鉴权失败不产生日志行）"})


async def api_metrics_query(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, Response):
        return sess
    query = request.query_params.get("query", "").strip()
    if not query or len(query) > 500 or any(x in query for x in ("{", "}", ";")):
        return jerr("invalid query", 400)
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            r = await client.get(VM_URL.rstrip("/") + "/api/v1/query", params={"query": query})
        if r.status_code != 200:
            return jerr("metrics unavailable", 502)
        body = r.json()
        return JSONResponse({"status": body.get("status"), "data": body.get("data", {})})
    except (httpx.HTTPError, ValueError):
        return jerr("metrics unavailable", 502)


# Keep the live one-hour view responsive to short inference bursts.  Longer
# windows stay coarser so a multi-node page does not request an oversized range.
_RANGE_HOURS = {1: 10, 6: 300, 24: 600, 168: 3600}  # 窗口小时 → 步长秒


async def api_metrics_range(request: Request) -> Response:
    """节点历史趋势（issue #106 总览/节点页折线）：白名单逻辑指标 + 站点标签闭环，
    中心 VM 不可达时返回 502，前端保留上一帧数据并显示 —。"""
    sess = await require(request)
    if isinstance(sess, Response):
        return sess
    metric = request.query_params.get("metric", "").strip()
    site = request.query_params.get("site", "").strip()[:120]
    try:
        hours = int(request.query_params.get("hours", "1"))
    except ValueError:
        return jerr("invalid hours", 400)
    if metric not in LOGICAL_RANGE_METRICS or not site:
        return jerr("invalid metric or site", 400)
    step = _RANGE_HOURS.get(hours)
    if not step:
        return jerr("hours must be one of 1/6/24/168", 400)
    end = int(time.time())
    start = end - hours * 3600
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            result = []
            matcher = vm_site_matcher(site)
            # Keep the same source priority as the live card.  Querying all
            # alternatives with PromQL `or` and averaging the returned series
            # blended llama.cpp and adapter samples when both profiles existed.
            for frag in LOGICAL_RANGE_METRICS[metric]:
                expr = frag.replace("{M}", matcher)
                r = await client.get(VM_URL.rstrip("/") + "/api/v1/query_range",
                                     params={"query": expr, "start": start,
                                             "end": end, "step": step})
                if r.status_code != 200:
                    return jerr("metrics unavailable", 502)
                candidate = (r.json().get("data") or {}).get("result") or []
                if any(s.get("values") for s in candidate):
                    result = candidate
                    break
    except (httpx.HTTPError, ValueError):
        return jerr("metrics unavailable", 502)
    # 跨实例多序列时按时间戳取均值；每个 query fragment 已在 VM 侧完成
    # 同一来源的聚合，因此不会把不同 profile 的值再混平均。
    by_ts: dict[int, list[float]] = {}
    for s in result:
        for ts, v in s.get("values") or []:
            try:
                by_ts.setdefault(int(ts), []).append(float(v))
            except (TypeError, ValueError):
                continue
    points = [[ts, round(sum(v) / len(v), 3)] for ts, v in sorted(by_ts.items())]
    return JSONResponse({"metric": metric, "site": site, "step": step, "points": points})


_ENDPOINT_OF = {
    "acompletion": "/v1/chat/completions", "completion": "/v1/chat/completions",
    "atext_completion": "/v1/completions", "text_completion": "/v1/completions",
    "aembedding": "/v1/embeddings", "aembeddings": "/v1/embeddings",
    "embedding": "/v1/embeddings", "embeddings": "/v1/embeddings",
}


def endpoint_of(row: dict) -> str:
    return _ENDPOINT_OF.get(str(row.get("call_type") or "").lower(),
                            "/" + str(row.get("call_type") or "other"))


def _bucket_plan(days: float, today: bool) -> tuple[datetime, int]:
    """返回 (窗口起点, 步长秒)。短窗口用分钟级桶，长窗口按天；标签由桶时间戳生成。"""
    now = datetime.now().astimezone()
    if today:
        start = datetime.now(_CST).replace(hour=0, minute=0, second=0, microsecond=0).astimezone()
        return start, 3600
    if days <= 0.13:
        step = 300
    elif days <= 0.75:
        step = 1800
    elif days <= 1.6:
        step = 3600
    else:
        step = 86400
    return now - timedelta(days=days), step


def _bucket_label(dt: datetime, step_s: int) -> str:
    dt = dt.astimezone(_CST)
    if step_s >= 86400:
        return dt.strftime("%m-%d")
    return dt.strftime("%H:%M" if step_s < 3600 else "%H:00")


async def api_usage(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        days = min(max(float(request.query_params.get("days", 1)), 0.02), 90)
    except ValueError:
        days = 1.0
    logs, keys = await fetch_logs(), await key_list_full()
    alias_of = {k.get("token"): k.get("key_alias") or "?" for k in keys}
    deleted_of = await usage_deleted_keys()
    node_filter = request.query_params.get("node", "").strip().lower()[:120]
    model_filter = request.query_params.get("model", "").strip()[:200]
    key_filter = request.query_params.get("key", "").strip().lower()[:200]
    node_models: dict[str, str] = {}
    if node_filter:
        for dep in await litellm_deployments():
            params = dep.get("litellm_params") or {}
            base = str(params.get("api_base") or "").lower()
            if node_filter in base:
                node_models[str(dep.get("model_name") or "")] = node_filter

    def ak_valid(ak: str) -> bool:
        # 只统计真实调用方：sha256 哈希（用户密钥）或 master 标识；失败鉴权的脏行（nope/invalid/None…）不入表
        return ak == "litellm_proxy_master_key" or (len(ak) == 64 and all(c in "0123456789abcdef" for c in ak))

    rows_map: dict[tuple, dict] = {}
    buckets: dict[str, dict] = {}          # 趋势图桶：小时(今天)/日期(多日)
    tft_sum, tft_n, dur_sum = 0, 0, 0
    filtered_logs = []
    for r in logs_since(logs, days):
        ak, model = str(r.get("api_key") or ""), r.get("model_group") or r.get("model") or "?"
        if not ak_valid(ak):
            continue
        api_base = str(r.get("api_base") or "").lower()
        alias = str(alias_of.get(ak) or "").lower()
        key_suffix = ak[-4:].lower()
        if model_filter and model != model_filter:
            continue
        if key_filter and key_filter not in alias and key_filter not in key_suffix and key_filter not in ak.lower():
            continue
        if node_filter and node_filter not in api_base and node_filter not in str(r.get("model_id") or "").lower() and model not in node_models:
            continue
        filtered_logs.append(r)
    for r in filtered_logs:
        agg = rows_map.setdefault((ak, model), {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0,
                                                "cached_tokens": 0, "duration_ms_sum": 0})
        agg["requests"] += 1
        agg["prompt_tokens"] += int(r.get("prompt_tokens") or 0)
        agg["completion_tokens"] += int(r.get("completion_tokens") or 0)
        cached = row_cached(r)
        agg["cached_tokens"] += cached
        dur = int(r.get("request_duration_ms") or 0)
        agg["duration_ms_sum"] += dur
        dur_sum += dur
        tft = row_tft_ms(r)
        if tft:
            tft_sum += tft
            tft_n += 1
        dt = _aware_dt(r.get("startTime") or "")
        if dt:
            bkey = dt.astimezone(_CST).strftime("%H:00" if days <= 1 else "%m-%d")
            b = buckets.setdefault(bkey, {"reqs": 0, "in": 0, "out": 0, "cache": 0, "tft_sum": 0, "tft_n": 0})
            b["reqs"] += 1
            b["in"] += int(r.get("prompt_tokens") or 0)
            b["out"] += int(r.get("completion_tokens") or 0)
            b["cache"] += cached
            if tft:
                b["tft_sum"] += tft
                b["tft_n"] += 1
    rows = [{"key": ak[-4:],
             "alias": key_label(ak, alias_of, deleted_of),
             "model": model,
             "total_tokens": a["prompt_tokens"] + a["completion_tokens"] + a["cached_tokens"],
             "avg_ms": round(a["duration_ms_sum"] / a["requests"]) if a["requests"] else 0, **a}
            for (ak, model), a in sorted(rows_map.items())]
    failures = [r for r in filtered_logs if r.get("status") == "failure"]
    errors = [{"time": iso_to_cst(r.get("startTime") or ""), "key": key_last4(r),
               "model": r.get("model_group") or r.get("model") or "?", "detail": err_text(r)}
              for r in failures[-10:]][::-1]
    per_key = {}
    for row in rows:
        agg = per_key.setdefault(row["alias"], 0)
        per_key[row["alias"]] = agg + row["requests"]
    t = {"requests": sum(r["requests"] for r in rows),
         "prompt_tokens": sum(r["prompt_tokens"] for r in rows),
         "completion_tokens": sum(r["completion_tokens"] for r in rows),
         "cached_tokens": sum(r["cached_tokens"] for r in rows)}
    t["total_tokens"] = t["prompt_tokens"] + t["completion_tokens"] + t["cached_tokens"]
    t["avg_tft"] = round(tft_sum / tft_n) if tft_n else 0
    t["avg_ms"] = round(dur_sum / t["requests"]) if t["requests"] else 0
    t["failures"] = len(failures)
    # 趋势桶（C 原型）：今天按 24 小时铺满，多日按日期铺满（空桶补零，前端直接画）
    if days <= 1:
        keys = [f"{h:02d}:00" for h in range(24)]
    else:
        base = datetime.now().astimezone(_CST)
        keys = [(base - timedelta(days=i)).strftime("%m-%d") for i in range(int(days) - 1, -1, -1)]
    hourly = []
    for k in keys:
        b = buckets.get(k) or {"reqs": 0, "in": 0, "out": 0, "cache": 0, "tft_sum": 0, "tft_n": 0}
        hourly.append({"label": k, "reqs": b["reqs"], "in": b["in"], "out": b["out"],
                       "cache": b["cache"], "avg_tft": round(b["tft_sum"] / b["tft_n"]) if b["tft_n"] else 0})
    return JSONResponse({"rows": rows, "errors": errors, "totals": t, "hourly": hourly,
                         "per_key": sorted(per_key.items(), key=lambda kv: -kv[1])})


async def api_usage_logs(request: Request) -> Response:
    """逐请求明细（US-P9 增补，参照 sub2api 日志视图）：时间/Key/模型/类型/token/延迟/状态，
    request_id + session_id 供排障。上限 500 行（/spend/logs 本身全量拉取，MVP 规模足够）。"""
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        days = min(max(float(request.query_params.get("days", 1)), 0.02), 90)
    except ValueError:
        days = 1.0
    logs, keys = await fetch_logs(), await key_list_full()
    alias_of = {k.get("token"): k.get("key_alias") or "?" for k in keys}
    deleted_of = await usage_deleted_keys()

    def ak_valid(ak: str) -> bool:
        return ak == "litellm_proxy_master_key" or (len(ak) == 64 and all(c in "0123456789abcdef" for c in ak))

    out = []
    for r in logs_since(logs, days):
        ak = str(r.get("api_key") or "")
        if not ak_valid(ak):
            continue
        failed = r.get("status") == "failure"
        tft = row_tft_ms(r)
        out.append({
            "ts": iso_to_cst(r.get("startTime") or ""),
            "alias": key_label(ak, alias_of, deleted_of),
            "key": key_last4(r),
            "model": r.get("model_group") or r.get("model") or "?",
            "call_type": r.get("call_type") or "",
            "effort": row_effort(r),
            "prompt_tokens": int(r.get("prompt_tokens") or 0),
            "completion_tokens": int(r.get("completion_tokens") or 0),
            "cached_tokens": row_cached(r),
            "tft_ms": tft,
            "duration_ms": int(r.get("request_duration_ms") or 0),
            "status": "failure" if failed else "ok",
            "request_id": r.get("request_id") or "",
            "session_id": r.get("session_id") or "",
            # use_x_forwarded_for 时可能为 "client, proxy1, …" 链，取首跳
            "ip": str(r.get("requester_ip_address") or "").split(",")[0].strip(),
            "error": err_text(r) if failed else "",
        })
    out.sort(key=lambda r: r["ts"], reverse=True)
    return JSONResponse({"logs": out[:500], "count": len(out)})


# ---------------------------------------------------------------- 站点

async def api_sites(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    sites, hs, deps = await onboard_sites(), wg_handshakes(), await litellm_deployments()
    health = await direct_health(sites)
    rows = []
    for s in sites:
        direct = s.get("transport", "wireguard") == "direct"
        site_deps = [d for d in deps if dep_of_site_row(d, s)]
        tags = sorted({t for d in site_deps for t in dep_tags(d)}) if site_deps else \
               sorted({g for g in s["groups"] if g != "default"})
        ago = None if direct else hs.get(s.get("pubkey") or "", -1)
        online = (s["status"] in ("active", "partial") and health.get(s["name"], False) if direct else
                  s["status"] in ("active", "partial") and 0 <= ago < HANDSHAKE_ONLINE)
        rows.append({
            "name": s["name"], "display_name": site_display_name(s["name"]),
            "transport": "direct" if direct else "wireguard",
            "address": s.get("address") if direct else None,
            "pubkey": "-" if direct else (s.get("pubkey") or "")[:10] + "…=",
            "wg_ip": None if direct else s.get("wg_ip"), "handshake": ago,
            "models": sorted({d.get("model_name") for d in site_deps}),
            "deps": [{"name": d.get("model_name"), "port": _dep_port(d),
                      "upstream": str((d.get("litellm_params") or {}).get("model") or "")
                                  .removeprefix("openai/")}
                     for d in site_deps],
            # 站点已知端口（deployment ∪ onboardd 登记簿）：前端「添加模型」的端口
            # 下拉用——手打端口易错（api_base 拼错即静默不可用），只允许选或显式自定义
            "known_ports": sorted({p for p in ({_dep_port(d) for d in site_deps} |
                                               {m.get("port") for m in s["models"]
                                                if isinstance(m, dict)})
                                   if isinstance(p, int) and p > 0}),
            "groups": tags,
            "status": "offline" if direct and s["status"] in ("active", "partial") and not online else s["status"],
            "latest_probe": s.get("latest_probe"),
            "online": online,
            "created_at": s.get("created_at"),
        })
    return JSONResponse({"sites": rows})


async def api_sites_token(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        site = body["site"]
        models = [{"name": m["name"], "port": int(m["port"]), "upstream_model": m.get("upstream_model")}
                  for m in body["models"]]
        groups = body.get("groups") or ["default"]
    except (ValueError, KeyError, TypeError):
        return jerr("bad request: expect {site, models:[{name,port}], groups?}", 400)
    if not NAME_RE.fullmatch(site or ""):
        return jerr("bad site name ([a-zA-Z0-9_-]{1,32})", 400)
    if not models or not all(MODEL_RE.fullmatch(m["name"] or "") and 1 <= m["port"] <= 65535 for m in models):
        return jerr("bad models (name + port required)", 400)
    bad = [g for g in groups if not GROUP_RE.fullmatch(g or "")]
    if bad:
        return jerr(f"bad group names: {bad}", 400)
    try:
        r = await onboard("POST", "/onboard/admin/tokens", json={"site": site, "models": models, "groups": groups})
    except httpx.HTTPError as exc:
        return jerr(f"onboardd unreachable: {exc}", 502)
    return JSONResponse(r.json(), status_code=r.status_code)


async def api_sites_direct(request: Request) -> Response:
    """Create a Direct site atomically from the console's point of view.

    Probe first; adopt exact api_base + model identity matches; on a later
    failure delete only deployments created by this request, never an adopted
    deployment.  Registry persistence happens last.
    """
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        site, address = body["site"], direct_address(body["address"])
        selected = body["models"]
        groups = body.get("groups") or ["default"]
    except (KeyError, TypeError, ValueError) as exc:
        return jerr(f"bad direct site: {exc}", 400)
    if not NAME_RE.fullmatch(site or "") or not isinstance(selected, list) or not selected:
        return jerr("bad direct site name or models", 400)
    if any(not isinstance(m, dict) or not MODEL_RE.fullmatch(m.get("name") or "") or
           not MODEL_RE.fullmatch(m.get("upstream_model") or "") for m in selected):
        return jerr("bad direct models", 400)
    if len({(m["name"], m["upstream_model"]) for m in selected}) != len(selected):
        return jerr("duplicate direct model selection", 400)
    if any(not GROUP_RE.fullmatch(g or "") for g in groups):
        return jerr("bad group names", 400)
    registered = await onboard_sites()
    if any(s.get("transport", "wireguard") == "direct" and
           str(s.get("address") or "").rstrip("/") == address and
           s.get("status") != "revoked" for s in registered):
        return jerr("direct address is already managed by another site", 409)
    direct_site = {"transport": "direct", "address": address}
    probe, perr = await fetch_upstream_models(direct_site, 0)
    available = {m["id"] for m in probe}
    if perr:
        return jerr(perr, 502)
    if any(m["upstream_model"] not in available for m in selected):
        return jerr("selected model is not returned by upstream /v1/models", 400)
    deps = await litellm_deployments()
    existing_ids = {(d.get("model_info") or {}).get("id") for d in deps}
    created = []
    tags = [g for g in groups if g != "default"]
    try:
        for model in selected:
            exact = [d for d in deps if d.get("model_name") == model["name"] and
                     str((d.get("litellm_params") or {}).get("model") or "").removeprefix("openai/") == model["upstream_model"] and
                     str((d.get("litellm_params") or {}).get("api_base") or "").rstrip("/") == address]
            if exact:
                continue
            params = _dep_params({}, {}, model=f"openai/{model['upstream_model']}", api_base=address, tags=tags)
            code, result = await ll_json("POST", "/model/new", json={"model_name": model["name"], "litellm_params": params})
            if code != 200:
                raise RuntimeError(str(result)[:200])
            ident = (result.get("model_info") or {}).get("id") if isinstance(result, dict) else None
            if not ident:
                # Defensive fallback for a malformed success response: only
                # select IDs absent before this request, so cleanup cannot
                # remove an adopted/pre-existing route.
                after = await litellm_deployments()
                ident = next(((d.get("model_info") or {}).get("id") for d in after
                              if (d.get("model_info") or {}).get("id") not in existing_ids and
                              d.get("model_name") == model["name"] and
                              str((d.get("litellm_params") or {}).get("api_base") or "").rstrip("/") == address), None)
            if not ident:
                raise RuntimeError("LiteLLM did not return deployment id")
            created.append(ident)
        port = urlsplit(address).port or (443 if address.startswith("https:") else 80)
        registry_models = [{"name": m["name"], "port": port, "upstream_model": m["upstream_model"]} for m in selected]
        r = await onboard("POST", "/onboard/admin/direct", json={"site": site, "address": address,
                          "models": registry_models, "groups": groups})
        if r.status_code != 200:
            try:
                detail = r.json().get("error")
            except ValueError:
                detail = r.text
            raise RuntimeError(detail or "site registry rejected request")
    except (httpx.HTTPError, RuntimeError) as exc:
        for ident in created:
            await ll_json("POST", "/model/delete", json={"id": ident})
        return jerr(f"direct site creation failed: {exc}", 502)
    return JSONResponse({"ok": True, "site": site, "address": address, "adopted": len(selected) - len(created)})


async def api_sites_direct_probe(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        address = direct_address((await request.json())["address"])
    except (KeyError, TypeError, ValueError) as exc:
        return jerr(f"bad direct address: {exc}", 400)
    models, error = await fetch_upstream_models({"transport": "direct", "address": address}, 0)
    if error:
        return jerr(error, 502)
    return JSONResponse({"address": address, "models": models})


async def _usage_days(request: Request) -> float:
    """时间窗（天）。支持小数窗口（1h=1/24）；today 参数切换上海日历日语义。"""
    try:
        days = min(max(float(request.query_params.get("days", "1")), 0.005), 90)
    except ValueError:
        days = 1.0
    return days


async def usage_aliases() -> dict[str, str]:
    global _usage_alias_cache
    exp, cached = _usage_alias_cache
    if exp > time.monotonic():
        return cached
    aliases = {k.get("token"): k.get("key_alias") or "?" for k in await key_list_full()}
    _usage_alias_cache = (time.monotonic() + USAGE_KEY_CACHE_TTL, aliases)
    return aliases


async def usage_deleted_keys() -> dict[str, str]:
    """已删除 Key 哈希 → 别名（缓存同 usage_aliases）；查库失败时返回空表，标签退化为「无效密钥」。"""
    global _usage_deleted_cache
    exp, cached = _usage_deleted_cache
    if exp > time.monotonic():
        return cached
    try:
        deleted = await usage_deleted_keys_db()
    except Exception:
        deleted = cached
    _usage_deleted_cache = (time.monotonic() + USAGE_KEY_CACHE_TTL, deleted)
    return deleted


def key_label(ak: str, aliases: dict, deleted: dict) -> str:
    """用量/明细里一把 Key 的显示名：有效 Key 用别名；master key；真删过的「已删除密钥（别名）」；
    其余（从未签发过、如公网扫描器撞库用的外部 Key）显示「无效密钥」——不再一律误标成「已删除密钥」。"""
    if aliases.get(ak):
        return aliases[ak]
    if ak == "litellm_proxy_master_key":
        return "管理员（master key）"
    if ak in deleted:
        return f"已删除密钥（{deleted[ak]}）" if deleted[ak] else "已删除密钥"
    return "无效密钥"


async def _usage_key_meta() -> tuple[dict[str, str], dict[str, list[str]]]:
    """(token→分组, 分组→token 列表)。分组在 Key metadata（LiteLLM 建键时写入）。"""
    keys = await key_list_full()
    group_of: dict[str, str] = {}
    by_group: dict[str, list[str]] = {}
    for k in keys:
        token = k.get("token") or ""
        group = str((k.get("metadata") or {}).get("group") or "default")
        group_of[token] = group
        by_group.setdefault(group, []).append(token)
    return group_of, by_group


async def _usage_dims(request: Request) -> dict:
    """用量页/明细页的公共维度解析：SQL 过滤参数。
    节点=部署关联解析（与 PR #104 /usage 口径一致）；分组=Key metadata。"""
    filters: dict = {}
    model = request.query_params.get("model", "").strip()[:200]
    if model and model != "all":
        filters["model"] = model
    node = request.query_params.get("node", "").strip()[:120]
    if node and node != "all":
        sites, deps = await onboard_sites(), await litellm_deployments()
        target = next((s for s in sites if s["name"].lower() == node.lower()), None)
        if target is None:
            filters["api_bases"] = ["\x00不可能匹配"]      # 未知站点 → 空结果集而非全量
        else:
            api_bases = [str((d.get("litellm_params") or {}).get("api_base") or "")
                         for d in deps if dep_of_site_row(d, target)]
            if target.get("transport", "wireguard") == "direct" and target.get("address"):
                api_bases.append(str(target["address"]))
            filters["api_bases"] = api_bases or ["\x00不可能匹配"]
    endpoint = request.query_params.get("endpoint", "").strip()[:60]
    call_types = [ct for ct, ep in _ENDPOINT_OF.items() if ep == endpoint]
    if endpoint and endpoint != "all" and call_types:
        filters["call_types"] = call_types
    group = request.query_params.get("group", "").strip()[:80]
    if group and group != "all":
        _, by_group = await _usage_key_meta()
        filters["api_keys"] = by_group.get(group) or ["\x00不可能匹配"]
    key = request.query_params.get("key", "").strip().lower()
    if key and key != "all":
        filters["key_suffix"] = key[-4:]
    return filters


async def _usage_node_map() -> dict[str, str]:
    """api_base → 站点名（行级标注节点/端点维度用）。"""
    sites, deps = await onboard_sites(), await litellm_deployments()
    base_to_site: dict[str, str] = {}
    for s in sites:
        for dep in deps:
            if dep_of_site_row(dep, s):
                base_to_site[str((dep.get("litellm_params") or {}).get("api_base") or "")] = s["name"]
        if s.get("transport", "wireguard") == "direct" and s.get("address"):
            base_to_site[str(s["address"])] = s["name"]
    return base_to_site


async def api_usage(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse): return sess
    days = await _usage_days(request)
    today = request.query_params.get("today", "") in ("1", "true")
    filters = await _usage_dims(request)
    # 趋势桶步长随窗口自适应（issue #106：15m→1min、1h→5min、6h→30min、24h/今天→1h、7d→天）；
    # gran=hour|day 显式覆盖（用量页粒度切换）
    gran = request.query_params.get("gran", "").strip()[:10]
    if gran == "hour":
        step = 3600
    elif gran == "day":
        step = 86400
    elif today:
        step = 3600
    elif days <= 0.02:
        step = 60
    elif days <= 0.13:
        step = 300
    elif days <= 0.75:
        step = 1800
    elif days <= 1.6:
        step = 3600
    else:
        step = 86400
    start, end = usage_window(days, today=today)
    try:
        totals, buckets, rows, errors = await usage_aggregate(start, end, step, filters)
    except Exception as exc:
        return jerr(f"usage database unavailable: {exc}", 502)
    aliases, deleted = await usage_aliases(), await usage_deleted_keys()
    group_of, _ = await _usage_key_meta()
    base_to_site = await _usage_node_map()

    def alias(k): return key_label(k, aliases, deleted)
    def node_of(base): return base_to_site.get(str(base or ""), "未知节点")
    out, per_key = [], {}
    for r in rows:
        api_key = r.pop("api_key")
        r["key"], r["alias"] = str(api_key)[-4:], alias(api_key)
        r["group"] = group_of.get(api_key, "default")
        r["node"] = node_of(r.pop("api_base"))
        r["endpoint"] = _ENDPOINT_OF.get(str(r.pop("call_type") or "").lower(), "/v1/other")
        r["total_tokens"] = r["prompt_tokens"] + r["completion_tokens"] + r["cached_tokens"]
        per_key[r["alias"]] = per_key.get(r["alias"], 0) + r["requests"]; out.append(r)
    # 趋势桶：从窗口起点按步长铺满（空桶补零，前端直接画）。键必须与
    # usage_db._epoch_floor 同一网格：UTC epoch 对步长取整（+28800 使日桶
    # 对齐上海日界）。滚动窗口（1h/24h）起点不在整点，不能直接用起点累加，
    # 否则键落在 :51 之类而 SQL 桶在 :00，全部 miss 渲染成 0。
    def bucket_key(v):
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    by_label = {bucket_key(x["b"]): x for x in buckets}
    start_local = datetime.fromisoformat(str(start)).replace(tzinfo=timezone.utc).astimezone()
    now_local = datetime.now().astimezone()
    step = int(step)
    # 日历日语义（today=1 或 days=1）铺满全天（空桶补零），与旧契约一致
    fill_until = int(now_local.timestamp())
    if today or abs(days - 1.0) < 1e-9:
        fill_until = int(start_local.timestamp()) + 86400 - step
    cur = int(start_local.timestamp())
    cur -= (cur + 28800) % step
    hourly = []
    while cur <= fill_until:
        utc_dt = datetime.fromtimestamp(cur, timezone.utc)
        label = utc_dt.astimezone(_CST).strftime("%m-%d" if step >= 86400 else ("%H:%M" if step < 3600 else "%H:00"))
        x = by_label.get(utc_dt.strftime("%Y-%m-%d %H:%M:%S")) or {}
        hourly.append({"label": label, "reqs": x.get("reqs", 0), "in": x.get("in", 0),
                       "out": x.get("out", 0), "cache": x.get("cache", 0), "avg_tft": x.get("avg_tft", 0)})
        cur += step
    return JSONResponse({"totals": totals, "rows": out, "per_key": sorted(per_key.items(), key=lambda x:-x[1]),
      "hourly": hourly,
      "errors": [{"time": iso_to_cst(str(x["startTime"])),"key":key_last4({"api_key":x["api_key"]}),"model":x["model"],"detail":x["detail"]} for x in errors]})

async def api_usage_logs(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse): return sess
    # 新用量页单次拉全量（上限 2000，客户端过滤/分页/导出）；旧明细表仍走游标分页（limit≤50）
    try: limit = min(max(int(request.query_params.get("limit", "20")), 1), 2000)
    except ValueError: limit = 20
    key_suffix = request.query_params.get("key", "")
    if key_suffix and key_suffix != "all":
        key_suffix = key_suffix[-4:]
    else:
        key_suffix = ""
    if len(key_suffix) not in (0, 4):
        key_suffix = ""
    model = request.query_params.get("model", "")[:200]
    if model == "all":
        model = ""
    status = request.query_params.get("status", "")[:10]
    q = request.query_params.get("q", "")[:200]
    from_s, to_s = request.query_params.get("from", "")[:32], request.query_params.get("to", "")[:32]
    range_from = _aware_dt(from_s) if from_s else None
    range_to = _aware_dt(to_s) if to_s else None
    filters = await _usage_dims(request)
    try:
        rows, next_cursor = await usage_logs(
            await _usage_days(request), request.query_params.get("cursor", ""), limit,
            key_suffix=key_suffix, model=model, filters=filters, status=status, q=q,
            range_from=range_from, range_to=range_to)
    except Exception as exc: return jerr(f"usage database unavailable: {exc}", 502)
    aliases, deleted = await usage_aliases(), await usage_deleted_keys()
    group_of, _ = await _usage_key_meta()
    base_to_site = await _usage_node_map()
    for r in rows:
        ak=r.pop("api_key")
        node = base_to_site.get(str(r.pop("api_base") or ""), "未知节点")
        endpoint = _ENDPOINT_OF.get(str(r.pop("call_type") or "").lower(), "/v1/other")
        r["ts"]=iso_to_cst(str(r.pop("startTime"))); r["key"]=key_last4({"api_key":ak})
        r["alias"]=key_label(ak, aliases, deleted)
        r["group"]=group_of.get(ak, "default"); r["node"]=node; r["endpoint"]=endpoint
        r["status"]="failure" if r["status"]=="failure" else "ok"
    return JSONResponse({"logs": rows[:2000], "count": len(rows),
                         "next_cursor": next_cursor, "has_more": bool(next_cursor)})


# ---------------------------------------------------------------- 对话监控（#130）

async def api_live_requests(request: Request) -> Response:
    sess = await require(request, role="admin")
    if isinstance(sess, JSONResponse):
        return sess
    snapshot = await asyncio.to_thread(read_snapshot, LIVE_REQUESTS_DB)
    await _request_key_metadata(snapshot["requests"] + snapshot["stale_requests"])
    snapshot["coverage"] = "compat_only"
    return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})


async def _request_key_metadata(rows: list[dict], keys: dict | None = None) -> None:
    if keys is None:
        keys = {row["key_hash"]: row for row in (key_row(k) for k in await key_list_full())}
    for row in rows:
        kh = row.pop("key_hash", "")
        key = keys.get(kh, {})
        row["key_ref"] = "#" + kh[:12] if kh else "未提供 Key"
        row["alias"] = key.get("alias", "未识别 / 鉴权未确认")
        row["group"] = key.get("group", "未知")


async def api_request_history(request: Request) -> Response:
    sess = await require(request, role="admin")
    if isinstance(sess, JSONResponse):
        return sess
    params = request.query_params
    search, cursor, outcome = params.get("q", "").strip(), params.get("cursor", ""), params.get("outcome", "")
    models = params.getlist("model") if "model" in params else None
    try:
        limit = int(params.get("limit", "50"))
        if not 1 <= limit <= 200 or len(search) > 200 or len(cursor) > 256:
            raise ValueError()
        if models is not None and (len(models) > 200 or any(len(m) > 200 for m in models)):
            raise ValueError()
        if outcome not in {"", "completed", "failed", "cancelled", "disconnected", "interrupted", "unknown"}:
            raise ValueError()
        keys = {row["key_hash"]: row for row in (key_row(k) for k in await key_list_full())}
        hashes = [kh for kh, key in keys.items() if search.lower() in
                  (str(key.get("alias", "")) + " " + str(key.get("group", "")) + " #" + kh[:12]).lower()] if search else []
        data = await asyncio.to_thread(read_history, LIVE_REQUESTS_DB, limit=limit, cursor=cursor,
                                       search=search, outcome=outcome, models=models, key_hashes=hashes)
    except ValueError:
        return jerr("历史筛选参数无效", 400)
    await _request_key_metadata(data["records"], keys)
    data["coverage"] = "compat_only"
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


async def api_request_detail(request: Request) -> Response:
    sess = await require(request, role="admin")
    if isinstance(sess, JSONResponse):
        return sess
    rid = request.query_params.get("request_id", "")
    if not re.fullmatch(r"live_[0-9a-f]{32}", rid):
        return jerr("请求 ID 无效", 400)
    snapshot = await asyncio.to_thread(read_snapshot, LIVE_REQUESTS_DB)
    row = next((r for r in snapshot["requests"] if r["request_id"] == rid), None)
    if row is None:
        history = await asyncio.to_thread(read_history, LIVE_REQUESTS_DB, request_id=rid, limit=1)
        row = next(iter(history["records"]), None)
    if row is None:
        row = next((r for r in snapshot["stale_requests"] if r["request_id"] == rid), None)
        if row is not None:
            row["outcome"] = "unknown"
    if row is None:
        return jerr("尚未找到该请求，或记录已超出保留范围", 404)
    await _request_key_metadata([row])
    return JSONResponse({"record": row}, headers={"Cache-Control": "no-store"})


_QUEUE_METRICS = {
    "running": ("vllm:num_requests_running", "tensorfold:requests_running", "tensorfold:num_requests_running",
                "tensorfold_requests_running", "tensorfold_requests_inflight", "llamacpp:requests_processing"),
    "waiting": ("vllm:num_requests_waiting", "tensorfold:requests_waiting", "tensorfold:num_requests_waiting",
                "tensorfold_requests_waiting", "tensorfold_requests_stalled", "llamacpp:requests_deferred"),
}


def queue_gauges(raw: str) -> dict:
    values: dict[str, float] = {}
    for line in raw.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].split("{")[0]
        if name not in {n for names in _QUEUE_METRICS.values() for n in names}:
            continue
        try:
            value = float(parts[1])
        except ValueError:
            continue
        if math.isfinite(value) and value >= 0:
            values[name] = values.get(name, 0) + value
    # The exporter can emit several aliases of the same gauge. Choose one
    # family per endpoint, summing label series only within that metric.
    return {field: next((values[n] for n in names if n in values), None)
            for field, names in _QUEUE_METRICS.items()}


async def api_request_backends(request: Request) -> Response:
    sess = await require(request, role="admin")
    if isinstance(sess, JSONResponse):
        return sess
    # Unlike historic dashboards, never substitute a stale VM sample for a
    # live observation here. Deduplicate model aliases by actual endpoint.
    code, body = await ll_json("GET", "/model/info")
    if code != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), list):
        return jerr("无法读取模型部署，请稍后刷新", 503)
    try:
        response = await onboard("GET", "/onboard/admin/list")
        registry = response.json()
        if response.status_code != 200 or not isinstance(registry, dict) or not isinstance(registry.get("sites"), list):
            return jerr("无法读取站点登记，请稍后刷新", 503)
        sites = registry["sites"]
    except (httpx.HTTPError, ValueError):
        return jerr("无法读取站点登记，请稍后刷新", 503)
    endpoints: dict[str, dict] = {}
    for dep in body.get("data", []):
        base = str((dep.get("litellm_params") or {}).get("api_base") or "").rstrip("/")
        try:
            canonical = direct_address(base)
        except ValueError:
            continue
        registered = [site for site in sites if dep_of_site_row(dep, site)]
        registered = [site for site in registered if site.get("transport", "wireguard") != "direct"
                      or direct_address(site.get("address")) == canonical]
        if not registered:
            continue
        base = canonical.removesuffix("/v1")
        entry = endpoints.setdefault(base, {"endpoint": base, "models": [], "sites": []})
        model = str(dep.get("model_name") or "")
        if model not in entry["models"]:
            entry["models"].append(model)
        for site in registered:
            if site["name"] not in entry["sites"]:
                entry["sites"].append(site["name"])

    gate = asyncio.Semaphore(8)

    async def collect(base: str, entry: dict) -> dict:
        async with gate:
            try:
                async with httpx.AsyncClient(timeout=2, follow_redirects=False) as client:
                    response = await client.get(base + "/metrics")
                gauges = queue_gauges(response.text) if response.status_code == 200 else {}
                ok = any(gauges.get(k) is not None for k in ("running", "waiting"))
                return {**entry, "running": gauges.get("running"), "waiting": gauges.get("waiting"),
                        "available": ok, "observed_at": time.time() if ok else None}
            except httpx.HTTPError:
                return {**entry, "running": None, "waiting": None, "available": False, "observed_at": None}
    rows = await asyncio.gather(*(collect(base, entry) for base, entry in endpoints.items()))
    return JSONResponse({"backends": rows, "observed_at": time.time()}, headers={"Cache-Control": "no-store"})

async def _monitor_require(request: Request) -> dict | JSONResponse:
    sess = await require(request, role="admin")
    if isinstance(sess, JSONResponse):
        return sess
    if request.method in ("PUT", "PATCH") and request.headers.get("x-requested-with") != "XMLHttpRequest":
        return jerr("missing X-Requested-With", 403)
    return sess


async def api_conversation_monitor_policy(request: Request) -> Response:
    sess = await _monitor_require(request)
    if isinstance(sess, JSONResponse):
        return sess
    if request.method == "GET":
        return JSONResponse(MONITOR.policy())
    try:
        body = await request.json()
        policy = await MONITOR.update_policy(
            mode=body.get("mode", "off"), keys=body.get("keys", []),
            ttl_days=body.get("ttl_days", 14), capacity=body.get("capacity", 50_000))
    except (ValueError, TypeError, AttributeError) as exc:
        return jerr(str(exc) or "bad policy", 400)
    except Exception:
        return jerr("conversation monitor unavailable", 503)
    return JSONResponse(policy)


async def api_context_optimization_policy(request: Request) -> Response:
    sess = await _monitor_require(request)
    if isinstance(sess, JSONResponse):
        return sess
    if request.method == "GET":
        return JSONResponse(MONITOR.context_optimization_policy())
    try:
        body = await request.json()
        policy = await MONITOR.update_context_optimization_policy(
            mode=body.get("mode", "off"), keys=body.get("keys", []),
            max_tool_result_bytes=body.get("max_tool_result_bytes", 8192),
            repeat_min_lines=body.get("repeat_min_lines", 2),
            head_bytes=body.get("head_bytes", 4096),
            tail_bytes=body.get("tail_bytes", 4096),
            image_limits=body.get("image_limits"),
            image_keep_last=body.get("image_keep_last"),
            image_guard=body.get("image_guard"))
    except (ValueError, TypeError, AttributeError) as exc:
        return jerr(str(exc) or "bad context optimization policy", 400)
    except Exception:
        return jerr("context optimization unavailable", 503)
    return JSONResponse(policy)


async def api_conversation_monitor_summary(request: Request) -> Response:
    sess = await _monitor_require(request)
    if isinstance(sess, JSONResponse):
        return sess
    return JSONResponse(await MONITOR.summary())


async def api_conversation_monitor_records(request: Request) -> Response:
    sess = await _monitor_require(request)
    if isinstance(sess, JSONResponse):
        return sess
    query = request.query_params
    try:
        result = await MONITOR.list_records(
            limit=query.get("limit", "50"), cursor=query.get("cursor", ""),
            key=query.get("key", ""), model=query.get("model", ""),
            protocol=query.get("protocol", ""), status=query.get("status", ""),
            from_ts=_monitor_query_time(query.get("from", "")),
            to_ts=_monitor_query_time(query.get("to", "")))
    except (ValueError, TypeError):
        return jerr("bad records query", 400)
    if result.get("error"):
        return jerr(result["error"], 400)
    return JSONResponse(result)


async def api_conversation_monitor_detail(request: Request) -> Response:
    sess = await _monitor_require(request)
    if isinstance(sess, JSONResponse):
        return sess
    detail = await MONITOR.detail(request.path_params.get("request_id", ""))
    return JSONResponse(detail) if detail is not None else jerr("record not found", 404)


async def api_conversation_monitor_stream(request: Request) -> Response:
    sess = await _monitor_require(request)
    if isinstance(sess, JSONResponse):
        return sess
    return StreamingResponse(
        MONITOR.sse(request.headers.get("last-event-id", "") or request.query_params.get("last_event_id", "")),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _monitor_query_time(value: str) -> float | None:
    if not value:
        return None
    parsed = _aware_dt(value)
    return parsed.timestamp() if parsed else None

async def api_sites_revoke(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        site = (await request.json())["site"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {site}", 400)
    try:
        r = await onboard("POST", "/onboard/admin/revoke", json={"site": site})
    except httpx.HTTPError as exc:
        return jerr(f"onboardd unreachable: {exc}", 502)
    return JSONResponse(r.json(), status_code=r.status_code)


async def api_sites_groups(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        site, groups = body["site"], body["groups"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {site, groups:[]}", 400)
    sites = await onboard_sites()
    row = next((s for s in sites if s["name"] == site), None)
    if row is None:
        return jerr(f"unknown site {site}", 404)
    if row["status"] == "revoked":
        return jerr("site revoked", 400)
    bad = [g for g in groups if g != "default" and not GROUP_RE.fullmatch(g or "")]
    if bad:
        return jerr(f"bad group names: {bad}", 400)
    errors = await retag_site(row, [g for g in groups if g != "default"])
    if errors:
        return jerr("; ".join(errors), 502)
    await sync_onboard_group(site, [g for g in groups if g != "default"])
    return JSONResponse({"ok": True, "site": site, "groups": [g for g in groups if g != "default"]})


async def _site_row_or_error(site: str) -> tuple[dict | None, JSONResponse | None]:
    """按名取 onboardd 登记的站点行；未知 404、已吊销 400（与 /sites/groups 同判）。"""
    sites = await onboard_sites()
    row = next((s for s in sites if s["name"] == site), None)
    if row is None:
        return None, jerr(f"unknown site {site}", 404)
    if row["status"] == "revoked":
        return None, jerr("site revoked", 400)
    return row, None


async def api_sites_probe(request: Request) -> Response:
    """探测站点某端口上游的 /v1/models，返回可用 model id（表单自动填充 / 刷新前预览用）。"""
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    site = request.query_params.get("site", "")
    try:
        port = int(request.query_params.get("port", ""))
    except ValueError:
        return jerr("bad port", 400)
    if not 1 <= port <= 65535:
        return jerr("bad port", 400)
    row, err = await _site_row_or_error(site)
    if err:
        return err
    models, perr = await fetch_upstream_models(row, port)
    if perr:
        return jerr(perr, 502)
    if row.get("transport", "wireguard") == "direct":
        await onboard("POST", "/onboard/admin/probe", json={"site": site})
    return JSONResponse({"site": site, "port": port,
                         "api_base": site_api_base(row, port), "models": models})


async def api_sites_models(request: Request) -> Response:
    """手动向已注册站点添加模型（不经 install.sh 流程，典型场景：站点上新了一个模型）。
    payload 与 onboardd confirm 同口径；分组沿站点现状（deployment tags ∪ 登记簿分组）。"""
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        site, name, port = body["site"], body["name"], int(body["port"])
        upstream = (body.get("upstream_model") or "").strip() or None
    except (ValueError, KeyError, TypeError):
        return jerr("bad request: expect {site, name, port, upstream_model?}", 400)
    if not MODEL_RE.fullmatch(name or ""):
        return jerr("bad model name ([a-zA-Z0-9_.-]{1,64})", 400)
    if upstream is not None and not MODEL_RE.fullmatch(upstream):
        return jerr("bad upstream model id", 400)
    if not 1 <= port <= 65535:
        return jerr("bad port", 400)
    row, err = await _site_row_or_error(site)
    if err:
        return err
    if row.get("transport", "wireguard") == "direct":
        expected = urlsplit(site_api_base(row)).port or (443 if site_api_base(row).startswith("https:") else 80)
        if port != expected:
            return jerr(f"Direct site uses endpoint port {expected}", 400)
    deps = [d for d in await litellm_deployments() if dep_of_site_row(d, row)]
    api_base = site_api_base(row, port)
    if any(d.get("model_name") == name and (d.get("litellm_params") or {}).get("api_base") == api_base for d in deps):
        return jerr(f"{site} 已有 {name}:{port}（换上游 id 请用「刷新上游」）", 409)
    tags = sorted({t for d in deps for t in dep_tags(d)} |
                  {g for g in row["groups"] if g != "default"})
    params = _dep_params({}, {}, model=f"openai/{upstream or name}", api_base=api_base, tags=tags)
    code, rbody = await ll_json("POST", "/model/new", json={"model_name": name, "litellm_params": params})
    if code != 200:
        return JSONResponse(rbody if isinstance(rbody, dict) else {"error": str(rbody)[:300]},
                            status_code=code)
    new_dep = {"model_name": name,
               "litellm_params": {"model": f"openai/{upstream or name}", "api_base": api_base}}
    await sync_onboard_models(site, _site_models_from_deps(deps + [new_dep]))
    return JSONResponse({"ok": True, "site": site, "model": name, "port": port,
                         "upstream_model": upstream or name, "api_base": api_base})


async def _site_dep_or_error(site_row: dict, name: str, port: int):
    """定位站点某「对外名:端口」的 deployment（api_base 精确匹配，避免解析歧义）。"""
    api_base = site_api_base(site_row, port)
    if site_row.get("transport", "wireguard") == "direct":
        expected = urlsplit(api_base).port or (443 if api_base.startswith("https:") else 80)
        if port != expected:
            return None, None, jerr(f"Direct site uses endpoint port {expected}", 400)
    deps = [d for d in await litellm_deployments() if dep_of_site_row(d, site_row)]
    dep = next((d for d in deps if d.get("model_name") == name
                and (d.get("litellm_params") or {}).get("api_base") == api_base), None)
    if dep is None:
        return None, None, jerr(f"site {site_row['name']} 没有 {name}（端口 {port}）的 deployment", 404)
    return dep, deps, None


async def api_sites_models_refresh(request: Request) -> Response:
    """刷新 deployment 的上游 model id（站点换了模型、引擎/端口不变的场景）：
    对外名 / api_base / tags / 限流全保留，仅替换 litellm_params.model——
    先建新后删旧（与 retag 同一已验证模式，不留零 deployment 的 404 窗口），订阅方无感。"""
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        site, name, port = body["site"], body["name"], int(body["port"])
        upstream = (body.get("upstream_model") or "").strip()
    except (ValueError, KeyError, TypeError):
        return jerr("bad request: expect {site, name, port, upstream_model}", 400)
    if not MODEL_RE.fullmatch(upstream):
        return jerr("bad upstream model id", 400)
    row, err = await _site_row_or_error(site)
    if err:
        return err
    dep, deps, err = await _site_dep_or_error(row, name, port)
    if err:
        return err
    src = dep.get("litellm_params") or {}
    old_upstream = str(src.get("model") or "").removeprefix("openai/")
    if old_upstream == upstream:
        return JSONResponse({"ok": True, "unchanged": True, "site": site, "model": name,
                             "upstream_model": upstream})
    api_base = src.get("api_base")
    params = _dep_params(src, dep.get("model_info") or {}, model=f"openai/{upstream}",
                         api_base=api_base, tags=dep_tags(dep))
    code, rbody = await ll_json("POST", "/model/new", json={"model_name": name, "litellm_params": params})
    if code != 200:
        return JSONResponse(rbody if isinstance(rbody, dict) else {"error": str(rbody)[:300]},
                            status_code=code)
    code, rbody = await ll_json("POST", "/model/delete",
                                json={"id": (dep.get("model_info") or {}).get("id")})
    if code != 200:
        return jerr(f"新 deployment 已建但旧的下线失败（当前新旧并存），请重试删除：{str(rbody)[:150]}", 502)
    new_dep = {"model_name": name,
               "litellm_params": {"model": f"openai/{upstream}", "api_base": api_base}}
    await sync_onboard_models(site, _site_models_from_deps(
        [d for d in deps if d is not dep] + [new_dep]))
    return JSONResponse({"ok": True, "site": site, "model": name, "port": port,
                         "upstream_model": upstream, "previous": old_upstream})


async def api_sites_models_delete(request: Request) -> Response:
    """删除站点的单个模型 deployment（整站下线请用 /sites/revoke，会把 wg peer 一并摘除）。"""
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        site, name, port = body["site"], body["name"], int(body["port"])
    except (ValueError, KeyError, TypeError):
        return jerr("bad request: expect {site, name, port}", 400)
    row, err = await _site_row_or_error(site)
    if err:
        return err
    dep, deps, err = await _site_dep_or_error(row, name, port)
    if err:
        return err
    code, rbody = await ll_json("POST", "/model/delete",
                                json={"id": (dep.get("model_info") or {}).get("id")})
    if code != 200:
        return JSONResponse(rbody if isinstance(rbody, dict) else {"error": str(rbody)[:300]},
                            status_code=code)
    await sync_onboard_models(site, _site_models_from_deps([d for d in deps if d is not dep]))
    return JSONResponse({"ok": True, "site": site, "model": name, "port": port})


# ---------------------------------------------------------------- 云账号（官方上游凭据始终留在加密库）
try:
    from cloud_accounts import CloudStore
except ModuleNotFoundError:
    from console.cloud_accounts import CloudStore
try:
    from cloud_forwarder.core import Account as ForwardAccount, forward as cloud_forward, proxy_url as cloud_proxy_url
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from cloud_forwarder.core import Account as ForwardAccount, forward as cloud_forward, proxy_url as cloud_proxy_url

CLOUD_FORWARD_TOKEN = os.environ.get("CLOUD_FORWARD_TOKEN", "")
CLOUD_BASE = os.environ.get("CLOUD_FORWARD_BASE", "http://private-llm-console:8300/internal/cloud").rstrip("/")
_cloud_store = CloudStore(STATE_DIR / "cloud-accounts.db", _vault_fernet) if _vault_fernet else None
_cloud_proxy_store = CloudStore(STATE_DIR / "cloud-proxies.db", _vault_fernet) if _vault_fernet else None


def cloud_public(a):
    row = {k: a[k] for k in ("id", "name", "provider", "models", "groups", "enabled", "proxy_type", "proxy_host", "proxy_port")}
    row["proxy_id"] = a.get("proxy_id")
    return row


def cloud_account_proxy_url(account):
    """Resolve named references on every request; broken references fail closed."""
    ident = account.get("proxy_id")
    if "proxy_id" in account and (not isinstance(ident, str) or (ident and not re.fullmatch(r"[0-9a-f]{32}", ident))):
        raise ValueError("proxy unavailable")
    if ident:
        try:
            proxy = _cloud_proxy_store.get(ident) if _cloud_proxy_store else None
            if not proxy or not proxy.get("enabled"):
                raise ValueError("proxy unavailable")
            return cloud_proxy_url(proxy["proxy_type"], proxy["proxy_host"], proxy["proxy_port"], proxy["proxy_username"], proxy["proxy_password"])
        except (sqlite3.Error, InvalidToken, KeyError, TypeError, ValueError):
            raise ValueError("proxy unavailable") from None
    if ident == "":
        return None
    return cloud_proxy_url(account["proxy_type"], account["proxy_host"], account["proxy_port"], account["proxy_username"], account["proxy_password"])


def cloud_account_input(body, old=None):
    if not isinstance(body, dict):
        raise ValueError("invalid account")
    old = old or {}
    name = body.get("name", old.get("name", ""))
    provider = body.get("provider", old.get("provider", ""))
    models = body.get("models", old.get("models", []))
    groups = body.get("groups", old.get("groups", ["default"]))
    enabled = body.get("enabled", old.get("enabled", True))
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or provider not in ("openai", "anthropic"):
        raise ValueError("invalid name or provider")
    if old and provider != old["provider"]:
        raise ValueError("provider cannot be changed")
    if not isinstance(models, list) or not models or len(models) > 5000 or any(not isinstance(m, dict) or not isinstance(m.get("name"), str) or not CLOUD_MODEL_RE.fullmatch(m["name"]) or not isinstance(m.get("upstream_model"), str) or not CLOUD_MODEL_RE.fullmatch(m["upstream_model"]) for m in models):
        raise ValueError("invalid models")
    if len({(m["name"], m["upstream_model"]) for m in models}) != len(models):
        raise ValueError("duplicate models")
    if not isinstance(groups, list) or not groups or any(not isinstance(g, str) or not GROUP_RE.fullmatch(g) for g in groups):
        raise ValueError("invalid groups")
    if not isinstance(enabled, bool):
        raise ValueError("invalid status")
    key = body.get("key") or old.get("key", "")
    if not isinstance(key, str) or not key or any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise ValueError("invalid key")
    if "proxy_id" in body and body["proxy_id"] is None:
        raise ValueError("invalid proxy reference")
    proxy_id = body.get("proxy_id", old.get("proxy_id"))
    if proxy_id is not None:
        if not isinstance(proxy_id, str) or (proxy_id and not re.fullmatch(r"[0-9a-f]{32}", proxy_id)):
            raise ValueError("invalid proxy reference")
        if proxy_id and proxy_id != old.get("proxy_id"):
            selected = _cloud_proxy_store.get(proxy_id) if _cloud_proxy_store else None
            if not selected or not selected.get("enabled"):
                raise ValueError("proxy unavailable")
        return {"id": old.get("id") or secrets.token_hex(16), "name": name, "provider": provider,
                "models": [{"name": m["name"], "upstream_model": m["upstream_model"]} for m in models],
                "groups": sorted(set(groups)), "enabled": enabled, "key": key, "proxy_id": proxy_id,
                "proxy_type": "direct", "proxy_host": "", "proxy_port": 0, "proxy_username": "", "proxy_password": ""}
    clear = body.get("clear_proxy", False)
    if not isinstance(clear, bool):
        raise ValueError("invalid clear_proxy")
    kind = "direct" if clear else body.get("proxy_type", old.get("proxy_type", "direct"))
    if old and old["proxy_type"] != "direct" and kind == "direct" and not clear:
        raise ValueError("explicit proxy clearing required")
    host = "" if kind == "direct" else body.get("proxy_host", old.get("proxy_host", ""))
    port = 0 if kind == "direct" else body.get("proxy_port", old.get("proxy_port", 0))
    same_proxy = old and (kind, host, port) == (old.get("proxy_type"), old.get("proxy_host"), old.get("proxy_port"))
    username = "" if kind == "direct" else (body.get("proxy_username") or (old.get("proxy_username", "") if same_proxy else ""))
    password = "" if kind == "direct" else (body.get("proxy_password") or (old.get("proxy_password", "") if same_proxy else ""))
    cloud_proxy_url(kind, host, port, username, password)
    return {"id": old.get("id") or secrets.token_hex(16), "name": name, "provider": provider,
            "models": [{"name": m["name"], "upstream_model": m["upstream_model"]} for m in models],
            "groups": sorted(set(groups)), "enabled": enabled, "key": key, "proxy_type": kind,
            "proxy_host": host, "proxy_port": port, "proxy_username": username, "proxy_password": password}


class CloudModelsError(Exception):
    def __init__(self, message, status=502):
        self.message, self.status = message, status


async def cloud_fetch_models(account):
    """Fetch official models through this account's selected exit without persisting it."""
    try:
        proxy = cloud_account_proxy_url(account)
    except (ValueError, KeyError, TypeError):
        raise CloudModelsError("所选代理不可用，请检查代理设置。", 503) from None
    provider, key = account["provider"], account["key"]
    target = {"openai": "https://api.openai.com/v1/models", "anthropic": "https://api.anthropic.com/v1/models"}[provider]
    headers = {"Authorization": "Bearer " + key} if provider == "openai" else {"x-api-key": key, "anthropic-version": "2023-06-01"}
    cursor_key = "after" if provider == "openai" else "after_id"
    params = {"limit": 1000} if provider == "anthropic" else {}
    models, seen, cursors = [], set(), set()
    try:
        async with httpx.AsyncClient(proxy=proxy, trust_env=False, follow_redirects=False, timeout=20) as client:
            for _ in range(100):
                response = await client.get(target, headers=headers, params=params)
                if response.status_code in (401, 403):
                    raise CloudModelsError("官方接口拒绝访问，请检查 Key 和账号权限。", 400)
                if response.status_code != 200:
                    raise CloudModelsError("官方模型列表请求失败（HTTP %s）。" % response.status_code)
                try:
                    page = response.json()
                except (ValueError, TypeError):
                    raise CloudModelsError("官方模型列表响应格式无效。") from None
                if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                    raise CloudModelsError("官方模型列表响应格式无效。")
                for row in page["data"]:
                    ident = row.get("id") if isinstance(row, dict) else None
                    if not isinstance(ident, str) or not CLOUD_MODEL_RE.fullmatch(ident) or (len(key) >= 8 and key in ident):
                        raise CloudModelsError("官方模型列表包含无法使用的模型 ID。")
                    if ident not in seen:
                        seen.add(ident)
                        models.append(ident)
                        if len(models) > 5000:
                            raise CloudModelsError("模型数量超过上限，请联系管理员。")
                more = page.get("has_more", False)
                if not isinstance(more, bool):
                    raise CloudModelsError("官方模型列表分页格式无效。")
                if not more:
                    return models
                cursor = page.get("last_id") or (page["data"][-1].get("id") if page["data"] and isinstance(page["data"][-1], dict) else None)
                if not isinstance(cursor, str) or not CLOUD_MODEL_RE.fullmatch(cursor) or cursor in cursors or (len(key) >= 8 and key in cursor):
                    raise CloudModelsError("官方模型列表分页无效。")
                cursors.add(cursor)
                params = {**params, cursor_key: cursor}
    except (httpx.HTTPError, ValueError, ImportError):
        raise CloudModelsError("无法连接官方接口，请检查网络和代理。") from None
    raise CloudModelsError("官方模型列表分页过多，请稍后重试。")


def cloud_proxy_public(proxy):
    return {k: proxy[k] for k in ("id", "name", "proxy_type", "proxy_host", "proxy_port", "enabled")}


class CloudProxyInputError(ValueError):
    def __init__(self, field, message):
        self.field = field
        super().__init__(message)


def cloud_proxy_input(body, old=None):
    old = old or {}
    name = body.get("name", old.get("name", ""))
    kind = body.get("proxy_type", old.get("proxy_type", ""))
    host = body.get("proxy_host", old.get("proxy_host", ""))
    port = body.get("proxy_port", old.get("proxy_port", 0))
    enabled = body.get("enabled", old.get("enabled", True))
    clear = body.get("clear_auth", False)
    replace_auth = body.get("replace_auth", False)
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 64 or not name.isprintable():
        raise CloudProxyInputError("name", "名称须为 1 至 64 个可显示字符。")
    name = name.strip()
    if kind not in ("http", "socks5"):
        raise CloudProxyInputError("proxy_type", "请选择 HTTP CONNECT 或 SOCKS5。")
    if isinstance(host, str) and ":" in host:
        raise CloudProxyInputError("proxy_host", "主机中不能包含冒号或端口，请把端口单独填在端口栏。")
    if not isinstance(host, str) or not host or any(c in host for c in "/\\@?#[]") or any(ord(c) <= 32 or ord(c) == 127 for c in host):
        raise CloudProxyInputError("proxy_host", "请填写有效的主机名或 IPv4 地址。")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise CloudProxyInputError("proxy_port", "端口须为 1 至 65535 的整数。")
    if not isinstance(enabled, bool) or not isinstance(clear, bool) or not isinstance(replace_auth, bool):
        raise CloudProxyInputError("enabled", "代理状态无效。")
    same = (kind, host, port) == (old.get("proxy_type"), old.get("proxy_host"), old.get("proxy_port"))
    username = "" if clear else (body.get("proxy_username") or (old.get("proxy_username", "") if same and not replace_auth else ""))
    same_user = same and username == old.get("proxy_username", "")
    password = "" if clear else (body.get("proxy_password") or (old.get("proxy_password", "") if same_user and not replace_auth else ""))
    if not isinstance(username, str):
        raise CloudProxyInputError("proxy_username", "代理用户名格式无效。")
    if not isinstance(password, str) or (password and not username):
        raise CloudProxyInputError("proxy_password", "填写代理密码时必须填写用户名。")
    cloud_proxy_url(kind, host, port, username, password)
    return {"id": old.get("id") or secrets.token_hex(16), "name": name, "proxy_type": kind,
            "proxy_host": host, "proxy_port": port, "proxy_username": username, "proxy_password": password,
            "enabled": enabled}


async def cloud_probe_proxy(proxy):
    """Check official TLS endpoints without sending an API key or following redirects."""
    url = cloud_proxy_url(proxy["proxy_type"], proxy["proxy_host"], proxy["proxy_port"], proxy["proxy_username"], proxy["proxy_password"])

    async def check(provider, target):
        try:
            async with httpx.AsyncClient(proxy=url, trust_env=False, follow_redirects=False, timeout=10) as client:
                response = await client.get(target, headers={"anthropic-version": "2023-06-01"} if provider == "anthropic" else {})
            return {"provider": provider, "reachable": True, "status": response.status_code,
                    "auth_required": response.status_code == 401}
        except (httpx.HTTPError, ValueError, ImportError):
            return {"provider": provider, "reachable": False, "status": None, "auth_required": False}

    return await asyncio.gather(check("openai", "https://api.openai.com/v1/models"),
                                check("anthropic", "https://api.anthropic.com/v1/models"))


@serialized_mcp_mutation
async def api_cloud_proxies(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    if not _cloud_proxy_store:
        return jerr("cloud proxy encryption unavailable", 503)
    try:
        if request.method == "GET":
            return JSONResponse({"proxies": [cloud_proxy_public(p) for p in _cloud_proxy_store.all()]})
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("invalid request")
        ident = body.get("id", "")
        if not isinstance(ident, str) or (ident and not re.fullmatch(r"[0-9a-f]{32}", ident)):
            raise ValueError("invalid proxy id")
        old = _cloud_proxy_store.get(ident) if ident else None
        if ident and not old:
            return jerr("代理不存在，请刷新后重试。", 404)
        action = body.get("action", "save")
        if action == "probe":
            if not old:
                return jerr("unknown cloud proxy", 404)
            return JSONResponse({"results": await cloud_probe_proxy(old)})
        if action == "probe_preview":
            candidate = dict(body)
            if not candidate.get("name"):
                candidate["name"] = old["name"] if old else "预览代理"
            proxy = cloud_proxy_input(candidate, old)
            return JSONResponse({"results": await cloud_probe_proxy(proxy)})
        if action == "delete":
            if not old:
                return jerr("unknown cloud proxy", 404)
            if _cloud_store and any(a.get("proxy_id") == ident for a in _cloud_store.all()):
                return jerr("proxy is referenced by cloud accounts", 409)
            _cloud_proxy_store.delete(ident)
            return JSONResponse({"ok": True})
        if action != "save":
            raise ValueError("invalid action")
        proxy = cloud_proxy_input(body, old)
        if any(p["name"] == proxy["name"] and p["id"] != proxy["id"] for p in _cloud_proxy_store.all()):
            return JSONResponse({"error": "代理名称已存在，请换一个名称。", "field": "name"}, status_code=409)
        _cloud_proxy_store.put(proxy)
        return JSONResponse({"ok": True, "proxy": cloud_proxy_public(proxy)})
    except CloudProxyInputError as exc:
        return JSONResponse({"error": str(exc), "field": exc.field}, status_code=400)
    except (TypeError, KeyError, ValueError):
        return jerr("代理请求无效，请检查填写内容。", 400)
    except (sqlite3.Error, InvalidToken):
        return jerr("代理存储暂不可用，请稍后重试。", 503)


def cloud_base(account):
    suffix = "/v1" if account["provider"] == "openai" else ""
    return f"{CLOUD_BASE}/{account['id']}{suffix}"


def cloud_forward_token(ident):
    """Derive an account-scoped internal credential without exposing its root."""
    return hmac.new(CLOUD_FORWARD_TOKEN.encode(), b"llm-portal/cloud-forward/v1\0" + ident.encode(), hashlib.sha256).hexdigest()


def cloud_dep_params(account, model):
    return {"model": account["provider"] + "/" + model["upstream_model"], "api_base": cloud_base(account),
            "api_key": cloud_forward_token(account["id"]), "tags": sorted(set(account["groups"]) - {"default"}),
            "timeout": 600, "connect_timeout": 10}


def cloud_owns_dep(account, dep):
    return str((dep.get("litellm_params") or {}).get("api_base") or "").rstrip("/") == cloud_base(account)


async def cloud_remove_deps(account):
    for d in await litellm_deployments():
        if cloud_owns_dep(account, d):
            ident = (d.get("model_info") or {}).get("id")
            if not ident:
                raise RuntimeError("missing deployment id")
            code, _ = await ll_json("POST", "/model/delete", json={"id": ident})
            if code != 200:
                raise RuntimeError("deployment deletion failed")


async def cloud_add_deps(account, aliases=()):
    created = []
    try:
        if account["enabled"]:
            models = list(account["models"])
            allowed = {m["upstream_model"] for m in models}
            for alias in aliases:
                if alias["upstream_model"] in allowed and alias not in models:
                    models.append(alias)
            for model in models:
                code, result = await ll_json("POST", "/model/new", json={"model_name": model["name"], "litellm_params": cloud_dep_params(account, model)})
                if code != 200:
                    raise RuntimeError("deployment creation failed")
                ident = (result.get("model_info") or {}).get("id") if isinstance(result, dict) else None
                if not ident:
                    raise RuntimeError("deployment id missing")
                created.append(ident)
    except Exception:
        for ident in created:
            await ll_json("POST", "/model/delete", json={"id": ident})
        raise


async def cloud_retag(account, groups):
    for dep in await litellm_deployments():
        if not cloud_owns_dep(account, dep):
            continue
        src, info = dep.get("litellm_params") or {}, dep.get("model_info") or {}
        params = _dep_params(src, info, model=src.get("model"), api_base=src.get("api_base"), tags=groups)
        params["api_key"] = cloud_forward_token(account["id"])
        code, result = await ll_json("POST", "/model/new", json={"model_name": dep.get("model_name"), "litellm_params": params})
        if code != 200:
            raise RuntimeError("cloud deployment retag failed")
        code, _ = await ll_json("POST", "/model/delete", json={"id": info.get("id")})
        if code != 200:
            new_id = (result.get("model_info") or {}).get("id") if isinstance(result, dict) else None
            if new_id:
                await ll_json("POST", "/model/delete", json={"id": new_id})
            raise RuntimeError("cloud deployment retag failed")
    _cloud_store.put({**account, "groups": sorted(set(groups))})


@serialized_mcp_mutation
async def api_cloud_accounts(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    if not _cloud_store or not CLOUD_FORWARD_TOKEN:
        return jerr("cloud accounts require encryption and CLOUD_FORWARD_TOKEN", 503)
    if request.method == "GET":
        return JSONResponse({"accounts": [cloud_public(a) for a in _cloud_store.all()]})
    try:
        body = await request.json()
        if not isinstance(body, dict):
            return jerr("账号请求无效。", 400)
        ident = body.get("id", "")
        old = _cloud_store.get(ident) if ident else None
        if ident and not old:
            return jerr("unknown cloud account", 404)
        action = body.get("action", "save")
        if action == "models_preview":
            try:
                candidate = {**body, "name": old["name"] if old else "preview",
                             "models": [{"name": "preview", "upstream_model": "preview"}]}
                account = cloud_account_input(candidate, old)
            except (ValueError, TypeError, KeyError):
                return jerr("请检查提供商、Key 和所选代理。", 400)
            try:
                models = await cloud_fetch_models(account)
            except CloudModelsError as exc:
                return jerr(exc.message, exc.status)
            return JSONResponse({"models": models}, headers={"Cache-Control": "no-store"})
        if action == "probe":
            if not old:
                return jerr("unknown cloud account", 404)
            try:
                proxy_url = cloud_account_proxy_url(old)
            except (ValueError, KeyError, TypeError):
                return jerr("cloud proxy unavailable", 503)
            result = await cloud_forward(ForwardAccount(old["provider"], old["key"], proxy_url), "GET", "/v1/models", [], {}, b"")
            if hasattr(result, "body_iterator"):
                async for _ in result.body_iterator:
                    pass
            return JSONResponse({"ok": 200 <= result.status_code < 300, "status": result.status_code})
        if action == "delete":
            if not old:
                return jerr("unknown cloud account", 404)
            _cloud_store.put({**old, "enabled": False})
            await cloud_remove_deps(old)
            _cloud_store.delete(ident)
            return JSONResponse({"ok": True})
        if action != "save":
            return jerr("unknown action", 400)
        account = cloud_account_input(body, old)
        if old and "suspended_models" in old:
            account["suspended_models"] = old["suspended_models"]
        if any(a["name"] == account["name"] and a["id"] != account["id"] for a in _cloud_store.all()):
            return jerr("duplicate account name", 409)
        if old and all(old[k] == account[k] for k in ("provider", "models", "groups", "enabled")):
            _cloud_store.put(account)
            return JSONResponse({"ok": True, "account": cloud_public(account)})
        if old and all(old[k] == account[k] for k in ("provider", "models", "enabled")):
            await cloud_retag(old, account["groups"])
            _cloud_store.put(account)
            return JSONResponse({"ok": True, "account": cloud_public(account)})
        if old and old["enabled"]:
            account["suspended_models"] = [
                {"name": d.get("model_name"), "upstream_model": str((d.get("litellm_params") or {}).get("model") or "").removeprefix(old["provider"] + "/")}
                for d in await litellm_deployments() if cloud_owns_dep(old, d)
            ]
        # Never route to uncommitted credentials. A failed update remains disabled.
        _cloud_store.put({**account, "enabled": False})
        if old:
            await cloud_remove_deps(old)
        await cloud_add_deps(account, account.pop("suspended_models", []) if account["enabled"] else ())
        _cloud_store.put(account)
        return JSONResponse({"ok": True, "account": cloud_public(account)})
    except (ValueError, TypeError, KeyError):
        return jerr("invalid cloud account", 400)
    except (RuntimeError, httpx.HTTPError, sqlite3.Error, InvalidToken):
        return jerr("cloud account operation failed; account remains disabled", 502)


try:
    import billing_gateway
except ModuleNotFoundError:
    from console import billing_gateway


async def internal_cloud(request: Request) -> Response:
    supplied = request.headers.get("authorization", "")
    token = supplied[7:] if supplied.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    ident = request.path_params["ident"]
    if not CLOUD_FORWARD_TOKEN or not re.fullmatch(r"[0-9a-f]{32}", ident) or not _str_eq(token, cloud_forward_token(ident)):
        return jerr("unauthorized", 401)
    if not _cloud_store:
        return jerr("unavailable", 503)
    account = _cloud_store.get(ident)
    if not account or not account["enabled"]:
        return jerr("account unavailable", 404)
    try:
        proxy = cloud_account_proxy_url(account)
    except (ValueError, KeyError, TypeError):
        return jerr("cloud proxy unavailable", 503)
    path = "/v1/" + request.path_params["path"]
    body = await request.body()
    ticket, billing_error = billing_gateway.reserve(globals().get('billing'), account, path, body)
    if billing_error:
        return billing_error
    try:
        response = await cloud_forward(ForwardAccount(account["provider"], account["key"], proxy), request.method,
                                       path, list(request.query_params.multi_items()), request.headers, body)
    except BaseException:
        billing_gateway.finish(ticket, 'frozen', {}, 'connection_error')
        raise
    return billing_gateway.wrap(response, ticket, account["provider"], path)


# ---------------------------------------------------------------- 分组

async def group_snapshot() -> dict:
    """分组现状：组名 -> {sites, keys}；default 为系统组（成员=全部未吊销站点）。"""
    sites, deps, keys = await onboard_sites(), await litellm_deployments(), await key_list_full()
    groups: dict[str, dict] = {}
    for s in sites:
        if s["status"] == "revoked":
            continue
        site_tags = {t for d in deps if dep_of_site_row(d, s) for t in dep_tags(d)}
        for g in (site_tags | {g for g in s["groups"] if g != "default"}):
            if g != "default":
                groups.setdefault(g, {"sites": set(), "keys": 0})["sites"].add(s["name"])
    clouds = _cloud_store.all() if _cloud_store else []
    for account in clouds:
        for g in account["groups"]:
            if g != "default":
                groups.setdefault(g, {"sites": set(), "keys": 0})["sites"].add("云账号/" + account["name"])
    for k in keys:
        g = ((k.get("metadata") or {}).get("group") or "default")
        if g != "default":
            groups.setdefault(g, {"sites": set(), "keys": 0})["keys"] += 1
    bound_default = sum(1 for k in keys if ((k.get("metadata") or {}).get("group") or "default") == "default")
    live = [s["name"] for s in sites if s["status"] != "revoked"] + ["云账号/" + a["name"] for a in clouds]
    mcp_counts = mcp_counts_by_group()
    for group in mcp_counts:
        groups.setdefault(group, {"sites": set(), "keys": 0})
    return {"groups": groups, "default": {"sites": set(live), "keys": bound_default},
            "mcp_counts": mcp_counts,
            "sites": sites, "keys": keys}


async def api_groups(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    snap = await group_snapshot()
    rows = [{"name": "default", "system": True, "sites": sorted(snap["default"]["sites"]),
             "keys": snap["default"]["keys"], "mcps": 0}]
    rows += [{"name": g, "system": False, "sites": sorted(v["sites"]), "keys": v["keys"],
              "mcps": snap["mcp_counts"].get(g, 0)}
             for g, v in sorted(snap["groups"].items())]
    return JSONResponse({"groups": rows,
                         "sites": [{"name": s["name"], "transport": s.get("transport", "wireguard"),
                                    "address": s.get("address"), "wg_ip": s.get("wg_ip"), "status": s["status"]}
                                   for s in snap["sites"] if s["status"] != "revoked"]})


async def api_groups_create(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        name, members = body["name"], body.get("sites") or []
    except (ValueError, KeyError):
        return jerr("bad request: expect {name, sites:[]}", 400)
    if name == "default" or not GROUP_RE.fullmatch(name or ""):
        return jerr("bad group name ([a-zA-Z0-9_-]{1,32}, not default)", 400)
    if not members:
        return jerr("至少选择一个成员站点（空分组无承载对象）", 400)
    snap = await group_snapshot()
    if name in snap["groups"]:
        return jerr(f"group {name} already exists", 409)
    by_name = {s["name"]: s for s in snap["sites"]}
    unknown = [m for m in members if m not in by_name or by_name[m]["status"] == "revoked"]
    if unknown:
        return jerr(f"unknown or revoked sites: {unknown}", 400)
    errors = []
    for m in members:
        s = by_name[m]
        cur = await site_current_tags(s)
        new_tags = sorted(cur | {name})
        errors += await retag_site(s, new_tags)
        await sync_onboard_group(m, sorted(set(s["groups"]) - {"default"} | {name}))
    if errors:
        return jerr("; ".join(errors), 502)
    return JSONResponse({"ok": True, "name": name, "sites": members})


async def site_current_tags(site: dict) -> set[str]:
    tags = set()
    for d in await litellm_deployments():
        if dep_of_site_row(d, site):
            tags.update(dep_tags(d))
    return tags


@serialized_mcp_mutation
async def api_groups_rename(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        old, new = body["from"], body["to"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {from, to}", 400)
    if new == "default" or not GROUP_RE.fullmatch(new or ""):
        return jerr("bad group name", 400)
    snap = await group_snapshot()
    if old not in snap["groups"]:
        return jerr(f"unknown group {old}", 404)
    if new in snap["groups"]:
        return jerr(f"group {new} already exists", 409)
    errors = []
    for s in snap["sites"]:
        cur = await site_current_tags(s)
        if old in cur:
            errors += await retag_site(s, sorted((cur - {old}) | {new}))
            await sync_onboard_group(s["name"], sorted((set(s["groups"]) - {old}) | {new}))
    for account in (_cloud_store.all() if _cloud_store else []):
        if old in account["groups"]:
            try:
                await cloud_retag(account, (set(account["groups"]) - {old}) | {new})
            except (RuntimeError, httpx.HTTPError):
                return jerr("cloud deployment retag failed", 502)
    if errors:
        return jerr("; ".join(errors), 502)
    moved = 0
    updated_keys: list[tuple[str, dict]] = []
    for k in snap["keys"]:
        md = dict(k.get("metadata") or {})
        if md.get("group") == old:
            previous_md = dict(md)
            md["group"] = new
            code, body = await ll_json("POST", "/key/update", json={"key": k["token"], "metadata": md})
            if code != 200:
                rollback_errors = []
                for token, original in reversed(updated_keys):
                    rollback_code, _ = await ll_json(
                        "POST", "/key/update", json={"key": token, "metadata": original})
                    if rollback_code != 200:
                        rollback_errors.append(token[-8:])
                detail = f"key update failed for {k['token'][-8:]}"
                if rollback_errors:
                    detail += f"; rollback failed for {','.join(rollback_errors)}"
                return jerr(detail, 502)
            updated_keys.append((k["token"], previous_md))
            moved += 1
    entries = read_mcp_conf()
    mcp_moved = 0
    for entry in entries:
        groups = set(valid_mcp_groups(entry))
        if old in groups:
            entry["groups"] = sorted((groups - {old}) | {new})
            mcp_moved += 1
    restart = "not-needed"
    if mcp_moved:
        ok, restart = await apply_mcp_conf(entries)
        if not ok:
            return jerr(f"mcp-hub 更新失败，配置已恢复：{restart}", 502)
    return JSONResponse({"ok": True, "from": old, "to": new, "keys_rebound": moved,
                         "mcps_rebound": mcp_moved, "restart": restart})


async def api_groups_delete(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        name = (await request.json())["name"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {name}", 400)
    if name == "default":
        return jerr("default 为系统组，不可删除", 400)
    snap = await group_snapshot()
    if name not in snap["groups"]:
        return jerr(f"unknown group {name}", 404)
    if snap["groups"][name]["keys"] > 0:
        return jerr(f"分组 {name} 仍有 {snap['groups'][name]['keys']} 把 Key 绑定，先改绑或删除这些 Key", 409)
    if snap["mcp_counts"].get(name, 0) > 0:
        return jerr(f"分组 {name} 仍有 {snap['mcp_counts'][name]} 个 MCP 绑定，先解除绑定", 409)
    errors = []
    for s in snap["sites"]:
        cur = await site_current_tags(s)
        if name in cur:
            errors += await retag_site(s, sorted(cur - {name}))
            await sync_onboard_group(s["name"], sorted(set(s["groups"]) - {name}))
    for account in (_cloud_store.all() if _cloud_store else []):
        if name in account["groups"]:
            try:
                await cloud_retag(account, set(account["groups"]) - {name} or {"default"})
            except (RuntimeError, httpx.HTTPError):
                return jerr("cloud deployment retag failed", 502)
    if errors:
        return jerr("; ".join(errors), 502)
    return JSONResponse({"ok": True, "deleted": name})


# ---------------------------------------------------------------- 模型与别名

def _pairs(deps: list[dict]) -> set[tuple]:
    """一个模型名下全部 deployment 的 (api_base, 上游模型) 集合——别名判定用。"""
    return {((d.get("litellm_params") or {}).get("api_base") or "?",
             (d.get("litellm_params") or {}).get("model") or "?") for d in deps}


async def api_models(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    deps = await litellm_deployments()
    by_name: dict[str, list[dict]] = {}
    for d in deps:
        by_name.setdefault(d.get("model_name") or "?", []).append(d)
    pair_sets = {n: _pairs(ds) for n, ds in by_name.items()}
    alias_of = {}
    for n, ps in pair_sets.items():
        if ps and any(ps < ps2 for ps2 in pair_sets.values()):
            alias_of[n] = next(m for m, ps2 in pair_sets.items() if ps < ps2)
        elif len(pair_sets) > 1 and sum(1 for x in pair_sets.values() if x == ps) > 1:
            twins = sorted(m for m, x in pair_sets.items() if x == ps)
            base = next((m for m in twins if (by_name[m][0].get("litellm_params") or {}).get("model", "")
                         .removeprefix("openai/") == m), twins[0])
            for m in twins:
                if m != base:
                    alias_of[m] = base
    code, body = await ll_json("GET", "/v1/models", key=LITELLM_MASTER_KEY)
    models_out = []
    for n, ds in sorted(by_name.items()):
        info = ds[0].get("model_info") or {}
        models_out.append({
            "name": n, "type": "别名" if n in alias_of else "直选",
            "alias_target": alias_of.get(n),
            "rpm": info.get("rpm"), "tpm": info.get("tpm"),
            "deployments": [{"id": (d.get("model_info") or {}).get("id"),
                             "api_base": (d.get("litellm_params") or {}).get("api_base"),
                             "upstream": (d.get("litellm_params") or {}).get("model"),
                             "tags": dep_tags(d)} for d in ds],
        })
    return JSONResponse({"models": models_out,
                         "public_names": [m.get("id") for m in body.get("data", [])] if isinstance(body, dict) else [],
                         "routing": "least-busy（按在途请求数分流，故障冷却 60s）"})


async def api_models_alias(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        alias, target = body["alias"], body["target"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {alias, target}", 400)
    if not MODEL_RE.fullmatch(alias or ""):
        return jerr("bad alias name ([a-zA-Z0-9_.-]{1,64})", 400)
    deps = await litellm_deployments()
    by_name: dict[str, list[dict]] = {}
    for d in deps:
        by_name.setdefault(d.get("model_name") or "?", []).append(d)
    if alias in by_name:
        return jerr(f"model name {alias} already exists", 409)
    if target not in by_name:
        return jerr(f"unknown target model {target}", 404)
    created, errors = 0, []
    for d in by_name[target]:
        src, info = d.get("litellm_params") or {}, d.get("model_info") or {}
        params = {"model": src.get("model"), "api_base": src.get("api_base"), "api_key": "none",
                  "tags": dep_tags(d), "allowed_openai_params": PASS_THROUGH_OPENAI_PARAMS,
                  "connect_timeout": src.get("connect_timeout", 5),
                  "timeout": src.get("timeout", 600)}
        account = next((a for a in _cloud_store.all() if cloud_owns_dep(a, d)), None) if _cloud_store else None
        if account:
            params["api_key"] = cloud_forward_token(account["id"])
        for lim in ("rpm", "tpm"):
            if src.get(lim) is not None or info.get(lim) is not None:
                params[lim] = src.get(lim) or info.get(lim)
        code, rbody = await ll_json("POST", "/model/new", json={
            "model_name": alias, "litellm_params": params})
        created += 1 if code == 200 else 0
        if code != 200:
            errors.append(str(rbody)[:150])
    if errors and created == 0:
        return jerr("; ".join(errors), 502)
    return JSONResponse({"ok": True, "alias": alias, "target": target, "deployments": created,
                         "errors": errors})


# ---------------------------------------------------------------- 用户 Key

def key_row(k: dict) -> dict:
    meta = k.get("metadata") or {}
    token = str(k.get("token") or "")
    # The conversation monitor policy only accepts stable SHA-256 identities.
    # LiteLLM can return either a plaintext token or an already-hashed 64-char
    # hex token, so normalize both forms without putting the plaintext into
    # the policy payload or monitor database.
    key_hash = token.lower() if re.fullmatch(r"[0-9a-fA-F]{64}", token) else (
        hashlib.sha256(token.encode()).hexdigest() if token else "")
    return {"token": k.get("token"), "key_hash": key_hash,
            "alias": k.get("key_alias") or "(未命名)",
            "key_last4": "…" + str(k.get("key_name") or k.get("token") or "")[-4:],
            "group": meta.get("group") or "default",
            "models": k.get("models") or [],
            "blocked": bool(k.get("blocked")),
            "expires": k.get("expires"),
            "created_at": (k.get("created_at") or "")[:19],
            "last_active": (k.get("last_active") or "")[:19]}


async def api_keys(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    return JSONResponse({"keys": [key_row(k) for k in await key_list_full()]})


async def api_keys_create(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        alias, group, models = body.get("alias") or "", body.get("group") or "default", body.get("models") or []
    except ValueError:
        return jerr("bad request", 400)
    payload: dict = {"metadata": {"group": group}}
    if alias:
        payload["key_alias"] = alias
    if models:
        payload["models"] = models
    code, rbody = await ll_json("POST", "/key/generate", json=payload)
    if code != 200:
        return JSONResponse(rbody if isinstance(rbody, dict) else {"error": str(rbody)[:300]}, status_code=code)
    plaintext = (rbody or {}).get("key") or (rbody or {}).get("token") or ""
    if plaintext:
        vault_store(hashlib.sha256(plaintext.encode()).hexdigest(), plaintext)
    return JSONResponse({"ok": True,
                         "key": plaintext,
                         "alias": alias or "(未命名)", "group": group, "models": models,
                         "note": "已同时存入加密保险库，可随时在「使用」中查看"})


async def api_keys_reveal(request: Request) -> Response:
    """管理员查看 Key 明文（保险库解密）。旧 Key（保险库启用前创建）只有哈希，404。"""
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        token = (await request.json())["key"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {key}", 400)
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        return jerr("bad key hash", 400)
    plaintext = vault_get(token)
    if not plaintext:
        return jerr("该 Key 明文不在保险库（创建于保险库启用前或密钥已轮换），请禁用后重新签发", 404)
    return JSONResponse({"key": plaintext})


async def api_keys_import(request: Request) -> Response:
    """补录保险库启用前的 Key；哈希与 LiteLLM 验真均通过才保存明文。"""
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        token, plaintext = body["key"], body["plaintext"].strip()
    except (ValueError, KeyError, AttributeError):
        return jerr("bad request: expect {key, plaintext}", 400)
    if not re.fullmatch(r"[0-9a-f]{64}", token) or not plaintext:
        return jerr("bad key or plaintext", 400)
    if not hmac.compare_digest(hashlib.sha256(plaintext.encode()).hexdigest(), token):
        return jerr("完整 Key 与所选用户 Key 不匹配", 400)
    code, _ = await ll_json("GET", "/key/info", key=plaintext)
    if code != 200:
        return jerr("用户 Key 已失效或被禁用，未写入保险库", 400)
    vault_store(token, plaintext)
    if not hmac.compare_digest(vault_get(token), plaintext):
        return jerr("保险库写入校验失败", 500)
    return JSONResponse({"ok": True, "key": plaintext})


async def api_keys_update(request: Request) -> Response:
    """列表页行内改分组 / 编辑弹窗改名与白名单（LiteLLM /key/update，key 传哈希）。"""
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        token = body["key"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {key}", 400)
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        return jerr("bad key hash", 400)
    payload: dict = {"key": token}
    if "alias" in body:
        alias = (body.get("alias") or "").strip()
        if alias:
            if len(alias) > 64:
                return jerr("bad alias", 400)
            payload["key_alias"] = alias
    if "group" in body:
        group = body.get("group") or "default"
        if not GROUP_RE.fullmatch(group):
            return jerr("bad group name", 400)
        payload["metadata"] = {"group": group}
    if "models" in body:
        models = body["models"]
        if not isinstance(models, list) or any(
            not isinstance(m, str) or not MODEL_RE.fullmatch(m) for m in models
        ):
            return jerr("bad models list", 400)
        payload["models"] = models
    if len(payload) == 1:
        return jerr("nothing to update", 400)
    code, rbody = await ll_json("POST", "/key/update", json=payload)
    if code != 200:
        return JSONResponse(rbody if isinstance(rbody, dict) else {"error": str(rbody)[:300]}, status_code=code)
    return JSONResponse({"ok": True, "note": "分组路由即时生效"})


async def api_keys_toggle(request: Request, block: bool) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        token = (await request.json())["key"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {key}", 400)
    path = "/key/block" if block else "/key/unblock"
    code, rbody = await ll_json("POST", path, json={"key": token})
    return JSONResponse(rbody if isinstance(rbody, dict) else {"error": str(rbody)[:300]}, status_code=code)


async def api_keys_delete(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        token = (await request.json())["key"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {key}", 400)
    code, rbody = await ll_json("POST", "/key/delete", json={"keys": [token]})
    return JSONResponse(rbody if isinstance(rbody, dict) else {"error": str(rbody)[:300]}, status_code=code)


async def api_keys_block(request: Request) -> Response:
    return await api_keys_toggle(request, True)


async def api_keys_unblock(request: Request) -> Response:
    return await api_keys_toggle(request, False)


# ---------------------------------------------------------------- 用户自查（user 角色）

def _my_mcp_usage(key_hash: str) -> dict:
    """按会话 Key 哈希直读 mcp-hub 用量账本（usage 库只存 16 位哈希前缀），
    不再持完整 Key 回调 mcp-hub。"""
    try:
        with sqlite3.connect(f"file:{MCP_USAGE_DB}?mode=ro", uri=True) as db:
            rows = db.execute("SELECT tool, COUNT(*) FROM usage WHERE key_hash = ? GROUP BY tool",
                              (key_hash[:16],)).fetchall()
    except sqlite3.Error:
        return {"tools": {}, "total": 0}
    tools = {tool: n for tool, n in rows}
    return {"tools": tools, "total": sum(tools.values())}


async def api_my(request: Request) -> Response:
    sess = await require(request, role="any")
    if isinstance(sess, JSONResponse):
        return sess
    # master key 不在 LiteLLM key 表中，其用量以调用日志中的 litellm_proxy_master_key
    # 标识聚合；用户虚拟 Key 经 master key 拉全量 Key 表按哈希对账（会话不持完整 Key）
    if sess["role"] == "admin":
        alias, group, models = "管理员（master key）", "—", []
        created, expires, match_key = "", None, "litellm_proxy_master_key"
        mcp, mcp_note = {"tools": {}, "total": 0}, "master key 不经 MCP 通道（MCP 端点仅接受用户虚拟 Key）"
    else:
        info = next((k for k in await key_list_full() if k.get("token") == sess["key_hash"]), None)
        if info is None:
            return jerr("用量查询失败：密钥已删除或状态异常，请重新登录", 502)
        alias = info.get("key_alias") or "（未命名）"
        group = (info.get("metadata") or {}).get("group") or "default"
        models = info.get("models") or []
        created = (info.get("created_at") or "")[:19]
        expires = info.get("expires")
        match_key = sess["key_hash"]
        mcp, mcp_note = _my_mcp_usage(sess["key_hash"]), ""
    today_tokens = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
    today_models: dict[str, dict] = {}
    for row in logs_since(await fetch_logs(), 1):
        if str(row.get("api_key") or "") != match_key:
            continue
        cached = row_cached(row)
        today_tokens["requests"] += 1
        today_tokens["prompt_tokens"] += int(row.get("prompt_tokens") or 0)
        today_tokens["completion_tokens"] += int(row.get("completion_tokens") or 0)
        today_tokens["cached_tokens"] += cached
        model = row.get("model_group") or row.get("model") or "?"
        agg = today_models.setdefault(model, {"model": model, "requests": 0, "prompt_tokens": 0,
                                              "completion_tokens": 0, "cached_tokens": 0})
        agg["requests"] += 1
        agg["prompt_tokens"] += int(row.get("prompt_tokens") or 0)
        agg["completion_tokens"] += int(row.get("completion_tokens") or 0)
        agg["cached_tokens"] += cached
    return JSONResponse({
        "role": sess["role"],
        "alias": alias,
        "key_last4": "…" + sess["key_last4"] if sess["key_last4"] else "—",
        "group": group,
        "models": models,
        "created_at": created,
        "expires": expires,
        "today": today_tokens,
        "today_models": sorted(today_models.values(), key=lambda m: -m["requests"]),
        "mcp": mcp,
        "mcp_note": mcp_note,
    })


# ---------------------------------------------------------------- MCP 管理面

def read_vision_conf() -> dict:
    try:
        config = json.loads(MCP_VISION_CONF.read_text())
    except (OSError, json.JSONDecodeError):
        config = {}
    if isinstance(config, dict) and isinstance(config.get("model"), str) and config["model"].strip():
        return config
    return {"model": MCP_VISION_MODEL, "source": "environment"} if MCP_VISION_MODEL else {}


def write_vision_conf(config: dict) -> None:
    MCP_VISION_CONF.parent.mkdir(parents=True, exist_ok=True)
    temp = MCP_VISION_CONF.with_name(
        f".{MCP_VISION_CONF.name}.tmp-{os.getpid()}-{time.time_ns()}")
    temp.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    os.chmod(temp, 0o600)
    os.replace(temp, MCP_VISION_CONF)


def _read_models_dev_cache() -> tuple[dict, int]:
    try:
        cached = json.loads(MODELS_DEV_CACHE.read_text())
        models = cached.get("models")
        fetched_at = int(cached.get("fetched_at") or 0)
        return (models, fetched_at) if isinstance(models, dict) else ({}, 0)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}, 0


def _write_models_dev_cache(models: dict, fetched_at: int) -> None:
    temp = MODELS_DEV_CACHE.with_name(
        f".{MODELS_DEV_CACHE.name}.tmp-{os.getpid()}-{time.time_ns()}")
    temp.write_text(json.dumps({"fetched_at": fetched_at, "models": models}, ensure_ascii=False))
    os.chmod(temp, 0o600)
    os.replace(temp, MODELS_DEV_CACHE)


async def models_dev_catalog(force: bool = False) -> tuple[dict, dict]:
    """Fetch model-only metadata, falling back to the last successful local snapshot."""
    cached, fetched_at = _read_models_dev_cache()
    now = int(time.time())
    if cached and not force and now - fetched_at < MODELS_DEV_CACHE_TTL:
        return cached, {"status": "fresh", "fetched_at": fetched_at}
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            response = await client.get(MODELS_DEV_URL)
        if response.status_code != 200 or len(response.text.encode()) > 20 * 1024 * 1024:
            raise ValueError(f"models.dev returned {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("models.dev payload is not an object")
        models = {str(model_id): model for model_id, model in payload.items()
                  if isinstance(model, dict)}
        if not models:
            raise ValueError("models.dev catalog is empty")
        _write_models_dev_cache(models, now)
        return models, {"status": "fresh", "fetched_at": now}
    except (httpx.HTTPError, ValueError, OSError) as exc:
        if cached:
            return cached, {"status": "stale", "fetched_at": fetched_at,
                            "detail": str(exc)[:160]}
        return {}, {"status": "unavailable", "fetched_at": 0, "detail": str(exc)[:160]}


def _catalog_input_modalities(entry: dict) -> list[str]:
    modalities = entry.get("modalities") or {}
    inputs = modalities.get("input") if isinstance(modalities, dict) else []
    return [str(item) for item in inputs] if isinstance(inputs, list) else []


def _vision_candidates(deployments: list[dict], catalog: dict) -> list[dict]:
    registered: dict[str, set[str]] = {}
    for deployment in deployments:
        name = str(deployment.get("model_name") or "").strip()
        if not name:
            continue
        upstream = str((deployment.get("litellm_params") or {}).get("model") or "")
        registered.setdefault(name, set()).add(upstream.removeprefix("openai/"))

    by_basename: dict[str, list[tuple[str, dict]]] = {}
    for model_id, entry in catalog.items():
        by_basename.setdefault(model_id.rsplit("/", 1)[-1].lower(), []).append((model_id, entry))

    candidates = []
    for name, upstreams in sorted(registered.items()):
        keys = {name.lower(), *(item.lower() for item in upstreams if item)}
        matched: dict[str, dict] = {}
        for key in keys:
            if key in catalog:
                matched[key] = catalog[key]
            for model_id, entry in by_basename.get(key.rsplit("/", 1)[-1], []):
                matched[model_id] = entry
        catalog_matches = [{
            "id": model_id,
            "name": entry.get("name") or model_id,
            "input_modalities": _catalog_input_modalities(entry),
        } for model_id, entry in sorted(matched.items())]
        image_matches = [item for item in catalog_matches if "image" in item["input_modalities"]]
        capability = "image" if image_matches else ("text_only" if catalog_matches else "unknown")
        candidates.append({"model": name, "upstreams": sorted(item for item in upstreams if item),
                           "capability": capability, "catalog_matches": catalog_matches})
    return candidates


def _probe_png_data_url() -> str:
    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data) & 0xffffffff
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    width = height = 32
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


async def probe_vision_model(model: str) -> tuple[bool, str]:
    code, body = await ll_json("POST", "/v1/chat/completions", json={
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": _probe_png_data_url()}},
            {"type": "text", "text": "Reply with the dominant color in one word."},
        ]}],
        "max_tokens": 16,
    })
    if code == 200 and isinstance(body, dict) and body.get("choices"):
        return True, "ok"
    detail = body.get("error") if isinstance(body, dict) else body
    return False, str(detail)[:240]


async def api_mcp_vision(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    catalog, catalog_state = await models_dev_catalog(
        force=request.method == "GET" and request.query_params.get("refresh") == "1")
    candidates = _vision_candidates(await litellm_deployments(), catalog)
    selected = read_vision_conf()
    registered = {candidate["model"] for candidate in candidates}
    selected = {**selected, "valid": bool(selected.get("model") in registered)} if selected else {}
    if request.method == "GET":
        return JSONResponse({"selected": selected, "candidates": candidates,
                             "catalog": catalog_state})

    try:
        body = await request.json()
        model = str(body["model"]).strip()
        catalog_id = str(body.get("catalog_id") or "").strip()
    except (ValueError, KeyError, TypeError):
        return jerr("bad request: expect {model, catalog_id?}", 400)
    candidate = next((item for item in candidates if item["model"] == model), None)
    if candidate is None:
        return jerr(f"model {model} is not registered", 404)

    matches = candidate["catalog_matches"]
    image_matches = [item for item in matches if "image" in item["input_modalities"]]
    if catalog_id:
        entry = catalog.get(catalog_id)
        matched_ids = {item["id"] for item in image_matches}
        if catalog_id not in matched_ids or not isinstance(entry, dict):
            return jerr(f"models.dev model {catalog_id} does not match registered model {model}", 400)
        if "image" not in _catalog_input_modalities(entry):
            return jerr(f"models.dev model {catalog_id} does not support image input", 400)
        source = "models.dev"
    elif image_matches:
        if len(image_matches) > 1:
            return jerr("multiple image-capable catalog matches; catalog_id is required", 409)
        catalog_id, source = image_matches[0]["id"], "models.dev"
    elif matches:
        return jerr(f"model {model} is cataloged without image input", 400)
    else:
        ok, detail = await probe_vision_model(model)
        if not ok:
            return jerr(f"vision probe failed for {model}: {detail}", 422)
        source = "live_probe"

    config = {"model": model, "source": source, "updated_at": int(time.time())}
    if catalog_id:
        config["catalog_id"] = catalog_id
    write_vision_conf(config)
    return JSONResponse({"ok": True, "selected": {**config, "valid": True}})

def valid_mcp_groups(entry: dict) -> list[str]:
    groups = entry.get("groups", [])
    if not isinstance(groups, list):
        return []
    return sorted({group for group in groups if isinstance(group, str) and group})


def mask_entry(e: dict) -> dict:
    ak = e.get("api_key") or ""
    return {"name": e.get("name"), "url": e.get("url"),
            "api_key_last4": f"…{ak[-4:]}" if len(ak) >= 8 else (ak or "未配置"),
            "prefix": e.get("prefix", f"{e.get('name')}_"),
            "groups": valid_mcp_groups(e)}


def mcp_counts_by_group(entries: list[dict] | None = None) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in entries if entries is not None else read_mcp_conf():
        for group in valid_mcp_groups(entry):
            counts[group] = counts.get(group, 0) + 1
    return counts


class MCPRegistryError(RuntimeError):
    pass


class MCPMetadataError(RuntimeError):
    pass


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _registry_snapshot(create: bool = False) -> dict:
    """Read only a regular, non-symlink registry after forcing the required mode."""
    if not os.path.lexists(EXTERNAL_MCP_CONF):
        if not create:
            return {"exists": False, "bytes": b"", "sha256": hashlib.sha256(b"").hexdigest(),
                    "inode": None, "mode": 0o600, "uid": None, "gid": None}
        EXTERNAL_MCP_CONF.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(EXTERNAL_MCP_CONF, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, b"[]\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_directory(EXTERNAL_MCP_CONF.parent)
    try:
        lst = os.lstat(EXTERNAL_MCP_CONF)
    except OSError as exc:
        raise MCPRegistryError("registry unavailable") from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise MCPRegistryError("registry must be a regular file")
    fd = os.open(EXTERNAL_MCP_CONF, os.O_RDWR | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_ino != lst.st_ino:
            raise MCPRegistryError("registry changed during validation")
        os.fchmod(fd, 0o600)
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = []
        while True:
            chunk = os.read(fd, 64 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
        return {"exists": True, "bytes": raw, "sha256": hashlib.sha256(raw).hexdigest(),
                "inode": st.st_ino, "mode": 0o600, "uid": st.st_uid, "gid": st.st_gid}
    finally:
        os.close(fd)


def _write_registry_bytes(snapshot: dict, data: bytes, restore: bool = False) -> dict:
    """Overwrite the validated target inode, fsyncing bytes and directory metadata."""
    if not snapshot["exists"]:
        snapshot = _registry_snapshot(create=True)
    fd = os.open(EXTERNAL_MCP_CONF, os.O_RDWR | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_ino != snapshot["inode"]:
            raise MCPRegistryError("registry changed before write")
        if restore and snapshot["uid"] is not None and (st.st_uid != snapshot["uid"] or st.st_gid != snapshot["gid"]):
            os.fchown(fd, snapshot["uid"], snapshot["gid"])
        os.ftruncate(fd, 0)
        offset = 0
        while offset < len(data):
            offset += os.write(fd, data[offset:])
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_directory(EXTERNAL_MCP_CONF.parent)
    written = _registry_snapshot()
    if (written["bytes"] != data or written["mode"] != 0o600
            or (restore and (written["uid"] != snapshot["uid"] or written["gid"] != snapshot["gid"]))):
        raise MCPRegistryError("registry write verification failed")
    return written


def read_mcp_conf() -> list[dict]:
    try:
        snapshot = _registry_snapshot()
        if not snapshot["exists"]:
            return []
        data = json.loads(snapshot["bytes"])
        return data if isinstance(data, list) else []
    except (MCPRegistryError, OSError, json.JSONDecodeError):
        return []


def write_mcp_conf(entries: list[dict], expected: dict | None = None) -> dict:
    current = _registry_snapshot()
    if expected is not None:
        if expected["exists"] and (not current["exists"] or current["inode"] != expected["inode"]
                                    or not hmac.compare_digest(current["sha256"], expected["sha256"])):
            raise MCPRegistryError("registry changed before commit")
        if not expected["exists"] and current["exists"]:
            raise MCPRegistryError("registry created before commit")
    if not current["exists"]:
        current = _registry_snapshot(create=True)
    data = (json.dumps(entries, ensure_ascii=False, indent=2) + "\n").encode()
    return _write_registry_bytes(current, data)


def restart_mcp_hub() -> str:
    try:
        r = subprocess.run(MCP_RESTART_CMD, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return "restart timed out"
    return "ok" if r.returncode == 0 else (r.stderr.strip()[:200] or f"exit {r.returncode}")


async def mcp_hub_ready(expected_sha256: str, expected_owners: dict[str, str] | None = None) -> bool:
    deadline = time.monotonic() + MCP_HUB_READY_TIMEOUT
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            async with httpx.AsyncClient(timeout=min(2.0, remaining)) as client:
                r = await client.get(f"{MCP_HUB_URL}/internal/config-state")
            state = r.json() if r.status_code == 200 else {}
            owners = state.get("tools") if isinstance(state.get("tools"), dict) else {}
            exact = expected_owners is None or owners == expected_owners
            if r.status_code == 200 and state.get("ok") is True and exact and hmac.compare_digest(
                    str(state.get("sha256") or ""), expected_sha256):
                return True
        except (httpx.HTTPError, ValueError):
            pass
        await asyncio.sleep(min(MCP_HUB_READY_POLL_INTERVAL, max(0, deadline - time.monotonic())))


async def apply_mcp_conf(entries: list[dict], expected_owners: dict[str, str] | None = None) -> tuple[bool, str]:
    """配置与运行态同步提交；任一步失败都恢复原字节并重启旧运行态。"""
    try:
        previous = _registry_snapshot()
        candidate = write_mcp_conf(entries, expected=previous)
    except MCPRegistryError:
        return False, "registry validation failed"
    expected_sha256 = candidate["sha256"]
    restart = restart_mcp_hub()
    ready = restart == "ok" and await mcp_hub_ready(expected_sha256, expected_owners)
    if ready:
        return True, "ok"
    try:
        current = _registry_snapshot()
        if current["inode"] != candidate["inode"] or not hmac.compare_digest(current["sha256"], candidate["sha256"]):
            return False, "mcp-hub attestation failed; registry changed before rollback"
        if previous["exists"]:
            _write_registry_bytes(previous, previous["bytes"], restore=True)
        else:
            EXTERNAL_MCP_CONF.unlink(missing_ok=True)
            _fsync_directory(EXTERNAL_MCP_CONF.parent)
    except (MCPRegistryError, OSError):
        return False, "mcp-hub attestation failed; registry restore failed"
    restore_restart = restart_mcp_hub()
    reason = restart if restart != "ok" else "mcp-hub readiness check failed"
    if restore_restart != "ok":
        reason += f"; prior runtime restart failed: {restore_restart}"
    elif not await mcp_hub_ready(previous["sha256"]):
        reason += "; prior runtime readiness check failed"
    return False, reason


def mcp_client(url: str, api_key: str, timeout: int):
    """Create the FastMCP client lazily so the console still starts without its optional dependency."""
    from fastmcp import Client
    from fastmcp.client.auth import BearerAuth
    return Client(url, auth=BearerAuth(api_key) if api_key else None, timeout=timeout)


def _mcp_exception_chain(exc: BaseException) -> list[BaseException]:
    pending, seen, chain = [exc], set(), []
    while pending and len(chain) < 32:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        pending.extend(item for item in (current.__cause__, current.__context__) if item is not None)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
    return chain


def mcp_preflight_failure(exc: Exception) -> tuple[str, int, str]:
    """Map upstream failures to safe administrator-facing categories without echoing credentials."""
    chain = _mcp_exception_chain(exc)
    details = " ".join(str(item).lower() for item in chain)
    statuses = [getattr(item, "status_code", None) or getattr(getattr(item, "response", None), "status_code", None)
                for item in chain]
    if any(status in (401, 403) for status in statuses) or re.search(r"\b(401|403)\b", details) or any(
            marker in details for marker in ("unauthorized", "forbidden", "authentication", "authorization")):
        return "auth", 401, "MCP 预检鉴权失败，请检查 Bearer 凭据。"
    if any(isinstance(item, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException)) for item in chain) or any(
            marker in details for marker in ("timeout", "timed out")):
        return "timeout", 504, "MCP 预检超时，请检查上游可达性后重试。"
    if any(marker in details for marker in ("tls", "ssl", "certificate", "x509")):
        return "tls", 502, "MCP 预检 TLS 校验失败，请检查上游证书。"
    if any(marker in details for marker in (
            "protocol", "json-rpc", "initialize", "invalid response", "parse error", "decode")):
        return "protocol", 422, "MCP 预检协议不兼容，请确认上游支持 Streamable HTTP MCP。"
    return "network", 502, "MCP 预检无法连接上游，请检查 URL、网络和服务状态。"


def _schema_depth(value: object, depth: int = 0) -> int:
    if not isinstance(value, (dict, list)):
        return depth
    children = value.values() if isinstance(value, dict) else value
    return max([depth] + [_schema_depth(child, depth + 1) for child in children])


def mcp_tool_metadata(tools: list) -> list[dict]:
    """Normalize bounded, serializable discovery data before any registry mutation."""
    if not tools or len(tools) > MCP_MAX_DISCOVERED_TOOLS:
        raise MCPMetadataError("tool count")
    metadata = []
    for tool in tools:
        name = str(getattr(tool, "name", "") or "")
        if not name or len(name) > 96:
            raise MCPMetadataError("tool name")
        schema = getattr(tool, "inputSchema", None) or {"type": "object", "properties": {}}
        try:
            schema_bytes = json.dumps(schema, ensure_ascii=False, separators=(",", ":")).encode()
            normalized_schema = json.loads(schema_bytes)
        except (TypeError, ValueError) as exc:
            raise MCPMetadataError("tool schema") from exc
        if len(schema_bytes) > MCP_MAX_SCHEMA_BYTES or _schema_depth(normalized_schema) > MCP_MAX_SCHEMA_DEPTH:
            raise MCPMetadataError("tool schema bounds")
        metadata.append({"name": name, "description": str(getattr(tool, "description", "") or "")[:500],
                         "input_schema": normalized_schema})
    try:
        if len(json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode()) > MCP_MAX_METADATA_BYTES:
            raise MCPMetadataError("metadata bounds")
    except TypeError as exc:
        raise MCPMetadataError("metadata serialization") from exc
    return metadata


async def preflight_external_mcp(url: str, api_key: str) -> tuple[list[dict] | None, tuple[str, int, str] | None]:
    """Initialize an external MCP and verify that it exposes at least one tool before mutation."""
    try:
        async with asyncio.timeout(MCP_PREFLIGHT_TIMEOUT):
            async with mcp_client(url, api_key, MCP_PREFLIGHT_TIMEOUT) as client:
                tools = list(await client.list_tools())
        if not tools:
            return None, ("zero_tools", 422, "MCP 预检未发现可用工具，请检查上游 tools/list 响应。")
        metadata = mcp_tool_metadata(tools)
    except MCPMetadataError:
        return None, ("metadata", 422, "MCP 工具元数据超过注册限制，请缩小上游 tools/list 响应。")
    except Exception as exc:  # External MCP failures are expected; never return raw upstream details.
        return None, mcp_preflight_failure(exc)
    return metadata, None


async def preflight_mcp_entries(entries: list[dict]) -> tuple[dict[str, list[dict]] | None, dict[str, str] | None,
                                                                 tuple[str, int, str] | None]:
    discovered: dict[str, list[dict]] = {}
    owners = {"analyze_image": "builtin", "upload_image": "builtin"}
    for entry in entries:
        name = str(entry.get("name") or "")
        tools, failure = await preflight_external_mcp(str(entry.get("url") or ""), str(entry.get("api_key") or ""))
        if failure is not None:
            return None, None, failure
        discovered[name] = tools or []
        prefix = str(entry.get("prefix") or f"{name}_")
        for tool in tools or []:
            identity = prefix + tool["name"]
            if identity in owners:
                return None, None, ("collision", 422, "MCP 工具前缀与现有工具冲突，请调整前缀或上游工具。")
            owners[identity] = name
    return discovered, owners, None


async def api_mcp(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    snap = await group_snapshot()
    group_names = sorted(snap["groups"])
    vision = read_vision_conf()
    return JSONResponse({
        "builtin": {"tool": "analyze_image(question, image_url | image_base64[, mime_type])",
                    "model": vision.get("model") or "未配置",
                    "endpoint": "/mcp（Streamable HTTP + Bearer）",
                    "boundary": "以调用者 Key 回调回环模型通道，凭据不出网关（C5）"},
        "external": [mask_entry(e) for e in read_mcp_conf()],
        "groups": group_names,
        "upload": {"endpoint": "POST /mcp/upload（multipart file=，同一 Key）",
                   "ttl": "30 分钟", "limit": "≤10MB，jpg/png/webp/gif（内嵌 Base64 同限）"},
    })


@serialized_mcp_mutation
async def api_mcp_register(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        name, url, api_key = body["name"], body["url"], body.get("api_key") or ""
        prefix = body.get("prefix") or f"{name}_"
        groups = body["groups"] if "groups" in body else []
    except (ValueError, KeyError):
        return jerr("bad request: expect {name, url, api_key?, prefix?}", 400)
    if not NAME_RE.fullmatch(name or ""):
        return jerr("bad name ([a-zA-Z0-9_-]{1,32})", 400)
    if not url.startswith(("http://", "https://")):
        return jerr("bad url", 400)
    if not re.fullmatch(r"[a-z0-9_]{1,16}", prefix or ""):
        return jerr("bad prefix ([a-z0-9_]{1,16})", 400)
    if (not isinstance(groups, list)
            or any(not isinstance(g, str) or g == "default" or not GROUP_RE.fullmatch(g)
                   for g in groups)):
        return jerr("bad groups list", 400)
    groups = sorted(set(groups))
    known_groups = set((await group_snapshot())["groups"])
    unknown = sorted(set(groups) - known_groups)
    if unknown:
        return jerr(f"unknown groups: {unknown}", 400)
    entries = read_mcp_conf()
    if any(e["name"] == name for e in entries):
        return jerr(f"mcp {name} already registered", 409)
    entries.append({"name": name, "url": url, "api_key": api_key, "prefix": prefix,
                    "groups": groups})
    discovered, expected_owners, failure = await preflight_mcp_entries(entries)
    if failure is not None:
        category, status, message = failure
        return JSONResponse({"error": message, "category": category}, status_code=status)
    ok, restart = await apply_mcp_conf(entries, expected_owners)
    if not ok:
        return jerr(f"mcp-hub 更新失败，配置已恢复：{restart}", 502)
    return JSONResponse({"ok": True, "restart": restart,
                         "note": "已重启 mcp-hub 生效；进行中的工具调用会被中断",
                         "tools": (discovered or {}).get(name, [])})


@serialized_mcp_mutation
async def api_mcp_groups(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        body = await request.json()
        name = body["name"]
        groups = body["groups"] if "groups" in body else []
    except (ValueError, KeyError):
        return jerr("bad request: expect {name, groups:[]}", 400)
    if (not isinstance(groups, list)
            or any(not isinstance(g, str) or g == "default" or not GROUP_RE.fullmatch(g)
                   for g in groups)):
        return jerr("bad groups list", 400)
    groups = sorted(set(groups))
    known_groups = set((await group_snapshot())["groups"])
    unknown = sorted(set(groups) - known_groups)
    if unknown:
        return jerr(f"unknown groups: {unknown}", 400)
    entries = read_mcp_conf()
    entry = next((e for e in entries if e.get("name") == name), None)
    if entry is None:
        return jerr(f"mcp {name} not registered", 404)
    entry["groups"] = groups
    ok, restart = await apply_mcp_conf(entries)
    if not ok:
        return jerr(f"mcp-hub 更新失败，配置已恢复：{restart}", 502)
    return JSONResponse({"ok": True, "groups": groups, "restart": restart})


@serialized_mcp_mutation
async def api_mcp_remove(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        name = (await request.json())["name"]
    except (ValueError, KeyError):
        return jerr("bad request: expect {name}", 400)
    entries = read_mcp_conf()
    kept = [e for e in entries if e["name"] != name]
    if len(kept) == len(entries):
        return jerr(f"mcp {name} not registered", 404)
    ok, restart = await apply_mcp_conf(kept)
    if not ok:
        return jerr(f"mcp-hub 更新失败，配置已恢复：{restart}", 502)
    return JSONResponse({"ok": True, "restart": restart})


async def api_mcp_tools(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    vision_model = read_vision_conf().get("model") or "未配置"
    tools = [{"name": "analyze_image", "source": "内建",
              "description": f"视觉识别（{vision_model}）：image_url 或 image_base64"},
             {"name": "upload_image", "source": "内建",
              "description": "本地图 Base64 → 30 分钟临时 URL（issue #71）"}]
    for e in read_mcp_conf():
        prefix = e.get("prefix", f"{e['name']}_")
        try:
            from fastmcp import Client
            from fastmcp.client.auth import BearerAuth
            async with Client(e["url"], auth=BearerAuth(e["api_key"]) if e.get("api_key") else None,
                              timeout=15) as client:
                listed = await client.list_tools()
            tools += [{"name": f"{prefix}{t.name}", "source": e["name"],
                       "description": (t.description or "")[:120]} for t in listed]
        except Exception as exc:  # 单个外部服务不可达不阻断整体预览
            tools.append({"name": f"{prefix}*", "source": e["name"],
                          "description": f"不可达：{str(exc)[:120]}"})
    return JSONResponse({"tools": tools})


async def api_mcp_usage(request: Request) -> Response:
    sess = await require(request)
    if isinstance(sess, JSONResponse):
        return sess
    try:
        days = min(max(int(request.query_params.get("days", 1)), 1), 90)
    except ValueError:
        days = 1
    start, _ = usage_window(days)
    cutoff = int(start.replace(tzinfo=timezone.utc).timestamp())
    try:
        with sqlite3.connect(f"file:{MCP_USAGE_DB}?mode=ro", uri=True) as db:
            rows = db.execute("SELECT key_hash, tool, ts FROM usage WHERE ts >= ? ORDER BY ts",
                              (int(cutoff),)).fetchall()
    except sqlite3.Error as exc:
        return jerr(f"MCP 用量数据库不可读：{exc}", 500)
    alias_of = {k.get("token"): k.get("key_alias") or "?" for k in await key_list_full()}
    agg: dict[tuple, int] = {}
    for kh, tool, _ts in rows:
        agg[(kh, tool)] = agg.get((kh, tool), 0) + 1
    keys_map: dict[str, dict] = {}
    for (kh, tool), n in agg.items():
        entry = keys_map.setdefault(kh, {"alias": match_alias(kh, alias_of), "tools": {}})
        entry["tools"][tool] = n
    return JSONResponse({"keys": [{"key_hash": kh, **v, "total": sum(v["tools"].values())}
                                  for kh, v in keys_map.items()]})


def match_alias(short_hash: str, alias_of: dict) -> str:
    """usage.db 只存 sha256 前 16 位，用前缀匹配回找 Key 别名。"""
    for full, alias in alias_of.items():
        if str(full).startswith(short_hash):
            return alias
    return f"…{short_hash[-4:]}"


# ---------------------------------------------------------------- 组装

async def console_redirect(request: Request) -> Response:
    return RedirectResponse("/console/", status_code=307)


# 未登录可取的静态资源（登录页本体 + 样式 + 图标）；其余页面源码一律会话门禁，
# 避免内部拓扑/组件名/策略文案经公开 URL 外泄（安全收敛，对应评审意见「对外尽量少暴露内部信息」）
PUBLIC_STATIC = {"login.html", "admin-login.html", "assets/portal.css", "favicon.ico",
                 "manifest.webmanifest"}
# 品牌图标族整目录公开：favicon / manifest / PWA 图标在登录页就需要加载（issue #41）
PUBLIC_STATIC_PREFIX = "assets/brand/"


async def console_static(request: Request) -> Response:
    rel = request.path_params.get("rest", "").lstrip("/")
    if rel == "":
        rel = "index.html"
    if (rel not in PUBLIC_STATIC and not rel.startswith(PUBLIC_STATIC_PREFIX)
            and session_of(request) is None):
        return RedirectResponse("/console/login.html", status_code=302)
    target = (STATIC_DIR / rel).resolve()
    root = STATIC_DIR.resolve()
    if root not in target.parents or not target.is_file():
        return jerr("not found", 404)
    # no-store：控制台页面/JS 迭代频繁且用户极少，直接不缓存，每次导航拿新文件。
    # 踩坑记录（2026-08-15）：无 Cache-Control 时浏览器启发式缓存旧页面；改 no-cache
    # 后，修复前已缓存的条目不带该指令仍可能被沿用——过渡期用户继续拿到旧代码，
    # 故最终采用 no-store 一劳永逸
    return FileResponse(target, headers={"Cache-Control": "no-store"})


try:
    import native as native_api
except ModuleNotFoundError:
    from console import native as native_api


import logging
logging.getLogger("uvicorn.access").addFilter(native_api.NativeAccessLogFilter())


try:
    from billing import Billing
except ModuleNotFoundError:
    from console.billing import Billing

billing = Billing(STATE_DIR)


async def api_billing(request):
    return await billing.handle(request, sys.modules[__name__])


async def api_native(request):
    return await native_api.native(request, sys.modules[__name__])


async def api_native_usage(request):
    return await native_api.usage(request, sys.modules[__name__])


api_routes = [
    Route("/console/api/billing/{op}", api_billing, methods=["GET", "POST"]),
    Route("/native/v1/{path:path}", api_native, methods=["GET", "POST"]),
    Route("/console/api/native/usage", api_native_usage, methods=["GET"]),
    Route("/internal/cloud/{ident}/v1/{path:path}", internal_cloud, methods=["GET", "POST"]),
    Route("/console/api/cloud/proxies", api_cloud_proxies, methods=["GET", "POST"]),
    Route("/console/api/cloud", api_cloud_accounts, methods=["GET", "POST"]),
    Route("/console/api/login", api_login, methods=["POST"]),
    Route("/console/api/admin-login/state", api_admin_login_state, methods=["GET"]),
    Route("/console/api/admin-login", api_admin_login, methods=["POST"]),
    Route("/console/api/2fa", api_2fa, methods=["GET"]),
    Route("/console/api/2fa/setup", api_2fa_setup, methods=["POST"]),
    Route("/console/api/2fa/confirm", api_2fa_confirm, methods=["POST"]),
    Route("/console/api/2fa/disable", api_2fa_disable, methods=["POST"]),
    Route("/console/api/logout", api_logout, methods=["POST"]),
    Route("/console/api/me", api_me, methods=["GET"]),
    Route("/console/api/overview", api_overview, methods=["GET"]),
    Route("/console/api/metrics/query", api_metrics_query, methods=["GET"]),
    Route("/console/api/metrics/range", api_metrics_range, methods=["GET"]),
    Route("/console/api/usage", api_usage, methods=["GET"]),
    Route("/console/api/usage/logs", api_usage_logs, methods=["GET"]),
    Route("/console/api/requests/live", api_live_requests, methods=["GET"]),
    Route("/console/api/requests/history", api_request_history, methods=["GET"]),
    Route("/console/api/requests/detail", api_request_detail, methods=["GET"]),
    Route("/console/api/requests/backends", api_request_backends, methods=["GET"]),
    Route("/console/api/conversation-monitor/policy", api_conversation_monitor_policy, methods=["GET", "PUT"]),
    Route("/console/api/context-optimization/policy", api_context_optimization_policy, methods=["GET", "PUT"]),
    Route("/console/api/conversation-monitor/summary", api_conversation_monitor_summary, methods=["GET"]),
    Route("/console/api/conversation-monitor/records", api_conversation_monitor_records, methods=["GET"]),
    Route("/console/api/conversation-monitor/records/{request_id}", api_conversation_monitor_detail, methods=["GET"]),
    Route("/console/api/conversation-monitor/stream", api_conversation_monitor_stream, methods=["GET"]),
    Route("/console/api/sites", api_sites, methods=["GET"]),
    Route("/console/api/sites/token", api_sites_token, methods=["POST"]),
    Route("/console/api/sites/direct", api_sites_direct, methods=["POST"]),
    Route("/console/api/sites/direct/probe", api_sites_direct_probe, methods=["POST"]),
    Route("/console/api/sites/revoke", api_sites_revoke, methods=["POST"]),
    Route("/console/api/sites/groups", api_sites_groups, methods=["POST"]),
    Route("/console/api/sites/probe", api_sites_probe, methods=["GET"]),
    Route("/console/api/sites/models", api_sites_models, methods=["POST"]),
    Route("/console/api/sites/models/refresh", api_sites_models_refresh, methods=["POST"]),
    Route("/console/api/sites/models/delete", api_sites_models_delete, methods=["POST"]),
    Route("/console/api/groups", api_groups, methods=["GET"]),
    Route("/console/api/groups/create", api_groups_create, methods=["POST"]),
    Route("/console/api/groups/rename", api_groups_rename, methods=["POST"]),
    Route("/console/api/groups/delete", api_groups_delete, methods=["POST"]),
    Route("/console/api/models", api_models, methods=["GET"]),
    Route("/console/api/models/alias", api_models_alias, methods=["POST"]),
    Route("/console/api/keys", api_keys, methods=["GET"]),
    Route("/console/api/keys/create", api_keys_create, methods=["POST"]),
    Route("/console/api/keys/reveal", api_keys_reveal, methods=["POST"]),
    Route("/console/api/keys/import", api_keys_import, methods=["POST"]),
    Route("/console/api/keys/update", api_keys_update, methods=["POST"]),
    Route("/console/api/keys/block", api_keys_block, methods=["POST"]),
    Route("/console/api/keys/unblock", api_keys_unblock, methods=["POST"]),
    Route("/console/api/keys/delete", api_keys_delete, methods=["POST"]),
    Route("/console/api/my", api_my, methods=["GET"]),
    Route("/console/api/mcp", api_mcp, methods=["GET"]),
    Route("/console/api/mcp/vision", api_mcp_vision, methods=["GET", "POST"]),
    Route("/console/api/mcp/register", api_mcp_register, methods=["POST"]),
    Route("/console/api/mcp/groups", api_mcp_groups, methods=["POST"]),
    Route("/console/api/mcp/remove", api_mcp_remove, methods=["POST"]),
    Route("/console/api/mcp/tools", api_mcp_tools, methods=["GET"]),
    Route("/console/api/mcp/usage", api_mcp_usage, methods=["GET"]),
]

@asynccontextmanager
async def console_lifespan(app):
    async def cleanup_live_metadata():
        while True:
            await asyncio.to_thread(prune_expired, LIVE_REQUESTS_DB)
            await asyncio.sleep(60)
    cleanup = asyncio.create_task(cleanup_live_metadata())
    # This service runs one uvicorn worker per state directory.
    billing.ledger.recover()
    price_refresh = asyncio.create_task(billing.daily())
    try:
        yield
    finally:
        price_refresh.cancel()
        with suppress(asyncio.CancelledError):
            await price_refresh
        cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup


app = Starlette(lifespan=console_lifespan, routes=api_routes + [
    Route("/console", console_redirect),
    Route("/console/{rest:path}", console_static, methods=["GET", "HEAD"]),
])

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("CONSOLE_PORT", "8300")), log_level="info")

"""Native provider API: fail-closed virtual-key authorization and isolated audit."""
import hashlib
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
try:
    import billing_gateway
except ModuleNotFoundError:
    from console import billing_gateway
from starlette.responses import JSONResponse, Response, StreamingResponse

PATHS = {"chat/completions": "openai", "completions": "openai", "responses": "openai",
         "embeddings": "openai", "messages": "anthropic", "messages/count_tokens": "anthropic"}
HEADERS = {"content-type", "accept", "anthropic-version", "anthropic-beta", "openai-organization", "openai-project", "openai-beta", "idempotency-key", "x-client-request-id"}
TARGETS = {"openai": "https://api.openai.com", "anthropic": "https://api.anthropic.com"}


def err(message, status):
    return JSONResponse({"error": message}, status_code=status)


def authorized(info, model):
    if not isinstance(info, dict) or info.get("blocked") or info.get("is_disabled"):
        return False
    # Inherited policies cannot be enforced on the direct provider path.
    for name in ("max_budget", "soft_budget", "tpm_limit", "rpm_limit", "budget_duration", "model_max_budget", "model_rpm_limit", "model_tpm_limit", "team_id", "organization_id", "user_id", "permissions", "allowed_cache_controls"):
        if info.get(name) not in (None, {}, []):
            return False
    for field, value in info.items():
        name = field.lower()
        if name == "soft_budget_cooldown" and value in (False, None):
            continue
        if name != "budget_reset_at" and ("budget" in name or name.endswith("_limit") or name in {"max_parallel_requests", "allowed_model_region"}) and value not in (None, {}, []):
            return False
    expiry = info.get("expires")
    if expiry:
        try:
            when = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
            if when.tzinfo is None or when <= datetime.now(timezone.utc):
                return False
        except (ValueError, TypeError, AttributeError):
            return False
    models = info.get("models")
    return isinstance(models, list) and (not models or model in models)


def model_body(body):
    # Reject duplicate fields, including nested ones; keep every original byte when
    # no alias rewrite is needed. Locate the top-level value with a JSON decoder.
    def unique(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                raise ValueError("duplicate field")
            d[k] = v
        return d
    text = body.decode("utf-8")
    obj = json.loads(text, object_pairs_hook=unique)
    if not isinstance(obj, dict) or not isinstance(obj.get("model"), str) or not obj["model"]:
        raise ValueError("missing model")
    decoder = json.JSONDecoder()
    pos = len(text) - len(text.lstrip()) + 1
    while True:
        while text[pos].isspace() or text[pos] == ',': pos += 1
        key, pos = decoder.raw_decode(text, pos)
        while text[pos].isspace() or text[pos] == ':': pos += 1
        start = pos
        _, pos = decoder.raw_decode(text, pos)
        if key == "model":
            return obj["model"], text, start, pos


def init_db(path):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS native_usage (id INTEGER PRIMARY KEY, timestamp REAL NOT NULL, key_hash TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL, status INTEGER, duration_ms INTEGER, input_tokens INTEGER, output_tokens INTEGER)")
    os.chmod(path, 0o600)


def update_db(path, ident, status, elapsed, tokens):
    with sqlite3.connect(path) as db:
        db.execute("UPDATE native_usage SET status=?, duration_ms=?, input_tokens=?, output_tokens=? WHERE id=?", (status, elapsed, tokens.get('input'), tokens.get('output'), ident))


def read_tokens(data, tokens):
    try:
        obj = json.loads(data)
        usage = obj.get('usage') or (obj.get('message') or {}).get('usage') or (obj.get('response') or {}).get('usage') or {}
        for out, names in (("input", ("input_tokens", "prompt_tokens")), ("output", ("output_tokens", "completion_tokens"))):
            for name in names:
                if type(usage.get(name)) is int:
                    tokens[out] = usage[name]
    except (ValueError, TypeError, AttributeError):
        pass


async def native(request, console):
    path = request.path_params['path']
    provider = PATHS.get(path)
    if not provider: return err('unsupported path', 404)
    auth = request.headers.get('authorization', '')
    xkey = request.headers.get('x-api-key', '')
    key = auth[7:] if auth.lower().startswith('bearer ') else xkey
    if not key or (auth and xkey) or (auth and not auth.lower().startswith('bearer ')) or key == console.LITELLM_MASTER_KEY:
        return err('invalid key', 401)
    # No credential may be supplied through the URL. Avoid forwarding arbitrary
    # vendor authentication variants as well as standard parameter names.
    for k, _ in request.query_params.multi_items():
        n = k.lower().replace('-', '_')
        if 'key' in n or 'token' in n or 'auth' in n or 'secret' in n or 'credential' in n:
            return err('credential query parameter forbidden', 400)
    code, data = await console.ll_json('GET', '/key/info', key=key)
    if code != 200: return err('invalid key' if code in (401, 403, 404) else 'authorization unavailable', 401 if code in (401, 403, 404) else 503)
    info = data.get('info', data.get('key_info')) if isinstance(data, dict) else None
    try:
        body = await request.body()
        model, text, start, end = model_body(body)
    except (ValueError, UnicodeDecodeError, IndexError, RecursionError):
        return err('invalid request body', 400)
    if not authorized(info, model): return err('key not authorized for native access', 403)
    metadata = info.get('metadata') or {}
    if not isinstance(metadata, dict): return err('invalid key policy', 403)
    group = metadata.get('group') or 'default'
    if not isinstance(group, str): return err('invalid key policy', 403)
    if not console._cloud_store: return err('account unavailable', 503)
    matches = []
    for account in console._cloud_store.all():
        if not account.get('enabled') or account.get('provider') != provider or group not in account.get('groups', []): continue
        for m in account.get('models', []):
            if m.get('name') == model: matches.append((account, m.get('upstream_model')))
    if not matches:
        # Console aliases are LiteLLM deployments cloned from a cloud account.
        # Only accept mappings that still point to an enabled model on that
        # account and retain its group; never trust a deployment's API key.
        code, catalog = await console.ll_json('GET', '/model/info')
        if code != 200 or not isinstance(catalog, dict) or not isinstance(catalog.get('data'), list):
            return err('model catalog unavailable', 503)
        for dep in catalog['data']:
            if not isinstance(dep, dict) or dep.get('model_name') != model:
                continue
            params = dep.get('litellm_params') or {}
            if not isinstance(params, dict): continue
            for account in console._cloud_store.all():
                if not account.get('enabled') or account.get('provider') != provider or group not in account.get('groups', []): continue
                if group != 'default' and group not in (params.get('tags') or []): continue
                if not console.cloud_owns_dep(account, dep): continue
                target = params.get('model')
                for configured in account.get('models', []):
                    upstream = configured.get('upstream_model')
                    if target == provider + '/' + str(upstream): matches.append((account, upstream))
    if len(matches) != 1 or not isinstance(matches[0][1], str): return err('model unavailable', 403)
    account, upstream = matches[0]
    try:
        proxy = console.cloud_account_proxy_url(account)
    except (ValueError, KeyError, TypeError, RuntimeError):
        return err('proxy unavailable', 503)
    if upstream != model:
        body = (text[:start] + json.dumps(upstream, ensure_ascii=False) + text[end:]).encode('utf-8')
    headers = {k: v for k, v in request.headers.items() if k.lower() in HEADERS}
    headers['accept-encoding'] = 'identity'
    headers['authorization' if provider == 'openai' else 'x-api-key'] = ('Bearer ' if provider == 'openai' else '') + account['key']
    if provider == 'anthropic': headers.setdefault('anthropic-version', '2023-06-01')
    dbpath = console.STATE_DIR / 'native-usage.db'
    started = time.monotonic()
    try:
        init_db(dbpath)
        with sqlite3.connect(dbpath) as db:
            ident = db.execute('INSERT INTO native_usage(timestamp,key_hash,model,provider) VALUES(?,?,?,?)', (time.time(), hashlib.sha256(key.encode()).hexdigest(), model, provider)).lastrowid
    except sqlite3.Error:
        return err('usage unavailable', 503)
    tokens = {}
    billing_path = '/v1/' + path
    ticket, billing_error = billing_gateway.reserve(getattr(console, 'billing', None), account, billing_path, body)
    if billing_error:
        update_db(dbpath, ident, billing_error.status_code, int((time.monotonic()-started)*1000), tokens)
        return billing_error
    sent = False
    try:
        client = httpx.AsyncClient(proxy=proxy, trust_env=False, follow_redirects=False, timeout=httpx.Timeout(600, connect=10))
        url = TARGETS[provider] + '/v1/' + path
        req = client.build_request('POST', url, params=list(request.query_params.multi_items()), headers=headers, content=body)
        sent = True
        upstream_response = await client.send(req, stream=True, follow_redirects=False)
    except (httpx.HTTPError, ValueError, ImportError):
        if 'client' in locals(): await client.aclose()
        billing_gateway.finish(ticket, 'frozen' if sent else 'released', {}, 'connection_error' if sent else 'pre_send_error')
        update_db(dbpath, ident, 502, int((time.monotonic()-started)*1000), tokens)
        return err('upstream connection failed', 502)
    except BaseException:
        try:
            if 'client' in locals(): await client.aclose()
        finally:
            billing_gateway.finish(ticket, 'frozen' if sent else 'released', {}, 'connection_error' if sent else 'pre_send_error')
        raise
    status = upstream_response.status_code
    safe_headers = {k: v for k, v in upstream_response.headers.items()
                    if (k.lower() in {'content-type', 'cache-control', 'content-encoding', 'request-id', 'x-request-id', 'retry-after'}
                        or k.lower().startswith(('x-ratelimit-', 'ratelimit-', 'x-rate-limit-', 'rate-limit-')))
                    and account['key'] not in v and key not in v}
    if status >= 300:
        billing_gateway.finish(ticket, 'frozen', {}, 'upstream_error')
    if 300 <= status < 400:
        await upstream_response.aclose(); await client.aclose()
        update_db(dbpath, ident, 502, int((time.monotonic()-started)*1000), tokens)
        return err('upstream redirect rejected', 502)
    if status >= 400:
        try:
            data = await upstream_response.aread()
        finally:
            await upstream_response.aclose(); await client.aclose()
            update_db(dbpath, ident, status, int((time.monotonic()-started)*1000), tokens)
        if safe_headers.get('content-encoding', 'identity').lower() not in ('identity', ''):
            return err('encoded upstream error unavailable', status)
        for secret in (account['key'], key):
            for variant in (secret, quote(secret, safe=''), json.dumps(secret)[1:-1], json.dumps(secret)[1:-1].replace('/', r'\/')):
                data = data.replace(variant.encode(), b'[redacted]')
        return Response(data, status_code=status, headers=safe_headers)
    async def stream():
        buffer = b''
        try:
            async for chunk in upstream_response.aiter_raw():
                buffer += chunk
                # Retain only bounded data for usage parsing; never store payloads.
                if b'\n' in buffer:
                    lines = buffer.split(b'\n'); buffer = lines.pop()
                    for line in lines:
                        if line.startswith(b'data:'): read_tokens(line[5:].strip(), tokens)
                if len(buffer) > 4_000_000: buffer = b''
                yield chunk
            read_tokens(buffer, tokens)
        finally:
            await upstream_response.aclose(); await client.aclose()
            update_db(dbpath, ident, status, int((time.monotonic()-started)*1000), tokens)
    return billing_gateway.wrap(StreamingResponse(stream(), status_code=status, headers=safe_headers), ticket, provider, billing_path)


async def usage(request, console):
    session = await console.require(request)
    if isinstance(session, JSONResponse): return session
    path = console.STATE_DIR / 'native-usage.db'
    try:
        init_db(path)
        with sqlite3.connect(path) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute('SELECT * FROM native_usage ORDER BY id DESC LIMIT 500')]
    except sqlite3.Error:
        return err('usage unavailable', 503)
    return JSONResponse({'records': rows})


class NativeAccessLogFilter(logging.Filter):
    """Uvicorn's access log otherwise includes the complete query string."""
    def filter(self, record):
        args = record.args
        return not (isinstance(args, tuple) and len(args) >= 3 and str(args[2]).startswith('/native/v1/'))

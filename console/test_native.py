import asyncio
import json
from types import SimpleNamespace

import httpx
from starlette.applications import Starlette
from starlette.routing import Route

import native


def test_native_authorization_limits_and_expiration():
    base = {'models': ['gpt'], 'metadata': {'group': 'team'}}
    assert native.authorized({**base, 'budget_reset_at': '2030-01-01T00:00:00Z', 'soft_budget_cooldown': False, 'user_id': None}, 'gpt')
    for field, value in [('blocked', True), ('is_disabled', True), ('max_budget', 1), ('soft_budget_cooldown', True), ('rpm_limit', 1), ('team_id', 'team'), ('user_id', 'user-with-possible-inherited-policy'), ('expires', '2000-01-01T00:00:00Z')]:
        assert not native.authorized({**base, field: value}, 'gpt')
    assert not native.authorized(base, 'other')
    assert not native.authorized({**base, 'expires': 'bad'}, 'gpt')


def test_native_body_preserves_and_checks_duplicates():
    raw = b' \r\n { "other": {"x": 4}, "model" : "alias", "stream": true }'
    name, text, start, end = native.model_body(raw)
    assert name == 'alias'
    assert (text[:start] + json.dumps('upstream') + text[end:]).encode() == raw.replace(b'"alias"', b'"upstream"')
    try:
        native.model_body(b'{"model":"a","model":"b"}')
        assert False
    except ValueError:
        pass


def test_native_forward_permissions_stream_errors_and_usage(tmp_path, monkeypatch):
    async def run():
        info = {'models': ['alias'], 'metadata': {'group': 'team'}}
        calls = []
        reservations = []
        class Billing:
            def reserve(self, account, path, body):
                record = [path, body, None]
                reservations.append(record)
                class Ticket:
                    def finish(self, status, usage, reason): record[2] = (status, usage, reason)
                return Ticket()
        deployments = []
        accounts = [{'enabled': True, 'provider': 'openai', 'groups': ['team'], 'models': [{'name': 'alias', 'upstream_model': 'gpt-real'}], 'key': 'provider-secret'}]
        class Store:
            def all(self): return accounts
        async def ll(method, path, key=None):
            if path == '/model/info':
                return 200, {'data': deployments}
            assert (method, path, key) == ('GET', '/key/info', 'virtual-secret')
            return 200, {'info': info}
        console = SimpleNamespace(billing=Billing(), LITELLM_MASTER_KEY='master', ll_json=ll, _cloud_store=Store(), STATE_DIR=tmp_path, cloud_account_proxy_url=lambda a: 'http://proxy:1234', cloud_owns_dep=lambda account, dep: dep['litellm_params'].get('api_base') == 'cloud-account')
        real_client = httpx.AsyncClient
        class BytesStream(httpx.AsyncByteStream):
            def __init__(self, data): self.data = data
            async def __aiter__(self): yield self.data
        async def handler(req):
            calls.append(req)
            if req.url.params.get('fail'):
                return httpx.Response(429, stream=BytesStream(b'provider-secret virtual-secret'), headers={'content-type': 'text/plain'})
            names = b'"input_tokens":4,"output_tokens":7' if req.url.path.endswith('/responses') else b'"prompt_tokens":4,"completion_tokens":7'
            return httpx.Response(200, stream=BytesStream(b'data: {"usage":{' + names + b'}}\n\ndata: [DONE]\n\n'), headers={'content-type': 'text/event-stream', 'x-request-id': 'req-1', 'request-id': 'req-2', 'retry-after': '2', 'x-ratelimit-remaining-requests': '12'})
        def factory(**kw):
            assert kw['proxy'] == 'http://proxy:1234'
            return real_client(transport=httpx.MockTransport(handler))
        async def endpoint(req):
            return await native.native(req, console)
        app = Starlette(routes=[Route('/native/v1/{path:path}', endpoint, methods=['POST'])])
        async with real_client(transport=httpx.ASGITransport(app=app), base_url='http://local') as client:
            monkeypatch.setattr(native.httpx, 'AsyncClient', factory)
            headers = {'authorization': 'Bearer virtual-secret', 'content-type': 'application/json', 'OpenAI-Beta': 'assistants=v2', 'Idempotency-Key': 'idem', 'X-Client-Request-Id': 'client-req'}
            response = await client.post('/native/v1/chat/completions?trace=yes', headers=headers, content=b'{ "model" : "alias" }')
            assert response.status_code == 200 and response.text.endswith('data: [DONE]\n\n')
            assert calls[0].url.params['trace'] == 'yes' and calls[0].headers['authorization'] == 'Bearer provider-secret'
            assert calls[0].content == b'{ "model" : "gpt-real" }'
            assert calls[0].headers['openai-beta'] == 'assistants=v2'
            assert calls[0].headers['idempotency-key'] == 'idem'
            assert calls[0].headers['x-client-request-id'] == 'client-req'
            assert response.headers['x-request-id'] == 'req-1' and response.headers['request-id'] == 'req-2'
            assert response.headers['retry-after'] == '2' and response.headers['x-ratelimit-remaining-requests'] == '12'
            response = await client.post('/native/v1/chat/completions?fail=1', headers=headers, content=b'{"model":"alias"}')
            assert response.status_code == 429 and response.text == '[redacted] [redacted]'
            response = await client.post('/native/v1/chat/completions?api_key=evil', headers=headers, content=b'{"model":"alias"}')
            assert response.status_code == 400
            response = await client.post('/native/v1/messages', headers=headers, content=b'{"model":"alias"}')
            assert response.status_code == 403
            info['metadata']['group'] = 'other'
            response = await client.post('/native/v1/chat/completions', headers=headers, content=b'{"model":"alias"}')
            assert response.status_code == 403
            info['metadata']['group'] = 'team'
            info['models'] = ['other-alias']
            deployments.append({'model_name': 'other-alias', 'litellm_params': {'api_base': 'cloud-account', 'model': 'openai/gpt-real', 'tags': ['team']}})
            response = await client.post('/native/v1/responses', headers=headers, content=b'{"model":"other-alias"}')
            assert response.status_code == 200 and calls[-1].content == b'{"model":"gpt-real"}'
        import sqlite3
        with sqlite3.connect(tmp_path / 'native-usage.db') as db:
            records = db.execute('select status,input_tokens,output_tokens from native_usage order by id').fetchall()
        assert records == [(200, 4, 7), (429, None, None), (200, 4, 7)]
        assert len(calls) == 3
        assert reservations[0] == ['/v1/chat/completions', b'{ "model" : "gpt-real" }', ('settled', {'prompt_tokens': 4, 'completion_tokens': 7}, 'complete')]
        assert reservations[1][2] == ('frozen', {}, 'upstream_error')
        assert reservations[2][2] == ('settled', {'input_tokens': 4, 'output_tokens': 7}, 'complete')
    asyncio.run(run())


def test_native_models_authorization_pagination_and_proxy(tmp_path):
    async def run():
        accounts = [
            {'enabled': True, 'provider': 'anthropic', 'groups': ['team'], 'models': [{'name': 'a'}, {'name': 'b'}, {'name': 'c'}], 'key': 'secret'},
            {'enabled': True, 'provider': 'openai', 'groups': ['team'], 'models': [{'name': 'open'}], 'key': 'secret'},
            {'enabled': True, 'provider': 'anthropic', 'groups': ['other'], 'models': [{'name': 'hidden'}], 'key': 'secret'},
        ]
        info = {'models': ['a', 'b', 'open'], 'metadata': {'group': 'team'}}
        async def ll(method, path, **kwargs): return (200, {'data': []}) if path == '/model/info' else (200, {'info': info})
        console = SimpleNamespace(LITELLM_MASTER_KEY='master', ll_json=ll, _cloud_store=SimpleNamespace(all=lambda: accounts), STATE_DIR=tmp_path, cloud_account_proxy_url=lambda a: None, cloud_owns_dep=lambda a, d: False)
        async def endpoint(req): return await native.native(req, console)
        app = Starlette(routes=[Route('/native/v1/{path:path}', endpoint, methods=['GET'])])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://local') as client:
            r = await client.get('/native/v1/models?limit=1', headers={'x-api-key': 'virtual'})
            assert r.status_code == 200 and r.json()['data'][0]['id'] == 'a' and r.json()['has_more']
            r = await client.get('/native/v1/models?after_id=a&limit=1', headers={'x-api-key': 'virtual'})
            assert [m['id'] for m in r.json()['data']] == ['b'] and not r.json()['has_more']
            r = await client.get('/native/v1/models', headers={'Authorization': 'Bearer virtual'})
            assert [m['id'] for m in r.json()['data']] == ['open'] and r.json()['object'] == 'list'
            r = await client.get('/native/v1/models?api_key=secret', headers={'x-api-key': 'virtual'})
            assert r.status_code == 400
            def fail(a): raise ValueError('private')
            console.cloud_account_proxy_url = fail
            assert (await client.get('/native/v1/models', headers={'x-api-key': 'virtual'})).status_code == 503
        import sqlite3
        with sqlite3.connect(tmp_path / 'native-usage.db') as db:
            events = db.execute('select path,model,status,reason from native_events').fetchall()
        assert events[-1] == ('/native/v1/models', '', 503, 'proxy unavailable')
        assert 'secret' not in str(events) and 'virtual' not in str(events)
    asyncio.run(run())

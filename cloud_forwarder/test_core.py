import asyncio

import httpx
import pytest

from cloud_forwarder.core import Account, forward, proxy_url


def test_cloud_proxy_url_encodes_credentials_and_rejects_authority_injection():
    assert proxy_url("http", "proxy.example", 8080, "a@b", "p:/") == "http://a%40b:p%3A%2F@proxy.example:8080"
    assert proxy_url("direct", "", 0) is None
    for host in ("proxy.example@evil", "evil/path", "evil:123"):
        with pytest.raises(ValueError):
            proxy_url("socks5", host, 1080)


def test_cloud_forward_account_isolation_and_redirect_rejection():
    async def run():
        seen = []

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"data: ok\n\n"

        def factory(**options):
            assert options["trust_env"] is False
            assert options["follow_redirects"] is False
            seen.append(options["proxy"])

            def handle(req):
                seen.append((req.url.host, req.headers.get("authorization"), req.headers.get("x-api-key")))
                if req.url.path.endswith("/models"):
                    return httpx.Response(302, headers={"location": "https://evil.example/"})
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream())

            return httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)

        async def one(account, path):
            result = await forward(account, "POST", path, [], {"authorization": "Bearer attacker"}, b"{}", client_factory=factory)
            return b"".join([c async for c in result.body_iterator])

        bodies = await asyncio.gather(one(Account("openai", "openai-secret", "http://proxy:1"), "/v1/chat/completions"),
                                      one(Account("anthropic", "anthropic-secret"), "/v1/messages"))
        assert bodies == [b"data: ok\n\n", b"data: ok\n\n"]
        assert ("api.openai.com", "Bearer openai-secret", None) in seen
        assert ("api.anthropic.com", None, "anthropic-secret") in seen
        assert "http://proxy:1" in seen and None in seen
        redirect = await forward(Account("openai", "openai-secret"), "GET", "/v1/models", [], {}, b"", client_factory=factory)
        assert redirect.status_code == 502
        denied = await forward(Account("openai", "openai-secret"), "GET", "/v1/other", [], {}, b"", client_factory=factory)
        assert denied.status_code == 404

    asyncio.run(run())


def test_cloud_authenticated_http_and_socks_proxies(tmp_path):
    import base64
    import ssl
    import subprocess

    cert, key = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=api.openai.com', '-addext', 'subjectAltName=DNS:api.openai.com,DNS:api.anthropic.com',
                    '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True)

    async def run():
        seen = []
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)

        async def upstream(reader, writer):
            data = await reader.readuntil(b'\r\n\r\n')
            seen.append(data.lower())
            size = next((int(line.split(b':', 1)[1]) for line in data.split(b'\r\n') if line.lower().startswith(b'content-length:')), 0)
            if size:
                await reader.readexactly(size)
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: 10\r\nConnection: close\r\n\r\ndata: ok\n\n')
            await writer.drain()
            writer.close()

        target = await asyncio.start_server(upstream, '127.0.0.1', 0, ssl=ctx)
        target_port = target.sockets[0].getsockname()[1]

        async def pipe(reader, writer):
            try:
                while chunk := await reader.read(65536):
                    writer.write(chunk)
                    await writer.drain()
            except (OSError, ConnectionError):
                pass
            finally:
                writer.close()

        async def tunnel(reader, writer):
            first = await reader.readexactly(1)
            if first == b'\x05':
                n = (await reader.readexactly(1))[0]
                await reader.readexactly(n)
                writer.write(b'\x05\x02'); await writer.drain()
                ver, n = await reader.readexactly(2)
                user = await reader.readexactly(n)
                n = (await reader.readexactly(1))[0]
                password = await reader.readexactly(n)
                if (ver, user, password) != (1, b'user', b'pass'):
                    writer.write(b'\x01\x01'); await writer.drain(); writer.close(); return
                writer.write(b'\x01\x00'); await writer.drain()
                ver, cmd, _, atyp = await reader.readexactly(4)
                if atyp == 3:
                    n = (await reader.readexactly(1))[0]; dest = await reader.readexactly(n)
                elif atyp == 1:
                    dest = await reader.readexactly(4)
                else:
                    raise AssertionError('unexpected address type')
                port = await reader.readexactly(2)
                seen.append((b'socks', dest, port))
                writer.write(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00'); await writer.drain()
            else:
                request = first + await reader.readuntil(b'\r\n\r\n')
                seen.append(request)
                expected = b'proxy-authorization: basic ' + base64.b64encode(b'user:pass')
                if expected.lower() not in request.lower():
                    writer.write(b'HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n'); await writer.drain(); writer.close(); return
                writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n'); await writer.drain()
            r2, w2 = await asyncio.open_connection('127.0.0.1', target_port)
            await asyncio.gather(pipe(reader, w2), pipe(r2, writer))

        proxy = await asyncio.start_server(tunnel, '127.0.0.1', 0)
        proxy_port = proxy.sockets[0].getsockname()[1]
        def factory(**kwargs):
            return httpx.AsyncClient(**kwargs, verify=str(cert))
        try:
            for scheme, provider, path, secret in [('http', 'openai', '/v1/chat/completions', 'openai-key'),
                                                     ('socks5', 'anthropic', '/v1/messages', 'anthropic-key')]:
                url = proxy_url(scheme, '127.0.0.1', proxy_port, 'user', 'pass')
                response = await forward(Account(provider, secret, url), 'POST', path, [], {}, b'{}', client_factory=factory)
                assert response.status_code == 200
                assert b''.join([part async for part in response.body_iterator]) == b'data: ok\n\n'
            failed = await forward(Account('openai', 'fake', proxy_url('http', '127.0.0.1', proxy_port, 'user', 'bad')),
                                   'GET', '/v1/models', [], {}, b'', client_factory=factory)
            assert failed.status_code == 502
            assert any(isinstance(x, bytes) and b'authorization: bearer openai-key' in x for x in seen)
            assert any(isinstance(x, bytes) and b'x-api-key: anthropic-key' in x for x in seen)
            assert any(isinstance(x, tuple) and x[0] == b'socks' and x[1] == b'api.anthropic.com' for x in seen)
        finally:
            proxy.close(); target.close()
            await proxy.wait_closed(); await target.wait_closed()

    asyncio.run(run())

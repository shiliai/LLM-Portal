"""Account-scoped official API forwarding primitives.

The caller supplies an account from a trusted encrypted store and performs
internal authentication before invoking these functions. This module is not
an independently deployable service.
"""
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

import httpx
from starlette.responses import JSONResponse, StreamingResponse


@dataclass(frozen=True)
class Account:
    provider: str
    key: str = field(repr=False)
    proxy_url: str | None = field(default=None, repr=False)


_TARGETS = {"openai": "https://api.openai.com", "anthropic": "https://api.anthropic.com"}
_PATHS = {
    "openai": {("GET", "/v1/models"), ("POST", "/v1/chat/completions"),
               ("POST", "/v1/completions"), ("POST", "/v1/embeddings"),
               ("POST", "/v1/responses")},
    "anthropic": {("GET", "/v1/models"), ("POST", "/v1/messages"),
                  ("POST", "/v1/messages/count_tokens")},
}
_FORWARDED_HEADERS = {"content-type", "accept", "anthropic-version", "anthropic-beta", "openai-organization", "openai-project"}


def proxy_url(scheme: str, host: str, port: int, username: str = "", password: str = "") -> str | None:
    """Construct an account-local proxy URL without accepting a path or authority injection."""
    if scheme == "direct":
        if host or port or username or password:
            raise ValueError("direct connection cannot have proxy fields")
        return None
    if scheme not in {"http", "socks5"} or not isinstance(host, str) or not host or any(c in host for c in "/@?#[]:") or any(ord(c) <= 32 or ord(c) == 127 for c in host):
        raise ValueError("invalid proxy")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("invalid proxy port")
    if not isinstance(username, str) or not isinstance(password, str) or (password and not username):
        raise ValueError("invalid proxy credentials")
    auth = f"{quote(username, safe='')}:{quote(password, safe='')}@" if username else ""
    return f"{scheme}://{auth}{host}:{port}"


async def forward(account: Account, method: str, path: str, query: list[tuple[str, str]], headers, body: bytes,
                  *, client_factory=httpx.AsyncClient):
    """Return a streamed response. Never inherit environment proxies or follow redirects."""
    if account.provider not in _TARGETS or (method, path) not in _PATHS[account.provider]:
        return JSONResponse({"error": "unsupported upstream path"}, status_code=404)
    if not account.key or any(c in account.key for c in "\r\n"):
        return JSONResponse({"error": "invalid account"}, status_code=503)
    out_headers = {k.lower(): v for k, v in headers.items() if k.lower() in _FORWARDED_HEADERS}
    if account.provider == "openai":
        out_headers["authorization"] = "Bearer " + account.key
    else:
        out_headers["x-api-key"] = account.key
        out_headers.setdefault("anthropic-version", "2023-06-01")
    url = _TARGETS[account.provider] + path
    if query:
        url += "?" + urlencode(query)
    try:
        client = client_factory(proxy=account.proxy_url, trust_env=False, follow_redirects=False,
                                timeout=httpx.Timeout(600, connect=10))
    except (ValueError, ImportError):
        return JSONResponse({"error": "proxy configuration unavailable"}, status_code=502)
    try:
        request = client.build_request(method, url, headers=out_headers, content=body)
        response = await client.send(request, stream=True, follow_redirects=False)
    except (httpx.HTTPError, ValueError):
        await client.aclose()
        return JSONResponse({"error": "upstream connection failed"}, status_code=502)
    if 300 <= response.status_code < 400:
        await response.aclose()
        await client.aclose()
        return JSONResponse({"error": "upstream redirect rejected"}, status_code=502)
    if response.status_code >= 400:
        status = response.status_code
        await response.aclose()
        await client.aclose()
        return JSONResponse({"error": "upstream request failed"}, status_code=status)

    async def stream():
        try:
            async for chunk in response.aiter_raw():
                yield chunk
        finally:
            await response.aclose()
            await client.aclose()

    safe_headers = {k: v for k, v in response.headers.items() if k.lower() in {"content-type", "content-encoding", "cache-control"}}
    return StreamingResponse(stream(), status_code=response.status_code, headers=safe_headers)

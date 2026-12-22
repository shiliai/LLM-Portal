"""Pre-authorize cloud inference and settle only from complete provider usage."""
import json
import zlib

from starlette.responses import JSONResponse, StreamingResponse


FREE_PATHS = {'/v1/models', '/v1/messages/count_tokens'}
MAX_CAPTURE = 4_000_000


def reserve(service, account, path, body):
    if path in FREE_PATHS:
        return None, None
    if service is None:
        return None, JSONResponse({'error': 'billing unavailable'}, status_code=503)
    try:
        ticket = service.reserve(account, path, body)
        if ticket is None or not callable(getattr(ticket, 'finish', None)):
            return None, JSONResponse({'error': 'billing unavailable'}, status_code=503)
        return ticket, None
    except ValueError as exc:
        message = str(exc)
        if message == 'unknown account':
            return None, JSONResponse({'error': 'account budget not configured', 'reason': 'budget_unconfigured'}, status_code=402)
        if message == 'insufficient available budget':
            return None, JSONResponse({'error': 'insufficient available budget', 'reason': 'insufficient_budget'}, status_code=402)
        if message in {'model price unavailable', 'missing price', 'missing cache read price', 'missing cache write price', 'unpriced request'}:
            return None, JSONResponse({'error': 'model pricing unavailable', 'reason': 'missing_price'}, status_code=422)
        return None, JSONResponse({'error': 'unsupported or invalid billing request parameters', 'reason': 'unsupported_parameters'}, status_code=400)
    except Exception:
        return None, JSONResponse({'error': 'billing unavailable'}, status_code=503)


def finish(ticket, status, usage, reason):
    if ticket is not None:
        try:
            ticket.finish(status, usage, reason)
        except Exception:
            # The reservation remains unresolved for reconciliation. Never expose
            # accounting internals or retry an uncertain transition here.
            pass


def merge(dst, src):
    for key, value in src.items():
        if isinstance(value, dict):
            child = dst.setdefault(key, {})
            if not isinstance(child, dict):
                dst[key] = child = {}
            merge(child, value)
        else:
            dst[key] = value


class UsageCapture:
    def __init__(self, provider, path, content_type, encoding=''):
        self.provider, self.path = provider, path
        self.sse = 'text/event-stream' in content_type.lower()
        self.buffer = b''
        self.event = []
        self.usage = {}
        self.terminal = False
        self.failed = False
        self.decoder = None
        if encoding.lower() in ('gzip', 'x-gzip'):
            self.decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif encoding.lower() == 'deflate':
            self.decoder = zlib.decompressobj()
        elif encoding.lower() not in ('', 'identity'):
            self.failed = True

    def parse(self, data):
        if data == b'[DONE]':
            self.terminal = True
            return
        try:
            obj = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            self.failed = True
            return
        if not isinstance(obj, dict):
            self.failed = True
            return
        if obj.get('type') in ('error', 'response.failed', 'response.incomplete') or obj.get('error'):
            self.failed = True
            return
        if obj.get('type') in ('message_stop', 'response.completed'):
            self.terminal = True
        for item in (obj, obj.get('message'), obj.get('response')):
            if isinstance(item, dict) and isinstance(item.get('usage'), dict):
                merge(self.usage, item['usage'])

    def feed(self, chunk):
        if self.failed: return
        try:
            if self.decoder:
                chunk = self.decoder.decompress(chunk, MAX_CAPTURE + 1)
                if self.decoder.unconsumed_tail:
                    self.failed = True
                    return
            self.buffer += chunk
            if len(self.buffer) > MAX_CAPTURE:
                self.failed = True
                self.buffer = b''
                return
            if self.sse:
                while b'\n' in self.buffer:
                    line, self.buffer = self.buffer.split(b'\n', 1)
                    line = line.rstrip(b'\r')
                    if not line:
                        if self.event:
                            self.parse(b'\n'.join(self.event))
                            self.event = []
                    elif line.startswith(b'data:'):
                        self.event.append(line[5:].lstrip(b' '))
                        if sum(map(len, self.event)) > MAX_CAPTURE:
                            self.failed = True
                            return
        except (ValueError, zlib.error):
            self.failed = True

    def complete(self):
        if self.decoder and not self.decoder.eof:
            self.failed = True
        if not self.sse and not self.failed:
            self.parse(self.buffer)
            self.terminal = True
        if self.failed or not self.terminal:
            return None
        usage = self.usage
        if self.provider == 'anthropic':
            required = ('input_tokens', 'output_tokens')
        elif self.path == '/v1/embeddings':
            required = ('prompt_tokens',)
        elif self.path == '/v1/responses':
            required = ('input_tokens', 'output_tokens')
        else:
            required = ('prompt_tokens', 'completion_tokens')
        if any(type(usage.get(k)) is not int or usage[k] < 0 for k in required):
            return None
        return usage


def wrap(response, ticket, provider, path):
    """Observe streamed bytes without changing them; freeze ambiguous outcomes."""
    if ticket is None:
        return response
    if response.status_code >= 300 or not hasattr(response, 'body_iterator'):
        finish(ticket, 'frozen', {}, 'upstream_error')
        return response
    capture = UsageCapture(provider, path, response.headers.get('content-type', ''), response.headers.get('content-encoding', ''))
    original = response.body_iterator
    async def body():
        completed = False
        try:
            async for chunk in original:
                capture.feed(chunk)
                yield chunk
            completed = True
        finally:
            try:
                if hasattr(original, 'aclose'):
                    await original.aclose()
            finally:
                if not completed:
                    finish(ticket, 'frozen', capture.usage, 'stream_incomplete')
                else:
                    usage = capture.complete()
                    if usage is None:
                        finish(ticket, 'frozen', capture.usage, 'usage_missing')
                    else:
                        finish(ticket, 'settled', usage, 'complete')
    response.body_iterator = body()
    return response

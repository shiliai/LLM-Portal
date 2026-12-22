import asyncio
import gzip
from types import SimpleNamespace

from starlette.responses import StreamingResponse

import billing_gateway as gateway


class Ticket:
    def __init__(self): self.calls = []
    def finish(self, status, usage, reason): self.calls.append((status, usage, reason))


def test_billing_gateway_anthropic_stream_merges_cache_usage_without_altering_bytes():
    async def run():
        data = (b'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":3,"cache_creation":{"ephemeral_5m_input_tokens":2}}}}\n\n'
                b'data: {"type":"message_delta","usage":{"output_tokens":4}}\n\n'
                b'data: {"type":"message_stop"}\n\n')
        compressed = gzip.compress(data)
        async def source():
            for i in range(0, len(compressed), 13): yield compressed[i:i+13]
        ticket = Ticket()
        resp = gateway.wrap(StreamingResponse(source(), media_type='text/event-stream', headers={'content-encoding': 'gzip'}), ticket, 'anthropic', '/v1/messages')
        out = b''.join([chunk async for chunk in resp.body_iterator])
        assert out == compressed
        assert ticket.calls == [('settled', {'input_tokens': 10, 'cache_read_input_tokens': 3, 'cache_creation': {'ephemeral_5m_input_tokens': 2}, 'output_tokens': 4}, 'complete')]
    asyncio.run(run())


def test_billing_gateway_missing_usage_disconnect_and_denials():
    async def run():
        async def partial():
            yield b'data: {"usage":{"prompt_tokens":5}}\n\n'
            yield b'data: [DONE]\n\n'
        ticket = Ticket()
        resp = gateway.wrap(StreamingResponse(partial(), media_type='text/event-stream'), ticket, 'openai', '/v1/chat/completions')
        await resp.body_iterator.__anext__()
        await resp.body_iterator.aclose()
        assert ticket.calls == [('frozen', {'prompt_tokens': 5}, 'stream_incomplete')]
        ticket = Ticket()
        resp = gateway.wrap(StreamingResponse(partial(), media_type='text/event-stream'), ticket, 'openai', '/v1/chat/completions')
        _ = [chunk async for chunk in resp.body_iterator]
        assert ticket.calls == [('frozen', {'prompt_tokens': 5}, 'usage_missing')]
    asyncio.run(run())
    assert gateway.reserve(None, {}, '/v1/messages', b'{}')[1].status_code == 503
    def deny(*args): raise ValueError('secret details')
    err = gateway.reserve(SimpleNamespace(reserve=deny), {}, '/v1/messages', b'{}')[1]
    assert err.status_code == 400 and b'secret' not in err.body
    def insufficient(*args): raise ValueError('insufficient available budget')
    assert gateway.reserve(SimpleNamespace(reserve=insufficient), {}, '/v1/messages', b'{}')[1].status_code == 402
    def unconfigured(*args): raise ValueError('unknown account')
    assert gateway.reserve(SimpleNamespace(reserve=unconfigured), {}, '/v1/messages', b'{}')[1].status_code == 402
    def missing(*args): raise ValueError('model price unavailable')
    assert gateway.reserve(SimpleNamespace(reserve=missing), {}, '/v1/messages', b'{}')[1].status_code == 422
    assert gateway.reserve(None, {}, '/v1/messages/count_tokens', b'{}') == (None, None)

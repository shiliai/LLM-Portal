"""Protocol parsing and ASGI disconnect handling for scheduled generation."""
from __future__ import annotations

import asyncio
import json
from typing import Callable

from starlette.responses import Response

SSE_START_BYTES = 512 * 1024
SSE_EVENT_BYTES = 256 * 1024


def obj(value) -> dict:
    return value if isinstance(value, dict) else {}


def items(value) -> list:
    return value if isinstance(value, list) else []


def text_output(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def json_object(raw: bytes) -> dict:
    try:
        return obj(json.loads(raw))
    except (ValueError, RecursionError):
        return {}


def completed_json(body: dict, proto: str) -> bool:
    if body.get("error") or body.get("type") == "error":
        return False
    if proto == "anthropic":
        return body.get("type") == "message" and isinstance(body.get("content"), list)
    choices = items(body.get("choices"))
    return bool(choices) and all(isinstance(obj(choice).get("message"), dict) for choice in choices)


def _openai_message_output(message: dict) -> bool:
    if any(text_output(message.get(k)) for k in ("content", "reasoning_content", "reasoning", "refusal")):
        return True
    if text_output(obj(message.get("audio")).get("data")):
        return True
    if any(text_output(obj(part).get("text")) or text_output(obj(part).get("refusal"))
           for part in items(message.get("content"))):
        return True
    functions = [obj(obj(call).get("function")) for call in items(message.get("tool_calls"))]
    functions.append(obj(message.get("function_call")))
    return any(text_output(f.get("name")) or text_output(f.get("arguments")) for f in functions)


def _openai_output(data: dict) -> bool:
    return any(_openai_message_output(obj(obj(choice).get("delta"))) for choice in items(data.get("choices")))


def _anthropic_block_output(block: dict) -> bool:
    return (
        text_output(block.get("text"))
        or text_output(block.get("thinking"))
        or (block.get("type") in ("tool_use", "server_tool_use") and text_output(block.get("name")))
        or (block.get("type") == "redacted_thinking" and text_output(block.get("data")))
    )


def useful_json_output(body: dict, proto: str) -> bool:
    """Require usable material for first-output metrics and prefix credit."""
    if proto == "anthropic":
        return any(_anthropic_block_output(obj(block)) for block in items(body.get("content")))
    return any(_openai_message_output(obj(obj(choice).get("message"))) for choice in items(body.get("choices")))


def _anthropic_output(data: dict) -> bool:
    kind = data.get("type")
    if kind == "content_block_delta":
        delta = obj(data.get("delta"))
        return any(text_output(delta.get(k)) for k in ("text", "thinking", "partial_json"))
    if kind == "content_block_start":
        return _anthropic_block_output(obj(data.get("content_block")))
    return False


class StreamProgress:
    """Bounded SSE parsing over complete events, including cross-chunk data lines."""

    def __init__(self, proto: str, on_first: Callable[[], None]):
        self.proto = proto
        self.on_first = on_first
        self.useful = self.complete = self.failed = False
        self.line = bytearray()
        self.parts: list[bytes] = []
        self.size = 0
        self.skip_line = False

    def _event(self):
        body = b"\n".join(self.parts)
        self.parts.clear()
        self.size = 0
        if self.proto == "openai" and body == b"[DONE]":
            self.complete = True
            return
        data = json_object(body)
        kind = data.get("type")
        self.complete |= self.proto == "anthropic" and kind == "message_stop"
        self.failed |= bool(data.get("error")) or kind == "error"
        if self.failed or self.useful or self.complete:
            return
        effective = _anthropic_output if self.proto == "anthropic" else _openai_output
        if effective(data):
            self.useful = True
            self.on_first()

    def feed(self, chunk: bytes):
        lines = chunk.split(b"\n")
        for index, part in enumerate(lines):
            if len(self.line) + len(part) > SSE_EVENT_BYTES:
                self.skip_line = True
                self.line.clear()
            if not self.skip_line:
                self.line.extend(part)
            if index == len(lines) - 1:
                break
            if self.skip_line:
                self.parts.clear()
                self.size = SSE_EVENT_BYTES
            else:
                line = bytes(self.line).rstrip(b"\r")
                if not line:
                    self._event()
                elif line.startswith(b"data:"):
                    self.size += len(line)
                    if self.size <= SSE_EVENT_BYTES:
                        self.parts.append(line[5:].lstrip(b" "))
                    else:
                        self.parts.clear()
            self.line.clear()
            self.skip_line = False


class DisconnectAwareResponse(Response):
    """Own the request task and its upstream connection across both ASGI phases."""

    def __init__(self, operation):
        self.operation = operation

    async def __call__(self, scope, receive, send):
        async def disconnect():
            while (await receive())["type"] != "http.disconnect":
                pass

        work = asyncio.create_task(self.operation(send))
        watcher = asyncio.create_task(disconnect())
        try:
            await asyncio.wait((work, watcher), return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                await work
            else:
                await watcher
        finally:
            for task in (work, watcher):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, watcher, return_exceptions=True)

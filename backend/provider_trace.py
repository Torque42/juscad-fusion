"""Capture each Responses API HTTP attempt after SDK serialization and before parsing."""

import asyncio
import json
import re
from contextlib import aclosing, contextmanager
from contextvars import ContextVar

from httpx2 import AsyncByteStream, Response
from openai import DefaultAsyncHttpxClient

from .diagnostics import event


_step = ContextVar("provider_step", default=None)


@contextmanager
def tracing_step(store, run, step):
    token = _step.set((store, run, step))
    try:
        yield
    finally:
        _step.reset(token)


def sse_data_frames(body, *, include_trailing=False):
    offset = 0
    fields = []
    for line in body.splitlines(keepends=True):
        content = line.rstrip(b"\r\n")
        if not content and fields:
            yield fields
            fields = []
        elif content.startswith(b"data:"):
            fields.append((offset, offset + len(line), content[5:].removeprefix(b" "), line[len(content):]))
        offset += len(line)
    if include_trailing and fields:
        yield fields


def redact_stream(body, credential):
    if not credential:
        return body
    groups = {}
    for fields in sse_data_frames(body, include_trailing=True):
        data = b"\n".join(field[2] for field in fields)
        if b'"delta"' not in data:
            continue
        try:
            item = json.loads(data)
        except (ValueError, RecursionError):
            continue
        if isinstance(item, dict) and isinstance(item.get("delta"), str):
            key = tuple(item.get(name) for name in ("type", "item_id", "output_index", "content_index", "summary_index"))
            if all(value is None or isinstance(value, (str, int)) for value in key):
                groups.setdefault(key, []).append((fields, item))
    edits = []
    secret = re.escape(credential.decode())
    for parts in groups.values():
        matches = iter(re.finditer(secret, "".join(item["delta"] for _, item in parts)))
        match = next(matches, None)
        offset = 0
        for fields, item in parts:
            delta = item["delta"]
            end = offset + len(delta)
            cursor = 0
            cleaned = []
            while end > offset and match and match.start() < end:
                start = max(0, match.start() - offset)
                cleaned.append(delta[cursor:start])
                if match.start() >= offset:
                    cleaned.append("[REDACTED]")
                cursor = min(len(delta), match.end() - offset)
                if match.end() > end:
                    break
                match = next(matches, None)
            if cursor:
                item["delta"] = "".join(cleaned) + delta[cursor:]
                start, stop, _, newline = fields[0]
                edits.append((start, stop, b"data: " + json.dumps(item).encode() + newline))
                edits.extend((start, stop, b"") for start, stop, _, _ in fields[1:])
            offset = end
    if edits:
        redacted = bytearray()
        offset = 0
        for start, end, field in sorted(edits):
            redacted.extend(body[offset:start])
            redacted.extend(field)
            offset = end
        redacted.extend(body[offset:])
        body = bytes(redacted)
    return body.replace(credential, b"[REDACTED]")


class RecordedBody(AsyncByteStream):
    def __init__(self, response, record):
        self.response = response
        self.record = record
        self.data = bytearray()
        self.failure = None
        self.recorded = False

    async def __aiter__(self):
        try:
            async with aclosing(self.response.aiter_bytes()) as chunks:
                async for chunk in chunks:
                    self.data.extend(chunk)
                    yield chunk
        except (Exception, asyncio.CancelledError) as exc:
            self.failure = type(exc).__name__
            raise

    async def aclose(self):
        try:
            await self.response.aclose()
        finally:
            if not self.recorded:
                self.recorded = True
                await self.record(self.response, bytes(self.data), self.failure)


class TracedModelClient(DefaultAsyncHttpxClient):
    async def send(self, request, **kwargs):
        context = _step.get()
        if context is None:
            return await super().send(request, **kwargs)
        store, run, step = context
        # A provider can echo a rejected credential in an error body. Never persist it.
        credential = request.headers.get("authorization", "").removeprefix("Bearer ").encode()

        def body(data):
            return data.replace(credential, b"[REDACTED]") if credential else data

        attempt = None
        try:
            destination = {"scheme": request.url.scheme, "host": request.url.host, "port": request.url.port,
                           "method": request.method}
            attempt = await store.start_provider_attempt(run, step, destination, body(request.content))
        except Exception as exc:
            event("trace.write_failed", boundary="provider.request", run_id=run, step=step, error_type=type(exc).__name__)

        if attempt is None:
            return await super().send(request, **kwargs)

        async def write(response, data, failure, *, streamed):
            try:
                if data is not None:
                    data = redact_stream(data, credential) if streamed else body(data)
                await store.finish_provider_attempt(
                    attempt, response.status_code if response is not None else None,
                    response.headers.get("x-request-id") if response is not None else None, data, failure)
            except Exception as exc:
                # A failure to journal a response must never trigger another billed attempt.
                event("trace.write_failed", boundary="provider.response", run_id=run, step=step,
                      attempt_id=attempt, error_type=type(exc).__name__)

        async def record(response, data, failure, *, streamed=False):
            # Stop can arrive while the terminal event is being journaled. Let the write settle first.
            saving = asyncio.create_task(write(response, data, failure, streamed=streamed))
            canceled = None
            while not saving.done():
                try:
                    await asyncio.shield(saving)
                except asyncio.CancelledError as exc:
                    canceled = exc
            if canceled is not None:
                raise canceled
            saving.result()

        response = None
        try:
            response = await super().send(request, **kwargs)
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if response.is_success and content_type == "text/event-stream" and not response.is_closed:
                # The wrapper reads decoded bytes. Forward those bytes with the original SSE framing.
                headers = response.headers.copy()
                headers.pop("content-encoding", None)
                headers.pop("content-length", None)
                async def record_stream(response, data, failure):
                    await record(response, data, failure, streamed=True)

                return Response(response.status_code, headers=headers, stream=RecordedBody(response, record_stream),
                                request=response.request, extensions=response.extensions, history=response.history)
            data = await response.aread()
        except (Exception, asyncio.CancelledError) as exc:
            await record(response, None, type(exc).__name__)
            raise
        await record(response, data, None)
        return response

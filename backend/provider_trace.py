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
def tracing_step(store, run, step, *, image_refs=(), start_check=None):
    token = _step.set((store, run, step, image_refs, start_check))
    try:
        yield
    finally:
        _step.reset(token)


def image_parts(request):
    return (part for item in request.get("input", ()) if isinstance(item, dict)
            for field in ("content", "output") if isinstance(item.get(field), list) for part in item[field]
            if isinstance(part, dict) and part.get("type") == "input_image")


def image_request_evidence(body, references):
    """Keep the exact image slot and metadata with each recorded request."""
    if not references:
        return body
    payload = json.loads(body)
    for part, (url, metadata) in zip(image_parts(payload), references, strict=True):
        if part["image_url"] != url:
            raise ValueError("Provider image request does not match the recorded attachments")
        part["image_url"] = "juscad:attachment:" + metadata["image_id"]
        part["image_attachment"] = metadata
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def recorded_images(body):
    if not body or b'"image_attachment"' not in body:
        return None
    try:
        request = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(request, dict) or not isinstance(request.get("input"), list):
        return None
    images = [part["image_attachment"] for part in image_parts(request) if "image_attachment" in part]
    return images or None


IMAGE_DATA_PATTERN = (
    r"data:image/(?:png|jpeg);base64,[A-Za-z0-9+/=\\]+"
    r"|(?<![A-Za-z0-9+/])(?:iVBORw0KGgo|/9j/)[A-Za-z0-9+/=\\]{32,}"
)
INLINE_IMAGE = re.compile(IMAGE_DATA_PATTERN.encode("ascii"))
IMAGE_TEXT = re.compile(IMAGE_DATA_PATTERN)


def omit_inline_image_text(value):
    return IMAGE_TEXT.sub("[IMAGE_DATA_OMITTED]", value)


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


def image_error_evidence(error):
    result = {"body_omitted": "The provider error may echo attached image bytes."}
    if isinstance(error, dict):
        for key in ("code", "type", "param"):
            value = error.get(key)
            if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_.\[\]-]{0,79}", value):
                result[key] = value
    return result


def image_response_evidence(body, references, status, *, streamed):
    if not references:
        return body
    if status is not None and status >= 400:
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            payload = None
        error = payload.get("error") if isinstance(payload, dict) else None
        return json.dumps({"error": image_error_evidence(error)}).encode()
    if streamed:
        # Streamed provider failures can quote raw base64 fragments just like HTTP errors.
        edits = []
        for fields in sse_data_frames(body, include_trailing=True):
            data = b"\n".join(field[2] for field in fields)
            if data == b"[DONE]":
                continue
            try:
                payload = json.loads(data)
            except (ValueError, RecursionError):
                payload = None
            if not isinstance(payload, dict):
                payload = {"type": "error", "error": image_error_evidence(None)}
            elif payload.get("type") == "error":
                payload = {"type": "error", "error": image_error_evidence(payload)}
            elif payload.get("type") in ("response.failed", "response.incomplete"):
                response = payload.get("response")
                if isinstance(response, dict) and response.get("error"):
                    response["error"] = image_error_evidence(response["error"])
                else:
                    continue
            else:
                continue
            start, end, _, newline = fields[0]
            edits.append((start, end, b"data: " + json.dumps(payload).encode() + newline))
            edits.extend((start, end, b"") for start, end, _, _ in fields[1:])
        for start, end, replacement in reversed(edits):
            body = body[:start] + replacement + body[end:]
    if not any(marker in body for marker in (b"data:image/", b"iVBORw0KGgo", b"/9j/")):
        return body
    replacements = {url.encode("ascii"): ("juscad:attachment:" + meta["image_id"]).encode("ascii")
                    for url, meta in references}
    return INLINE_IMAGE.sub(lambda match: replacements.get(match[0].replace(b"\\/", b"/"), b"[IMAGE_DATA_OMITTED]"), body)


def redact_stream(body, credential, *, redact_images=False):
    if not credential and not redact_images:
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
    patterns = [re.escape(credential.decode())] if credential else []
    if redact_images:
        patterns.append(IMAGE_DATA_PATTERN)
    sensitive = re.compile("|".join(patterns))
    for parts in groups.values():
        matches = sensitive.finditer("".join(item["delta"] for _, item in parts))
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
    return body.replace(credential, b"[REDACTED]") if credential else body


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
        store, run, step, image_refs, start_check = context
        require_journal = start_check is not None
        # A provider can echo a rejected credential in an error body. Never persist it.
        credential = request.headers.get("authorization", "").removeprefix("Bearer ").encode()

        def redact_credential(data):
            return data.replace(credential, b"[REDACTED]") if credential else data

        attempt = None
        try:
            destination = {"scheme": request.url.scheme, "host": request.url.host, "port": request.url.port,
                           "method": request.method}
            sanitized = image_request_evidence(request.content, image_refs)
            attempt = await store.start_provider_attempt(run, step, destination, redact_credential(sanitized),
                                                         require_live=require_journal)
        except Exception as exc:
            event("trace.write_failed", boundary="provider.request", run_id=run, step=step, error_type=type(exc).__name__)
            if require_journal:
                raise

        if attempt is None:
            if require_journal:
                raise RuntimeError("Queued run stopped before its first provider request")
            return await super().send(request, **kwargs)
        if start_check is not None and not await start_check():
            raise asyncio.CancelledError

        async def write(response, data, failure, *, streamed):
            try:
                if data is not None:
                    # Scan joined deltas before the raw pass can replace only the first part of an echo.
                    if streamed:
                        data = redact_stream(data, credential, redact_images=bool(image_refs))
                    data = image_response_evidence(data, image_refs, response.status_code, streamed=streamed)
                    if not streamed:
                        data = redact_credential(data)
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

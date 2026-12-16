"""Export existing run evidence to the Langfuse OTLP/HTTP endpoint."""

import asyncio
import json
import os
import secrets
from collections import defaultdict
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlsplit

from httpx2 import AsyncClient, TransportError

from .diagnostics import event
from .provider_trace import omit_inline_image_text, recorded_images, sse_data_frames


DEFAULT_BASE = "https://cloud.langfuse.com"
MAX_FIELD_BYTES = 512 * 1024
MAX_BATCH_BYTES = 4 * 1024 * 1024
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
OBSERVATION = "langfuse.observation."


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8", "backslashreplace")


def nanos(value):
    delta = value - EPOCH
    return str(((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000)


def attribute(key, value):
    return {"key": key, "value": {"stringValue": value}}


def secret_patterns(values):
    patterns = set()
    for value in filter(None, values):
        patterns.add(value)
        for ascii_only in (True, False):
            escaped = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
            patterns.add(escaped)
            patterns.add(json.dumps(escaped, ensure_ascii=ascii_only)[1:-1])
    return sorted(patterns, key=len, reverse=True)


def provider_output(body):
    """Give Langfuse the provider's final object when the full event was received."""
    if not isinstance(body, bytes):
        return body
    for frame in reversed(list(sse_data_frames(body))):
        fields = b"\n".join(field[2] for field in frame)
        try:
            event_body = json.loads(fields)
        except (ValueError, RecursionError):
            continue
        if isinstance(event_body, dict) and event_body.get("type") in (
                "response.completed", "response.incomplete", "response.failed"):
            return event_body.get("response", body)
    return body


def trace_spans(snapshot, redact):
    record, steps, attempts, calls, messages = snapshot
    trace_id = record["run_id"]
    common = {"langfuse.trace.name": "JusCAD run", "langfuse.session.id": record["conversation_id"],
              OBSERVATION + "metadata.run_id": trace_id}
    finished = record["updated_at"]
    status = record["status"]
    if status in ("running", "waiting_for_fusion"):
        status = "interrupted"
        finished = datetime.now(timezone.utc)
    diagnostics = record["diagnostics"] or {}
    attached_images = {attempt["attempt_id"]: images for attempt in attempts
                       if (images := recorded_images(attempt["request_body"]))}

    def scrub(value):
        if attached_images:
            value = omit_inline_image_text(value)
        for secret in redact:
            value = value.replace(secret, "[REDACTED]")
        return value

    def scrub_json(value, embedded=3):
        if isinstance(value, dict):
            return {scrub(key): scrub_json(item, embedded) for key, item in value.items()}
        if isinstance(value, list):
            return [scrub_json(item, embedded) for item in value]
        if isinstance(value, str):
            if embedded and "\\" in value and value.lstrip().startswith(("{", "[", '"')):
                try:
                    nested = json.loads(value)
                except ValueError:
                    pass
                else:
                    cleaned = scrub_json(nested, embedded - 1)
                    if cleaned != nested:
                        return json_bytes(cleaned).decode("utf-8")
            return scrub(value)
        return value

    def field(value, *, text=False):
        if value is None:
            return None
        try:
            if isinstance(value, bytes):
                raw = value.decode("utf-8", errors="replace")
                try:
                    value = json.loads(raw)
                except ValueError:
                    value = raw
            cleaned = scrub_json(value)
            raw = cleaned if text else json_bytes(cleaned).decode("utf-8")
        except RecursionError:
            return '{"omitted":"payload exceeded JSON nesting limit"}'
        raw = scrub(raw)
        encoded = raw.encode("utf-8", "backslashreplace")
        if len(encoded) > MAX_FIELD_BYTES:
            # A byte in the preview can expand to six bytes when JSON-escaped.
            preview = encoded[:(MAX_FIELD_BYTES - 128) // 6].decode("utf-8", errors="ignore")
            return json_bytes({"truncated": True, "bytes": len(encoded),
                               "preview": preview}).decode("utf-8")
        return raw

    def span(name, kind, started, ended, *, parent=None, incoming=None, outgoing=None, metadata=None,
             model=None, usage=None, failed=False):
        values = {**common, OBSERVATION + "type": kind, OBSERVATION + "input": field(incoming),
                  OBSERVATION + "output": field(outgoing)}
        for key, value in (metadata or {}).items():
            if value is not None:
                values[OBSERVATION + "metadata." + key] = field(value, text=isinstance(value, str))
        if model:
            values[OBSERVATION + "model.name"] = model
        if usage:
            values[OBSERVATION + "usage_details"] = field(usage)
        safe_name = scrub(name).encode("utf-8", "backslashreplace")[:256].decode("utf-8", errors="ignore")
        result = {"traceId": trace_id, "spanId": secrets.token_hex(8), "name": safe_name,
                  "startTimeUnixNano": nanos(started), "endTimeUnixNano": nanos(max(started, ended or finished)),
                  "attributes": [attribute(key, scrub(value)) for key, value in values.items() if value is not None]}
        if parent is not None:
            result["parentSpanId"] = parent
        if failed:
            result["status"] = {"code": 2}
        return result

    root = span("JusCAD run", "agent", record["created_at"], finished, incoming=record["prompt"],
                outgoing={"answer": record["answer"], "error": record["error"], "status": status},
                metadata={**diagnostics, "status": status, "starting_document_id": record["starting_document_id"],
                          "cancel_requested": record["cancel_requested"],
                          "steering": record.get("steering") or None,
                          "adapter_session_id": record["adapter_session_id"]}, failed=status in ("failed", "interrupted"))
    yield root
    root_id = root["spanId"]
    by_step = defaultdict(list)
    for attempt in attempts:
        by_step[attempt["step"]].append(attempt)
    for step in steps:
        outcome = step["outcome"] or {}
        try_list = by_step[step["step"]]
        last = try_list[-1] if try_list else None
        # Langfuse recognizes these Chat Completions field names and normalizes the inclusive counts.
        usage = {name: outcome[key] for name, key in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"))
                 if outcome.get(key) is not None}
        if outcome.get("cached_tokens") is not None:
            usage["prompt_tokens_details"] = {"cached_tokens": outcome["cached_tokens"]}
        if outcome.get("reasoning_tokens") is not None:
            usage["completion_tokens_details"] = {"reasoning_tokens": outcome["reasoning_tokens"]}
        generation = span(f'Model step {step["step"] + 1}', "generation", step["started_at"], step["finished_at"],
                          parent=root_id, incoming=last["request_body"] if last else None,
                          outgoing=provider_output(last["response_body"]) if last else None,
                          metadata={"outcome": outcome, "evidence": step["evidence"], "provider_attempts": len(try_list),
                                    "image_attachments": attached_images.get(last["attempt_id"]) if last else None,
                                    "reasoning_effort": diagnostics.get("reasoning_effort")},
                          model=outcome.get("model") or diagnostics.get("model"), usage=usage,
                          failed=outcome.get("status") != "completed")
        yield generation
        for index, attempt in enumerate(try_list, 1):
            http = attempt["http_status"]
            yield span(f"Provider attempt {index}", "span", attempt["started_at"], attempt["finished_at"],
                       parent=generation["spanId"], incoming=attempt["request_body"] if attempt is not last else None,
                       outgoing=provider_output(attempt["response_body"]) if attempt is not last else None,
                       metadata={key: attempt[key] for key in ("attempt_id", "http_status", "transport_error",
                                                                "provider_request_id", "destination")},
                       failed=http is None or not 200 <= http < 300 or bool(attempt["transport_error"]))
    tool_spans = {}
    for call in calls:
        observation = span(call["name"], "tool", call["created_at"], call["updated_at"], parent=root_id,
                           incoming=call["arguments"], outgoing={"result": call["result"], "error": call["error"]},
                           metadata={key: call[key] for key in ("tool_call_id", "model_call_id", "status", "document_name",
                                                                 "decision", "events", "warning", "activation", "assistant_text",
                                                                 "dispatched_at", "received_at")},
                           failed=call["status"] in ("failed", "unknown"))
        tool_spans[call["tool_call_id"]] = observation["spanId"]
        yield observation
    for message in messages:
        yield span(message["kind"], "event", message["recorded_at"], message["recorded_at"],
                   parent=tool_spans[message["tool_call_id"]], incoming=message["payload"],
                   metadata={"direction": message["direction"], "message_id": message["message_id"]})


def trace_batches(snapshot, redact):
    prefix = (b'{"resourceSpans":[{"resource":{"attributes":[{"key":"service.name","value":'
              b'{"stringValue":"juscad-fusion"}}]},"scopeSpans":[{"scope":{"name":"juscad.langfuse"},"spans":[')
    suffix = b']}]}]}'
    envelope = len(prefix) + len(suffix)
    batch, size = [], envelope
    for portion in trace_spans(snapshot, redact):
        encoded = json_bytes(portion)
        if len(encoded) + envelope > MAX_BATCH_BYTES:
            fields, budget = portion["attributes"], MAX_BATCH_BYTES // 2
            portion["attributes"] = []
            for item in fields:
                width = len(json_bytes(item)) + 1
                if width <= min(MAX_FIELD_BYTES // 4, budget):
                    portion["attributes"].append(item)
                    budget -= width
            portion["attributes"].append(attribute(OBSERVATION + "metadata.oversized_fields_omitted", "true"))
            encoded = json_bytes(portion)
        width = len(encoded) + bool(batch)
        if size + width > MAX_BATCH_BYTES and batch:
            yield prefix + b",".join(batch) + suffix
            batch, size = [], envelope
            width = len(encoded)
        batch.append(encoded)
        size += width
    if batch:
        yield prefix + b",".join(batch) + suffix


def valid_base(base):
    try:
        if any(ch.isspace() or ord(ch) < 32 for ch in base):
            return False
        url = urlsplit(base)
        port = url.port
        secure = url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"))
        return (secure and bool(url.hostname) and url.username is None and url.password is None
                and "?" not in base and "#" not in base and port != 0 and not url.netloc.endswith(":"))
    except ValueError:
        return False


class TraceExporter:
    def __init__(self, store, client, endpoint, redact):
        self.store = store
        self.client = client
        self.endpoint = endpoint
        self.redact = redact
        self.pending = asyncio.Queue(maxsize=128)

    def enqueue(self, run, resume_credentials):
        try:
            self.pending.put_nowait((run, resume_credentials))
        except asyncio.QueueFull:
            event("langfuse.queue_full", run_id=run)

    async def deliver(self, body):
        for retry in range(2):
            try:
                async with asyncio.timeout(5):
                    response = await self.client.post(self.endpoint, content=body)
            except (TimeoutError, TransportError):
                if retry:
                    raise
            else:
                if retry or (response.status_code != 429 and response.status_code < 500):
                    response.raise_for_status()
                    payload = response.json() if response.content else {}
                    return int(payload.get("partialSuccess", {}).get("rejectedSpans", 0))
            await asyncio.sleep(0.25)
        return 0

    async def work(self):
        while True:
            run, resume_credentials = await self.pending.get()
            try:
                async with asyncio.timeout(8):
                    snapshot = await self.store.trace_snapshot(run)
                if snapshot is not None:
                    batches = trace_batches(snapshot, secret_patterns((*self.redact, *resume_credentials)))
                    rejected = 0
                    while (body := await asyncio.to_thread(next, batches, None)) is not None:
                        rejected += await self.deliver(body)
                    event("langfuse.exported", run_id=run, rejected_spans=rejected)
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                event("langfuse.export_failed", run_id=run, error_type=type(exc).__name__, http_status=status)
            finally:
                self.pending.task_done()


@asynccontextmanager
async def langfuse_exporter(store):
    public = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    base = os.getenv("LANGFUSE_BASE_URL", DEFAULT_BASE).strip().rstrip("/")
    if not (store is not None and public and secret and valid_base(base)):
        if public or secret:
            event("langfuse.disabled", reason="incomplete_configuration")
        yield None
        return
    database = os.getenv("DATABASE_URL", "")
    database_url = urlsplit(database)
    password = database_url.password
    redact = (secret, public, os.getenv("OPENAI_API_KEY"), database, password, unquote(password) if password else None,
              os.getenv("PGPASSWORD"), *parse_qs(database_url.query).get("password", ()))
    headers = {"Content-Type": "application/json", "x-langfuse-ingestion-version": "4"}
    auth = None
    if public.startswith("pk-lf-"):
        auth = (public, secret)
    else:
        headers.update({"Authorization": f"Bearer {secret}", "langfuse-project-id": public})
    async with AsyncClient(auth=auth, timeout=5.0, follow_redirects=False, headers=headers) as client:
        exporter = TraceExporter(store, client, base + "/api/public/otel/v1/traces", redact)
        worker = asyncio.create_task(exporter.work())
        try:
            yield exporter
        finally:
            try:
                async with asyncio.timeout(5):
                    await exporter.pending.join()
            except TimeoutError:
                event("langfuse.flush_timeout", queued=exporter.pending.qsize())
            finally:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker

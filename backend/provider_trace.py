"""Capture each Responses API HTTP attempt after SDK serialization and before parsing."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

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

        response = None
        failure = None
        try:
            response = await super().send(request, **kwargs)
            return response
        except (Exception, asyncio.CancelledError) as exc:
            failure = type(exc).__name__
            raise
        finally:
            if attempt is not None:
                try:
                    # The harness uses non-streaming Responses requests. HTTPX has already read
                    # and decompressed the entire body, including bodies on non-2xx responses.
                    await store.finish_provider_attempt(
                        attempt, response.status_code if response is not None else None,
                        response.headers.get("x-request-id") if response is not None else None,
                        body(response.content) if response is not None else None, failure)
                except Exception as exc:
                    # A failure to journal a response must never trigger another billed attempt.
                    event("trace.write_failed", boundary="provider.response", run_id=run, step=step,
                          attempt_id=attempt, error_type=type(exc).__name__)

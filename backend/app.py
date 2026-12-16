"""Single-process Fusion adapter and run API."""

import asyncio
import json
import logging
import os
import re
import secrets
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Body, FastAPI, HTTPException, Path, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field

from .agent import MAX_ANSWER_LENGTH, PendingCall, RunMode, run_agent, valid_clarification_text
from .chat_images import ImageInput, MAX_IMAGES, RunBodyLimit, validate_images
from .diagnostics import BACKEND_BUILD, HttpDiagnostics, backend_log, event
from .documents import DocumentInventory
from .langfuse_trace import langfuse_exporter
from .provider_trace import TracedModelClient
from .store import ConversationArchived, ConversationBusy, ConversationNotFound, RunStore, normalize_chat_title

log = logging.getLogger("uvicorn.error.juscad")
MODEL_LABELS = {"gpt-6.2-sol": "GPT-6.2 Sol", "gpt-6.2-astra": "GPT-6.2 Astra"}
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_REASONING_EFFORT = "medium"
MAX_STEER_LENGTH = 4000


class ProtocolError(ValueError):
    pass


class AdapterInfo(BaseModel):
    adapter_session_id: str
    label: str
    active_run_id: str | None = None
    active_document_name: str | None = None
    status: Literal["connected", "disconnected"]


class Submission(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    adapter_session_id: str = Field(min_length=1, max_length=128)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=128)
    queue_after_run_id: str | None = Field(default=None, min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=32000)
    model: str | None = Field(default=None, min_length=1, max_length=128)
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=16)
    mode: RunMode = "default"
    images: list[ImageInput] = Field(default_factory=list, max_length=MAX_IMAGES)


class ClarificationAnswer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    answer: str = Field(min_length=1, max_length=MAX_ANSWER_LENGTH)


class FollowupEdit(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    prompt: str = Field(min_length=1, max_length=32000)


class SteeringInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    prompt: str = Field(min_length=1, max_length=MAX_STEER_LENGTH)


@dataclass
class Session:
    id: str
    label: str
    credential: str
    socket: WebSocket | None = None
    snapshot: DocumentInventory | None = None

    adapter_build: str | None = None
    fusion_version: str | None = None
    pending: PendingCall | None = None
    design_revision: int = 0
    last_document_id: str | None = None

    def connection_changed(self):
        if self.pending is not None:
            self.pending.events.put_nowait(None)

    def info(self, active_run_id=None):
        snapshot = self.snapshot if self.socket is not None else None
        document = snapshot.active_document if snapshot is not None else None
        return AdapterInfo(adapter_session_id=self.id, label=self.label, active_run_id=active_run_id,
                           active_document_name=document.name if document is not None else None,
                           status="connected" if snapshot is not None else "disconnected")


async def receive(socket):
    frame = await socket.receive()
    if frame["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(frame["code"])
    if frame.get("text") is None:
        raise ProtocolError("Expected a JSON text frame")
    message = json.loads(frame["text"])
    if not isinstance(message, dict) or type(message.get("v")) is not int or message["v"] != 1:
        raise ProtocolError("Unsupported protocol version")
    if not isinstance(message.get("type"), str):
        raise ProtocolError("Missing message type")
    return message


def field(message, name):
    value = message.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError(f"Invalid {name}")
    return value


def create_app():
    tasks: dict[str, asyncio.Task] = {}
    chat_runs: dict[str, str] = {}
    queue_tasks: set[asyncio.Task] = set()
    closing = False

    @asynccontextmanager
    async def lifespan(app):
        nonlocal closing
        closing = False
        async with AsyncExitStack() as resources:
            resources.enter_context(backend_log())
            event("backend.starting", build=BACKEND_BUILD)
            url = os.getenv("DATABASE_URL")
            app.state.store = await resources.enter_async_context(RunStore.open(url)) if url else None
            app.state.archive_revision = uuid4().hex
            app.state.langfuse = await resources.enter_async_context(langfuse_exporter(app.state.store))
            app.state.model = os.getenv("OPENAI_MODEL", "gpt-6.2-sol")
            configured = (name.strip() for name in os.getenv("OPENAI_SELECTABLE_MODELS", "").split(","))
            app.state.selectable_models = dict.fromkeys([app.state.model, *MODEL_LABELS, *filter(None, configured)])
            app.state.provider = None
            if os.getenv("OPENAI_API_KEY"):
                app.state.provider = await resources.enter_async_context(
                    AsyncOpenAI(timeout=60.0, max_retries=2, http_client=TracedModelClient(timeout=60.0)))
            event("backend.started", build=BACKEND_BUILD, model=app.state.model, database=bool(url))
            try:
                yield
            finally:
                closing = True
                event("backend.stopping", active_runs=len(tasks))
                remaining = [*queue_tasks, *tasks.values()]
                for task in remaining:
                    task.cancel()
                await asyncio.gather(*remaining, return_exceptions=True)

    app = FastAPI(title="JusCAD Fusion", lifespan=lifespan)
    app.add_middleware(RunBodyLimit)
    app.add_middleware(HttpDiagnostics)
    # Handlers share one event loop. Ownership checks and mutations contain no awaits.
    sessions: dict[str, Session] = {}
    app.state.adapter_sessions = sessions

    def design_context(adapter, document=None, *, resume=False):
        session = sessions.get(adapter)
        if session and session.socket is not None and session.snapshot is not None:
            return adapter, session.snapshot.active_document_id, session.design_revision
        if resume and session is None and document is not None:
            # A Fusion adapter can register a new session after a backend restart while retaining
            # the same live document IDs. Require a unique, exact active-document match.
            matches = [s for s in sessions.values() if s.socket is not None and s.snapshot is not None
                       and s.snapshot.active_document_id == document]
            if len(matches) == 1:
                return matches[0].id, document, matches[0].design_revision
        return None

    def launch_run(session, run, conversation, prompt, starting, diagnostics, images, allow_activation, *, claim=None):
        model, effort, mode = (diagnostics[key] for key in ("model", "reasoning_effort", "mode"))
        event("run.accepted", request_id=diagnostics.get("pilot_request_id"), run_id=run,
              conversation_id=conversation, adapter_session_id=session.id, model=model,
              reasoning_effort=effort, mode=mode, image_count=len(images))
        checked = False

        async def check():
            nonlocal checked
            if checked:
                return True
            if reason := changed_claim(claim):
                await app.state.store.finalize_followup(conversation, claim, reject=reason)
                event("followup.blocked", conversation_id=conversation, reason=reason)
                return False
            checked = True
            return True

        async def drive():
            store = app.state.store
            try:
                if claim is not None and not await store.finalize_followup(conversation, claim):
                    return
                await run_agent(store, app.state.provider, model, session, run, prompt, starting,
                                reasoning_effort=effort, images=images, allow_activation=allow_activation, mode=mode,
                                start_check=check if claim is not None else None)
            except Exception:
                if claim is None:
                    raise
                log.exception("Could not launch follow-up %s", claim["followup_id"])
                await store.run_state(run, "failed", error="followup_start_failed")
            finally:
                if claim is not None and not closing:
                    await store.finalize_followup(conversation, claim, reject="run_failed", preserve_run=True)

        task = asyncio.create_task(drive())
        tasks[run] = task
        chat_runs[conversation] = run

        def finished(_):
            tasks.pop(run, None)
            if chat_runs.get(conversation) == run:
                chat_runs.pop(conversation)
            app.state.store.set_answer_preview(run, "")
            if app.state.langfuse is not None:
                app.state.langfuse.enqueue(run, tuple(item.credential for item in sessions.values()))
            schedule_followup(conversation, released_adapter=session.id)

        task.add_done_callback(finished)
        return {"run_id": run, "conversation_id": conversation, "requested_model": model,
                "requested_reasoning_effort": effort, "requested_mode": mode,
                **({"images": images} if images else {})}

    def changed_claim(entry):
        if closing:
            return "backend_restarted"
        context = design_context(entry["context"][0])
        if context != entry["context"]:
            return "design_changed" if context is not None else "adapter_disconnected"
        return None

    async def advance_followup(conversation, *, resume=None):
        if conversation in chat_runs:
            return None, "run_active"
        entry, reason = await app.state.store.start_followup(conversation, design_context, resume=resume)
        if not entry:
            if reason not in {"missing", "run_active", "adapter_busy"}:
                event("followup.blocked", conversation_id=conversation, reason=reason)
            return None, reason
        adapter = entry["context"][0]
        if reason := changed_claim(entry):
            await app.state.store.finalize_followup(conversation, entry, reject=reason)
            event("followup.blocked", conversation_id=conversation, reason=reason)
            schedule_followup(conversation, released_adapter=adapter)
            return None, reason
        event("followup.started", conversation_id=conversation, followup_id=entry["followup_id"], run_id=entry["run_id"])
        document = (entry["document_id"], entry["document_name"]) if entry["document_id"] is not None else None
        receipt = launch_run(sessions[adapter], entry["run_id"], conversation,
                             entry["prompt"], document, entry["diagnostics"],
                             entry["image_metadata"], entry["allow_activation"], claim=entry)
        return receipt, None

    def schedule_followup(conversation, *, released_adapter=None):
        if closing:
            return

        async def wake():
            await advance_followup(conversation)
            if released_adapter:
                for waiting in await app.state.store.waiting_followup_chats(released_adapter):
                    if waiting != conversation:
                        schedule_followup(waiting)

        task = asyncio.create_task(wake())
        queue_tasks.add(task)

        def advanced(done):
            queue_tasks.discard(done)
            if not done.cancelled() and done.exception():
                log.error("Could not advance follow-ups for %s", conversation, exc_info=done.exception())

        task.add_done_callback(advanced)

    @app.exception_handler(HTTPException)
    async def rejected(http: Request, exc: HTTPException):
        # API route errors use fixed developer-authored detail strings.
        event("http.rejected", request_id=http.state.request_id, status=exc.status_code, reason=exc.detail)
        return await http_exception_handler(http, exc)

    @app.exception_handler(RequestValidationError)
    async def invalid(http: Request, exc: RequestValidationError):
        event("http.invalid_request", request_id=http.state.request_id,
              categories=sorted({issue["type"] for issue in exc.errors()}))
        route_name = getattr(http.scope.get("route"), "name", None)
        if route_name == "answer_clarification":
            return JSONResponse(status_code=422, content={"detail": "Enter a valid answer."})
        if route_name == "update_followup":
            return JSONResponse(status_code=422, content={"detail": "Check the follow-up message."})
        if route_name == "submit":
            detail = (f"Check the message and attach up to {MAX_IMAGES} PNG or JPEG images."
                      if not isinstance(exc.body, dict) or "images" in exc.body
                      else "Check the message and its run settings.")
            return JSONResponse(status_code=422, content={"detail": detail})
        return await request_validation_exception_handler(http, exc)

    @app.get("/adapters", response_model_exclude_none=True)
    async def list_adapters() -> list[AdapterInfo]:
        active = await app.state.store.reservations() if app.state.store else {}
        return [s.info(active.get(s.id)) for s in sessions.values() if s.socket and s.snapshot is not None]

    @app.get("/models")
    async def list_models():
        models = []
        for model in app.state.selectable_models:
            choice = {"id": model, "label": MODEL_LABELS.get(model, model)}
            if model in MODEL_LABELS:
                choice.update(reasoning_efforts=REASONING_EFFORTS, default_reasoning_effort=DEFAULT_REASONING_EFFORT)
            models.append(choice)
        return {"default_model": app.state.model, "models": models}

    @app.get("/adapters/{session_id}", response_model_exclude_none=True)
    async def get_adapter(session_id: str) -> AdapterInfo:
        session = sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Unknown adapter session")
        active = await app.state.store.reservations() if app.state.store else {}
        return session.info(active.get(session.id))

    @app.post("/runs", status_code=202)
    async def submit(request: Submission, http: Request):
        if not request.prompt.strip():
            raise HTTPException(422, "Prompt is blank")
        if re.search(r"[\x00\ud800-\udfff]", request.prompt):
            raise HTTPException(422, "Enter a valid message.")
        if request.queue_after_run_id and not request.conversation_id:
            raise HTTPException(422, "Open the chat before queuing a follow-up.")
        model = request.model if request.model is not None else app.state.model
        if model not in app.state.selectable_models:
            raise HTTPException(422, "Choose an available model.")
        effort = request.reasoning_effort
        if effort is not None and (model not in MODEL_LABELS or effort not in REASONING_EFFORTS):
            raise HTTPException(422, "Choose an available reasoning effort for this model.")
        if effort is None and model in MODEL_LABELS:
            effort = DEFAULT_REASONING_EFFORT
        if app.state.store is None or app.state.provider is None:
            raise HTTPException(503, "Run submission requires DATABASE_URL and OPENAI_API_KEY")
        session = sessions.get(request.adapter_session_id)
        if session is None:
            raise HTTPException(404, "Unknown adapter session")
        if session.socket is None or session.snapshot is None:
            raise HTTPException(409, "Adapter disconnected")
        snapshot = session.snapshot
        design_revision = session.design_revision
        try:
            images = await asyncio.to_thread(validate_images, request.images) if request.images else []
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not request.queue_after_run_id:
            snapshot = session.snapshot
            if session.socket is None or snapshot is None:
                raise HTTPException(409, "Adapter disconnected")
        document = snapshot.active_document
        starting = (document.id, document.name) if document is not None else None
        diagnostics = {"pilot_request_id": http.state.request_id, "backend_build": BACKEND_BUILD,
                       "adapter_build": session.adapter_build, "fusion_version": session.fusion_version, "model": model,
                       "reasoning_effort": effort, "mode": request.mode}
        allow_activation = http.headers.get("X-JusCAD-Activation") == "1"
        if request.queue_after_run_id:
            try:
                entry = await app.state.store.enqueue_followup(
                    request.conversation_id, request.queue_after_run_id, session.id, snapshot.active_document_id,
                    document.name if document else None, design_revision, request.prompt,
                    diagnostics, allow_activation, images)
            except ConversationNotFound as exc:
                raise HTTPException(409, "Reload this chat before queuing another message.") from exc
            except ConversationArchived as exc:
                raise HTTPException(409, "Restore this chat before queuing a message.") from exc
            except ConversationBusy as exc:
                raise HTTPException(409, "Remove a queued message before adding another.") from exc
            event("followup.queued", conversation_id=request.conversation_id, followup_id=entry)
            schedule_followup(request.conversation_id)
            return {"followup_id": entry}
        try:
            run = await app.state.store.reserve(session.id, snapshot.active_document_id,
                                                request.prompt, request.conversation_id or None, images=images,
                                                diagnostics=diagnostics)
        except ConversationNotFound as exc:
            raise HTTPException(404, "Unknown conversation") from exc
        except ConversationArchived as exc:
            raise HTTPException(409, "Restore this chat before sending a message.") from exc
        except ConversationBusy as exc:
            raise HTTPException(409, "Resume or remove the queued messages before starting a new run.") from exc
        if run is None:
            raise HTTPException(409, "Conversation or adapter busy" if request.conversation_id else "Adapter busy")
        image_metadata = [{key: value for key, value in image.items() if key != "data"} for image in images]
        return launch_run(session, run, request.conversation_id or run, request.prompt, starting,
                          diagnostics, image_metadata, allow_activation)

    @app.get("/conversations/{conversation_id}/queue/{followup_id}")
    async def get_followup(conversation_id: str, followup_id: str):
        if app.state.store is None:
            raise HTTPException(503, "Queued messages require DATABASE_URL.")
        prompt = await app.state.store.followup_prompt(conversation_id, followup_id)
        if prompt is None:
            raise HTTPException(404, "This message is no longer queued.")
        return {"prompt": prompt}

    @app.get("/conversations/{conversation_id}/queue-receipts/{request_id}")
    async def followup_receipt(conversation_id: str, request_id: Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]):
        if app.state.store is None:
            raise HTTPException(503, "Queued messages require DATABASE_URL.")
        return {"received": await app.state.store.followup_received(conversation_id, request_id)}

    async def change_followup(conversation, entry, prompt):
        if app.state.store is None:
            raise HTTPException(503, "Queued messages require DATABASE_URL.")
        try:
            changed = await app.state.store.edit_followup(conversation, entry, prompt)
        except ConversationArchived as exc:
            raise HTTPException(409, "Restore this chat before changing its queue.") from exc
        except ConversationNotFound as exc:
            raise HTTPException(404, "Unknown conversation.") from exc
        if not changed:
            raise HTTPException(409, "This message is no longer queued.")
        event("followup.removed" if prompt is None else "followup.edited", conversation_id=conversation, followup_id=entry)
        if prompt is None:
            schedule_followup(conversation)
        return {"followup_id": entry}

    @app.patch("/conversations/{conversation_id}/queue/{followup_id}")
    async def update_followup(conversation_id: str, followup_id: str, edit: FollowupEdit):
        if not edit.prompt.strip() or re.search(r"[\x00\ud800-\udfff]", edit.prompt):
            raise HTTPException(422, "Check the follow-up message.")
        return await change_followup(conversation_id, followup_id, edit.prompt)

    @app.delete("/conversations/{conversation_id}/queue/{followup_id}")
    async def remove_followup(conversation_id: str, followup_id: str):
        return await change_followup(conversation_id, followup_id, None)

    @app.post("/conversations/{conversation_id}/queue/{followup_id}/resume", status_code=202)
    async def resume_followups(conversation_id: str, followup_id: str):
        if app.state.store is None or app.state.provider is None:
            raise HTTPException(503, "Resuming requires DATABASE_URL and OPENAI_API_KEY.")
        receipt, reason = await advance_followup(conversation_id, resume=followup_id)
        if receipt:
            return receipt
        guidance = {"archived": "Restore this chat before resuming its queue.",
                    "design_changed": "Activate the Fusion design shown on the queued message and try again.",
                    "adapter_disconnected": "Reconnect the original Fusion instance or activate the original design. You can also copy the message from Edit.",
                    "backend_restarted": "Wait for the backend to reconnect before resuming.",
                    "adapter_busy": "Wait for the Fusion instance to finish its active run.",
                    "run_active": "Wait for this chat’s active run to finish."}
        raise HTTPException(409, guidance.get(reason, "This message is no longer first in the queue."))

    @app.get("/runs/{run_id}/images/{image_id}")
    async def run_image(run_id: str, image_id: str):
        if app.state.store is None:
            raise HTTPException(503, "Chat images require DATABASE_URL")
        image = await app.state.store.get_run_image(run_id, image_id)
        if image is None:
            raise HTTPException(404, "Unknown chat image")
        return Response(image["data"], media_type=image["media_type"],
                        headers={"Cache-Control": "private, max-age=600", "X-Content-Type-Options": "nosniff"})

    @app.get("/conversations")
    async def conversations(archived: bool = False):
        if app.state.store is None:
            raise HTTPException(503, "Conversation history requires DATABASE_URL")
        return [dict(row) for row in await app.state.store.conversations(archived=archived)]

    @app.get("/conversations/sidebar")
    async def conversation_sidebar(current_id: str | None = None):
        if app.state.store is None:
            raise HTTPException(503, "Conversation history requires DATABASE_URL")
        # Sample before reading the database so a concurrent mutation can only cause an extra refresh.
        revision = app.state.archive_revision
        return {**await app.state.store.sidebar(current_id), "archive_revision": revision}

    @app.post("/conversations/search")
    async def search_conversations(query: Annotated[str, Body(embed=True)]):
        if len(query) > 160 or re.search(r"[\x00\ud800-\udfff]", query):
            raise HTTPException(422, "Search requires valid text of at most 160 characters.")
        if app.state.store is None:
            raise HTTPException(503, "Conversation history requires DATABASE_URL")
        return [dict(row) for row in await app.state.store.conversations(query)]

    @app.get("/conversations/{conversation_id}")
    async def conversation(conversation_id: str):
        if app.state.store is None:
            raise HTTPException(503, "Conversation history requires DATABASE_URL")
        turns = await app.state.store.conversation(conversation_id)
        if not turns:
            raise HTTPException(404, "Unknown conversation")
        return turns

    @app.post("/conversations/{conversation_id}/fork/{run_id}", status_code=201)
    async def fork_conversation(conversation_id: str, run_id: str):
        if app.state.store is None:
            raise HTTPException(503, "Branching chats requires DATABASE_URL.")
        try:
            fork = await app.state.store.fork_conversation(conversation_id, run_id)
        except ConversationNotFound as exc:
            raise HTTPException(404, "This turn could not be found in the chat.") from exc
        except ConversationBusy as exc:
            raise HTTPException(409, "Choose a completed turn to branch from.") from exc
        event("conversation.forked", conversation_id=fork, source_conversation_id=conversation_id, through_run_id=run_id)
        return {"conversation_id": fork}

    @app.patch("/conversations/{conversation_id}")
    async def rename_conversation(conversation_id: str, title: Annotated[str, Body(embed=True)]):
        title = normalize_chat_title(title)
        if not 1 <= len(title) <= 80 or re.search(r"[\x00\ud800-\udfff]", title):
            raise HTTPException(422, "Enter a chat title of 1 to 80 characters.")
        if app.state.store is None:
            raise HTTPException(503, "Renaming chats requires DATABASE_URL")
        saved = await app.state.store.rename_conversation(conversation_id, title)
        if saved is None:
            raise HTTPException(404, "Unknown conversation")
        return {"title": saved}

    @app.patch("/conversations/{conversation_id}/archive")
    async def set_conversation_archived(conversation_id: str, archived: Annotated[bool, Body(embed=True, strict=True)]):
        if app.state.store is None:
            raise HTTPException(503, "Archiving chats requires DATABASE_URL")
        try:
            changed = await app.state.store.set_conversation_archived(conversation_id, archived)
        except ConversationNotFound as exc:
            raise HTTPException(404, "Unknown conversation") from exc
        except ConversationBusy as exc:
            raise HTTPException(409, "Wait for the active run to finish before archiving this chat.") from exc
        if changed:
            app.state.archive_revision = uuid4().hex
            event("conversation.archive_state", conversation_id=conversation_id, archived=archived)
        return {"archived": archived}

    def wake_run(run_id):
        for session in sessions.values():
            if session.pending and session.pending.run == run_id:
                session.pending.events.put_nowait(None)
                break

    @app.post("/runs/{run_id}/calls/{call_id}/decisions/{decision}")
    async def decide_warning(run_id: str, call_id: str, decision: Literal["keep", "restore"]):
        if app.state.store is None:
            raise HTTPException(503, "Parameter decisions require DATABASE_URL")
        if not await app.state.store.choose_warning(run_id, call_id, decision):
            raise HTTPException(409, "This warning is no longer waiting for that decision.")
        event("tool.decision", run_id=run_id, tool_call_id=call_id, decision=decision)
        wake_run(run_id)
        return {"decision": decision}

    @app.post("/runs/{run_id}/calls/{call_id}/resume/{attempt}")
    async def resume_tool(run_id: str, call_id: str, attempt: Annotated[int, Path(ge=1, le=2**31 - 1)]):
        if app.state.store is None:
            raise HTTPException(503, "Resuming tool calls requires DATABASE_URL")
        status = await app.state.store.choose_activation(run_id, call_id, attempt)
        if status is None:
            raise HTTPException(409, "This tool call has no pending design switch.")
        if status == "resuming":
            event("tool.resume_requested", run_id=run_id, tool_call_id=call_id, activation_attempt=attempt)
            wake_run(run_id)
        return {"status": status}

    @app.post("/runs/{run_id}/calls/{call_id}/answer")
    async def answer_clarification(run_id: str, call_id: str, reply: ClarificationAnswer):
        if app.state.store is None:
            raise HTTPException(503, "Clarifications require DATABASE_URL")
        if not valid_clarification_text(reply.answer, MAX_ANSWER_LENGTH):
            raise HTTPException(422, "Enter a valid answer.")
        if not await app.state.store.answer_clarification(run_id, call_id, reply.answer.strip()):
            raise HTTPException(409, "This question is no longer waiting for an answer.")
        event("clarification.answered", run_id=run_id, tool_call_id=call_id)
        return {"status": "answered"}

    @app.post("/runs/{run_id}/cancel")
    async def cancel_run(run_id: str):
        if app.state.store is None:
            raise HTTPException(503, "Run cancellation requires DATABASE_URL")
        status = await app.state.store.cancel(run_id)
        if status is None:
            raise HTTPException(404, "Unknown run")
        event("run.cancel", run_id=run_id, status=status)
        wake_run(run_id)
        if status == "canceled" and (task := tasks.get(run_id)):
            task.cancel()
        return {"run_id": run_id, "status": status}

    @app.get("/runs/{run_id}")
    async def get_run(run_id: str):
        if app.state.store is None:
            raise HTTPException(503, "Run retrieval requires DATABASE_URL")
        row = await app.state.store.get(run_id)
        if row is None:
            raise HTTPException(404, "Unknown run")
        return row

    @app.put("/runs/{run_id}/steering/{message_id}", status_code=202)
    async def steer_run(run_id: str, message_id: Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")], body: SteeringInput):
        store = app.state.store
        if store is None:
            raise HTTPException(503, "Steering requires DATABASE_URL.")
        if not valid_clarification_text(body.prompt, MAX_STEER_LENGTH):
            raise HTTPException(422, "Enter a valid steering message.")
        status = await store.add_steer(run_id, message_id, body.prompt.strip())
        if status == "missing":
            raise HTTPException(404, "Run not found.")
        if status != "accepted":
            raise HTTPException(409, {
                "ended": "This run has ended. Your message is still in the composer.",
                "conflict": "This steering message ID is already in use.",
                "limit": "This run has reached its steering limit.",
            }[status])
        wake_run(run_id)
        return {"status": status}

    @app.get("/runs/{run_id}/events")
    async def run_events(run_id: str):
        await get_run(run_id)  # Return an HTTP error before starting the stream.
        store = app.state.store

        async def snapshots():
            sent_preview = ""
            with store.watch(run_id) as watcher:
                while True:
                    watcher.changed.clear()
                    if watcher.state_changed:
                        watcher.state_changed = False
                        state = await store.get(run_id)
                        can_preview = state["status"] == "running" and not any(
                            message["model_step"] is None for message in state.get("steering", ()))
                        sent_preview = store.answer_previews.get(run_id, "") if can_preview else ""
                        if sent_preview:
                            state["answer_preview"] = sent_preview
                        yield "data: " + json.dumps(jsonable_encoder(state)) + "\n\n"
                        if state["status"] in {"completed", "failed", "interrupted", "canceled"}:
                            return
                    if not watcher.state_changed and can_preview:
                        preview = store.answer_previews.get(run_id, "")
                        if preview != sent_preview:
                            update = {"append": preview[len(sent_preview):]} if preview.startswith(sent_preview) else {"text": preview}
                            sent_preview = preview
                            yield "event: answer_preview\ndata: " + json.dumps(update) + "\n\n"
                    while not watcher.changed.is_set():
                        try:
                            await asyncio.wait_for(watcher.changed.wait(), 15)
                        except TimeoutError:
                            yield ": keepalive\n\n"

        return StreamingResponse(snapshots(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.websocket("/")

    async def connect(socket: WebSocket):
        await socket.accept()
        session = None
        try:
            hello = await asyncio.wait_for(receive(socket), timeout=10)
            if hello["type"] == "register":
                label = field(hello, "label")
                session = Session(uuid4().hex, label, secrets.token_urlsafe(32))
                for key in ("adapter_build", "fusion_version"):
                    value = hello.get(key)
                    if isinstance(value, str) and len(value) <= 80 and value.isprintable():
                        setattr(session, key, value)
                sessions[session.id] = session
                reply = {"type": "registered", "resume_credential": session.credential}
            elif hello["type"] == "reconnect":
                candidate = sessions.get(field(hello, "adapter_session_id"))
                token = field(hello, "resume_credential")
                if candidate is None or not secrets.compare_digest(candidate.credential.encode(), token.encode()):
                    event("adapter.reconnect_rejected", reason="unknown_session_or_credential")
                    await socket.send_json({"v": 1, "type": "error", "code": "unknown_session"})
                    await socket.close(code=1008)
                    return
                session = candidate
                reply = {"type": "reconnected"}
            else:
                raise ProtocolError("Expected registration or reconnect")

            event("adapter.connected", kind=hello["type"], adapter_session_id=session.id,
                  adapter_build=session.adapter_build, fusion_version=session.fusion_version)
            previous = session.socket
            session.socket = socket
            session.snapshot = None
            session.connection_changed()
            if previous is not None:
                with suppress(WebSocketDisconnect, OSError, RuntimeError):
                    await previous.close(code=1000, reason="Session reconnected")
            await socket.send_json({"v": 1, **reply, "adapter_session_id": session.id})
            message = await asyncio.wait_for(receive(socket), timeout=10)
            while session.socket is socket:
                if session.snapshot is None or message["type"] == "documents":
                    first_snapshot = session.snapshot is None
                    if message["type"] != "documents":
                        raise ProtocolError("Expected documents")
                    session.snapshot = DocumentInventory.model_validate(message, by_name=True, by_alias=False)
                    if session.last_document_id != session.snapshot.active_document_id:
                        session.last_document_id = session.snapshot.active_document_id
                        session.design_revision += 1
                    if first_snapshot:
                        session.connection_changed()
                    log.info("Adapter %s active document %s (%d open)", session.id,
                             session.snapshot.active_document_id, len(session.snapshot.documents))
                elif message["type"] in {"tool_received", "tool_result", "tool_status", "error"}:
                    run, call = field(message, "run_id"), field(message, "tool_call_id")
                    pending = session.pending
                    if pending and (run, call) == (pending.run, pending.call):
                        await app.state.store.adapter_message("reply", message)
                        event("adapter.reply", run_id=run, tool_call_id=call, kind=message["type"])
                        pending.events.put_nowait((socket, message))
                    else:
                        event("adapter.unmatched_reply", adapter_session_id=session.id, run_id=run, tool_call_id=call)
                else:
                    raise ProtocolError("Unexpected adapter message")
                message = await receive(socket)
        except (WebSocketDisconnect, OSError):
            pass
        except RuntimeError:
            # A concurrent reconnect may have closed this ASGI connection.
            if session is None or session.socket is socket:
                raise
        except (ValueError, RecursionError, TimeoutError) as exc:
            event("adapter.protocol_failure", adapter_session_id=session.id if session else None, error_type=type(exc).__name__)
            if session is None or session.socket is socket:
                with suppress(WebSocketDisconnect, OSError):
                    await socket.close(code=1002, reason="Invalid or incomplete v1 message")
        finally:
            if session is not None and session.socket is socket:
                event("adapter.disconnected", adapter_session_id=session.id)
                session.socket = None
                session.connection_changed()

    return app


app = create_app()

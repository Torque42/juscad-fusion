"""Durable records for the single backend process that owns a run database."""

import asyncio
import json
import re
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from uuid import uuid4

import asyncpg

from .chat_images import user_content
from .diagnostics import event
from .documents import DOCUMENT_STATUS_FIELDS
from .assembly_checks import pilot_check_result
from .body_topology import BODY_TOPOLOGY_PAGES
from .features import feature_entities
from .inspection import pilot_inspection
from .tool_results import model_json


# Match the whitespace that the Pilot collapses when displaying chat titles.
CHAT_TITLE_SPACES = r"[\t-\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+"


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id text PRIMARY KEY,
    adapter_session_id text NOT NULL,
    starting_document_id text,
    prompt text NOT NULL,
    status text NOT NULL CHECK (status IN
      ('running','waiting_for_fusion','completed','failed','interrupted','canceled')),
    cancel_requested boolean NOT NULL DEFAULT false,
    answer text,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE runs ADD COLUMN IF NOT EXISTS conversation_id text;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS diagnostics jsonb;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS archived_at timestamptz;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS steering jsonb NOT NULL DEFAULT '[]';
CREATE TABLE IF NOT EXISTS run_images (
    image_id text PRIMARY KEY,
    run_id text NOT NULL REFERENCES runs ON DELETE CASCADE,
    position smallint NOT NULL,
    name text NOT NULL,
    media_type text NOT NULL,
    width integer NOT NULL,
    height integer NOT NULL,
    byte_count integer NOT NULL,
    sha256 text NOT NULL,
    data bytea NOT NULL,
    UNIQUE (run_id, position)
);
CREATE TABLE IF NOT EXISTS model_steps (
    run_id text NOT NULL REFERENCES runs ON DELETE CASCADE,
    step integer NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    evidence jsonb,
    outcome jsonb,
    PRIMARY KEY(run_id, step)
);
CREATE TABLE IF NOT EXISTS provider_attempts (
    attempt_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL,
    step integer NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    request_body bytea NOT NULL,
    response_body bytea,
    http_status integer,
    provider_request_id text,
    transport_error text,
    FOREIGN KEY (run_id, step) REFERENCES model_steps ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS provider_attempts_by_step ON provider_attempts(run_id, step, attempt_id);
ALTER TABLE provider_attempts ADD COLUMN IF NOT EXISTS destination jsonb;
UPDATE runs SET conversation_id=run_id WHERE conversation_id IS NULL;
ALTER TABLE runs ALTER COLUMN conversation_id SET NOT NULL;
CREATE INDEX IF NOT EXISTS conversation_turns ON runs(conversation_id, created_at, run_id);
CREATE TABLE IF NOT EXISTS conversation_titles (
    conversation_id text PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
    title text NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_run_per_conversation ON runs(conversation_id)
    WHERE status IN ('running','waiting_for_fusion');
CREATE UNIQUE INDEX IF NOT EXISTS active_run_per_adapter ON runs(adapter_session_id)
    WHERE status IN ('running','waiting_for_fusion');
CREATE TABLE IF NOT EXISTS followups (
    followup_id text PRIMARY KEY,
    position bigint GENERATED ALWAYS AS IDENTITY,
    conversation_id text NOT NULL REFERENCES runs ON DELETE CASCADE,
    adapter_session_id text NOT NULL,
    document_id text,
    document_name text,
    design_revision integer NOT NULL,
    prompt text NOT NULL,
    diagnostics jsonb NOT NULL,
    allow_activation boolean NOT NULL,
    image_metadata jsonb NOT NULL,
    image_data bytea[] NOT NULL,
    pause_reason text
);
CREATE INDEX IF NOT EXISTS followups_by_conversation ON followups(conversation_id, position);
CREATE INDEX IF NOT EXISTS followups_by_adapter ON followups(adapter_session_id);
ALTER TABLE followups ADD COLUMN IF NOT EXISTS claimed_run_id text REFERENCES runs ON DELETE SET NULL;
CREATE UNIQUE INDEX IF NOT EXISTS followups_by_claim ON followups(claimed_run_id) WHERE claimed_run_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS tool_calls (
    tool_call_id text PRIMARY KEY,
    run_id text NOT NULL REFERENCES runs,
    name text NOT NULL,
    arguments jsonb NOT NULL,
    status text NOT NULL CHECK (status IN
      ('pending','dispatched','received','unknown','completed','failed')),
    result jsonb,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS model_call_id text;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS dispatched_at timestamptz;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS received_at timestamptz;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS warning jsonb;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS activation jsonb;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS decision text;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS assistant_text text;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS document_name text;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS events jsonb NOT NULL DEFAULT '[]';
CREATE INDEX IF NOT EXISTS calls_by_run ON tool_calls(run_id, created_at);
CREATE TABLE IF NOT EXISTS adapter_messages (
    message_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tool_call_id text NOT NULL REFERENCES tool_calls ON DELETE CASCADE,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    direction text NOT NULL CHECK (direction IN ('dispatch','reply')),
    kind text NOT NULL,
    payload bytea NOT NULL
);
CREATE INDEX IF NOT EXISTS adapter_messages_by_call ON adapter_messages(tool_call_id, message_id);
"""


async def codecs(conn):
    await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=model_json, decoder=json.loads)


def normalize_chat_title(text):
    return re.sub(CHAT_TITLE_SPACES, " ", text).strip(" ")


@dataclass(eq=False)
class RunWatcher:
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    state_changed: bool = True


class ConversationNotFound(Exception):
    pass


class ConversationArchived(Exception):
    pass


class ConversationBusy(Exception):
    pass


MAX_STEERS = 8
PENDING_STEER = """steering @> '[{"model_step":null}]'::jsonb"""


class RunSteered(Exception):
    """A steering message superseded a tool before dispatch."""


class RunStore:
    def __init__(self, pool):
        self.pool = pool
        self.listeners: dict[str, set[RunWatcher]] = {}
        self.answer_previews: dict[str, str] = {}

    @contextmanager
    def watch(self, run):
        watcher = RunWatcher()
        group = self.listeners.setdefault(run, set())
        group.add(watcher)
        try:
            yield watcher
        finally:
            group.remove(watcher)
            if not group:
                del self.listeners[run]

    def notify(self, run):
        for watcher in self.listeners.get(run, ()):
            watcher.state_changed = True
            watcher.changed.set()

    def set_answer_preview(self, run, text):
        if self.answer_previews.get(run, "") == text:
            return
        if text:
            self.answer_previews[run] = text
        else:
            self.answer_previews.pop(run, None)
        for watcher in self.listeners.get(run, ()):
            watcher.changed.set()

    async def model_started(self, run, step, evidence):
        async with self.pool.acquire() as conn, conn.transaction():
            steering = await conn.fetchval("""
                SELECT steering FROM runs WHERE run_id=$1 AND NOT cancel_requested
                    AND status IN ('running','waiting_for_fusion') FOR UPDATE
            """, run)
            if steering is None:
                return None
            await conn.execute("INSERT INTO model_steps(run_id,step,evidence) VALUES($1,$2,$3)", run, step, evidence)
            received = []
            for message in steering:
                if message["model_step"] is None:
                    # This records assignment to the sampled input, even if the provider is unreachable.
                    message["model_step"] = step
                    received.append(message)
            if received:
                await conn.execute("UPDATE runs SET steering=$2,updated_at=now() WHERE run_id=$1", run, steering)
        if received:
            self.set_answer_preview(run, "")
            self.notify(run)
            event("run.steer_included", run_id=run, step=step, count=len(received))
        return received

    async def add_steer(self, run, message_id, prompt):
        async with self.pool.acquire() as conn, conn.transaction():
            state = await conn.fetchrow("""
                SELECT steering, status, cancel_requested FROM runs WHERE run_id=$1 FOR UPDATE
            """, run)
            if state is None:
                return "missing"
            messages = state["steering"]
            for message in messages:
                if message["id"] == message_id:
                    return "accepted" if message["prompt"] == prompt else "conflict"
            if state["cancel_requested"] or state["status"] not in ("running", "waiting_for_fusion"):
                return "ended"
            if len(messages) >= MAX_STEERS:
                return "limit"
            messages.append({"id": message_id, "prompt": prompt, "model_step": None})
            await conn.execute("UPDATE runs SET steering=$2,updated_at=now() WHERE run_id=$1", run, messages)
        self.notify(run)
        event("run.steer_accepted", run_id=run, request_id=message_id)
        return "accepted"

    async def steering_pending(self, run):
        return await self.pool.fetchval(f"""
            SELECT {PENDING_STEER} AND NOT cancel_requested AND status IN ('running','waiting_for_fusion')
            FROM runs WHERE run_id=$1
        """, run)

    async def model_finished(self, run, step, outcome):
        await self.pool.execute("""
            UPDATE model_steps SET finished_at=clock_timestamp(), outcome=$3
            WHERE run_id=$1 AND step=$2
        """, run, step, outcome)

    async def start_provider_attempt(self, run, step, destination, body, *, require_live=False):
        return await self.pool.fetchval("""
            INSERT INTO provider_attempts(run_id, step, destination, request_body)
            SELECT $1,$2,$3,$4 WHERE NOT $5 OR EXISTS (
                SELECT FROM runs WHERE run_id=$1 AND NOT cancel_requested
                    AND status IN ('running','waiting_for_fusion') FOR UPDATE
            )
            RETURNING attempt_id
        """, run, step, destination, body, require_live)

    async def finish_provider_attempt(self, attempt, status, request_id, body, error):
        await self.pool.execute("""
            WITH finished AS (
                UPDATE provider_attempts SET finished_at=clock_timestamp(), http_status=$2,
                    provider_request_id=$3, response_body=$4, transport_error=$5 WHERE attempt_id=$1
                RETURNING run_id
            )
            DELETE FROM followups f USING finished p WHERE f.claimed_run_id=p.run_id
        """, attempt, status, request_id, body, error)

    async def trace_snapshot(self, run):
        async with self.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            record = await conn.fetchrow("SELECT * FROM runs WHERE run_id=$1", run)
            if record is None:
                return None
            steps = await conn.fetch("SELECT * FROM model_steps WHERE run_id=$1 ORDER BY step", run)
            attempts = await conn.fetch("""
                SELECT * FROM provider_attempts WHERE run_id=$1 ORDER BY step, attempt_id
            """, run)
            calls = await conn.fetch("SELECT * FROM tool_calls WHERE run_id=$1 ORDER BY created_at, tool_call_id", run)
            messages = await conn.fetch("""
                SELECT m.* FROM adapter_messages m JOIN tool_calls c USING (tool_call_id)
                WHERE c.run_id=$1 ORDER BY m.message_id
            """, run)
            return record, steps, attempts, calls, messages

    async def adapter_message(self, direction, message):
        # Called only for tool commands and matching replies. Handshakes carry credentials.
        call = message["tool_call_id"]
        try:
            await self.pool.execute("""
                INSERT INTO adapter_messages(tool_call_id,direction,kind,payload) VALUES ($1,$2,$3,$4)
            """, call, direction, message["type"], json.dumps(message, ensure_ascii=True).encode())
        except Exception as exc:
            event("trace.write_failed", boundary="adapter." + direction, tool_call_id=call, error_type=type(exc).__name__)

    async def reservations(self):
        rows = await self.pool.fetch("""
            SELECT adapter_session_id, run_id FROM runs WHERE status IN ('running','waiting_for_fusion')
        """)
        return {row["adapter_session_id"]: row["run_id"] for row in rows}

    @classmethod
    @asynccontextmanager
    async def open(cls, url):
        async with AsyncExitStack() as resources:
            phase = "connect"
            try:
                pool = await resources.enter_async_context(asyncpg.create_pool(url, min_size=2, max_size=8, init=codecs))
                phase = "ownership"
                owner = await resources.enter_async_context(pool.acquire())
                if not await owner.fetchval("SELECT pg_try_advisory_lock(672896419)"):
                    raise RuntimeError("Another JusCAD backend owns this database")
                phase = "schema"
                async with owner.transaction():
                    await owner.execute(SCHEMA)
                    # Upgrade databases created before cancellation support, in the startup transaction.
                    has_cancel = await owner.fetchval("""
                        SELECT EXISTS (SELECT FROM pg_attribute WHERE attrelid='runs'::regclass
                                       AND attname='cancel_requested' AND NOT attisdropped)
                    """)
                    if not has_cancel:
                        await owner.execute("""
                            ALTER TABLE runs ADD COLUMN cancel_requested boolean NOT NULL DEFAULT false,
                                DROP CONSTRAINT runs_status_check,
                                ADD CHECK (status IN ('running','waiting_for_fusion','completed',
                                                      'failed','interrupted','canceled'))
                        """)
                    phase = "recover_runs"
                    # A journaled request may have reached the provider. Treat it as an interrupted
                    # run rather than replaying it. The other claims are safe to restore.
                    await owner.execute("""
                        DELETE FROM followups f WHERE EXISTS (SELECT FROM provider_attempts p WHERE p.run_id=f.claimed_run_id)
                    """)
                    await owner.execute("DELETE FROM runs WHERE run_id IN (SELECT claimed_run_id FROM followups)")
                    calls = await owner.execute("""
                        UPDATE tool_calls SET status='unknown', updated_at=now()
                        WHERE status IN ('dispatched','received')
                    """)
                    await owner.execute("""
                        UPDATE tool_calls SET status='failed', error='backend_restarted', updated_at=now()
                        WHERE name='ask_user' AND status='pending'
                    """)
                    runs = await owner.execute("""
                        UPDATE runs r SET status='interrupted', error=COALESCE((
                            SELECT CASE WHEN name='check_motion' THEN 'Backend restarted during a motion sweep'
                                        WHEN name='replace_component' THEN 'Backend restarted during a component replacement'
                                        WHEN name='insert_linked_component' THEN 'Backend restarted during a linked component insertion'
                                        WHEN name='switch_component_configuration' THEN 'Backend restarted during a configuration switch'
                                        WHEN name='update_component_link' THEN 'Backend restarted during a component link update'
                                        WHEN name='set_body_material' THEN 'Backend restarted during a material assignment'
                                        WHEN name='set_component_isolation' THEN 'Backend restarted during a component isolation change'
                                        WHEN name='set_component_visibility' THEN 'Backend restarted during a component visibility change'
                                        WHEN name='set_component_suppression' THEN 'Backend restarted during a component suppression edit'
                                        WHEN name='set_joint_limits' THEN 'Backend restarted during a joint-limit edit'
                                        WHEN name='save_design' THEN 'Backend restarted during a design save'
                                        WHEN name='open_saved_design' THEN 'Backend restarted while opening a saved design'
                                        ELSE 'Backend restarted during an edit to ' || (arguments->>'name') END ||
                                   COALESCE(' in ' || document_name, '') || '. Inspect the design before retrying.'
                            FROM tool_calls WHERE run_id=r.run_id AND name IN ('set_parameter','check_motion','set_joint_limits','replace_component','insert_linked_component','switch_component_configuration','update_component_link','save_design','open_saved_design','set_component_suppression','set_component_visibility','set_component_isolation','set_body_material') AND status='unknown'
                                AND (name != 'update_component_link' OR arguments->>'expected_update_id' IS NOT NULL)
                                AND (name != 'set_body_material' OR arguments->>'expected_change_id' IS NOT NULL)
                            LIMIT 1), 'backend_restarted'), updated_at=now()
                        WHERE status IN ('running','waiting_for_fusion')
                    """)
                    await owner.execute("UPDATE followups SET pause_reason='backend_restarted' WHERE pause_reason IS NULL")
            except Exception as exc:
                event("database.failed", phase=phase, error_type=type(exc).__name__, sqlstate=getattr(exc, "sqlstate", None))
                raise
            event("database.ready", interrupted_runs=int(runs.split()[-1]), uncertain_calls=int(calls.split()[-1]))
            yield cls(pool)

    async def reserve(self, adapter_id, document_id, prompt, conversation_id=None, *, diagnostics=None, images=()):
        async with self.pool.acquire() as conn, conn.transaction():
            if conversation_id is not None and await self._lock_conversation(conn, conversation_id):
                raise ConversationArchived
            if conversation_id and await conn.fetchval(
                "SELECT EXISTS (SELECT FROM followups WHERE conversation_id=$1)", conversation_id
            ):
                raise ConversationBusy
            return await self._insert_run(conn, adapter_id, document_id, prompt, conversation_id, diagnostics, images)

    @staticmethod
    async def _insert_run(conn, adapter_id, document_id, prompt, conversation_id, diagnostics, images):
        run = uuid4().hex
        accepted = await conn.fetchval("""
            INSERT INTO runs(run_id, adapter_session_id, starting_document_id, prompt, conversation_id, status, diagnostics)
            VALUES ($1,$2,$3,$4,$5,'running',$6) ON CONFLICT DO NOTHING RETURNING run_id
        """, run, adapter_id, document_id, prompt, conversation_id or run, diagnostics)
        if accepted and images:
            await conn.executemany("""
                INSERT INTO run_images(image_id, run_id, position, name, media_type, width, height, byte_count, sha256, data)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
            """, [(image["image_id"], run, *(image[key] for key in (
                "position", "name", "media_type", "width", "height", "byte_count", "sha256", "data"))) for image in images])
        return accepted

    async def enqueue_followup(self, conversation, preceding, adapter, document, name, revision, prompt,
                               diagnostics, allow_activation, images):
        async with self.pool.acquire() as conn, conn.transaction():
            if await self._lock_conversation(conn, conversation):
                raise ConversationArchived
            previous = await conn.fetchrow("""
                SELECT status, cancel_requested FROM runs WHERE run_id=$1 AND conversation_id=$2 AND adapter_session_id=$3
            """, preceding, conversation, adapter)
            if not previous:
                raise ConversationNotFound
            count, pause = await conn.fetchrow("""
                SELECT count(*), (array_agg(pause_reason ORDER BY position))[1]
                FROM followups WHERE conversation_id=$1
            """, conversation)
            if count >= 64:
                raise ConversationBusy
            if not pause and (previous["cancel_requested"] or previous["status"] in ("failed", "interrupted", "canceled")):
                pause = "run_stopped" if previous["cancel_requested"] or previous["status"] == "canceled" else "run_failed"
            entry = uuid4().hex
            metadata = [{k: v for k, v in image.items() if k != "data"} for image in images]
            await conn.execute("""
                INSERT INTO followups(followup_id, conversation_id, adapter_session_id, document_id, document_name,
                                      design_revision, prompt, diagnostics, allow_activation, image_metadata, image_data,
                                      pause_reason)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
            """, entry, conversation, adapter, document, name, revision, prompt, diagnostics, allow_activation,
                metadata, [image["data"] for image in images], pause)
            return entry

    @staticmethod
    async def _followups(db, conversation):
        rows = await db.fetch("""
            SELECT followup_id, left(prompt, 180) AS preview, document_name, pause_reason,
                   jsonb_array_length(image_metadata) AS image_count, claimed_run_id IS NOT NULL AS starting
            FROM followups f WHERE conversation_id=$1
                AND NOT EXISTS (SELECT FROM provider_attempts p WHERE p.run_id=f.claimed_run_id)
            ORDER BY position
        """, conversation)
        return [dict(row) for row in rows]

    async def followup_prompt(self, conversation, entry):
        return await self.pool.fetchval("""
            SELECT f.prompt FROM followups f JOIN runs r ON r.run_id=f.conversation_id
            WHERE f.conversation_id=$1 AND f.followup_id=$2 AND f.claimed_run_id IS NULL AND r.archived_at IS NULL
        """, conversation, entry)

    async def followup_received(self, conversation, request_id):
        return await self.pool.fetchval("""
            SELECT EXISTS (SELECT FROM followups WHERE conversation_id=$1 AND diagnostics->>'pilot_request_id'=$2)
                OR EXISTS (SELECT FROM runs WHERE conversation_id=$1 AND diagnostics->>'pilot_request_id'=$2)
        """, conversation, request_id)

    async def edit_followup(self, conversation, entry, prompt):
        async with self.pool.acquire() as conn, conn.transaction():
            if await self._lock_conversation(conn, conversation):
                raise ConversationArchived
            if prompt is None:
                result = await conn.execute(
                    "DELETE FROM followups WHERE conversation_id=$1 AND followup_id=$2 AND claimed_run_id IS NULL",
                    conversation, entry)
            else:
                result = await conn.execute(
                    "UPDATE followups SET prompt=$3 WHERE conversation_id=$1 AND followup_id=$2 AND claimed_run_id IS NULL",
                    conversation, entry, prompt)
            return result.endswith(" 1")

    async def start_followup(self, conversation, design_context, *, resume=None):
        async with self.pool.acquire() as conn, conn.transaction():
            try:
                if await self._lock_conversation(conn, conversation):
                    return None, "archived"
            except ConversationNotFound:
                return None, "missing"
            latest = await conn.fetchrow("""
                SELECT status, cancel_requested FROM runs WHERE conversation_id=$1
                ORDER BY created_at DESC, run_id DESC LIMIT 1 FOR UPDATE
            """, conversation)
            if latest["status"] in ("running", "waiting_for_fusion"):
                return None, "run_active"
            entry = await conn.fetchrow("""
                SELECT followup_id, adapter_session_id, document_id, document_name, design_revision, pause_reason, claimed_run_id
                FROM followups WHERE conversation_id=$1 ORDER BY position LIMIT 1
            """, conversation)
            if not entry or (resume and entry["followup_id"] != resume):
                return None, "missing"
            if entry["claimed_run_id"]:
                return None, "run_active"
            if entry["pause_reason"] and not resume:
                return None, entry["pause_reason"]

            reason = None
            context = design_context(entry["adapter_session_id"], entry["document_id"], resume=bool(resume))
            if not resume and (latest["cancel_requested"] or latest["status"] != "completed"):
                reason = "run_stopped" if latest["status"] == "canceled" or latest["cancel_requested"] else "run_failed"
            elif context is None:
                reason = "adapter_disconnected"
            elif context[1] != entry["document_id"] or (not resume and context[2] != entry["design_revision"]):
                reason = "design_changed"
            if reason is None:
                payload = await conn.fetchrow("""
                    SELECT prompt, diagnostics, allow_activation, image_metadata, image_data
                    FROM followups WHERE followup_id=$1
                """, entry["followup_id"])
                images = [dict(meta, data=data) for meta, data in zip(payload["image_metadata"], payload["image_data"], strict=True)]
                run = await self._insert_run(conn, context[0], entry["document_id"], payload["prompt"],
                                             conversation, payload["diagnostics"], images)
                if run:
                    await conn.execute("UPDATE followups SET claimed_run_id=$2 WHERE followup_id=$1", entry["followup_id"], run)
                    return {**dict(entry), **{k: v for k, v in dict(payload).items() if k != "image_data"},
                            "run_id": run, "context": context, "resume": bool(resume)}, None
                return None, "adapter_busy"
            # An unsuccessful resume leaves the whole queue paused. During auto-advance a
            # separately paused tail must also keep its reason until the engineer resumes it.
            await conn.execute("""
                UPDATE followups SET pause_reason=$2 WHERE conversation_id=$1 AND pause_reason IS NULL
            """, conversation, reason)
            return None, reason

    async def finalize_followup(self, conversation, entry, *, reject=None, preserve_run=False):
        async with self.pool.acquire() as conn, conn.transaction():
            await self._lock_conversation(conn, conversation)
            run = entry["run_id"]
            claimed = await conn.fetchval("""
                SELECT EXISTS (SELECT FROM followups WHERE followup_id=$1 AND claimed_run_id=$2)
            """, entry["followup_id"], run)
            if not claimed:
                return False
            if reject:
                if preserve_run and await conn.fetchval("SELECT EXISTS (SELECT FROM provider_attempts WHERE run_id=$1)", run):
                    await conn.execute("DELETE FROM followups WHERE claimed_run_id=$1", run)
                    return False
                await conn.execute("""
                    UPDATE followups SET pause_reason=$2, claimed_run_id=NULL WHERE conversation_id=$1
                """, conversation, reject)
                if not preserve_run:
                    await conn.execute("DELETE FROM runs WHERE run_id=$1", run)
                return False
            if entry["resume"]:
                adapter, document, revision = entry["context"]
                await conn.execute("""
                    UPDATE followups SET pause_reason=NULL,
                        adapter_session_id=CASE WHEN adapter_session_id=$2 AND document_id IS NOT DISTINCT FROM $3
                                                THEN $4 ELSE adapter_session_id END,
                        design_revision=CASE WHEN adapter_session_id=$2 AND document_id IS NOT DISTINCT FROM $3
                                             THEN $5 ELSE design_revision END
                    WHERE conversation_id=$1 AND followup_id<>$6
                """, conversation, entry["adapter_session_id"], document, adapter, revision, entry["followup_id"])
            return True

    async def waiting_followup_chats(self, adapter):
        return [row["conversation_id"] for row in await self.pool.fetch("""
            SELECT DISTINCT conversation_id FROM followups
            WHERE adapter_session_id=$1 AND pause_reason IS NULL AND claimed_run_id IS NULL
        """, adapter)]

    @staticmethod
    async def _image_metadata(db, runs):
        grouped = {}
        if runs:
            rows = await db.fetch("""
                SELECT run_id, image_id, position, name, media_type, width, height, byte_count, sha256
                FROM run_images WHERE run_id=ANY($1::text[]) ORDER BY run_id, position
            """, runs)
            for row in rows:
                image = dict(row)
                grouped.setdefault(image.pop("run_id"), []).append(image)
        return grouped

    async def run_images(self, run):
        return (await self._image_metadata(self.pool, [run])).get(run, [])

    async def image_payloads(self, ids):
        rows = await self.pool.fetch("SELECT image_id, data FROM run_images WHERE image_id=ANY($1::text[])", ids)
        return {row["image_id"]: row["data"] for row in rows}

    async def get_run_image(self, run, image):
        return await self.pool.fetchrow("""
            SELECT media_type, data FROM run_images WHERE run_id=$1 AND image_id=$2
        """, run, image)

    @staticmethod
    async def _lock_conversation(conn, conversation):
        # Both archive and follow-up reservation serialize on the first run.
        archived = await conn.fetchval("""
            SELECT archived_at IS NOT NULL FROM runs WHERE run_id=$1 AND conversation_id=$1 FOR UPDATE
        """, conversation)
        if archived is None:
            raise ConversationNotFound
        return archived

    async def set_conversation_archived(self, conversation, archived):
        async with self.pool.acquire() as conn, conn.transaction():
            previous = await self._lock_conversation(conn, conversation)
            if previous == archived:
                return False
            if archived and await conn.fetchval("""
                SELECT EXISTS (SELECT 1 FROM runs
                               WHERE conversation_id=$1 AND status IN ('running','waiting_for_fusion'))
            """, conversation):
                raise ConversationBusy
            await conn.execute("""
                UPDATE runs SET archived_at=CASE WHEN $2 THEN clock_timestamp() END WHERE run_id=$1
            """, conversation, archived)
            if archived:
                await conn.execute("UPDATE followups SET pause_reason='archived' WHERE conversation_id=$1", conversation)
            return True

    async def cancel(self, run):
        async with self.pool.acquire() as conn, conn.transaction():
            conversation = await conn.fetchval("SELECT conversation_id FROM runs WHERE run_id=$1", run)
            if conversation is None:
                return None
            await self._lock_conversation(conn, conversation)
            record = await conn.fetchrow("SELECT status, conversation_id FROM runs WHERE run_id=$1 FOR UPDATE", run)
            if not record:
                return None
            status = record["status"]
            latest = await conn.fetchval("""
                SELECT run_id FROM runs WHERE conversation_id=$1 ORDER BY created_at DESC, run_id DESC LIMIT 1
            """, conversation)
            if latest == run:
                await conn.execute("""
                    DELETE FROM followups f WHERE f.claimed_run_id=$1
                        AND EXISTS (SELECT FROM provider_attempts p WHERE p.run_id=f.claimed_run_id)
                """, run)
                await conn.execute("""
                    UPDATE followups SET pause_reason='run_stopped',
                        claimed_run_id=CASE WHEN claimed_run_id=$2 THEN NULL ELSE claimed_run_id END
                    WHERE conversation_id=$1
                """, conversation, run)
                if status == "completed":
                    await conn.execute("UPDATE runs SET cancel_requested=true WHERE run_id=$1", run)
            if status not in {"running", "waiting_for_fusion"}:
                return status
            dispatched = await conn.fetchval("""
                SELECT EXISTS (SELECT FROM tool_calls WHERE run_id=$1
                               AND status IN ('dispatched','received','unknown')
                               AND (activation IS NULL OR activation->>'dispatched' = 'true'))
            """, run)
            await conn.execute("""
                UPDATE runs SET cancel_requested=true, updated_at=now(),
                                status=CASE WHEN $2 THEN status ELSE 'canceled' END
                WHERE run_id=$1
            """, run, dispatched)
            await conn.execute("""
                UPDATE tool_calls SET status='failed',
                    error=CASE WHEN status='pending' THEN 'canceled_before_dispatch' ELSE 'canceled_before_resume' END,
                    updated_at=now()
                WHERE run_id=$1 AND (status='pending' OR
                      (status IN ('dispatched','received','unknown') AND activation->>'dispatched'='false'))
            """, run)
            await conn.execute("""
                UPDATE tool_calls SET decision='cancel' WHERE run_id=$1 AND warning IS NOT NULL
                AND decision IS NULL AND status IN ('received','dispatched','unknown')
            """, run)
        self.notify(run)
        return "canceling" if dispatched else "canceled"

    async def record_warning(self, run, call, warning, *, retry):
        async with self.pool.acquire() as conn, conn.transaction():
            canceled = await conn.fetchval("SELECT cancel_requested FROM runs WHERE run_id=$1 FOR UPDATE", run)
            await conn.execute("""
                UPDATE tool_calls SET status='received', warning=$2, updated_at=now(),
                    events=CASE WHEN warning IS DISTINCT FROM $2 OR $3 THEN events || jsonb_build_array(
                        jsonb_build_object('warning',$2::jsonb)) ELSE events END,
                    decision=CASE WHEN $3 THEN NULL WHEN $4 AND warning IS NULL THEN COALESCE(decision,'cancel') ELSE decision END
                WHERE tool_call_id=$1
            """, call, warning, retry, canceled)
        self.notify(run)

    async def choose_warning(self, run, call, decision):
        async with self.pool.acquire() as conn, conn.transaction():
            available = await conn.fetchval("""
                SELECT NOT cancel_requested AND status IN ('running','waiting_for_fusion')
                FROM runs WHERE run_id=$1 FOR UPDATE
            """, run)
            if not available:
                return False
            accepted = await conn.fetchval("""
                UPDATE tool_calls SET decision=$3, updated_at=now(),
                events=CASE WHEN decision IS NULL THEN events || jsonb_build_array(jsonb_build_object('decision',$3::text))
                       ELSE events END WHERE run_id=$1 AND tool_call_id=$2
                AND warning IS NOT NULL AND status IN ('received','unknown')
                AND (decision IS NULL OR decision=$3) RETURNING true
            """, run, call, decision)
        self.notify(run)
        return bool(accepted)

    async def warning_decision(self, call):
        return await self.pool.fetchval("SELECT decision FROM tool_calls WHERE tool_call_id=$1", call)

    async def answer_clarification(self, run, call, answer):
        async with self.pool.acquire() as conn, conn.transaction():
            # Order answers against Stop using the same run row lock.
            available = await conn.fetchval("""
                SELECT NOT cancel_requested AND status IN ('running','waiting_for_fusion')
                FROM runs WHERE run_id=$1 FOR UPDATE
            """, run)
            if not available:
                return False
            accepted = await conn.fetchval("""
                UPDATE tool_calls SET status='completed', result=$3, updated_at=now()
                WHERE run_id=$1 AND tool_call_id=$2 AND name='ask_user' AND status='pending'
                RETURNING true
            """, run, call, {"answer": answer})
        if accepted:
            self.notify(run)
        return bool(accepted)

    async def wait_for_clarification(self, run, call):
        with self.watch(run) as watcher:
            while True:
                watcher.changed.clear()
                row = await self.pool.fetchrow("SELECT status, result FROM tool_calls WHERE tool_call_id=$1", call)
                if row is None or row["status"] != "pending":
                    return row["result"] if row and row["status"] == "completed" else None
                await watcher.changed.wait()

    async def record_activation(self, run, call, attempt, reason, document_name):
        activation = {"attempt": attempt, "reason": reason, "document_name": document_name,
                      "resuming": False, "dispatched": False}
        recorded = await self.pool.fetchval("""
            UPDATE tool_calls SET status='received', updated_at=now(),
                activation=CASE WHEN (activation->>'attempt')::integer=$4 THEN activation ELSE $3 END,
                events=CASE WHEN (activation->>'attempt')::integer=$4 THEN events
                            ELSE events || jsonb_build_array(jsonb_build_object('activation',$3::jsonb)) END
            WHERE run_id=$1 AND tool_call_id=$2 AND status IN ('dispatched','received','unknown')
                AND (activation IS NULL OR (activation->>'attempt')::integer <= $4)
            RETURNING true
        """, run, call, activation, attempt)
        if recorded:
            self.notify(run)
        return bool(recorded)

    async def choose_activation(self, run, call, attempt):
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("SELECT status,cancel_requested FROM runs WHERE run_id=$1 FOR UPDATE", run)
            if not row:
                return None
            pending = await conn.fetchrow("""
                SELECT status,activation FROM tool_calls WHERE run_id=$1 AND tool_call_id=$2 FOR UPDATE
            """, run, call)
            if not pending or not (activation := pending["activation"]):
                return None
            if row["status"] not in ("running", "waiting_for_fusion"):
                return row["status"]
            if row["cancel_requested"]:
                return "canceling"
            if pending["status"] not in ("dispatched", "received", "unknown"):
                return pending["status"]
            if activation["resuming"]:
                return "resuming"
            if activation["attempt"] != attempt:
                return "waiting"
            await conn.execute("""
                UPDATE tool_calls SET activation=jsonb_set(activation, '{resuming}', 'true'), updated_at=now(),
                    events=events || jsonb_build_array(jsonb_build_object('resume_activation',$2::integer))
                WHERE tool_call_id=$1
            """, call, attempt)
        self.notify(run)
        return "resuming"

    async def activation_action(self, run, call, attempt):
        # A paused adapter has confirmed this call has no work in progress.
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("SELECT status,cancel_requested FROM runs WHERE run_id=$1 FOR UPDATE", run)
            if row["status"] not in ("running", "waiting_for_fusion"):
                return "canceled"
            activation = await conn.fetchval("SELECT activation FROM tool_calls WHERE tool_call_id=$1", call)
            if not activation or activation["attempt"] != attempt:
                return None
            if not row["cancel_requested"]:
                if not activation["resuming"]:
                    return None
                await conn.execute("""
                    UPDATE tool_calls SET activation=jsonb_set(activation, '{dispatched}', 'true'), updated_at=now()
                    WHERE tool_call_id=$1 AND activation->>'dispatched'='false'
                """, call)
                return "resume"
            await conn.execute("""
                UPDATE tool_calls SET status='failed', error='canceled_before_resume', updated_at=now()
                WHERE tool_call_id=$1
            """, call)
            await conn.execute("UPDATE runs SET status='canceled', updated_at=now() WHERE run_id=$1", run)
        self.notify(run)
        return "canceled"

    async def dispatch(self, run, call):
        # The run lock orders Stop and steering against the dispatch decision.
        async with self.pool.acquire() as conn, conn.transaction():
            state = await conn.fetchrow(f"""
                SELECT NOT cancel_requested AND status IN ('running','waiting_for_fusion') AS allowed,
                       {PENDING_STEER} AS steered
                FROM runs WHERE run_id=$1 FOR UPDATE
            """, run)
            allowed = state is not None and state["allowed"]
            steered = allowed and state["steered"]
            if steered:
                await conn.execute("""
                    UPDATE tool_calls SET status='failed',error='superseded_by_steering',updated_at=now()
                    WHERE tool_call_id=$1
                """, call)
            elif allowed:
                await conn.execute("UPDATE tool_calls SET status='dispatched', dispatched_at=COALESCE(dispatched_at,now()), updated_at=now() WHERE tool_call_id=$1", call)
        self.notify(run)
        if steered:
            raise RunSteered()
        return allowed

    async def finish_cancellation(self, run):
        finished = await self.pool.fetchval("""
            UPDATE runs SET status='canceled', updated_at=now() WHERE run_id=$1
            AND cancel_requested AND status IN ('running','waiting_for_fusion') RETURNING true
        """, run)
        if finished:
            self.notify(run)
        return finished

    async def run_state(self, run, status, *, answer=None, error=None, check_steering=False):
        updated = await self.pool.fetchval(f"""
            UPDATE runs SET status=CASE WHEN cancel_requested AND $2 IN ('failed','completed')
                                    THEN 'canceled' ELSE $2 END,
                            answer=CASE WHEN NOT cancel_requested THEN $3 END,
                            error=CASE WHEN NOT cancel_requested THEN $4 END, updated_at=now()
            WHERE run_id=$1 AND status IN ('running','waiting_for_fusion')
                AND (NOT $5 OR cancel_requested OR NOT ({PENDING_STEER})) RETURNING true
        """, run, status, answer, error, check_steering)
        if check_steering and not updated:
            return False
        event("run.transition", run_id=run, requested_status=status)
        self.notify(run)
        return bool(updated)

    async def add_call(self, run, name, args, assistant_text=None, document_name=None, model_call_id=None, *,
                       completed_result=None):
        state = await self.pool.fetchrow(f"""
            WITH live AS (
                SELECT run_id,{PENDING_STEER} AS steered FROM runs WHERE run_id=$2 AND NOT cancel_requested
                    AND status IN ('running','waiting_for_fusion') FOR UPDATE
            ), saved AS (
                INSERT INTO tool_calls(tool_call_id,run_id,name,arguments,status,assistant_text,document_name,model_call_id,result)
                SELECT $1,run_id,$3,$4,CASE WHEN $8::jsonb IS NULL THEN 'pending' ELSE 'completed' END,$5,$6,$7,$8
                FROM live WHERE NOT steered RETURNING tool_call_id
            )
            SELECT steered,(SELECT tool_call_id FROM saved) AS call FROM live
        """, uuid4().hex, run, name, args, assistant_text, document_name, model_call_id, completed_result)
        if state and state["steered"]:
            raise RunSteered()
        self.notify(run)
        return state["call"] if state else None

    async def reject_call(self, run, name, raw, reason, assistant_text, model_call_id=None):
        # PostgreSQL jsonb cannot represent NUL or unpaired surrogates.
        diagnostic_args = raw.encode("utf-8", "backslashreplace").decode("utf-8").replace("\x00", r"\u0000")
        state = await self.pool.fetchrow(f"""
            WITH live AS (
                SELECT run_id,{PENDING_STEER} AS steered FROM runs WHERE run_id=$2 AND NOT cancel_requested
                    AND status IN ('running','waiting_for_fusion') FOR UPDATE
            ), saved AS (
                INSERT INTO tool_calls(tool_call_id,run_id,name,arguments,status,error,assistant_text,model_call_id)
                SELECT $1,run_id,$3,$4,'failed',$5,$6,$7 FROM live WHERE NOT steered RETURNING tool_call_id
            )
            SELECT steered,EXISTS (SELECT FROM saved) AS recorded FROM live
        """, uuid4().hex, run, name, {"submitted_arguments": diagnostic_args},
            "Rejected before execution: " + reason, assistant_text, model_call_id)
        if state and state["steered"]:
            raise RunSteered()
        self.notify(run)
        return bool(state and state["recorded"])

    async def finish_edit(self, run, call, result, answer, error, *, uncertain=False):
        # Settle the reservation and its CAD outcome together, even if Stop is racing us.
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("""
                UPDATE runs SET status=CASE WHEN cancel_requested THEN 'canceled' ELSE $2 END,
                    answer=$3, error=$4, updated_at=now() WHERE run_id=$1
            """, run, "failed" if error else "completed", answer, error)
            await conn.execute("""
                UPDATE tool_calls SET status=$2, result=$3, updated_at=now() WHERE tool_call_id=$1
            """, call, "unknown" if uncertain else ("failed" if error else "completed"), result)
        event("edit.settled", run_id=run, tool_call_id=call, uncertain=uncertain, error=bool(error))
        self.notify(run)

    async def target_closed(self, run, call, name):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("""
                UPDATE runs SET status='canceled', error=$2, updated_at=now()
                WHERE run_id=$1 AND status IN ('running','waiting_for_fusion')
            """, run, f'Run canceled because “{name}” was closed.')
            await conn.execute("""
                UPDATE tool_calls SET status='failed', error='document_closed', updated_at=now()
                WHERE tool_call_id=$1 AND run_id=$2
            """, call, run)
        event("tool.target_closed", run_id=run, tool_call_id=call)
        self.notify(run)

    async def call_state(self, call, status, *, result=None, error=None):
        run = await self.pool.fetchval("""
            UPDATE tool_calls SET status=$2, result=$3, error=$4, updated_at=now(),
                received_at=CASE WHEN $2='received' THEN COALESCE(received_at,now()) ELSE received_at END
            WHERE tool_call_id=$1 RETURNING run_id
        """, call, status, result, error)
        event("tool.state", run_id=run, tool_call_id=call, status=status)
        self.notify(run)

    async def conversations(self, search=None, *, archived=False):
        return await self._conversation_list(self.pool, search, archived=archived)

    async def sidebar(self, current_id):
        if current_id is None:
            return {"chats": [dict(row) for row in await self._conversation_list(self.pool)],
                    "current_archived": None, "current_last_run_id": None}
        async with self.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            chats = await self._conversation_list(conn)
            current = await conn.fetchrow("""
                SELECT archived_at IS NOT NULL AS archived,
                    (SELECT run_id FROM runs WHERE conversation_id=$1 ORDER BY created_at DESC, run_id DESC LIMIT 1)
                    AS last_run_id
                FROM runs WHERE run_id=$1 AND conversation_id=$1
            """, current_id)
            queue = await self._followups(conn, current_id) if current and not current["archived"] else []
            return {"chats": [dict(row) for row in chats],
                    "current_archived": current["archived"] if current else None,
                    "current_last_run_id": current["last_run_id"] if current else None,
                    **({"current_queue": queue} if queue else {})}

    @staticmethod
    async def _conversation_list(db, search=None, *, archived=False):
        if search is not None:
            search = normalize_chat_title(search) or None
        return await db.fetch("""
            WITH chats AS (
                SELECT latest.conversation_id, COALESCE(saved.title, left(first_turn.prompt, 80)) AS title,
                       saved.title AS custom_title, latest.run_id AS last_run_id, latest.updated_at, first_turn.archived_at
                FROM (SELECT DISTINCT ON (conversation_id) conversation_id, run_id, updated_at
                      FROM runs ORDER BY conversation_id, created_at DESC, run_id DESC) latest
                JOIN runs first_turn ON first_turn.run_id=latest.conversation_id
                LEFT JOIN conversation_titles saved ON saved.conversation_id=latest.conversation_id
                WHERE (first_turn.archived_at IS NOT NULL) = $3
            )
            SELECT conversation_id, title, custom_title, last_run_id, updated_at FROM chats
            WHERE $1::text IS NULL OR strpos(
                lower(regexp_replace(title, $2, ' ', 'g')), lower($1)
            ) > 0
            ORDER BY archived_at DESC, updated_at DESC, last_run_id DESC
            LIMIT CASE WHEN NOT $3 THEN 100 END
        """, search, CHAT_TITLE_SPACES, archived)

    async def rename_conversation(self, conversation, title):
        return await self.pool.fetchval("""
            INSERT INTO conversation_titles (conversation_id, title)
            SELECT run_id, $2 FROM runs WHERE run_id=$1 AND conversation_id=$1
            ON CONFLICT (conversation_id) DO UPDATE SET title=EXCLUDED.title
            RETURNING title
        """, conversation, title)

    async def fork_conversation(self, conversation, through):
        async with self.pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
            boundary = await conn.fetchrow("""
                SELECT r.created_at, r.status, COALESCE(t.title, root.prompt) AS title
                FROM runs r JOIN runs root ON root.run_id=r.conversation_id
                LEFT JOIN conversation_titles t ON t.conversation_id=root.run_id
                WHERE r.conversation_id=$1 AND r.run_id=$2
            """, conversation, through)
            if boundary is None:
                raise ConversationNotFound
            if boundary["status"] != "completed":
                raise ConversationBusy
            prefix = await conn.fetch("""
                SELECT run_id, status FROM runs WHERE conversation_id=$1 AND (created_at,run_id)<=($2,$3)
                ORDER BY created_at, run_id
            """, conversation, boundary["created_at"], through)
            if any(turn["status"] in ("running", "waiting_for_fusion") for turn in prefix):
                raise ConversationBusy

            source = [turn["run_id"] for turn in prefix]
            # Sorting fresh IDs preserves the original order even when two saved timestamps tie.
            copies = sorted(uuid4().hex for _ in source)
            fork = copies[0]
            await conn.execute("""
                WITH ids AS (SELECT * FROM unnest($1::text[], $2::text[]) AS i(old_id,new_id))
                INSERT INTO runs(run_id, conversation_id, adapter_session_id, starting_document_id, prompt, status,
                                 answer, error, created_at, updated_at, steering, diagnostics)
                SELECT i.new_id,$3,r.adapter_session_id,r.starting_document_id,r.prompt,r.status,r.answer,r.error,
                       r.created_at,CASE WHEN r.run_id=$4 THEN clock_timestamp() ELSE r.updated_at END,
                       COALESCE((
                           SELECT jsonb_agg(jsonb_set(item,'{id}',to_jsonb(replace(gen_random_uuid()::text,'-',''))) ORDER BY ord)
                           FROM jsonb_array_elements(r.steering) WITH ORDINALITY AS entries(item,ord)
                       ),'[]'::jsonb),
                       jsonb_strip_nulls(jsonb_build_object(
                           'model',r.diagnostics->>'model','reasoning_effort',r.diagnostics->>'reasoning_effort',
                           'mode',r.diagnostics->>'mode',
                           'forked_response_model',COALESCE(r.diagnostics->>'forked_response_model',m.model)
                       ))
                FROM ids i JOIN runs r ON r.run_id=i.old_id
                LEFT JOIN LATERAL (
                    SELECT CASE WHEN outcome->>'status'='completed' AND outcome->'calls'='[]'::jsonb
                                THEN outcome->>'model' END AS model
                    FROM model_steps WHERE run_id=r.run_id ORDER BY step DESC LIMIT 1
                ) m ON true
            """, source, copies, fork, through)
            calls = await conn.fetch("""
                SELECT tool_call_id FROM tool_calls WHERE run_id=ANY($1::text[])
                ORDER BY created_at, tool_call_id
            """, source)
            if calls:
                await conn.execute("""
                    WITH runs_map AS (SELECT * FROM unnest($1::text[], $2::text[]) AS i(old_id,new_id)),
                         calls_map AS (SELECT * FROM unnest($3::text[], $4::text[]) AS i(old_id,new_id))
                    INSERT INTO tool_calls(tool_call_id,run_id,name,arguments,status,result,error,created_at,updated_at,
                                           warning,activation,decision,assistant_text,document_name,events)
                    SELECT c.new_id,r.new_id,t.name,t.arguments,t.status,t.result,t.error,t.created_at,t.updated_at,
                           t.warning,t.activation,t.decision,t.assistant_text,t.document_name,t.events
                    FROM tool_calls t JOIN runs_map r ON r.old_id=t.run_id
                    JOIN calls_map c ON c.old_id=t.tool_call_id
                """, source, copies, [call["tool_call_id"] for call in calls], sorted(uuid4().hex for _ in calls))
            await conn.execute("""
                WITH ids AS (SELECT * FROM unnest($1::text[], $2::text[]) AS i(old_id,new_id))
                INSERT INTO run_images(image_id,run_id,position,name,media_type,width,height,byte_count,sha256,data)
                SELECT replace(gen_random_uuid()::text,'-',''),i.new_id,p.position,p.name,p.media_type,p.width,
                       p.height,p.byte_count,p.sha256,p.data
                FROM run_images p JOIN ids i ON i.old_id=p.run_id
            """, source, copies)
            name = normalize_chat_title(boundary["title"])[:71].rstrip() or "Chat"
            await conn.execute("INSERT INTO conversation_titles(conversation_id,title) VALUES ($1,$2)", fork, name + " (branch)")
            return fork

    async def _history_rows(self, run, *, turn=None):
        # Number turns within this chat only. Fetch call payloads only for the selected turns.
        return await self.pool.fetch("""
            WITH numbered AS (
                SELECT r.*, row_number() OVER (ORDER BY r.created_at,r.run_id) AS turn
                FROM runs r JOIN runs current ON current.conversation_id=r.conversation_id
                WHERE current.run_id=$1 AND (r.created_at,r.run_id)<(current.created_at,current.run_id)
            ), selected AS (
                SELECT * FROM numbered WHERE $2::bigint IS NULL OR turn=$2 ORDER BY turn DESC LIMIT 32
            )
            SELECT run_id,turn,prompt,answer,status,error,starting_document_id,steering,
                COALESCE((SELECT jsonb_agg(jsonb_build_object(
                    'assistant_text',assistant_text,'document_name',document_name,'name',name,'arguments',arguments,'status',status,'result',result,
                    'error',error,'warning',warning,'decision',decision,'events',events
                ) ORDER BY created_at,tool_call_id) FROM tool_calls WHERE run_id=s.run_id),'[]') AS calls
            FROM selected s ORDER BY turn DESC
        """, run, turn)

    async def history_page(self, run, turn, offset):
        rows = await self._history_rows(run, turn=turn)
        if not rows:
            return {"error": "No such earlier turn in this chat."}
        row = dict(rows[0])
        images = await self.run_images(row.pop("run_id"))
        if images:
            row = {"images": images, **row}
        record = model_json(row)
        if offset >= len(record):
            return {"error": "Offset is beyond the end of this turn."}
        end = offset + 8000
        return {"turn": turn, "offset": offset, "text": record[offset:end],
                "next_offset": end if end < len(record) else None}

    async def history_image(self, run, turn, image_number):
        row = await self.pool.fetchrow("""
            SELECT image_id, position, name, media_type, width, height, byte_count, sha256
            FROM run_images
            WHERE run_id=(
                SELECT earlier.run_id FROM runs earlier
                JOIN runs current ON current.conversation_id=earlier.conversation_id
                WHERE current.run_id=$1 AND (earlier.created_at,earlier.run_id)<(current.created_at,current.run_id)
                ORDER BY earlier.created_at,earlier.run_id OFFSET $2 LIMIT 1
            ) AND position=$3
        """, run, turn - 1, image_number)
        return {"turn": turn, "image": dict(row)} if row else {"error": "No such image on an earlier turn in this chat."}

    async def history(self, run):
        rows = await self._history_rows(run)
        images_by_run = await self._image_metadata(self.pool, [row["run_id"] for row in rows])
        recent = []
        compacted = 0
        remaining = 64000
        for row in rows:
            details = {"turn": row["turn"], "status": row["status"], "error": row["error"],
                       "starting_document_id": row["starting_document_id"], "calls": row["calls"]}
            if row["steering"]:
                details["steering"] = [{key: item[key] for key in ("prompt", "model_step")}
                                       for item in row["steering"]]
            images = images_by_run.get(row["run_id"], ())
            if images:
                details["images"] = [image["position"] for image in images]
            prompt, answer = row["prompt"], row["answer"]
            trace = model_json(details)
            if len(trace) + len(prompt) + len(answer or "") > min(remaining, 24000):
                # Preserve the outcome even when one geometry read dwarfs the conversation.
                summaries = []
                for call in row["calls"]:
                    summary = {k: call[k] for k in ("name", "status", "document_name", "error", "decision")
                               if call.get(k) is not None}
                    if call["name"] == "set_parameter" and isinstance(call["result"], dict):
                        summary["edit_outcome"] = call["result"].get("status")
                        summary["parameter"] = call["arguments"].get("name")
                    if call["name"] == "ask_user" and isinstance(call["result"], dict):
                        summary["clarification"] = {"question": call["arguments"].get("question"),
                                                    "answer": call["result"].get("answer")}
                    if call["name"] == "update_component_link" and isinstance(call["result"], dict):
                        plan = call["result"]
                        if plan.get("status") == "preview":
                            summary["update_preview"] = {key: plan[key] for key in (
                                "update_id", "source_name", "configuration", "from_version", "to_version")}
                    if call["name"] == "set_body_material" and isinstance(call["result"], dict):
                        plan = call["result"]
                        if plan.get("status") == "preview":
                            summary["material_preview"] = {key: plan[key] for key in (
                                "change_id", "material_name", "library_name", "body_name")}
                    summaries.append(summary)
                details["calls"] = summaries
                if row["steering"]:
                    details["steering"] = [{**item, "prompt": item["prompt"][:2000]} for item in details["steering"]]
                details["compacted"] = True
                trace = model_json(details)
                prompt, answer = prompt[:2000], answer[:2000] if answer else answer
            messages = [{"role": "user", "content": prompt},
                        {"role": "assistant", "content": "Recorded turn: " + trace}]
            if answer:
                messages.append({"role": "assistant", "content": answer})
            size = sum(len(m["content"]) for m in messages)
            if size > remaining:
                break
            remaining -= size
            messages[0]["content"] = user_content(prompt, images, row["turn"])
            recent.append(messages)
            compacted += int(details.get("compacted", False))
        messages = []
        if rows:
            messages.append({"role": "assistant", "content":
                f"Chat archive contains turns 1 through {rows[0]['turn']}. "
                "Use read_chat_turn for earlier or compacted details."})
        event("history.loaded", run_id=run, available_turns=rows[0]["turn"] if rows else 0,
              included_turns=len(recent), compacted_turns=compacted, context_characters=64000 - remaining)
        for group in reversed(recent):
            messages.extend(group)
        return messages

    async def get(self, run):
        rows = await self._turns(run, whole_chat=False)
        return rows[0] if rows else None

    async def conversation(self, conversation):
        return await self._turns(conversation, whole_chat=True)

    async def _turns(self, key, *, whole_chat):
        column = "conversation_id" if whole_chat else "run_id"
        async with self.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            rows = await conn.fetch(f"""
                SELECT run_id, conversation_id, adapter_session_id, prompt,
                    archived_at,
                    CASE WHEN cancel_requested AND status IN ('running','waiting_for_fusion')
                         THEN 'canceling' ELSE status END AS status,
                    answer, error, created_at, updated_at, steering, diagnostics->>'model' AS requested_model,
                    diagnostics->>'reasoning_effort' AS requested_reasoning_effort,
                    COALESCE(diagnostics->>'mode', 'default') AS requested_mode,
                    CASE WHEN answer IS NOT NULL THEN COALESCE(diagnostics->>'forked_response_model', (
                        SELECT CASE WHEN outcome->>'status' = 'completed' AND outcome->'calls' = '[]'::jsonb
                                    THEN outcome->>'model' END
                        FROM model_steps WHERE model_steps.run_id = runs.run_id
                        ORDER BY step DESC LIMIT 1
                    )) END AS response_model
                FROM runs WHERE {column}=$1 ORDER BY created_at, run_id
            """, key)
            turns = {row["run_id"]: {**row, "tool_calls": []} for row in rows}
            for run_id, images in (await self._image_metadata(conn, list(turns))).items():
                turns[run_id]["images"] = images
            for turn in turns.values():
                if not turn["steering"]:
                    del turn["steering"]
                if turn.pop("archived_at") is not None and whole_chat:
                    turn["conversation_archived"] = True
            if whole_chat and rows:
                custom_title = await conn.fetchval("SELECT title FROM conversation_titles WHERE conversation_id=$1", key)
                if custom_title is not None:
                    turns[rows[0]["run_id"]]["conversation_title"] = custom_title
            calls = await conn.fetch("""
                SELECT run_id,tool_call_id,name,arguments,status,result,error,warning,decision,activation,
                       document_name,created_at,updated_at
                FROM tool_calls WHERE run_id=ANY($1::text[]) ORDER BY created_at,tool_call_id
            """, list(turns))
            for call in calls:
                record = dict(call)
                if record["name"] == "update_plan":
                    # Only a successful update replaces the checklist. The tool trace retains every attempt.
                    if record["status"] == "completed":
                        turns[record["run_id"]]["progress_plan"] = record["arguments"]["plan"]
                    continue
                if "submitted_arguments" in record["arguments"]:
                    record["arguments"] = {}
                if record["name"] == "read_chat_turn" and record["result"] is not None:
                    record["result"] = {k: v for k, v in record["result"].items() if k != "text"}
                if record["name"] == "list_open_documents" and record["result"] is not None:
                    # The Pilot can distinguish the active row without receiving internal IDs.
                    inventory = record["result"]
                    record["result"] = {"documents": [
                        {"name": doc["name"], "active": doc["document_id"] == inventory["active_document_id"],
                         **{key: doc[key] for key in DOCUMENT_STATUS_FIELDS if key in doc}}
                        for doc in inventory["documents"]
                    ]}
                if record["name"] in ("inspect_entity", "measure_distance", "measure_angle",
                                      "get_physical_properties", "check_interference", "select_entities"):
                    record["arguments"] = {}
                    if record["name"] == "inspect_entity" and record["result"] is not None:
                        record["result"] = pilot_inspection(record["result"])
                if record["name"] in ("check_assembly", "check_target_interference"):
                    record["arguments"].pop("target_document_id", None)
                    record["arguments"].pop("targets", None)
                    if record["result"] is not None:
                        record["result"] = pilot_check_result(record["result"])
                if record["name"] in ("get_selection", "select_entities") and record["result"] is not None:
                    selection = record["result"]
                    selection.pop("document_id")
                    for item in selection["items"]:
                        item.pop("ref")
                if record["name"] == "get_bounding_boxes" or record["name"] in BODY_TOPOLOGY_PAGES:
                    record["arguments"] = {}
                    if record["result"] is not None:
                        record["result"].pop("document_id")
                        for item in record["result"]["items"]:
                            item.pop("ref")
                if record["name"] in ("replace_component", "set_component_visibility", "set_component_isolation"):
                    record["arguments"] = {}
                if record["name"] == "insert_linked_component":
                    record["arguments"].pop("target_document_id", None)
                    record["arguments"].pop("source_version_id", None)
                    if record["result"] is not None:
                        record["result"].pop("source_version_id", None)
                if record["name"] == "switch_component_configuration":
                    record["arguments"] = {}
                    if record["result"] is not None:
                        for key in ("file_id", "version_id", "row_id"):
                            record["result"].pop(key, None)
                if record["name"] == "update_component_link":
                    record["arguments"] = {"apply": record["arguments"].get("expected_update_id") is not None}
                    if record["result"] is not None:
                        record["result"].pop("update_id", None)
                if record["name"] == "search_materials" and record["result"] is not None:
                    for row in record["result"]["entries"]:
                        row.pop("library_id", None)
                        row.pop("material_id", None)
                if record["name"] == "set_body_material":
                    record["arguments"] = {"apply": record["arguments"].get("expected_change_id") is not None}
                    if record["result"] is not None:
                        for key in ("library_id", "material_id", "change_id"):
                            record["result"].pop(key, None)
                if record["name"] in ("search_designs", "list_folder"):
                    record["arguments"].pop("target_document_id", None)
                if record["name"] == "list_design_configurations":
                    record["arguments"].pop("file_id", None)
                    if record["result"] is not None:
                        record["result"].pop("file_id")
                        record["result"].pop("version_id")
                        for row in record["result"]["configurations"]:
                            row.pop("row_id")
                if record["name"] == "open_saved_design":
                    record["arguments"].pop("file_id", None)
                    if record["result"] is not None:
                        record["result"].pop("file_id", None)
                        record["result"].pop("document_id", None)
                if record["name"] == "set_component_suppression":
                    record["arguments"].pop("ref", None)
                    if record["result"] is not None:
                        record["result"].pop("ref", None)
                if record["name"] in ("check_motion", "set_joint_limits"):
                    record["arguments"].pop("ref", None)
                if record["name"] == "list_joints" and record["result"] is not None:
                    for joint in record["result"]["joints"]:
                        joint.pop("ref", None)
                if record["name"] in ("list_parameters", "list_joints", "list_timeline", "list_sketches",
                                      "list_component_links", "set_parameter"):
                    record["arguments"].pop("target_document_id", None)
                if record["name"] in ("list_sketches", "list_timeline") and record["result"] is not None:
                    for row in record["result"]["entries"]:
                        row.pop("ref", None)
                if record["name"] == "inspect_feature":
                    record["arguments"].pop("feature_ref", None)
                    if record["result"] is not None:
                        record["result"].pop("document_id", None)
                        for entity in feature_entities(record["result"]):
                            entity.pop("ref", None)
                if record["name"] == "list_sketch_entities":
                    record["arguments"].pop("sketch_ref", None)
                    if record["result"] is not None:
                        record["result"].pop("document_id", None)
                if record["name"] == "save_design":
                    record["arguments"].pop("target_document_id", None)
                    if record["result"] is not None:
                        record["result"].pop("document_id", None)
                if record["name"] in ("get_design_summary", "check_duplicate_placements"):
                    record["arguments"] = {}
                    if record["result"] is not None:
                        summary = record["result"]
                        for group in summary["groups"]:
                            for placement in group["placements"]:
                                placement.pop("ref")
                        for body in summary.get("bodies", ()):
                            body.pop("ref")
                        for occurrence in summary.get("suppressed_occurrences", ()):
                            occurrence.pop("ref")
                turns[record.pop("run_id")]["tool_calls"].append(record)
            return list(turns.values())

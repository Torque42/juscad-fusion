"""Durable records for the single backend process that owns a run database."""

import asyncio
import json
from contextlib import asynccontextmanager, contextmanager
from uuid import uuid4

import asyncpg

from .assembly_checks import pilot_check_result
from .inspection import pilot_inspection
from .tool_results import model_json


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
UPDATE runs SET conversation_id=run_id WHERE conversation_id IS NULL;
ALTER TABLE runs ALTER COLUMN conversation_id SET NOT NULL;
CREATE INDEX IF NOT EXISTS conversation_turns ON runs(conversation_id, created_at, run_id);
CREATE UNIQUE INDEX IF NOT EXISTS active_run_per_conversation ON runs(conversation_id)
    WHERE status IN ('running','waiting_for_fusion');
CREATE UNIQUE INDEX IF NOT EXISTS active_run_per_adapter ON runs(adapter_session_id)
    WHERE status IN ('running','waiting_for_fusion');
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
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS warning jsonb;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS decision text;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS assistant_text text;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS document_name text;
ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS events jsonb NOT NULL DEFAULT '[]';
CREATE INDEX IF NOT EXISTS calls_by_run ON tool_calls(run_id, created_at);
"""


async def codecs(conn):
    await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=model_json, decoder=json.loads)


class RunStore:
    def __init__(self, pool):
        self.pool = pool
        self.listeners: dict[str, set[asyncio.Event]] = {}

    @contextmanager
    def watch(self, run):
        changed = asyncio.Event()
        group = self.listeners.setdefault(run, set())
        group.add(changed)
        try:
            yield changed
        finally:
            group.remove(changed)
            if not group:
                del self.listeners[run]

    def notify(self, run):
        for changed in self.listeners.get(run, ()):
            changed.set()

    async def reservations(self):
        rows = await self.pool.fetch("""
            SELECT adapter_session_id, run_id FROM runs WHERE status IN ('running','waiting_for_fusion')
        """)
        return {row["adapter_session_id"]: row["run_id"] for row in rows}

    @classmethod
    @asynccontextmanager
    async def open(cls, url):
        async with asyncpg.create_pool(url, min_size=2, max_size=8, init=codecs) as pool:
            async with pool.acquire() as owner:
                if not await owner.fetchval("SELECT pg_try_advisory_lock(672896419)"):
                    raise RuntimeError("Another JusCAD backend owns this database")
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
                    await owner.execute("""
                        UPDATE tool_calls SET status='unknown', updated_at=now()
                        WHERE status IN ('dispatched','received')
                    """)
                    await owner.execute("""
                        UPDATE runs r SET status='interrupted', error=COALESCE((
                            SELECT CASE WHEN name='check_motion' THEN 'Backend restarted during a motion sweep'
                                        WHEN name='replace_component' THEN 'Backend restarted during a component replacement'
                                        WHEN name='set_component_suppression' THEN 'Backend restarted during a component suppression edit'
                                        WHEN name='set_joint_limits' THEN 'Backend restarted during a joint-limit edit'
                                        WHEN name='save_design' THEN 'Backend restarted during a design save'
                                        ELSE 'Backend restarted during an edit to ' || (arguments->>'name') END ||
                                   COALESCE(' in ' || document_name, '') || '. Inspect the design before retrying.'
                            FROM tool_calls WHERE run_id=r.run_id AND name IN ('set_parameter','check_motion','set_joint_limits','replace_component','save_design','set_component_suppression') AND status='unknown'
                            LIMIT 1), 'backend_restarted'), updated_at=now()
                        WHERE status IN ('running','waiting_for_fusion')
                    """)
                yield cls(pool)

    async def reserve(self, adapter_id, document_id, prompt, conversation_id=None):
        run = uuid4().hex
        return await self.pool.fetchval("""
            INSERT INTO runs(run_id, adapter_session_id, starting_document_id, prompt, conversation_id, status)
            VALUES ($1,$2,$3,$4,$5,'running') ON CONFLICT DO NOTHING RETURNING run_id
        """, run, adapter_id, document_id, prompt, conversation_id or run)

    async def cancel(self, run):
        async with self.pool.acquire() as conn, conn.transaction():
            status = await conn.fetchval("SELECT status FROM runs WHERE run_id=$1 FOR UPDATE", run)
            if status not in {"running", "waiting_for_fusion"}:
                return status
            dispatched = await conn.fetchval("""
                SELECT EXISTS (SELECT FROM tool_calls WHERE run_id=$1
                               AND status IN ('dispatched','received','unknown'))
            """, run)
            await conn.execute("""
                UPDATE runs SET cancel_requested=true, updated_at=now(),
                                status=CASE WHEN $2 THEN status ELSE 'canceled' END
                WHERE run_id=$1
            """, run, dispatched)
            await conn.execute("""
                UPDATE tool_calls SET status='failed', error='canceled_before_dispatch', updated_at=now()
                WHERE run_id=$1 AND status='pending'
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

    async def dispatch(self, run, call):
        # The same row lock orders Cancel against permission to send the CAD command.
        async with self.pool.acquire() as conn, conn.transaction():
            allowed = await conn.fetchval("""
                SELECT NOT cancel_requested AND status IN ('running','waiting_for_fusion')
                FROM runs WHERE run_id=$1 FOR UPDATE
            """, run)
            if allowed:
                await conn.execute("UPDATE tool_calls SET status='dispatched', updated_at=now() WHERE tool_call_id=$1", call)
        self.notify(run)
        return allowed

    async def finish_cancellation(self, run):
        finished = await self.pool.fetchval("""
            UPDATE runs SET status='canceled', updated_at=now() WHERE run_id=$1
            AND cancel_requested AND status IN ('running','waiting_for_fusion') RETURNING true
        """, run)
        if finished:
            self.notify(run)
        return finished

    async def run_state(self, run, status, *, answer=None, error=None):
        await self.pool.execute("""
            UPDATE runs SET status=CASE WHEN cancel_requested AND $2 IN ('failed','completed')
                                    THEN 'canceled' ELSE $2 END,
                            answer=CASE WHEN NOT cancel_requested THEN $3 END,
                            error=CASE WHEN NOT cancel_requested THEN $4 END, updated_at=now()
            WHERE run_id=$1 AND status IN ('running','waiting_for_fusion')
        """, run, status, answer, error)
        self.notify(run)

    async def add_call(self, run, name, args, assistant_text=None, document_name=None):
        call = await self.pool.fetchval("""
            INSERT INTO tool_calls(tool_call_id, run_id, name, arguments, status, assistant_text, document_name)
            SELECT $1,run_id,$3,$4,'pending',$5,$6 FROM runs WHERE run_id=$2 AND NOT cancel_requested
                AND status IN ('running','waiting_for_fusion') FOR UPDATE RETURNING tool_call_id
        """, uuid4().hex, run, name, args, assistant_text, document_name)
        self.notify(run)
        return call

    async def reject_call(self, run, name, raw, reason, assistant_text):
        recorded = await self.pool.fetchval("""
            INSERT INTO tool_calls(tool_call_id,run_id,name,arguments,status,error,assistant_text)
            SELECT $1,run_id,$3,$4,'failed',$5,$6 FROM runs WHERE run_id=$2 AND NOT cancel_requested
                AND status='running' FOR UPDATE RETURNING true
        """, uuid4().hex, run, name, {"submitted_arguments": raw}, "Rejected before execution: " + reason, assistant_text)
        self.notify(run)
        return bool(recorded)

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
        self.notify(run)

    async def call_state(self, call, status, *, result=None, error=None):
        run = await self.pool.fetchval("""
            UPDATE tool_calls SET status=$2, result=$3, error=$4, updated_at=now()
            WHERE tool_call_id=$1 RETURNING run_id
        """, call, status, result, error)
        self.notify(run)

    async def conversations(self):
        return await self.pool.fetch("""
            SELECT latest.conversation_id, left(first_turn.prompt, 80) AS title,
                   latest.run_id AS last_run_id, latest.updated_at
            FROM (SELECT DISTINCT ON (conversation_id) conversation_id, run_id, updated_at
                  FROM runs ORDER BY conversation_id, created_at DESC, run_id DESC) latest
            JOIN runs first_turn ON first_turn.run_id=latest.conversation_id
            ORDER BY latest.updated_at DESC, latest.run_id DESC LIMIT 100
        """)

    async def has_conversation(self, conversation):
        return await self.pool.fetchval("""
            SELECT EXISTS (SELECT FROM runs WHERE run_id=$1 AND conversation_id=$1)
        """, conversation)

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
            SELECT turn,prompt,answer,status,error,starting_document_id,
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
        record = model_json(dict(rows[0]))
        if offset >= len(record):
            return {"error": "Offset is beyond the end of this turn."}
        end = offset + 8000
        return {"turn": turn, "offset": offset, "text": record[offset:end],
                "next_offset": end if end < len(record) else None}

    async def history(self, run):
        rows = await self._history_rows(run)
        recent = []
        remaining = 64000
        for row in rows:
            details = {"turn": row["turn"], "status": row["status"], "error": row["error"],
                       "starting_document_id": row["starting_document_id"], "calls": row["calls"]}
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
                    summaries.append(summary)
                details["calls"] = summaries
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
            recent.append(messages)
        messages = []
        if rows:
            messages.append({"role": "assistant", "content":
                f"Chat archive contains turns 1 through {rows[0]['turn']}. "
                "Use read_chat_turn for earlier or compacted details."})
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
                    CASE WHEN cancel_requested AND status IN ('running','waiting_for_fusion')
                         THEN 'canceling' ELSE status END AS status,
                    answer, error, created_at, updated_at
                FROM runs WHERE {column}=$1 ORDER BY created_at, run_id
            """, key)
            turns = {row["run_id"]: {**row, "tool_calls": []} for row in rows}
            calls = await conn.fetch("""
                SELECT run_id,tool_call_id,name,arguments,status,result,error,warning,decision,created_at,updated_at
                FROM tool_calls WHERE run_id=ANY($1::text[]) ORDER BY created_at,tool_call_id
            """, list(turns))
            for call in calls:
                record = dict(call)
                if "submitted_arguments" in record["arguments"]:
                    record["arguments"] = {}
                if record["name"] == "read_chat_turn" and record["result"] is not None:
                    record["result"] = {k: v for k, v in record["result"].items() if k != "text"}
                if record["name"] == "list_open_documents" and record["result"] is not None:
                    # The Pilot can distinguish the active row without receiving internal IDs.
                    inventory = record["result"]
                    record["result"] = {"documents": [
                        {"name": doc["name"], "active": doc["document_id"] == inventory["active_document_id"]}
                        for doc in inventory["documents"]
                    ]}
                if record["name"] in ("inspect_entity", "measure_distance", "get_physical_properties", "check_interference", "select_entities"):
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
                if record["name"] == "replace_component":
                    record["arguments"] = {}
                if record["name"] in ("search_designs", "list_folder"):
                    record["arguments"].pop("target_document_id", None)
                if record["name"] == "set_component_suppression":
                    record["arguments"].pop("ref", None)
                    if record["result"] is not None:
                        record["result"].pop("ref", None)
                if record["name"] in ("check_motion", "set_joint_limits"):
                    record["arguments"].pop("ref", None)
                if record["name"] == "list_joints" and record["result"] is not None:
                    for joint in record["result"]["joints"]:
                        joint.pop("ref", None)
                if record["name"] in ("list_parameters", "list_joints", "list_timeline", "set_parameter"):
                    record["arguments"].pop("target_document_id", None)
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

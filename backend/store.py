"""Durable records for the single backend process that owns a run database."""

import asyncio
import json
from contextlib import asynccontextmanager, contextmanager
from uuid import uuid4

import asyncpg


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
CREATE INDEX IF NOT EXISTS calls_by_run ON tool_calls(run_id, created_at);
"""


async def codecs(conn):
    await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads)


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
                        UPDATE runs SET status='interrupted', error='backend_restarted', updated_at=now()
                        WHERE status IN ('running','waiting_for_fusion')
                    """)
                yield cls(pool)

    async def reserve(self, adapter_id, document_id, prompt):
        return await self.pool.fetchval("""
            INSERT INTO runs(run_id, adapter_session_id, starting_document_id, prompt, status)
            VALUES ($1,$2,$3,$4,'running') ON CONFLICT DO NOTHING RETURNING run_id
        """, uuid4().hex, adapter_id, document_id, prompt)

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
        self.notify(run)
        return "canceling" if dispatched else "canceled"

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

    async def add_call(self, run, name, args):
        call = await self.pool.fetchval("""
            INSERT INTO tool_calls(tool_call_id, run_id, name, arguments, status)
            SELECT $1,run_id,$3,$4,'pending' FROM runs WHERE run_id=$2 AND NOT cancel_requested
                AND status IN ('running','waiting_for_fusion') FOR UPDATE RETURNING tool_call_id
        """, uuid4().hex, run, name, args)
        self.notify(run)
        return call

    async def call_state(self, call, status, *, result=None, error=None):
        run = await self.pool.fetchval("""
            UPDATE tool_calls SET status=$2, result=$3, error=$4, updated_at=now()
            WHERE tool_call_id=$1 RETURNING run_id
        """, call, status, result, error)
        self.notify(run)

    async def get(self, run):
        async with self.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            row = await conn.fetchrow("""
                SELECT run_id, adapter_session_id, prompt,
                    CASE WHEN cancel_requested AND status IN ('running','waiting_for_fusion')
                         THEN 'canceling' ELSE status END AS status,
                    answer, error, created_at, updated_at
                FROM runs WHERE run_id=$1
            """, run)
            if row is None:
                return None
            calls = await conn.fetch("""
                SELECT tool_call_id,name,arguments,status,result,error,created_at,updated_at
                FROM tool_calls WHERE run_id=$1 ORDER BY created_at,tool_call_id
            """, run)
            return {**row, "tool_calls": [dict(call) for call in calls]}

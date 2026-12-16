"""Inspect durable run evidence directly, even when the HTTP server is offline."""
import argparse
import asyncio
import base64
import json
import os

import asyncpg


def display_body(data):
    if data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return {"encoding": "base64", "data": base64.b64encode(data).decode("ascii")}


async def inspect(args):
    url = os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit("Set DATABASE_URL or load backend/.env.")
    conn = await asyncpg.connect(url, timeout=5)
    try:
        await conn.set_type_codec("jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads)
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            run_id = args.run_id
            if request_id := getattr(args, "request_id", None):
                if not await conn.fetchval("""
                    SELECT EXISTS(SELECT FROM pg_attribute WHERE attrelid='runs'::regclass
                        AND attname='diagnostics' AND NOT attisdropped)"""):
                    raise SystemExit("This database predates Pilot request IDs. Look up the run by its run ID.")
                matches = await conn.fetch("""
                    SELECT run_id FROM runs WHERE diagnostics->>'pilot_request_id'=$1
                    ORDER BY created_at DESC LIMIT 2""", request_id)
                if not matches:
                    raise SystemExit("No stored run has that request ID. Check the backend HTTP events for a rejection.")
                if len(matches) > 1:
                    raise SystemExit("Several runs share that request ID. Look up the run ID from the backend HTTP events.")
                run_id = matches[0]["run_id"]
            if not run_id:
                return [dict(r) for r in await conn.fetch("""
                    SELECT run_id, conversation_id, status, created_at
                    FROM runs ORDER BY created_at DESC LIMIT 20""")]
            row = await conn.fetchrow("SELECT * FROM runs WHERE run_id=$1", run_id)
            if row is None:
                raise SystemExit("Run ID does not exist in the configured database.")
            run = dict(row)
            if not args.full:
                for key in ("prompt", "answer", "error", "starting_document_id", "steering"):
                    run.pop(key, None)
            calls = []
            for row in await conn.fetch("""
                    SELECT * FROM tool_calls WHERE run_id=$1 ORDER BY created_at, tool_call_id""", run_id):
                call = dict(row)
                if not args.full:
                    result = call.get("result")
                    call = {k: call.get(k) for k in ("tool_call_id", "model_call_id", "name", "status", "created_at",
                                                       "dispatched_at", "received_at", "updated_at")}
                    if isinstance(result, dict):
                        call["result_fields"] = sorted(result)
                        if call["name"] == "check_motion":
                            samples = result.get("samples") or []
                            call["samples"] = len(samples)
                            call["samples_with_movement_fields"] = sum(
                                isinstance(s, dict) and "moved_placements" in s and "no_movement" in s for s in samples)
                calls.append(call)
            run["tool_calls"] = calls
            if await conn.fetchval("SELECT to_regclass('model_steps') IS NOT NULL"):
                run["model_steps"] = [dict(r) for r in await conn.fetch("""
                    SELECT * FROM model_steps WHERE run_id=$1 ORDER BY step""", run_id)]
            if await conn.fetchval("SELECT to_regclass('provider_attempts') IS NOT NULL"):
                body_columns = ", request_body, response_body" if args.full else ""
                rows = await conn.fetch(f"""
                    SELECT attempt_id, step, destination, started_at, finished_at, http_status, provider_request_id,
                        transport_error, octet_length(request_body) AS request_bytes,
                        octet_length(response_body) AS response_bytes {body_columns}
                    FROM provider_attempts WHERE run_id=$1 ORDER BY step, attempt_id""", run_id)
                run["provider_attempts"] = []
                for row in rows:
                    attempt = dict(row)
                    if args.full:
                        for key in ("request_body", "response_body"):
                            attempt[key] = display_body(attempt[key])
                    run["provider_attempts"].append(attempt)
            if await conn.fetchval("SELECT to_regclass('adapter_messages') IS NOT NULL"):
                payload_column = ", m.payload" if args.full else ""
                rows = await conn.fetch(f"""
                    SELECT m.message_id, m.tool_call_id, m.recorded_at, m.direction, m.kind {payload_column}
                    FROM adapter_messages m JOIN tool_calls c USING (tool_call_id)
                    WHERE c.run_id=$1 ORDER BY m.message_id""", run_id)
                run["adapter_messages"] = []
                for row in rows:
                    frame = dict(row)
                    if args.full:
                        frame["payload"] = json.loads(frame["payload"])
                    run["adapter_messages"].append(frame)
            return run
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    key = parser.add_mutually_exclusive_group()
    key.add_argument("run_id", nargs="?", help="Omit to list recent run IDs.")
    key.add_argument("--request-id", help="Find an accepted run from its Pilot submission request ID.")
    parser.add_argument("--full", action="store_true", help="Include private model request/response bodies and CAD tool messages.")
    try:
        print(json.dumps(asyncio.run(inspect(parser.parse_args())), indent=2, default=str))
    except (asyncpg.PostgresError, OSError, TimeoutError) as exc:
        raise SystemExit(f"Database trace lookup failed ({type(exc).__name__}). Check DATABASE_URL and PostgreSQL.") from None

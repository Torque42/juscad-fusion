import asyncio
import json
import os
import socket
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

import asyncpg
import uvicorn

from backend.store import RunStore
from backend.tests.provider_fixture import app as fixture
from backend.tests.test_connections import BackendServerCase


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "TEST_DATABASE_URL required for PostgreSQL integration")
class RunTests(BackendServerCase):
    async def asyncSetUp(self):
        admin_url = os.environ["TEST_DATABASE_URL"]
        admin = await asyncpg.connect(admin_url)
        self.addAsyncCleanup(admin.close)
        db = "juscad_test_" + uuid4().hex
        await admin.execute("CREATE DATABASE " + db)
        self.addAsyncCleanup(admin.execute, "DROP DATABASE " + db)
        self.url = urlsplit(admin_url)._replace(path="/" + db).geturl()

        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        provider = uvicorn.Server(uvicorn.Config(fixture, log_level="warning"))
        serving = asyncio.create_task(provider.serve(sockets=[listener]))

        async def stop_provider():
            provider.should_exit = True
            await asyncio.wait_for(serving, 5)
        self.addAsyncCleanup(stop_provider)
        await self.wait_for(lambda: provider.started)
        base = "http://127.0.0.1:%d/v1" % listener.getsockname()[1]
        env = patch.dict(os.environ, DATABASE_URL=self.url, OPENAI_BASE_URL=base,
                         OPENAI_API_KEY="local-test-fixture")
        env.start()
        self.addCleanup(env.stop)
        await super().asyncSetUp()

    async def submit(self, adapter, prompt="What design is active?", conversation=None):
        def send():
            body = json.dumps({"adapter_session_id": adapter, "prompt": prompt, "conversation_id": conversation}).encode()
            req = Request("http://" + self.address + "/runs", data=body,
                          headers={"Content-Type": "application/json"})
            try:
                with urlopen(req, timeout=3) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                return exc.code, json.load(exc)
        return await asyncio.to_thread(send)

    async def connect_design(self):
        ws, identity = await self.register()
        adapter = identity["adapter_session_id"]
        await self.snapshot(ws, "a")
        await self.wait_for(lambda: self.app.state.adapter_sessions[adapter].snapshot)
        return ws, identity, adapter

    async def state(self, run, status):
        async with asyncio.timeout(6):
            while True:
                record = await self.get("/runs/" + run)
                if record["status"] == status:
                    return record
                if record["status"] in {"failed", "completed", "interrupted"}:
                    self.fail(record)
                await asyncio.sleep(0.02)

    async def test_reservation_disconnect_and_result_replay(self):
        ws, identity, adapter = await self.connect_design()
        replies = await asyncio.gather(self.submit(adapter), self.submit(adapter))
        self.assertEqual(sorted(code for code, _ in replies), [202, 409])
        run = next(body["run_id"] for code, body in replies if code == 202)
        async with asyncio.timeout(5):
            cmd = json.loads(await ws.recv())
        self.assertEqual(cmd["type"], "execute_tool")
        self.assertEqual(cmd["arguments"], {})
        ids = {"run_id": run, "tool_call_id": cmd["tool_call_id"]}
        self.assertEqual((await self.get())[0]["active_run_id"], run)
        await self.send(ws, "tool_received", **ids)
        await ws.close()
        await self.state(run, "waiting_for_fusion")
        self.assertEqual((await self.submit(adapter))[0], 409)
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "b")
        async with asyncio.timeout(5):
            query = json.loads(await ws.recv())
        self.assertEqual(query, {"v": 1, "type": "get_tool_status", **ids})
        await self.send(ws, "tool_result", result={"name": "Gear"}, **ids)
        record = await self.state(run, "completed")
        self.assertNotIn("active_run_id", (await self.get())[0])
        def replay():
            with urlopen("http://" + self.address + "/runs/" + run + "/events", timeout=3) as response:
                self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                return json.loads(response.read().decode().removeprefix("data: "))
        self.assertEqual(await asyncio.to_thread(replay), record)
        self.assertEqual(record["answer"], "The active design is Gear.")
        self.assertNotIn("starting_document_id", record)
        self.assertEqual(len(record["tool_calls"]), 1)
        self.assertEqual(record["tool_calls"][0]["result"], {"name": "Gear"})
        self.assertEqual(await self.app.state.store.pool.fetchval(
            "SELECT starting_document_id FROM runs WHERE run_id=$1", run), "a")

    async def test_conversation_memory_and_isolation(self):
        ws, _, adapter = await self.connect_design()
        _, first = await self.submit(adapter)
        chat = first["conversation_id"]
        async with asyncio.timeout(5):
            cmd = json.loads(await ws.recv())
        await self.send(ws, "tool_result", run_id=first["run_id"], tool_call_id=cmd["tool_call_id"],
                        result={"name": "Housing"})
        await self.state(first["run_id"], "completed")
        _, second = await self.submit(adapter, "repeat previous response", chat)
        memory = await self.state(second["run_id"], "completed")
        self.assertEqual(memory["answer"], "The active design is Housing.")
        self.assertEqual(memory["tool_calls"], [])
        self.assertEqual(second["conversation_id"], chat)
        _, separate = await self.submit(adapter, "repeat previous response")
        isolated = await self.state(separate["run_id"], "completed")
        self.assertEqual(isolated["answer"], "No previous answer.")
        turns = await self.get("/conversations/" + chat)
        self.assertEqual([r["run_id"] for r in turns], [first["run_id"], second["run_id"]])
        self.assertEqual(turns[0]["tool_calls"][0]["result"], {"name": "Housing"})
        self.assertEqual([c["last_run_id"] for c in await self.get("/conversations")],
                         [separate["run_id"], second["run_id"]])
        self.assertEqual((await self.submit(adapter, "bad target", "absent"))[0], 404)

    async def test_conversation_reservations_across_adapters(self):
        store = self.app.state.store
        first = await store.reserve("one", None, "first")
        self.assertIsNone(await store.reserve("two", None, "overlap", first))
        await store.run_state(first, "completed", answer="first answer")
        next_run = await store.reserve("two", None, "next", first)
        self.assertEqual((await store.get(next_run))["conversation_id"], first)

    async def test_validation_then_empty_design(self):
        ws, _, adapter = await self.connect_design()
        code, body = await self.submit(adapter, "request unknown tool")
        self.assertEqual(code, 202)
        failed = await self.state(body["run_id"], "failed")
        self.assertEqual(failed["error"], "invalid_model_tool_call")
        self.assertEqual(failed["tool_calls"], [])
        code, body = await self.submit(adapter)
        self.assertEqual(code, 202)
        async with asyncio.timeout(5):
            cmd = json.loads(await ws.recv())
        await self.send(ws, "tool_result", run_id=body["run_id"], tool_call_id=cmd["tool_call_id"],
                        result={"name": None})
        self.assertEqual((await self.state(body["run_id"], "completed"))["answer"], "No design is active.")

    async def test_provider_and_adapter_errors_release_reservation(self):
        ws, _, adapter = await self.connect_design()
        _, body = await self.submit(adapter, "provider failure")
        failed = await self.state(body["run_id"], "failed")
        self.assertEqual(failed["error"], "model_provider_error")
        code, body = await self.submit(adapter)
        self.assertEqual(code, 202)
        run = body["run_id"]
        async with asyncio.timeout(5):
            cmd = json.loads(await ws.recv())
        await self.send(ws, "tool_result", run_id="unrelated", tool_call_id=cmd["tool_call_id"],
                        result={"name": "Incorrect"})
        await self.send(ws, "error", run_id=run, tool_call_id=cmd["tool_call_id"], code="unknown_tool")
        failed = await self.state(run, "failed")
        self.assertEqual(failed["error"], "unknown_tool")
        self.assertEqual(failed["tool_calls"][0]["status"], "failed")

    async def cancel(self, run):
        def post():
            request = Request("http://" + self.address + "/runs/" + run + "/cancel", method="POST")
            with urlopen(request, timeout=3) as reply:
                return json.load(reply)["status"]
        return await asyncio.to_thread(post)

    async def test_cancel_after_receipt_survives_disconnect(self):
        ws, identity, adapter = await self.connect_design()
        _, reply = await self.submit(adapter)
        run = reply["run_id"]
        async with asyncio.timeout(5):
            cmd = json.loads(await ws.recv())
        ids = {"run_id": run, "tool_call_id": cmd["tool_call_id"]}
        await self.send(ws, "tool_received", **ids)
        await ws.close()
        await self.state(run, "waiting_for_fusion")
        self.assertEqual(await asyncio.gather(self.cancel(run), self.cancel(run)), ["canceling"] * 2)
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "b")
        async with asyncio.timeout(5):
            self.assertEqual(json.loads(await ws.recv()), {"v": 1, "type": "get_tool_status", **ids})
        self.assertEqual(await self.submit(adapter), (409, {"detail": "Adapter busy"}))
        await self.send(ws, "tool_result", result={"name": "Settled design"}, **ids)
        state = await self.state(run, "canceled")
        self.assertEqual(state["tool_calls"][0]["result"], {"name": "Settled design"})
        self.assertIsNone(state["answer"])
        self.assertEqual(await self.cancel(run), "canceled")
        self.assertNotIn("active_run_id", (await self.get())[0])

    async def test_cancel_before_dispatch_fences_late_agent(self):
        store = self.app.state.store
        run = await store.reserve("test-adapter", None, "test cancellation")
        call = await store.add_call(run, "get_active_document_name", {})
        self.assertEqual(await self.cancel(run), "canceled")
        self.assertFalse(await store.dispatch(run, call))
        self.assertIsNone(await store.add_call(run, "get_active_document_name", {}))
        await store.run_state(run, "completed", answer="late")
        record = await store.get(run)
        self.assertEqual(record["status"], "canceled")
        self.assertIsNone(record["answer"])
        self.assertEqual(record["tool_calls"][0]["error"], "canceled_before_dispatch")

    async def test_legacy_runs_become_independent_chats(self):
        store = self.app.state.store
        run = await store.reserve("adapter", None, "Old question")
        await store.run_state(run, "completed", answer="Old answer")
        await self.stop_server()
        conn = await asyncpg.connect(self.url)
        try:
            # Recreate the schema that shipped before chat support.
            await conn.execute("ALTER TABLE runs DROP COLUMN conversation_id")
        finally:
            await conn.close()
        async with RunStore.open(self.url) as upgraded:
            self.assertEqual((await upgraded.get(run))["conversation_id"], run)
            followup = await upgraded.reserve("adapter", None, "Follow-up", run)
            self.assertEqual(await upgraded.history(followup), [
                {"role": "user", "content": "Old question"},
                {"role": "assistant", "content": "Old answer"},
            ])

    async def test_restart_preserves_confirmed_results(self):
        store = self.app.state.store
        run = await store.reserve("former-session", None, "test interruption")
        done = await store.add_call(run, "get_active_document_name", {})
        await store.call_state(done, "completed", result={"name": "Fixture"})
        pending = await store.add_call(run, "get_active_document_name", {})
        await store.call_state(pending, "received")
        await self.stop_server()
        async with RunStore.open(self.url) as restarted:
            state = await restarted.get(run)
            self.assertEqual(state["status"], "interrupted")
            self.assertEqual(state["tool_calls"][0]["result"], {"name": "Fixture"})
            self.assertEqual(state["tool_calls"][1]["status"], "unknown")

import asyncio
import base64
import hashlib
import json
import os
import socket
import unittest
from argparse import Namespace
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

import asyncpg
import httpx2
import uvicorn
from openai import DefaultAsyncHttpxClient
from PIL import Image

from backend.langfuse_trace import MAX_BATCH_BYTES, MAX_FIELD_BYTES, langfuse_exporter, trace_batches, valid_base
from backend.store import RunStore
from backend.tests.provider_fixture import app as fixture, stream_gates
from backend.tests.test_connections import BackendServerCase
from tools.run_trace import inspect as inspect_trace


def fixture_response(stream):
    completed = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith("data: ")]
    return next(event["response"] for event in completed if event["type"] == "response.completed")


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
                         OPENAI_API_KEY="local-test-fixture", OPENAI_MODEL="gpt-6.2-sol",
                         OPENAI_SELECTABLE_MODELS="", LANGFUSE_PUBLIC_KEY="", LANGFUSE_SECRET_KEY="")
        env.start()
        self.addCleanup(env.stop)
        await super().asyncSetUp()

    async def submit(self, adapter, prompt="What design is active?", conversation=None, *,
                     allow_activation=False, model=None, reasoning_effort=None, mode=None):
        def send():
            payload = {"adapter_session_id": adapter, "prompt": prompt, "conversation_id": conversation}
            if model is not None:
                payload["model"] = model
            if reasoning_effort is not None:
                payload["reasoning_effort"] = reasoning_effort
            if mode is not None:
                payload["mode"] = mode
            body = json.dumps(payload).encode()
            headers = {"Content-Type": "application/json"}
            if allow_activation:
                headers["X-JusCAD-Activation"] = "1"
            req = Request("http://" + self.address + "/runs", data=body, headers=headers)
            try:
                with urlopen(req, timeout=3) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                return exc.code, json.load(exc)
        return await asyncio.to_thread(send)

    async def connect_design(self, **metadata):
        ws, identity = await self.register(**metadata)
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

    async def test_steering_prevents_a_proposed_save_from_dispatching(self):
        ws, _, adapter = await self.connect_design()
        store = self.app.state.store
        ready, release = asyncio.Event(), asyncio.Event()
        dispatch = store.dispatch

        async def pause_dispatch(*args):
            ready.set()
            await release.wait()
            return await dispatch(*args)

        async with httpx2.AsyncClient(base_url="http://" + self.address, timeout=5) as client:
            with patch.object(store, "dispatch", pause_dispatch):
                _, receipt = await self.submit(adapter, "save this design")
                run = receipt["run_id"]
                path = f"/runs/{run}/steering/" + "a" * 32
                try:
                    await asyncio.wait_for(ready.wait(), 4)
                    instruction = {"prompt": "steering fixture: skip the save"}
                    self.assertEqual((await client.put(path, json=instruction)).status_code, 202)
                    pending = await self.get(f"/runs/{run}")
                    self.assertIsNone(pending["steering"][0]["model_step"])
                finally:
                    release.set()
                completed = await self.state(run, "completed")
                self.assertEqual(completed["answer"], "Followed: skip the save")
                self.assertEqual(completed["steering"][0]["model_step"], 1)
                self.assertEqual(completed["tool_calls"][0]["error"], "superseded_by_steering")
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(ws.recv(), 0.05)
                self.assertEqual((await client.put(path, json=instruction)).status_code, 202)
                self.assertEqual((await client.put(path, json={"prompt": "duplicate ID"})).status_code, 409)
                late = await client.put(f"/runs/{run}/steering/" + "b" * 32, json=instruction)
                self.assertEqual(late.status_code, 409)
                self.assertEqual(len((await self.get(f"/runs/{run}"))["steering"]), 1)
                fork = await client.post(f"/conversations/{run}/fork/{run}")
                self.assertEqual(fork.status_code, 201)
                branch_id = fork.json()["conversation_id"]
                branch = await self.get("/runs/" + branch_id)
                copied, = branch["steering"]
                self.assertEqual((copied["prompt"], copied["model_step"]), (instruction["prompt"], 1))
                self.assertNotEqual(copied["id"], completed["steering"][0]["id"])
                self.assertEqual((await client.put(path.replace(run, branch_id), json=instruction)).status_code, 409)

    async def test_multiple_steers_follow_the_inflight_result_in_submission_order(self):
        ws, _, adapter = await self.connect_design()
        _, receipt = await self.submit(adapter)
        run = receipt["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        async with httpx2.AsyncClient(base_url="http://" + self.address, timeout=5) as client:
            for message_id, prompt in (("b", "Keep the original design in view."), ("a", "steering fixture: report only")):
                ack = await client.put(f"/runs/{run}/steering/" + message_id * 32, json={"prompt": prompt})
                self.assertEqual(ack.status_code, 202)
            pending = await self.get(f"/runs/{run}")
            self.assertEqual([item["model_step"] for item in pending["steering"]], [None, None])
            queue = await client.post("/runs", json={"adapter_session_id": adapter, "conversation_id": run,
                "queue_after_run_id": run, "prompt": "untagged stream fixture"})
            self.assertEqual(queue.status_code, 202)
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={"name": "Original"})
        final = await self.state(run, "completed")
        self.assertEqual(final["answer"], "Followed: report only")
        self.assertEqual(final["tool_calls"][0]["status"], "completed")
        self.assertEqual([item["model_step"] for item in final["steering"]], [1, 1])
        async with asyncio.timeout(5):
            while len(turns := await self.get("/conversations/" + run)) < 2 or turns[-1]["status"] != "completed":
                await asyncio.sleep(0.02)
        self.assertNotIn("steering", turns[1])
        self.assertEqual(turns[1]["answer"], "Untagged answer.")

    async def test_steering_supersedes_a_rejection_before_it_uses_the_recovery_allowance(self):
        ws, _, adapter = await self.connect_design()
        store = self.app.state.store
        reject_call = store.reject_call
        ready, release = asyncio.Event(), asyncio.Event()
        attempted = 0

        async def pause_rejection(*args):
            nonlocal attempted
            attempted += 1
            if attempted == 3:
                ready.set()
                await release.wait()
            return await reject_call(*args)

        with patch.object(store, "reject_call", pause_rejection):
            _, receipt = await self.submit(adapter, "repeated invalid call")
            run = receipt["run_id"]
            try:
                await asyncio.wait_for(ready.wait(), 4)
                async with httpx2.AsyncClient(base_url="http://" + self.address, timeout=5) as client:
                    ack = await client.put(f"/runs/{run}/steering/" + "a" * 32,
                                           json={"prompt": "steering fixture: preserve tool recovery"})
                    self.assertEqual(ack.status_code, 202)
            finally:
                release.set()
            command = json.loads(await asyncio.wait_for(ws.recv(), 4))
            self.assertEqual(command["tool"], "get_active_document_name")
            await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={"name": "Housing"})
            final = await self.state(run, "completed")
            self.assertEqual([call["status"] for call in final["tool_calls"]], ["failed", "failed", "completed"])

    async def test_steering_suppresses_and_replaces_an_inflight_answer_preview(self):
        _, _, adapter = await self.connect_design()
        for prompt in ("stream final fixture", "stream truncated fixture"):
            with self.subTest(prompt=prompt):
                gate = stream_gates[prompt] = asyncio.Event()
                try:
                    _, receipt = await self.submit(adapter, prompt)
                    run = receipt["run_id"]
                    await self.wait_for(lambda: self.app.state.store.answer_previews.get(run) == "Actual")
                    async with httpx2.AsyncClient(base_url="http://" + self.address, timeout=5) as client:
                        ack = await client.put(f"/runs/{run}/steering/" + "a" * 32,
                                               json={"prompt": "steering fixture: use this instead"})
                        self.assertEqual(ack.status_code, 202)
                        async with client.stream("GET", f"/runs/{run}/events") as stream:
                            snapshot = json.loads((await anext(stream.aiter_lines())).removeprefix("data: "))
                            self.assertIsNone(snapshot["steering"][0]["model_step"])
                            self.assertNotIn("answer_preview", snapshot)
                    gate.set()
                    self.assertEqual((await self.state(run, "completed"))["answer"], "Followed: use this instead")
                finally:
                    gate.set()
                    stream_gates.pop(prompt, None)

    async def test_progress_reloads_and_stays_attached_to_its_run(self):
        ws, _, adapter = await self.connect_design()
        code, receipt = await self.submit(adapter, "progress fixture")
        self.assertEqual(code, 202)
        run = receipt["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(command["tool"], "get_active_document_name")
        initial = [{"step": "Read the active design", "status": "in_progress"},
                   {"step": "Verify the result", "status": "pending"}]
        async with httpx2.AsyncClient(base_url="http://" + self.address, timeout=5) as client:
            queued = await client.post("/runs", json={"adapter_session_id": adapter, "conversation_id": run,
                "queue_after_run_id": run, "prompt": "untagged stream fixture"})
            self.assertEqual(queued.status_code, 202)
            for _ in range(2):
                async with client.stream("GET", f"/runs/{run}/events") as stream:
                    snapshot = json.loads((await anext(stream.aiter_lines())).removeprefix("data: "))
                    self.assertEqual(snapshot["progress_plan"], initial)
                    self.assertEqual([call["name"] for call in snapshot["tool_calls"]], ["get_active_document_name"])
            await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={"name": "Housing"})
            completed = await self.state(run, "completed")
            self.assertEqual(completed["progress_plan"], [
                {"step": "Read the active design", "status": "completed"},
                {"step": "Confirm the reported name", "status": "completed"},
            ])
            async with asyncio.timeout(5):
                while len(turns := await self.get("/conversations/" + run)) < 2 or turns[-1]["status"] != "completed":
                    await asyncio.sleep(0.02)
            self.assertEqual(turns[0]["progress_plan"], completed["progress_plan"])
            self.assertNotIn("progress_plan", turns[1])
            fork = await client.post(f"/conversations/{run}/fork/{run}")
            self.assertEqual(fork.status_code, 201)
            historical, = await self.get("/conversations/" + fork.json()["conversation_id"])
            self.assertEqual(historical["progress_plan"], completed["progress_plan"])
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.05)

    async def test_invalid_update_preserves_the_latest_checklist_and_is_logged(self):
        _, _, adapter = await self.connect_design()
        store = self.app.state.store
        finish_model = store.model_finished

        async def leave_waiting(run, step, outcome):
            await finish_model(run, step, outcome)
            if step == 1:
                await store.run_state(run, "waiting_for_fusion")

        with patch.object(store, "model_finished", leave_waiting):
            for kind, raw in (("invalid", r"{\u0000}"), ("surrogate", r"{\ud800}")):
                with self.subTest(kind=kind):
                    _, receipt = await self.submit(adapter, f"progress {kind} update fixture")
                    run = receipt["run_id"]
                    finished = await self.state(run, "completed")
                    self.assertEqual([item["status"] for item in finished["progress_plan"]], ["in_progress", "pending"])
                    self.assertEqual(finished["tool_calls"], [])
                    _, _, _, calls, _ = await store.trace_snapshot(run)
                    self.assertEqual([(call["name"], call["status"]) for call in calls],
                                     [("update_plan", "completed"), ("update_plan", "failed")])
                    self.assertEqual(calls[-1]["arguments"]["submitted_arguments"], raw)

    async def test_checklist_attempts_preserve_work_budget_and_allow_final_update(self):
        ws, _, adapter = await self.connect_design()
        _, receipt = await self.submit(adapter, "progress budget fixture")
        run = receipt["run_id"]
        for _ in range(12):
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual(command["tool"], "get_active_document_name")
            await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={"name": "Housing"})
        finished = await self.state(run, "completed")
        self.assertEqual([item["status"] for item in finished["progress_plan"]], ["completed", "completed"])
        self.assertEqual(finished["answer"], "All reads verified.")

    async def test_answer_stream_filters_text_and_recovers_the_preview_on_reconnect(self):
        _, _, adapter = await self.connect_design()
        prompt = "stream final fixture"
        gate = stream_gates[prompt] = asyncio.Event()
        try:
            _, body = await self.submit(adapter, prompt)
            run = body["run_id"]
            url = f"http://{self.address}/runs/{run}/events"
            async with httpx2.AsyncClient(timeout=5) as client:
                async with client.stream("GET", url) as first:
                    async for line in first.aiter_lines():
                        if line.startswith("data: "):
                            payload = json.loads(line[6:])
                            if text := payload.get("answer_preview") or payload.get("append"):
                                self.assertEqual(text, "Actual")
                                break
                    else:
                        self.fail("No preview while the provider was still streaming")
                async with client.stream("GET", url) as reconnect:
                    lines = reconnect.aiter_lines()
                    snapshot = json.loads((await anext(lines)).removeprefix("data: "))
                    self.assertEqual(snapshot["answer_preview"], "Actual")
                    self.assertIsNone(snapshot["answer"])
                    gate.set()
                    async for line in lines:
                        if line.startswith("data: "):
                            payload = json.loads(line[6:])
                            if payload.get("status") == "completed":
                                self.assertEqual(payload["answer"], "Actual streamed answer.")
                                self.assertNotIn("answer_preview", payload)
                                break
                    else:
                        self.fail("No completed snapshot after reconnect")
            self.assertNotIn(run, self.app.state.store.answer_previews)
        finally:
            gate.set()
            stream_gates.pop(prompt, None)

    async def test_interrupted_answer_retains_partial_provider_events_but_no_pilot_answer(self):
        _, _, adapter = await self.connect_design()
        async with httpx2.AsyncClient(timeout=5) as client:
            for stop in (False, True):
                prompt = "stream cancel fixture" if stop else "stream truncated fixture"
                gate = stream_gates[prompt] = asyncio.Event()
                try:
                    _, body = await self.submit(adapter, prompt)
                    run = body["run_id"]
                    await self.wait_for(lambda: self.app.state.store.answer_previews.get(run) == "Actual")
                    if stop:
                        canceled = await client.post(f"http://{self.address}/runs/{run}/cancel")
                        self.assertEqual(canceled.json()["status"], "canceled")
                    else:
                        gate.set()
                    terminal = await self.state(run, "canceled" if stop else "failed")
                    self.assertIsNone(terminal["answer"])
                    self.assertNotIn("answer_preview", terminal)
                    await self.wait_for(lambda: run not in self.app.state.store.answer_previews)
                    trace = await inspect_trace(Namespace(run_id=run, full=True))
                    attempt, = trace["provider_attempts"]
                    self.assertIn('"delta": "Actual"', attempt["response_body"])
                    self.assertNotIn("event: response.completed", attempt["response_body"])
                    if stop:
                        self.assertNotIn("streamed answer.", attempt["response_body"])
                    else:
                        self.assertEqual(terminal["error"], "incomplete_model_response")
                finally:
                    gate.set()
                    stream_gates.pop(prompt, None)

    async def test_terminal_provider_event_completes_before_the_body_closes(self):
        _, _, adapter = await self.connect_design()
        prompt = "stream terminal fixture"
        gate = stream_gates[prompt] = asyncio.Event()
        try:
            _, body = await self.submit(adapter, prompt)
            finished = await self.state(body["run_id"], "completed")
            self.assertFalse(gate.is_set())
            self.assertEqual(finished["answer"], "Actual streamed answer.")
        finally:
            gate.set()
            stream_gates.pop(prompt, None)

    async def test_stop_during_provider_journal_retains_received_bytes(self):
        _, _, adapter = await self.connect_design()
        store = self.app.state.store
        write = store.finish_provider_attempt
        started, release = asyncio.Event(), asyncio.Event()

        async def blocked_write(*args):
            started.set()
            await release.wait()
            await write(*args)

        with patch.object(store, "finish_provider_attempt", side_effect=blocked_write):
            _, body = await self.submit(adapter, "untagged stream fixture")
            run = body["run_id"]
            try:
                async with asyncio.timeout(5):
                    await started.wait()
                async with httpx2.AsyncClient(timeout=5) as client:
                    reply = await client.post(f"http://{self.address}/runs/{run}/cancel")
                self.assertEqual(reply.json()["status"], "canceled")
            finally:
                release.set()
        async with asyncio.timeout(5):
            while True:
                trace = await inspect_trace(Namespace(run_id=run, full=True))
                attempt, = trace["provider_attempts"]
                if attempt["finished_at"] is not None:
                    break
                await asyncio.sleep(.01)
        self.assertEqual(fixture_response(attempt["response_body"])["output"][0]["content"][0]["text"],
                         "Untagged answer.")
        self.assertIsNone((await self.state(run, "canceled"))["answer"])

    async def test_provider_trace_redacts_credentials_divided_across_events(self):
        _, _, adapter = await self.connect_design()
        _, body = await self.submit(adapter, "stream credential fixture")
        run = body["run_id"]
        self.assertEqual((await self.state(run, "completed"))["answer"], "Actual streamed answer.")
        trace = await inspect_trace(Namespace(run_id=run, full=True))
        attempt, = trace["provider_attempts"]
        captured = attempt["response_body"]
        self.assertNotIn("local-te", captured)
        self.assertNotIn("st-fixture", captured)
        events = [json.loads(line[6:]) for line in captured.splitlines() if line.startswith("data: ")]
        deltas = [event["delta"] for event in events if event["type"] == "response.output_text.delta"]
        self.assertEqual(deltas, ["trace-prefix [REDACTED]", " trace-suffix", "Actual", " streamed answer."])
        self.assertEqual(fixture_response(captured)["output"][0]["content"][0]["text"],
                         "trace-prefix [REDACTED] trace-suffix")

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

        pool = self.app.state.store.pool
        metadata = await pool.fetchval("SELECT diagnostics FROM runs WHERE run_id=$1", run)
        self.assertEqual(metadata["model"], self.app.state.model)
        self.assertRegex(metadata["backend_build"], r"^[0-9a-f]{64}$")
        self.assertRegex(metadata["pilot_request_id"], r"^[0-9a-f]{32}$")
        self.assertIsNone(metadata["adapter_build"])  # Legacy registration.
        steps = await pool.fetch("SELECT * FROM model_steps WHERE run_id=$1 ORDER BY step", run)
        self.assertEqual(len(steps), 2)
        self.assertTrue(all(s["finished_at"] >= s["started_at"] for s in steps))
        proposed = steps[0]["outcome"]["calls"][0]
        self.assertEqual(proposed["name"], cmd["tool"])
        data = b'{"name":"Gear"}'
        self.assertEqual(steps[1]["evidence"], [{"call_id": proposed["call_id"], "bytes": len(data),
                                                 "sha256": hashlib.sha256(data).hexdigest()}])
        trace = await inspect_trace(Namespace(run_id=None, request_id=metadata["pilot_request_id"], full=False))
        self.assertEqual(trace["run_id"], run)
        self.assertNotIn("prompt", trace)
        call = trace["tool_calls"][0]
        self.assertEqual(call["model_call_id"], proposed["call_id"])
        self.assertEqual(call["tool_call_id"], cmd["tool_call_id"])
        self.assertGreaterEqual(call["received_at"], call["dispatched_at"])
        self.assertEqual(call["result_fields"], ["name"])
        self.assertNotIn("result", call)
        full = await inspect_trace(Namespace(run_id=run, full=True))
        self.assertEqual(full["tool_calls"][0]["result"], {"name": "Gear"})
        first, second = full["provider_attempts"]
        request = json.loads(first["request_body"])
        self.assertEqual(request["input"][-1]["content"], "What design is active?")
        self.assertTrue(request["instructions"])
        self.assertTrue(any(t["name"] == cmd["tool"] and t["parameters"] for t in request["tools"]))
        proposal = fixture_response(first["response_body"])["output"][0]
        self.assertEqual(proposal["call_id"], call["model_call_id"])
        supplied = json.loads(second["request_body"])["input"][-1]
        self.assertEqual(supplied["call_id"], proposal["call_id"])
        self.assertEqual(json.loads(supplied["output"]), {"name": "Gear"})
        self.assertEqual(fixture_response(second["response_body"])["output"][0]["content"][0]["text"], record["answer"])
        frames = full["adapter_messages"]
        self.assertEqual([f["kind"] for f in frames], ["execute_tool", "tool_received", "get_tool_status", "tool_result"])
        self.assertEqual(frames[0]["payload"], cmd)
        self.assertEqual(frames[-1]["payload"]["result"], {"name": "Gear"})
        self.assertTrue(all("payload" not in f for f in trace["adapter_messages"]))
        self.assertTrue(all("request_body" not in a and "response_body" not in a for a in trace["provider_attempts"]))
        self.assertNotIn("provider_attempts", record)

    async def test_model_allowlist_pins_each_run_and_reports_the_provider_model(self):
        sol, astra = "gpt-6.2-sol", "gpt-6.2-astra"
        controls = {"reasoning_efforts": ["low", "medium", "high", "xhigh", "max"],
                    "default_reasoning_effort": "medium"}
        self.assertEqual(await self.get("/models"), {"default_model": sol, "models": [
            {"id": sol, "label": "GPT-6.2 Sol", **controls}, {"id": astra, "label": "GPT-6.2 Astra", **controls},
        ]})
        ws, _, adapter = await self.connect_design()
        self.assertEqual(await self.submit(adapter, model="unlisted"),
                         (422, {"detail": "Choose an available model."}))
        self.assertEqual(await self.submit(adapter, model=astra, reasoning_effort="none"),
                         (422, {"detail": "Choose an available reasoning effort for this model."}))
        self.assertEqual(await self.get("/conversations"), [])

        code, first = await self.submit(adapter, model=astra, reasoning_effort="xhigh")
        self.assertEqual(code, 202)
        async with asyncio.timeout(5):
            cmd = json.loads(await ws.recv())
        run = first["run_id"]
        self.assertEqual(first["requested_model"], astra)
        self.assertEqual(first["requested_reasoning_effort"], "xhigh")
        running = await self.get("/runs/" + run)
        self.assertEqual(running["requested_model"], astra)
        self.assertEqual(running["requested_reasoning_effort"], "xhigh")
        self.assertIsNone(running["response_model"])
        self.assertEqual((await self.submit(adapter, model=sol, reasoning_effort="low"))[0], 409)
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result={"name": "Gear"})
        await self.state(run, "completed")
        trace = await inspect_trace(Namespace(run_id=run, full=True))
        requests = [json.loads(attempt["request_body"]) for attempt in trace["provider_attempts"]]
        self.assertEqual([request["model"] for request in requests], [astra, astra])
        self.assertEqual([request["reasoning"]["effort"] for request in requests], ["xhigh", "xhigh"])

        chat = first["conversation_id"]
        code, second = await self.submit(adapter, "trace retry", chat)
        self.assertEqual(code, 202)
        self.assertEqual(second["requested_model"], sol)
        self.assertEqual(second["requested_reasoning_effort"], "medium")
        await self.state(second["run_id"], "completed")
        turns = await self.get("/conversations/" + chat)
        self.assertEqual([(turn["requested_model"], turn["response_model"]) for turn in turns],
                         [(astra, astra), (sol, sol + "-fixture-revision")])
        self.assertEqual([turn["requested_reasoning_effort"] for turn in turns], ["xhigh", "medium"])

    async def test_plan_mode_blocks_an_unadvertised_save_and_keeps_reading(self):
        ws, _, adapter = await self.connect_design()
        self.assertEqual((await self.submit(adapter, mode="unsupported"))[0], 422)
        self.assertEqual(await self.get("/conversations"), [])

        code, first = await self.submit(adapter, "plan mode fixture", mode="plan", allow_activation=True)
        self.assertEqual((code, first["requested_mode"]), (202, "plan"))
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(command["tool"], "get_active_document_name")
        run = first["run_id"]
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={"name": "Same name"})
        final = await self.state(run, "completed")
        self.assertEqual(final["requested_mode"], "plan")
        denied, read = final["tool_calls"]
        self.assertEqual((denied["name"], denied["status"]), ("save_design", "failed"))
        self.assertIn("Plan mode", denied["error"])
        self.assertEqual((read["name"], read["status"]), ("get_active_document_name", "completed"))

        chat = first["conversation_id"]
        code, second = await self.submit(adapter, "save this design", chat)
        self.assertEqual((code, second["requested_mode"]), (202, "default"))
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(command["tool"], "save_design")
        await self.send(ws, "tool_result", run_id=second["run_id"], tool_call_id=command["tool_call_id"],
                        result={"status": "already_saved", "document_id": "a", "document_name": "Same name"})
        await self.state(second["run_id"], "completed")
        turns = await self.get("/conversations/" + chat)
        self.assertEqual([turn["requested_mode"] for turn in turns], ["plan", "default"])

    async def test_clarification_is_restorable_and_first_answer_resumes_same_run(self):
        ws, _, adapter = await self.connect_design()

        async def pending(run):
            async with asyncio.timeout(6):
                while True:
                    turn = await self.get("/runs/" + run)
                    self.assertEqual(turn["status"], "running", turn)
                    for call in turn["tool_calls"]:
                        if call["name"] == "ask_user" and call["status"] == "pending":
                            return call
                    await asyncio.sleep(0.02)

        async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
            code, first = await self.submit(adapter, "plan clarification fixture", mode="plan")
            self.assertEqual(code, 202)
            run = first["run_id"]
            call = await pending(run)
            self.assertEqual(call["arguments"], {"question": "Which housing?", "options": ["Front housing", "Rear housing"]})
            turns = await self.get("/conversations/" + first["conversation_id"])
            self.assertEqual(turns[-1]["tool_calls"], [call])
            self.assertEqual((await self.get("/adapters"))[0]["active_run_id"], run)
            self.assertEqual((await self.submit(adapter))[0], 409)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.05)

            path = f"/runs/{run}/calls/{call['tool_call_id']}/answer"
            self.assertEqual((await client.post(path, json={"answer": "   "})).status_code, 422)
            invalid = await client.post(path, content=b'{"answer":"\\ud800"}',
                                        headers={"Content-Type": "application/json"})
            self.assertEqual((invalid.status_code, invalid.json()), (422, {"detail": "Enter a valid answer."}))
            self.assertEqual((await client.post(path.replace(run, "another-run"), json={"answer": "Other"})).status_code, 409)
            choices = ["Front housing", "  A custom housing  "]
            responses = await asyncio.gather(*(client.post(path, json={"answer": text}) for text in choices))
            self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
            winner = next(text.strip() for text, response in zip(choices, responses) if response.status_code == 200)
            final = await self.state(run, "completed")
            self.assertEqual(final["requested_mode"], "plan")
            self.assertEqual(final["answer"], "Selected: " + winner)
            self.assertEqual(final["tool_calls"][0]["result"], {"answer": winner})

            code, second = await self.submit(adapter, "open clarification fixture")
            self.assertEqual(code, 202)
            run = second["run_id"]
            call = await pending(run)
            self.assertEqual(call["arguments"]["options"], [])
            self.assertEqual(await self.cancel(run), "canceled")
            late = await client.post(f"/runs/{run}/calls/{call['tool_call_id']}/answer", json={"answer": "Late"})
            self.assertEqual(late.status_code, 409)
            self.assertIsNone((await self.get("/adapters"))[0].get("active_run_id"))

    async def test_clarification_resumes_a_run_left_waiting_for_fusion(self):
        ws, _, adapter = await self.connect_design()
        store = self.app.state.store
        finish_model = store.model_finished

        async def leave_waiting(run, step, outcome):
            await finish_model(run, step, outcome)
            if any(call["name"] == "ask_user" for call in outcome.get("calls", [])):
                # Simulate a previous CAD result arriving just before Fusion disconnected.
                await ws.close()
                await store.run_state(run, "waiting_for_fusion")

        with patch.object(store, "model_finished", leave_waiting):
            code, receipt = await self.submit(adapter, "open clarification fixture")
            self.assertEqual(code, 202)
            run = receipt["run_id"]
            async with asyncio.timeout(6):
                while not (turn := await self.get("/runs/" + run))["tool_calls"]:
                    await asyncio.sleep(0.02)
            call = turn["tool_calls"][0]
            self.assertEqual((turn["status"], call["status"]), ("running", "pending"))
            self.assertEqual(await self.get("/adapters"), [])
            async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
                response = await client.post(f"/runs/{run}/calls/{call['tool_call_id']}/answer",
                                             json={"answer": "Replacement housing"})
                self.assertEqual(response.status_code, 200)
            final = await self.state(run, "completed")
            self.assertEqual(final["answer"], "Selected: Replacement housing")

    async def test_followup_queue_runs_in_order_preserving_edits_mode_and_images(self):
        ws, _, adapter = await self.connect_design()
        _, first = await self.submit(adapter)
        prior = json.loads(await asyncio.wait_for(ws.recv(), 4))
        chat = first["conversation_id"]
        base = {"adapter_session_id": adapter, "conversation_id": chat, "queue_after_run_id": first["run_id"]}
        sidebar = "/conversations/sidebar?current_id=" + chat
        path = f"/conversations/{chat}/queue/"
        raw_image = BytesIO()
        Image.new("RGB", (2, 2)).save(raw_image, format="PNG")
        image = {"name": "housing.png", "media_type": "image/png", "data": base64.b64encode(raw_image.getvalue()).decode()}

        async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
            ids = []
            for prompt in ("Discard this", "Second draft", "Third prompt"):
                attachments = [image] if prompt == "Second draft" else []
                response = await client.post("/runs", json={**base, "prompt": prompt, "mode": "plan", "images": attachments})
                self.assertEqual(response.status_code, 202, response.text)
                ids.append(response.json()["followup_id"])
            queue = (await self.get(sidebar))["current_queue"]
            self.assertEqual([item["followup_id"] for item in queue], ids)
            self.assertEqual(queue[1]["image_count"], 1)
            self.assertEqual((await self.get(path + ids[1]))["prompt"], "Second draft")
            self.assertEqual((await client.delete(path + ids[0])).status_code, 200)
            self.assertEqual((await client.patch(path + ids[1], json={"prompt": "Second revised"})).status_code, 200)
            self.assertEqual((await self.submit(adapter, "Skip the queue", chat))[0], 409)

            await self.send(ws, "tool_result", run_id=prior["run_id"], tool_call_id=prior["tool_call_id"], result={"name": "Housing"})
            for prompt in ("Second revised", "Third prompt"):
                command = json.loads(await asyncio.wait_for(ws.recv(), 5))
                run = command["run_id"]
                record = await self.get("/runs/" + run)
                self.assertEqual(record["prompt"], prompt)
                self.assertEqual(record["requested_mode"], "plan")
                self.assertEqual([image["name"] for image in record.get("images", [])], ["housing.png"] if prompt == "Second revised" else [])
                if prompt == "Second revised":
                    self.assertEqual(await self.cancel(first["run_id"]), "completed")
                    self.assertIsNone((await self.get(sidebar))["current_queue"][-1]["pause_reason"])
                await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={"name": "Housing"})
                await self.state(run, "completed")
            self.assertEqual((await self.get(sidebar)).get("current_queue", []), [])
            self.assertEqual([turn["prompt"] for turn in await self.get("/conversations/" + chat)],
                             ["What design is active?", "Second revised", "Third prompt"])

    async def test_followups_pause_on_stop_failure_and_design_switch_even_after_switching_back(self):
        for reason in ("run_stopped", "run_failed", "design_changed"):
            with self.subTest(reason=reason):
                ws, _, adapter = await self.connect_design()
                _, first = await self.submit(adapter)
                run, chat = first["run_id"], first["conversation_id"]
                command = json.loads(await asyncio.wait_for(ws.recv(), 5))
                sidebar = "/conversations/sidebar?current_id=" + chat

                async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
                    for prompt in ("First follow-up", "Second follow-up"):
                        response = await client.post("/runs", json={"adapter_session_id": adapter, "conversation_id": chat,
                            "queue_after_run_id": run, "prompt": prompt})
                        self.assertEqual(response.status_code, 202, response.text)
                    if reason == "run_stopped":
                        self.assertEqual(await self.cancel(run), "canceling")
                    elif reason == "design_changed":
                        for document in ("b", "a"):
                            await self.snapshot(ws, document)
                            await self.wait_for(lambda: self.app.state.adapter_sessions[adapter].snapshot.active_document_id == document)
                    if reason == "run_failed":
                        await self.app.state.store.run_state(run, "failed", error="fixture")
                    await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={"name": "Housing"})

                    async with asyncio.timeout(5):
                        while True:
                            queue = (await self.get(sidebar))["current_queue"]
                            if queue[0]["pause_reason"] == reason:
                                break
                            await asyncio.sleep(0.02)
                    self.assertEqual([entry["pause_reason"] for entry in queue], [reason, reason])
                    self.assertEqual(len(await self.get("/conversations/" + chat)), 1)
                    head = queue[0]["followup_id"]
                    resume = f"/conversations/{chat}/queue/{head}/resume"
                    if reason == "design_changed":
                        await self.snapshot(ws, "b")
                        await self.wait_for(lambda: self.app.state.adapter_sessions[adapter].snapshot.active_document_id == "b")
                        self.assertEqual((await client.post(resume)).status_code, 409)
                        await self.snapshot(ws, "a")
                        await self.wait_for(lambda: self.app.state.adapter_sessions[adapter].snapshot.active_document_id == "a")
                    responses = await asyncio.gather(client.post(resume), client.post(resume))
                    self.assertEqual(sorted(response.status_code for response in responses), [202, 409])
                    for prompt in ("First follow-up", "Second follow-up"):
                        followup = json.loads(await asyncio.wait_for(ws.recv(), 5))
                        record = await self.get("/runs/" + followup["run_id"])
                        self.assertEqual(record["prompt"], prompt)
                        await self.send(ws, "tool_result", run_id=followup["run_id"], tool_call_id=followup["tool_call_id"], result={"name": "Housing"})
                        await self.state(followup["run_id"], "completed")

    async def test_followup_keeps_queue_if_design_changes_during_admission(self):
        ws, _, adapter = await self.connect_design()
        _, first = await self.submit(adapter, "open clarification fixture")
        run = first["run_id"]
        question = None
        async with asyncio.timeout(5):
            while not question:
                turn = await self.get("/runs/" + run)
                question = next(iter(turn["tool_calls"]), None)
                await asyncio.sleep(0.02)

        store = self.app.state.store
        original_attempt = store.start_provider_attempt
        ready = asyncio.Event()
        release = asyncio.Event()

        async def journal_attempt(claimed_run, step, destination, body, **options):
            result = await original_attempt(claimed_run, step, destination, body, **options)
            if claimed_run != run and step == 0:
                ready.set()
                await release.wait()
            return result

        async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
            with patch.object(store, "start_provider_attempt", journal_attempt):
                request_id = "a" * 32
                queued = await client.post("/runs", headers={"X-Request-ID": request_id}, json={
                    "adapter_session_id": adapter, "conversation_id": run, "queue_after_run_id": run, "prompt": "Later",
                })
                self.assertEqual(queued.status_code, 202)
                receipt = await self.get(f"/conversations/{run}/queue-receipts/{request_id}")
                self.assertTrue(receipt["received"])
                answer = await client.post(f"/runs/{run}/calls/{question['tool_call_id']}/answer", json={"answer": "Front"})
                self.assertEqual(answer.status_code, 200)
                await asyncio.wait_for(ready.wait(), 5)
                try:
                    await self.snapshot(ws, "b")
                    await self.wait_for(lambda: self.app.state.adapter_sessions[adapter].snapshot.active_document_id == "b")
                finally:
                    release.set()
                async with asyncio.timeout(5):
                    while True:
                        # The sidebar can hide the claimed prompt while the first provider attempt is being reconciled.
                        queue = (await self.get("/conversations/sidebar?current_id=" + run)).get("current_queue", [])
                        if queue and queue[0]["pause_reason"] == "design_changed":
                            break
                        await asyncio.sleep(0.02)
                self.assertEqual(queue[0]["followup_id"], queued.json()["followup_id"])
                self.assertFalse(queue[0]["starting"])
                self.assertEqual(len(await self.get("/conversations/" + run)), 1)

    async def test_followup_preparation_failure_leaves_the_message_in_the_paused_queue(self):
        ws, _, adapter = await self.connect_design()
        _, first = await self.submit(adapter)
        run = first["run_id"]
        prior = json.loads(await asyncio.wait_for(ws.recv(), 5))
        store = self.app.state.store
        async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
            response = await client.post("/runs", json={"adapter_session_id": adapter, "conversation_id": run,
                "queue_after_run_id": run, "prompt": "Queued message"})
            self.assertEqual(response.status_code, 202)
        with patch.object(store, "history", side_effect=RuntimeError("Fixture failed before first model request")):
            await self.send(ws, "tool_result", run_id=run, tool_call_id=prior["tool_call_id"], result={"name": "Housing"})
            async with asyncio.timeout(5):
                while True:
                    queue = (await self.get("/conversations/sidebar?current_id=" + run))["current_queue"]
                    if queue[0]["pause_reason"] == "run_failed":
                        break
                    await asyncio.sleep(0.02)
        self.assertFalse(queue[0]["starting"])
        self.assertEqual(queue[0]["followup_id"], response.json()["followup_id"])
        self.assertEqual((await self.get("/conversations/" + run))[-1]["status"], "failed")

    async def test_late_enqueue_cannot_bypass_stop_after_completion(self):
        ws, _, adapter = await self.connect_design()
        _, first = await self.submit(adapter)
        run = first["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={"name": "Housing"})
        await self.state(run, "completed")
        self.assertEqual(await self.cancel(run), "completed")

        async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
            response = await client.post("/runs", json={"adapter_session_id": adapter, "conversation_id": run,
                "queue_after_run_id": run, "prompt": "Delayed follow-up"})
            self.assertEqual(response.status_code, 202)
        queue = (await self.get("/conversations/sidebar?current_id=" + run))["current_queue"]
        self.assertEqual(queue[0]["pause_reason"], "run_stopped")
        self.assertEqual(len(await self.get("/conversations/" + run)), 1)

    async def test_langfuse_exports_persisted_run_history_without_blocking_the_run(self):
        requests = []
        delivery = asyncio.Event()
        env = {"LANGFUSE_PUBLIC_KEY": "test-project", "LANGFUSE_SECRET_KEY": 'juscad-test-quoted-marker-"key\\secret',
               "LANGFUSE_BASE_URL": "https://trace.example"}

        async def receive(request):
            self.assertEqual(str(request.url), "https://trace.example/api/public/otel/v1/traces")
            self.assertEqual(request.headers["authorization"], "Bearer " + env["LANGFUSE_SECRET_KEY"])
            self.assertEqual(request.headers["langfuse-project-id"], env["LANGFUSE_PUBLIC_KEY"])
            self.assertEqual(request.headers["x-langfuse-ingestion-version"], "4")
            self.assertNotIn("local-test-fixture", request.content.decode())
            self.assertNotIn(identity["resume_credential"], request.content.decode())
            self.assertNotIn("juscad-test-quoted-marker", request.content.decode())
            await delivery.wait()
            requests.append(json.loads(request.content))
            return httpx2.Response(200, json={})

        ws, identity, adapter = await self.connect_design()
        client = httpx2.AsyncClient
        with patch.dict(os.environ, env), patch(
            "backend.langfuse_trace.AsyncClient",
            side_effect=lambda **kwargs: client(transport=httpx2.MockTransport(receive), **kwargs),
        ):
            async with langfuse_exporter(self.app.state.store) as exporter:
                self.app.state.langfuse = exporter
                self.addCleanup(setattr, self.app.state, "langfuse", None)
                _, first = await self.submit(adapter)
                command = json.loads(await asyncio.wait_for(ws.recv(), 3))
                ids = {"run_id": first["run_id"], "tool_call_id": command["tool_call_id"]}
                await self.send(ws, "tool_received", **ids)
                await self.send(ws, "tool_result", **ids, result={"name": "Gear local-test-fixture"},
                                debug={"resume": identity["resume_credential"], "key": env["LANGFUSE_SECRET_KEY"]})
                await self.state(first["run_id"], "completed")
                delivery.set()
                _, second = await self.submit(adapter, "trace retry", first["conversation_id"])
                await self.state(second["run_id"], "completed")
                await self.wait_for(lambda: len(requests) == 2)

        def spans(index):
            return requests[index]["resourceSpans"][0]["scopeSpans"][0]["spans"]

        def field(observation, name):
            return next(item["value"]["stringValue"] for item in observation["attributes"]
                        if item["key"] == "langfuse.observation." + name)

        root, *children = spans(0)
        self.assertEqual(root["traceId"], first["run_id"])
        self.assertEqual(json.loads(field(root, "input")), "What design is active?")
        self.assertIn("Gear [REDACTED]", field(root, "output"))
        self.assertTrue(all(child["traceId"] == first["run_id"] for child in children))
        tool = next(child for child in children if field(child, "type") == "tool")
        self.assertEqual(json.loads(field(tool, "output"))["result"], {"name": "Gear [REDACTED]"})
        self.assertTrue(any(child.get("parentSpanId") == tool["spanId"] for child in children))
        retry_trace = spans(1)
        generation = next(child for child in retry_trace if field(child, "type") == "generation")
        attempts = [child for child in retry_trace if child.get("parentSpanId") == generation["spanId"]]
        self.assertEqual(len(attempts), 2)
        self.assertIn("temporary upstream outage", field(attempts[0], "output"))
        self.assertEqual(json.loads(field(generation, "usage_details")), {
            "prompt_tokens": 12, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 4},
            "completion_tokens_details": {"reasoning_tokens": 2},
        })
        record, steps, proof, calls, frames = await self.app.state.store.trace_snapshot(second["run_id"])
        raw = json.dumps({"value": "\\" * MAX_FIELD_BYTES}).encode()
        proof = [{**proof[-1], "request_body": raw, "response_body": raw}]
        batches = list(trace_batches((record, steps, proof, calls, frames), ()))
        self.assertTrue(all(len(batch) <= MAX_BATCH_BYTES for batch in batches))
        observations = [span for batch in batches for span in json.loads(batch)["resourceSpans"][0]["scopeSpans"][0]["spans"]]
        generation = next(item for item in observations if field(item, "type") == "generation")
        for kind in ("input", "output"):
            self.assertLessEqual(len(field(generation, kind).encode()), MAX_FIELD_BYTES)
            self.assertTrue(json.loads(field(generation, kind))["truncated"])
        for base in ("https://cloud.example:garbage", "https://cloud.example:99999", "https://@cloud.example"):
            self.assertFalse(valid_base(base))

    async def test_provider_trace_records_each_retry_and_exact_unparsed_bodies(self):
        _, _, adapter = await self.connect_design()
        _, body = await self.submit(adapter, "trace retry")
        run = body["run_id"]
        self.assertEqual((await self.state(run, "completed"))["answer"], "Recovered.")
        trace = await inspect_trace(Namespace(run_id=run, full=True))
        first, retry = trace["provider_attempts"]
        self.assertEqual([first["step"], retry["step"]], [0, 0])
        self.assertEqual(first["destination"]["host"], "127.0.0.1")
        self.assertEqual(first["destination"]["method"], "POST")
        self.assertEqual((first["http_status"], first["response_body"], first["provider_request_id"]),
                         (503, "temporary upstream outage\n", "req-first"))
        self.assertEqual(retry["http_status"], 200)
        self.assertEqual(retry["provider_request_id"], "req-second")
        self.assertEqual(first["request_body"], retry["request_body"])
        output = fixture_response(retry["response_body"])
        self.assertEqual(output["fixture_received_sha256"], hashlib.sha256(retry["request_body"].encode()).hexdigest())
        self.assertTrue(retry["response_body"].startswith("event: response.output_item.added\n"))
        self.assertTrue(retry["response_body"].endswith("\n\n"))
        self.assertNotIn("local-test-fixture", json.dumps(trace, default=str))

    async def test_connection_failure_preserves_every_attempt_without_inventing_a_response(self):
        _, _, adapter = await self.connect_design()
        with patch.object(DefaultAsyncHttpxClient, "send", side_effect=httpx2.ConnectError("connection reset")) as transport:
            _, body = await self.submit(adapter)
            run = body["run_id"]
            self.assertEqual((await self.state(run, "failed"))["error"], "model_provider_error")
        self.assertEqual(transport.await_count, 3)
        trace = await inspect_trace(Namespace(run_id=run, full=True))
        attempts = trace["provider_attempts"]
        self.assertEqual(len(attempts), 3)
        for attempt in attempts:
            self.assertEqual(attempt["transport_error"], "ConnectError")
            self.assertIsNone(attempt["http_status"])
            self.assertIsNone(attempt["response_body"])
            self.assertIsNotNone(attempt["finished_at"])
            self.assertEqual(attempt["request_body"], attempts[0]["request_body"])

    async def test_list_then_active_reads_and_repeated_inventory(self):
        ws, _, adapter = await self.connect_design()

        async def answer(run, tool, result):
            cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
            self.assertEqual(cmd["type"], "execute_tool")
            self.assertEqual(cmd["tool"], tool)
            self.assertEqual(cmd["run_id"], run)
            self.assertEqual(cmd["arguments"], {})
            await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)

        _, first = await self.submit(adapter, "list then read active")
        run = first["run_id"]
        inventory = {"documents": [{"document_id": k, "name": "Bracket"} for k in ("one", "two")],
                     "active_document_id": "two"}
        flags = {"is_saved": True, "is_modified": False, "is_read_only": None}
        inventory["documents"][1].update(flags)
        await answer(run, "list_open_documents", inventory)
        await answer(run, "get_active_document_name", {"name": "Just opened"})
        record = await self.state(run, "completed")
        calls = record["tool_calls"]
        self.assertEqual(calls[0]["result"], {"documents": [{"name": "Bracket", "active": False},
                                                            {"name": "Bracket", "active": True, **flags}]})
        self.assertEqual(calls[1]["result"], {"name": "Just opened"})
        raw = await self.app.state.store.pool.fetchval(
            "SELECT result FROM tool_calls WHERE tool_call_id=$1", calls[0]["tool_call_id"])
        self.assertEqual(raw, inventory)
        self.assertEqual(record["answer"], "The active design is Just opened.")
        for docs in (inventory["documents"], []):
            _, next_turn = await self.submit(adapter, "list open designs", first["conversation_id"])
            await answer(next_turn["run_id"], "list_open_documents", {"documents": docs, "active_document_id": None})
            record = await self.state(next_turn["run_id"], "completed")
            self.assertEqual(record["answer"], "Open designs: Bracket, Bracket" if docs else "No open designs.")

    async def dispatch_summary(self, ws, adapter):
        _, first = await self.submit(adapter, "summarize design Housing_A")
        run = first["run_id"]
        listing = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(listing["tool"], "list_open_documents")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=listing["tool_call_id"],
                        result={"active_document_id": "b", "documents": [
                            {"document_id": "a", "name": "Housing_A"}, {"document_id": "b", "name": "Foreground"}]})
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(command["tool"], "get_design_summary")
        self.assertEqual(command["target_document_id"], "a")
        self.assertEqual(command["arguments"], {})
        return {"run_id": run, "tool_call_id": command["tool_call_id"]}

    async def test_expression_reference_completes_without_an_adapter_reply(self):
        _, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "look up conditional expression syntax")
        record = await self.state(turn["run_id"], "completed")
        call, = record["tool_calls"]
        self.assertEqual((call["name"], call["status"]), ("get_fusion_expression_reference", "completed"))
        self.assertEqual(record["answer"], "Use a semicolon between function arguments.")

    async def test_named_save_uses_open_target_and_reconnect_queries_existing_call(self):
        ws, identity, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "save design Housing")
        run = turn["run_id"]
        listing = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(listing["tool"], "list_open_documents")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=listing["tool_call_id"],
                        result={"active_document_id": "b", "documents": [
                            {"document_id": "a", "name": "Housing"}, {"document_id": "b", "name": "Foreground"}]})
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]), ("save_design", "a", {}))
        ids = {"run_id": run, "tool_call_id": command["tool_call_id"]}
        await self.send(ws, "tool_received", **ids)
        await ws.close()
        await self.state(run, "waiting_for_fusion")
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "b")
        query = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(query, {"v": 1, "type": "get_tool_status", **ids})
        result = {"status": "saved", "document_id": "a", "document_name": "Housing",
                  "cloud_completion": "unverified"}
        await self.send(ws, "tool_result", **ids, result=result)
        final = await self.state(run, "completed")
        self.assertEqual(final["answer"], "Fusion saved Housing. Cloud completion is unverified.")
        self.assertEqual(final["tool_calls"][-1]["arguments"], {})
        self.assertEqual(final["tool_calls"][-1]["result"], {k: v for k, v in result.items() if k != "document_id"})
        row = await self.app.state.store.pool.fetchrow(
            "SELECT arguments,result FROM tool_calls WHERE tool_call_id=$1", command["tool_call_id"])
        self.assertEqual((row["arguments"], row["result"]), ({"target_document_id": "a"}, result))

    async def test_save_reports_already_saved_and_definitive_rejections(self):
        ws, _, adapter = await self.connect_design()
        for status, answer in (
                ("already_saved", "Same name is already saved."),
                ("first_save_required", "choose its name and location"),
                ("read_only", "is read-only"),
                ("refused", "Fusion refused to save")):
            with self.subTest(status=status):
                _, turn = await self.submit(adapter, "save this design")
                run = turn["run_id"]
                command = json.loads(await asyncio.wait_for(ws.recv(), 4))
                self.assertEqual((command["tool"], command["target_document_id"]), ("save_design", "a"))
                await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                                result={"status": status, "document_id": "a", "document_name": "Same name"})
                final = await self.state(run, "completed")
                self.assertIn(answer, final["answer"])
                call, = final["tool_calls"]
                self.assertEqual(call["status"], "completed" if status == "already_saved" else "failed")
                self.assertEqual(call["result"]["status"], status)

    async def test_save_unknown_original_outcome_finishes_for_inspection(self):
        ws, identity, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "save this design")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        ids = {"run_id": run, "tool_call_id": command["tool_call_id"]}
        await self.send(ws, "tool_received", **ids)
        await ws.close()
        await self.state(run, "waiting_for_fusion")
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "b")
        query = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(query, {"v": 1, "type": "get_tool_status", **ids})
        await self.send(ws, "tool_status", **ids, status="unknown")
        final = await self.state(run, "failed")
        self.assertIn("Check the design and its version in Fusion before saving again.", final["error"])
        call, = final["tool_calls"]
        self.assertEqual(call["status"], "unknown")
        self.assertEqual(call["result"], {"status": "inspection_required", "reason": "adapter_has_no_record"})
        self.assertNotIn("active_run_id", (await self.get())[0])

    async def dispatch_joint_action(self, prompt="sweep my slider"):
        ws, identity, adapter = await self.connect_design()
        _, reply = await self.submit(adapter, prompt)
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 5))
        row = {"name": "Travel", "type": "slider", "source": "as_built", "assembly_path": "Carriage:2",
               "occurrence_one": None, "occurrence_two": None, "locked": None, "suppressed": False,
               "ref": {"document_id": "a", "entity_token": "placed-joint"},
               "motion": {"unit": "mm", "value": 0}, "origins_mm": {"as_built": [10, 10, 0]},
               "motion_axes": [{"name": "slide", "kind": "translation", "direction": [0, 1, 0]}],
               "nominal_dof": 1}
        run = reply["run_id"]
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"],
                        result={"document_name": "Gear", "total": 1, "next_offset": None, "joints": [row]})
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if prompt == "cap slider at 8 mm":
            self.assertEqual((cmd["tool"], cmd["target_document_id"]), ("set_joint_limits", "a"))
            self.assertEqual(cmd["arguments"], {"entity_token":"placed-joint", "assembly_path":"Carriage:2", "unit":"mm",
                             "expected":{"minimum":None,"maximum":None}, "minimum":"keep", "maximum":8})
            return ws, identity, {"run_id":run, "tool_call_id":cmd["tool_call_id"]}
        self.assertEqual((cmd["tool"], cmd["target_document_id"]), ("check_motion", "a"))
        sampling = ({"positions": [0, 10, 10, 5]} if prompt == "sample my slider at 0, 10, 10, 5 mm"
                    else {"start": 0, "end": 10, "step": 5})
        self.assertEqual(cmd["arguments"], {"entity_token": "placed-joint", "assembly_path": "Carriage:2",
                                           "unit": "mm", **sampling})
        return ws, identity, {"run_id": run, "tool_call_id": cmd["tool_call_id"]}

    async def test_ordered_motion_dispatch_and_evidence(self):
        ws, _, ids = await self.dispatch_joint_action("sample my slider at 0, 10, 10, 5 mm")
        baseline = {"position": 0, "complete": True, "pairs": [], "omitted_pairs": 0, "issues": [], "omitted_issues": 0}
        still = baseline | {"moved_placements": [], "omitted_moved_placements": 0, "no_movement": False}
        samples = [still, still | {"position": 10, "moved_placements": ["Carriage:2+Rack:1"]},
                   still | {"position": 10}, still | {"position": 5, "no_movement": True}]
        await self.send(ws, "tool_result", **ids, result={"unit": "mm", "baseline": baseline, "samples": samples,
                        "requested_count": 4, "restored": True, "error": None, "failed_position": None})
        record = await self.state(ids["run_id"], "completed")
        self.assertEqual(record["answer"], "Checked 0, 10, 10, 5 mm. No movement at 5 mm. Restored.")
        self.assertEqual(record["tool_calls"][-1]["result"]["samples"], samples)

    async def test_limit_edit_is_reconciled_after_disconnect(self):
        ws, identity, ids = await self.dispatch_joint_action("cap slider at 8 mm")
        await self.send(ws, "tool_received", **ids)
        await ws.close()
        await self.state(ids["run_id"], "waiting_for_fusion")
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "a")
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 3)), {"v":1,"type":"get_tool_status",**ids})
        await self.send(ws, "tool_result", **ids, result={"unit":"mm", "position":2, "status":"applied",
                        "before":{"minimum":None,"maximum":None}, "after":{"minimum":None,"maximum":8}, "reason":None})
        record = await self.state(ids["run_id"], "completed")
        self.assertEqual(record["answer"], "The upper limit is 8 mm.")
        self.assertNotIn("placed-joint", json.dumps(record))

    async def test_ambiguous_limit_result_ends_run(self):
        ws, _, ids = await self.dispatch_joint_action("cap slider at 8 mm")
        await self.send(ws, "tool_result", **ids, result={"status":"applied"})
        record = await self.state(ids["run_id"], "failed")
        self.assertIn("Inspect the joint", record["error"])
        self.assertEqual(record["tool_calls"][-1]["status"], "unknown")

    async def dispatch_guarded_edit(self, tool):
        if tool == "set_component_suppression":
            ws, identity, adapter = await self.connect_design()
            _, ids, _ = await self.dispatch_suppression(ws, adapter)
            return ws, identity, ids
        if tool == "replace_component":
            return await self.dispatch_replacement()
        if tool == "switch_component_configuration":
            return await self.dispatch_configuration_switch()
        prompt = "cap slider at 8 mm" if tool == "set_joint_limits" else "sweep my slider"
        return await self.dispatch_joint_action(prompt)

    async def test_active_command_ends_edit_runs_without_returning_control_to_the_model(self):
        responses = self.app.state.provider.responses
        tools = {
            "set_joint_limits": "Joint limits were not edited",
            "check_motion": "Sweep did not start",
            "replace_component": "Replacement did not start",
            "switch_component_configuration": "Configuration switch did not start",
            "set_component_suppression": "Component suppression did not start",
        }
        for tool, prefix in tools.items():
            for legacy in (False, True):
                with self.subTest(tool=tool, legacy=legacy), patch.object(responses, "create", wraps=responses.create) as model:
                    ws, identity, ids = await self.dispatch_guarded_edit(tool)
                    run = ids["run_id"]
                    prior_requests = model.call_count
                    adapter_path = "/adapters/" + identity["adapter_session_id"]
                    self.assertEqual((await self.get(adapter_path))["active_run_id"], run)
                    if tool == "check_motion" and not legacy:
                        await self.send(ws, "tool_received", **ids)
                        await ws.close()
                        await self.state(run, "waiting_for_fusion")
                        ws = await self.websocket()
                        await self.send(ws, "reconnect", **identity)
                        await ws.recv()
                        await self.snapshot(ws, "a")
                        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 3)),
                                         {"v": 1, "type": "get_tool_status", **ids})

                    fields = {"error": f"{prefix}: finish Fusion command Extrude"} if legacy else {
                        "error": f"{prefix}: blocked before execution",
                        "code": "fusion_command_active", "command_id": "Extrude",
                    }
                    await self.send(ws, "tool_result", **ids, **fields)
                    record = await self.state(run, "failed")
                    self.assertEqual(record["error"],
                                     "Finish or cancel Fusion command “Extrude”, then retry. The operation did not start.")
                    self.assertIsNone(record["answer"])
                    self.assertEqual(len(record["tool_calls"]), prior_requests)
                    self.assertEqual(model.call_count, prior_requests)
                    call = record["tool_calls"][-1]
                    self.assertEqual((call["name"], call["status"]), (tool, "failed"))
                    outcome = {"status": "not_started", "reason": "fusion_command_active", "command_id": "Extrude"}
                    self.assertEqual(call["result"], outcome)
                    self.assertEqual(await self.app.state.store.pool.fetchval(
                        "SELECT result FROM tool_calls WHERE tool_call_id=$1", ids["tool_call_id"]), outcome)
                    self.assertNotIn("active_run_id", await self.get(adapter_path))
                    await ws.close()

    async def test_other_preflight_rejections_remain_recoverable(self):
        for tool, error in {
            "set_joint_limits": "Joint limits were not edited: The requested limit excludes the current position",
            "check_motion": "Sweep did not start: a parameter edit is awaiting a decision",
            "replace_component": "Replacement did not start: Attached joints or rigid groups: Hinge",
            "switch_component_configuration": "Configuration switch did not start: Update the link in Fusion",
            "set_component_suppression": "Component suppression did not start: Linked projection",
        }.items():
            with self.subTest(tool=tool):
                ws, _, ids = await self.dispatch_guarded_edit(tool)
                await self.send(ws, "tool_result", **ids, error=error)
                record = await self.state(ids["run_id"], "completed")
                self.assertEqual(record["answer"], "not_started: " + error)
                call = record["tool_calls"][-1]
                self.assertEqual((call["name"], call["status"], call["error"]), (tool, "failed", error))
                await ws.close()

    async def test_motion_receipt_reconnect_only_queries_status(self):
        ws, identity, ids = await self.dispatch_joint_action()
        await self.send(ws, "tool_received", **ids)
        await ws.close()
        await self.state(ids["run_id"], "waiting_for_fusion")
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "a")
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 3)), {"v": 1, "type": "get_tool_status", **ids})
        position = {"position": 0, "complete": True, "pairs": [], "omitted_pairs": 0, "issues": [], "omitted_issues": 0}
        await self.send(ws, "tool_result", **ids, result={"unit": "mm", "baseline": position, "requested_count": 3,
                        "samples": [position | {"position": v} for v in (0, 5, 10)],
                        "failed_position": None, "error": None, "restored": True})
        record = await self.state(ids["run_id"], "completed")
        self.assertEqual(record["answer"], "Checked 3 positions; restored.")
        self.assertNotIn("placed-joint", json.dumps(record))

    async def test_motion_unverified_restoration_ends_run(self):
        ws, _, ids = await self.dispatch_joint_action()
        position = {"position": 0, "complete": True, "pairs": [], "omitted_pairs": 0, "issues": [], "omitted_issues": 0}
        await self.send(ws, "tool_result", **ids, result={"unit":"mm", "baseline":position, "samples":[],
                        "requested_count":3, "restored":False, "error":"solver failed", "failed_position":0})
        record = await self.state(ids["run_id"], "failed")
        self.assertIn("Inspect the assembly position", record["error"])
        self.assertEqual(len(record["tool_calls"]), 2)

    async def test_joint_pages_keep_target_and_preserve_one_sided_limits(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "list assembly joints")
        run = turn["run_id"]
        row = {"name": "Travel", "source": "standard", "type": "slider", "assembly_path": None,
               "occurrence_one": "Rail:1", "occurrence_two": "Guide:1", "locked": False, "suppressed": False,
               "motion": {"unit": "mm", "value": 0, "minimum": -2.5},
               "origins_mm": {"occurrence_one": [0, 2.5, 0], "occurrence_two": [0, 0, 0]},
               "motion_axes": [{"name": "slide", "kind": "translation", "direction": [0, 1, 0]}],
               "nominal_dof": 1}
        for offset, continuation in [(0, 1), (1, None)]:
            call = json.loads(await asyncio.wait_for(ws.recv(), 4))
            self.assertEqual((call["tool"], call["target_document_id"], call["arguments"]),
                             ("list_joints", "a", {"offset": offset}))
            if offset == 0:
                await self.snapshot(ws, "b")
            await self.send(ws, "tool_result", run_id=run, tool_call_id=call["tool_call_id"],
                            result={"document_name": "Gear", "total": 2, "joints": [row], "next_offset": continuation})
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Gear: 2 joints.")
        self.assertEqual([c["arguments"] for c in record["tool_calls"]], [{"offset": 0}, {"offset": 1}])
        self.assertEqual(record["tool_calls"][0]["result"]["joints"][0], row)

    async def test_parameter_pages_keep_the_target_across_a_tab_switch(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "list the design parameters")
        run = turn["run_id"]
        row = {"name": "teeth", "unit": None, "value": 24, "expression": "24", "owning_feature": None, "depends_on": []}
        for offset, continuation in [(0, 103), (103, None)]:
            call = json.loads(await asyncio.wait_for(ws.recv(), 4))
            self.assertEqual(call["tool"], "list_parameters")
            self.assertEqual(call["target_document_id"], "a")
            self.assertEqual(call["arguments"], {"offset": offset})
            if offset == 0:
                await self.snapshot(ws, "b")
            await self.send(ws, "tool_result", run_id=run, tool_call_id=call["tool_call_id"],
                            result={"document_name": "Gear", "parameters": [row], "next_offset": continuation})
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Gear: parameter list complete.")
        self.assertEqual([c["arguments"] for c in record["tool_calls"]], [{"offset": 0}, {"offset": 103}])

    async def test_timeline_issue_pages_keep_their_target_and_native_positions(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "check timeline issues")
        run = turn["run_id"]
        page = {"document_name": "Housing_A", "filter": "issues", "timeline_status": "available",
                "total": 15, "warnings": 1, "errors": 1, "unknown_health": 2, "unreadable_groups": 0}
        warning = {"index": 4, "group_index": 2, "name": "Cut", "type": "adsk::fusion::ExtrudeFeature",
                   "health": "warning", "message": "No target body"}
        error = {**warning, "index": 13, "group_index": None, "health": "error", "message": "Profile lost"}
        for offset, row in enumerate([warning, error]):
            call = json.loads(await asyncio.wait_for(ws.recv(), 4))
            self.assertEqual((call["tool"], call["target_document_id"], call["arguments"]),
                             ("list_timeline", "a", {"filter": "issues", "offset": offset}))
            if offset == 0:
                await self.snapshot(ws, "b")
            await self.send(ws, "tool_result", run_id=run, tool_call_id=call["tool_call_id"],
                            result={**page, "entries": [row], "next_offset": 1 if offset == 0 else None})
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Housing_A: 1 warnings and 1 errors.")
        self.assertEqual([c["arguments"] for c in record["tool_calls"]],
                         [{"filter": "issues", "offset": 0}, {"filter": "issues", "offset": 1}])
        self.assertEqual([c["result"]["entries"][0] for c in record["tool_calls"]], [warning, error])

    async def test_extrusion_inspection_uses_the_grouped_timeline_ref_across_tab_switches(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "what defines the Cut extrusion")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIs(command["include_feature_refs"], True)
        ref = {"document_id": "a", "entity_token": "cut-token"}
        await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=2, name="Cut", type="adsk::fusion::ExtrudeFeature",
                             health="healthy", message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "cut-token"}))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_id": "a", "document_name": "Housing_A", "type": "ExtrudeFeature", "name": "Cut",
            "component_name": "Housing", "operation": "cut", "is_solid": True, "parametric": True,
            "health": "healthy", "message": None, "profiles": {"total": 1, "items": [
                dict(index=0, type="Profile", name=None, ref=None,
                     sketch=dict(type="Sketch", name="Cut layout", ref=ref | {"entity_token": "sketch"}))]},
            "start": {"kind": "profile_plane"}, "extent_mode": "one_sided", "extent_two": None, "taper_one": None,
            "taper_two": None, "extent_one": {"kind": "distance", "distance": {
                "name": "d1", "value": -12, "expression": "-plateDepth", "unit": "mm"}},
        })
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Cut uses Cut layout and is driven by -plateDepth.")
        timeline, feature = record["tool_calls"]
        self.assertNotIn("ref", timeline["result"]["entries"][0])
        self.assertNotIn("feature_ref", feature["arguments"])
        self.assertNotIn("document_id", feature["result"])
        self.assertNotIn("ref", feature["result"]["profiles"]["items"][0]["sketch"])

    async def test_fillet_timeline_ref_preserves_the_result_while_redacting_nested_refs(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Edge Round fillet")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["include_feature_refs"]),
                         ("list_timeline", "a", True))
        self.assertIn("adsk::fusion::FilletFeature", command["feature_ref_types"])
        ref = {"document_id": "a", "entity_token": "fillet-token"}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Edge Round", type="adsk::fusion::FilletFeature",
                             health="healthy", message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "fillet-token"}))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_id": "a", "document_name": None, "type": "FilletFeature", "name": "Edge Round",
            "component_name": "Housing", "parametric": True, "health": "healthy", "message": None,
            "fillet_kind": "regular", "rolling_ball_corner": True, "inputs_at_feature_start": False,
            "edge_sets": {"total": 1, "items": [
                dict(index=0, kind="constant_radius", continuity="g1", is_tangent_chain=False,
                     inputs=dict(total=None, items=[]), radius=dict(name="d4", value=2, unit="mm", expression="2 mm"))]},
            "generated_faces": {"total": 1, "items": [dict(index=0, type="BRepFace", name=None,
                                                          ref=ref | {"entity_token": "face"})]},
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"]), ("get_design_summary", "a"))
        pending = await self.get("/runs/" + run)
        self.assertEqual(pending["tool_calls"][-1]["document_name"], "Housing_A")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "name": "Housing_A", "length_unit": "mm", "groups": [], "bodies": [],
            "omitted_groups": 0, "omitted_placements": 0, "omitted_bodies": 0,
        })
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Housing_A: 0 groups, 0 bodies, mm.")
        detail = record["tool_calls"][1]["result"]
        self.assertEqual(detail["edge_sets"]["items"][0]["radius"]["value"], 2)
        self.assertNotIn("ref", detail["generated_faces"]["items"][0])

    async def test_web_timeline_ref_routes_and_redacts_original_and_associated_geometry(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Channel Web")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::WebFeature"
        ref = {"document_id": "a", "entity_token": "web"}
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Channel Web", type=kind, health="rolled_back",
                             message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "web"}))
        sketch = dict(type="Sketch", name="Web layout", ref=ref | {"entity_token": "sketch"})
        curve = dict(index=0, type="SketchLine", name=None, ref=ref | {"entity_token": "curve"}, sketch=sketch)
        body = dict(index=0, type="BRepBody", name="Channel", ref=ref | {"entity_token": "body"})
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="WebFeature", name="Channel Web",
            component_name="Housing", parametric=True, health="rolled_back", message=None,
            is_direction_flipped=False, is_symmetric=True, extend_curves=False, extent_type="to_next",
            thickness=dict(unit="mm", name="d4", expression="wall", value=4), depth=None,
            inputs_at_feature_start=True, profile_curves=dict(total=1, items=[curve]),
            associated_bodies=dict(total=1, items=[body]), associated_faces=dict(total=0, items=[]),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Channel Web is To Next with Extend Curves off.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["profile_curves"]["items"][0])
        self.assertNotIn("ref", detail["profile_curves"]["items"][0]["sketch"])
        self.assertNotIn("ref", detail["associated_bodies"]["items"][0])

    async def test_rib_timeline_ref_routes_and_redacts_original_and_associated_geometry(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Brace Rib")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::RibFeature"
        ref = {"document_id": "a", "entity_token": "rib"}
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Brace Rib", type=kind, health="rolled_back",
                             message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "rib"}))
        sketch = dict(type="Sketch", name="Brace profile", ref=ref | {"entity_token": "sketch"})
        curve = dict(index=0, type="SketchLine", name=None, ref=ref | {"entity_token": "curve"}, sketch=sketch)
        body = dict(index=0, type="BRepBody", name="Bracket", ref=ref | {"entity_token": "body"})
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="RibFeature", name="Brace Rib",
            component_name="Housing", parametric=True, health="rolled_back", message=None,
            is_direction_flipped=False, is_symmetric=True, extent_type="distance",
            thickness=dict(unit="mm", name="d4", expression="wall", value=4),
            depth=dict(unit="mm", name="d5", expression="travel", value=35),
            inputs_at_feature_start=True, profile_curves=dict(total=1, items=[curve]),
            associated_bodies=dict(total=1, items=[body]), associated_faces=dict(total=0, items=[]),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Brace Rib is 4 mm total and has a 35 mm depth.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["profile_curves"]["items"][0])
        self.assertNotIn("ref", detail["profile_curves"]["items"][0]["sketch"])
        self.assertNotIn("ref", detail["associated_bodies"]["items"][0])

    async def test_draft_timeline_ref_routes_and_redacts_pull_and_associated_geometry(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Mold Draft")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::DraftFeature"
        ref = {"document_id": "a", "entity_token": "draft"}
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Mold Draft", type=kind, health="healthy",
                             message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "draft"}))
        pull = dict(type="ConstructionPlane", name="Pull plane", ref=ref | {"entity_token": "plane"})
        face = dict(index=0, type="BRepFace", name=None, ref=ref | {"entity_token": "face"})
        angle_one = dict(unit="deg", name="d4", expression="slope", value=3)
        angle_two = dict(unit="deg", name="d5", expression="-7 deg", value=-7)
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="DraftFeature", name="Mold Draft",
            component_name="Housing", parametric=True, health="healthy", message=None,
            is_direction_flipped=True, is_tangent_chain=False, pull_reference=pull,
            definition=dict(kind="two_angles", angle_one=angle_one, angle_two=angle_two),
            inputs_at_feature_start=False, inputs=dict(total=None, items=[]),
            associated_bodies=dict(total=0, items=[]), associated_faces=dict(total=1, items=[face]),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Mold Draft uses 3 and -7 degrees.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["pull_reference"])
        self.assertNotIn("ref", detail["associated_faces"]["items"][0])

    async def test_thicken_timeline_ref_routes_and_redacts_associated_geometry(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Wall Thicken")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::ThickenFeature"
        ref = {"document_id": "a", "entity_token": "thicken"}
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Wall Thicken", type=kind, health="healthy",
                             message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "thicken"}))
        face = dict(index=0, type="BRepFace", name=None, ref=ref | {"entity_token": "face"})
        body = dict(index=0, type="BRepBody", name="Wall", ref=ref | {"entity_token": "wall"})
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="ThickenFeature", name="Wall Thicken",
            component_name="Housing", parametric=True, health="healthy", message=None, is_symmetric=True,
            operation="join", is_tangent_chain=True, corner_type="rounded",
            thickness=dict(unit="mm", name="d3", expression="wall", value=4.0),
            inputs_at_feature_start=False, inputs=dict(total=None, items=[]),
            associated_bodies=dict(total=1, items=[body]), associated_faces=dict(total=1, items=[face]),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Wall Thicken is 4 mm per side.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["associated_bodies"]["items"][0])
        self.assertNotIn("ref", detail["associated_faces"]["items"][0])

    async def test_thread_timeline_ref_routes_and_redacts_associated_geometry(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Shaft Thread")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::ThreadFeature"
        ref = {"document_id": "a", "entity_token": "thread"}
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Shaft Thread", type=kind, health="healthy",
                             message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "thread"}))
        face = dict(index=0, type="BRepFace", name=None, ref=ref | {"entity_token": "flank"})
        body = dict(index=0, type="BRepBody", name="Shaft", ref=ref | {"entity_token": "shaft"})
        thread = dict(standard="ISO Metric profile", nominal_size="8.0", designation="M8x1.25", thread_class="6g",
                      right_handed=True, internal=False, tapered=False, pitch_mm=1.25, modeled=True,
                      full_length=True, reference_end=None, length=None, offset=None)
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="ThreadFeature", name="Shaft Thread",
            component_name="Housing", parametric=True, health="healthy", message=None, thread=thread,
            from_tapped_hole=False, inputs_at_feature_start=False, input_cylindrical_faces=dict(total=None, items=[]),
            associated_bodies=dict(total=1, items=[body]), associated_faces=dict(total=1, items=[face]),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Shaft Thread is M8x1.25.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["associated_bodies"]["items"][0])
        self.assertNotIn("ref", detail["associated_faces"]["items"][0])

    async def test_split_body_timeline_ref_routes_and_redacts_original_geometry(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Stock Split")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::SplitBodyFeature"
        ref = {"document_id": "a", "entity_token": "split"}
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Stock Split", type=kind, health="rolled_back",
                             message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "split"}))
        sketch = dict(type="Sketch", name="Splitter sketch", ref=ref | {"entity_token": "sketch"})
        tool = dict(type="SketchLine", name=None, ref=ref | {"entity_token": "line"}, sketch=sketch, is_solid=None)
        stock = dict(index=0, type="BRepBody", name="Stock", ref=ref | {"entity_token": "stock"})
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="SplitBodyFeature", name="Stock Split",
            component_name="Housing", parametric=True, health="rolled_back", message=None, extend_splitting_tool=True,
            inputs_at_feature_start=True, splitting_tool=tool, split_bodies=dict(total=1, items=[stock]),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Stock Split uses Splitter sketch.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["splitting_tool"])
        self.assertNotIn("ref", detail["splitting_tool"]["sketch"])
        self.assertNotIn("ref", detail["split_bodies"]["items"][0])

    async def test_combine_timeline_ref_routes_and_redacts_original_body_refs(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Cutter Combine")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::CombineFeature"
        ref = {"document_id": "a", "entity_token": "combine"}
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Cutter Combine", type=kind, health="rolled_back",
                             message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "combine"}))
        target = dict(type="BRepBody", name="Plate", ref=ref | {"entity_token": "plate"})
        cutter = dict(index=0, type="BRepBody", name="Tool", ref=ref | {"entity_token": "cutter"})
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="CombineFeature", name="Cutter Combine",
            component_name="Housing", parametric=True, health="rolled_back", message=None, operation="cut",
            keep_tools=False, new_component=False, inputs_at_feature_start=True, target_body=target,
            tool_bodies=dict(total=1, items=[cutter]),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Cutter Combine used Cut on Plate.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["target_body"])
        self.assertNotIn("ref", detail["tool_bodies"]["items"][0])

    async def test_loft_timeline_ref_routes_and_redacts_section_refs(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Housing Loft")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::LoftFeature"
        ref = {"document_id": "a", "entity_token": "loft"}
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Housing Loft", type=kind, health="healthy",
                             message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "loft"}))
        sketch = dict(type="Sketch", name="Start", ref=ref | {"entity_token": "sketch"})
        profile = dict(type="Profile", name=None, ref=ref | {"entity_token": "section"}, sketch=sketch)
        condition = dict(kind="direction", weight=None, angle=dict(name="d2", expression="-6 deg", unit="deg", value=-6))
        section = dict(index=0, source=dict(kind="entity", entity=profile), end_condition=condition, edge_alignment=None)
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="LoftFeature", name="Housing Loft",
            component_name="Housing", parametric=True, health="healthy", message=None, operation="new_body", is_solid=True,
            is_closed=False, tangent_edges_merged=True, sections=dict(total=2, items=[section]), guides=dict(total=0, items=[]),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Housing Loft starts at -6 degrees.")
        detail = record["tool_calls"][1]["result"]["sections"]["items"][0]
        self.assertEqual(detail["end_condition"], condition)
        self.assertNotIn("ref", detail["source"]["entity"])
        self.assertNotIn("ref", detail["source"]["entity"]["sketch"])

    async def test_sweep_timeline_ref_routes_and_preserves_distance_with_unavailable_path(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Slot Sweep")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::SweepFeature"
        ref = {"document_id": "a", "entity_token": "sweep"}
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Slot Sweep", type=kind, health="healthy",
                             message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "sweep"}))
        profile = dict(index=0, type="Profile", name=None, ref=ref | {"entity_token": "section"}, sketch=None)
        fraction = dict(name="d2", expression="travel", unit="fraction", value=.6)
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="SweepFeature", name="Slot Sweep",
            component_name="Housing", parametric=True, health="healthy", message=None, operation="cut", is_solid=True,
            mode="single_path", profiles=dict(total=1, items=[profile]), profile_path=None, solid_body=None, path=None,
            guide_rail=None, guide_surfaces=None, guide_extent=None, guide_scaling=None, guide_chain=None,
            guide_direction_flipped=None,
            orientation="perpendicular", aligned_axis=None, twist_axis=None, taper_angle=None, twist_angle=None,
            distance_one=fraction, distance_two=None, guide_distance=None,
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Slot Sweep sweeps 60% of its path.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["profiles"]["items"][0])
        self.assertEqual(detail["distance_one"], fraction)
        self.assertIsNone(detail["path"])

    async def test_mirror_timeline_ref_routes_and_retains_warning_in_run(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Stock Mirror")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::MirrorFeature"
        ref = {"document_id": "a", "entity_token": "mirror"}
        warning = "Could not join, multiple bodies created."
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 1, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Stock Mirror", type=kind, health="warning",
                             message=warning, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "mirror"}))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="MirrorFeature", name="Stock Mirror",
            component_name="Housing", parametric=True, health="warning", message=warning, combine_requested=True,
            plane=dict(type="ConstructionPlane", name="YZ", ref=ref | {"entity_token": "yz"}),
            inputs=dict(total=None, items=[]),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], warning)
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["plane"])
        self.assertIsNone(detail["inputs"]["total"])

    async def test_revolve_timeline_ref_routes_and_redacts_profile_axis_and_target(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Collar revolve")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::RevolveFeature"
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        ref = {"document_id": "a", "entity_token": "revolve"}
        await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Collar", type=kind, health="healthy", message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "revolve"}))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="RevolveFeature", name="Collar",
            component_name="Housing", parametric=True, health="healthy", message=None,
            operation="new_body", is_solid=True, projected_axis=False,
            axis=dict(type="ConstructionAxis", name="Y", ref=ref | {"entity_token": "y"}),
            profiles=dict(total=1, items=[dict(index=0, type="Profile", name=None,
                ref=ref | {"entity_token": "profile"}, sketch=dict(type="Sketch", name="Section",
                ref=ref | {"entity_token": "section"}))]), profile_path=None,
            extent=dict(kind="to_object", target=dict(type="ConstructionPlane",
                name="Stop", ref=ref | {"entity_token": "plane"})),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Collar ends at Stop.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["axis"])
        self.assertNotIn("ref", detail["profiles"]["items"][0]["sketch"])
        self.assertNotIn("ref", detail["extent"]["target"])
        self.assertNotIn("document_id", detail)

    async def test_pattern_inspection_routes_timeline_ref_and_redacts_axis_and_source(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Bolt Pattern")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::CircularPatternFeature"
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        self.assertIn("adsk::fusion::RectangularPatternFeature", command["feature_ref_types"])
        ref = {"document_id": "a", "entity_token": "pattern"}
        await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Bolt Pattern", type=kind, health="rolled_back", message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "pattern"}))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=dict(
            document_id="a", document_name="Housing_A", type="CircularPatternFeature", name="Bolt Pattern",
            component_name="Housing", parametric=True, health="rolled_back", message=None, input_kind="features",
            inputs_at_feature_start=True, inputs=dict(total=1, items=[dict(index=0, type="HoleFeature",
                name="Bolt hole", ref=ref | {"entity_token": "hole"})]), position_count=5, suppressed_position_count=1,
            quantity=dict(name="d3", expression="5", value=5, unit="count"),
            total_angle=dict(name="d4", expression="360 deg", value=360, unit="deg"), symmetric=False,
            axis=dict(type="ConstructionAxis", name="Z", ref=ref | {"entity_token": "z"}),
        ))
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Bolt Pattern has 5 positions across 360 degrees.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["axis"])
        self.assertNotIn("ref", detail["inputs"]["items"][0])
        self.assertNotIn("document_id", detail)

    async def test_shell_inspection_routes_timeline_ref_and_redacts_original_inputs(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Housing Shell")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::ShellFeature"
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        ref = {"document_id": "a", "entity_token": "shell-token"}
        await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Housing Shell", type=kind, health="rolled_back", message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "shell-token"}))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_id": "a", "document_name": "Housing_A", "type": "ShellFeature", "name": "Housing Shell",
            "component_name": "Housing", "parametric": True, "health": "rolled_back", "message": None,
            "shell_type": "sharp", "is_tangent_chain": True, "inside_thickness": {
                "name": "d4", "expression": "wallThickness", "value": 2.5, "unit": "mm"}, "outside_thickness": None,
            "inputs_at_feature_start": True, "inputs": dict(total=1, items=[{
                "index": 0, "type": "BRepBody", "name": "Housing stock", "ref": ref | {"entity_token": "stock"}}]),
            "generated_faces": dict(total=0, items=[]),
        })
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Housing Shell is set to 2.5 mm inward.")
        detail = record["tool_calls"][1]["result"]
        self.assertEqual(detail["inputs"]["items"], [dict(index=0, type="BRepBody", name="Housing stock")])
        self.assertNotIn("document_id", detail)

    async def test_chamfer_inspection_routes_timeline_ref_and_redacts_original_geometry(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect the Edge Bevel chamfer")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::ChamferFeature"
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        ref = {"document_id": "a", "entity_token": "chamfer-token"}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Edge Bevel", type=kind, health="rolled_back", message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "chamfer-token"}))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_id": "a", "document_name": "Housing_A", "type": "ChamferFeature", "name": "Edge Bevel",
            "component_name": "Housing", "parametric": True, "health": "rolled_back", "message": None,
            "corner_type": "miter", "inputs_at_feature_start": True,
            "edge_sets": dict(total=1, items=[dict(index=0, kind="distance_and_angle", is_tangent_chain=False,
                is_flipped=True, distance=dict(name="d1", value=2, unit="mm", expression="2 mm"),
                angle=dict(name="d2", value=35, unit="deg", expression="35 deg"),
                inputs=dict(total=1, items=[dict(index=0, type="BRepEdge", name=None, role="edge",
                                                ref=ref | {"entity_token": "original-edge"})]))]),
            "generated_faces": dict(total=0, items=[]),
        })
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Edge Bevel uses 2 mm at 35 degrees.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["edge_sets"]["items"][0]["inputs"]["items"][0])
        self.assertNotIn("document_id", detail)

    async def test_hole_inspection_routes_exact_timeline_reference_and_redacts_the_stop_object(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "where does Spot Drill stop")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        kind = "adsk::fusion::HoleFeature"
        self.assertEqual((command["tool"], command["target_document_id"]), ("list_timeline", "a"))
        self.assertIn(kind, command["feature_ref_types"])
        ref = {"document_id": "a", "entity_token": "spot-drill"}
        await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "timeline_status": "available", "total": 1,
            "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0, "next_offset": None,
            "entries": [dict(index=0, group_index=None, name="Spot Drill", type=kind, health="healthy", message=None, ref=ref)],
        })
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("inspect_feature", "a", {"entity_token": "spot-drill"}))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result={
            "document_id": "a", "document_name": "Housing_A", "type": "HoleFeature", "name": "Spot Drill",
            "component_name": "Housing", "parametric": True, "health": "healthy", "message": None,
            "hole_kind": "simple", "tap_kind": "simple", "tip_angle": None, "counterbore": None,
            "countersink": None, "thread": None, "position_definition": None,
            "diameter_parameter": {"name": "d4", "expression": "6 mm", "value": 6, "unit": "mm"},
            "extent": {"kind": "to_object", "match_shape": False, "target": {
                "type": "ConstructionPlane", "name": "Drill stop", "ref": ref | {"entity_token": "stop"}}},
        })
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Spot Drill stops at Drill stop.")
        detail = record["tool_calls"][1]["result"]
        self.assertNotIn("ref", detail["extent"]["target"])
        self.assertNotIn("document_id", detail)

    async def test_sketch_pages_keep_the_filter_and_original_document(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "which sketches are underconstrained")
        run = turn["run_id"]
        page = {"document_name": "Housing_A", "filter": "underconstrained", "total": 4,
                "counts": dict(fully_constrained=0, underconstrained=2, empty=1, deferred=1, inactive=0, unverified=0),
                "timeline_status": "at_end", "unreadable_components": 0, "unreadable_sketches": 0}
        row = {"name": "Profile", "component_name": "Housing", "constraint_status": "underconstrained",
               "health": "healthy", "message": None, "metadata_truncated": False}
        for offset, name in enumerate(("Profile", "Layout")):
            call = json.loads(await asyncio.wait_for(ws.recv(), 4))
            self.assertEqual((call["tool"], call["target_document_id"], call["arguments"]),
                             ("list_sketches", "a", {"filter": "underconstrained", "offset": offset}))
            if offset == 0:
                await self.snapshot(ws, "b")
            await self.send(ws, "tool_result", run_id=run, tool_call_id=call["tool_call_id"],
                            result={**page, "entries": [row | {"name": name}], "next_offset": 1 if offset == 0 else None})
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Housing_A: 2 underconstrained sketches.")
        self.assertEqual([c["arguments"] for c in record["tool_calls"]],
                         [{"filter": "underconstrained", "offset": 0}, {"filter": "underconstrained", "offset": 1}])

    async def test_sketch_detail_uses_inventory_reference_after_a_tab_switch(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "what constrains sketch Layout")
        run = turn["run_id"]
        inventory = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((inventory["tool"], inventory["target_document_id"]), ("list_sketches", "a"))
        self.assertIs(inventory["include_sketch_refs"], True)
        sketch = {"name": "Layout", "component_name": "Housing", "constraint_status": "underconstrained",
                  "health": "healthy", "message": None, "metadata_truncated": False}
        ref = {"document_id": "a", "entity_token": "layout-token"}
        await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=inventory["tool_call_id"], result={
            "document_name": "Housing_A", "filter": "all", "total": 1, "timeline_status": "at_end",
            "counts": dict(fully_constrained=0, underconstrained=1, inactive=0, empty=0, deferred=0, unverified=0),
            "unreadable_components": 0, "unreadable_sketches": 0, "entries": [sketch | {"ref": ref}], "next_offset": None,
        })
        for offset in range(2):
            call = json.loads(await asyncio.wait_for(ws.recv(), 4))
            self.assertEqual((call["tool"], call["target_document_id"], call["arguments"]),
                             ("list_sketch_entities", "a", {"entity_token": "layout-token", "filter": "all",
                                                            "offset": offset, "include_relationships": True}))
            relationships = {"constraints": {"total": 0, "items": []}, "dimensions": {"total": 1, "items": [
                dict(type="SketchLinearDimension", value=20, unit="mm", driving=False, parameter_name="d2",
                     expression="20 mm", metadata_omitted=False)]}, "shared": False}
            await self.send(ws, "tool_result", run_id=run, tool_call_id=call["tool_call_id"], result={
                "document_id": "a", "document_name": "Housing_A", "coordinate_frame": "sketch_local", "sketch": sketch,
                "filter": "all", "counts": dict(fully_constrained=0, underconstrained=2, unverified=0),
                "total": 2, "text_count": 0, "compute_deferred": False, "unavailable_collections": [], "unreadable_entities": 0,
                "entries": [dict(index=offset + 1, kind="point", type="SketchPoint", constraint_status="underconstrained",
                                 fixed=False, linked=False, reference=False, position_mm=[10 + offset * 20, 20, 0],
                                 relationships=relationships)],
                "next_offset": 1 if offset == 0 else None,
            })
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Layout: 2 underconstrained entities.")
        self.assertNotIn("ref", record["tool_calls"][0]["result"]["entries"][0])
        for call in record["tool_calls"][1:]:
            self.assertNotIn("sketch_ref", call["arguments"])
            self.assertNotIn("document_id", call["result"])
            self.assertFalse(call["result"]["entries"][0]["relationships"]["dimensions"]["items"][0]["driving"])

    async def test_component_link_report_dispatches_default_filter_on_the_original_document(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "which links have newer versions")
        run = turn["run_id"]
        page = {"document_name": "Assembly", "filter": "attention", "total_links": 3,
                "matching": 2, "unreadable_occurrences": 0, "fusion_online": True}
        row = {"occurrence_path": "Wide:1", "source_name": "Part", "configuration": "Wide",
               "linked_version": 1, "latest_version": 2, "source_status": "newer",
               "fusion_out_of_date": False, "metadata_omitted": False}
        nested = row | {"occurrence_path": "Sub:1+Wide:1", "fusion_out_of_date": None}
        for offset, entry in enumerate((row, nested)):
            cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
            self.assertEqual((cmd["tool"], cmd["target_document_id"], cmd["arguments"]),
                             ("list_component_links", "a", {"filter": "attention", "offset": offset}))
            if offset == 0:
                await self.snapshot(ws, "b")
            await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"],
                            result={**page, "entries": [entry], "next_offset": 1 if offset == 0 else None})
        result = await self.state(run, "completed")
        self.assertEqual(result["answer"], "2 links need attention in Assembly.")
        self.assertEqual([tool["result"]["entries"][0] for tool in result["tool_calls"]], [row, nested])
        self.assertEqual([tool["arguments"] for tool in result["tool_calls"]],
                         [{"filter": "attention", "offset": 0}, {"filter": "attention", "offset": 1}])

    async def test_closed_summary_target_cancels_and_releases_adapter(self):
        ws, _, adapter = await self.connect_design()
        ids = await self.dispatch_summary(ws, adapter)
        await self.send(ws, "tool_result", **ids, error="document_closed")
        record = await self.state(ids["run_id"], "canceled")
        self.assertEqual(record["error"], 'Run canceled because “Housing_A” was closed.')
        self.assertEqual([c["status"] for c in record["tool_calls"]], ["completed", "failed"])
        self.assertNotIn("active_run_id", (await self.get())[0])

    async def test_unavailable_summary_target_does_not_cancel_as_closed(self):
        ws, _, adapter = await self.connect_design()
        ids = await self.dispatch_summary(ws, adapter)
        await self.send(ws, "tool_result", **ids, error="document_unavailable")
        record = await self.state(ids["run_id"], "completed")
        self.assertIn("not_started: Fusion could not verify the target tab", record["answer"])
        self.assertEqual([call["status"] for call in record["tool_calls"]], ["completed", "failed"])

    async def test_summary_keeps_full_refs_in_store_and_internal_ids_out_of_pilot(self):
        ws, _, adapter = await self.connect_design()
        ids = await self.dispatch_summary(ws, adapter)
        ref = {"document_id": "a", "entity_token": "opaque-token"}
        result = {"name": "Housing_A", "length_unit": "mm", "groups": [
            {"parent_path": None, "component_name": "Bolt", "count": 1, "placements": [{"path": "Bolt:1", "ref": ref}]}],
            "bodies": [{"parent_path": None, "name": "Case", "kind": "solid", "ref": ref}],
            "omitted_bodies": 0, "omitted_groups": 0, "omitted_placements": 0}
        await self.send(ws, "tool_result", **ids, result=result)
        record = await self.state(ids["run_id"], "completed")
        self.assertEqual(record["answer"], "Housing_A: 1 groups, 1 bodies, mm.")
        call = record["tool_calls"][-1]
        self.assertEqual(call["arguments"], {})
        self.assertNotIn("entity_token", json.dumps(call))
        stored = await self.app.state.store.pool.fetchrow(
            "SELECT arguments, result FROM tool_calls WHERE tool_call_id=$1", ids["tool_call_id"])
        self.assertEqual(stored["result"], result)
        self.assertEqual(stored["arguments"], {"target_document_id": "a"})

    async def test_saved_summary_and_relationship_refs_round_trip_and_stay_internal(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect saved pulley")
        run = turn["run_id"]
        entry = {"kind": "design", "name": "Pulley", "path": "Library/Pulley",
                 "file_id": "pulley", "version": 2, "version_id": "pulley-v2"}
        catalogue = {"entries": [entry], "next_offset": None, "unreadable_collections": 0,
                     "folder_id": "root", "project": "Library", "project_id": "library"}
        body = {"file_id": "pulley", "entity_token": "body"}
        face = {"file_id": "pulley", "entity_token": "face"}
        summary = {"name": "Pulley", "length_unit": "mm", "groups": [],
                   "bodies": [{"name": "Hub", "kind": "solid", "parent_path": None, "ref": body}],
                   "omitted_bodies": 0, "omitted_groups": 0, "omitted_placements": 0}
        inspection = {"document_name": "Pulley", "type": "BRepBody", "label": "Hub", "assembly_path": None,
                      "coordinate_frame": "design_root", "properties": {}, "unavailable": [],
                      "relationships": {"faces": {"items": [{"label": None, "ref": face}], "total": 1, "omitted": 0}}}
        calls = [
            ("search_designs", {"query": "pulley", "project": None, "offset": 0}, catalogue),
            ("get_design_summary", {"file_id": "pulley"}, summary),
            ("inspect_entity", body, inspection),
            ("inspect_entity", face, inspection | {"type": "BRepFace", "relationships": {}}),
        ]
        for tool, arguments, result in calls:
            cmd = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual((cmd["tool"], cmd["arguments"]), (tool, arguments))
            self.assertNotIn("target_document_id", cmd)
            await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)
        trace = await self.state(run, "completed")
        self.assertEqual(trace["answer"], "Pulley: inspected BRepFace.")
        self.assertNotIn("file_id", json.dumps(trace["tool_calls"][1:]))
        self.assertNotIn("entity_token", json.dumps(trace["tool_calls"][1:]))
        stored = await self.app.state.store.pool.fetchrow(
            "SELECT arguments, result FROM tool_calls WHERE run_id=$1 AND name='get_design_summary'", run)
        self.assertEqual(stored["arguments"], {"target_document_id": None, "file_id": "pulley"})
        self.assertEqual(stored["result"], summary)

    async def test_open_saved_design_returns_a_target_for_explicit_followup_without_a_starting_tab(self):
        ws, _, adapter = await self.connect_design()
        await self.send(ws, "documents", documents=[], active_document_id=None)
        _, turn = await self.submit(adapter, "open and summarize the saved pulley")
        run = turn["run_id"]
        search = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual(search["tool"], "search_designs")
        entry = {"kind": "design", "name": "Pulley", "path": "Library/Pulley",
                 "file_id": "saved-id", "version": 2, "version_id": "pulley-v2"}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=search["tool_call_id"],
                        result={"entries": [entry], "next_offset": None, "unreadable_collections": 0,
                                "folder_id": "root", "project": "Library", "project_id": "library"})
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual((command["tool"], command["arguments"]), ("open_saved_design", {"file_id": "saved-id"}))
        self.assertNotIn("target_document_id", command)
        opened = {"status": "opened", "file_id": "saved-id", "document_id": "new-tab", "document_name": "Pulley",
                  "version": 2, "is_modified": False}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=opened)
        followup = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual((followup["tool"], followup["target_document_id"]), ("get_design_summary", "new-tab"))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=followup["tool_call_id"],
                        result={"name": "Pulley", "length_unit": "mm", "groups": [], "bodies": [],
                                "omitted_bodies": 0, "omitted_groups": 0, "omitted_placements": 0})
        trace = await self.state(run, "completed")
        self.assertEqual(trace["answer"], "Pulley: 0 groups, 0 bodies, mm.")
        call = trace["tool_calls"][1]
        self.assertEqual(call["arguments"], {})
        self.assertEqual(call["result"], {"status": "opened", "document_name": "Pulley",
                                          "version": 2, "is_modified": False})

    async def test_configuration_discovery_pins_pages_and_keeps_row_ids_internal(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "list pulley configurations")
        run = turn["run_id"]
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual(cmd["tool"], "search_designs")
        entry = {"kind": "design", "name": "Pulley", "path": "Library/Pulley", "file_id": "pulley",
                 "version": 2, "version_id": "pulley-v2"}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"],
                        result={"entries": [entry], "next_offset": None, "unreadable_collections": 0,
                                "folder_id": "root", "project": "Library", "project_id": "library"})
        for offset, (name, identity, next_offset, expected) in enumerate(
                (("20 mm", "row-a", 1, None), ("40 mm", "row-b", None, "pulley-v3"))):
            cmd = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual((cmd["tool"], cmd["arguments"]), ("list_design_configurations", {
                "file_id": "pulley", "offset": offset, "expected_version_id": expected}))
            self.assertNotIn("target_document_id", cmd)
            await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"],
                            result={"file_id": "pulley", "name": "Pulley", "version": 3, "version_id": "pulley-v3",
                                    "configured": True, "total": 2, "next_offset": next_offset,
                                    "configurations": [{"name": name, "row_id": identity}]})
        trace = await self.state(run, "completed")
        self.assertEqual(trace["answer"], "Pulley has 2 configurations.")
        rejected = trace["tool_calls"][1]
        self.assertEqual(rejected["status"], "failed")
        self.assertIn("Start configuration discovery at offset 0", rejected["error"])
        configuration_calls = trace["tool_calls"][2:]
        self.assertEqual([c["result"]["configurations"] for c in configuration_calls],
                         [[{"name": "20 mm"}], [{"name": "40 mm"}]])
        for field in ("row_id", "file_id", "version_id", "expected_version_id"):
            self.assertNotIn(field, json.dumps(configuration_calls))
        stored = await self.app.state.store.pool.fetchrow(
            "SELECT result FROM tool_calls WHERE run_id=$1 AND name='list_design_configurations' AND arguments->>'offset'='1'", run)
        self.assertEqual(stored["result"]["configurations"], [{"name": "40 mm", "row_id": "row-b"}])

    async def test_component_visibility_dispatches_exact_placement_and_validates_readback(self):
        ws, _, adapter = await self.connect_design()
        ref = {"document_id": "a", "entity_token": "private-occurrence"}
        for visible, light_readback, effective, confirmed in (
            (False, False, False, True), (True, True, False, True),
            (True, False, False, False), (False, False, True, False),
        ):
            with self.subTest(requested=visible, light=light_readback, effective=effective):
                prompt = "show the selected component" if visible else "hide the selected component"
                _, turn = await self.submit(adapter, prompt)
                run = turn["run_id"]
                selection = json.loads(await asyncio.wait_for(ws.recv(), 5))
                self.assertEqual(selection["tool"], "get_selection")
                await self.send(ws, "tool_result", run_id=run, tool_call_id=selection["tool_call_id"],
                                result={"document_id": "a", "document_name": "Assembly", "total": 1, "omitted": 0,
                                        "items": [{"label": "Cover:1", "type": "Occurrence", "ref": ref}]})
                command = json.loads(await asyncio.wait_for(ws.recv(), 5))
                self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]), (
                    "set_component_visibility", "a", {"entity_token": "private-occurrence", "visible": visible}))
                await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                                result={"status": "changed", "occurrence_path": "Cover:1",
                                        "light_bulb_on": light_readback, "visible": effective})
                trace = await self.state(run, "completed" if confirmed else "failed")
                self.assertNotIn("private-occurrence", json.dumps(trace))
                if not confirmed:
                    self.assertIn("Inspect the assembly before retrying", trace["error"])
                    self.assertEqual(trace["tool_calls"][-1]["status"], "unknown")
                else:
                    self.assertEqual(trace["answer"], "Cover:1 is hidden.")

    async def test_component_isolation_exits_without_requiring_a_selection(self):
        ws, _, adapter = await self.connect_design()
        ref = {"document_id": "a", "entity_token": "private-occurrence"}
        path = "Cover:1+Fastener:1"
        for enter, expected in ((True, "isolated"), (True, "already_isolated"), (False, "exited"),
                                (False, "not_isolated"), (False, "isolated")):
            with self.subTest(enter=enter, expected=expected):
                _, turn = await self.submit(adapter, "isolate the selected component" if enter else "exit isolation")
                run = turn["run_id"]
                if enter:
                    selection = json.loads(await asyncio.wait_for(ws.recv(), 5))
                    self.assertEqual(selection["tool"], "get_selection")
                    await self.send(ws, "tool_result", run_id=run, tool_call_id=selection["tool_call_id"],
                                    result={"document_id": "a", "document_name": "Assembly", "total": 1, "omitted": 0,
                                            "items": [{"label": path, "type": "Occurrence", "ref": ref}]})
                command = json.loads(await asyncio.wait_for(ws.recv(), 5))
                self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]), (
                    "set_component_isolation", "a", {"entity_token": "private-occurrence" if enter else None}))
                await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                                result={"status": expected, "occurrence_path": None if expected == "not_isolated" else path})
                uncertain = not enter and expected == "isolated"
                result = await self.state(run, "failed" if uncertain else "completed")
                self.assertNotIn("private-occurrence", json.dumps(result))
                self.assertEqual(len(result["tool_calls"]), 2 if enter else 1)
                if uncertain:
                    self.assertEqual(result["tool_calls"][-1]["status"], "unknown")
                else:
                    self.assertEqual(result["answer"], {"isolated": f"Isolated {path}.", "exited": "Exited isolation.",
                                                        "already_isolated": f"{path} is already isolated.",
                                                        "not_isolated": "No component placement is isolated."}[expected])

    async def test_body_material_previews_all_placements_before_confirmed_assignment(self):
        ws, _, adapter = await self.connect_design()
        ref = {"document_id": "a", "entity_token": "private-body"}
        material_ref = {"library_id": "private-library", "material_id": "private-material"}
        material = material_ref | {"library_name": "Fusion Materials", "material_name": "Aluminum 6061", "exact": True}
        change_id = "b" * 64
        plan = material_ref | {"status": "preview", "document_name": "Assembly", "body_name": "Bracket",
                               "material_name": "Aluminum 6061", "previous_material_name": "Steel",
                               "library_name": "Fusion Materials", "affected_placements": ["Bracket:1", "Bracket:2"],
                               "previous_mass_kg": 0.00785, "mass_kg": 0.00785, "change_id": change_id}
        conversation = None
        for apply in (False, True):
            prompt = "yes, assign it to both placements" if apply else "assign the selected body to Aluminum 6061"
            _, turn = await self.submit(adapter, prompt, conversation)
            run, conversation = turn["run_id"], turn["conversation_id"]
            selection = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual(selection["tool"], "get_selection")
            await self.send(ws, "tool_result", run_id=run, tool_call_id=selection["tool_call_id"],
                            result={"document_id": "a", "document_name": "Assembly", "total": 1, "omitted": 0,
                                    "items": [{"label": "Bracket", "type": "BRepBody", "ref": ref}]})
            search = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual(search["tool"], "search_materials")
            self.assertNotIn("target_document_id", search)
            await self.send(ws, "tool_result", run_id=run, tool_call_id=search["tool_call_id"],
                            result={"entries": [material], "total": 1, "unreadable": 0, "next_offset": None})
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]), (
                "set_body_material", "a", material_ref | {"entity_token": "private-body",
                                                         "expected_change_id": change_id if apply else None}))
            outcome = plan | {"status": "assigned", "mass_kg": 0.0027} if apply else plan
            await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=outcome)
            trace = await self.state(run, "completed")
            self.assertEqual(trace["answer"], "Aluminum 6061, 0.0027 kg per body." if apply else
                             "Apply to Bracket:1, Bracket:2?")
            self.assertNotIn("private-", json.dumps(trace))
            self.assertNotIn(change_id, json.dumps(trace))

    async def test_component_link_update_preview_then_confirm_across_turns(self):
        ws, _, adapter = await self.connect_design()
        update_id = "a" * 64
        plan = {"status": "preview", "document_name": "Assembly", "source_name": "Block", "configuration": "Narrow",
                "from_version": 1, "to_version": 2, "affected_placements": ["Block:1", "Block:2"],
                "update_id": update_id}
        ref = {"document_id": "a", "entity_token": "private-occurrence"}
        conversation = None
        for confirmed in (False, True):
            prompt = "yes, update both copies" if confirmed else "update the selected link"
            _, turn = await self.submit(adapter, prompt, conversation)
            run, conversation = turn["run_id"], turn["conversation_id"]
            selection = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual(selection["tool"], "get_selection")
            await self.send(ws, "tool_result", run_id=run, tool_call_id=selection["tool_call_id"],
                            result={"document_id": "a", "document_name": "Assembly", "total": 1, "omitted": 0,
                                    "items": [{"label": "Block:1", "type": "Occurrence", "ref": ref}]})
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]), (
                "update_component_link", "a", {"entity_token": "private-occurrence",
                                               "expected_update_id": update_id if confirmed else None}))
            outcome = plan if not confirmed else plan | {
                "status": "updated", "recompute_verified": True, "moved_placements": ["Block:2"], "omitted_moved_placements": 0,
                "issues": [], "omitted_issues": 0,
            }
            await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=outcome)
            trace = await self.state(run, "completed")
            self.assertEqual(trace["answer"], "Updated to v2. Moved: Block:2" if confirmed else
                             "Update together: Block:1, Block:2?")
            self.assertEqual([call["name"] for call in trace["tool_calls"]], ["get_selection", "update_component_link"])
            self.assertNotIn(update_id, json.dumps(trace))
            self.assertNotIn("private-occurrence", json.dumps(trace))
            self.assertEqual(await self.app.state.store.pool.fetchval(
                "SELECT result FROM tool_calls WHERE tool_call_id=$1", command["tool_call_id"]), outcome)

    async def dispatch_configuration_switch(self):
        ws, identity, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "switch selected component to 40 mm")
        run = turn["run_id"]
        selection = {"document_id": "a", "entity_token": "private-occurrence"}
        cases = [
            ("get_selection", {}, {"document_id": "a", "document_name": "Assembly", "total": 1, "omitted": 0,
                                   "items": [{"label": "Block:1", "type": "Occurrence", "ref": selection}]}),
            ("inspect_entity", {"entity_token": "private-occurrence"},
             {"type": "adsk::fusion::Occurrence", "document_name": "Assembly", "label": "Block:1",
              "assembly_path": "Block:1", "coordinate_frame": "design_root", "unavailable": [], "relationships": {},
              "properties": {"configured_occurrence": True, "configuration_name": "20 mm",
                             "configuration_source_file_id": "private-source", "configuration_source_name": "Block",
                             "configuration_source_version_id": "private-version"}}),
            ("list_design_configurations", {"file_id": "private-source", "offset": 0, "expected_version_id": None},
             {"file_id": "private-source", "version_id": "private-version", "version": 2, "name": "Block",
              "configured": True, "total": 2, "next_offset": None,
              "configurations": [{"name": "20 mm", "row_id": "private-small"}, {"name": "40 mm", "row_id": "private-wide"}]}),
        ]
        for tool, arguments, result in cases:
            cmd = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual((cmd["tool"], cmd["arguments"]), (tool, arguments))
            self.assertEqual(cmd.get("target_document_id"), "a" if tool == "inspect_entity" else None)
            await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)
        edit = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual((edit["tool"], edit["target_document_id"], edit["arguments"]), (
            "switch_component_configuration", "a", {"entity_token": "private-occurrence", "file_id": "private-source",
                                                      "version_id": "private-version", "row_id": "private-wide"}))
        return ws, identity, {"run_id": run, "tool_call_id": edit["tool_call_id"]}

    async def test_switch_configuration_uses_occurrence_source_and_redacts_references(self):
        ws, _, ids = await self.dispatch_configuration_switch()
        result = {"status": "switched", "occurrence_path": "Block:1", "previous_configuration": "20 mm",
                  "configuration": "40 mm", "siblings_verified": 1, "file_id": "private-source",
                  "version_id": "private-version", "row_id": "private-wide"}
        await self.send(ws, "tool_result", **ids, result=result)
        trace = await self.state(ids["run_id"], "completed")
        self.assertEqual(trace["answer"], "Block:1 is configured as 40 mm.")
        self.assertNotIn("private-", json.dumps(trace))
        self.assertEqual(await self.app.state.store.pool.fetchval(
            "SELECT result FROM tool_calls WHERE tool_call_id=$1", ids["tool_call_id"]), result)

    async def test_unverified_configuration_switch_stops_the_run(self):
        ws, _, ids = await self.dispatch_configuration_switch()
        await self.send(ws, "tool_result", **ids, error="Sibling pose changed")
        trace = await self.state(ids["run_id"], "failed")
        self.assertIn("Inspect the assembly before retrying", trace["error"])
        self.assertEqual(trace["tool_calls"][-1]["status"], "unknown")

    async def test_selection_to_summary_across_a_tab_switch(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "summarize the selected design")
        run = turn["run_id"]
        call = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(call["tool"], "get_selection")
        self.assertEqual(call["arguments"], {})
        self.assertNotIn("target_document_id", call)
        await self.snapshot(ws, "b")
        item = {"type": "BRepFace", "label": None, "ref": {"document_id": "b", "entity_token": "face-token"}}
        result = {"document_id": "b", "document_name": "Gear", "total": 1, "omitted": 0, "items": [item]}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=call["tool_call_id"], result=result)
        summary = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((summary["tool"], summary["target_document_id"]), ("get_design_summary", "b"))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=summary["tool_call_id"],
                        result={"name": "Gear", "length_unit": "mm", "bodies": [], "groups": [],
                                "omitted_groups": 0, "omitted_bodies": 0, "omitted_placements": 0})
        record = await self.state(run, "completed")
        public = record["tool_calls"][0]["result"]
        self.assertEqual(public, {"document_name": "Gear", "total": 1, "omitted": 0,
                                  "items": [{"type": "BRepFace", "label": None}]})
        stored = await self.app.state.store.pool.fetchval(
            "SELECT result FROM tool_calls WHERE tool_call_id=$1", call["tool_call_id"])
        self.assertEqual(stored, result)

    async def test_malformed_inventory_fails_the_call_and_releases_adapter(self):
        ws, _, adapter = await self.connect_design()
        _, first = await self.submit(adapter, "list open designs")
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
        await self.send(ws, "tool_result", run_id=first["run_id"], tool_call_id=cmd["tool_call_id"],
                        result={"active_document_id": "closed", "documents": []})
        failed = await self.state(first["run_id"], "completed")
        self.assertEqual(failed["answer"], "read_failed: invalid_tool_result")
        trace = await inspect_trace(Namespace(run_id=first["run_id"], full=True))
        self.assertEqual(trace["adapter_messages"][-1]["payload"]["result"],
                         {"active_document_id": "closed", "documents": []})
        recovery_input = json.loads(trace["provider_attempts"][-1]["request_body"])["input"][-1]
        self.assertEqual(json.loads(recovery_input["output"])["error"], "invalid_tool_result")
        self.assertEqual(failed["tool_calls"][0]["status"], "failed")
        self.assertNotIn("active_run_id", (await self.get())[0])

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

    async def test_conversation_search_matches_saved_titles_beyond_recents(self):
        await self.app.state.store.pool.execute("""
            INSERT INTO runs (run_id, conversation_id, adapter_session_id, prompt, status, created_at, updated_at)
            VALUES ('older', 'older', 'test', E'Gear\\n Rack 100%_A', 'completed', now()-interval '3 days', now()-interval '3 days'),
                   ('other', 'other', 'test', 'Gear rack 100xxA', 'completed', now()-interval '2 days', now()-interval '2 days'),
                   ('newer', 'newer', 'test', 'Gear\u00a0rack 100%_B', 'completed', now()-interval '1 day', now()-interval '1 day'),
                   ('followup', 'newer', 'test', 'Unique follow-up', 'completed', now(), now());
            INSERT INTO runs (run_id, conversation_id, adapter_session_id, prompt, status)
            SELECT 'recent-'||i, 'recent-'||i, 'test', 'Recent chat '||i, 'completed'
            FROM generate_series(1, 102) AS i;
        """)

        async def search(query):
            def send():
                req = Request("http://" + self.address + "/conversations/search",
                              data=json.dumps({"query": query}).encode(), headers={"Content-Type": "application/json"})
                with urlopen(req, timeout=3) as response:
                    return json.load(response)
            return await asyncio.to_thread(send)

        recent = await self.get("/conversations")
        self.assertEqual(len(recent), 100)
        self.assertNotIn("older", [row["conversation_id"] for row in recent])
        matches = await search("  GeaR\u202f  RacK 100%_ ")
        self.assertEqual([(row["conversation_id"], row["last_run_id"]) for row in matches],
                         [("newer", "followup"), ("older", "older")])
        self.assertEqual(len(await search("recent chat")), 100)
        self.assertEqual(await search("unique follow-up"), [])
        self.assertEqual(await search(" \t "), recent)
        for invalid_query in ("gear\x00", "\ud800", "x" * 161):
            with self.subTest(query=repr(invalid_query)), self.assertRaises(HTTPError) as invalid:
                await search(invalid_query)
            self.assertEqual(invalid.exception.code, 422)

    async def test_conversation_reservations_across_adapters(self):
        store = self.app.state.store
        first = await store.reserve("one", None, "first")
        self.assertIsNone(await store.reserve("two", None, "overlap", first))
        await store.run_state(first, "completed", answer="first answer")
        next_run = await store.reserve("two", None, "next", first)
        self.assertEqual((await store.get(next_run))["conversation_id"], first)

    async def test_fork_has_independent_history_attachments_and_a_live_next_run(self):
        ws, _, adapter = await self.connect_design()
        store = self.app.state.store
        with BytesIO() as buffer:
            Image.new("RGB", (8, 5), "blue").save(buffer, format="PNG")
            screenshot = buffer.getvalue()
        image = {"name": "housing.png", "media_type": "image/png",
                 "data": base64.b64encode(screenshot).decode("ascii")}

        async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
            response = await client.post("/runs", json={"adapter_session_id": adapter,
                "prompt": "What design is active?", "mode": "plan", "images": [image]})
            self.assertEqual(response.status_code, 202, response.text)
            source = response.json()["conversation_id"]
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            await self.send(ws, "tool_result", run_id=source, tool_call_id=command["tool_call_id"],
                            result={"name": "Original housing"})
            first = await self.state(source, "completed")
            code, second = await self.submit(adapter, "untagged stream fixture", source)
            self.assertEqual(code, 202)
            last = await self.state(second["run_id"], "completed")
            code, third = await self.submit(adapter, "open clarification fixture", source)
            self.assertEqual(code, 202)
            live = third["run_id"]
            self.assertEqual(await store.rename_conversation(source, "Housing review"), "Housing review")
            pending = await client.post("/runs", json={"adapter_session_id": adapter, "conversation_id": source,
                "queue_after_run_id": live, "prompt": "Queued in the original chat"})
            self.assertEqual(pending.status_code, 202)

            route = f"/conversations/{source}/fork/"
            self.assertEqual((await client.post(route + live)).status_code, 409)
            self.assertEqual((await client.post(f"/conversations/other/fork/{source}")).status_code, 404)
            response = await client.post(route + last["run_id"])
            self.assertEqual(response.status_code, 201, response.text)
            fork = response.json()["conversation_id"]
            copied = await self.get(f"/conversations/{fork}")
            self.assertEqual([turn["answer"] for turn in copied], [first["answer"], last["answer"]])
            self.assertEqual([turn["response_model"] for turn in copied], [first["response_model"], last["response_model"]])
            self.assertEqual([turn["requested_mode"] for turn in copied], ["plan", "default"])
            self.assertEqual(copied[0]["conversation_title"], "Housing review (branch)")
            self.assertEqual(copied[0]["run_id"], fork)
            self.assertNotEqual(copied[1]["run_id"], last["run_id"])
            original_tool = first["tool_calls"][0]
            tool = copied[0]["tool_calls"][0]
            self.assertEqual((tool["name"], tool["result"]), (original_tool["name"], original_tool["result"]))
            self.assertNotEqual(tool["tool_call_id"], original_tool["tool_call_id"])
            copied_image = copied[0]["images"][0]
            self.assertNotEqual(copied_image["image_id"], first["images"][0]["image_id"])
            download = await client.get(f"/runs/{fork}/images/{copied_image['image_id']}")
            self.assertEqual(download.content, screenshot)
            self.assertEqual(len((await self.get("/conversations/sidebar?current_id=" + source))["current_queue"]), 1)
            self.assertNotIn("current_queue", await self.get("/conversations/sidebar?current_id=" + fork))
            self.assertEqual(len(await self.get(f"/conversations/{source}")), 3)
            self.assertEqual((await self.get("/adapters"))[0]["active_run_id"], live)

            self.assertEqual(await self.cancel(live), "canceled")
            await self.snapshot(ws, "b")
            await self.wait_for(lambda: self.app.state.adapter_sessions[adapter].snapshot.active_document_id == "b")
            code, later = await self.submit(adapter, "recall the first image", fork)
            self.assertEqual(code, 202)
            continued = await self.state(later["run_id"], "completed")
            self.assertEqual(continued["answer"], "Earlier image loaded.")
            evidence = await store.pool.fetchrow("SELECT starting_document_id FROM runs WHERE run_id=$1", later["run_id"])
            self.assertEqual(evidence["starting_document_id"], "b")
            again = await client.post(f"/conversations/{fork}/fork/{copied[0]['run_id']}")
            self.assertEqual(again.status_code, 201)
            nested, = await self.get("/conversations/" + again.json()["conversation_id"])
            self.assertEqual(nested["response_model"], first["response_model"])

    async def test_image_attachment_is_stored_replayed_and_retrievable(self):
        _, _, adapter = await self.connect_design()
        store = self.app.state.store
        with BytesIO() as buffer:
            Image.new("RGB", (8, 5), "blue").save(buffer, format="PNG")
            screenshot = buffer.getvalue()
        encoded = base64.b64encode(screenshot).decode("ascii")
        image = {"name": "carriage.png", "media_type": "image/png", "data": encoded}
        async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
            message = {"adapter_session_id": adapter, "prompt": "describe the attached screenshot"}
            invalid = await client.post("/runs", json={**message, "images": [{**image, "media_type": "image/jpeg"}]})
            self.assertEqual(invalid.status_code, 422)
            self.assertNotIn(encoded, invalid.text)
            mistyped = await client.post("/runs", content=json.dumps({**message, "images": [image]}),
                                        headers={"Content-Type": "text/plain"})
            self.assertEqual(mistyped.status_code, 422)
            self.assertNotIn(encoded, mistyped.text)
            incomplete = base64.b64encode(screenshot[:-12]).decode("ascii")
            truncated = await client.post("/runs", json={**message, "images": [{**image, "data": incomplete}]})
            self.assertEqual(truncated.status_code, 422)
            self.assertEqual(await self.get("/conversations"), [])
            submitted = await client.post("/runs", json={**message, "images": [image]})
            self.assertEqual(submitted.status_code, 202, submitted.text)
            receipt = submitted.json()
            chat = receipt["conversation_id"]
            metadata = receipt["images"][0]
            image_id = metadata["image_id"]
            self.assertEqual((metadata["width"], metadata["height"]), (8, 5))
            self.assertEqual(metadata["sha256"], hashlib.sha256(screenshot).hexdigest())
            self.assertEqual((await self.state(chat, "completed"))["answer"], "Screenshot received.")
            self.assertEqual((await self.get(f"/conversations/{chat}"))[0]["images"], [metadata])
            download = await client.get(f"/runs/{chat}/images/{image_id}")
            self.assertEqual(download.headers["content-type"], "image/png")
            self.assertEqual(download.content, screenshot)
            self.assertEqual((await client.get(f"/runs/another/images/{image_id}")).status_code, 404)

            trace, = await store.pool.fetch("SELECT request_body FROM provider_attempts WHERE run_id=$1", chat)
            self.assertNotIn(encoded.encode(), trace["request_body"])
            self.assertIn(image_id.encode(), trace["request_body"])
            self.assertIn(metadata["sha256"].encode(), trace["request_body"])
            record, steps, attempts, calls, frames = await store.trace_snapshot(chat)
            record = {**record, "answer": "Provider echo: data:image/png;base64," + encoded}
            batches = b"".join(trace_batches((record, steps, attempts, calls, frames), ()))
            self.assertIn(b"langfuse.observation.metadata.image_attachments", batches)
            self.assertIn(metadata["sha256"].encode(), batches)
            self.assertIn(b"[IMAGE_DATA_OMITTED]", batches)
            self.assertNotIn(encoded.encode(), batches)

            code, recent = await self.submit(adapter, "refer to the previous screenshot", chat)
            self.assertEqual(code, 202)
            self.assertEqual((await self.state(recent["run_id"], "completed"))["answer"], "Recent screenshot replayed.")

            for position in range(34):
                later = await store.reserve(adapter, "a", f"Intervening prompt {position}", chat)
                await store.run_state(later, "completed", answer="Fine")
            code, follow_up = await self.submit(adapter, "recall the first image", chat)
            self.assertEqual(code, 202)
            run = follow_up["run_id"]
            outcome = await self.state(run, "completed")
            self.assertEqual(outcome["answer"], "Earlier image loaded.")
            self.assertEqual(outcome["tool_calls"][0]["result"], {"turn": 1, "image": metadata})
            traces = await store.pool.fetch("SELECT request_body FROM provider_attempts WHERE run_id=$1 ORDER BY step", run)
            self.assertNotIn(image_id.encode(), traces[0]["request_body"])
            self.assertIn(image_id.encode(), traces[-1]["request_body"])
            self.assertNotIn(encoded.encode(), traces[-1]["request_body"])

    async def test_archive_chat_preserves_history_and_blocks_submission(self):
        _, _, adapter = await self.connect_design()
        store = self.app.state.store
        chat = await store.reserve(adapter, "a", "Keeper bracket")
        path = "/conversations/" + chat

        async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
            async def archive(archived):
                return await client.patch(path + "/archive", json={"archived": archived})

            self.assertEqual((await archive(True)).status_code, 409)
            await store.run_state(chat, "completed", answer="Original answer")
            followup = await store.reserve(adapter, "a", "Confirm thickness", chat)
            await store.run_state(followup, "completed", answer="Follow-up answer")
            await store.rename_conversation(chat, "Bracket check")
            original = await self.get(path)
            sidebar_path = "/conversations/sidebar?current_id=" + chat
            before_revision = (await self.get(sidebar_path))["archive_revision"]
            self.assertEqual((await client.patch(path + "/archive", json={"archived": "true"})).status_code, 422)
            self.assertEqual((await client.patch(f"/conversations/{followup}/archive",
                                                 json={"archived": True})).status_code, 404)
            self.assertEqual((await archive(True)).json(), {"archived": True})
            self.assertEqual((await archive(True)).json(), {"archived": True})
            self.assertEqual(await self.get("/conversations"), [])
            archived = await self.get("/conversations?archived=true")
            self.assertEqual([(row["conversation_id"], row["title"], row["last_run_id"]) for row in archived],
                             [(chat, "Bracket check", followup)])
            self.assertEqual((await client.post("/conversations/search", json={"query": "Bracket"})).json(), [])
            sidebar = await self.get(sidebar_path)
            archived_revision = sidebar.pop("archive_revision")
            self.assertNotEqual(before_revision, archived_revision)
            self.assertEqual(sidebar, {"chats": [], "current_archived": True, "current_last_run_id": followup})
            self.assertEqual((await archive(True)).json(), {"archived": True})
            self.assertEqual((await self.get(sidebar_path))["archive_revision"], archived_revision)
            self.assertEqual(await self.get(path), [{**original[0], "conversation_archived": True}, original[1]])
            self.assertEqual(await self.submit(adapter, "New question", chat),
                             (409, {"detail": "Restore this chat before sending a message."}))
            self.assertEqual((await archive(False)).json(), {"archived": False})
            self.assertEqual((await archive(False)).json(), {"archived": False})
            self.assertEqual(await self.get(path), original)
            self.assertEqual(await self.get("/conversations?archived=true"), [])
            sidebar = await self.get(sidebar_path)
            self.assertNotEqual(sidebar.pop("archive_revision"), archived_revision)
            self.assertEqual(sidebar, {"chats": archived, "current_archived": False, "current_last_run_id": followup})
            self.assertEqual((await client.post("/conversations/search", json={"query": "Bracket"})).json(), archived)
            self.assertEqual((await self.submit(adapter, "Next question", chat))[0], 202)

    async def test_archive_and_followup_reservation_are_mutually_exclusive(self):
        _, _, adapter = await self.connect_design()
        store = self.app.state.store
        chat = await store.reserve(adapter, "a", "Original")
        await store.run_state(chat, "completed", answer="Ready")
        async with httpx2.AsyncClient(base_url="http://" + self.address) as client:
            archive, (code, _) = await asyncio.gather(
                client.patch(f"/conversations/{chat}/archive", json={"archived": True}),
                self.submit(adapter, conversation=chat),
            )
        self.assertIn((archive.status_code, code), {(200, 409), (409, 202)})

    async def test_rename_chat_updates_discovery_without_touching_the_transcript(self):
        store = self.app.state.store
        chat = await store.reserve("tester", None, "Original bracket question")
        await store.run_state(chat, "completed", answer="Original answer")
        followup = await store.reserve("tester", None, "Follow-up", chat)
        await store.run_state(followup, "completed", answer="Follow-up answer")

        async def send(path, body, method):
            def fetch():
                req = Request("http://" + self.address + path, method=method,
                              data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
                try:
                    with urlopen(req, timeout=3) as response:
                        return response.status, json.load(response)
                except HTTPError as response:
                    return response.code, json.load(response)
            return await asyncio.to_thread(fetch)

        path = "/conversations/" + chat
        original = await self.get(path)
        before = (await self.get("/conversations"))[0]
        self.assertEqual(before["title"], "Original bracket question")
        self.assertNotIn("conversation_title", original[0])

        self.assertEqual(await send(path, {"title": "  Jig\u00a0 drawing  "}, "PATCH"), (200, {"title": "Jig drawing"}))
        self.assertEqual(await send(path, {"title": "Jig drawing"}, "PATCH"), (200, {"title": "Jig drawing"}))
        self.assertEqual(await self.get(path), [{**original[0], "conversation_title": "Jig drawing"}, original[1]])
        renamed = {**before, "title": "Jig drawing", "custom_title": "Jig drawing"}
        self.assertEqual(await self.get("/conversations"), [renamed])
        self.assertEqual(await send("/conversations/search", {"query": "JIG"}, "POST"), (200, [renamed]))
        self.assertEqual(await send("/conversations/search", {"query": "Original bracket"}, "POST"), (200, []))

        for invalid in (" \u00a0", "x" * 81, "x\x00", "\ud800"):
            self.assertEqual((await send(path, {"title": invalid}, "PATCH"))[0], 422)
        self.assertEqual((await send("/conversations/" + followup, {"title": "Wrong ID"}, "PATCH"))[0], 404)
        self.assertEqual((await self.get(path))[0]["conversation_title"], "Jig drawing")

    async def test_validation_then_empty_design(self):
        ws, _, adapter = await self.connect_design()
        code, body = await self.submit(adapter, "request unknown tool")
        self.assertEqual(code, 202)
        record = await self.state(body["run_id"], "completed")
        self.assertIn("Unknown tool", record["answer"])
        self.assertEqual(record["tool_calls"][0]["status"], "failed")
        code, body = await self.submit(adapter)
        self.assertEqual(code, 202)
        async with asyncio.timeout(5):
            cmd = json.loads(await ws.recv())
        await self.send(ws, "tool_result", run_id=body["run_id"], tool_call_id=cmd["tool_call_id"],
                        result={"name": None})
        self.assertEqual((await self.state(body["run_id"], "completed"))["answer"], "No design is active.")

    async def test_rejected_resize_reaches_model_and_next_turn(self):
        ws, _, adapter = await self.connect_design()
        _, first = await self.submit(adapter, "halve all dimensions")
        read = json.loads(await asyncio.wait_for(ws.recv(), 3))
        await self.send(ws, "tool_result", run_id=first["run_id"], tool_call_id=read["tool_call_id"],
                        result={"document_name":"Gear","parameters":[],"next_offset":None})
        finished = await self.state(first["run_id"], "completed")
        self.assertIn("rejected_before_execution", finished["answer"])
        self.assertEqual([c["status"] for c in finished["tool_calls"]], ["completed","failed"])
        _, followup = await self.submit(adapter, "what happened?", first["conversation_id"])
        self.assertIn("resize was rejected", (await self.state(followup["run_id"], "completed"))["answer"])
        _, archived = await self.submit(adapter, "recall first prompt", first["conversation_id"])
        self.assertEqual((await self.state(archived["run_id"], "completed"))["answer"], "halve all dimensions")

    async def test_error_budget_leaves_room_to_explain(self):
        _, _, adapter = await self.connect_design()
        _, first = await self.submit(adapter, "repeated invalid call")
        record = await self.state(first["run_id"], "completed")
        self.assertEqual([c["name"] for c in record["tool_calls"]], ["unknown_tool"] * 3)

    async def test_old_turns_survive_compaction_and_status_filtering(self):
        store = self.app.state.store
        first = await store.reserve("adapter", None, "failed resize")
        overlap = await store.add_call(first, "check_interference", {"target_document_id": "a", "targets": []})
        await store.call_state(overlap, "completed", result={"pairs": [], "scope": "all_visible"})
        duplicates = await store.add_call(first, "check_duplicate_placements", {"target_document_id": "a"})
        historical_group = {"placements": [{"path": "Pin:1", "ref": {"document_id": "a", "entity_token": "old-pin"}}]}
        await store.call_state(duplicates, "completed", result={"groups": [historical_group]})
        await store.run_state(first, "failed", error="invalid_model_tool_call")
        for i in range(33):
            run = await store.reserve("adapter", None, f"prompt {i}", first)
            await store.run_state(run, "interrupted", error="backend_restarted")
        run = await store.reserve("adapter", None, "recent", first)
        await store.run_state(run, "canceled", error="closed")
        current = await store.reserve("adapter", None, "?", first)
        messages = await store.history(current)
        self.assertIn("turns 1 through 35", messages[0]["content"])
        self.assertIn('"status":"canceled"', messages[-1]["content"])
        self.assertIn('"status":"interrupted"', str(messages))
        record = json.loads((await store.history_page(current, 1, 0))["text"])
        self.assertEqual((record["prompt"],record["error"]), ("failed resize","invalid_model_tool_call"))
        self.assertEqual([(call["name"], call["result"]) for call in record["calls"]],
                         [("check_interference", {"pairs": [], "scope": "all_visible"}),
                          ("check_duplicate_placements", {"groups": [historical_group]})])
        pilot = await store.get(first)
        self.assertEqual(pilot["tool_calls"][1]["result"], {"groups": [{"placements": [{"path": "Pin:1"}]}]})
        separate = await store.reserve("another", None, "other chat")
        self.assertIn("error", await store.history_page(separate, 1, 0))

    async def test_provider_and_adapter_errors_release_reservation(self):
        ws, _, adapter = await self.connect_design(adapter_build="a" * 64, fusion_version="test-version")
        _, body = await self.submit(adapter, "provider failure")
        failed = await self.state(body["run_id"], "failed")
        self.assertEqual(failed["error"], "model_provider_error")
        trace = await inspect_trace(Namespace(run_id=body["run_id"], full=False))
        self.assertEqual(trace["diagnostics"]["adapter_build"], "a" * 64)
        self.assertEqual(trace["diagnostics"]["fusion_version"], "test-version")
        step, = trace["model_steps"]
        self.assertIsNotNone(step["finished_at"])
        self.assertEqual(step["outcome"]["http_status"], 403)
        self.assertNotIn("fixture provider rejection", json.dumps(step["outcome"]))
        full = await inspect_trace(Namespace(run_id=body["run_id"], full=True))
        attempt, = full["provider_attempts"]
        self.assertEqual(json.loads(attempt["response_body"])["detail"], "fixture provider rejection [REDACTED]")
        self.assertNotIn("local-test-fixture", json.dumps(full, default=str))
        code, body = await self.submit(adapter)
        self.assertEqual(code, 202)
        run = body["run_id"]
        async with asyncio.timeout(5):
            cmd = json.loads(await ws.recv())
        await self.send(ws, "tool_result", run_id="unrelated", tool_call_id=cmd["tool_call_id"],
                        result={"name": "Incorrect"})
        await self.send(ws, "error", run_id=run, tool_call_id=cmd["tool_call_id"], code="unknown_tool")
        failed = await self.state(run, "completed")
        self.assertEqual(failed["answer"], "read_failed: unknown_tool")
        self.assertEqual(failed["tool_calls"][0]["status"], "failed")

    async def cancel(self, run):
        def post():
            request = Request("http://" + self.address + "/runs/" + run + "/cancel", method="POST")
            with urlopen(request, timeout=3) as reply:
                return json.load(reply)["status"]
        return await asyncio.to_thread(post)

    async def start_edit(self, ws, adapter):
        _, submission = await self.submit(adapter, "change width to 4 mm")
        run = submission["run_id"]
        read = json.loads(await asyncio.wait_for(ws.recv(), 3))
        self.assertEqual(read["tool"], "list_parameters")
        before = {"expression": "10 mm", "value": 10, "unit": "mm"}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=read["tool_call_id"], result={
            "document_name": "Gear", "parameters": [dict(before, name="width", owning_feature=None)], "next_offset": None})
        edit = json.loads(await asyncio.wait_for(ws.recv(), 3))
        self.assertEqual(edit["tool"], "set_parameter")
        self.assertEqual(edit["target_document_id"], "a")
        self.assertEqual(edit["arguments"], {"name": "width", "expression": "4 mm", "expected_expression": "10 mm"})
        warning = {"status": "warning_pending", "before": before,
                   "current": {"expression": "4 mm", "value": 4, "unit": "mm"},
                   "issues": [{"index": 2, "severity": "warning", "feature": "Cut", "message": "No target body"}]}
        return {"run_id": run, "tool_call_id": edit["tool_call_id"]}, warning

    async def test_warning_cancel_before_reply_survives_disconnect_and_reports_manual_change(self):
        ws, identity, adapter = await self.connect_design()
        ids, warning = await self.start_edit(ws, adapter)
        run = ids["run_id"]
        self.assertEqual(await self.cancel(run), "canceling")
        await self.send(ws, "tool_result", **ids, result=warning)
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 3))["decision"], "cancel")
        await ws.close()
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "b")
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 3))["type"], "get_tool_status")
        await self.send(ws, "tool_result", **ids, result=warning)
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 3))["decision"], "cancel")
        await self.send(ws, "tool_result", **ids, result={"status":"parameter_changed", "before":warning["before"],
                                                        "current_expression":"12 mm","expected_expression":"4 mm"})
        state = await self.state(run, "canceled")
        self.assertIn("12 mm", state["error"])
        self.assertIsNone(state["answer"])
        self.assertEqual(state["tool_calls"][-1]["decision"], "cancel")

    async def test_warning_decision_can_be_retried_after_temporary_target_unavailability(self):
        async def wait_for_warning(run, reason):
            async with asyncio.timeout(4):
                while True:
                    pending = (await self.get("/runs/" + run))["tool_calls"][-1]
                    if pending["warning"] and pending["warning"].get("reason") == reason and not pending["decision"]:
                        return
                    await asyncio.sleep(.01)

        def restore(run, call):
            request = Request(f"http://{self.address}/runs/{run}/calls/{call}/decisions/restore", method="POST")
            with urlopen(request, timeout=2) as response:
                return response.status

        for decision in ("restore", "cancel"):
            with self.subTest(decision=decision):
                ws, _, adapter = await self.connect_design()
                ids, warning = await self.start_edit(ws, adapter)
                run, call = ids["run_id"], ids["tool_call_id"]
                await self.send(ws, "tool_result", **ids, result=warning)
                await wait_for_warning(run, None)
                for attempt in range(2):
                    if decision == "restore":
                        self.assertEqual(await asyncio.to_thread(restore, run, call), 200)
                    else:
                        self.assertEqual(await self.cancel(run), "canceling")
                    self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 3))["decision"], decision)
                    if attempt == 0:
                        await self.send(ws, "tool_result", **ids, result={**warning, "reason": "document_unavailable"})
                        await wait_for_warning(run, "document_unavailable")
                await self.send(ws, "tool_result", **ids,
                                result={**warning, "status": "restored", "current": warning["before"], "decision": decision})
                final = await self.state(run, "canceled" if decision == "cancel" else "completed")
                self.assertIn("Restored", final["answer"])
                self.assertIsNone(final["response_model"])

    async def test_unknown_write_after_reconnect_is_never_redispatched(self):
        ws, identity, adapter = await self.connect_design()
        ids, _ = await self.start_edit(ws, adapter)
        await self.send(ws, "tool_received", **ids)
        await ws.close()
        await self.state(ids["run_id"], "waiting_for_fusion")
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "a")
        query = json.loads(await asyncio.wait_for(ws.recv(), 3))
        self.assertEqual(query, {"v": 1, "type": "get_tool_status", **ids})
        await self.send(ws, "tool_status", status="unknown", **ids)
        state = await self.state(ids["run_id"], "failed")
        self.assertIn("Inspect width", state["error"])
        self.assertEqual([(c["name"], c["status"]) for c in state["tool_calls"]],
                         [("list_parameters", "completed"), ("set_parameter", "unknown")])

    async def test_verified_restoration_is_returned_to_model(self):
        ws, _, adapter = await self.connect_design()
        ids, warning = await self.start_edit(ws, adapter)
        restored = dict(warning, status="restored", current=warning["before"], reason="rebuild_failed")
        await self.send(ws, "tool_result", result=restored, **ids)
        state = await self.state(ids["run_id"], "completed")
        self.assertIn("restored:", state["answer"])
        self.assertEqual(state["tool_calls"][-1]["result"], restored)

    async def test_keep_is_exclusive_and_cannot_be_applied_to_another_run(self):
        ws, _, adapter = await self.connect_design()
        ids, warning = await self.start_edit(ws, adapter)
        await self.send(ws, "tool_result", **ids, result=warning)
        async with asyncio.timeout(4):
            while not (await self.get("/runs/"+ids["run_id"]))["tool_calls"][-1]["warning"]:
                await asyncio.sleep(.01)
        def choose(run, choice):
            req = Request(f"http://{self.address}/runs/{run}/calls/{ids['tool_call_id']}/decisions/{choice}", method="POST")
            try:
                with urlopen(req, timeout=2) as response:
                    return response.status
            except HTTPError as exc:
                return exc.code
        self.assertEqual(await asyncio.to_thread(choose, "other", "keep"), 409)
        self.assertEqual(await asyncio.to_thread(choose, ids["run_id"], "keep"), 200)
        self.assertEqual(await asyncio.to_thread(choose, ids["run_id"], "restore"), 409)
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 3))["decision"], "keep")
        await self.send(ws, "tool_result", **ids, result={**warning, "status":"kept"})
        final = await self.state(ids["run_id"], "completed")
        self.assertEqual(final["answer"], "The width is 4 mm.")
        self.assertNotIn("target_document_id", final["tool_calls"][-1]["arguments"])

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
            history = await upgraded.history(followup)
            self.assertIn({"role": "user", "content": "Old question"}, history)
            self.assertEqual(history[-1], {"role": "assistant", "content": "Old answer"})

    async def test_restart_preserves_confirmed_results(self):
        store = self.app.state.store
        with self.assertLogs("uvicorn.error.juscad", level="ERROR") as log, self.assertRaises(RuntimeError):
            async with RunStore.open(self.url):
                self.fail("A second backend acquired database ownership.")
        self.assertEqual(json.loads(log.records[0].getMessage())["phase"], "ownership")
        run = await store.reserve("former-session", None, "test interruption")
        done = await store.add_call(run, "get_active_document_name", {})
        await store.call_state(done, "completed", result={"name": "Fixture"})
        pending = await store.add_call(run, "get_active_document_name", {})
        await store.call_state(pending, "received")
        await self.stop_server()
        with self.assertLogs("uvicorn.error.juscad", level="INFO") as log:
            async with RunStore.open(self.url) as restarted:
                state = await restarted.get(run)
        ready, = [json.loads(r.getMessage()) for r in log.records]
        self.assertEqual((ready["interrupted_runs"], ready["uncertain_calls"]), (1, 1))
        self.assertEqual(state["status"], "interrupted")
        self.assertEqual(state["tool_calls"][0]["result"], {"name": "Fixture"})
        self.assertEqual(state["tool_calls"][1]["status"], "unknown")

    async def dispatch_replacement(self):
        ws, identity, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "replace the selected pulley")
        run = turn["run_id"]
        ref = {"document_id": "a", "entity_token": "placed"}
        entry = {"kind": "design", "name": "Pulley", "path": "Library/Pulley",
                 "file_id": "pulley", "version": 2, "version_id": "pulley-v2"}
        for tool, result in [
            ("search_designs", {"entries": [entry], "next_offset": None, "unreadable_collections": 0,
                                "folder_id": "root", "project": "Library", "project_id": "library"}),
            ("get_selection", {"items": [{"type": "Occurrence", "label": "Old:1", "ref": ref}],
                               "total": 1, "omitted": 0, "document_name": "Assembly", "document_id": "a"}),
        ]:
            cmd = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual(cmd["tool"], tool)
            await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual((cmd["tool"], cmd["target_document_id"]), ("replace_component", "a"))
        self.assertEqual(cmd["arguments"], {"entity_token": "placed", "replacement_version_id": "pulley-v2"})
        return ws, identity, {"run_id": run, "tool_call_id": cmd["tool_call_id"]}

    async def test_replace_uses_discovered_version_and_selected_placement(self):
        ws, _, ids = await self.dispatch_replacement()
        await self.send(ws, "tool_result", **ids,
                        result={"before": "Old:1", "after": "Pulley:1", "version_id": "pulley-v2", "siblings_verified": 1})
        self.assertEqual((await self.state(ids["run_id"], "completed"))["answer"], "Replaced Old:1 with Pulley:1")

    async def test_linked_insertion_targets_starting_design_and_requires_verified_result(self):
        for verified in (True, False):
            with self.subTest(verified=verified):
                ws, _, adapter = await self.connect_design()
                _, turn = await self.submit(adapter, "insert the pulley at an offset")
                run = turn["run_id"]
                search = json.loads(await asyncio.wait_for(ws.recv(), 5))
                self.assertEqual((search["tool"], search["target_document_id"]), ("search_designs", "a"))
                await self.snapshot(ws, "b")
                entry = {"kind": "design", "name": "Pulley", "path": "Library/Pulley",
                         "file_id": "pulley", "version": 2, "version_id": "pulley-v2"}
                await self.send(ws, "tool_result", run_id=run, tool_call_id=search["tool_call_id"],
                                result={"entries": [entry], "next_offset": None, "unreadable_collections": 0,
                                        "folder_id": "root", "project": "Library", "project_id": "library"})
                command = json.loads(await asyncio.wait_for(ws.recv(), 5))
                self.assertEqual((command["tool"], command["target_document_id"]), ("insert_linked_component", "a"))
                offset = [12.5, -20, 5]
                self.assertEqual(command["arguments"], {"source_version_id": "pulley-v2", "offset_mm": offset})
                await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                                result={"occurrence_path": "Pulley:1", "source_name": "Pulley",
                                        "source_version_id": "pulley-v2", "offset_mm": offset if verified else [0, 0, 0]})
                if verified:
                    result = await self.state(run, "completed")
                    self.assertEqual(result["answer"], "Inserted Pulley:1")
                    self.assertEqual(result["tool_calls"][-1]["arguments"], {"offset_mm": offset})
                    self.assertNotIn("source_version_id", result["tool_calls"][-1]["result"])
                else:
                    result = await self.state(run, "failed")
                    self.assertIn("could not verify the component insertion", result["error"])
                    self.assertEqual(result["tool_calls"][-1]["status"], "unknown")

    async def test_selected_face_and_owning_body_after_tab_switch(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "inspect its owning body")
        run = turn["run_id"]
        selection = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(selection["tool"], "get_selection")
        face = {"document_id": "a", "entity_token": "placed-face-token"}
        body = {"document_id": "a", "entity_token": "placed-body-token"}
        await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=selection["tool_call_id"],
                        result={"document_id": "a", "document_name": "齒輪", "total": 1, "omitted": 0,
                                "items": [{"label": None, "type": "BRepFace", "ref": face}]})
        for ref, kind, area in ((face, "BRepFace", 5), (body, "BRepBody", 24)):
            cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
            self.assertEqual(cmd["tool"], "inspect_entity")
            self.assertEqual(cmd["target_document_id"], "a")
            self.assertEqual(cmd["arguments"], {"entity_token": ref["entity_token"]})
            result = {"type": kind, "label": None, "document_name": "齒輪", "assembly_path": "齒輪:1",
                      "coordinate_frame": "design_root", "relationships": {}, "unavailable": [],
                      "properties": {"area": {"unit": "mm²", "value": area}}}
            if ref == face:
                result["owning_body"] = {"label": "Gear", "ref": body}
            await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "齒輪: 24 mm².")
        self.assertNotIn("entity_token", json.dumps(record))
        self.assertEqual(record["tool_calls"][1]["result"]["owning_body"], {"label": "Gear"})
        raw = await self.app.state.store.pool.fetchrow(
            "SELECT arguments, result FROM tool_calls WHERE tool_call_id=$1", record["tool_calls"][1]["tool_call_id"])
        self.assertEqual(raw["arguments"]["ref"], face)
        self.assertEqual(raw["result"]["owning_body"]["ref"], body)

    async def paused_selection(self, ws, adapter):
        documents = [{"id": "a", "name": "Assembly"}, {"id": "b", "name": "Other Design"}]
        await self.send(ws, "documents", documents=documents, active_document_id="a")
        await self.wait_for(lambda: self.app.state.adapter_sessions[adapter].snapshot.documents[0].name == "Assembly")
        _, turn = await self.submit(adapter, "highlight the second selected entity", allow_activation=True)
        run = turn["run_id"]
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
        items = [{"type": "Occurrence", "label": f"Pin:{i}", "ref": {"document_id": "a", "entity_token": f"pin-{i}"}}
                 for i in (1, 2)]
        result = {"document_id": "a", "document_name": "Assembly", "items": items, "total": 2, "omitted": 0}
        await self.send(ws, "documents", documents=documents, active_document_id="b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)
        selection = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((selection["tool"], selection["target_document_id"], selection["allow_activation"]),
                         ("select_entities", "a", True))
        ids = {"run_id": run, "tool_call_id": selection["tool_call_id"]}
        await self.send(ws, "tool_received", **ids)
        await self.send(ws, "tool_result", **ids, error="activation_required",
                        activation_reason="target_inactive", activation_attempt=1)
        await self.activation_state(run, attempt=1, resuming=False)
        return ids, {**result, "status": "applied", "items": items[1:], "total": 1}

    async def activation_state(self, run, *, attempt, resuming):
        async with asyncio.timeout(5):
            while True:
                record = await self.get("/runs/" + run)
                activation = record["tool_calls"][-1]["activation"]
                if activation and (activation["attempt"], activation["resuming"]) == (attempt, resuming):
                    return activation
                await asyncio.sleep(0.02)

    async def resume_selection(self, ids, attempt):
        def post():
            path = f'/runs/{ids["run_id"]}/calls/{ids["tool_call_id"]}/resume/{attempt}'
            request = Request("http://" + self.address + path, method="POST")
            with urlopen(request, timeout=3) as reply:
                return json.load(reply)["status"]
        return await asyncio.to_thread(post)

    async def test_switch_continue_shares_state_and_requires_fresh_consent_for_a_retry(self):
        ws, _, adapter = await self.connect_design()
        ids, selected = await self.paused_selection(ws, adapter)
        run = ids["run_id"]
        self.assertEqual((await self.submit(adapter))[0], 409)

        self.assertEqual(await asyncio.gather(*(self.resume_selection(ids, 1) for _ in range(2))),
                         ["resuming", "resuming"])
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 4)),
                         {"v": 1, "type": "resume_tool", "activation_attempt": 1, **ids})
        state = await self.activation_state(run, attempt=1, resuming=True)
        self.assertEqual(state["document_name"], "Assembly")
        await self.send(ws, "tool_received", **ids)
        await self.send(ws, "tool_result", **ids, error="activation_required",
                        activation_reason="activation_failed", activation_attempt=2)
        state = await self.activation_state(run, attempt=2, resuming=False)
        self.assertEqual(state["reason"], "activation_failed")
        await self.send(ws, "tool_result", **ids, error="activation_required",
                        activation_reason="target_inactive", activation_attempt=1)
        self.assertEqual(await self.resume_selection(ids, 1), "waiting")
        self.assertEqual(await self.resume_selection(ids, 2), "resuming")
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 4)),
                         {"v": 1, "type": "resume_tool", "activation_attempt": 2, **ids})
        await self.send(ws, "tool_received", **ids)
        await self.send(ws, "tool_result", **ids, result=selected)
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "1 selected.")
        self.assertEqual(await self.resume_selection(ids, 2), "completed")
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.1)

    async def test_switch_continue_status_recovers_resume_and_closed_target_after_disconnect(self):
        ws, identity, adapter = await self.connect_design()
        ids, _ = await self.paused_selection(ws, adapter)
        run = ids["run_id"]
        self.assertEqual(await self.resume_selection(ids, 1), "resuming")
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 4))["type"], "resume_tool")
        await ws.close()
        await self.state(run, "waiting_for_fusion")
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "b")
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 4)),
                         {"v": 1, "type": "get_tool_status", **ids})
        await self.send(ws, "tool_result", **ids, error="activation_required",
                        activation_reason="target_inactive", activation_attempt=1)
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 4)),
                         {"v": 1, "type": "resume_tool", "activation_attempt": 1, **ids})
        await self.send(ws, "tool_result", **ids, error="document_closed")
        record = await self.state(run, "canceled")
        self.assertEqual(record["error"], "Run canceled because “Assembly” was closed.")
        self.assertEqual([call["status"] for call in record["tool_calls"]], ["completed", "failed"])
        self.assertEqual(await self.resume_selection(ids, 1), "canceled")

    async def test_reconnected_pause_ignores_receipt_from_superseded_socket(self):
        ws, identity, adapter = await self.connect_design()
        ids, selected = await self.paused_selection(ws, adapter)
        session = self.app.state.adapter_sessions[adapter]
        old_socket = session.socket
        run = ids["run_id"]
        await ws.close()
        await self.state(run, "waiting_for_fusion")
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "b")
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 4))["type"], "get_tool_status")
        await self.send(ws, "tool_result", **ids, error="activation_required",
                        activation_reason="target_inactive", activation_attempt=1)
        async with asyncio.timeout(4):
            while (await self.get("/runs/" + run))["tool_calls"][-1]["status"] != "received":
                await asyncio.sleep(0.02)
        # The original socket can still finish persisting a receipt it received before reconnect.
        session.pending.events.put_nowait((old_socket, {"type": "tool_received", **ids}))
        self.assertEqual(await self.resume_selection(ids, 1), "resuming")
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 4))["type"], "resume_tool")
        await self.send(ws, "tool_result", **ids, result=selected)
        await self.state(run, "completed")

    async def test_stop_while_waiting_for_confirmation_releases_adapter_without_switching(self):
        ws, _, adapter = await self.connect_design()
        ids, _ = await self.paused_selection(ws, adapter)
        run = ids["run_id"]
        self.assertEqual(await self.cancel(run), "canceled")
        self.assertEqual(await self.resume_selection(ids, 1), "canceled")
        record = await self.state(run, "canceled")
        self.assertEqual(record["tool_calls"][-1]["error"], "canceled_before_resume")
        self.assertIsNone((await self.get(f"/adapters/{adapter}")).get("active_run_id"))
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.1)

    async def test_stop_after_offline_confirmation_releases_an_undispatched_resume(self):
        ws, _, adapter = await self.connect_design()
        ids, _ = await self.paused_selection(ws, adapter)
        run = ids["run_id"]
        await ws.close()
        await self.state(run, "waiting_for_fusion")
        self.assertEqual(await self.resume_selection(ids, 1), "resuming")
        self.assertEqual(await self.cancel(run), "canceled")
        record = await self.state(run, "canceled")
        self.assertEqual(record["tool_calls"][-1]["error"], "canceled_before_resume")
        self.assertIsNone((await self.get(f"/adapters/{adapter}")).get("active_run_id"))

    async def test_select_entities_uses_scoped_refs_and_returns_observation(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "highlight the second selected entity")
        run = turn["run_id"]
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
        items = [{"type": "Occurrence", "label": f"Pin:{i}", "ref": {"document_id": "a", "entity_token": f"pin-{i}"}}
                 for i in (1, 2)]
        result = {"document_id": "a", "document_name": "Assembly", "items": items, "total": 2, "omitted": 0}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((cmd["tool"], cmd["target_document_id"], cmd["arguments"]),
                         ("select_entities", "a", {"tokens": ["pin-2"]}))
        self.assertNotIn("allow_activation", cmd)
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"],
                        result={**result, "status": "applied", "items": items[1:], "total": 1})
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "1 selected.")
        self.assertEqual(record["tool_calls"][-1]["result"]["items"], [{"type": "Occurrence", "label": "Pin:2"}])
        self.assertNotIn("pin-2", json.dumps(record))

        _, turn = await self.submit(adapter, "append the second selected entity")
        run = turn["run_id"]
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(cmd["arguments"], {"tokens": ["pin-2"], "append": True})
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"],
                        result={**result, "status": "applied"})
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "2 selected.")

    async def test_interference_selection_dispatch_and_result(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "check selected solids")
        run = turn["run_id"]
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(cmd["tool"], "get_selection")
        tokens = ["first-body", "second-placement"]
        items = [{"type": kind, "label": None, "ref": {"document_id": "a", "entity_token": token}}
                 for token, kind in zip(tokens, ["BRepBody", "Occurrence"])]
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"],
                        result={"document_id": "a", "document_name": "Rack", "items": items, "total": 2, "omitted": 0})
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((cmd["tool"], cmd["target_document_id"], cmd["arguments"]),
                         ("check_target_interference", "a", {"tokens": tokens}))
        pair = {"first": {"path": None, "body": "Rail", "ref": items[0]["ref"]},
                "second": {"path": "Frame:1", "body": "Bracket", "ref": items[1]["ref"]}, "volume_mm3": 17.0}
        result = {"document_name": "Rack", "body_count": 2, "scope": "between_targets", "complete": True,
                  "issues": [], "pairs": [pair], "omitted_issues": 0, "omitted_pairs": 0}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "1 overlap.")
        self.assertEqual(record["tool_calls"][-1]["result"]["pairs"][0],
                         {"first": {"path": None, "body": "Rail"},
                          "second": {"path": "Frame:1", "body": "Bracket"}, "volume_mm3": 17.0})
        for token in tokens:
            self.assertNotIn(token, json.dumps(record))

    async def test_duplicate_placements_remain_read_only_until_explicit_selection(self):
        ws, _, adapter = await self.connect_design()
        items = [{"type": "Occurrence", "label": f"Sub:1+Pin:{i}", "ref": {"document_id": "a", "entity_token": f"pin-{i}"}}
                 for i in (1, 2)]
        group = {"component_name": "Pin", "configuration": None, "count": 2,
                 "placements": [{"path": item["label"], "ref": item["ref"]} for item in items]}
        result = {"document_name": "Assembly", "checks": {"duplicate_placements": {
            "checked_occurrences": 6, "complete": True, "findings": [group], "total_findings": 1,
            "omitted_findings": 0, "omitted_placements": 0, "issues": [], "omitted_issues": 0, "total_issues": 0}}}
        for highlight in (False, True):
            with self.subTest(highlight=highlight):
                _, turn = await self.submit(adapter, "check and highlight duplicate placements" if highlight else
                                            "check duplicate placements")
                run = turn["run_id"]
                cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
                self.assertEqual((cmd["tool"], cmd["target_document_id"], cmd["arguments"]),
                                 ("check_assembly", "a", {"checks": ["duplicate_placements"]}))
                if not highlight:
                    await self.snapshot(ws, "b")
                await self.send(ws, "tool_result", run_id=run, tool_call_id=cmd["tool_call_id"], result=result)
                if highlight:
                    select = json.loads(await asyncio.wait_for(ws.recv(), 4))
                    self.assertEqual((select["tool"], select["target_document_id"], select["arguments"]),
                                     ("select_entities", "a", {"tokens": ["pin-1", "pin-2"]}))
                    await self.send(ws, "tool_result", run_id=run, tool_call_id=select["tool_call_id"],
                                    result={"document_name": "Assembly", "document_id": "a", "status": "applied",
                                            "items": items, "total": 2, "omitted": 0})
                record = await self.state(run, "completed")
                calls = record["tool_calls"]
                self.assertEqual(len(calls), 2 if highlight else 1)
                self.assertEqual(calls[0]["arguments"], {"checks": ["duplicate_placements"]})
                self.assertEqual(calls[0]["result"]["checks"]["duplicate_placements"]["findings"][0]["placements"],
                                 [{"path": p["path"]} for p in group["placements"]])
                self.assertNotIn("pin-1", json.dumps(calls))
                stored = await self.app.state.store.pool.fetchval(
                    "SELECT result FROM tool_calls WHERE tool_call_id=$1", cmd["tool_call_id"])
                self.assertEqual(stored, result)
                await self.snapshot(ws, "a")
                await self.wait_for(lambda: self.app.state.adapter_sessions[adapter].snapshot.active_document_id == "a")

    async def dispatch_suppression(self, ws, adapter, *, restore=False):
        _, turn = await self.submit(adapter, ("restore" if restore else "suppress") + " occurrence Bracket:2")
        run = turn["run_id"]
        summary = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((summary["tool"], summary["target_document_id"]), ("get_design_summary", "a"))
        live_ref = {"document_id": "a", "entity_token": "occurrence-token"}
        stable_ref = {"document_id": "a", "suppression_id": "d" * 32}
        active = [{"parent_path": None, "component_name": "Bracket", "count": 1,
                   "placements": [{"path": "Bracket:2", "ref": live_ref}]}]
        removed = [{"path": "Bracket:2", "ref": stable_ref}]
        if not restore:
            await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=summary["tool_call_id"], result={
            "name": "Gear", "length_unit": "mm", "groups": [] if restore else active, "bodies": [],
            "omitted_bodies": 0, "omitted_groups": 0, "omitted_placements": 0,
            "suppressed_occurrences": removed if restore else [], "omitted_suppressed_occurrences": 0,
            "unavailable_suppression_records": 0,
        })
        cmd = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((cmd["tool"], cmd["target_document_id"]), ("set_component_suppression", "a"))
        self.assertEqual(cmd["arguments"], {**{k: v for k, v in (stable_ref if restore else live_ref).items() if k != "document_id"},
                                            "suppressed": not restore})
        return turn, {"run_id": run, "tool_call_id": cmd["tool_call_id"]}, stable_ref

    async def test_suppression_reconnect_and_restoration_in_a_fresh_chat(self):
        ws, identity, adapter = await self.connect_design()
        turn, ids, ref = await self.dispatch_suppression(ws, adapter)
        await self.send(ws, "tool_received", **ids)
        await ws.close()
        await self.state(ids["run_id"], "waiting_for_fusion")
        ws = await self.websocket()
        await self.send(ws, "reconnect", **identity)
        await ws.recv()
        await self.snapshot(ws, "a")
        self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 4)), {"v": 1, "type": "get_tool_status", **ids})
        observed = {"path": "Bracket:2", "suppressed": True, "changed": True, "siblings_verified": 1, "ref": ref}
        await self.send(ws, "tool_result", **ids, result=observed)
        record = await self.state(ids["run_id"], "completed")
        self.assertEqual(record["answer"], "Suppressed Bracket:2.")
        self.assertEqual(await self.app.state.store.pool.fetchval(
            "SELECT result FROM tool_calls WHERE tool_call_id=$1", ids["tool_call_id"]), observed)
        fresh, ids, ref = await self.dispatch_suppression(ws, adapter, restore=True)
        self.assertNotEqual(turn["conversation_id"], fresh["conversation_id"])
        await self.send(ws, "tool_result", **ids, result=observed | {"suppressed": False})
        record = await self.state(ids["run_id"], "completed")
        self.assertEqual(record["answer"], "Restored Bracket:2.")
        self.assertEqual(record["tool_calls"][0]["result"]["suppressed_occurrences"], [{"path": "Bracket:2"}])
        self.assertEqual(record["tool_calls"][1]["arguments"], {"suppressed": False})
        self.assertNotIn("ref", record["tool_calls"][1]["result"])

    async def test_lost_suppression_result_requires_inspection(self):
        ws, _, adapter = await self.connect_design()
        _, ids, _ = await self.dispatch_suppression(ws, adapter)
        await self.send(ws, "tool_status", **ids, status="unknown")
        record = await self.state(ids["run_id"], "failed")
        self.assertIn("Inspect the assembly before retrying", record["error"])
        self.assertEqual(record["tool_calls"][-1]["status"], "unknown")
        self.assertIsNone(record["answer"])

    async def test_suppression_tag_rollback_and_residual_are_distinct_outcomes(self):
        for code, error, expected in (
            ("suppression_rolled_back", "Component suppression was rolled back: the Remove was deleted", "completed"),
            ("suppression_unverified", "The untagged Remove feature still exists in the timeline", "failed"),
            ("suppression_unverified", "Component suppression was rolled back: selection could not be recovered", "failed"),
        ):
            with self.subTest(code=code, error=error):
                ws, _, adapter = await self.connect_design()
                _, ids, _ = await self.dispatch_suppression(ws, adapter)
                await self.send(ws, "tool_result", **ids, code=code, error=error)
                record = await self.state(ids["run_id"], expected)
                self.assertIn(error, (record["answer"] if expected == "completed" else record["error"]))
                self.assertEqual(record["tool_calls"][-1]["status"], "failed" if expected == "completed" else "unknown")
                await ws.close()

    async def test_all_assembly_checks_preserve_independent_status_and_informational_suppression(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "check this assembly")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("check_assembly", "a", {"checks": None}))
        empty = {"complete": True, "findings": [], "omitted_findings": 0, "total_findings": 0,
                 "issues": [], "omitted_issues": 0, "total_issues": 0}
        finding = {"name": "Optional hinge", "source": "as_built", "index": 0, "assembly_path": None,
                   "ref": {"document_id": "a", "entity_token": "hinge-exact"},
                   "endpoints": [{"state": "ambiguous", "path": None, "ref": None},
                                 {"state": "occurrence", "path": "Lid:1",
                                  "ref": {"document_id": "a", "entity_token": "lid-exact"}}],
                   "severity": "info"}
        reports = {"interference": empty | {"scope": "all_visible", "body_count": 4},
                   "duplicate_placements": empty | {"checked_occurrences": 3, "omitted_placements": 0},
                   "joint_health": empty | {"checked_joints": 1, "complete": False, "total_issues": 1,
                                            "issues": [{"source": "as_built", "index": 0, "reason": "health_unavailable"}]},
                   "suppressed_joints": empty | {"checked_joints": 3, "total_findings": 1, "findings": [finding],
                                                 "complete": False, "total_issues": 1,
                                                 "issues": [{"source": "as_built", "index": 0,
                                                             "reason": "endpoint_ambiguous", "endpoint": 1}]},
                   "unanchored_groups": empty | {
                       "checked_occurrences": 3, "anchored_occurrences": 1, "uncertain_occurrences": 1,
                       "complete": False, "total_issues": 1,
                       "issues": [{"reason": "joint_connectivity_unverified", "path": "Foot:1",
                                   "relationship_type": "as_built_joint", "relationship_name": "Foot hinge",
                                   "known_placement_paths": ["Foot:1"]}],
                       "total_findings": 1, "omitted_placements": 0, "findings": [{"count": 1, "placements": [
                           {"path": "Panel:1", "ref": {"document_id": "a", "entity_token": "panel-exact"}}]}]},
                   "constraint_health": empty | {
                       "checked_constraints": 2, "inactive_constraints": 1, "unreadable_constraints": 0,
                       "total_findings": 1, "findings": [
                           {"source": "constraint", "index": 1, "name": "Guide alignment", "severity": "warning",
                            "assembly_path": None, "known_placement_paths": [], "paths_complete": False,
                            "diagnostic": "Fusion could not resolve component positions.", "diagnostic_source": "timeline",
                            "diagnostic_truncated": False}]}}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                        result={"document_name": "Assembly", "checks": reports})
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Six checks returned.")
        display = record["tool_calls"][0]["result"]["checks"]
        self.assertTrue(display["interference"]["complete"])
        self.assertFalse(display["joint_health"]["complete"])
        self.assertFalse(display["suppressed_joints"]["complete"])
        self.assertEqual(display["suppressed_joints"]["findings"][0]["severity"], "info")
        self.assertEqual(display["suppressed_joints"]["findings"][0]["endpoints"][0]["state"], "ambiguous")
        self.assertEqual(display["unanchored_groups"]["findings"][0]["placements"][0]["path"], "Panel:1")
        self.assertEqual(display["unanchored_groups"]["uncertain_occurrences"], 1)
        self.assertEqual(display["unanchored_groups"]["issues"][0], reports["unanchored_groups"]["issues"][0])
        self.assertEqual(display["constraint_health"], reports["constraint_health"])
        self.assertNotIn("entity_token", json.dumps(record))

    async def test_assembly_deduplicates_a_large_check_list_before_adapter_dispatch(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "check repeated joint checks")
        run = turn["run_id"]
        frame = await asyncio.wait_for(ws.recv(), 4)
        self.assertLess(len(frame.encode()), 1024)
        command = json.loads(frame)
        canonical = {"checks": ["suppressed_joints", "joint_health"]}
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("check_assembly", "a", canonical))
        empty = {"checked_joints": 0, "complete": True, "findings": [], "omitted_findings": 0, "total_findings": 0,
                 "issues": [], "omitted_issues": 0, "total_issues": 0}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                        result={"document_name": "Assembly", "checks": {check: empty for check in canonical["checks"]}})
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Two joint checks returned.")
        self.assertEqual(record["tool_calls"][0]["arguments"], canonical)

    async def test_measure_pair_after_switch_keeps_reference_order_and_privacy(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "measure my selected pair")
        run = turn["run_id"]
        first = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual(first["tool"], "get_selection")
        refs = [{"document_id": "a", "entity_token": token} for token in ("left-face", "right-face")]
        await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=first["tool_call_id"],
                        result={"document_id": "a", "document_name": "Rack", "total": 2, "omitted": 0,
                                "items": [{"type": "BRepFace", "label": None, "ref": ref} for ref in refs]})
        call = json.loads(await asyncio.wait_for(ws.recv(), 4))
        self.assertEqual((call["tool"], call["target_document_id"]), ("measure_distance", "a"))
        self.assertEqual(call["arguments"], {"first_token": "left-face", "second_token": "right-face"})
        running = await self.get("/runs/" + run)
        self.assertIsNone(running["tool_calls"][0]["document_name"])
        self.assertEqual(running["tool_calls"][1]["document_name"], "Rack")
        result = {"document_name": "Rack", "distance": 2, "unit": "mm", "coordinate_frame": "design_root",
                  "point_one": [0, 0, 0], "point_two": [2, 0, 0]}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=call["tool_call_id"], result=result)
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Minimum distance: 2 mm.")
        self.assertEqual(record["tool_calls"][1]["result"], result)
        history = await self.get("/conversations/" + turn["conversation_id"])
        self.assertEqual(history[0]["tool_calls"][1]["document_name"], "Rack")
        self.assertNotIn("entity_token", json.dumps(record))
        stored = await self.app.state.store.pool.fetchval(
            "SELECT arguments FROM tool_calls WHERE tool_call_id=$1", call["tool_call_id"])
        self.assertEqual(stored, {"first": refs[0], "second": refs[1]})

    async def test_angle_keeps_order_and_reference_scope_after_tab_switch(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "measure the angle of my selected pair")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual(command["tool"], "get_selection")
        await self.snapshot(ws, "b")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                        result={"document_id": "a", "document_name": "Bracket", "total": 2, "omitted": 0,
                                "items": [
                                    {"type": kind, "label": None, "ref": {"document_id": "a", "entity_token": token}}
                                    for kind, token in (("BRepEdge", "private-edge"), ("BRepFace", "private-face"))]})
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("measure_angle", "a", {"first_token": "private-edge", "second_token": "private-face"}))
        result = {"document_name": "Bracket", "angle": 120, "unit": "deg", "coordinate_frame": "design_root"}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=result)
        trace = await self.state(run, "completed")
        self.assertEqual(trace["answer"], "Angle: 120 deg.")
        self.assertEqual(trace["tool_calls"][-1]["result"], result)
        self.assertNotIn("private-", json.dumps(trace))

    async def test_bounding_boxes_reuse_scoped_refs_and_keep_tokens_out_of_pilot(self):
        ws, _, adapter = await self.connect_design()
        _, first = await self.submit(adapter, "measure the first visible body")
        run = first["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("get_bounding_boxes", "a", {"tokens": None, "offset": 0}))
        ref = {"document_id": "a", "entity_token": "private-bound-token"}
        result = {"document_id": "a", "document_name": "Assembly", "coordinate_frame": "design_root",
                  "unit": "mm", "scope": "visible_bodies", "next_offset": None,
                  "items": [{"kind": "body", "label": "Pin", "assembly_path": "Pin:1", "ref": ref,
                             "bounds": {"min": [0, 1, 2], "max": [9, 8, 7]}, "error": None}]}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=result)
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual(command["arguments"], {"tokens": ["private-bound-token"], "offset": 0})
        targeted_item = result["items"][0] | {"requested_token_hash": hashlib.sha256(b"private-bound-token").hexdigest()}
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                        result={**result, "scope": "targets", "items": [targeted_item]})
        record = await self.state(run, "completed")
        self.assertEqual(record["answer"], "Maximum X is 9 mm.")
        self.assertNotIn("private-bound-token", json.dumps(record))
        self.assertEqual(record["tool_calls"][0]["result"]["items"][0]["bounds"]["max"], [9, 8, 7])

    async def test_body_face_pages_feed_exact_selection_and_hide_refs_from_pilot(self):
        await self.check_body_page_selection("list_body_faces", "highlight a cylindrical face on the selected body",
            "surface_type", ("Plane", "Cylinder"), {"area_mm2": 25, "centroid_mm": [0, 0, 10]}, "BRepFace")

    async def test_body_edge_pages_feed_exact_selection_and_hide_refs_from_pilot(self):
        await self.check_body_page_selection("list_body_edges", "highlight a circular edge on the selected body",
            "curve_type", ("Line3D", "Circle3D"),
            {"length_mm": 25, "start_mm": [1, 0, 10], "end_mm": [1, 0, 10]}, "BRepEdge")

    async def test_body_hole_pages_feed_exact_wall_selection_and_hide_refs_from_pilot(self):
        await self.check_body_page_selection("list_body_holes", "highlight a blind hole on the selected body",
            "type", ("blind", "blind"), {"axis": [0, 0, -1], "opening_centers_mm": [[0, 0, 10]],
            "depth_mm": 4, "diameter_mm": 6}, "BRepFace", page_fields={"unreadable_faces": 0, "unclassified_walls": 3})

    async def check_body_page_selection(self, tool, prompt, type_field, kinds, geometry, selection_type, *, page_fields=None):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, prompt)
        run = turn["run_id"]
        body = {"document_id": "a", "entity_token": "private-body-token"}
        selection = {"document_id": "a", "document_name": "Assembly", "total": 1, "omitted": 0,
                     "items": [{"label": "Hole block", "type": "BRepBody", "ref": body}]}
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual(command["tool"], "get_selection")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=selection)
        entity = {"document_id": "a", "entity_token": "private-geometry-token"}
        for offset, (kind, ref, next_offset) in enumerate(((kinds[0], None, 1), (kinds[1], entity, None))):
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                             (tool, "a", {"entity_token": body["entity_token"], "offset": offset}))
            item = {"ref": ref, type_field: kind, **geometry}
            if tool == "list_body_edges":
                item.update(center_mm=[0, 0, 10] if ref else None, radius_mm=1 if ref else None)
            page = {"document_id": "a", "coordinate_frame": "design_root", "total": 2, "next_offset": next_offset,
                    "items": [item], **(page_fields or {})}
            await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=page)
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("select_entities", "a", {"tokens": [entity["entity_token"]]}))
        selection["items"] = [{"label": kinds[1], "type": selection_type, "ref": entity}]
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                        result=selection | {"status": "applied"})
        trace = await self.state(run, "completed")
        self.assertEqual(trace["answer"], "1 selected.")
        self.assertEqual(trace["tool_calls"][2]["result"]["items"][0][type_field], kinds[1])
        self.assertNotIn("private-", json.dumps(trace))

    async def test_body_vertex_pages_feed_exact_distance_and_hide_refs_from_pilot(self):
        ws, _, adapter = await self.connect_design()
        _, turn = await self.submit(adapter, "measure the corners of the selected body")
        run = turn["run_id"]
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual(command["tool"], "get_selection")
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                        result={"document_id": "a", "document_name": "Block", "total": 1, "omitted": 0,
                                "items": [{"label": "Block", "type": "BRepBody",
                                           "ref": {"document_id": "a", "entity_token": "private-body-token"}}]})
        for offset, token, position, next_offset in ((0, "private-first", [0, 0, 0], 1),
                                                      (1, "private-second", [3, 4, 0], None)):
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                             ("list_body_vertices", "a", {"entity_token": "private-body-token", "offset": offset}))
            await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                            result={"document_id": "a", "coordinate_frame": "design_root", "total": 2,
                                    "next_offset": next_offset, "items": [
                                        {"position_mm": position, "ref": {"document_id": "a", "entity_token": token}}]})
        command = json.loads(await asyncio.wait_for(ws.recv(), 5))
        self.assertEqual((command["tool"], command["target_document_id"], command["arguments"]),
                         ("measure_distance", "a", {"first_token": "private-first", "second_token": "private-second"}))
        await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"],
                        result={"document_name": "Block", "distance": 5, "unit": "mm", "coordinate_frame": "design_root",
                                "point_one": [0, 0, 0], "point_two": [3, 4, 0]})
        trace = await self.state(run, "completed")
        self.assertEqual(trace["answer"], "Minimum distance: 5 mm.")
        self.assertEqual(trace["tool_calls"][2]["result"]["items"], [{"position_mm": [3, 4, 0]}])
        self.assertNotIn("private-", json.dumps(trace))

    async def test_physical_properties_routes_named_design_and_selected_occurrence_in_background(self):
        ws, _, adapter = await self.connect_design()
        path = "Frame:2+Bracket:1"
        ref = {"document_id": "b", "entity_token": "opaque-nested-bracket-token"}
        for prompt, discovery, snapshot, target, occurrence_path in (
            ("physical properties of design Gear", "list_open_documents",
             {"active_document_id": "a", "documents": [
                 {"document_id": "a", "name": "Housing_A"}, {"document_id": "b", "name": "Gear"}]},
             {"document_id": "b"}, None),
            ("physical properties of my selected occurrence", "get_selection",
             {"document_id": "b", "document_name": "Gear", "total": 1, "omitted": 0,
              "items": [{"type": "Occurrence", "label": path, "ref": ref}]},
             ref, path),
        ):
            with self.subTest(prompt=prompt):
                status, turn = await self.submit(adapter, prompt)
                self.assertEqual(status, 202)
                run = turn["run_id"]
                command = json.loads(await asyncio.wait_for(ws.recv(), 4))
                self.assertEqual(command["tool"], discovery)
                await self.send(ws, "tool_result", run_id=run, tool_call_id=command["tool_call_id"], result=snapshot)
                measure = json.loads(await asyncio.wait_for(ws.recv(), 4))
                self.assertEqual((measure["type"], measure["tool"], measure["target_document_id"]),
                                 ("execute_tool", "get_physical_properties", "b"))
                self.assertEqual(measure["arguments"], {"entity_token": ref["entity_token"]} if occurrence_path else {})
                result = {"document_name": "Gear", "occurrence_path": occurrence_path, "mass": 0.1884,
                          "volume": 24000, "center_of_mass": [4, -2, 0], "coordinate_frame": "design_root",
                          "units": {"mass": "kg", "volume": "mm3", "center_of_mass": "mm"}}
                await self.send(ws, "tool_result", run_id=run, tool_call_id=measure["tool_call_id"], result=result)
                trace = await self.state(run, "completed")
                self.assertEqual(trace["answer"], f"{occurrence_path or 'Gear'} has mass 0.1884 kg.")
                self.assertEqual(trace["tool_calls"][-1]["arguments"], {})
                self.assertEqual(trace["tool_calls"][-1]["result"], result)
                self.assertNotIn(ref["entity_token"], json.dumps(trace))
                stored = await self.app.state.store.pool.fetchval(
                    "SELECT arguments FROM tool_calls WHERE tool_call_id=$1", measure["tool_call_id"])
                self.assertEqual(stored, {"target": target})

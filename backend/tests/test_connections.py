import asyncio
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import uvicorn
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from backend.app import create_app


class BackendServerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.logs = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, JUSCAD_LOG_DIR=self.logs))
        self.app = create_app()
        config = uvicorn.Config(self.app, ws="websockets-sansio", ws_ping_interval=0.3,
                                ws_ping_timeout=0.4, log_level="warning")
        self.server = uvicorn.Server(config)
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        self.address = "127.0.0.1:%d" % listener.getsockname()[1]
        self.server_task = asyncio.create_task(self.server.serve(sockets=[listener]))
        self.addAsyncCleanup(self.stop_server)
        async with asyncio.timeout(5):
            while not self.server.started:
                await asyncio.sleep(0.01)

    async def stop_server(self):
        self.server.should_exit = True
        await asyncio.wait_for(self.server_task, 5)

    async def websocket(self):
        ws = await connect("ws://" + self.address, proxy=None)
        self.addAsyncCleanup(ws.close)
        return ws

    async def get(self, path="/adapters"):
        def fetch():
            with build_opener(ProxyHandler({})).open("http://" + self.address + path, timeout=2) as r:
                return json.load(r)
        return await asyncio.to_thread(fetch)

    async def send(self, ws, kind, **fields):
        await ws.send(json.dumps({"v": 1, "type": kind, **fields}))

    async def register(self, label="Mac", **metadata):
        ws = await self.websocket()
        await self.send(ws, "register", label=label, **metadata)
        reply = json.loads(await ws.recv())
        self.assertEqual(reply.pop("type"), "registered")
        reply.pop("v")
        return ws, reply

    async def snapshot(self, ws, active):
        docs = [{"id": i, "name": "Same name"} for i in ("a", "b")] if active else []
        await self.send(ws, "documents", documents=docs, active_document_id=active)

    async def wait_for(self, condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(0.01)


class ConnectionTests(BackendServerCase):
    async def asyncSetUp(self):
        env = patch.dict(os.environ, DATABASE_URL="", OPENAI_API_KEY="")
        env.start()
        self.addCleanup(env.stop)
        await super().asyncSetUp()

    async def test_rejected_pilot_request_is_correlated_without_logging_its_body(self):
        request_id = "a1" * 16
        def send():
            req = Request("http://" + self.address + "/runs", data=b'{"prompt":"private test prompt"}',
                          headers={"Content-Type": "application/json", "X-Request-ID": request_id})
            with self.assertRaises(HTTPError) as rejection:
                build_opener(ProxyHandler({})).open(req, timeout=2)
            self.assertEqual(rejection.exception.code, 422)
            self.assertEqual(rejection.exception.headers["x-request-id"], request_id)
        with self.assertLogs("uvicorn.error.juscad", level="INFO") as log:
            await asyncio.to_thread(send)
            await self.wait_for(lambda: any('"http.request"' in r.getMessage() for r in log.records))
        entries = [json.loads(r.getMessage()) for r in log.records]
        self.assertEqual([e["event"] for e in entries], ["http.invalid_request", "http.request"])
        self.assertTrue(all(e["request_id"] == request_id for e in entries))
        self.assertEqual(entries[-1]["route"], "/runs")
        self.assertNotIn("private test prompt", str(entries))
        path, = Path(self.logs).glob("backend-*.jsonl")
        stored = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual([r for r in stored if r.get("request_id") == request_id], entries)

    async def test_documents_and_discovery(self):
        ws, identity = await self.register()
        adapter_id = identity["adapter_session_id"]
        session = self.app.state.adapter_sessions[adapter_id]
        self.assertEqual(await self.get(), [])
        documents = [{"id": "a", "name": "Gearbox"}, {"id": "b", "name": "Housing"}]
        names = {doc["id"]: doc["name"] for doc in documents}
        adapter = {"adapter_session_id": adapter_id, "label": "Mac", "status": "connected"}
        for active in ("a", "b", None, "a"):
            await self.send(ws, "documents", documents=documents, active_document_id=active)
            await self.wait_for(lambda: session.snapshot and session.snapshot.active_document_id == active)
            expected = adapter if active is None else {**adapter, "active_document_name": names[active]}
            self.assertEqual(await self.get(), [expected])
            self.assertEqual(await self.get("/adapters/" + adapter_id), expected)
        await ws.close()
        await self.wait_for(lambda: session.socket is None)
        self.assertEqual(await self.get(), [])
        self.assertEqual(await self.get("/adapters/" + adapter_id), {**adapter, "status": "disconnected"})

    async def test_authenticated_replacement_and_distinct_sessions(self):
        first, identity = await self.register()
        other, other_identity = await self.register()
        self.assertNotEqual(identity["adapter_session_id"], other_identity["adapter_session_id"])
        await self.snapshot(first, "a")
        await self.snapshot(other, "b")
        session = self.app.state.adapter_sessions[identity["adapter_session_id"]]
        bad = await self.websocket()
        await self.send(bad, "reconnect", **(identity | {"resume_credential": "wrong"}))
        self.assertEqual(json.loads(await bad.recv())["code"], "unknown_session")
        self.assertEqual(len(await self.get()), 2)
        replacement = await self.websocket()
        await self.send(replacement, "reconnect", **identity)
        self.assertEqual(json.loads(await replacement.recv())["type"], "reconnected")
        await self.snapshot(replacement, "b")
        await first.wait_closed()
        await self.wait_for(lambda: session.snapshot and session.snapshot.active_document_id == "b")
        self.assertEqual(len(await self.get()), 2)

    async def test_bad_snapshot_and_version(self):
        ws, identity = await self.register()
        await self.send(ws, "documents", active_document_id="missing", documents=[])
        with self.assertRaises(ConnectionClosed):
            await ws.recv()
        self.assertEqual(ws.close_code, 1002)
        bad = await self.websocket()
        await bad.send('{"v":true,"type":"register","label":"Mac"}')
        with self.assertRaises(ConnectionClosed):
            await bad.recv()
        self.assertEqual(await self.get(), [])
        with self.assertRaises(HTTPError) as ctx:
            await self.get("/adapters/missing")
        self.assertEqual(ctx.exception.code, 404)

    async def test_lost_heartbeat_and_resume(self):
        ws, identity = await self.register()
        session = self.app.state.adapter_sessions[identity["adapter_session_id"]]
        await self.snapshot(ws, "a")
        await self.wait_for(lambda: session.snapshot)
        ws.transport.pause_reading()  # No incoming Ping can trigger a Pong.
        try:
            await self.wait_for(lambda: session.socket is None)
        finally:
            ws.transport.resume_reading()
        self.assertEqual(await self.get(), [])
        resumed = await self.websocket()
        await self.send(resumed, "reconnect", **identity)
        self.assertEqual(json.loads(await resumed.recv())["adapter_session_id"], session.id)
        await self.snapshot(resumed, "b")
        await self.wait_for(lambda: session.snapshot and session.snapshot.active_document_id == "b")
        self.assertEqual((await self.get())[0]["adapter_session_id"], session.id)

import asyncio
import json
import os
import socket
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

import uvicorn
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from backend.app import create_app


class BackendServerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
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

    async def register(self, label="Mac"):
        ws = await self.websocket()
        await self.send(ws, "register", label=label)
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

    async def test_documents_and_discovery(self):
        ws, identity = await self.register()
        adapter_id = identity["adapter_session_id"]
        session = self.app.state.adapter_sessions[adapter_id]
        self.assertEqual(await self.get(), [])
        for active in ("a", "b", None):
            await self.snapshot(ws, active)
            await self.wait_for(lambda: session.snapshot and session.snapshot.active_document_id == active)
            self.assertEqual(await self.get(), [
                {"adapter_session_id": adapter_id, "label": "Mac", "status": "connected"}])
        await ws.close()
        await self.wait_for(lambda: session.socket is None)
        self.assertEqual(await self.get(), [])
        self.assertEqual((await self.get("/adapters/" + adapter_id))["status"], "disconnected")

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

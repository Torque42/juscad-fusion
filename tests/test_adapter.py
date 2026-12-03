import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapter/JusCADAdapter"))
from transport import Adapter, TOOL, encode
from websockets.asyncio.server import serve


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.connections = asyncio.Queue()
        self.dispatched = asyncio.Queue()
        loop = asyncio.get_running_loop()

        async def accept(socket):
            await self.connections.put(socket)
            await socket.wait_closed()

        def wake(call):
            loop.call_soon_threadsafe(self.dispatched.put_nowait, call)
            return False  # Observed on macOS even when Fusion delivers the event.

        server = await serve(accept, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        self.empty = {"documents": [], "active_document_id": None}
        self.adapter = Adapter(f"ws://127.0.0.1:{port}", "test", self.empty, wake)
        self.adapter.start()
        self.addAsyncCleanup(asyncio.to_thread, self.adapter.stop)
        await self.connect("register")

    async def connect(self, kind, reject=False):
        self.socket = await asyncio.wait_for(self.connections.get(), 5)
        hello = await self.read()
        self.assertEqual(hello["type"], kind)
        if kind == "reconnect":
            self.assertEqual(hello["resume_credential"], "test-credential")
            self.assertEqual(hello["adapter_session_id"], "test-session")
        if reject:
            await self.send("error", code="unknown_session")
            return
        await self.send("registered" if kind == "register" else "reconnected",
                        adapter_session_id="test-session", resume_credential="test-credential")
        documents = await self.read()
        self.assertEqual(documents["type"], "documents")

    async def read(self):
        return json.loads(await asyncio.wait_for(self.socket.recv(), 3))

    async def send(self, kind, **fields):
        await self.socket.send(encode({"type": kind, **fields}))

    async def call(self, call, kind="execute_tool", **fields):
        message = {"run_id": "run", "tool_call_id": call}
        if kind == "execute_tool":
            message.update(tool=TOOL, arguments={})
        await self.send(kind, **(message | fields))
        return await self.read()

    async def dispatched_call(self):
        return await asyncio.wait_for(self.dispatched.get(), 2)

    async def test_receipt_fifo_and_duplicates(self):
        receipt = await self.call("one")
        self.assertEqual(receipt["type"], "tool_received")
        self.assertEqual(await self.dispatched_call(), "one")
        self.assertEqual(await self.call("one"), receipt)
        self.assertEqual((await self.call("two"))["type"], "tool_received")
        self.assertTrue(self.dispatched.empty())
        self.adapter.finished("one", {"result": {"name": "A"}})
        result = await self.read()
        self.assertEqual(result["result"], {"name": "A"})
        self.assertEqual(await self.dispatched_call(), "two")
        self.assertEqual(await self.call("one"), result)
        self.adapter.finished("two", {"result": {"name": None}})
        self.assertIsNone((await self.read())["result"]["name"])
        self.assertTrue(self.dispatched.empty())

    async def test_loss_after_receipt(self):
        receipt = await self.call("one")
        self.assertEqual(await self.dispatched_call(), "one")
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("one", "get_tool_status"), receipt)
        self.adapter.finished("one", {"result": {"name": "B"}})
        result = await self.read()
        await self.socket.close()
        await self.connect("reconnect")
        self.assertEqual(await self.call("one", "get_tool_status"), result)
        self.assertTrue(self.dispatched.empty())

    async def test_backend_restart_waits_for_accepted_work(self):
        await self.call("one")
        self.assertEqual(await self.dispatched_call(), "one")
        await self.socket.close()
        await self.connect("reconnect", reject=True)
        # A still-pending call keeps the old identity alive.
        self.socket = await asyncio.wait_for(self.connections.get(), 5)
        self.assertEqual((await self.read())["type"], "reconnect")
        self.adapter.finished("one", {"result": {"name": None}})
        await self.send("error", code="unknown_session")
        await self.connect("register")
        self.assertEqual((await self.call("one", "get_tool_status"))["status"], "unknown")

    async def test_invalid_requests_and_protocol_version(self):
        self.assertEqual((await self.call("one", tool="other"))["code"], "unknown_tool")
        self.assertEqual((await self.call("one", target_document_id="x"))["code"], "invalid_arguments")
        self.assertEqual((await self.call("one", "resume_tool"))["code"], "call_not_waiting_for_activation")
        self.assertTrue(self.dispatched.empty())
        await self.call("one")
        self.assertEqual((await self.call("one", run_id="other"))["code"], "call_id_conflict")
        await self.socket.send('{"v":2,"type":"execute_tool"}')
        await asyncio.wait_for(self.socket.wait_closed(), 3)
        self.assertEqual(self.socket.close_code, 1002)

    async def test_document_change_and_close(self):
        snapshot = {"documents": [{"id": "a", "name": "A"}], "active_document_id": "a"}
        self.adapter.documents_changed(snapshot)
        self.assertEqual((await self.read())["active_document_id"], "a")
        self.adapter.documents_changed(snapshot)
        self.adapter.documents_changed(self.empty)
        self.assertEqual((await self.read())["documents"], [])

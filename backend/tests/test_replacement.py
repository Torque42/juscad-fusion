import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from backend.agent import ToolError, execute, validate_call


class ReplacementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.args = {"occurrence_ref": {"document_id": "assembly", "entity_token": "placement"},
                     "replacement_version_id": "library-v3"}

    def test_requires_both_discovered_identities(self):
        for refs, versions in ((set(), {"library-v3"}), ({("assembly", "placement")}, {"library-v2"})):
            with self.assertRaises(ToolError):
                validate_call("replace_component", self.args, {}, refs, {}, versions=versions)

    async def send_reply(self, reply):
        store = AsyncMock()
        store.add_call.return_value = "call"
        store.dispatch.return_value = True
        session = SimpleNamespace(pending=None, snapshot={}, socket=AsyncMock())
        task = asyncio.create_task(execute(store, session, "run", "replace_component", self.args, "Assembly"))
        await asyncio.sleep(0)
        await session.pending.events.put((self, reply))
        return store, task

    async def test_preflight_can_be_reported_to_model(self):
        reason = "Replacement did not start: Attached joints or rigid groups: Hinge"
        store, task = await self.send_reply({"type": "tool_result", "error": reason})
        with self.assertRaises(ToolError) as outcome:
            await task
        self.assertEqual(outcome.exception.output["execution"], "not_started")
        store.finish_edit.assert_not_awaited()

    async def test_uncertain_write_and_wrong_version_stop_run(self):
        for reply in ({"type": "tool_status", "status": "unknown"},
                      {"type": "tool_result", "error": "fusion_edit_unverified"},
                      {"type": "tool_result", "result": {"before": "a", "after": "b",
                       "version_id": "wrong", "siblings_verified": 0}}):
            store, task = await self.send_reply(reply)
            self.assertIsNone(await task)
            store.finish_edit.assert_awaited_once()
            self.assertTrue(store.finish_edit.await_args.kwargs["uncertain"])

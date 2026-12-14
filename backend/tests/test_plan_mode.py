import unittest
from unittest.mock import AsyncMock

from backend.agent import ToolError, execute


class PlanModePolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocks_changes_before_creating_a_dispatchable_call(self):
        store = AsyncMock()
        cases = {
            "check_motion": {}, "select_entities": {}, "open_saved_design": {}, "unknown_tool": {},
            "resolve_parameter_warning": {}, "set_parameter": {}, "save_design": {}, "update_plan": {},
            "update_component_link": {"expected_update_id": "a" * 64},
            "set_body_material": {"expected_change_id": "b" * 64},
        }
        for tool, args in cases.items():
            with self.subTest(tool=tool), self.assertRaises(ToolError) as caught:
                await execute(store, None, "run", tool, args, mode="plan")
            self.assertEqual(caught.exception.output["execution"], "rejected_before_execution")
        store.add_call.assert_not_awaited()

    async def test_preview_arguments_pass_the_mode_check(self):
        for tool, key in (("update_component_link", "expected_update_id"), ("set_body_material", "expected_change_id")):
            with self.subTest(tool=tool):
                store = AsyncMock()
                store.add_call.side_effect = RuntimeError("Dispatch path reached")
                with self.assertRaisesRegex(RuntimeError, "Dispatch path reached"):
                    await execute(store, None, "run", tool, {key: None}, mode="plan")
                store.add_call.assert_awaited_once()

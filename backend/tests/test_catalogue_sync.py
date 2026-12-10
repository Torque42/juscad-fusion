"""Guard the hand-maintained lists that the adapter and the backend must agree on.

A tool reaches Fusion only if it is declared in three places: the schema the model
sees (``agent.TOOL_DESCRIPTIONS``), the adapter's accept list (``transport.TOOLS``),
and the implementation on each side. Nothing links the first two, so adding a tool
to one alone fails at run time, in front of an engineer, rather than here.
"""

import unittest

from adapter.JusCADAdapter import assembly_checks as adapter_assembly
from adapter.JusCADAdapter.transport import TOOLS as ADAPTER_TOOLS
from backend import assembly_checks as backend_assembly
from backend.agent import LOCAL_TOOLS, TOOL_DESCRIPTIONS, TOOLS


class ToolCatalogueTests(unittest.TestCase):
    def test_every_dispatched_tool_is_accepted_by_the_adapter(self):
        dispatched = set(TOOL_DESCRIPTIONS) - set(LOCAL_TOOLS)
        missing = sorted(dispatched - set(ADAPTER_TOOLS))
        self.assertEqual(missing, [], f"The model can call {missing}, but the adapter rejects them. "
                                      "Add each to TOOLS in adapter/JusCADAdapter/transport.py, "
                                      "or to LOCAL_TOOLS in backend/agent.py if the backend answers it.")

    def test_the_adapter_accepts_nothing_the_model_cannot_call(self):
        unreachable = sorted(set(ADAPTER_TOOLS) - set(TOOL_DESCRIPTIONS))
        self.assertEqual(unreachable, [], f"The adapter accepts {unreachable}, which no model tool declares. "
                                          "Add a TOOL_DESCRIPTIONS entry in backend/agent.py, or drop it "
                                          "from TOOLS in adapter/JusCADAdapter/transport.py.")

    def test_locally_answered_tools_are_never_sent_to_fusion(self):
        leaked = sorted(set(LOCAL_TOOLS) & set(ADAPTER_TOOLS))
        self.assertEqual(leaked, [], f"{leaked} are answered by the backend but also accepted by the adapter. "
                                     "One of the two is wrong.")

    def test_locally_answered_tools_are_declared_to_the_model(self):
        # Guards LOCAL_TOOLS itself: a renamed tool would silently stop being exempted
        # above, and this suite would then pass while the catalogue had drifted.
        undeclared = sorted(set(LOCAL_TOOLS) - set(TOOL_DESCRIPTIONS))
        self.assertEqual(undeclared, [], f"LOCAL_TOOLS names {undeclared}, which TOOL_DESCRIPTIONS "
                                         "does not declare. Rename or remove them in backend/agent.py.")

    def test_every_declared_tool_reaches_the_model_with_a_schema(self):
        self.assertEqual([tool["name"] for tool in TOOLS], list(TOOL_DESCRIPTIONS))
        for tool in TOOLS:
            with self.subTest(tool=tool["name"]):
                self.assertTrue(tool["description"].strip(), "An empty description tells the model nothing.")
                self.assertFalse(tool["parameters"]["additionalProperties"])


class AssemblyCheckTests(unittest.TestCase):
    def test_check_names_agree(self):
        # The adapter emits findings under these names; the backend validates them
        # against a Literal. A name added to one side alone fails validation at run time.
        self.assertEqual(tuple(adapter_assembly.CHECKS), tuple(backend_assembly.CHECKS))

    def test_group_previews_name_real_checks(self):
        unknown = sorted(set(adapter_assembly.GROUP_PREVIEW) - set(adapter_assembly.CHECKS))
        self.assertEqual(unknown, [], f"GROUP_PREVIEW configures {unknown}, which are not checks.")


if __name__ == "__main__":
    unittest.main()

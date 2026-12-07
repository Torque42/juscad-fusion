import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from adapter.JusCADAdapter.configuration_switch import switch_component_configuration
from adapter.JusCADAdapter.inspection import InspectionError


def matrix(translation=0):
    return Obj(asArray=lambda: [1, 0, 0, translation, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1])


class ConfigurationSwitchTests(unittest.TestCase):
    def setUp(self):
        fusion = Obj(ConfigurationTopTable=Obj(cast=lambda table: table), PatternEntityTypes=Obj(),
                     FeatureHealthStates=Obj(SuppressedFeatureHealthState=1, RolledBackFeatureHealthState=2))
        modules = patch.dict("sys.modules", {"adsk.fusion": fusion})
        modules.start()
        self.addCleanup(modules.stop)
        self.small = Obj(id="small", name="20 mm")
        self.large = Obj(id="large", name="40 mm")
        rows = Obj(itemById={"small": self.small, "large": self.large}.get)
        self.source = Obj(id="file", versionId="v1", configurationTable=Obj(rows=rows))
        self.target = self.occurrence("target")
        self.sibling = self.occurrence("sibling")
        self.target.switchConfiguration = Mock(side_effect=self.apply)
        occurrences = [self.target, self.sibling]
        self.root = Obj(occurrences=occurrences, allOccurrences=occurrences, features=[],
                        allAssemblyConstraints=[], allAssemblyConstraintSets=[], allTangentRelationships=[])
        tokens = {"target": [self.target], "sibling": [self.sibling]}
        self.doc = Obj(design=Obj(rootComponent=self.root, findEntityByToken=lambda token: tokens.get(token, []),
                                  computeAll=Mock(return_value=True)))
        self.args = {"entity_token": "target", "file_id": "file", "version_id": "v1", "row_id": "large"}

    def occurrence(self, name):
        return Obj(entityToken=name, fullPathName=name, isValid=True, isReferencedComponent=True, isConfiguration=True,
                   configurationRow=self.small, configuredDataFile=self.source, assemblyContext=None,
                   childOccurrences=[], joints=[], asBuiltJoints=[], rigidGroups=[], transform2=matrix(),
                   documentReference=Obj(dataFile=Obj(versionId="small-v1", isComplete=True, isConfiguration=True,
                                                      configurationRowId="small")))

    def apply(self, row):
        self.target.configurationRow = row
        self.target.documentReference.dataFile.versionId = "large-v1"
        self.target.documentReference.dataFile.configurationRowId = row.id
        return True

    def switch(self, **changes):
        return switch_component_configuration(self.doc, self.args | changes)

    def test_success_and_noop_verify_exact_placement(self):
        result = self.switch()
        self.assertEqual(result, {"status": "switched", "occurrence_path": "target", "previous_configuration": "20 mm",
                                  "configuration": "40 mm", "file_id": "file", "version_id": "v1", "row_id": "large",
                                  "siblings_verified": 1})
        self.assertIs(self.sibling.configurationRow, self.small)
        repeat = self.switch()
        self.assertEqual((repeat["status"], repeat["siblings_verified"]), ("already_configured", 0))
        self.target.switchConfiguration.assert_called_once_with(self.large)
        self.doc.design.computeAll.assert_called_once()

    def test_linked_version_and_row_require_exact_match_before_writing(self):
        for change, message in (({"version_id": "v2"}, "Update the link"), ({"file_id": "other"}, "configured source"),
                                ({"row_id": "unknown"}, "row is unavailable"), ({"entity_token": "stale"}, "entity_stale")):
            with self.subTest(change=change), self.assertRaisesRegex(InspectionError, "did not start: .*" + message):
                self.switch(**change)
        self.target.switchConfiguration.assert_not_called()

    def test_blocks_joints_and_relationships_with_unverified_scope(self):
        self.target.asBuiltJoints = [Obj(name="Hinge")]
        with self.assertRaisesRegex(InspectionError, "Attached joints or rigid groups: Hinge"):
            self.switch()
        self.target.asBuiltJoints.clear()
        self.root.allTangentRelationships = [Obj(name="Contact", isValid=True, isSuppressed=False,
                                                 healthState=0, assemblyContext=None)]
        with self.assertRaisesRegex(InspectionError, "tangent relationships could not be ruled out"):
            self.switch()
        self.target.switchConfiguration.assert_not_called()

    def test_poses_and_sibling_variants_are_verified_after_mutation(self):
        def changed_sibling(row):
            self.sibling.configurationRow = row
            return self.apply(row)

        self.target.switchConfiguration.side_effect = changed_sibling
        with self.assertRaisesRegex(RuntimeError, "sibling's reference, configuration, or placement changed"):
            self.switch()
        self.target.configurationRow = self.small
        self.target.documentReference.dataFile.configurationRowId = self.small.id
        self.sibling.configurationRow = self.small

        def moved_target(row):
            self.target.transform2 = matrix(2)
            return self.apply(row)

        self.target.switchConfiguration.side_effect = moved_target
        with self.assertRaisesRegex(RuntimeError, "target configuration and original placement"):
            self.switch()

    def test_suppressed_constraint_set_members_are_checked_for_the_target_scope(self):
        definition = Obj(entityOne=Obj(isValid=True, assemblyContext=self.target),
                         entityTwo=Obj(isValid=True, assemblyContext=self.sibling))
        member = Obj(name="Mate", isSuppressed=True, definition=definition)
        self.root.allAssemblyConstraintSets = [Obj(name="Set", isValid=True, isSuppressed=True, assemblyContext=None,
                                                   assemblyConstraints=[member])]
        with self.assertRaisesRegex(InspectionError, "Attached assembly constraints"):
            self.switch()
        self.target.switchConfiguration.assert_not_called()
        definition.entityOne.assemblyContext = self.sibling
        self.assertEqual(self.switch()["status"], "switched")

    def test_checks_generated_reference_after_change(self):
        def staged_only(row):
            self.target.configurationRow = row
            return True

        self.target.switchConfiguration.side_effect = staged_only
        with self.assertRaisesRegex(ValueError, "confirm the linked configuration row"):
            self.switch()

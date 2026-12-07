import sys
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from adapter.JusCADAdapter.component_link_update import update_component_link
from adapter.JusCADAdapter.edit_previews import EditPreviews
from adapter.JusCADAdapter.inspection import InspectionError


STATES = Obj(HealthyFeatureHealthState=0, WarningFeatureHealthState=1, ErrorFeatureHealthState=2,
             SuppressedFeatureHealthState=3, RolledBackFeatureHealthState=4)


def matrix(x):
    return Obj(asArray=lambda: [1, 0, 0, x, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1])


class ComponentLinkUpdateTests(unittest.TestCase):
    class Reference(Obj):
        @property
        def version(self):
            return self.dataFile.versionNumber

        @version.setter
        def version(self, version):
            self.write(version)

    def setUp(self):
        fusion = Obj(FeatureHealthStates=STATES, ConfigurationTopTable=Obj(cast=lambda table: table),
                     TimelineGroup=Obj(cast=lambda entry: entry))
        modules = patch.dict(sys.modules, {"adsk": Obj(fusion=fusion), "adsk.fusion": fusion})
        modules.start()
        self.addCleanup(modules.stop)
        self.entities = {}
        self.root = Obj(name="Assembly", occurrences=[], joints=[], asBuiltJoints=[])
        self.design = Obj(rootComponent=self.root, timeline=[], computeAll=Mock(return_value=True),
                          findEntityByToken=lambda token: [self.entities[token]] if token in self.entities else [])
        self.doc = Obj(name="Assembly", design=self.design, isSaved=False)
        self.app = Obj(activeDocument=self.doc, isOffLine=False, userInterface=Obj(activeCommand="SelectCommand"))
        self.old = Obj(id="source", versionId="v1", versionNumber=1)
        self.latest = Obj(id="source", versionId="v2", versionNumber=2, name="Block", isComplete=True)
        self.old.latestVersion = self.latest
        self.latest.latestVersion = self.latest
        self.ref = self.Reference(parentDocument=self.doc, dataFile=self.old, write=Mock(side_effect=self.advance))
        self.plans = EditPreviews()
        self.first = self.placement("Block:1")
        self.second = self.placement("Block:2")
        self.local = self.placement("Anchor:1", ref=False)
        self.joint = Obj(name="Hinge", entityToken="joint", healthState=0, errorOrWarningMessage="", isValid=True)
        self.root.joints.append(self.joint)
        self.entities["joint"] = self.joint

    def placement(self, path, *, ref=True):
        occ = Obj(isValid=True, fullPathName=path, entityToken=path, isReferencedComponent=ref,
                  isConfiguration=False, assemblyContext=None, transform2=matrix(0),
                  documentReference=self.ref if ref else None, childOccurrences=[],
                  component=Obj(name=path, joints=[], asBuiltJoints=[]))
        self.root.occurrences.append(occ)
        self.entities[path] = occ
        return occ

    def advance(self, version):
        self.assertEqual(version, 2)
        self.ref.dataFile = self.latest
        return True

    def call(self, expected=None, *, entity_token="Block:1"):
        return update_component_link(self.app, self.doc, "doc",
                                     {"entity_token": entity_token, "expected_update_id": expected}, self.plans)

    def test_preview_is_read_only_and_scopes_shared_placements(self):
        self.app.activeDocument = Obj()
        preview = self.call()
        self.assertEqual(preview["affected_placements"], ["Block:1", "Block:2"])
        self.assertEqual((preview["from_version"], preview["to_version"]), (1, 2))
        self.assertEqual(self.call(entity_token="Block:2"), preview)
        with self.assertRaisesRegex(InspectionError, "Activate the target assembly"):
            self.call(preview["update_id"])
        self.ref.write.assert_not_called()
        self.design.computeAll.assert_not_called()

    def test_version_and_scope_must_match_confirmed_preview(self):
        plan = self.call()
        extra = self.placement("Block:3")
        with self.assertRaisesRegex(InspectionError, "Preview again"):
            self.call(plan["update_id"])
        self.root.occurrences.remove(extra)
        self.latest.versionId = "v3"
        self.latest.versionNumber = 3
        with self.assertRaisesRegex(InspectionError, "Preview again"):
            self.call(plan["update_id"])
        self.ref.write.assert_not_called()

    def test_healthy_joint_movement_succeeds_and_noop_never_writes(self):
        def advance(version):
            self.second.transform2 = matrix(0.1)
            return self.advance(version)

        self.ref.write.side_effect = advance
        result = self.call(self.call()["update_id"])
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["moved_placements"], ["Block:2"])
        self.assertEqual(result["issues"], [])
        self.assertEqual(self.call()["status"], "already_current")
        self.ref.write.assert_called_once_with(2)

    def test_same_name_replacement_cannot_inherit_a_preview(self):
        old_plan = self.call()
        self.root.occurrences.remove(self.second)
        self.entities.pop("Block:2")
        replacement = self.placement("replacement-token")
        replacement.fullPathName = "Block:2"
        with self.assertRaisesRegex(InspectionError, "Preview again"):
            self.call(old_plan["update_id"])
        self.assertNotEqual(self.call()["update_id"], old_plan["update_id"])
        self.ref.write.assert_not_called()

    def test_collapsed_group_errors_are_reported_even_with_identical_joint_diagnostic(self):
        feature = Obj(isGroup=False, healthState=0, name="Extrude", entity=object(), errorOrWarningMessage="")
        group = Obj(isGroup=True, count=1, item=lambda index: feature)
        self.design.timeline.append(group)

        def advance(version):
            feature.healthState = self.joint.healthState = 2
            feature.errorOrWarningMessage = self.joint.errorOrWarningMessage = "Compute failed"
            return self.advance(version)

        self.ref.write.side_effect = advance
        result = self.call(self.call()["update_id"])
        self.assertEqual(result["status"], "inspection_required")
        self.assertEqual([item["feature"] for item in result["issues"]], ["Assembly / Hinge (standard)", "Extrude"])

    def test_unreadable_timeline_health_after_writing_is_unverified(self):
        feature = Obj(isGroup=False, healthState=0, name="Extrude")
        self.design.timeline.append(feature)

        def advance(version):
            feature.healthState = 99
            return self.advance(version)

        self.ref.write.side_effect = advance
        with self.assertRaisesRegex(ValueError, "health of an assembly feature"):
            self.call(self.call()["update_id"])

    def test_reports_warnings_and_requires_inspection_for_new_errors(self):
        for state, severity, status in ((1, "warning", "updated"), (2, "error", "inspection_required")):
            with self.subTest(severity=severity):
                self.ref.dataFile = self.old
                self.joint.healthState = 0

                def advance(version):
                    self.joint.healthState = state
                    self.joint.errorOrWarningMessage = "Joint could not align"
                    return self.advance(version)

                self.ref.write.side_effect = advance
                result = self.call(self.call()["update_id"])
                self.assertEqual(result["status"], status)
                self.assertEqual(result["issues"], [{"feature": "Assembly / Hinge (standard)",
                                                      "message": "Joint could not align", "severity": severity}])

    def test_removed_joint_or_unrelated_link_change_fails_verification(self):
        for remove_joint in (True, False):
            with self.subTest(remove_joint=remove_joint):
                self.root.joints[:] = [self.joint]
                self.ref.dataFile = self.old
                self.local.isReferencedComponent = not remove_joint
                other = Obj(id="other", versionId="other-v1", versionNumber=1)
                self.local.documentReference = Obj(parentDocument=self.doc, dataFile=other)

                def advance(version):
                    if remove_joint:
                        self.root.joints.clear()
                    else:
                        other.versionId = "other-v2"
                    return self.advance(version)

                self.ref.write.side_effect = advance
                with self.assertRaisesRegex(RuntimeError, "joint inventory changed|outside the confirmed set"):
                    self.call(self.call()["update_id"])

    def test_configured_update_requires_current_row_in_new_source(self):
        self.old.configurationTable = None
        self.latest.configurationTable = Obj(rows=Obj(itemById={}.get))
        variant = Obj(id="generated", versionId="generated-v1", isConfiguration=True, configurationRowId="row-a")
        self.ref.dataFile = variant
        for occ in (self.first, self.second):
            occ.isConfiguration = True
            occ.configuredDataFile = self.old
        with self.assertRaisesRegex(InspectionError, "configuration row is absent"):
            self.call()
        self.ref.write.assert_not_called()
        row = Obj(id="row-a", name="Narrow")
        self.latest.configurationTable.rows.itemById = {row.id: row}.get
        expected = self.call()["update_id"]

        def switch_wrong_row(version):
            variant.configurationRowId = "row-b"
            for occ in (self.first, self.second):
                occ.configuredDataFile = self.latest
            return True

        self.ref.write.side_effect = switch_wrong_row
        with patch("adapter.JusCADAdapter.component_link_update._configured_version", return_value=("generated-v2", 2)):
            with self.assertRaisesRegex(RuntimeError, "expected version and configuration"):
                self.call(expected)

    def test_configuration_has_its_own_version_number_and_is_rescoped_before_write(self):
        row = Obj(id="row-a", name="Narrow")
        self.latest.configurationTable = Obj(rows=Obj(itemById={row.id: row}.get))
        variant = Obj(id="generated", versionId="generated-v3", isConfiguration=True, configurationRowId=row.id)
        self.ref.dataFile = variant
        for occ in (self.first, self.second):
            occ.isConfiguration = True
            occ.configuredDataFile = self.old
        expected = self.call()["update_id"]

        def advance(version):
            self.assertEqual(version, 4)
            variant.versionId = "generated-v4"
            for occ in (self.first, self.second):
                occ.configuredDataFile = self.latest

        self.ref.write.side_effect = advance
        module = "adapter.JusCADAdapter.component_link_update._configured_version"
        with patch(module, return_value=("generated-v4", 4)) as resolve:
            result = self.call(expected)
        self.assertEqual((result["status"], result["to_version"], result["configuration"]), ("updated", 2, "Narrow"))
        resolve.assert_called_once_with(self.app, self.doc, row, "source", "v2", "generated")

        variant.versionId = "generated-v3"
        for occ in (self.first, self.second):
            occ.configuredDataFile = self.old
        self.ref.write.reset_mock()

        def changed_version(*_args):
            self.latest.versionId = "v3"
            self.latest.versionNumber = 3
            return "generated-v4", 4

        with patch(module, side_effect=changed_version):
            with self.assertRaisesRegex(InspectionError, "Preview again"):
                self.call(expected)
        self.ref.write.assert_not_called()

    def test_a_command_starting_after_preflight_still_blocks_the_write(self):
        def start_command():
            self.app.userInterface.activeCommand = "Extrude"
            return iter(())

        class Timeline:
            def __iter__(self):
                return start_command()

        self.design.timeline = Timeline()
        with self.assertRaisesRegex(InspectionError, "finish Fusion command Extrude"):
            self.call(self.call()["update_id"])
        self.ref.write.assert_not_called()

    def test_offline_unprocessed_and_read_only_are_preflight(self):
        self.app.isOffLine = True
        with self.assertRaisesRegex(InspectionError, "Connect Fusion"):
            self.call()
        self.app.isOffLine = False
        self.latest.isComplete = False
        with self.assertRaisesRegex(InspectionError, "fully processed"):
            self.call()
        self.latest.isComplete = True
        self.doc.isSaved = True
        self.doc.dataFile = Obj(isReadOnly=True)
        with self.assertRaisesRegex(InspectionError, "read-only"):
            self.call(self.call()["update_id"])
        self.ref.write.assert_not_called()

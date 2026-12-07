"""Exercise the real Fusion handler with controlled document changes between dispatch and execution."""

import importlib
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch


class DesignDocument:
    documentReferences = SimpleNamespace(count=0)

    def __init__(self, name, *, visible=True):
        self.name = name
        self.isValid = True
        self.isVisible = visible
        self.dataFile = None

    @staticmethod
    def cast(item):
        return item if isinstance(item, DesignDocument) else None


class LoadedReference(DesignDocument):
    @property
    def documentReferences(self):
        raise RuntimeError("Cannot get documentReferences of a non-top-level document.")


class FusionInventoryTests(unittest.TestCase):
    def setUp(self):
        core = SimpleNamespace(DocumentEventHandler=object, CustomEventHandler=object)
        fusion = SimpleNamespace(FusionDocument=DesignDocument, ParameterValueTypes=SimpleNamespace(NumericParameterValueType=0),
                                 ModelParameter=SimpleNamespace(cast=lambda p: p if hasattr(p, "createdBy") else None))
        adsk = SimpleNamespace(core=core, fusion=fusion)
        with patch.dict(sys.modules, {"adsk": adsk, "adsk.core": core, "adsk.fusion": fusion}):
            module = importlib.import_module("adapter.JusCADAdapter.JusCADAdapter")
        self.module = module
        self.app = SimpleNamespace(activeDocument=None, documents=[], fireCustomEvent=Mock(), log=Mock())
        self.adapter = module.FusionAdapter(self.app)
        self.adapter.client = Mock()
        self.handler = module.Execute(self.adapter)

    def save_fixture(self):
        target, other = DesignDocument("Same"), DesignDocument("Same")
        for doc in (target, other):
            doc.isSaved = doc.isModified = True
            doc.dataFile = SimpleNamespace(isReadOnly=False)
            doc.save = Mock(return_value=True)
            doc.saveAs = Mock()
        self.app.documents = [target, other]
        self.app.activeDocument = target
        self.app.userInterface = SimpleNamespace(activeCommand="SelectCommand", activeSelections=object())
        target_id = self.adapter.snapshot()["active_document_id"]
        self.adapter.client.session = "session"
        self.adapter.wake("save", "save_design", target_id)
        _, payload = self.app.fireCustomEvent.call_args.args
        self.assertEqual(json.loads(payload), ["save", "save_design", target_id, {}, "session"])
        return target, other, target_id, payload

    def save_outcome(self, payload):
        self.handler.notify(SimpleNamespace(additionalInfo=payload))
        return self.adapter.client.finished.call_args.args[1]

    def test_save_targets_original_open_document_after_tab_switch(self):
        target, other, target_id, payload = self.save_fixture()
        self.app.activeDocument = other
        selection = self.app.userInterface.activeSelections
        def save(_description):
            target.isModified = False
            return True
        target.save.side_effect = save

        self.assertEqual(self.save_outcome(payload)["result"],
                         {"status": "saved", "document_name": "Same", "document_id": target_id,
                          "cloud_completion": "unverified"})
        self.assertEqual(self.save_outcome(payload)["result"]["status"], "already_saved")
        target.save.assert_called_once()
        target.saveAs.assert_not_called()
        other.save.assert_not_called()
        self.assertTrue(other.isModified)
        self.assertIs(self.app.activeDocument, other)
        self.assertIs(self.app.userInterface.activeSelections, selection)

    def test_save_no_ops_and_explicit_refusal(self):
        target, _, _, payload = self.save_fixture()
        target.isSaved = False
        target.isModified = False
        self.assertEqual(self.save_outcome(payload)["result"]["status"], "first_save_required")
        target.isSaved = True
        self.assertEqual(self.save_outcome(payload)["result"]["status"], "already_saved")
        target.isModified = True
        target.dataFile.isReadOnly = True
        self.assertEqual(self.save_outcome(payload)["result"]["status"], "read_only")
        target.dataFile.isReadOnly = False
        self.app.userInterface.activeCommand = "SketchLine"
        self.assertEqual(self.save_outcome(payload)["result"]["command_id"], "SketchLine")
        self.app.userInterface.activeCommand = "SelectCommand"
        self.adapter.pending_edit = ("parameter", self.adapter.open_documents[0][1], object())
        self.assertIn("awaiting a decision", self.save_outcome(payload)["error"])
        self.adapter.pending_edit = None
        target.save.assert_not_called()
        target.saveAs.assert_not_called()

        target.save.return_value = False
        self.assertEqual(self.save_outcome(payload)["result"]["status"], "refused")
        target.save.assert_called_once()

    def test_save_unknown_or_closed_target_cannot_be_redirected(self):
        target, other, _, payload = self.save_fixture()
        target.save.side_effect = RuntimeError("Native save yielded no outcome")
        self.assertEqual(self.save_outcome(payload), {"error": "fusion_edit_unverified"})
        target.save.side_effect = None
        self.assertEqual(self.save_outcome(payload)["result"]["status"], "inspection_required")
        self.app.documents[0] = DesignDocument(target.name)
        self.app.activeDocument = other
        self.assertEqual(self.save_outcome(payload), {"error": "document_closed"})
        self.assertEqual(target.save.call_count, 2)
        other.save.assert_not_called()

    def test_active_command_blocks_edits_at_execution_without_calling_fusion_mutators(self):
        target_doc = DesignDocument("Target")
        foreground = DesignDocument("Foreground")
        self.app.documents = [target_doc, foreground]
        self.app.activeDocument = foreground
        selection = object()
        self.app.userInterface = SimpleNamespace(activeCommand="SelectCommand", activeSelections=selection)
        self.app.data = object()
        self.adapter.client.session = "session"
        target = self.adapter.snapshot()["documents"][0]["id"]
        tools = {
            "replace_component": "Replacement did not start",
            "insert_linked_component": "Component insertion did not start",
            "switch_component_configuration": "Configuration switch did not start",
            "set_component_visibility": "Component visibility change did not start",
            "set_component_isolation": "Component isolation change did not start",
            "set_joint_limits": "Joint limits were not edited",
            "check_motion": "Sweep did not start",
        }

        for tool, preflight_message in tools.items():
            with self.subTest(tool=tool), patch.object(self.module, tool, return_value={}) as mutate:
                self.app.userInterface.activeCommand = "SelectCommand"
                self.adapter.wake("blocked", tool, target, {})
                _, payload = self.app.fireCustomEvent.call_args.args
                self.app.userInterface.activeCommand = "Extrude"
                self.handler.notify(SimpleNamespace(additionalInfo=payload))
                self.adapter.client.finished.assert_called_with("blocked", {
                    "error": f"{preflight_message}: finish Fusion command Extrude",
                    "code": "fusion_command_active",
                    "command_id": "Extrude",
                })
                mutate.assert_not_called()
                self.assertEqual(self.app.userInterface.activeCommand, "Extrude")
                self.assertIs(self.app.userInterface.activeSelections, selection)
                self.assertIs(self.app.activeDocument, foreground)

                self.app.userInterface.activeCommand = "SelectCommand"
                self.adapter.wake("ready", tool, target, {})
                _, payload = self.app.fireCustomEvent.call_args.args
                self.handler.notify(SimpleNamespace(additionalInfo=payload))
                args = (self.app.data, target_doc, {}) if tool in ("replace_component", "insert_linked_component") else (target_doc, {})
                if tool in ("set_component_visibility", "set_component_isolation"):
                    args = (target_doc, self.app.userInterface, {})
                mutate.assert_called_once_with(*args)
                self.adapter.client.finished.assert_called_with("ready", {"result": {}})

    def test_link_preview_is_read_only_while_active_command_blocks_apply(self):
        _, _, target, _ = self.save_fixture()
        self.app.userInterface.activeCommand = "Extrude"
        args = {"entity_token": "placement", "expected_update_id": None}
        with patch.object(self.module, "update_component_link", return_value={"status": "preview"}) as update:
            self.adapter.wake("preview", "update_component_link", target, args)
            _, payload = self.app.fireCustomEvent.call_args.args
            self.assertEqual(len(json.loads(payload)), 4)
            self.handler.notify(SimpleNamespace(additionalInfo=payload))
            self.adapter.client.finished.assert_called_with("preview", {"result": {"status": "preview"}})
            self.adapter.wake("apply", "update_component_link", target, args | {"expected_update_id": "a" * 64})
            _, payload = self.app.fireCustomEvent.call_args.args
            self.assertEqual(len(json.loads(payload)), 5)
            self.handler.notify(SimpleNamespace(additionalInfo=payload))
            self.assertEqual(self.adapter.client.finished.call_args.args[1]["code"], "fusion_command_active")
            update.assert_called_once()

    def test_active_command_does_not_block_active_document_read(self):
        self.app.activeDocument = DesignDocument("Target")
        self.app.userInterface = SimpleNamespace(activeCommand="Extrude")
        self.adapter.wake("read", "get_active_document_name")
        _, payload = self.app.fireCustomEvent.call_args.args
        self.handler.notify(SimpleNamespace(additionalInfo=payload))
        self.adapter.client.finished.assert_called_with("read", {"result": {"name": "Target"}})
        self.assertEqual(self.app.userInterface.activeCommand, "Extrude")

    def test_filters_hidden_invalid_and_non_design_documents(self):
        read = lambda: self.adapter.read_tool("list_open_documents")
        self.assertEqual(read(), {"documents": [], "active_document_id": None})
        visible = DesignDocument("Üntitled | 歯車")
        invalid = DesignDocument("Closed")
        invalid.isValid = False
        drawing = SimpleNamespace(isValid=True)
        self.app.documents = [drawing, invalid, DesignDocument("Hidden", visible=False), visible]
        self.app.activeDocument = drawing
        result = read()
        self.assertIsNone(result["active_document_id"])
        item, = result["documents"]
        self.assertEqual(item["name"], visible.name)
        self.app.activeDocument = visible
        visible.name = "Renamed"
        self.assertEqual(read(), {"documents": [{**item, "name": "Renamed"}], "active_document_id": item["document_id"]})
        visible.isValid = False
        reopened = DesignDocument("Renamed")
        self.app.documents = [reopened]
        self.app.activeDocument = reopened
        self.assertNotEqual(read()["active_document_id"], item["document_id"])

    def test_selection_and_active_doc_are_unchanged_and_each_call_reads_at_execution(self):
        first, second = DesignDocument("Same"), DesignDocument("Same")
        self.app.documents = [first, second]
        self.app.activeDocument = first
        selection = object()
        self.app.userInterface = SimpleNamespace(activeSelections=selection)
        initial = self.adapter.read_tool("list_open_documents")
        self.adapter.wake("new-call", "list_open_documents")
        _, payload = self.app.fireCustomEvent.call_args.args
        self.assertEqual(json.loads(payload), ["new-call", "list_open_documents", None, {}])
        self.app.activeDocument = second
        self.handler.notify(SimpleNamespace(additionalInfo=payload))
        call, outcome = self.adapter.client.finished.call_args.args
        self.assertEqual(call, "new-call")
        result = outcome["result"]
        self.assertEqual(result["documents"], initial["documents"])
        self.assertNotEqual(result["active_document_id"], initial["active_document_id"])
        self.assertEqual(result["active_document_id"], result["documents"][1]["document_id"])
        self.assertIs(self.app.activeDocument, second)
        self.assertIs(self.app.userInterface.activeSelections, selection)

    def test_linked_reference_is_not_a_target_until_a_standalone_tab_opens(self):
        file_id, _, _, target = self.open_fixture()
        assembly, linked = self.app.documents
        before = self.adapter.snapshot()
        assembly_id = before["active_document_id"]
        self.assertEqual(before["documents"], [{"id": assembly_id, "name": assembly.name}])
        self.adapter.open_documents.append((linked, "stale-linked-target"))
        with self.assertRaises(self.module.DocumentClosed):
            self.adapter.target_document("stale-linked-target")
        self.app.activeDocument = linked
        self.assertIsNone(self.adapter.snapshot()["active_document_id"])
        self.assertEqual(self.adapter.read_tool("get_active_document_name"), {"name": None})
        result = self.run_open(file_id)["result"]
        self.assertNotEqual(result["document_id"], "stale-linked-target")
        after = self.adapter.snapshot()
        self.assertEqual(after["documents"], [*before["documents"],
                                              {"id": result["document_id"], "name": target.name}])
        self.assertEqual(after["active_document_id"], result["document_id"])
        self.assertIs(self.adapter.target_document(result["document_id"]), target)
        self.assertIs(self.adapter.target_document(assembly_id), assembly)
        self.adapter.publish_documents()
        self.adapter.client.documents_changed.assert_called_once_with(after)

    def test_bad_document_handle_does_not_hide_other_open_tabs(self):
        class Unreadable(DesignDocument):
            @property
            def documentReferences(self):
                raise RuntimeError("Transient failure")

        unreadable = Unreadable("Unreadable")
        good = DesignDocument("Good")
        self.app.documents = [unreadable, good]
        self.app.activeDocument = good
        page = self.adapter.read_tool("list_open_documents")
        self.assertEqual([doc["name"] for doc in page["documents"]], ["Good"])
        self.assertEqual(page["active_document_id"], page["documents"][0]["document_id"])

    def test_stale_cached_handle_and_unreadable_name_do_not_break_snapshot(self):
        class Stale(DesignDocument):
            @property
            def isValid(self):
                raise RuntimeError("The native handle is stale")

        class Unnamed(DesignDocument):
            @property
            def name(self):
                raise RuntimeError("Name unavailable")

        good = DesignDocument("Good")
        self.app.documents = [good]
        self.app.activeDocument = good
        before = self.adapter.snapshot()
        good_id = before["active_document_id"]
        self.adapter.open_documents.insert(0, (object.__new__(Stale), "stale"))
        unnamed = object.__new__(Unnamed)
        unnamed.isValid = unnamed.isVisible = True
        self.app.documents.insert(0, unnamed)
        self.assertIs(self.adapter.target_document(good_id), good)
        self.adapter.publish_documents()
        self.adapter.client.documents_changed.assert_called_once_with(before)
        self.app.activeDocument = unnamed
        self.assertEqual(self.adapter.read_tool("get_active_document_name"), {"name": None})
        self.assertIsNone(self.adapter.snapshot()["active_document_id"])

    def test_temporary_classification_failure_keeps_the_document_id_and_pending_warning(self):
        class Recovering(DesignDocument):
            unavailable = False

            @property
            def documentReferences(self):
                if self.unavailable:
                    raise RuntimeError("Reference check temporarily failed")
                return SimpleNamespace(count=0)

        doc = Recovering("Assembly")
        self.app.documents = [doc]
        self.app.activeDocument = doc
        initial = self.adapter.snapshot()
        target = initial["active_document_id"]
        doc.unavailable = True
        self.assertEqual(self.adapter.snapshot(), {"active_document_id": None, "documents": []})
        with self.assertRaises(self.module.DocumentUnavailable):
            self.adapter.target_document(target)
        self.adapter.edit_session = "session"
        edit = Mock(after={"value": 2}, issues=[{"severity": "warning"}])
        edit.reply.return_value = {"status": "warning_pending", "reason": "document_unavailable"}
        self.adapter.pending_edit = ("call", target, edit)
        reply = self.adapter.edit_tool("session", "call", "resolve_parameter_warning", target, {"decision": "restore"})
        self.assertEqual(reply["reason"], "document_unavailable")
        edit.resolve.assert_not_called()
        self.assertEqual(self.adapter.pending_edit, ("call", target, edit))
        doc.unavailable = False
        self.assertEqual(self.adapter.snapshot(), initial)
        self.assertIs(self.adapter.target_document(target), doc)

    def test_unreadable_validity_preserves_identity_across_native_wrappers(self):
        class NativeWrapper(DesignDocument):
            def __init__(self, native):
                self.native = native
                self.isVisible = True
                self.name = "Assembly"

            @property
            def isValid(self):
                if self.native.unavailable:
                    raise RuntimeError("Validity temporarily unreadable")
                return True

            def __eq__(self, other):
                return isinstance(other, NativeWrapper) and self.native is other.native

        native = SimpleNamespace(unavailable=False)
        self.app.documents = [NativeWrapper(native)]
        initial = self.adapter.snapshot()
        target = initial["documents"][0]["id"]
        native.unavailable = True
        self.app.documents = [NativeWrapper(native)]
        with self.assertRaises(self.module.DocumentUnavailable):
            self.adapter.target_document(target)
        native.unavailable = False
        self.app.documents = [NativeWrapper(native)]
        self.assertEqual(self.adapter.snapshot(), initial)

    def test_document_status_is_read_fresh_without_adding_it_to_discovery_events(self):
        saved, draft = DesignDocument("Saved"), DesignDocument("Draft")
        saved.isSaved, saved.isModified = True, False
        saved.dataFile = SimpleNamespace(isReadOnly=True)
        draft.isSaved, draft.isModified = False, True
        self.app.documents = [saved, draft]
        self.app.activeDocument = draft
        before, unsaved = self.adapter.read_tool("list_open_documents")["documents"]
        self.assertEqual(tuple(before[k] for k in ("is_saved", "is_modified", "is_read_only")), (True, False, True))
        self.assertEqual(tuple(unsaved[k] for k in ("is_saved", "is_modified", "is_read_only")), (False, True, None))
        saved.isModified = True
        saved.dataFile = None
        after = self.adapter.read_tool("list_open_documents")["documents"][0]
        self.assertEqual(after, {**before, "is_modified": True, "is_read_only": None})
        self.assertNotIn("is_modified", self.adapter.snapshot()["documents"][0])

    def open_fixture(self):
        class Documents(list):
            open = Mock()

        file_id = "saved-file"
        latest = SimpleNamespace(id=file_id, versionId="v2", versionNumber=2, isComplete=True)
        older = SimpleNamespace(id=file_id, fileExtension="f3d", versionId="v1", versionNumber=1, latestVersion=latest)
        parent = DesignDocument("Assembly")
        linked = LoadedReference("Linked source")
        linked.dataFile = older
        target = DesignDocument("Saved part")
        target.dataFile = latest
        target.documentReferences = SimpleNamespace(count=0)
        target.isModified = False
        target.close = Mock()

        def activate():
            self.app.activeDocument = target
            return True

        def open_latest(file, visible):
            self.app.documents.append(target)
            return target

        target.activate = Mock(side_effect=activate)
        self.app.documents = Documents([parent, linked])
        self.app.documents.open.side_effect = open_latest
        self.app.data = SimpleNamespace(findFileById=Mock(return_value=older))
        self.app.activeDocument = parent
        self.app.userInterface = SimpleNamespace(activeCommand="SelectCommand")
        return file_id, older, latest, target

    def run_open(self, file_id):
        self.adapter.client.session = "session"
        self.adapter.wake("open", "open_saved_design", arguments={"file_id": file_id})
        _, payload = self.app.fireCustomEvent.call_args.args
        self.handler.notify(SimpleNamespace(additionalInfo=payload))
        return self.adapter.client.finished.call_args.args[1]

    def test_open_saved_uses_latest_when_a_linked_handle_claims_visibility(self):
        class UnreadableHiddenDocument(DesignDocument):
            @property
            def dataFile(self):
                raise RuntimeError("This hidden handle is unreadable")

            @dataFile.setter
            def dataFile(self, value):
                pass

        file_id, _, latest, target = self.open_fixture()
        self.app.documents.append(UnreadableHiddenDocument("Unrelated hidden document", visible=False))
        result = self.run_open(file_id)["result"]
        self.assertEqual({key: value for key, value in result.items() if key != "document_id"},
                         {"status": "opened", "file_id": file_id, "document_name": "Saved part",
                          "version": 2, "is_modified": False})
        self.assertEqual(result["document_id"], self.adapter.snapshot()["active_document_id"])
        self.assertIs(self.app.activeDocument, target)
        self.app.documents.open.assert_called_once_with(latest, True)
        target.close.assert_not_called()

    def test_open_saved_reuses_the_existing_dirty_tab_and_stable_document_id(self):
        file_id, older, _, target = self.open_fixture()
        target.dataFile = older
        target.isModified = True
        self.app.documents.append(target)
        first = self.run_open(file_id)["result"]
        second = self.run_open(file_id)["result"]
        self.assertEqual(first, second | {"status": "activated"})
        self.assertEqual(second["status"], "already_active")
        self.assertEqual((second["is_modified"], second["version"]), (True, 1))
        self.app.data.findFileById.assert_not_called()
        self.app.documents.open.assert_not_called()
        target.activate.assert_called_once()
        target.close.assert_not_called()

    def test_open_saved_preflights_command_and_ambiguous_tabs_before_opening(self):
        file_id, _, _, target = self.open_fixture()
        self.app.userInterface.activeCommand = "Extrude"
        outcome = self.run_open(file_id)
        self.assertEqual((outcome["code"], outcome["command_id"]), ("fusion_command_active", "Extrude"))
        self.app.userInterface.activeCommand = "SelectCommand"
        other = DesignDocument("Another tab")
        other.dataFile = target.dataFile
        other.documentReferences = SimpleNamespace(count=0)
        self.app.documents.extend([target, other])
        self.assertIn("Multiple standalone tabs", self.run_open(file_id)["error"])
        self.app.documents.open.assert_not_called()
        target.activate.assert_not_called()

    def test_open_saved_reports_missing_version_after_verified_activation(self):
        class MissingVersion(SimpleNamespace):
            @property
            def versionNumber(self):
                raise RuntimeError("Version unavailable")

        file_id, _, _, target = self.open_fixture()
        target.dataFile = MissingVersion(id=file_id, versionId="v1")
        self.app.documents.append(target)
        result = self.run_open(file_id)["result"]
        self.assertEqual(result["status"], "activated")
        self.assertIsNone(result["version"])
        self.assertIs(self.app.activeDocument, target)

    def test_saved_inspection_prefers_the_standalone_tab_over_a_loaded_link(self):
        file_id, _, _, target = self.open_fixture()
        self.run_open(file_id)
        target.isModified = True
        with self.module.saved_design(self.app, file_id, self.adapter.background_documents) as doc:
            self.assertIs(doc, target)
            self.assertTrue(doc.isModified)
        self.app.documents.open.assert_called_once()
        target.close.assert_not_called()

    def test_saved_read_uses_live_edits_and_releases_only_its_background_document(self):
        class Documents(list):
            open = Mock()

        class Collection(list):
            count = property(len)

        file_id = "saved-file"
        latest = SimpleNamespace(id=file_id, versionId="v2")
        older = SimpleNamespace(id=file_id, fileExtension="f3d", versionId="v1", latestVersion=latest)
        foreground = DesignDocument("Foreground")
        target = DesignDocument("Target")
        target.dataFile = older
        body = SimpleNamespace(name="Unsaved body name", isSolid=True, entityToken="body-token")
        target.design = SimpleNamespace(unitsManager=SimpleNamespace(defaultLengthUnits="mm"),
                                       rootComponent=SimpleNamespace(occurrences=[], bRepBodies=Collection([body])),
                                       findEntityByToken=lambda token: [])
        def close_target(save):
            target.isValid = False
            return True

        target.close = Mock(side_effect=close_target)
        self.app.documents = Documents([foreground, target])
        self.app.activeDocument = foreground
        self.app.data = SimpleNamespace(findFileById=Mock(return_value=older))

        def execute(tool, **args):
            self.handler.notify(SimpleNamespace(additionalInfo=json.dumps(["call", tool, None, args])))
            return self.adapter.client.finished.call_args.args[1]

        result = execute("get_design_summary", file_id=file_id)["result"]
        self.assertEqual(result["bodies"][0]["name"], body.name)
        self.assertEqual(result["bodies"][0]["ref"], {"file_id": file_id, "entity_token": "body-token"})
        self.app.data.findFileById.assert_not_called()
        self.app.documents.open.assert_not_called()
        target.close.assert_not_called()
        self.assertEqual(execute("inspect_entity", file_id=file_id, entity_token="stale"), {"error": "entity_stale"})
        target.close.assert_not_called()
        self.assertIs(self.app.activeDocument, foreground)

        self.app.documents.remove(target)
        target.dataFile = latest
        target.isVisible = False
        self.app.documents.open.return_value = target
        self.assertEqual(execute("inspect_entity", file_id=file_id, entity_token="stale"), {"error": "entity_stale"})
        self.app.documents.open.assert_called_once_with(latest, False)
        target.close.assert_called_once_with(False)
        target.isValid = True
        target.close.side_effect = None
        target.close.return_value = False
        self.assertEqual(execute("get_design_summary", file_id=file_id),
                         {"error": "Fusion could not close the background design"})
        self.assertIs(self.app.activeDocument, foreground)

    def test_saved_read_retries_owned_cleanup_before_opening_a_newer_version(self):
        class Documents(list):
            pass

        documents = Documents()
        file_id = "saved-file"
        older = SimpleNamespace(id=file_id, fileExtension="f3d", versionId="v1")
        latest = SimpleNamespace(id=file_id, fileExtension="f3d", versionId="v2")
        older.latestVersion = older
        latest.latestVersion = latest
        activate_hidden_on_open = False

        def open_version(file, visible):
            doc = DesignDocument(file.versionId, visible=visible)
            doc.dataFile = file
            doc.design = SimpleNamespace(unitsManager=SimpleNamespace(defaultLengthUnits="mm"),
                                         rootComponent=SimpleNamespace(occurrences=[], bRepBodies=MagicMock(count=0)))
            documents.append(doc)
            if activate_hidden_on_open:
                self.app.activeDocument = doc

            def close(save):
                documents.remove(doc)
                if self.app.activeDocument == doc:
                    self.app.activeDocument = None
                doc.isValid = False
                return True

            doc.close = Mock(side_effect=close if file is latest else None, return_value=False)
            doc.finish_close = close
            return doc

        documents.open = Mock(side_effect=open_version)
        self.app.documents = documents
        self.app.data = SimpleNamespace(findFileById=Mock(return_value=older))

        def read():
            self.handler.notify(SimpleNamespace(additionalInfo=json.dumps(
                ["call", "get_design_summary", None, {"file_id": file_id}])))
            return self.adapter.client.finished.call_args.args[1]

        expected_error = {"error": "Fusion could not close the background design"}
        self.assertEqual(read(), expected_error)
        old, = documents
        older.latestVersion = latest
        old.close.return_value = True
        self.assertEqual(read(), expected_error)
        self.assertEqual(old.close.call_count, 2)
        self.assertEqual(documents, [old])
        documents.open.assert_called_once_with(older, False)

        old.close.side_effect = old.finish_close
        self.assertEqual(read()["result"]["name"], "v2")
        documents.open.assert_called_with(latest, False)
        self.assertFalse(documents)

        for make_active in (False, True):
            with self.subTest(make_active=make_active):
                older.latestVersion = older
                self.assertEqual(read(), expected_error)
                live, = documents
                live.isVisible = not make_active
                if make_active:
                    self.app.activeDocument = live
                older.latestVersion = latest
                self.assertEqual(read()["result"]["name"], "v1")
                live.close.assert_called_once_with(False)
                self.assertEqual(documents, [live])
                live.finish_close(False)
                self.app.activeDocument = None

        activate_hidden_on_open = True
        older.latestVersion = older
        self.assertEqual(read(), expected_error)
        implicit, = documents
        self.assertIs(self.app.activeDocument, implicit)
        implicit.close.side_effect = implicit.finish_close
        older.latestVersion = latest
        self.assertEqual(read()["result"]["name"], "v2")
        self.assertIsNone(self.app.activeDocument)
        self.assertFalse(documents)

    def test_parameter_pages_skip_text_preserve_values_and_use_target_document(self):
        first, second = DesignDocument("Same"), DesignDocument("Same")
        rows = [SimpleNamespace(name=f"p{i}", expression="10 mm", unit="mm", value=1, valueType=0,
                                dependencyParameters=SimpleNamespace(count=0))
                for i in range(101)]
        rows[0].dependencyParameters = SimpleNamespace(count=2, item=[rows[1], rows[100]].__getitem__)
        rows[0].expression = "(p1 + p100) / 2"
        rows[5].dependencyParameters = SimpleNamespace(count=1, item=Mock(side_effect=RuntimeError))
        rows.insert(100, SimpleNamespace(valueType=1))
        rows.append(SimpleNamespace(valueType=1))
        rows[-2].createdBy = SimpleNamespace(parentSketch=SimpleNamespace(name="Pitch sketch"))
        manager = SimpleNamespace(convert=lambda value, src, dst: value * 10)
        first.design = SimpleNamespace(unitsManager=manager, allParameters=SimpleNamespace(count=len(rows), item=rows.__getitem__))
        self.app.documents = [first, second]
        self.app.activeDocument = second
        target = self.adapter.snapshot()["documents"][0]["id"]
        def read(offset):
            return self.adapter.read_tool("list_parameters", target, {"offset": offset})
        page = read(0)
        self.assertEqual(len(page["parameters"]), 100)
        self.assertEqual(page["next_offset"], 101)
        self.assertEqual(page["parameters"][0]["value"], 10)
        self.assertEqual(page["parameters"][0]["depends_on"], ["p1", "p100"])
        self.assertIsNone(page["parameters"][5]["depends_on"])
        rows[-2].name = "renamed_input"
        self.assertEqual(read(0)["parameters"][0]["depends_on"], ["p1", "renamed_input"])
        rows[-2].value = -0.1
        last = read(page["next_offset"])
        self.assertIsNone(last["next_offset"])
        self.assertEqual(last["parameters"], [{"name": "renamed_input", "depends_on": [], "value": -1, "unit": "mm",
                                               "expression": "10 mm", "owning_feature": "Pitch sketch"}])
        self.assertIsNone(page["parameters"][0]["owning_feature"])
        self.assertEqual(read(999)["parameters"], [])
        self.assertIs(self.app.activeDocument, second)

    def test_nested_formula_preserves_fusion_reported_upstream_parameters(self):
        def parameter(name, expression, value, *upstream):
            return SimpleNamespace(name=name, expression=expression, value=value, valueType=0, unit="mm",
                                   dependencyParameters=SimpleNamespace(count=len(upstream), item=upstream.__getitem__))

        thickness = parameter("plate_thickness", "4 mm", 0.4)
        width = parameter("gear_width", "plate_thickness * 2", 0.8, thickness)
        doubled = parameter("doubled_width", "gear_width * 2", 1.6, width, thickness)
        parameters = [thickness, width, doubled]
        doc = DesignDocument("Gear")
        doc.design = SimpleNamespace(allParameters=SimpleNamespace(count=len(parameters), item=parameters.__getitem__),
                                     unitsManager=SimpleNamespace(convert=lambda value, src, dst: value * 10))
        self.app.documents = [doc]
        self.app.activeDocument = doc
        target = self.adapter.snapshot()["active_document_id"]
        page = self.adapter.read_tool("list_parameters", target, {"offset": 0})
        rows = {row["name"]: row for row in page["parameters"]}
        self.assertEqual(rows["doubled_width"]["expression"], "gear_width * 2")
        self.assertCountEqual(rows["doubled_width"]["depends_on"], ["gear_width", "plate_thickness"])
        self.assertEqual(rows["gear_width"]["expression"], "plate_thickness * 2")
        self.assertEqual(rows["gear_width"]["depends_on"], ["plate_thickness"])
        self.assertEqual(rows["plate_thickness"]["depends_on"], [])

    def test_selection_uses_the_design_and_picks_at_execution(self):
        empty = {"document_id": None, "document_name": None, "items": [], "total": 0, "omitted": 0}
        self.assertEqual(self.adapter.read_tool("get_selection"), empty)
        first, second = DesignDocument("Same"), DesignDocument("Same")
        self.app.documents = [first, second]
        self.app.activeDocument = first
        self.app.userInterface = SimpleNamespace(activeSelections=SimpleNamespace(count=0))
        before = self.adapter.read_tool("get_selection")
        self.assertEqual(before["document_name"], "Same")
        self.assertIsNotNone(before["document_id"])
        self.assertEqual(before["total"], 0)
        self.adapter.wake("call", "get_selection")
        payload = self.app.fireCustomEvent.call_args.args[1]
        self.app.activeDocument = second
        picked = SimpleNamespace(objectType="adsk::fusion::BRepFace", entityToken="proxy-token")
        self.app.userInterface.activeSelections = SimpleNamespace(count=1, item=lambda i: SimpleNamespace(entity=picked))
        self.handler.notify(SimpleNamespace(additionalInfo=payload))
        result = self.adapter.client.finished.call_args.args[1]["result"]
        self.assertNotEqual(result["document_id"], before["document_id"])
        self.assertEqual(result["document_name"], second.name)
        self.assertEqual(result["items"], [{"type": picked.objectType, "label": None,
                         "ref": {"document_id": result["document_id"], "entity_token": "proxy-token"}}])

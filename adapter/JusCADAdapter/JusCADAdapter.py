"""Autodesk Fusion entry points and main-thread document access."""

import json
import os
import platform
import time
import traceback
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import adsk.core
import adsk.fusion

from .diagnostics import ADAPTER_BUILD, close_log, event as trace_event, open_log, tool_context
from .component_suppression import NOT_STARTED as SUPPRESSION_NOT_STARTED
from .component_suppression import SuppressionRolledBack, SuppressionUnverified, set_component_suppression
from .component_visibility import NOT_STARTED as VISIBILITY_NOT_STARTED, set_component_visibility
from .component_isolation import NOT_STARTED as ISOLATION_NOT_STARTED, set_component_isolation
from .files import catalogue, list_design_configurations
from .features import inspect_feature
from .configuration_switch import SWITCH_NOT_STARTED, switch_component_configuration
from .component_insertion import NOT_STARTED as INSERT_NOT_STARTED, insert_linked_component
from .component_links import list_component_links
from .component_link_update import NOT_STARTED as LINK_UPDATE_NOT_STARTED, update_component_link
from .edit_previews import EditPreviews
from .materials import NOT_STARTED as MATERIAL_NOT_STARTED, assign_material, search_materials
from .replacement import replace_component
from .design_summary import design_summary
from .bounding_boxes import get_bounding_boxes
from .body_edges import list_body_edges
from .body_faces import list_body_faces
from .body_holes import list_body_holes
from .body_topology import list_body_vertices
from .distance import measure_distance
from .angle import measure_angle
from .assembly_checks import check_assembly
from .interference import check_target_interference
from .inspection import READ_ERRORS, InspectionError, inspect_entity
from .parameter_edits import start_edit
from .joint_limits import set_joint_limits
from .motion import check_motion
from .joints import list_joints
from .timeline import list_timeline
from .parameters import list_parameters
from .physical_properties import get_physical_properties
from .save_design import save_design
from .saved_design import OPEN_NOT_STARTED, is_standalone_design, open_saved_design, saved_design
from .select_entities import ActivationRequired, select_entities, selection_document
from .selection import read_selection
from .sketches import list_sketch_entities, list_sketches
from .transport import Adapter


_instance = None
EDIT_TOOLS = {"set_parameter", "set_joint_limits", "replace_component", "switch_component_configuration", "check_motion",
              "resolve_parameter_warning", "save_design", "open_saved_design", "set_component_suppression",
              "insert_linked_component", "update_component_link", "set_component_visibility", "set_component_isolation",
              "set_body_material"}
EDIT_NOT_STARTED = {
    "open_saved_design": OPEN_NOT_STARTED,
    "insert_linked_component": INSERT_NOT_STARTED,
    "replace_component": "Replacement did not start",
    "switch_component_configuration": SWITCH_NOT_STARTED,
    "update_component_link": LINK_UPDATE_NOT_STARTED,
    "set_component_suppression": SUPPRESSION_NOT_STARTED,
    "set_component_visibility": VISIBILITY_NOT_STARTED,
    "set_component_isolation": ISOLATION_NOT_STARTED,
    "set_body_material": MATERIAL_NOT_STARTED,
    "set_joint_limits": "Joint limits were not edited",
    "check_motion": "Sweep did not start",
}


def backend_url():
    config = Path(__file__).with_name("config.json")
    url = os.getenv("JUSCAD_BACKEND_URL")
    if url is None and config.exists():
        url = json.loads(config.read_text(encoding="utf-8"))["backend_url"]
    url = url or "ws://127.0.0.1:47831"
    endpoint = urlsplit(url)
    local = endpoint.hostname in ("localhost", "127.0.0.1", "::1")
    if not endpoint.hostname or not (endpoint.scheme == "wss" or (local and endpoint.scheme == "ws")):
        raise ValueError("Use wss:// for a remote backend or ws:// for localhost.")
    return url


def is_edit_tool(tool, arguments):
    confirmation_key = {"update_component_link": "expected_update_id", "set_body_material": "expected_change_id"}.get(tool)
    return tool in EDIT_TOOLS and (confirmation_key is None or arguments[confirmation_key] is not None)


class DocumentChanged(adsk.core.DocumentEventHandler):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def notify(self, args):
        try:
            self.owner.publish_documents()
        except Exception:
            self.owner.app.log(traceback.format_exc())


class DocumentClosed(Exception):
    pass


class DocumentUnavailable(Exception):
    pass


class FusionCommandActive(Exception):
    def __init__(self, command_id, message):
        super().__init__(message)
        self.command_id = command_id


def document_flags(doc):
    flags = {}
    for key, property_name in (("is_saved", "isSaved"), ("is_modified", "isModified")):
        try:
            flags[key] = getattr(doc, property_name)
        except READ_ERRORS:
            flags[key] = None
    flags["is_read_only"] = None
    if flags["is_saved"] is not False:
        try:
            data_file = doc.dataFile
            if data_file:
                flags["is_read_only"] = data_file.isReadOnly
        except READ_ERRORS:
            pass
    return flags


class Execute(adsk.core.CustomEventHandler):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def notify(self, args):
        owner = self.owner
        if owner.client is None:
            return
        call, tool, target, arguments, *session = json.loads(args.additionalInfo)
        with tool_context(call, tool):
            self.execute(owner, call, tool, target, arguments, session)

    def execute(self, owner, call, tool, target, arguments, session):
        started = time.monotonic()
        trace_event("fusion.enter", target_document_id=target)
        try:
            if is_edit_tool(tool, arguments):
                value = owner.edit_tool(session[0], call, tool, target, arguments)
            elif tool == "select_entities":
                activate = arguments.get("activate_target")
                if activate is None:
                    doc = owner.target_document(target)
                else:
                    doc = selection_document(lambda: owner.target_document(target), owner.app.userInterface,
                                             activate=activate)
                value = select_entities(doc, target, owner.app.userInterface, arguments["tokens"],
                                        append=arguments.get("append", False))
            else:
                value = owner.read_tool(tool, target, arguments)
            result = {"result": value}
        except FusionCommandActive as exc:
            result = {"error": str(exc), "code": "fusion_command_active", "command_id": exc.command_id}
        except SuppressionRolledBack as exc:
            result = {"error": str(exc), "code": "suppression_rolled_back"}
        except SuppressionUnverified as exc:
            owner.app.log(traceback.format_exc())
            result = {"error": str(exc), "code": "suppression_unverified"}
        except ActivationRequired as exc:
            result = {"error": "activation_required", "activation_reason": str(exc)}
        except InspectionError as exc:
            result = {"error": str(exc)}
        except DocumentClosed:
            result = {"error": "document_closed"}
        except DocumentUnavailable:
            result = ({"error": "activation_required", "activation_reason": "document_unavailable"}
                      if tool == "select_entities" and arguments.get("activate_target") is True
                      else {"error": "document_unavailable"})
        except Exception as exc:
            owner.app.log(traceback.format_exc())
            trace_event("fusion.exception", tool_call_id=call, tool=tool, error_type=type(exc).__name__,
                        frames=[{"module": Path(f.filename).name, "function": f.name, "line": f.lineno}
                                for f in traceback.extract_tb(exc.__traceback__)])
            result = {"error": "fusion_edit_unverified" if session or tool == "select_entities" else "fusion_read_failed"}
        payload = result.get("result")
        trace_event("fusion.exit", returned_result="result" in result, status=payload.get("status") if isinstance(payload, dict) else None,
                    error_code=result.get("code"),
                    duration_ms=round((time.monotonic() - started) * 1000))
        owner.client.finished(call, result)


class FusionAdapter:
    def __init__(self, app):
        self.app = app
        self.log_state = None
        self.event_id = "JusCADAdapterExecute"
        self.custom_event = None
        self.handlers = []
        self.open_documents = []
        self.unavailable_documents = []
        self.background_documents = {}
        self.link_update_plans = EditPreviews()
        self.material_plans = EditPreviews()
        self.pending_edit = None
        self.edit_session = None
        self.client = None

    def active_design_document(self):
        try:
            doc = adsk.fusion.FusionDocument.cast(self.app.activeDocument)
            return doc if is_standalone_design(doc) else None
        except READ_ERRORS as exc:
            trace_event("fusion.document_classification_failed", error_type=type(exc).__name__)
            return None

    @staticmethod
    def same_document(first, second, *, require_valid=True):
        if first is second:
            return first is not None
        try:
            return bool(first and (not require_valid or first.isValid) and first == second)
        except READ_ERRORS:
            return False

    def snapshot(self):
        active = self.app.activeDocument
        previous = self.open_documents + self.unavailable_documents
        current = []
        unavailable = []
        documents = []
        active_id = None

        def existing_id(doc, *, require_valid=True):
            return next((key for old, key in previous if self.same_document(old, doc, require_valid=require_valid)), None)

        for item in self.app.documents:
            doc = item
            try:
                doc = adsk.fusion.FusionDocument.cast(item)
                if not is_standalone_design(doc):
                    continue
                name = doc.name
            except READ_ERRORS as exc:
                trace_event("fusion.document_classification_failed", error_type=type(exc).__name__)
                if (key := existing_id(doc, require_valid=False)) is not None:
                    unavailable.append((doc, key))
                continue
            doc_id = existing_id(doc)
            if doc_id is None:
                doc_id = uuid.uuid4().hex
            current.append((doc, doc_id))
            documents.append({"id": doc_id, "name": name})
            if self.same_document(active, doc):
                active_id = doc_id
        self.open_documents = current
        self.unavailable_documents = unavailable
        return {"active_document_id": active_id, "documents": documents}

    def target_document(self, target):
        self.snapshot()
        for doc, key in self.open_documents:
            if key == target:
                return doc
        if any(key == target for _, key in self.unavailable_documents):
            raise DocumentUnavailable()
        raise DocumentClosed()

    def edit_tool(self, session, call, tool, target, arguments):
        if self.edit_session != session:
            self.pending_edit = None
            self.edit_session = session
        try:
            doc = None if tool == "open_saved_design" else self.target_document(target)
        except DocumentUnavailable:
            if tool == "resolve_parameter_warning" and self.pending_edit and self.pending_edit[:2] == (call, target):
                edit = self.pending_edit[2]
                return edit.reply("warning_pending", current=edit.after, issues=edit.issues, reason="document_unavailable")
            raise
        if tool == "open_saved_design" and self.pending_edit:
            self.snapshot()
        if tool == "resolve_parameter_warning":
            command = self.app.userInterface.activeCommand
            if not self.pending_edit or self.pending_edit[:2] != (call, target):
                return {"status": "rejected", "reason": "no_pending_edit"}
            try:
                result = self.pending_edit[2].resolve(arguments["decision"], command)
            except Exception as exc:
                # The decision outcome could not be verified. Surface it for inspection.
                result = {"status": "inspection_required", "reason": str(exc)}
            if result["status"] != "warning_pending":
                self.pending_edit = None
            return result
        if self.pending_edit:
            _, pending_target, _ = self.pending_edit
            if any(key == pending_target for _, key in self.open_documents + self.unavailable_documents):
                if tool in EDIT_NOT_STARTED:
                    raise InspectionError(f"{EDIT_NOT_STARTED[tool]}: a parameter edit is awaiting a decision")
                if tool == "save_design":
                    raise InspectionError("Save did not start: a parameter edit is awaiting a decision.")
                return {"status": "rejected", "reason": "edit_waiting_for_decision"}
            self.pending_edit = None
        if tool == "save_design":
            return save_design(doc, target, self.app.userInterface)
        command = self.app.userInterface.activeCommand
        if command != "SelectCommand":
            if tool in EDIT_NOT_STARTED:
                # Keep the original error for backends that do not consume the code.
                raise FusionCommandActive(command, f"{EDIT_NOT_STARTED[tool]}: finish Fusion command {command}")
            return {"status": "rejected", "reason": "fusion_command_active", "command_id": command}
        if tool == "open_saved_design":
            opened, status = open_saved_design(self.app, arguments["file_id"])
            active_id = self.snapshot()["active_document_id"]
            if active_id is None or not any(candidate == opened and key == active_id for candidate, key in self.open_documents):
                raise RuntimeError("The requested saved design is no longer active.")
            file = opened.dataFile
            try:
                version = file.versionNumber
            except READ_ERRORS:
                version = None
            return {"status": status, "file_id": file.id, "document_id": active_id, "document_name": opened.name,
                    "version": version if type(version) is int and version > 0 else None,
                    "is_modified": document_flags(opened)["is_modified"]}
        if tool == "set_component_suppression":
            return set_component_suppression(doc, target, self.app.userInterface, arguments)
        if tool == "set_component_visibility":
            return set_component_visibility(doc, self.app.userInterface, arguments)
        if tool == "set_component_isolation":
            return set_component_isolation(doc, self.app.userInterface, arguments)
        if tool == "replace_component":
            return replace_component(self.app.data, doc, arguments)
        if tool == "insert_linked_component":
            return insert_linked_component(self.app.data, doc, arguments)
        if tool == "switch_component_configuration":
            return switch_component_configuration(doc, arguments)
        if tool == "update_component_link":
            return update_component_link(self.app, doc, target, arguments, self.link_update_plans)
        if tool == "set_body_material":
            return assign_material(self.app, doc, target, arguments, self.material_plans)
        if tool == "set_joint_limits":
            return set_joint_limits(doc, arguments)
        if tool == "check_motion":
            return check_motion(doc, arguments)
        result, edit = start_edit(doc, arguments)
        if edit is not None:
            self.pending_edit = (call, target, edit)
        return result

    def read_tool(self, tool, target=None, arguments=None):
        if tool == "search_materials":
            return search_materials(self.app, arguments["query"], arguments["offset"])
        if tool == "set_body_material":
            return assign_material(self.app, self.target_document(target), target, arguments, self.material_plans)
        if tool == "update_component_link":
            return update_component_link(self.app, self.target_document(target), target, arguments, self.link_update_plans)
        if tool in ("search_designs", "list_folder"):
            return catalogue(self.app.data, self.target_document(target) if target else None, tool, arguments)
        if tool == "list_design_configurations":
            return list_design_configurations(self.app.data, **arguments)
        if tool == "get_active_document_name":
            doc = self.active_design_document()
            try:
                return {"name": doc.name if doc else None}
            except READ_ERRORS as exc:
                trace_event("fusion.document_name_unavailable", error_type=type(exc).__name__)
                return {"name": None}
        if tool == "list_open_documents":
            snapshot = self.snapshot()
            by_id = {key: doc for doc, key in self.open_documents}
            return {
                "active_document_id": snapshot["active_document_id"],
                "documents": [{"document_id": doc["id"], "name": doc["name"], **document_flags(by_id[doc["id"]])}
                              for doc in snapshot["documents"]],
            }
        if tool == "get_selection":
            snapshot = self.snapshot()
            doc_id = snapshot["active_document_id"]
            if doc_id is None:
                return read_selection(None, None, None)
            name = next(doc["name"] for doc in snapshot["documents"] if doc["id"] == doc_id)
            return read_selection(doc_id, name, self.app.userInterface.activeSelections)
        if tool in ("get_design_summary", "inspect_entity"):
            def inspect(doc, **scope):
                if tool == "inspect_entity":
                    return inspect_entity(doc, target, arguments["entity_token"], **scope)
                return design_summary(doc, target, **scope)

            file_id = arguments.get("file_id") if arguments else None
            if file_id is not None:
                with saved_design(self.app, file_id, self.background_documents) as doc:
                    return inspect(doc, file_id=file_id)
            return inspect(self.target_document(target))
        if tool == "get_physical_properties":
            return get_physical_properties(self.target_document(target), arguments.get("entity_token"))
        if tool == "get_bounding_boxes":
            return get_bounding_boxes(self.target_document(target), target, arguments["tokens"], arguments["offset"])
        if tool == "list_body_faces":
            return list_body_faces(self.target_document(target), target, arguments["entity_token"], arguments["offset"])
        if tool == "list_body_edges":
            return list_body_edges(self.target_document(target), target, arguments["entity_token"], arguments["offset"])
        if tool == "list_body_vertices":
            return list_body_vertices(self.target_document(target), target, arguments["entity_token"], arguments["offset"])
        if tool == "list_body_holes":
            return list_body_holes(self.target_document(target), target, arguments["entity_token"], arguments["offset"])
        if tool == "list_sketch_entities":
            return list_sketch_entities(self.target_document(target), target, arguments["entity_token"],
                                        arguments["filter"], arguments["offset"],
                                        include_relationships=arguments.get("include_relationships", False))
        if tool == "inspect_feature":
            return inspect_feature(self.target_document(target), target, arguments["entity_token"])
        if tool in ("measure_distance", "measure_angle", "list_parameters", "list_joints", "list_timeline", "list_sketches",
                    "list_component_links", "check_assembly", "check_target_interference"):
            doc = self.target_document(target)
            if tool == "check_assembly":
                return check_assembly(doc, target, arguments["checks"])
            if tool == "check_target_interference":
                return check_target_interference(doc, target, arguments["tokens"])
            if tool == "list_timeline":
                feature_ref_types = arguments.get("feature_ref_types", ())
                return list_timeline(doc, arguments["filter"], arguments["offset"],
                                     ref_document_id=target if feature_ref_types else None, feature_ref_types=feature_ref_types)
            if tool == "list_sketches":
                return list_sketches(doc, arguments["filter"], arguments["offset"], target,
                                     include_refs=arguments.get("include_refs", False))
            if tool == "list_component_links":
                return list_component_links(self.app, doc, arguments["filter"], arguments["offset"])
            if tool == "list_joints":
                return list_joints(doc, arguments["offset"], target)
            if tool == "list_parameters":
                return list_parameters(doc, arguments["offset"])
            if tool == "measure_distance":
                return measure_distance(doc, self.app.measureManager, arguments["first_token"], arguments["second_token"])
            if tool == "measure_angle":
                return measure_angle(doc, self.app.measureManager, arguments["first_token"], arguments["second_token"])
        raise ValueError(f"Unknown Fusion tool: {tool}")

    def publish_documents(self):
        if self.client:
            self.client.documents_changed(self.snapshot())

    def subscribe(self, event, handler):
        if not event.add(handler):
            raise RuntimeError("Fusion event registration failed")
        self.handlers.append((event, handler))

    def start(self):
        self.log_state = open_log()
        trace_event("fusion.start", build=ADAPTER_BUILD, fusion_version=self.app.version)
        url = backend_url()
        self.custom_event = self.app.registerCustomEvent(self.event_id)
        self.subscribe(self.custom_event, Execute(self))
        for event in (self.app.documentActivated, self.app.documentOpened,
                      self.app.documentClosed, self.app.documentSaved):
            self.subscribe(event, DocumentChanged(self))
        self.client = Adapter(url, platform.node() or "Fusion", self.snapshot(), self.wake, fusion_version=self.app.version)
        self.client.start()

    def wake(self, call, tool, target=None, arguments=None):
        # On Fusion 2706.1.17 for macOS this returns False even when notify runs.
        # The handler's completion is the authoritative result.
        payload = [call, tool, target, arguments or {}]
        if is_edit_tool(tool, payload[3]):
            payload.append(self.client.session)
        self.app.fireCustomEvent(self.event_id, json.dumps(payload))

    def stop(self):
        try:
            if self.client:
                self.client.stop()
                self.client = None
            for event, handler in reversed(self.handlers):
                event.remove(handler)
            self.handlers.clear()
            if self.custom_event:
                self.app.unregisterCustomEvent(self.event_id)
                self.custom_event = None
        finally:
            trace_event("fusion.stop", build=ADAPTER_BUILD)
            close_log(self.log_state)
            self.log_state = None


def run(context):
    global _instance
    if _instance is not None:
        return
    app = adsk.core.Application.get()
    _instance = FusionAdapter(app)
    try:
        _instance.start()
    except Exception:
        app.log(traceback.format_exc())
        stop(context)
        raise


def stop(context):
    global _instance
    if _instance is not None:
        try:
            _instance.stop()
        finally:
            _instance = None

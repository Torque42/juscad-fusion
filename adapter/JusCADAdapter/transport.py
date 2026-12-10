"""WebSocket session. All mutable protocol state belongs to the network thread."""

import asyncio
import json
import logging
import sys
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .diagnostics import ADAPTER_BUILD, event
from .component_isolation import valid_arguments as valid_isolation_arguments
from .component_visibility import valid_arguments as valid_visibility_arguments
from .component_insertion import valid_arguments as valid_insertion_arguments
from .component_link_update import valid_arguments as valid_link_update_arguments
from .component_links import valid_arguments as valid_link_arguments
from .component_suppression import valid_arguments as valid_suppression_arguments
from .assembly_checks import valid_checks
from .bounding_boxes import MAX_OFFSET, valid_box_arguments
from .body_topology import BODY_TOPOLOGY_TOOLS, valid_topology_arguments
from .files import valid_configuration_arguments
from .features import EXTRUDE_TYPE, SUPPORTED_FEATURE_TYPES
from .joint_limits import valid_arguments as valid_limit_arguments
from .materials import valid_assignment_arguments, valid_search_arguments
from .motion import valid_arguments as valid_motion_arguments
from .sketches import SKETCH_FILTERS

# The wheel is pure Python. Fusion doesn't need pip or a system Python.
_wheel = str(Path(__file__).parent / "vendor" / "websockets-16.0-py3-none-any.whl")
sys.path.insert(0, _wheel)
try:
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, InvalidHandshake
finally:
    sys.path.remove(_wheel)

LOG = logging.getLogger(__name__)
VERSION = 1
CATALOGUE = ("search_designs", "list_folder")
SKETCH_TOOLS = ("list_sketches", "list_sketch_entities")
DESIGN_READS = {"get_design_summary": set(), "inspect_entity": {"entity_token"}}
TOOLS = (*CATALOGUE, *DESIGN_READS, *BODY_TOPOLOGY_TOOLS, *SKETCH_TOOLS, "list_component_links", "search_materials", "list_design_configurations", "open_saved_design", "replace_component", "switch_component_configuration", "insert_linked_component", "update_component_link", "get_active_document_name", "list_open_documents", "get_selection", "inspect_feature", "measure_distance", "measure_angle", "get_bounding_boxes", "get_physical_properties", "list_parameters", "set_parameter", "list_joints", "list_timeline", "set_joint_limits", "check_motion", "check_target_interference", "check_assembly", "select_entities", "save_design", "set_component_suppression", "set_component_visibility", "set_component_isolation", "set_body_material")
TARGETED_TOOLS = {*BODY_TOPOLOGY_TOOLS, *SKETCH_TOOLS, "list_component_links", "replace_component", "switch_component_configuration", "insert_linked_component", "update_component_link", "inspect_feature", "measure_distance", "measure_angle", "get_bounding_boxes", "get_physical_properties", "list_parameters", "set_parameter", "list_joints", "list_timeline", "set_joint_limits", "check_motion", "check_target_interference", "check_assembly", "select_entities", "save_design", "set_component_suppression", "set_component_visibility", "set_component_isolation", "set_body_material"}
TOKEN_ARGUMENTS = {"inspect_feature": {"entity_token"}, "replace_component": {"entity_token", "replacement_version_id"},
                   "open_saved_design": {"file_id"},
                   "switch_component_configuration": {"entity_token", "file_id", "version_id", "row_id"},
                   "measure_distance": {"first_token", "second_token"}, "measure_angle": {"first_token", "second_token"}}


def valid_design_read(tool, target, arguments):
    keys = DESIGN_READS[tool]
    if target is None:
        keys = keys | {"file_id"}
    elif not isinstance(target, str) or not target.strip():
        return False
    return (isinstance(arguments, dict) and set(arguments) == keys
            and all(isinstance(value, str) and value.strip() for value in arguments.values()))


def valid_sketch_arguments(tool, arguments):
    keys = {"filter", "offset"}
    if tool == "list_sketch_entities":
        keys.add("entity_token")
    if not isinstance(arguments, dict):
        return False
    allowed = (keys, keys | {"include_relationships"}) if tool == "list_sketch_entities" else (keys,)
    if set(arguments) not in allowed or type(arguments.get("include_relationships", False)) is not bool:
        return False
    return (("entity_token" not in keys or isinstance(arguments["entity_token"], str) and arguments["entity_token"].strip())
            and arguments["filter"] in SKETCH_FILTERS
            and type(arguments["offset"]) is int and 0 <= arguments["offset"] <= MAX_OFFSET)


@dataclass
class CallRecord:
    tool: str
    target: str | None
    arguments: dict
    reply: dict
    include_refs: bool = False
    feature_ref_types: tuple = ()
    decision: str | None = None
    pending_warning: dict | None = None
    allow_activation: bool = False
    activation_attempt: int = 0


class ProtocolError(ValueError):
    pass


def decode(frame):
    if not isinstance(frame, str):
        raise ProtocolError("Expected a JSON text frame")
    message = json.loads(frame)
    if not isinstance(message, dict) or type(message.get("v")) is not int or message["v"] != VERSION:
        raise ProtocolError("Unsupported protocol version")
    if not isinstance(message.get("type"), str):
        raise ProtocolError("Missing message type")
    return message


def required_id(message, field):
    value = message.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError(f"Missing or invalid {field}")
    return value


def encode(message):
    return json.dumps({"v": VERSION, **message}, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


class Adapter:
    def __init__(self, url, label, snapshot, wake_fusion, *, fusion_version=None):
        self.fusion_version = fusion_version
        self.url = url
        self.label = label
        self.snapshot = snapshot
        self.wake_fusion = wake_fusion
        self.session = None
        self.credential = None
        self.calls = {}
        self.waiting = deque()
        self.current = None
        self.outbox = None
        self.ready = threading.Event()
        self.loop = None
        self.task = None
        self.thread = threading.Thread(target=self._run, name="JusCAD WebSocket", daemon=True)

    def start(self):
        self.thread.start()
        self.ready.wait()
        if self.loop is None:
            raise RuntimeError("Could not start the adapter network loop")

    def stop(self):
        if self.loop is not None and self.thread.is_alive():
            try:
                self.loop.call_soon_threadsafe(self.task.cancel)
            except RuntimeError:
                pass  # The network thread already closed its loop.
            self.thread.join(timeout=5)
            if self.thread.is_alive():
                LOG.warning("Network thread is still shutting down")

    def _run(self):
        try:
            asyncio.run(self._serve())
        except asyncio.CancelledError:
            pass
        except Exception:
            LOG.exception("Fusion adapter network thread stopped")
        finally:
            self.ready.set()

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        self.task = asyncio.current_task()
        self.ready.set()
        delay = 0.5
        while True:
            try:
                async with connect(self.url, open_timeout=5, close_timeout=1,
                                   max_size=64 * 1024, compression=None, proxy=None) as socket:
                    await self._handshake(socket)
                    event("transport.connected", adapter_session_id=self.session, build=ADAPTER_BUILD)
                    delay = 0.5
                    await self._connected(socket)
                    event("transport.disconnected", adapter_session_id=self.session, close_code=socket.close_code)
            except (OSError, ConnectionClosed, InvalidHandshake, ValueError, TimeoutError) as exc:
                event("transport.connection_failed", adapter_session_id=self.session, error_type=type(exc).__name__,
                      retry_seconds=delay)
            finally:
                self.outbox = None
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)

    async def _handshake(self, socket):
        if self.session is None:
            hello = {"type": "register", "label": self.label, "adapter_build": ADAPTER_BUILD,
                     "fusion_version": self.fusion_version}
        else:
            hello = {"type": "reconnect", "adapter_session_id": self.session,
                     "resume_credential": self.credential}
        await socket.send(encode(hello))
        reply = decode(await asyncio.wait_for(socket.recv(), 10))
        if self.session is None and reply["type"] == "registered":
            session = required_id(reply, "adapter_session_id")
            self.credential = required_id(reply, "resume_credential")
            self.session = session
        elif (self.session and reply["type"] == "reconnected"
              and reply.get("adapter_session_id") == self.session):
            return
        elif self.session and reply["type"] == "error" and reply.get("code") == "unknown_session":
            # Calls accepted on the old connection must settle before fresh registration.
            event("transport.session_lost", adapter_session_id=self.session, current_call=self.current,
                  cached_calls=len(self.calls))
            if self.current is None:
                self.calls.clear()
                self.session = self.credential = None
            raise ProtocolError("Backend no longer recognizes session")
        else:
            raise ProtocolError("Unexpected handshake response")

    async def _connected(self, socket):
        self.outbox = asyncio.Queue()
        self._publish({"type": "documents", **self.snapshot})

        async def send_messages():
            while True:
                message = await self.outbox.get()
                await socket.send(encode(message))
                if "tool_call_id" in message:
                    event("transport.sent", kind=message["type"], run_id=message["run_id"],
                          tool_call_id=message["tool_call_id"])

        async def receive_messages():
            async for frame in socket:
                try:
                    self._handle(decode(frame))
                except (ValueError, RecursionError) as exc:
                    event("transport.invalid_frame", error_type=type(exc).__name__, adapter_session_id=self.session)
                    await socket.close(1002, "Invalid v1 message")
                    return

        tasks = [asyncio.create_task(send_messages()), asyncio.create_task(receive_messages())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _publish(self, message):
        if self.outbox is not None:
            self.outbox.put_nowait(message)

    def documents_changed(self, snapshot):
        self.loop.call_soon_threadsafe(self._update_documents, snapshot)

    def _update_documents(self, snapshot):
        if snapshot != self.snapshot:
            self.snapshot = snapshot
            event("fusion.documents_changed", adapter_session_id=self.session,
                  active_document_id=snapshot["active_document_id"], open_count=len(snapshot["documents"]))
            self._publish({"type": "documents", **snapshot})

    def _handle(self, msg):
        run = required_id(msg, "run_id")
        call = required_id(msg, "tool_call_id")
        ids = {"run_id": run, "tool_call_id": call}
        record = self.calls.get(call)
        kind = msg["type"]
        target = msg.get("target_document_id")
        tool = msg.get("tool")
        arguments = msg.get("arguments")
        allow_activation = tool == "select_entities" and msg.get("allow_activation") is True
        include_refs = tool == "list_sketches" and msg.get("include_sketch_refs") is True
        feature_ref_types = ()
        if tool == "list_timeline":
            requested = msg.get("feature_ref_types")
            if isinstance(requested, list):
                feature_ref_types = tuple(kind for kind in SUPPORTED_FEATURE_TYPES if kind in requested)
            elif msg.get("include_feature_refs") is True:
                feature_ref_types = (EXTRUDE_TYPE,)

        event("transport.receive", kind=kind, run_id=run, tool_call_id=call, known=record is not None)

        def reject(code):
            event("transport.reject", run_id=run, tool_call_id=call, code=code)
            self._publish({"type": "error", **ids, "code": code})

        if record is not None and record.reply["run_id"] != run:
            reject("call_id_conflict")
        elif kind == "get_tool_status":
            self._publish(record.reply if record else {"type": "tool_status", **ids, "status": "unknown"})
        elif kind == "resolve_parameter_warning":
            decision = msg.get("decision")
            if decision not in ("keep", "restore", "cancel"):
                reject("invalid_arguments")
            elif record is None or record.tool != "set_parameter":
                reject("no_pending_edit")
            elif record.decision is not None:
                if decision == record.decision:
                    self._publish(record.reply)
                else:
                    reject("decision_conflict")
            elif record.reply.get("result", {}).get("status") != "warning_pending":
                reject("no_pending_edit")
            else:
                record.decision = decision
                record.reply = {"type": "tool_received", **ids}
                self._publish(record.reply)
                self.waiting.append(call)
                self._dispatch_next()
        elif kind == "resume_tool":
            attempt = msg.get("activation_attempt")
            if (record is None or type(attempt) is not int
                    or not 0 < attempt <= record.activation_attempt):
                reject("call_not_waiting_for_activation")
            elif attempt != record.activation_attempt or record.reply.get("error") != "activation_required":
                self._publish(record.reply)
            else:
                record.reply = {"type": "tool_received", **ids}
                self._publish(record.reply)
                self.waiting.append(call)
                self._dispatch_next()
        elif kind != "execute_tool":
            reject("unknown_request")
        elif msg.get("tool") not in TOOLS:
            reject("unknown_tool")
        elif tool in DESIGN_READS and not valid_design_read(tool, target, arguments):
            reject("invalid_arguments")
        elif tool == "list_design_configurations" and not valid_configuration_arguments(target, arguments):
            reject("invalid_arguments")
        elif tool == "list_component_links" and not valid_link_arguments(arguments):
            reject("invalid_arguments")
        elif tool == "insert_linked_component" and not valid_insertion_arguments(arguments):
            reject("invalid_arguments")
        elif tool == "update_component_link" and not valid_link_update_arguments(arguments):
            reject("invalid_arguments")
        elif tool in TOKEN_ARGUMENTS and not (
                isinstance(arguments, dict) and set(arguments) == TOKEN_ARGUMENTS[tool]
                and all(isinstance(token, str) and token.strip() for token in arguments.values())):
            reject("invalid_arguments")
        elif tool == "get_physical_properties" and not (
                isinstance(arguments, dict) and set(arguments) <= {"entity_token"}
                and all(isinstance(token, str) and token.strip() for token in arguments.values())):
            reject("invalid_arguments")
        elif tool == "get_bounding_boxes" and not valid_box_arguments(arguments):
            reject("invalid_arguments")
        elif tool in BODY_TOPOLOGY_TOOLS and not valid_topology_arguments(arguments):
            reject("invalid_arguments")
        elif tool in CATALOGUE and not (
                isinstance(arguments, dict) and set(arguments) == {"query" if tool == "search_designs" else "folder_id", "project", "offset"}
                and type(arguments["offset"]) is int and arguments["offset"] >= 0
                and all((value is None and key != "query") or (isinstance(value, str) and value.strip())
                        for key, value in arguments.items() if key != "offset")
                and (target is None or isinstance(target, str) and target.strip())):
            reject("invalid_arguments")
        elif tool == "search_materials" and not valid_search_arguments(arguments):
            reject("invalid_arguments")
        elif tool == "set_body_material" and not valid_assignment_arguments(arguments):
            reject("invalid_arguments")
        elif tool == "set_component_isolation" and not valid_isolation_arguments(arguments):
            reject("invalid_arguments")
        elif tool == "set_component_visibility" and not valid_visibility_arguments(arguments):
            reject("invalid_arguments")
        elif tool == "set_component_suppression" and not valid_suppression_arguments(arguments):
            reject("invalid_arguments")
        elif tool == "set_joint_limits" and not valid_limit_arguments(arguments):
            reject("invalid_arguments")
        elif tool == "check_motion" and not valid_motion_arguments(arguments):
            reject("invalid_arguments")
        elif tool == "check_assembly" and not (
                isinstance(arguments, dict) and set(arguments) == {"checks"} and valid_checks(arguments["checks"])):
            reject("invalid_arguments")
        elif tool in ("check_target_interference", "select_entities") and not (
                isinstance(arguments, dict) and isinstance(arguments.get("tokens"), list)
                and ((set(arguments) <= {"tokens", "append"} and type(arguments.get("append", False)) is bool)
                     if tool == "select_entities" else (set(arguments) == {"tokens"} and bool(arguments["tokens"])))
                and all(isinstance(token, str) and token.strip() for token in arguments["tokens"])):
            reject("invalid_arguments")
        elif tool == "list_timeline" and not (
                isinstance(arguments, dict) and set(arguments) == {"filter", "offset"}
                and arguments["filter"] in ("all", "issues")
                and type(arguments["offset"]) is int and arguments["offset"] >= 0):
            reject("invalid_arguments")
        elif tool in SKETCH_TOOLS and not valid_sketch_arguments(tool, arguments):
            reject("invalid_arguments")
        elif tool in ("list_parameters", "list_joints") and not (
                isinstance(arguments, dict) and set(arguments) == {"offset"}
                and type(arguments["offset"]) is int and arguments["offset"] >= 0):
            reject("invalid_arguments")
        elif tool == "set_parameter" and not (
                isinstance(arguments, dict) and set(arguments) == {"name", "expected_expression", "expression"}
                and all(isinstance(value, str) and value.strip() for value in arguments.values())):
            reject("invalid_arguments")
        elif tool not in (*CATALOGUE, *DESIGN_READS, *BODY_TOPOLOGY_TOOLS, *SKETCH_TOOLS, "list_component_links", "list_design_configurations", "insert_linked_component", "update_component_link", "get_bounding_boxes", "get_physical_properties", "list_parameters", "set_parameter", "list_joints", "list_timeline", "set_joint_limits", "set_component_suppression", "set_component_visibility", "set_component_isolation", "search_materials", "set_body_material", "check_motion", "check_target_interference", "check_assembly", "select_entities") and tool not in TOKEN_ARGUMENTS and arguments != {}:
            reject("invalid_arguments")
        elif tool in TARGETED_TOOLS and not (isinstance(target, str) and target.strip()):
            reject("invalid_arguments")
        elif tool not in TARGETED_TOOLS and tool not in (*CATALOGUE, *DESIGN_READS) and target is not None:
            reject("invalid_arguments")
        elif record is not None and (record.tool != msg["tool"] or record.target != target or record.arguments != arguments
                                     or record.include_refs != include_refs or record.feature_ref_types != feature_ref_types
                                     or record.allow_activation != allow_activation):
            reject("call_id_conflict")
        elif record is not None:
            self._publish(record.reply)
        else:
            receipt = {"type": "tool_received", **ids}
            self.calls[call] = CallRecord(tool, target, arguments, receipt, include_refs=include_refs,
                                          feature_ref_types=feature_ref_types, allow_activation=allow_activation)
            self._publish(receipt)
            self.waiting.append(call)
            self._dispatch_next()

    def _dispatch_next(self):
        while self.current is None and self.waiting:
            call = self.waiting.popleft()
            self.current = call
            try:
                record = self.calls[call]
                event("fusion.signal", run_id=record.reply["run_id"], tool_call_id=call, tool=record.tool)
                if record.decision is not None:
                    self.wake_fusion(call, "resolve_parameter_warning", record.target, {"decision": record.decision})
                else:
                    arguments = record.arguments
                    if record.include_refs:
                        arguments = {**arguments, "include_refs": True}
                    if record.feature_ref_types:
                        arguments = {**arguments, "feature_ref_types": record.feature_ref_types}
                    if record.allow_activation:
                        arguments = {**arguments, "activate_target": record.activation_attempt > 0}
                    self.wake_fusion(call, record.tool, record.target, arguments)
            except Exception:
                LOG.exception("Could not signal Fusion")
                if record.pending_warning is not None:
                    # Dispatch never reached Fusion. Keep the proposed edit resolvable.
                    warning = {**record.pending_warning, "reason": "fusion_event_unavailable"}
                    self._record_result(call, {"result": warning})
                elif record.activation_attempt:
                    self._record_result(call, {"error": "activation_required",
                                               "activation_reason": "fusion_event_unavailable"})
                else:
                    self._record_result(call, {"error": "fusion_event_unavailable"})
            else:
                return

    def finished(self, call, result):
        self.loop.call_soon_threadsafe(self._finish, call, result)

    def _finish(self, call, result):
        if call == self.current:
            self._record_result(call, result)
            self._dispatch_next()

    def _record_result(self, call, result):
        record = self.calls[call]
        message = {**record.reply, "type": "tool_result", **result}
        if result.get("error") == "activation_required" and record.allow_activation:
            record.activation_attempt += 1
            message["activation_attempt"] = record.activation_attempt
        if result.get("result", {}).get("status") == "warning_pending":
            record.pending_warning = result["result"]
            record.decision = None
        else:
            record.pending_warning = None
        event("transport.result", run_id=record.reply["run_id"], tool_call_id=call, tool=record.tool,
              success="result" in result, connected=self.outbox is not None)
        record.reply = message
        self.current = None
        self._publish(message)

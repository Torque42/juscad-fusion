"""Run the model loop and route Fusion tools over the selected session."""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from openai import APIError
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from .design_summary import valid_summary
from .distance import DistanceResult
from .documents import DocumentInventory
from .inspection import returned_refs, valid_inspection
from .parameters import EditResult, ParameterPage, edit_message
from .selection import valid_selection
from .tool_results import model_json

log = logging.getLogger("uvicorn.error.juscad")
TOOL_DESCRIPTIONS = {
    "set_parameter": "Edit one numeric Fusion parameter. First read list_parameters on this turn. "
                     "Use its exact design ID, parameter name and current expression as expected_expression. "
                     "Supply the requested right-hand-side Fusion expression. A warning pauses for the engineer.",
    "get_fusion_expression_reference": "Look up numeric Fusion Design parameter expression syntax and unit rules, "
                                       "including functions and conditionals. Takes no arguments.",
    "list_parameters": "Read numeric user and model parameters of one open design, including expressions, "
                       "values with units, and owning features when available. depends_on lists upstream parameter names "
                       "and can include indirect dependencies. Use the expression to identify direct references. "
                       "Start at offset 0. Pass next_offset to read more if needed. Null next_offset ends the list.",
    "measure_distance": "Measure Fusion minimum distance between two exact entity refs from the same open design. "
                        "Returns the design length unit and available closest points in design-root coordinates.",
    "inspect_entity": "Inspect one entity using an exact ref from selection, design summary, or an inspection relationship. "
                      "Returns geometry, measurements with units, physical properties, and related entities.",
    "get_selection": "Read the current ordinary canvas/browser selection in the active Fusion design. Returns "
                     "document, exact total, ordered objects and omitted count. Command dialog inputs are separate.",
    "get_design_summary": "Read one open design by target_document_id: name, length unit, component groups, "
                          "occurrence placements and B-Rep bodies. Omission counts report bounded detail.",
    "get_active_document_name": "Read the currently active Fusion design name, or null if no design is active.",
    "list_open_documents": "List all open, visible Fusion designs with their document IDs and names, "
                           "and the active design ID (null if none is active). Names can repeat.",
}
REF_PROPERTIES = {"document_id": {"type": "string"}, "entity_token": {"type": "string"}}
REF_SCHEMA = {"type": "object", "properties": REF_PROPERTIES,
              "required": list(REF_PROPERTIES), "additionalProperties": False}
REF_KEYS = {"inspect_entity": ("ref",), "measure_distance": ("first", "second")}
PARAMETERS = {
    "set_parameter": {key: {"type": "string", "minLength": 1}
                      for key in ("target_document_id", "name", "expected_expression", "expression")},
    "list_parameters": {"target_document_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}},
    "get_design_summary": {"target_document_id": {"type": "string"}},
    **{tool: {key: REF_SCHEMA for key in keys} for tool, keys in REF_KEYS.items()},
}
TOOLS = [
    {"type": "function", "name": name, "description": description, "strict": True,
     "parameters": {"type": "object", "properties": PARAMETERS.get(name, {}),
                    "required": list(PARAMETERS.get(name, {})), "additionalProperties": False}}
    for name, description in TOOL_DESCRIPTIONS.items()
]
BACKEND_DIR = Path(__file__).resolve().parent
INSTRUCTIONS = (BACKEND_DIR / "prompts" / "system.md").read_text(encoding="utf-8")
EXPRESSION_REFERENCE = (BACKEND_DIR / "references" / "fusion_design_expressions.md").read_text(encoding="utf-8")


def valid_result(tool, result, target=None):
    if tool == "set_parameter":
        try:
            EditResult.model_validate(result)
            return True
        except ValidationError:
            return False
    if tool == "inspect_entity":
        return valid_inspection(result, target)
    if tool == "get_selection":
        return valid_selection(result)
    if tool == "get_design_summary":
        return valid_summary(result, target)
    if tool in ("measure_distance", "list_parameters"):
        try:
            schema = ParameterPage if tool == "list_parameters" else DistanceResult
            schema.model_validate(result)
            return True
        except ValidationError:
            return False
    if tool == "list_open_documents":
        try:
            DocumentInventory.model_validate(result, by_alias=True, by_name=False, extra="forbid")
            return True
        except ValidationError:
            return False
    return (tool == "get_active_document_name" and isinstance(result, dict) and set(result) == {"name"}
            and (result["name"] is None or isinstance(result["name"], str)))


class RunError(Exception):
    pass


@dataclass
class PendingCall:
    run: str
    call: str
    events: asyncio.Queue = field(default_factory=asyncio.Queue)


async def execute(store, session, run, name, args, target_name=None):
    call = await store.add_call(run, name, args)
    if call is None:
        raise RunError("run_canceled")
    if name == "get_fusion_expression_reference":
        if not await store.dispatch(run, call):
            raise RunError("run_canceled")
        result = {"reference": EXPRESSION_REFERENCE}
        await store.call_state(call, "completed", result=result)
        return result
    if name == "measure_distance":
        target = args["first"]["document_id"]
        arguments = {"first_token": args["first"]["entity_token"], "second_token": args["second"]["entity_token"]}
    elif name == "inspect_entity":
        target = args["ref"]["document_id"]
        arguments = {"entity_token": args["ref"]["entity_token"]}
    else:
        target = args.get("target_document_id")
        arguments = {key: value for key, value in args.items() if key != "target_document_id"}
    pending = PendingCall(run, call)
    session.pending = pending
    ids = {"v": 1, "run_id": run, "tool_call_id": call}
    last_socket = None
    waiting = False
    warning_ready = False
    decision_sent = False
    try:
        while True:
            socket = session.socket if session.snapshot is not None else None
            if socket is None and not waiting:
                if last_socket is not None:
                    await store.call_state(call, "unknown")
                await store.run_state(run, "waiting_for_fusion")
                waiting = True
            elif socket is not None and socket is not last_socket:
                if waiting:
                    await store.run_state(run, "running")
                    waiting = False
                if last_socket is None:
                    if not await store.dispatch(run, call):
                        raise RunError("run_canceled")
                    command = {"type": "execute_tool", "tool": name, "arguments": arguments}
                    if target is not None:
                        command["target_document_id"] = target
                else:
                    warning_ready = False
                    command = {"type": "get_tool_status"}
                last_socket = socket
                try:
                    await socket.send_json({**ids, **command})
                except (OSError, WebSocketDisconnect, RuntimeError):
                    if session.socket is socket:
                        session.socket = None
                    continue

            if socket and warning_ready and not decision_sent:
                decision = await store.warning_decision(call)
                if decision:
                    try:
                        await socket.send_json({**ids, "type": "resolve_parameter_warning", "decision": decision})
                        decision_sent = True
                    except (OSError, WebSocketDisconnect, RuntimeError):
                        if session.socket is socket:
                            session.socket = None
                        continue

            message = await pending.events.get()
            if message is None:
                continue
            kind = message["type"]
            if kind == "tool_received":
                await store.call_state(call, "received")
                continue
            if kind == "tool_status":
                await store.call_state(call, "unknown", error="adapter_has_no_record")
                raise RunError("adapter_has_no_record")
            if kind == "tool_result" and "result" in message:
                result = message["result"]
                if valid_result(name, result, target):
                    if name == "set_parameter" and result["status"] == "warning_pending":
                        warning = {**result, "document_name": target_name}
                        blocked = result.get("reason") in ("fusion_command_active", "fusion_event_unavailable")
                        await store.record_warning(run, call, warning, retry=blocked and decision_sent)
                        # On reconnection a pending reply means Fusion still needs the decision.
                        decision_sent = decision_sent and warning_ready and not blocked
                        warning_ready = True
                        continue
                    if name == "set_parameter" and result["status"] not in ("applied", "kept"):
                        answer, error = edit_message(result, args["name"], target_name)
                        await store.finish_edit(run, call, result, answer, error)
                        return None
                    await store.call_state(call, "completed", result=result)
                    return result
                error = "invalid_tool_result"
            else:
                error = message.get("error") or message.get("code") or "invalid_tool_reply"
            if not isinstance(error, str):
                error = "invalid_tool_reply"
            if target is not None and kind == "tool_result" and error == "document_closed":
                await store.target_closed(run, call, target_name)
                return None
            await store.call_state(call, "failed", error=error)
            raise RunError(error)
    finally:
        if session.pending is pending:
            session.pending = None


async def run_agent(store, client, model, session, run, prompt, starting_document=None):
    reasoning = {"reasoning": {"effort": "medium"}} if model == "gpt-6.2-sol" else {}
    try:
        known_documents = {}
        known_refs = set()
        parameter_reads = {}
        if starting_document is not None:
            doc_id, doc_name = starting_document
            known_documents[doc_id] = doc_name
        else:
            doc_id = None
        inputs = await store.history(run)
        inputs.append({"role": "user", "content": model_json({"starting_document_id": doc_id})})
        inputs.append({"role": "user", "content": prompt})
        for _ in range(12):
            response = await client.responses.create(
                model=model, instructions=INSTRUCTIONS, input=inputs, tools=TOOLS,
                parallel_tool_calls=False, store=False, include=["reasoning.encrypted_content"], **reasoning)
            if response.status != "completed":
                raise RunError("incomplete_model_response")
            calls = [item for item in response.output if item.type == "function_call"]
            if not calls:
                answer = response.output_text.strip()
                if not answer:
                    refusals = [part.refusal for item in response.output if item.type == "message"
                                for part in item.content if part.type == "refusal"]
                    answer = "\n".join(refusals).strip()
                if not answer:
                    raise RunError("empty_model_answer")
                await store.run_state(run, "completed", answer=answer)
                return
            if len(calls) != 1:
                raise RunError("unexpected_parallel_calls")
            proposed = calls[0]
            args = json.loads(proposed.arguments)
            target = None
            if proposed.name in REF_KEYS:
                keys = REF_KEYS[proposed.name]
                if not isinstance(args, dict) or set(args) != set(keys):
                    raise RunError("invalid_model_tool_call")
                for key in keys:
                    ref = args[key]
                    if (not isinstance(ref, dict) or set(ref) != set(REF_PROPERTIES)
                            or not all(isinstance(v, str) for v in ref.values())
                            or (ref["document_id"], ref["entity_token"]) not in known_refs):
                        raise RunError("invalid_model_tool_call")
                    if target is not None and ref["document_id"] != target:
                        raise RunError("measurement_different_documents")
                    target = ref["document_id"]
            elif proposed.name == "set_parameter":
                if (not isinstance(args, dict) or set(args) != set(PARAMETERS["set_parameter"])
                        or not all(isinstance(v, str) and v.strip() for v in args.values())
                        or parameter_reads.get((args["target_document_id"], args["name"])) != args["expected_expression"]):
                    raise RunError("parameter_requires_fresh_read")
                target = args["target_document_id"]
            elif proposed.name in ("get_design_summary", "list_parameters"):
                if (not isinstance(args, dict) or set(args) != set(PARAMETERS[proposed.name])
                        or (proposed.name == "list_parameters" and
                            (type(args["offset"]) is not int or args["offset"] < 0))
                        or not isinstance(args["target_document_id"], str)
                        or args["target_document_id"] not in known_documents):
                    raise RunError("invalid_model_tool_call")
                target = args["target_document_id"]
            elif proposed.name not in TOOL_DESCRIPTIONS or args != {}:
                raise RunError("invalid_model_tool_call")
            result = await execute(store, session, run, proposed.name, args,
                                   known_documents.get(target))
            if result is None:  # The store already finalized this run.
                return
            if proposed.name == "list_parameters":
                if args["offset"] == 0:
                    parameter_reads = {k: v for k, v in parameter_reads.items() if k[0] != target}
                parameter_reads.update({(target, row["name"]): row["expression"] for row in result["parameters"]})
            if proposed.name == "set_parameter":
                parameter_reads.clear()
            if proposed.name == "list_open_documents":
                known_documents.update((doc["document_id"], doc["name"]) for doc in result["documents"])
            elif proposed.name == "get_selection" and result["document_id"] is not None:
                known_documents[result["document_id"]] = result["document_name"]
            elif target is not None:
                name = result.get("document_name") or result.get("name")
                if name:
                    known_documents[target] = name
            for ref in returned_refs(proposed.name, result):
                if ref:
                    known_refs.add((ref["document_id"], ref["entity_token"]))
            if await store.finish_cancellation(run):
                return
            inputs.extend(response.output)
            inputs.append({"type": "function_call_output", "call_id": proposed.call_id,
                           "output": model_json(result)})
        raise RunError("model_turn_limit")
    except RunError as exc:
        error = str(exc)
    except APIError as exc:
        log.warning("Run %s provider failure: %s", run, type(exc).__name__)
        error = "model_provider_error"
    except json.JSONDecodeError:
        error = "invalid_model_tool_arguments"
    except Exception:
        log.exception("Run %s failed", run)
        error = "backend_error"
    await store.run_state(run, "failed", error=error)

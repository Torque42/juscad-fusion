"""Local Responses API fixture used only by integration tests."""

import asyncio
import hashlib
import json
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

app = FastAPI()
stream_gates: dict[str, asyncio.Event] = {}


def call(tool, **args):
    key = uuid4().hex
    return [{"type": "function_call", "id": "fc_" + key, "call_id": "call_" + key,
             "name": tool, "arguments": json.dumps(args), "status": "completed"}]


def reply(answer, phase="final_answer"):
    item = {"type": "message", "id": "msg_" + uuid4().hex, "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": answer, "annotations": []}]}
    if phase is not None:
        item["phase"] = phase
    return [item]


def response_events(response, prompt, headers=None):
    async def frames():
        sequence = 0

        def frame(kind, **fields):
            nonlocal sequence
            sequence += 1
            return f"event: {kind}\ndata: " + json.dumps({"type": kind, "sequence_number": sequence, **fields}) + "\n\n"

        for index, item in enumerate(response["output"]):
            added = {**item, "status": "in_progress"}
            if item["type"] == "message":
                added["content"] = []
            elif item["type"] == "function_call":
                added["arguments"] = ""
            yield frame("response.output_item.added", output_index=index, item=added)
            if item["type"] == "message":
                text = item["content"][0]["text"]
                first, space, rest = text.partition(" ")
                if prompt == "stream credential fixture" and item.get("phase") == "commentary":
                    middle = len("trace-prefix ") + 8
                    first, space, rest = text[:middle], "", text[middle:]
                yield frame("response.output_text.delta", output_index=index, content_index=0,
                            item_id=item["id"], delta=first, logprobs=[])
                if (item.get("phase") == "final_answer" and prompt != "stream terminal fixture"
                        and (gate := stream_gates.get(prompt))):
                    await gate.wait()
                if rest:
                    yield frame("response.output_text.delta", output_index=index, content_index=0,
                                item_id=item["id"], delta=space + rest, logprobs=[])
            yield frame("response.output_item.done", output_index=index, item=item)
        if prompt != "stream truncated fixture":
            yield frame("response." + response["status"], response=response)
        if prompt == "stream terminal fixture":
            await stream_gates[prompt].wait()

    return StreamingResponse(frames(), media_type="text/event-stream", headers=headers)


@app.post("/v1/responses")
async def respond(body: dict, request: Request):
    tools = {tool["name"]: tool["parameters"] for tool in body["tools"]}
    inputs = body["input"]
    content = next(item["content"] for item in reversed(inputs) if item.get("role") == "user")
    prompt = content if isinstance(content, str) else content[0]["text"]
    if prompt == "progress budget fixture":
        received = sum(item.get("type") == "function_call_output" for item in inputs)
        if received <= 3 or received == 16:
            assert "update_plan" in tools and body["tool_choice"] == "auto"
            if received == 16:
                assert set(tools) == {"update_plan"}
            if 0 < received <= 3:
                assert "At most one" in json.loads(inputs[-1]["output"])["error"]
            first = "completed" if received == 16 else "in_progress"
            second = "in_progress" if received < 3 else ("completed" if received == 16 else "pending")
            output = call("update_plan", plan=[{"step": "Read the design", "status": first},
                                               {"step": "Verify the reads", "status": second}])
        elif received < 16:
            assert "get_active_document_name" in tools and body["tool_choice"] == "auto"
            output = call("get_active_document_name")
        else:
            output = reply("All reads verified.")
        return response_events({"id": "resp_" + uuid4().hex, "object": "response", "created_at": 1,
                                "model": body["model"], "status": "completed", "output": output}, prompt)
    expected = {"list_timeline", "inspect_feature", "list_sketches", "list_sketch_entities", "open_saved_design", "list_component_links", "update_component_link", "select_entities", "replace_component", "switch_component_configuration", "insert_linked_component", "set_component_suppression", "set_component_visibility", "set_component_isolation", "search_materials", "set_body_material", "list_folder", "search_designs", "list_design_configurations", "set_joint_limits", "check_motion", "list_joints", "check_target_interference", "check_assembly", "read_chat_turn", "list_open_documents", "get_active_document_name", "get_design_summary", "get_selection", "inspect_entity", "measure_distance", "measure_angle", "get_bounding_boxes", "list_body_faces", "list_body_edges", "list_body_vertices", "list_body_holes", "get_physical_properties", "list_parameters", "get_fusion_expression_reference", "set_parameter", "save_design"}
    expected.add("ask_user")
    if "## Plan mode" in body["instructions"]:
        expected -= {"open_saved_design", "select_entities", "replace_component", "switch_component_configuration",
                     "insert_linked_component", "set_component_suppression", "set_component_visibility",
                     "set_component_isolation", "set_joint_limits", "check_motion", "set_parameter", "save_design"}
        assert tools["set_body_material"]["properties"]["expected_change_id"] == {"type": "null"}
        assert tools["update_component_link"]["properties"]["expected_update_id"] == {"type": "null"}
    else:
        expected.add("update_plan")
        visibility = tools["set_component_visibility"]
        assert set(visibility["required"]) == {"occurrence_ref", "visible"}
        assert visibility["properties"]["visible"] == {"type": "boolean"}
        isolation = tools["set_component_isolation"]
        assert isolation["required"] == ["target"]
        assert {tuple(branch["required"]) for branch in isolation["properties"]["target"]["anyOf"]} == {
            ("document_id",), ("document_id", "entity_token"),
        }
    assert set(tools) == expected
    assignment = next(tool["parameters"] for tool in body["tools"] if tool["name"] == "set_body_material")
    assert set(assignment["required"]) == {"body_ref", "material_ref", "expected_change_id"}
    sketch = next(tool["parameters"] for tool in body["tools"] if tool["name"] == "list_sketch_entities")
    assert sketch["properties"]["include_relationships"] == {"type": "boolean"}
    last = inputs[-1]
    if last.get("type") == "function_call_output":
        assert last["call_id"] == inputs[-2]["call_id"]
        output_parts = last["output"]
        result = json.loads(output_parts if isinstance(output_parts, str) else output_parts[0]["text"])
        if "execution" in result and "error" in result:
            if prompt in ("progress invalid update fixture", "progress surrogate update fixture"):
                assert inputs[-2]["name"] == "update_plan"
                assert result["execution"] == "rejected_before_execution" and "valid JSON" in result["error"]
                output = reply("Invalid progress update rejected.")
            elif prompt == "plan mode fixture":
                assert inputs[-2]["name"] == "save_design"
                assert result["execution"] == "rejected_before_execution" and "Plan mode" in result["error"]
                output = call("get_active_document_name")
            elif prompt == "repeated invalid call" and body["tool_choice"] != "none":
                output = call("unknown_tool")
            elif prompt == "list pulley configurations" and result["execution"] == "rejected_before_execution":
                previous = json.loads(inputs[-2]["arguments"])
                assert previous["offset"] == 1 and "offset 0" in result["error"]
                output = call("list_design_configurations", file_id=previous["file_id"], offset=0)
            else:
                output = reply(result["execution"] + ": " + result["error"])
        elif inputs[-2]["name"] == "update_plan":
            assert result == {"status": "updated"}
            previous = json.loads(inputs[-2]["arguments"])["plan"]
            if prompt in ("progress invalid update fixture", "progress surrogate update fixture"):
                output = call("update_plan")
                output[0]["arguments"] = "{\x00}" if prompt == "progress invalid update fixture" else "{\ud800}"
            elif previous[0]["status"] == "in_progress":
                output = call("get_active_document_name")
            else:
                output = reply("Inspected the design.")
        elif prompt == "progress fixture":
            assert inputs[-2]["name"] == "get_active_document_name"
            output = call("update_plan", plan=[
                {"step": "Read the active design", "status": "completed"},
                {"step": "Confirm the reported name", "status": "completed"},
            ])
        elif inputs[-2]["name"] == "ask_user":
            assert ("## Plan mode" in body["instructions"]) == (prompt == "plan clarification fixture")
            output = reply("Selected: " + result["answer"])
        elif inputs[-2]["name"] == "read_chat_turn":
            if "image" in result:
                assert any(part["type"] == "input_image" and part["image_url"].startswith("data:image/png;base64,")
                           for part in output_parts)
                output = reply("Earlier image loaded.")
            else:
                output = reply(json.loads(result["text"])["prompt"])
        elif inputs[-2]["name"] == "get_bounding_boxes":
            if result["scope"] == "visible_bodies":
                output = call("get_bounding_boxes", target_document_id=result["document_id"],
                              refs=[result["items"][0]["ref"]], offset=0)
            else:
                assert all("requested_token_hash" not in row for row in result["items"])
                output = reply(f"Maximum X is {result['items'][0]['bounds']['max'][0]} mm.")
        elif inputs[-2]["name"] in ("list_body_faces", "list_body_edges", "list_body_holes"):
            tool = inputs[-2]["name"]
            previous = json.loads(inputs[-2]["arguments"])
            if result["next_offset"] is not None:
                output = call(tool, body_ref=previous["body_ref"], offset=result["next_offset"])
            else:
                key, kind = {"list_body_faces": ("surface_type", "Cylinder"), "list_body_edges": ("curve_type", "Circle3D"),
                             "list_body_holes": ("type", "blind")}[tool]
                ref = next(row["ref"] for row in result["items"] if row[key] == kind)
                output = call("select_entities", target_document_id=result["document_id"], refs=[ref], append=False)
        elif inputs[-2]["name"] == "list_body_vertices":
            previous = json.loads(inputs[-2]["arguments"])
            if result["next_offset"] is not None:
                output = call("list_body_vertices", body_ref=previous["body_ref"], offset=result["next_offset"])
            else:
                first_page = next(json.loads(inputs[i + 1]["output"]) for i, item in enumerate(inputs)
                                  if item.get("name") == "list_body_vertices")
                output = call("measure_distance", first=first_page["items"][0]["ref"], second=result["items"][0]["ref"])
        elif inputs[-2]["name"] == "list_open_documents":
            if prompt.startswith(("summarize design ", "save design ")):
                verb, _, name = prompt.split(" ", 2)
                doc = next(d for d in result["documents"] if d["name"] == name)
                output = call("save_design" if verb == "save" else "get_design_summary", target_document_id=doc["document_id"])
            elif prompt == "list then read active":
                output = call("get_active_document_name")
            elif prompt.startswith("physical properties of design "):
                name = prompt.removeprefix("physical properties of design ")
                doc = next(d for d in result["documents"] if d["name"] == name)
                output = call("get_physical_properties", target={"document_id": doc["document_id"]})
            else:
                names = [d["name"] for d in result["documents"]]
                output = reply("Open designs: " + ", ".join(names) if names else "No open designs.")
        elif inputs[-2]["name"] == "search_designs" and prompt == "inspect saved pulley":
            output = call("get_design_summary", target_document_id=None, file_id=result["entries"][0]["file_id"])
        elif inputs[-2]["name"] == "search_designs" and prompt == "open and summarize the saved pulley":
            output = call("open_saved_design", file_id=result["entries"][0]["file_id"])
        elif inputs[-2]["name"] == "open_saved_design":
            output = call("get_design_summary", target_document_id=result["document_id"], file_id=None)
        elif inputs[-2]["name"] == "search_designs" and prompt == "list pulley configurations":
            output = call("list_design_configurations", file_id=result["entries"][0]["file_id"], offset=1)
        elif inputs[-2]["name"] == "search_designs" and prompt == "insert the pulley at an offset":
            previous = json.loads(inputs[-2]["arguments"])
            output = call("insert_linked_component", target_document_id=previous["target_document_id"],
                          source_version_id=result["entries"][0]["version_id"], offset_mm=[12.5, -20, 5])
        elif inputs[-2]["name"] == "list_design_configurations":
            if result["next_offset"] is not None:
                output = call("list_design_configurations", file_id=result["file_id"], offset=result["next_offset"])
            elif prompt == "switch selected component to 40 mm":
                selected = next(json.loads(item["arguments"])["ref"] for item in inputs
                                if item.get("name") == "inspect_entity")
                row = next(row for row in result["configurations"] if row["name"] == "40 mm")
                output = call("switch_component_configuration", occurrence_ref=selected,
                              configuration_ref={"file_id": result["file_id"], "version_id": result["version_id"],
                                                 "row_id": row["row_id"]})
            else:
                output = reply(f'{result["name"]} has {result["total"]} configurations.')
        elif inputs[-2]["name"] == "search_designs":
            output = call("get_selection")
        elif inputs[-2]["name"] == "set_component_suppression":
            action = "Suppressed" if result["suppressed"] else "Restored"
            output = reply(f'{action} {result["path"]}.')
        elif inputs[-2]["name"] == "set_component_visibility":
            state = "visible" if result["visible"] else "hidden"
            output = reply(f'{result["occurrence_path"]} is {state}.')
        elif inputs[-2]["name"] == "set_component_isolation":
            output = reply({"isolated": f'Isolated {result["occurrence_path"]}.',
                            "already_isolated": f'{result["occurrence_path"]} is already isolated.',
                            "exited": "Exited isolation.",
                            "not_isolated": "No component placement is isolated."}[result["status"]])
        elif inputs[-2]["name"] == "search_materials":
            candidate = next(entry for entry in result["entries"] if entry["exact"])
            selection = json.loads(inputs[-3]["output"])["items"][0]["ref"]
            change_id = None
            if prompt == "yes, assign it to both placements":
                recorded = next(i["content"] for i in reversed(inputs)
                                if i.get("content", "").startswith("Recorded turn: "))
                change_id = json.loads(recorded.removeprefix("Recorded turn: "))["calls"][-1]["result"]["change_id"]
            output = call("set_body_material", body_ref=selection, expected_change_id=change_id,
                          material_ref={key: candidate[key] for key in ("library_id", "material_id")})
        elif inputs[-2]["name"] == "set_body_material":
            output = (reply("Apply to " + ", ".join(result["affected_placements"]) + "?") if result["status"] == "preview"
                      else reply(f'{result["material_name"]}, {result["mass_kg"]:g} kg per body.'))
        elif inputs[-2]["name"] == "replace_component":
            output = reply("Replaced " + result["before"] + " with " + result["after"])
        elif inputs[-2]["name"] == "insert_linked_component":
            output = reply("Inserted " + result["occurrence_path"])
        elif inputs[-2]["name"] == "update_component_link":
            if result["status"] == "preview":
                output = reply("Update together: " + ", ".join(result["affected_placements"]) + "?")
            else:
                output = reply(f'Updated to v{result["to_version"]}. Moved: ' + ", ".join(result["moved_placements"]))
        elif inputs[-2]["name"] == "switch_component_configuration":
            output = reply(f'{result["occurrence_path"]} is configured as {result["configuration"]}.')
        elif inputs[-2]["name"] == "inspect_entity" and prompt == "switch selected component to 40 mm":
            output = call("list_design_configurations", file_id=result["properties"]["configuration_source_file_id"], offset=0)
        elif inputs[-2]["name"] == "get_selection" and prompt == "replace the selected pulley":
            catalogue = next(json.loads(item["output"]) for item in inputs if item.get("type") == "function_call_output")
            output = call("replace_component", occurrence_ref=result["items"][0]["ref"],
                          replacement_version_id=catalogue["entries"][0]["version_id"])
        elif inputs[-2]["name"] == "get_selection":
            if prompt == "switch selected component to 40 mm":
                output = call("inspect_entity", ref=result["items"][0]["ref"])
            elif prompt in ("hide the selected component", "show the selected component"):
                output = call("set_component_visibility", occurrence_ref=result["items"][0]["ref"],
                              visible=prompt.startswith("show"))
            elif prompt == "isolate the selected component":
                output = call("set_component_isolation", target=result["items"][0]["ref"])
            elif prompt in ("assign the selected body to Aluminum 6061", "yes, assign it to both placements"):
                output = call("search_materials", query="Aluminum 6061", offset=0)
            elif prompt in ("update the selected link", "yes, update both copies"):
                expected = None
                if prompt == "yes, update both copies":
                    recorded = next(i["content"] for i in reversed(inputs)
                                    if i.get("content", "").startswith("Recorded turn: "))
                    expected = json.loads(recorded.removeprefix("Recorded turn: "))["calls"][-1]["result"]["update_id"]
                output = call("update_component_link", occurrence_ref=result["items"][0]["ref"],
                              expected_update_id=expected)
            elif prompt == "check selected solids":
                output = call("check_target_interference", target_document_id=result["document_id"],
                              targets=[item["ref"] for item in result["items"]])
            elif prompt == "append the second selected entity":
                output = call("select_entities", target_document_id=result["document_id"],
                              refs=[result["items"][1]["ref"]], append=True)
            elif prompt == "highlight the second selected entity":
                output = call("select_entities", target_document_id=result["document_id"], refs=[result["items"][1]["ref"]])
            elif prompt == "measure my selected pair":
                output = call("measure_distance", first=result["items"][0]["ref"], second=result["items"][1]["ref"])
            elif prompt == "measure the angle of my selected pair":
                output = call("measure_angle", first=result["items"][0]["ref"], second=result["items"][1]["ref"])
            elif prompt == "highlight a cylindrical face on the selected body":
                output = call("list_body_faces", body_ref=result["items"][0]["ref"], offset=0)
            elif prompt == "highlight a circular edge on the selected body":
                output = call("list_body_edges", body_ref=result["items"][0]["ref"], offset=0)
            elif prompt == "highlight a blind hole on the selected body":
                output = call("list_body_holes", body_ref=result["items"][0]["ref"], offset=0)
            elif prompt == "measure the corners of the selected body":
                output = call("list_body_vertices", body_ref=result["items"][0]["ref"], offset=0)
            elif prompt == "physical properties of my selected occurrence":
                output = call("get_physical_properties", target=result["items"][0]["ref"])
            elif prompt in ("inspect my selected face", "inspect its owning body"):
                output = call("inspect_entity", ref=result["items"][0]["ref"])
            elif prompt == "summarize the selected design" and result["document_id"] is not None:
                output = call("get_design_summary", target_document_id=result["document_id"])
            else:
                output = reply(f'{result["document_name"]}: {result["total"]} selected.')
        elif inputs[-2]["name"] == "select_entities":
            output = reply(f'{result["total"]} selected.')
        elif inputs[-2]["name"] == "save_design":
            output = reply(f'Fusion saved {result["document_name"]}. Cloud completion is unverified.'
                           if result["status"] == "saved" else f'{result["document_name"]} is already saved.')
        elif inputs[-2]["name"] == "get_fusion_expression_reference":
            assert "if(plate_width < 100 mm; 4; 6)" in result["reference"]
            output = reply("Use a semicolon between function arguments.")
        elif inputs[-2]["name"] == "set_joint_limits":
            output = reply(f'The upper limit is {result["after"]["maximum"]:g} mm.')
        elif inputs[-2]["name"] == "check_motion":
            if prompt == "sample my slider at 0, 10, 10, 5 mm":
                positions = ", ".join(f'{row["position"]:g}' for row in result["samples"])
                unchanged = ", ".join(f'{row["position"]:g}' for row in result["samples"] if row["no_movement"])
                output = reply(f"Checked {positions} mm. No movement at {unchanged} mm. Restored.")
            else:
                output = reply(f'Checked {len(result["samples"])} positions; restored.')
        elif inputs[-2]["name"] == "list_timeline":
            args = json.loads(inputs[-2]["arguments"])
            if prompt in ("what defines the Cut extrusion", "inspect the Edge Round fillet", "where does Spot Drill stop",
                          "inspect the Edge Bevel chamfer", "inspect the Housing Shell", "inspect the Bolt Pattern",
                          "inspect the Collar revolve", "inspect the Stock Mirror", "inspect the Slot Sweep",
                          "inspect the Housing Loft", "inspect the Cutter Combine", "inspect the Stock Split",
                          "inspect the Shaft Thread", "inspect the Wall Thicken", "inspect the Mold Draft",
                          "inspect the Brace Rib", "inspect the Channel Web"):
                output = call("inspect_feature", feature_ref=result["entries"][0]["ref"])
            elif result["next_offset"] is None:
                output = reply(f'{result["document_name"]}: {result["warnings"]} warnings and {result["errors"]} errors.')
            else:
                output = call("list_timeline", **(args | {"offset": result["next_offset"]}))
        elif inputs[-2]["name"] == "inspect_feature":
            if result["type"] == "HoleFeature":
                output = reply(f"{result['name']} stops at {result['extent']['target']['name']}.")
            elif result["type"] == "FilletFeature":
                if result["document_name"] is None:
                    output = call("get_design_summary", target_document_id=result["document_id"], file_id=None)
                else:
                    radius = result["edge_sets"]["items"][0]["radius"]["value"]
                    output = reply(f"{result['name']} uses a {radius:g} mm radius.")
            elif result["type"] == "ChamferFeature":
                edge_set = result["edge_sets"]["items"][0]
                output = reply(f"{result['name']} uses {edge_set['distance']['value']:g} mm at {edge_set['angle']['value']:g} degrees.")
            elif result["type"] == "ShellFeature":
                inside = result["inside_thickness"]
                output = reply(f"{result['name']} is set to {inside['value']:g} mm inward.")
            elif result["type"] == "CircularPatternFeature":
                output = reply(f"{result['name']} has {result['position_count']} positions across "
                               f"{result['total_angle']['value']:g} degrees.")
            elif result["type"] == "RevolveFeature":
                output = reply(f"{result['name']} ends at {result['extent']['target']['name']}.")
            elif result["type"] == "MirrorFeature":
                assert result["combine_requested"] is True and result["health"] == "warning"
                assert result["plane"]["ref"] and result["inputs"]["total"] is None
                output = reply(result["message"])
            elif result["type"] == "SweepFeature":
                assert result["path"] is None and result["profiles"]["items"][0]["ref"]
                output = reply(f"{result['name']} sweeps {result['distance_one']['value']:.0%} of its path.")
            elif result["type"] == "LoftFeature":
                section = result["sections"]["items"][0]
                assert section["source"]["entity"]["ref"]
                output = reply(f"{result['name']} starts at {section['end_condition']['angle']['value']:g} degrees.")
            elif result["type"] == "CombineFeature":
                assert result["target_body"]["ref"] and result["tool_bodies"]["items"][0]["ref"]
                output = reply(f"{result['name']} used {result['operation'].title()} on {result['target_body']['name']}.")
            elif result["type"] == "SplitBodyFeature":
                assert result["splitting_tool"]["sketch"]["ref"] and result["split_bodies"]["items"][0]["ref"]
                output = reply(f"{result['name']} uses {result['splitting_tool']['sketch']['name']}.")
            elif result["type"] == "ThreadFeature":
                assert result["associated_faces"]["items"][0]["ref"] and result["associated_bodies"]["items"][0]["ref"]
                output = reply(f"{result['name']} is {result['thread']['designation']}.")
            elif result["type"] == "ThickenFeature":
                assert result["associated_faces"]["items"][0]["ref"] and result["associated_bodies"]["items"][0]["ref"]
                assert result["is_symmetric"]
                output = reply(f"{result['name']} is {result['thickness']['value']:g} mm per side.")
            elif result["type"] == "DraftFeature":
                assert result["pull_reference"]["ref"] and result["associated_faces"]["items"][0]["ref"]
                angles = result["definition"]
                output = reply(f"{result['name']} uses {angles['angle_one']['value']:g} and "
                               f"{angles['angle_two']['value']:g} degrees.")
            elif result["type"] == "RibFeature":
                assert result["profile_curves"]["items"][0]["sketch"]["ref"] and result["associated_bodies"]["items"][0]["ref"]
                assert result["extent_type"] == "distance" and result["is_symmetric"]
                output = reply(f"{result['name']} is {result['thickness']['value']:g} mm total and "
                               f"has a {result['depth']['value']:g} mm depth.")
            elif result["type"] == "WebFeature":
                assert result["profile_curves"]["items"][0]["sketch"]["ref"] and result["associated_bodies"]["items"][0]["ref"]
                assert result["extend_curves"] is False and result["extent_type"] == "to_next"
                output = reply(f"{result['name']} is To Next with Extend Curves off.")
            else:
                sketch = result["profiles"]["items"][0]["sketch"]["name"]
                expression = result["extent_one"]["distance"]["expression"]
                output = reply(f"{result['name']} uses {sketch} and is driven by {expression}.")
        elif inputs[-2]["name"] == "list_sketches":
            args = json.loads(inputs[-2]["arguments"])
            if prompt == "what constrains sketch Layout":
                output = call("list_sketch_entities", sketch_ref=result["entries"][0]["ref"], filter="all",
                              offset=0, include_relationships=True)
            elif result["next_offset"] is None:
                output = reply(f'{result["document_name"]}: {result["counts"]["underconstrained"]} underconstrained sketches.')
            else:
                output = call("list_sketches", **(args | {"offset": result["next_offset"]}))
        elif inputs[-2]["name"] == "list_sketch_entities":
            args = json.loads(inputs[-2]["arguments"])
            if result["next_offset"] is not None:
                output = call("list_sketch_entities", **(args | {"offset": result["next_offset"]}))
            else:
                output = reply(f'{result["sketch"]["name"]}: {result["counts"]["underconstrained"]} underconstrained entities.')
        elif inputs[-2]["name"] == "list_component_links":
            args = json.loads(inputs[-2]["arguments"])
            if result["next_offset"] is None:
                output = reply(f'{result["matching"]} links need attention in {result["document_name"]}.')
            else:
                output = call("list_component_links", **(args | {"offset": result["next_offset"]}))
        elif inputs[-2]["name"] == "list_joints":
            if prompt == "cap slider at 8 mm":
                joint = result["joints"][0]
                output = call("set_joint_limits", ref=joint["ref"], assembly_path=joint["assembly_path"],
                              unit="mm", minimum="keep", maximum=8)
            elif prompt == "sweep my slider":
                joint = result["joints"][0]
                output = call("check_motion", ref=joint["ref"], assembly_path=joint["assembly_path"],
                              unit=joint["motion"]["unit"], start=0, end=10, step=5, positions=None)
            elif prompt == "sample my slider at 0, 10, 10, 5 mm":
                joint = result["joints"][0]
                output = call("check_motion", ref=joint["ref"], assembly_path=joint["assembly_path"],
                              unit=joint["motion"]["unit"], start=None, end=None, step=None, positions=[0, 10, 10, 5])
            elif result["next_offset"] is None:
                output = reply(f'{result["document_name"]}: {result["total"]} joints.')
            else:
                args = json.loads(inputs[-2]["arguments"])
                output = call("list_joints", target_document_id=args["target_document_id"], offset=result["next_offset"])
        elif inputs[-2]["name"] == "list_parameters":
            if prompt == "halve all dimensions":
                output = call("inspect_entity", ref={"entity_token":"invented", "document_id":"a"})
            elif prompt == "change width to 4 mm":
                args = json.loads(inputs[-2]["arguments"])
                row = result["parameters"][0]
                output = call("set_parameter", target_document_id=args["target_document_id"], name=row["name"],
                              expected_expression=row["expression"], expression="4 mm")
            elif result["next_offset"] is None:
                output = reply(result["document_name"] + ": parameter list complete.")
            else:
                args = json.loads(inputs[-2]["arguments"])
                output = call("list_parameters", target_document_id=args["target_document_id"], offset=result["next_offset"])
        elif inputs[-2]["name"] == "set_parameter":
            output = reply("The width is " + result["current"]["expression"] + ".")
        elif inputs[-2]["name"] == "check_target_interference":
            count = len(result["pairs"])
            output = reply(f'{count} overlap{"s" if count != 1 else ""}.')
        elif inputs[-2]["name"] == "check_assembly":
            if prompt == "check this assembly":
                assert set(result["checks"]) == {"interference", "duplicate_placements", "joint_health",
                                                 "suppressed_joints", "unanchored_groups", "constraint_health"}
                assert result["checks"]["unanchored_groups"]["findings"][0]["placements"][0]["ref"]["entity_token"] == "panel-exact"
                issue = result["checks"]["unanchored_groups"]["issues"][0]
                assert (issue["relationship_type"], issue["relationship_name"], issue["known_placement_paths"]) == (
                    "as_built_joint", "Foot hinge", ["Foot:1"])
                constraint = result["checks"]["constraint_health"]["findings"][0]
                assert constraint["name"] == "Guide alignment" and constraint["diagnostic_source"] == "timeline"
                output = reply("Six checks returned.")
            elif prompt == "check repeated joint checks":
                assert set(result["checks"]) == {"suppressed_joints", "joint_health"}
                output = reply("Two joint checks returned.")
            elif prompt == "check and highlight duplicate placements":
                args = json.loads(inputs[-2]["arguments"])
                duplicates = result["checks"]["duplicate_placements"]
                output = call("select_entities", target_document_id=args["target_document_id"],
                              refs=[p["ref"] for p in duplicates["findings"][0]["placements"]])
            else:
                duplicates = result["checks"]["duplicate_placements"]
                output = reply(f'{duplicates["total_findings"]} duplicate placement groups.')
        elif inputs[-2]["name"] == "measure_distance":
            output = reply(f'Minimum distance: {result["distance"]:g} {result["unit"]}.')
        elif inputs[-2]["name"] == "measure_angle":
            output = reply(f'Angle: {result["angle"]:g} {result["unit"]}.')
        elif inputs[-2]["name"] == "get_physical_properties":
            scope = result["occurrence_path"] or result["document_name"]
            output = reply(f'{scope} has mass {result["mass"]:g} {result["units"]["mass"]}.')
        elif inputs[-2]["name"] == "inspect_entity":
            if prompt == "inspect saved pulley":
                if result["type"].endswith("BRepBody"):
                    output = call("inspect_entity", ref=result["relationships"]["faces"]["items"][0]["ref"])
                else:
                    output = reply(f'{result["document_name"]}: inspected {result["type"]}.')
            elif prompt == "inspect its owning body" and "owning_body" in result:
                output = call("inspect_entity", ref=result["owning_body"]["ref"])
            else:
                area = result["properties"]["area"]
                output = reply(f'{result["document_name"]}: {area["value"]:g} {area["unit"]}.')
        elif inputs[-2]["name"] == "get_design_summary" and prompt == "inspect saved pulley":
            output = call("inspect_entity", ref=result["bodies"][0]["ref"])
        elif inputs[-2]["name"] == "get_design_summary" and prompt.startswith(("suppress occurrence ", "restore occurrence ")):
            verb, _, path = prompt.split(" ", 2)
            scope = result.get("suppressed_occurrences", [])
            if verb == "suppress":
                scope = scope + [placement for group in result["groups"] for placement in group["placements"]]
            matches = [row["ref"] for row in scope if row["path"] == path]
            output = (call("set_component_suppression", ref=matches[0], suppressed=verb == "suppress")
                      if len(matches) == 1 else reply("Could not identify one exact placement."))
        elif inputs[-2]["name"] == "get_design_summary":
            output = reply(f'{result["name"]}: {len(result["groups"])} groups, {len(result["bodies"])} bodies, {result["length_unit"]}.')
        else:
            name = result["name"]
            output = reply(f"The active design is {name}." if name is not None else "No design is active.")
    elif prompt in ("replace the selected pulley", "inspect saved pulley", "list pulley configurations",
                    "insert the pulley at an offset", "open and summarize the saved pulley"):
        start = json.loads(inputs[-2]["content"])
        output = call("search_designs", query="pulley", project=None, offset=0,
                      target_document_id=start["starting_document_id"]
                      if prompt in ("replace the selected pulley", "insert the pulley at an offset") else None)
    elif prompt.startswith(("suppress occurrence ", "restore occurrence ")):
        start = json.loads(inputs[-2]["content"])
        output = call("get_design_summary", target_document_id=start["starting_document_id"], file_id=None)
    elif prompt.startswith("physical properties of design "):
        output = call("list_open_documents")
    elif prompt in ("physical properties of my selected occurrence", "switch selected component to 40 mm",
                    "update the selected link", "yes, update both copies",
                    "hide the selected component", "show the selected component", "isolate the selected component",
                    "assign the selected body to Aluminum 6061", "yes, assign it to both placements"):
        output = call("get_selection")
    elif prompt == "exit isolation":
        start = json.loads(inputs[-2]["content"])
        output = call("set_component_isolation", target={"document_id": start["starting_document_id"]})
    elif prompt in ("list assembly joints", "sweep my slider", "cap slider at 8 mm", "sample my slider at 0, 10, 10, 5 mm"):
        start = json.loads(inputs[-2]["content"])
        output = call("list_joints", target_document_id=start["starting_document_id"], offset=0)
    elif prompt == "check timeline issues":
        start = json.loads(inputs[-2]["content"])
        output = call("list_timeline", target_document_id=start["starting_document_id"], filter="issues", offset=0)
    elif prompt in ("what defines the Cut extrusion", "inspect the Edge Round fillet", "where does Spot Drill stop",
                    "inspect the Edge Bevel chamfer", "inspect the Housing Shell", "inspect the Bolt Pattern",
                    "inspect the Collar revolve", "inspect the Stock Mirror", "inspect the Slot Sweep",
                    "inspect the Housing Loft", "inspect the Cutter Combine", "inspect the Stock Split",
                    "inspect the Shaft Thread", "inspect the Wall Thicken", "inspect the Mold Draft",
                    "inspect the Brace Rib", "inspect the Channel Web"):
        start = json.loads(inputs[-2]["content"])
        output = call("list_timeline", target_document_id=start["starting_document_id"], filter="all", offset=0)
    elif prompt == "which sketches are underconstrained":
        start = json.loads(inputs[-2]["content"])
        output = call("list_sketches", target_document_id=start["starting_document_id"], filter="underconstrained", offset=0)
    elif prompt == "what constrains sketch Layout":
        start = json.loads(inputs[-2]["content"])
        output = call("list_sketches", target_document_id=start["starting_document_id"], filter="all", offset=0)
    elif prompt == "which links have newer versions":
        start = json.loads(inputs[-2]["content"])
        output = call("list_component_links", target_document_id=start["starting_document_id"], filter=None, offset=0)
    elif prompt == "save this design":
        start = json.loads(inputs[-2]["content"])
        output = call("save_design", target_document_id=start["starting_document_id"])
    elif prompt in ("check duplicate placements", "check and highlight duplicate placements"):
        start = json.loads(inputs[-2]["content"])
        output = call("check_assembly", target_document_id=start["starting_document_id"], checks=["duplicate_placements"])
    elif prompt == "check this assembly":
        start = json.loads(inputs[-2]["content"])
        output = call("check_assembly", target_document_id=start["starting_document_id"], checks=None)
    elif prompt == "check repeated joint checks":
        start = json.loads(inputs[-2]["content"])
        output = call("check_assembly", target_document_id=start["starting_document_id"],
                      checks=["suppressed_joints", "joint_health"] * 4000)
    elif prompt == "look up conditional expression syntax":
        output = call("get_fusion_expression_reference")
    elif prompt == "describe the attached screenshot":
        assert any(part["type"] == "input_image" and part["image_url"].startswith("data:image/png;base64,")
                   for part in content)
        output = reply("Screenshot received.")
    elif prompt == "refer to the previous screenshot":
        assert any(part["type"] == "input_image" for message in inputs if message.get("role") == "user"
                   and isinstance(message.get("content"), list) for part in message["content"])
        output = reply("Recent screenshot replayed.")
    elif prompt == "recall the first image":
        output = call("read_chat_turn", turn=1, offset=0, image_number=1)
    elif prompt == "recall first prompt":
        output = call("read_chat_turn", turn=1, offset=0)
    elif prompt == "what happened?":
        recorded = next(i["content"] for i in reversed(inputs) if i.get("content", "").startswith("Recorded turn: "))
        previous = json.loads(recorded.removeprefix("Recorded turn: "))
        assert previous["calls"][0]["name"] == "list_parameters"
        assert previous["calls"][1]["error"].startswith("Rejected before execution:")
        assert any(i.get("content") == "halve all dimensions" for i in inputs)
        output = reply("The requested resize was rejected before execution.")
    elif prompt in ("halve all dimensions", "list the design parameters", "change width to 4 mm"):
        start = json.loads(inputs[-2]["content"])
        output = call("list_parameters", target_document_id=start["starting_document_id"], offset=0)
    elif prompt == "repeat previous response":
        prior = [item for item in inputs if item.get("role") == "assistant"]
        output = reply(prior[-1]["content"] if prior else "No previous answer.")
    elif prompt in stream_gates:
        output = reply("Planning only", "commentary") + reply("Untagged only", None) + reply("Actual streamed answer.")
    elif prompt == "stream credential fixture":
        credential = request.headers["authorization"].removeprefix("Bearer ")
        output = reply(f"trace-prefix {credential} trace-suffix", "commentary") + reply("Actual streamed answer.")
    elif prompt == "untagged stream fixture":
        output = reply("Untagged answer.", None)
    elif prompt == "steering fixture: preserve tool recovery":
        assert body["tool_choice"] == "auto"
        output = call("get_active_document_name")
    elif prompt.startswith("steering fixture: "):
        if prompt == "steering fixture: report only":
            assert inputs[-2] == {"role": "user", "content": "Keep the original design in view."}
            assert json.loads(inputs[-3]["output"]) == {"name": "Original"}
        output = reply("Followed: " + prompt.removeprefix("steering fixture: "))
    elif prompt in ("progress fixture", "progress invalid update fixture", "progress surrogate update fixture"):
        output = call("update_plan", plan=[
            {"step": "Read the active design", "status": "in_progress"},
            {"step": "Verify the result", "status": "pending"},
        ])
    elif prompt == "plan mode fixture":
        output = call("save_design", target_document_id=json.loads(inputs[-2]["content"])["starting_document_id"])
    elif prompt in ("plan clarification fixture", "open clarification fixture"):
        options = ["Front housing", "Rear housing"] if prompt.startswith("plan") else []
        output = call("ask_user", question="Which housing?", options=options)
    elif prompt == "trace retry":
        if request.headers.get("x-stainless-retry-count") == "0":
            return Response(b"temporary upstream outage\n", status_code=503,
                            headers={"x-request-id": "req-first", "retry-after-ms": "10"})
        received = hashlib.sha256(await request.body()).hexdigest()
        obj = {"id": "resp_retry", "object": "response", "created_at": 1, "model": body["model"] + "-fixture-revision",
               "status": "completed", "output": reply("Recovered."), "fixture_received_sha256": received,
               "usage": {"input_tokens": 12, "input_tokens_details": {"cached_tokens": 4}, "output_tokens": 5,
                         "output_tokens_details": {"reasoning_tokens": 2}, "total_tokens": 17}}
        return response_events(obj, prompt, {"x-request-id": "req-second"})
    elif prompt == "measure the first visible body":
        start = json.loads(inputs[-2]["content"])
        output = call("get_bounding_boxes", target_document_id=start["starting_document_id"], refs=None, offset=0)
    elif prompt == "provider failure":
        raise HTTPException(403, "fixture provider rejection " + request.headers["authorization"].removeprefix("Bearer "))
    else:
        requested = {"highlight the second selected entity": "get_selection", "append the second selected entity": "get_selection",
                     "check selected solids": "get_selection", "repeated invalid call": "unknown_tool", "request unknown tool": "unknown_tool", "list then read active": "list_open_documents",
                     "list open designs": "list_open_documents", "what is selected?": "get_selection",
                     "summarize the selected design": "get_selection", "inspect my selected face": "get_selection",
                     "highlight a cylindrical face on the selected body": "get_selection",
                     "highlight a circular edge on the selected body": "get_selection",
                     "highlight a blind hole on the selected body": "get_selection",
                     "measure the corners of the selected body": "get_selection",
                     "measure the angle of my selected pair": "get_selection",
                     "inspect its owning body": "get_selection", "measure my selected pair": "get_selection"}
        tool = "list_open_documents" if prompt.startswith(("summarize design ", "save design ")) else requested.get(prompt, "get_active_document_name")
        output = call(tool)
    return response_events({"id": "resp_" + uuid4().hex, "object": "response", "created_at": 1,
                            "model": body["model"], "status": "completed", "output": output}, prompt)

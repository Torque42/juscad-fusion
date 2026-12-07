"""Validate one bounded inspection before storing its properties or following its references."""

from typing import Literal

from pydantic import Field, FiniteFloat

from .assembly_checks import assembly_refs
from .body_topology import BODY_TOPOLOGY_PAGES
from .features import feature_entities
from .tool_results import EntityRef, FileEntityRef, ToolResultField, fits_result_budget, ref_scope_matches


class Measurement(ToolResultField):
    value: FiniteFloat | list[FiniteFloat]
    unit: str = Field(min_length=1)


class RelatedItem(ToolResultField):
    label: str | None
    ref: EntityRef | FileEntityRef | None


class RelatedList(ToolResultField):
    total: int = Field(ge=0)
    omitted: int = Field(ge=0)
    items: list[RelatedItem]


class Inspection(ToolResultField):
    type: str = Field(min_length=1)
    document_name: str | None
    label: str | None
    assembly_path: str | None
    coordinate_frame: Literal["design_root", "component_definition", "unknown"]
    properties: dict[str, str | bool | int | FiniteFloat | list[FiniteFloat] | Measurement]
    unavailable: list[str]
    owning_body: RelatedItem | None = None
    relationships: dict[str, RelatedList]


class Unsupported(ToolResultField):
    status: Literal["unsupported"]
    document_name: str | None
    type: str = Field(min_length=1)


def valid_inspection(result, target, file_id=None):
    try:
        if not isinstance(result, dict) or not fits_result_budget(result):
            return False
        if "status" in result:
            Unsupported.model_validate(result)
            return True
        parsed = Inspection.model_validate(result)
    except (ValueError, TypeError, RecursionError):
        return False
    for group in parsed.relationships.values():
        if group.total != group.omitted + len(group.items):
            return False
        if any(item.ref and not ref_scope_matches(item.ref, target, file_id) for item in group.items):
            return False
    body = parsed.owning_body
    return not body or not body.ref or ref_scope_matches(body.ref, target, file_id)


def returned_refs(tool, result):
    """Only references actually issued this run can become inspection arguments."""
    if tool == "list_joints":
        yield from (joint.get("ref") for joint in result["joints"])
    elif tool in ("list_sketches", "list_timeline"):
        yield from (row.get("ref") for row in result["entries"])
    elif tool == "inspect_feature":
        yield from (entity["ref"] for entity in feature_entities(result))
    elif tool in ("get_selection", "select_entities") or tool in BODY_TOPOLOGY_PAGES:
        yield from (item["ref"] for item in result["items"])
    elif tool == "get_bounding_boxes":
        yield from (item["ref"] for item in result["items"] if item["error"] is None)
    elif tool in ("get_design_summary", "check_duplicate_placements"):
        yield from (p["ref"] for group in result["groups"] for p in group["placements"])
        if tool == "get_design_summary":
            yield from (body["ref"] for body in result["bodies"])
            yield from (row["ref"] for row in result.get("suppressed_occurrences", ()))
    elif tool == "set_component_suppression":
        yield result["ref"]
    elif tool in ("check_assembly", "check_target_interference"):
        yield from assembly_refs(result)
    elif tool == "inspect_entity":
        if result.get("owning_body"):
            yield result["owning_body"]["ref"]
        for group in result.get("relationships", {}).values():
            yield from (item["ref"] for item in group["items"])


def pilot_inspection(result):
    public = dict(result)
    if "properties" in public:
        public["properties"] = {key: value for key, value in public["properties"].items()
                                if key not in ("configuration_source_file_id", "configuration_source_version_id")}
    if public.get("owning_body"):
        public["owning_body"] = {"label": public["owning_body"]["label"]}
    if "relationships" in public:
        public["relationships"] = {
            name: {**group, "items": [{"label": item["label"]} for item in group["items"]]}
            for name, group in public["relationships"].items()
        }
    return public

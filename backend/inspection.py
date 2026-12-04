"""Validate one bounded inspection before storing its properties or following its references."""

from typing import Literal

from pydantic import Field, FiniteFloat

from .tool_results import EntityRef, ToolResultField, fits_result_budget


class Measurement(ToolResultField):
    value: FiniteFloat | list[FiniteFloat]
    unit: str = Field(min_length=1)


class RelatedItem(ToolResultField):
    label: str | None
    ref: EntityRef | None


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


def valid_inspection(result, target):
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
        if any(item.ref and item.ref.document_id != target for item in group.items):
            return False
    body = parsed.owning_body
    return not body or not body.ref or body.ref.document_id == target


def returned_refs(tool, result):
    """Only references actually issued this run can become inspection arguments."""
    if tool == "list_joints":
        yield from (joint.get("ref") for joint in result["joints"])
    elif tool in ("get_selection", "select_entities"):
        yield from (item["ref"] for item in result["items"])
    elif tool == "get_design_summary":
        yield from (p["ref"] for group in result["groups"] for p in group["placements"])
        yield from (body["ref"] for body in result["bodies"])
    elif tool == "inspect_entity":
        if result.get("owning_body"):
            yield result["owning_body"]["ref"]
        for group in result.get("relationships", {}).values():
            yield from (item["ref"] for item in group["items"])


def pilot_inspection(result):
    public = dict(result)
    if public.get("owning_body"):
        public["owning_body"] = {"label": public["owning_body"]["label"]}
    if "relationships" in public:
        public["relationships"] = {
            name: {**group, "items": [{"label": item["label"]} for item in group["items"]]}
            for name, group in public["relationships"].items()
        }
    return public

"""Validate the adapter's compact UTF-8 summary before persisting it or sending it to the model."""

from typing import Literal

from pydantic import Field

from .tool_results import EntityRef, ToolResultField, fits_result_budget


class Placement(ToolResultField):
    path: str
    ref: EntityRef


class ComponentGroup(ToolResultField):
    parent_path: str | None
    component_name: str
    count: int = Field(gt=0)
    placements: list[Placement]


class Body(ToolResultField):
    parent_path: str | None
    name: str
    kind: Literal["solid", "surface"]
    ref: EntityRef


class DesignSummary(ToolResultField):
    name: str
    length_unit: str = Field(min_length=1)
    groups: list[ComponentGroup]
    bodies: list[Body]
    omitted_groups: int = Field(ge=0)
    omitted_placements: int = Field(ge=0)
    omitted_bodies: int = Field(ge=0)


def valid_summary(result, target):
    try:
        if not fits_result_budget(result):
            return False
        summary = DesignSummary.model_validate(result)
    except (ValueError, TypeError, RecursionError):
        return False
    missing = 0
    for group in summary.groups:
        if len(group.placements) > group.count or any(p.ref.document_id != target for p in group.placements):
            return False
        missing += group.count - len(group.placements)
    hidden = summary.omitted_placements - missing
    if hidden < summary.omitted_groups or (not summary.omitted_groups and hidden != 0):
        return False
    return all(b.ref.document_id == target for b in summary.bodies)

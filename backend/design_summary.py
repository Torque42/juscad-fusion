"""Validate the adapter's compact UTF-8 summary before persisting it or sending it to the model."""

from typing import Literal

from pydantic import Field

from .component_suppression import FileSuppressionRef, SuppressionRef
from .tool_results import EntityRef, FileEntityRef, ToolResultField, fits_result_budget, ref_scope_matches


class Placement(ToolResultField):
    path: str
    ref: EntityRef | FileEntityRef


class ComponentGroup(ToolResultField):
    parent_path: str | None
    component_name: str
    count: int = Field(gt=0)
    placements: list[Placement]


class Body(ToolResultField):
    parent_path: str | None
    name: str
    kind: Literal["solid", "surface"]
    ref: EntityRef | FileEntityRef


class SuppressedOccurrence(ToolResultField):
    path: str = Field(min_length=1)
    ref: SuppressionRef | FileSuppressionRef


class DesignSummary(ToolResultField):
    name: str
    length_unit: str = Field(min_length=1)
    groups: list[ComponentGroup]
    bodies: list[Body]
    omitted_groups: int = Field(ge=0)
    omitted_placements: int = Field(ge=0)
    omitted_bodies: int = Field(ge=0)
    suppressed_occurrences: list[SuppressedOccurrence] = Field(default_factory=list)
    omitted_suppressed_occurrences: int = Field(default=0, ge=0)
    unavailable_suppression_records: int | None = Field(default=0, ge=0)


def valid_summary(result, target, file_id=None):
    try:
        if not fits_result_budget(result):
            return False
        summary = DesignSummary.model_validate(result)
    except (ValueError, TypeError, RecursionError):
        return False
    missing = 0
    for group in summary.groups:
        if (len(group.placements) > group.count
                or any(not ref_scope_matches(p.ref, target, file_id) for p in group.placements)):
            return False
        missing += group.count - len(group.placements)
    hidden = summary.omitted_placements - missing
    if hidden < summary.omitted_groups or (not summary.omitted_groups and hidden != 0):
        return False
    suppression_ids = set()
    for row in summary.suppressed_occurrences:
        ref = row.ref
        if ref.suppression_id in suppression_ids:
            return False
        suppression_ids.add(ref.suppression_id)
        if file_id is None:
            if not isinstance(ref, SuppressionRef) or ref.document_id != target:
                return False
        elif not isinstance(ref, FileSuppressionRef) or ref.file_id != file_id:
            return False
    return all(ref_scope_matches(b.ref, target, file_id) for b in summary.bodies)

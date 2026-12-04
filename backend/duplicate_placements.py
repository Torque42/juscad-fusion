"""Validate the adapter's bounded duplicate-placement findings."""

from collections import Counter
from typing import Literal

from pydantic import Field

from .tool_results import EntityRef, ToolResultField, fits_result_budget


class Placement(ToolResultField):
    path: str = Field(min_length=1)
    ref: EntityRef | None


class Group(ToolResultField):
    component_name: str | None
    configuration: str | None
    count: int = Field(ge=2)
    placements: list[Placement] = Field(min_length=2)


class Issue(ToolResultField):
    path: str | None
    reason: Literal["inventory_unavailable", "occurrence_unavailable", "part_type_unavailable",
                    "path_unavailable", "part_identity_unavailable", "transform_unavailable",
                    "reference_unavailable"]


class DuplicatePlacements(ToolResultField):
    document_name: str
    checked_occurrences: int = Field(ge=0)
    complete: bool
    groups: list[Group]
    omitted_groups: int = Field(ge=0)
    omitted_placements: int = Field(ge=0)
    issues: list[Issue]
    omitted_issues: int = Field(ge=0)


def valid_duplicate_placements(result, target):
    try:
        if not fits_result_budget(result):
            return False
        report = DuplicatePlacements.model_validate(result)
    except (ValueError, TypeError, RecursionError):
        return False
    if report.complete == bool(report.issues or report.omitted_issues):
        return False
    tokens = set()
    missing_details = 0
    shown = 0
    missing_issues = 0
    unavailable = Counter(issue.path for issue in report.issues if issue.reason == "reference_unavailable")
    for group in report.groups:
        if len(group.placements) > group.count:
            return False
        missing_details += group.count - len(group.placements)
        shown += len(group.placements)
        for placement in group.placements:
            ref = placement.ref
            if ref is None:
                if unavailable[placement.path]:
                    unavailable[placement.path] -= 1
                else:
                    missing_issues += 1
            elif ref.document_id != target or ref.entity_token in tokens:
                return False
            else:
                tokens.add(ref.entity_token)
    hidden = report.omitted_placements - missing_details
    return (
        shown + report.omitted_placements <= report.checked_occurrences
        and missing_issues <= report.omitted_issues
        and hidden >= 2 * report.omitted_groups
        and (report.omitted_groups > 0 or hidden == 0)
    )

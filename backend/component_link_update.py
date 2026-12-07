"""Validate Fusion reference update plans and verified outcomes."""

import re
from typing import Literal

from pydantic import Field

from .tool_results import ToolResultField, fits_result_budget


def valid_update_id(value):
    return value is None or isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


class LinkUpdatePlan(ToolResultField):
    status: Literal["preview", "already_current"]
    document_name: str = Field(min_length=1)
    source_name: str = Field(min_length=1)
    configuration: str | None
    from_version: int = Field(ge=1)
    to_version: int = Field(ge=1)
    affected_placements: list[str] = Field(min_length=1)
    update_id: str | None


class LinkUpdateIssue(ToolResultField):
    feature: str
    severity: Literal["warning", "error"]
    message: str = Field(max_length=500)


class LinkUpdateOutcome(LinkUpdatePlan):
    status: Literal["updated", "inspection_required"]
    recompute_verified: bool
    moved_placements: list[str]
    omitted_moved_placements: int = Field(ge=0)
    issues: list[LinkUpdateIssue]
    omitted_issues: int = Field(ge=0)


def valid_link_update(result, expected):
    try:
        if not fits_result_budget(result):
            return False
        schema = LinkUpdatePlan if expected is None else LinkUpdateOutcome
        row = schema.model_validate(result)
        if (not valid_update_id(row.update_id) or not all(row.affected_placements)
                or len(set(row.affected_placements)) != len(row.affected_placements)):
            return False
        if row.status == "already_current":
            return row.from_version == row.to_version and row.update_id is None
        if not row.from_version < row.to_version or row.update_id is None:
            return False
        if expected is None:
            return True
        return (row.update_id == expected and all(row.moved_placements)
                and len(set(row.moved_placements)) == len(row.moved_placements)
                and (row.status == "inspection_required" or row.recompute_verified
                     and not any(issue.severity == "error" for issue in row.issues)))
    except (ValueError, KeyError, TypeError, RecursionError):
        return False

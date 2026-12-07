"""Validate a timeline page against the requested filter and continuation."""

from collections import Counter
from typing import Literal

from pydantic import Field, model_validator

from .features import TIMELINE_FEATURE_TYPES
from .tool_results import EntityRef, ToolResultField


class TimelineEntry(ToolResultField):
    index: int = Field(ge=0)
    group_index: int | None = Field(ge=0)
    name: str | None
    type: str | None
    health: Literal["healthy", "warning", "error", "suppressed", "rolled_back", "unknown"]
    message: str | None
    truncated: bool = False
    ref: EntityRef | None = None

    @model_validator(mode="after")
    def check_message(self):
        if self.message is not None and self.health not in ("warning", "error"):
            raise ValueError("Only warnings and errors carry Fusion diagnostics")
        if self.ref is not None and self.type not in TIMELINE_FEATURE_TYPES:
            raise ValueError("Timeline references are available for supported features")
        return self


class TimelinePage(ToolResultField):
    document_name: str
    filter: Literal["all", "issues"]
    timeline_status: Literal["available", "no_timeline", "unreadable"]
    total: int | None = Field(ge=0)
    warnings: int = Field(ge=0)
    errors: int = Field(ge=0)
    unknown_health: int = Field(ge=0)
    unreadable_groups: int = Field(ge=0)
    entries: list[TimelineEntry] = Field(max_length=100)
    next_offset: int | None = Field(gt=0)

    def matches(self, view, offset):
        if self.filter != view:
            return False
        if self.timeline_status != "available":
            expected_total = None if self.timeline_status == "unreadable" else 0
            return (self.total == expected_total and not any((self.warnings, self.errors, self.unknown_health,
                    self.unreadable_groups, self.entries, self.next_offset)))
        issues = self.warnings + self.errors
        if self.total is None or issues + self.unknown_health > self.total:
            return False
        matched = issues if view == "issues" else self.total
        end = offset + len(self.entries)
        if len(self.entries) > max(0, matched - offset) or (end < matched and not self.entries):
            return False
        if self.next_offset != (end if end < matched else None):
            return False
        for prior, current in zip(self.entries, self.entries[1:]):
            if prior.index > current.index or (prior.index == current.index and (
                    prior.group_index is None or current.group_index is None or prior.group_index >= current.group_index)):
                return False
        observed = Counter(row.health for row in self.entries)
        if view == "issues" and observed["warning"] + observed["error"] != len(self.entries):
            return False
        other = sum(observed[state] for state in ("healthy", "suppressed", "rolled_back"))
        return (observed["warning"] <= self.warnings and observed["error"] <= self.errors
                and observed["unknown"] <= self.unknown_health
                and other <= self.total - issues - self.unknown_health)

"""Validate the read-only Fusion sketch inventory and its continuation."""

from collections import Counter
from typing import Literal

from pydantic import Field, model_validator

from .bounding_boxes import MAX_OFFSET
from .tool_results import ToolResultField, fits_result_budget


SKETCH_FILTERS = ("all", "underconstrained")
SketchStatus = Literal["fully_constrained", "underconstrained", "empty", "deferred", "inactive", "unverified"]


class SketchCounts(ToolResultField):
    fully_constrained: int = Field(ge=0)
    underconstrained: int = Field(ge=0)
    empty: int = Field(ge=0)
    deferred: int = Field(ge=0)
    inactive: int = Field(ge=0)
    unverified: int = Field(ge=0)


class SketchEntry(ToolResultField):
    name: str | None = Field(max_length=512)
    component_name: str | None = Field(max_length=512)
    constraint_status: SketchStatus
    health: Literal["healthy", "warning", "error", "suppressed", "rolled_back", "unknown", "no_timeline"]
    message: str | None = Field(max_length=512)
    metadata_truncated: bool

    @model_validator(mode="after")
    def check_health(self):
        inactive = self.health in ("suppressed", "rolled_back")
        if inactive != (self.constraint_status == "inactive"):
            raise ValueError("Inactive sketch status must match Fusion health")
        if self.health in ("error", "unknown") and self.constraint_status not in ("deferred", "unverified"):
            raise ValueError("Unavailable sketch health cannot establish constraint status")
        if self.message is not None and self.health not in ("error", "warning"):
            raise ValueError("Only warnings and errors carry Fusion diagnostics")
        return self


class SketchPage(ToolResultField):
    document_name: str
    filter: Literal["all", "underconstrained"]
    total: int = Field(ge=0)
    counts: SketchCounts
    timeline_status: Literal["at_end", "rolled_back", "unavailable", "no_timeline"]
    unreadable_components: int = Field(ge=0)
    unreadable_sketches: int = Field(ge=0)
    entries: list[SketchEntry] = Field(max_length=100)
    next_offset: int | None = Field(gt=0, le=MAX_OFFSET)

    def matches(self, view, offset):
        counts = self.counts.model_dump()
        if self.filter != view or self.total != sum(counts.values()):
            return False
        matched = self.total if view == "all" else counts[view]
        end = offset + len(self.entries)
        if len(self.entries) > max(0, matched - offset) or (end < matched and not self.entries):
            return False
        if self.next_offset != (end if end < matched else None):
            return False
        if any((row.health == "no_timeline") != (self.timeline_status == "no_timeline") for row in self.entries):
            return False
        observed = Counter(row.constraint_status for row in self.entries)
        return all(count <= counts[status] and (view == "all" or status == view)
                   for status, count in observed.items())


def valid_sketch_page(result, args):
    try:
        return fits_result_budget(result) and SketchPage.model_validate(result).matches(args["filter"], args["offset"])
    except (ValueError, TypeError, KeyError):
        return False

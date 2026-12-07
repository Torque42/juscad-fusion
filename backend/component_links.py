"""Validate component link report rows and page boundaries."""

from typing import Literal

from pydantic import Field

from .bounding_boxes import MAX_OFFSET
from .tool_results import ToolResultField, fits_result_budget


FILTERS = ("attention", "all")


class LinkEntry(ToolResultField):
    occurrence_path: str | None
    source_name: str | None
    configuration: str | None
    linked_version: int | None = Field(ge=1)
    latest_version: int | None = Field(ge=1)
    source_status: Literal["current", "newer", "unverified"]
    fusion_out_of_date: bool | None
    metadata_omitted: bool

    def consistent(self, view):
        if self.metadata_omitted and any(value is not None for value in (
                self.occurrence_path, self.source_name, self.configuration)):
            return False
        if view == "attention" and self.source_status == "current" and self.fusion_out_of_date is not True:
            return False
        if self.source_status == "unverified":
            return True
        if self.linked_version is None or self.latest_version is None:
            return False
        return (self.latest_version == self.linked_version if self.source_status == "current"
                else self.latest_version > self.linked_version)


class LinkPage(ToolResultField):
    document_name: str
    filter: Literal["attention", "all"]
    total_links: int = Field(ge=0)
    matching: int = Field(ge=0)
    unreadable_occurrences: int = Field(ge=0)
    fusion_online: bool | None
    entries: list[LinkEntry] = Field(max_length=100)
    next_offset: int | None = Field(gt=0, le=MAX_OFFSET)

    def matches(self, view, offset):
        return (self.filter == view and self.matching <= self.total_links
                and (self.matching == self.total_links or (view == "attention" and self.fusion_online is True))
                and len(self.entries) <= self.matching
                and (self.next_offset is None or (bool(self.entries) and len(self.entries) < self.matching
                                                 and self.next_offset >= offset + len(self.entries)))
                and (offset != 0 or (self.next_offset is None) == (len(self.entries) == self.matching))
                and (self.fusion_online is True or all(
                    entry.latest_version is None and entry.source_status == "unverified" for entry in self.entries))
                and all(entry.consistent(view) for entry in self.entries))


def valid_link_page(result, args):
    try:
        return fits_result_budget(result) and LinkPage.model_validate(result).matches(args["filter"], args["offset"])
    except (ValueError, TypeError, KeyError, RecursionError):
        return False

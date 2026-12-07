"""Wire results for saved design discovery, configurations and linked component edits."""
import math
from typing import Literal

from pydantic import Field

from .bounding_boxes import MAX_OFFSET
from .tool_results import ToolResultField, fits_result_budget


class DesignEntry(ToolResultField):
    kind: Literal["design"]
    name: str
    path: str
    file_id: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    version: int = Field(ge=1)


class FolderEntry(ToolResultField):
    kind: Literal["folder"]
    name: str
    path: str
    folder_id: str = Field(min_length=1)


class CataloguePage(ToolResultField):
    project: str
    project_id: str
    folder_id: str
    entries: list[DesignEntry | FolderEntry] = Field(max_length=100)
    next_offset: int | None
    unreadable_collections: int = Field(ge=0)


class ConfigurationRow(ToolResultField):
    name: str = Field(min_length=1)
    row_id: str = Field(min_length=1)


class ConfigurationPage(ToolResultField):
    file_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    configured: bool
    total: int = Field(ge=0, le=MAX_OFFSET)
    configurations: list[ConfigurationRow] = Field(max_length=100)
    next_offset: int | None = Field(gt=0, le=MAX_OFFSET)

    def matches(self, args):
        offset = args["offset"]
        end = offset + len(self.configurations)
        expected_next = end if end < self.total else None
        ids = {row.row_id for row in self.configurations}
        return (self.file_id == args["file_id"]
                and args.get("expected_version_id") in (None, self.version_id)
                and args.get("expected_version", self.version) == self.version
                and args.get("expected_total", self.total) == self.total
                and self.configured == (self.total > 0)
                and (offset == 0 or offset < self.total)
                and len(self.configurations) <= max(0, self.total - offset)
                and self.next_offset == expected_next
                and (self.next_offset is None or bool(self.configurations))
                and len(ids) == len(self.configurations)
                and all(row.name.strip() and row.row_id.strip() for row in self.configurations))


def valid_configuration_page(result, args):
    try:
        return fits_result_budget(result) and ConfigurationPage.model_validate(result).matches(args)
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


class Replacement(ToolResultField):
    before: str
    after: str
    version_id: str
    siblings_verified: int = Field(ge=0)


class OpenedDesign(ToolResultField):
    status: Literal["opened", "activated", "already_active"]
    file_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    document_name: str = Field(min_length=1)
    version: int | None = Field(ge=1)
    is_modified: bool | None


def valid_insert_offset(offset):
    try:
        return offset is None or (
            isinstance(offset, list) and len(offset) == 3
            and all(type(value) in (int, float) and math.isfinite(value) for value in offset))
    except OverflowError:
        return False


class LinkedInsertion(ToolResultField):
    occurrence_path: str = Field(min_length=1)
    source_name: str = Field(min_length=1)
    source_version_id: str = Field(min_length=1)
    offset_mm: list[int | float] = Field(min_length=3, max_length=3)

    def matches(self, args):
        return (self.source_version_id == args["source_version_id"]
                and self.offset_mm == (args["offset_mm"] or [0, 0, 0]))


class ConfigurationSwitch(ToolResultField):
    status: Literal["switched", "already_configured"]
    occurrence_path: str = Field(min_length=1)
    previous_configuration: str = Field(min_length=1)
    configuration: str = Field(min_length=1)
    file_id: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    row_id: str = Field(min_length=1)
    siblings_verified: int = Field(ge=0)

    def matches(self, reference):
        return (all(getattr(self, key) == reference[key] for key in ("file_id", "version_id", "row_id"))
                and (self.status == "switched"
                     or (self.configuration == self.previous_configuration and self.siblings_verified == 0)))

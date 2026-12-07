"""Validate the read-only Fusion sketch inventory and its continuation."""

from collections import Counter
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import Field, FiniteFloat, model_validator

from .bounding_boxes import MAX_OFFSET
from .tool_results import EntityRef, ToolResultField, fits_result_budget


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


class SketchInventoryEntry(SketchEntry):
    ref: EntityRef | None = None


class SketchPage(ToolResultField):
    document_name: str
    filter: Literal["all", "underconstrained"]
    total: int = Field(ge=0)
    counts: SketchCounts
    timeline_status: Literal["at_end", "rolled_back", "unavailable", "no_timeline"]
    unreadable_components: int = Field(ge=0)
    unreadable_sketches: int = Field(ge=0)
    entries: list[SketchInventoryEntry] = Field(max_length=100)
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


def valid_sketch_page(result, target, args):
    try:
        page = SketchPage.model_validate(result)
        return (fits_result_budget(result) and page.matches(args["filter"], args["offset"])
                and all(row.ref is None or row.ref.document_id == target for row in page.entries))
    except (ValueError, TypeError, KeyError):
        return False


SketchPointMM = Annotated[list[FiniteFloat], Field(min_length=3, max_length=3)]
EntityStatus = Literal["fully_constrained", "underconstrained", "unverified"]
EntityKind = Literal["curve", "point"]
Relationship = TypeVar("Relationship")


class SketchEntityCounts(ToolResultField):
    fully_constrained: int = Field(ge=0)
    underconstrained: int = Field(ge=0)
    unverified: int = Field(ge=0)


class SketchDimensionAttachment(ToolResultField):
    type: str = Field(min_length=1)
    driving: bool | None
    value: FiniteFloat | None
    unit: Literal["mm", "deg"] | None
    parameter_name: str | None = Field(max_length=160)
    expression: str | None = Field(max_length=160)
    metadata_omitted: bool

    @model_validator(mode="after")
    def check_units(self):
        if (self.value is not None and self.unit is None
                or self.unit == "deg" and self.type != "SketchAngularDimension"
                or self.unit == "mm" and self.type == "SketchAngularDimension"):
            raise ValueError("Invalid sketch dimension unit")
        return self


class SketchAttachmentList(ToolResultField, Generic[Relationship]):
    total: int | None = Field(ge=0)
    items: list[Relationship] = Field(max_length=32)

    @model_validator(mode="after")
    def check_count(self):
        if len(self.items) > (self.total or 0):
            raise ValueError("Attachment list exceeds its native count")
        return self


class SketchAttachments(ToolResultField):
    constraints: SketchAttachmentList[Annotated[str, Field(min_length=1)]]
    dimensions: SketchAttachmentList[SketchDimensionAttachment]


class SketchPointAttachments(SketchAttachments):
    shared: bool | None


class SketchCurvePointAttachments(SketchPointAttachments):
    role: Literal["start", "end", "center"]
    point_index: int | None = Field(ge=0, le=MAX_OFFSET)
    implicit_origin: bool | None

    @model_validator(mode="after")
    def check_origin(self):
        if self.implicit_origin is True and self.point_index is not None:
            raise ValueError("The implicit origin does not have a returned point row")
        return self


class SketchCurveAttachments(SketchAttachments):
    points: list[SketchCurvePointAttachments] = Field(max_length=3)

    @model_validator(mode="after")
    def check_point_roles(self):
        if len({point.role for point in self.points}) != len(self.points):
            raise ValueError("Each curve point role can occur only once")
        return self


class SketchEntityEntry(ToolResultField):
    index: int = Field(ge=0, le=MAX_OFFSET)
    type: str | None = Field(min_length=1)
    constraint_status: EntityStatus
    fixed: bool | None
    linked: bool | None
    reference: bool | None


class SketchPointEntry(SketchEntityEntry):
    kind: Literal["point"]
    position_mm: SketchPointMM | None
    relationships: SketchPointAttachments | None = None


class SketchCurveEntry(SketchEntityEntry):
    kind: Literal["curve"]
    construction: bool | None
    start_mm: SketchPointMM | None
    end_mm: SketchPointMM | None
    center_mm: SketchPointMM | None
    radius_mm: FiniteFloat | None = Field(gt=0)
    relationships: SketchCurveAttachments | None = None

    @model_validator(mode="after")
    def check_circular_geometry(self):
        if self.type not in ("SketchCircle", "SketchArc") and self.radius_mm is not None:
            raise ValueError("A scalar radius requires a sketch circle or circular arc")
        return self


class SketchEntityPage(ToolResultField):
    document_id: str
    document_name: str
    filter: Literal["all", "underconstrained"]
    coordinate_frame: Literal["sketch_local"]
    sketch: SketchEntry
    compute_deferred: bool | None
    text_count: int | None = Field(ge=0)
    counts: SketchEntityCounts
    total: int = Field(ge=0, le=MAX_OFFSET)
    unavailable_collections: list[EntityKind] = Field(max_length=2)
    unreadable_entities: int = Field(ge=0)
    entries: list[Annotated[SketchPointEntry | SketchCurveEntry, Field(discriminator="kind")]] = Field(max_length=100)
    next_offset: int | None = Field(gt=0, le=MAX_OFFSET)

    def matches(self, target, view, offset, include_relationships):
        counts = self.counts.model_dump()
        if self.document_id != target or self.filter != view or self.total != sum(counts.values()):
            return False
        status = self.sketch.constraint_status
        if ((status == "deferred" and self.compute_deferred is not True)
                or (self.compute_deferred is True and status not in ("deferred", "inactive"))
                or (status in ("fully_constrained", "underconstrained", "empty") and self.compute_deferred is not False)):
            return False
        if status not in ("fully_constrained", "underconstrained") and self.total != counts["unverified"]:
            return False
        matched = self.total if view == "all" else counts[view]
        end = offset + len(self.entries)
        if len(self.entries) > max(0, matched - offset) or (end < matched and not self.entries):
            return False
        if self.next_offset != (end if end < matched else None):
            return False
        if include_relationships and any(row.relationships is None for row in self.entries):
            return False
        if not include_relationships and any("relationships" in row.model_fields_set for row in self.entries):
            return False
        order = [(row.kind, row.index) for row in self.entries]
        unavailable = set(self.unavailable_collections)
        if (len(unavailable) != len(self.unavailable_collections) or order != sorted(set(order))
                or any(row.kind in unavailable for row in self.entries)):
            return False
        observed = Counter(row.constraint_status for row in self.entries)
        return all(count <= counts[status] and (view == "all" or status == view)
                   for status, count in observed.items())


def valid_sketch_entity_page(result, target, args):
    try:
        return (fits_result_budget(result)
                and SketchEntityPage.model_validate(result).matches(target, args["filter"], args["offset"],
                                                                 args.get("include_relationships", False)))
    except (ValueError, TypeError, KeyError):
        return False

"""Validate a page of native Fusion bounding boxes."""

import hashlib
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, model_validator

from .tool_results import EntityRef, ToolResultField, fits_result_budget


MAX_OFFSET = 2**53 - 1
Point = Annotated[list[FiniteFloat], Field(min_length=3, max_length=3)]


class Bounds(ToolResultField):
    min: Point
    max: Point

    @model_validator(mode="after")
    def ordered(self):
        if any(low > high for low, high in zip(self.min, self.max)):
            raise ValueError("Inverted bounding box")
        return self


class BoundingBoxItem(ToolResultField):
    kind: Literal["body", "occurrence"] | None
    label: str | None
    assembly_path: str | None
    ref: EntityRef | None
    bounds: Bounds | None
    error: Literal["entity_stale", "entity_ambiguous", "expected_body_or_occurrence", "measurement_placement_required",
                   "no_brep_bodies", "bounding_box_unavailable"] | None
    metadata_omitted: bool = False
    requested_token_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def check_bounds_and_error(self):
        if self.error is None:
            if self.bounds is None or self.kind is None:
                raise ValueError("Missing measurement")
        elif self.bounds is not None:
            raise ValueError("A failed read cannot carry bounds")
        if self.metadata_omitted and any(value is not None for value in (self.label, self.assembly_path, self.ref)):
            raise ValueError("An abbreviated row cannot carry entity metadata")
        return self


class BoundingBoxPage(ToolResultField):
    document_id: str
    document_name: str
    coordinate_frame: Literal["design_root"]
    unit: Literal["mm"]
    scope: Literal["visible_bodies", "targets"]
    items: list[BoundingBoxItem] = Field(max_length=100)
    next_offset: int | None = Field(gt=0, le=MAX_OFFSET)

    def matches(self, target, refs, offset):
        active_scope = "visible_bodies" if refs is None else "targets"
        if self.document_id != target or self.scope != active_scope:
            return False
        if any(row.ref is not None and row.ref.document_id != target for row in self.items):
            return False
        end = offset + len(self.items)
        if self.next_offset is not None and (not self.items or self.next_offset != end):
            return False
        if refs is not None:
            return (len(self.items) <= max(0, len(refs) - offset)
                    and (self.next_offset is not None) == (end < len(refs))
                    and all(row.requested_token_hash == hashlib.sha256(ref["entity_token"].encode()).hexdigest()
                            for row, ref in zip(self.items, refs[offset:end])))
        return all(row.kind != "occurrence" and row.requested_token_hash is None for row in self.items)


def valid_bounding_boxes(result, target, args):
    try:
        return (fits_result_budget(result)
                and BoundingBoxPage.model_validate(result).matches(target, args["refs"], args["offset"]))
    except (ValueError, KeyError, TypeError, RecursionError):
        return False

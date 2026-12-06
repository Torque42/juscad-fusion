"""Validate native Fusion face pages before passing their references to the model."""

from typing import Annotated, Literal

from pydantic import Field, FiniteFloat

from .bounding_boxes import MAX_OFFSET
from .tool_results import EntityRef, ToolResultField, fits_result_budget


class FaceItem(ToolResultField):
    ref: EntityRef | None
    surface_type: str | None = Field(min_length=1)
    area_mm2: FiniteFloat | None = Field(ge=0)
    centroid_mm: Annotated[list[FiniteFloat], Field(min_length=3, max_length=3)] | None


class FacePage(ToolResultField):
    document_id: str
    coordinate_frame: Literal["design_root"]
    total: int = Field(ge=0, le=MAX_OFFSET)
    items: list[FaceItem] = Field(max_length=100)
    next_offset: int | None = Field(gt=0, le=MAX_OFFSET)

    def matches(self, target, offset):
        end = offset + len(self.items)
        expected_next = end if end < self.total else None
        return (self.document_id == target
                and len(self.items) <= max(0, self.total - offset)
                and self.next_offset == expected_next
                and (self.next_offset is None or bool(self.items))
                and all(row.ref is None or row.ref.document_id == target for row in self.items))


def valid_face_page(result, target, args):
    try:
        return fits_result_budget(result) and FacePage.model_validate(result).matches(target, args["offset"])
    except (ValueError, KeyError, TypeError, RecursionError):
        return False

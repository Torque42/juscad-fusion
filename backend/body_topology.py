"""Validate Fusion topology pages before passing their references to the model."""

import math
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, model_validator

from .bounding_boxes import MAX_OFFSET
from .tool_results import EntityRef, ToolResultField, fits_result_budget


Point = Annotated[list[FiniteFloat], Field(min_length=3, max_length=3)]


class TopologyItem(ToolResultField):
    ref: EntityRef | None


class FaceItem(TopologyItem):
    surface_type: str | None = Field(min_length=1)
    area_mm2: FiniteFloat | None = Field(ge=0)
    centroid_mm: Point | None


class EdgeItem(TopologyItem):
    curve_type: str | None = Field(min_length=1)
    length_mm: FiniteFloat | None = Field(ge=0)
    start_mm: Point | None
    end_mm: Point | None
    center_mm: Point | None
    radius_mm: FiniteFloat | None = Field(ge=0)

    @model_validator(mode="after")
    def circular_geometry(self):
        if self.curve_type not in ("Circle3D", "Arc3D") and (self.center_mm is not None or self.radius_mm is not None):
            raise ValueError("Circular measurements require a circle or arc")
        return self


class VertexItem(TopologyItem):
    position_mm: Point | None


class HoleItem(TopologyItem):
    type: Literal["through", "blind"]
    opening_centers_mm: list[Point] = Field(min_length=1, max_length=2)
    axis: Point
    diameter_mm: FiniteFloat = Field(gt=0)
    depth_mm: FiniteFloat = Field(gt=0)

    @model_validator(mode="after")
    def opening_geometry(self):
        count = 2 if self.type == "through" else 1
        if len(self.opening_centers_mm) != count or not math.isclose(math.hypot(*self.axis), 1, abs_tol=1e-6):
            raise ValueError("Invalid number of openings or non-unit hole axis")
        if self.type == "through":
            start, end = self.opening_centers_mm
            expected = [start_coordinate + direction * self.depth_mm
                        for start_coordinate, direction in zip(start, self.axis)]
            if math.dist(expected, end) > max(1e-5, self.depth_mm * 1e-6):
                raise ValueError("Through-hole openings must agree with its axis and depth")
        return self


class TopologyPage(ToolResultField):
    document_id: str
    coordinate_frame: Literal["design_root"]
    total: int = Field(ge=0, le=MAX_OFFSET)
    items: list[TopologyItem] = Field(max_length=100)
    next_offset: int | None = Field(gt=0, le=MAX_OFFSET)

    def matches(self, target, offset):
        end = offset + len(self.items)
        expected_next = end if end < self.total else None
        return (self.document_id == target
                and len(self.items) <= max(0, self.total - offset)
                and self.next_offset == expected_next
                and (self.next_offset is None or bool(self.items))
                and all(row.ref is None or row.ref.document_id == target for row in self.items))


class FacePage(TopologyPage):
    items: list[FaceItem] = Field(max_length=100)


class EdgePage(TopologyPage):
    items: list[EdgeItem] = Field(max_length=100)


class VertexPage(TopologyPage):
    items: list[VertexItem] = Field(max_length=100)


class HolePage(TopologyPage):
    items: list[HoleItem] = Field(max_length=100)
    unclassified_walls: int = Field(ge=0, le=MAX_OFFSET)
    unreadable_faces: int = Field(ge=0, le=MAX_OFFSET)


BODY_TOPOLOGY_PAGES = {"list_body_faces": FacePage, "list_body_edges": EdgePage,
                       "list_body_vertices": VertexPage, "list_body_holes": HolePage}


def valid_topology_page(tool, result, target, args):
    try:
        return (fits_result_budget(result)
                and BODY_TOPOLOGY_PAGES[tool].model_validate(result).matches(target, args["offset"]))
    except (ValueError, KeyError, TypeError, RecursionError):
        return False

"""Wire contract for a Fusion minimum-distance measurement."""

from typing import Annotated, Literal

from pydantic import Field, FiniteFloat

from .tool_results import ToolResultField


Point = Annotated[list[FiniteFloat], Field(min_length=3, max_length=3)]


class DistanceResult(ToolResultField):
    document_name: str
    distance: FiniteFloat = Field(ge=0)
    unit: str = Field(min_length=1)
    coordinate_frame: Literal["design_root"]
    point_one: Point | None
    point_two: Point | None

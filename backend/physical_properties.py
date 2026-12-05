"""Wire contract for an assembly or occurrence physical-properties read."""

from typing import Annotated, Literal

from pydantic import Field, FiniteFloat

from .tool_results import ToolResultField


class PhysicalPropertyUnits(ToolResultField):
    mass: Literal["kg"]
    volume: Literal["mm3"]
    center_of_mass: Literal["mm"]


class PhysicalPropertiesResult(ToolResultField):
    document_name: str
    occurrence_path: Annotated[str, Field(min_length=1)] | None
    mass: FiniteFloat = Field(ge=0)
    volume: FiniteFloat = Field(ge=0)
    center_of_mass: Annotated[list[FiniteFloat], Field(min_length=3, max_length=3)] | None
    coordinate_frame: Literal["design_root"]
    units: PhysicalPropertyUnits

"""Wire contract for a native Fusion angle measurement."""

from typing import Literal

from pydantic import Field, FiniteFloat

from .tool_results import ToolResultField


class AngleResult(ToolResultField):
    document_name: str
    angle: FiniteFloat = Field(ge=0)
    unit: Literal["deg"]
    coordinate_frame: Literal["design_root"]

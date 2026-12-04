"""Wire result for a page of numeric Fusion parameters."""

from pydantic import Field, FiniteFloat

from .tool_results import ToolResultField


class Parameter(ToolResultField):
    name: str = Field(min_length=1)
    depends_on: list[str] | None = None  # Older adapters omit this field.
    expression: str
    value: FiniteFloat | None
    unit: str | None
    owning_feature: str | None


class ParameterPage(ToolResultField):
    document_name: str
    parameters: list[Parameter] = Field(max_length=100)
    next_offset: int | None = Field(gt=0)

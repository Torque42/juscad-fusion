"""Wire format for Fusion body-pair interference at current placements."""
from typing import Literal
from pydantic import Field, FiniteFloat, model_validator

from .tool_results import ToolResultField, fits_result_budget


class BodyPlacement(ToolResultField):
    body: str
    path: str | None


class Pair(ToolResultField):
    first: BodyPlacement
    second: BodyPlacement
    volume_mm3: FiniteFloat | None = Field(gt=0)


class InterferenceResult(ToolResultField):
    document_name: str
    scope: Literal["all_visible", "target_vs_visible", "between_targets"]
    body_count: int = Field(ge=0)
    complete: bool
    issues: list[str]
    omitted_issues: int = Field(ge=0)
    pairs: list[Pair]
    omitted_pairs: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_coverage(self):
        if self.complete == bool(self.issues or self.omitted_issues):
            raise ValueError("Inconsistent analysis coverage")
        if not fits_result_budget(self.model_dump()):
            raise ValueError("Oversized interference result")
        return self

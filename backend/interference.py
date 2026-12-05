"""Wire format for Fusion body-pair interference at current placements."""
from typing import Literal
from pydantic import Field, FiniteFloat, model_validator

from .tool_results import EntityRef, ToolResultField, fits_result_budget


class BodyPlacement(ToolResultField):
    body: str
    path: str | None


class Pair(ToolResultField):
    first: BodyPlacement
    second: BodyPlacement
    volume_mm3: FiniteFloat | None = Field(gt=0)


class ReferencedBody(BodyPlacement):
    ref: EntityRef | None


class ReferencedPair(Pair):
    first: ReferencedBody
    second: ReferencedBody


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


class TargetInterferenceResult(InterferenceResult):
    scope: Literal["target_vs_visible", "between_targets"]
    pairs: list[ReferencedPair]

    def matches(self, target, args):
        return ((args is None or (self.scope == "target_vs_visible") == (len(args["targets"]) == 1))
                and all(body.ref is None or body.ref.document_id == target
                        for pair in self.pairs for body in (pair.first, pair.second)))

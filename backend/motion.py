"""Validate evidence and restoration from an adapter-side joint sweep."""

import math
from typing import Literal

from pydantic import Field, FiniteFloat, model_validator

from .interference import Pair
from .tool_results import ToolResultField


class Position(ToolResultField):
    position: FiniteFloat
    complete: bool
    omitted_pairs: int = Field(ge=0)
    pairs: list[Pair]
    omitted_issues: int = Field(ge=0)
    issues: list[str]

    @model_validator(mode="after")
    def coverage(self):
        if self.complete == bool(self.issues or self.omitted_issues):
            raise ValueError("Inconsistent sample coverage")
        return self


class MotionResult(ToolResultField):
    unit: Literal["deg", "mm"]
    baseline: Position
    samples: list[Position] = Field(max_length=101)
    requested_count: int = Field(ge=1, le=101)
    restored: bool
    error: str | None
    failed_position: FiniteFloat | None

    def matches_request(self, args):
        start, end, step = args["start"], args["end"], args["step"]
        ratio = abs(end - start) / step
        if self.unit != args["unit"] or not math.isfinite(ratio):
            return False
        count = 1 if start == end else 1 + max(1, math.ceil(ratio - 1e-12))
        if self.requested_count != count:
            return False
        delta = math.copysign(step, end - start)
        actual = [s.position for s in self.samples]
        if self.failed_position is not None:
            actual.append(self.failed_position)
        return all(math.isclose(value, end if i == count - 1 else start + i * delta,
                                rel_tol=0, abs_tol=1e-6) for i, value in enumerate(actual))

    @model_validator(mode="after")
    def check_sampling(self):
        if (len(self.samples) > self.requested_count
                or (self.error is None) != (len(self.samples) == self.requested_count)
                or (self.error is None) != (self.failed_position is None)):
            raise ValueError("Invalid motion sweep evidence")
        return self

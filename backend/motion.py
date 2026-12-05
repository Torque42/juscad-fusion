"""Validate evidence and restoration from an adapter-side joint sweep."""

import math
from typing import Literal

from pydantic import Field, FiniteFloat, model_validator

from .interference import Pair
from .tool_results import ToolResultField


MAX_SAMPLES = 101
POSITION_TOLERANCE = 1e-6
RANGE_FIELDS = ("start", "end", "step")


def finite_position(value):
    return type(value) in (int, float) and abs(value) <= 1.7976931348623157e308


def requested_positions(args):
    start, end, step = (args.get(key) for key in RANGE_FIELDS)
    explicit = args.get("positions")
    if explicit is not None:
        if any(value is not None for value in (start, end, step)):
            raise ValueError("Use a range and positive step or an ordered list of positions")
        if not (isinstance(explicit, list) and 1 <= len(explicit) <= MAX_SAMPLES
                and all(map(finite_position, explicit))):
            raise ValueError(f"Provide between 1 and {MAX_SAMPLES} finite sample positions")
        return explicit
    if not all(map(finite_position, (start, end, step))) or step <= 0:
        raise ValueError("Use finite endpoints and a positive step")
    if start == end:
        return [start]
    start, end, step = map(float, (start, end, step))
    if start == end:
        raise ValueError("Step is too small to resolve distinct positions")
    span = end - start
    ratio = abs(span) / step
    if not math.isfinite(ratio) or ratio > MAX_SAMPLES - 1 + 1e-12:
        raise ValueError(f"A sweep can sample at most {MAX_SAMPLES} positions; use a larger step")
    count = max(1, math.ceil(ratio - 1e-12))
    delta = math.copysign(step, span)
    samples = [start + i * delta for i in range(count)] + [end]
    if len(set(samples)) != len(samples):
        raise ValueError("Step is too small to resolve distinct positions")
    return samples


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


class MotionSample(Position):
    moved_placements: list[str]
    omitted_moved_placements: int = Field(ge=0)
    no_movement: bool

    @model_validator(mode="after")
    def movement(self):
        moved = self.moved_placements
        if (any(not path for path in moved) or len(set(moved)) != len(moved)
                or (self.no_movement and (moved or self.omitted_moved_placements))):
            raise ValueError("Inconsistent placement movement")
        return self


class MotionResult(ToolResultField):
    unit: Literal["deg", "mm"]
    baseline: Position
    samples: list[MotionSample | Position] = Field(max_length=MAX_SAMPLES)
    requested_count: int = Field(ge=1, le=MAX_SAMPLES)
    restored: bool
    error: str | None
    failed_position: FiniteFloat | None

    def matches_request(self, args):
        requested = requested_positions(args)
        if self.unit != args.get("unit") or self.requested_count != len(requested):
            return False
        actual = [s.position for s in self.samples]
        if self.failed_position is not None:
            actual.append(self.failed_position)
        if not all(math.isclose(value, target, rel_tol=0, abs_tol=POSITION_TOLERANCE)
                   for value, target in zip(actual, requested)):
            return False
        previous_requested = None
        baseline = self.baseline.position
        for sample, target in zip(self.samples, requested):
            if isinstance(sample, MotionSample):
                changed = (not math.isclose(target, baseline, rel_tol=0, abs_tol=math.ulp(baseline))
                           if previous_requested is None else target != previous_requested)
                if sample.no_movement != (changed and not (sample.moved_placements or sample.omitted_moved_placements)):
                    return False
            elif args.get("positions") is not None:
                return False
            previous_requested = target
        return True

    @model_validator(mode="after")
    def check_sampling(self):
        if (len(self.samples) > self.requested_count
                or (self.error is None) != (len(self.samples) == self.requested_count)
                or (self.error is None) != (self.failed_position is None)
                or len({type(sample) for sample in self.samples}) > 1):
            raise ValueError("Invalid motion sweep evidence")
        return self

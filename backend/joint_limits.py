"""Validate Fusion's joint-limit readback against the edit request."""
import math
from typing import Literal

from pydantic import FiniteFloat

from .tool_results import ToolResultField


def same_value(left, right):
    if left is None or right is None:
        return left is right
    return math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-9)


class Bounds(ToolResultField):
    minimum: FiniteFloat | None
    maximum: FiniteFloat | None


class LimitEdit(ToolResultField):
    status: Literal["applied", "restored", "inspection_required"]
    unit: Literal["mm", "deg"]
    position: FiniteFloat
    before: Bounds
    after: Bounds | None
    reason: str | None

    def matches(self, args):
        if self.unit != args["unit"]:
            return False
        for key in ("minimum", "maximum"):
            if not same_value(getattr(self.before, key), args["expected"][key]):
                return False
        if self.status == "inspection_required":
            return self.after is None and bool(self.reason)
        if self.after is None:
            return False
        if self.status == "restored":
            return all(same_value(getattr(self.before, key), getattr(self.after, key))
                       for key in ("minimum", "maximum")) and bool(self.reason)
        for key in ("minimum", "maximum"):
            requested = args[key]
            if requested == "keep":
                requested = getattr(self.before, key)
            elif requested == "remove":
                requested = None
            if not same_value(getattr(self.after, key), requested):
                return False
        low, high = self.after.minimum, self.after.maximum
        return (self.reason is None and (low is None or high is None or low <= high)
                and (low is None or low <= self.position or same_value(low, self.position))
                and (high is None or high >= self.position or same_value(high, self.position)))

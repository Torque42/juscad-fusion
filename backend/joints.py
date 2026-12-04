"""Wire representation of a page of placed Fusion joints."""

from typing import Literal
from pydantic import Field, FiniteFloat, model_validator

from .tool_results import EntityRef, ToolResultField, fits_result_budget


class JointMotion(ToolResultField):
    unit: Literal["deg", "mm"]
    value: FiniteFloat | None
    minimum: FiniteFloat | None = None
    maximum: FiniteFloat | None = None


class Joint(ToolResultField):
    ref: EntityRef | None = None
    name: str | None
    source: Literal["standard", "as_built"]
    type: Literal["rigid", "revolute", "slider", "cylindrical", "pin_slot", "planar", "ball", "unknown"]
    assembly_path: str | None
    occurrence_one: str | None
    occurrence_two: str | None
    locked: bool | None
    suppressed: bool | None
    motion: JointMotion | None = None

    @model_validator(mode="after")
    def check_motion(self):
        unit = {"slider": "mm", "revolute": "deg"}.get(self.type)
        if (self.motion.unit if self.motion else None) != unit:
            raise ValueError("Unexpected joint motion or units")
        return self


class JointPage(ToolResultField):
    document_name: str
    total: int = Field(ge=0)
    joints: list[Joint] = Field(max_length=100)
    next_offset: int | None = Field(gt=0)

    @model_validator(mode="after")
    def check_page(self):
        if len(self.joints) > self.total or (self.next_offset is not None and
                (not self.joints or not len(self.joints) <= self.next_offset < self.total)):
            raise ValueError("Inconsistent joint page")
        if not fits_result_budget(self.model_dump(exclude_unset=True)):
            raise ValueError("Oversized joint inventory")
        return self

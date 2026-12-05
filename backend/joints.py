"""Wire representation of a page of placed Fusion joints."""

import math
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, model_validator

from .tool_results import EntityRef, ToolResultField, fits_result_budget


Vector = Annotated[list[FiniteFloat], Field(min_length=3, max_length=3)]
GEOMETRY_FIELDS = {"origins_mm", "motion_axes", "nominal_dof"}
ROTATION = ("rotation", "rotation")
SLIDE = ("slide", "translation")
MOTION_AXES = {
    "rigid": (),
    "revolute": (ROTATION,),
    "slider": (SLIDE,),
    "cylindrical": (ROTATION, SLIDE),
    "pin_slot": (ROTATION, SLIDE),
    "planar": (ROTATION, ("primary_slide", "translation"), ("secondary_slide", "translation")),
    "ball": (("pitch", "rotation"), ("roll", "rotation"), ("yaw", "rotation")),
}


class StandardOrigins(ToolResultField):
    occurrence_one: Vector | None
    occurrence_two: Vector | None


class AsBuiltOrigin(ToolResultField):
    as_built: Vector | None


class MotionAxis(ToolResultField):
    name: str
    kind: Literal["rotation", "translation"]
    direction: Vector | None

    @model_validator(mode="after")
    def check_direction(self):
        if self.direction is not None and not math.isclose(math.hypot(*self.direction), 1, rel_tol=0, abs_tol=1e-8):
            raise ValueError("Motion axis direction must be a unit vector")
        return self


class JointMotion(ToolResultField):
    unit: Literal["deg", "mm"]
    value: FiniteFloat | None
    value_unavailable_reason: str | None = Field(default=None, min_length=1, max_length=256)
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
    origins_mm: StandardOrigins | AsBuiltOrigin | None = None
    motion_axes: list[MotionAxis] | None = Field(default=None, max_length=3)
    nominal_dof: int | None = Field(default=None, ge=0, le=3)

    @model_validator(mode="after")
    def check_motion(self):
        unit = {"slider": "mm", "revolute": "deg"}.get(self.type)
        if (self.motion.unit if self.motion else None) != unit:
            raise ValueError("Unexpected joint motion or units")
        if self.motion and self.motion.value_unavailable_reason is not None:
            if self.source != "as_built" or self.motion.value is not None:
                raise ValueError("A placement reason requires an unavailable as-built joint position")
        return self

    @model_validator(mode="after")
    def check_geometry(self):
        fields = self.model_fields_set & GEOMETRY_FIELDS
        if not fields:  # Adapters that predate placed joint geometry omit the bundle.
            return self
        origins_type = StandardOrigins if self.source == "standard" else AsBuiltOrigin
        if fields != GEOMETRY_FIELDS or not isinstance(self.origins_mm, origins_type) or self.motion_axes is None:
            raise ValueError("Incomplete or mismatched joint geometry")
        axes = MOTION_AXES.get(self.type)
        if (self.nominal_dof != (len(axes) if axes is not None else None)
                or tuple((axis.name, axis.kind) for axis in self.motion_axes) != (axes or ())):
            raise ValueError("Unexpected joint axes or nominal degrees of freedom")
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

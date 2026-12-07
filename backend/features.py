"""Validate bounded extrusion definitions and their document-scoped references."""

from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, model_validator

from .tool_results import EntityRef, ToolResultField, fits_result_budget


class FeatureEntity(ToolResultField):
    type: str = Field(min_length=1)
    name: str | None = Field(max_length=256)
    ref: EntityRef | None


class ExtrusionInput(FeatureEntity):
    type: Literal["Profile", "BRepFace"]
    index: int = Field(ge=0)
    sketch: FeatureEntity | None

    @model_validator(mode="after")
    def check_sketch(self):
        if self.sketch is not None and (self.type != "Profile" or self.sketch.type != "Sketch"):
            raise ValueError("Only sketch profiles reference a parent sketch")
        return self


class ExtrusionInputs(ToolResultField):
    total: int | None = Field(ge=0)
    items: list[ExtrusionInput] = Field(max_length=100)

    @model_validator(mode="after")
    def check_indices(self):
        indices = [row.index for row in self.items]
        if indices != sorted(set(indices)) or any(index >= (self.total or 0) for index in indices):
            raise ValueError("Invalid input profile positions")
        return self


class FeatureParameter(ToolResultField):
    name: str | None = Field(max_length=160)
    expression: str | None = Field(max_length=160)
    value: FiniteFloat | None


class LengthParameter(FeatureParameter):
    unit: Literal["mm"]


class AngleParameter(FeatureParameter):
    unit: Literal["deg"]


class ProfilePlaneStart(ToolResultField):
    kind: Literal["profile_plane"]


class OffsetStart(ToolResultField):
    kind: Literal["offset"]
    offset: LengthParameter | None


class ObjectStart(ToolResultField):
    kind: Literal["from_object"]
    offset: LengthParameter | None
    target: FeatureEntity | None

    @model_validator(mode="after")
    def check_target(self):
        if self.target is not None and self.target.type not in ("ConstructionPlane", "BRepFace"):
            raise ValueError("An object start requires a construction plane or face")
        return self


class UnsupportedDefinition(ToolResultField):
    kind: Literal["unsupported"]
    type: str = Field(min_length=1)


class DistanceExtent(ToolResultField):
    kind: Literal["distance"]
    distance: LengthParameter | None


class SymmetricExtent(ToolResultField):
    kind: Literal["symmetric"]
    distance: LengthParameter | None
    full_length: bool | None


class ThroughAllExtent(ToolResultField):
    kind: Literal["through_all"]
    positive_direction: bool | None


class ObjectExtent(ToolResultField):
    kind: Literal["to_object"]
    offset: LengthParameter | None
    target: FeatureEntity | None
    is_chained: bool | None
    body_solution: Literal["near", "far"] | None

    @model_validator(mode="after")
    def check_target(self):
        target_type = self.target.type if self.target is not None else None
        if target_type not in (None, "ConstructionPlane", "Profile", "BRepFace", "BRepBody", "BRepVertex"):
            raise ValueError("Unsupported to-object target")
        if self.body_solution is not None and target_type != "BRepBody":
            raise ValueError("Near or far termination applies only to body targets")
        return self


Start = Annotated[ProfilePlaneStart | OffsetStart | ObjectStart | UnsupportedDefinition, Field(discriminator="kind")]
Extent = Annotated[DistanceExtent | SymmetricExtent | ThroughAllExtent | ObjectExtent | UnsupportedDefinition,
                   Field(discriminator="kind")]


class Extrusion(ToolResultField):
    document_id: str = Field(min_length=1)
    document_name: str | None = Field(max_length=256)
    type: Literal["ExtrudeFeature"]
    name: str | None = Field(max_length=256)
    component_name: str | None = Field(max_length=256)
    operation: Literal["new_body", "new_component", "join", "cut", "intersect"] | None
    is_solid: bool | None
    parametric: bool | None
    health: Literal["healthy", "warning", "error", "suppressed", "rolled_back", "unknown"]
    message: str | None = Field(max_length=256)
    profiles: ExtrusionInputs
    start: Start | None
    extent_mode: Literal["one_sided", "two_sided", "symmetric"] | None
    extent_one: Extent | None
    extent_two: Extent | None
    taper_one: AngleParameter | None
    taper_two: AngleParameter | None

    @model_validator(mode="after")
    def check_definition(self):
        if self.message is not None and self.health not in ("warning", "error"):
            raise ValueError("Only warning and error states carry a diagnostic")
        if self.parametric is not True and (self.profiles.total is not None or any(part is not None for part in (
                self.start, self.extent_mode, self.extent_one, self.extent_two, self.taper_one, self.taper_two))):
            raise ValueError("The recorded parametric definition is unavailable")
        if self.extent_mode != "two_sided" and (self.extent_two is not None or self.taper_two is not None):
            raise ValueError("Side two requires a two-sided extrusion")
        if isinstance(self.extent_two, SymmetricExtent) or (
                self.extent_mode is not None and isinstance(self.extent_one, SymmetricExtent)
                and self.extent_mode != "symmetric"):
            raise ValueError("A symmetric extent cannot be a one-sided or two-sided setting")
        if self.extent_mode == "symmetric" and self.extent_one is not None and not isinstance(
                self.extent_one, (SymmetricExtent, UnsupportedDefinition)):
            raise ValueError("A symmetric extrusion requires a symmetric definition")
        for extent in (self.extent_one, self.extent_two):
            if isinstance(extent, ThroughAllExtent) and self.extent_mode != "one_sided" and extent.positive_direction is not None:
                raise ValueError("A direction flag is meaningful only for a one-sided through-all extent")
        return self


def feature_entities(result):
    for item in result["profiles"]["items"]:
        yield item
        if item.get("sketch") is not None:
            yield item["sketch"]
    for definition in (result["start"], result["extent_one"], result["extent_two"]):
        if definition and definition.get("target") is not None:
            yield definition["target"]


def valid_feature(result, target):
    try:
        if not fits_result_budget(result) or Extrusion.model_validate(result).document_id != target:
            return False
        return all(entity["ref"] is None or entity["ref"]["document_id"] == target for entity in feature_entities(result))
    except (ValueError, TypeError, KeyError, RecursionError):
        return False

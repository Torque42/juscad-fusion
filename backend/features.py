"""Validate bounded feature definitions and their document-scoped references."""

from typing import Annotated, Generic, Literal, TypeVar

from pydantic import Field, FiniteFloat, model_validator

from .tool_results import EntityRef, ToolResultField, fits_result_budget


IndexedItem = TypeVar("IndexedItem")
MAX_PATTERN_SUPPRESSION_POSITIONS = 1000
PATTERN_SOURCE_TYPES = {"faces": ("BRepFace",), "bodies": ("BRepBody",), "occurrences": ("Occurrence",),
                        "construction_geometry": ("ConstructionPoint", "ConstructionAxis", "ConstructionPlane")}
SKETCH_CURVE_TYPES = ("SketchArc", "SketchCircle", "SketchConicCurve", "SketchControlPointSpline", "SketchEllipse",
                      "SketchEllipticalArc", "SketchFittedSpline", "SketchFixedSpline", "SketchLine")
CIRCULAR_AXIS_TYPES = ("BRepEdge", "BRepFace", "ConstructionAxis", *SKETCH_CURVE_TYPES)
REVOLVE_AXIS_TYPES = ("BRepEdge", "BRepFace", "ConstructionAxis", "SketchLine")
LEGACY_TO_OBJECT_TYPES = ("ConstructionPlane", "ConstructionPoint", "BRepFace", "BRepBody", "BRepVertex")
FeatureOperation = Literal["new_body", "new_component", "join", "cut", "intersect"]


class FeatureEntity(ToolResultField):
    type: str = Field(min_length=1)
    name: str | None = Field(max_length=256)
    ref: EntityRef | None


class ProfileInput(FeatureEntity):
    type: Literal["Profile", "BRepFace"]
    index: int = Field(ge=0)
    sketch: FeatureEntity | None

    @model_validator(mode="after")
    def check_sketch(self):
        if self.sketch is not None and (self.type != "Profile" or self.sketch.type != "Sketch"):
            raise ValueError("Only sketch profiles reference a parent sketch")
        return self


class IndexedCollection(ToolResultField, Generic[IndexedItem]):
    total: int | None = Field(ge=0)
    items: list[IndexedItem] = Field(max_length=100)

    @model_validator(mode="after")
    def check_indices(self):
        indices = [row.index for row in self.items]
        if indices != sorted(set(indices)) or any(index >= (self.total or 0) for index in indices):
            raise ValueError("Invalid native collection positions")
        return self


class FeatureParameter(ToolResultField):
    name: str | None = Field(max_length=160)
    expression: str | None = Field(max_length=160)
    value: FiniteFloat | None


class LengthParameter(FeatureParameter):
    unit: Literal["mm"]


class AngleParameter(FeatureParameter):
    unit: Literal["deg"]


class ScaleFactor(FeatureParameter):
    unit: Literal["ratio"]


class CountParameter(FeatureParameter):
    unit: Literal["count"]
    value: int | None = Field(ge=1)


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


class FeatureInspection(ToolResultField):
    document_id: str = Field(min_length=1)
    document_name: str | None = Field(max_length=256)
    name: str | None = Field(max_length=256)
    component_name: str | None = Field(max_length=256)
    parametric: bool | None
    health: Literal["healthy", "warning", "error", "suppressed", "rolled_back", "unknown"]
    message: str | None = Field(max_length=256)

    @model_validator(mode="after")
    def check_health(self):
        if self.message is not None and self.health not in ("warning", "error"):
            raise ValueError("Only warning and error states carry a diagnostic")
        return self


class Extrusion(FeatureInspection):
    type: Literal["ExtrudeFeature"]
    operation: FeatureOperation | None
    is_solid: bool | None
    profiles: IndexedCollection[ProfileInput]
    start: Start | None
    extent_mode: Literal["one_sided", "two_sided", "symmetric"] | None
    extent_one: Extent | None
    extent_two: Extent | None
    taper_one: AngleParameter | None
    taper_two: AngleParameter | None

    @model_validator(mode="after")
    def check_definition(self):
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


class NonNegativeLength(LengthParameter):
    value: FiniteFloat | None = Field(ge=0)


class FractionParameter(FeatureParameter):
    unit: Literal["fraction"]
    value: FiniteFloat | None = Field(ge=0, le=1)


class FilletStation(ToolResultField):
    index: int = Field(ge=0)
    position: FractionParameter | None
    radius: NonNegativeLength | None


class IndexedFeatureEntity(FeatureEntity):
    index: int = Field(ge=0)


class IndexedFeatureFace(IndexedFeatureEntity):
    type: Literal["BRepFace"]


class EdgeSetInput(IndexedFeatureEntity):
    role: Literal["edge", "face", "feature"]

    @model_validator(mode="after")
    def check_role(self):
        if self.role != {"BRepEdge": "edge", "BRepFace": "face"}.get(self.type, "feature"):
            raise ValueError("Edge set input role and entity type disagree")
        return self


class FilletSet(ToolResultField):
    index: int = Field(ge=0)
    is_tangent_chain: bool | None
    continuity: Literal["g0", "g1", "g2"] | None


class FilletSetWithInputs(FilletSet):
    inputs: IndexedCollection[EdgeSetInput]


class ConstantRadiusSet(FilletSetWithInputs):
    kind: Literal["constant_radius"]
    radius: NonNegativeLength | None


class VariableRadiusSet(FilletSetWithInputs):
    kind: Literal["variable_radius"]
    start_radius: NonNegativeLength | None
    end_radius: NonNegativeLength | None
    stations: IndexedCollection[FilletStation]


class ChordLengthSet(FilletSetWithInputs):
    kind: Literal["chord_length"]
    chord_length: NonNegativeLength | None


class UnsupportedFilletSet(FilletSet):
    kind: Literal["unsupported"]
    type: str = Field(min_length=1)


FilletEdgeSet = Annotated[ConstantRadiusSet | VariableRadiusSet | ChordLengthSet | UnsupportedFilletSet,
                          Field(discriminator="kind")]


class Fillet(FeatureInspection):
    type: Literal["FilletFeature"]
    fillet_kind: Literal["regular", "rule", "full_round"] | None
    rolling_ball_corner: bool | None
    inputs_at_feature_start: bool
    edge_sets: IndexedCollection[FilletEdgeSet]
    generated_faces: IndexedCollection[IndexedFeatureFace]

    @model_validator(mode="after")
    def check_inputs(self):
        if self.parametric is not True and self.inputs_at_feature_start:
            raise ValueError("Original inputs require a parametric timeline feature")
        if (self.parametric is not True or self.fillet_kind in ("rule", "full_round")) and self.edge_sets.total is not None:
            raise ValueError("Regular edge sets are unavailable for this feature")
        for edge_set in self.edge_sets.items:
            if not isinstance(edge_set, FilletSetWithInputs):
                continue
            if not self.inputs_at_feature_start and edge_set.inputs.total is not None:
                raise ValueError("Original inputs are unavailable at this timeline position")
            if isinstance(edge_set, VariableRadiusSet) and any(entity.role != "edge" for entity in edge_set.inputs.items):
                raise ValueError("Variable-radius fillets require edge inputs")
        return self


class ChamferSet(ToolResultField):
    index: int = Field(ge=0)
    is_tangent_chain: bool | None


class ChamferSetWithInputs(ChamferSet):
    inputs: IndexedCollection[EdgeSetInput]


class EqualDistanceSet(ChamferSetWithInputs):
    kind: Literal["equal_distance"]
    distance: NonNegativeLength | None


class TwoDistancesSet(ChamferSetWithInputs):
    kind: Literal["two_distances"]
    distance_one: NonNegativeLength | None
    distance_two: NonNegativeLength | None
    is_flipped: bool | None


class DistanceAndAngleSet(ChamferSetWithInputs):
    kind: Literal["distance_and_angle"]
    distance: NonNegativeLength | None
    angle: AngleParameter | None
    is_flipped: bool | None


class UnsupportedChamferSet(ChamferSet):
    kind: Literal["unsupported"]
    type: str = Field(min_length=1)


ChamferEdgeSet = Annotated[EqualDistanceSet | TwoDistancesSet | DistanceAndAngleSet | UnsupportedChamferSet,
                           Field(discriminator="kind")]


class Chamfer(FeatureInspection):
    type: Literal["ChamferFeature"]
    corner_type: Literal["chamfer", "miter", "blend"] | None
    inputs_at_feature_start: bool
    edge_sets: IndexedCollection[ChamferEdgeSet]
    generated_faces: IndexedCollection[IndexedFeatureFace]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and (self.corner_type is not None or self.inputs_at_feature_start
                                            or self.edge_sets.total is not None):
            raise ValueError("The recorded parametric chamfer definition is unavailable")
        if not self.inputs_at_feature_start and any(isinstance(edge_set, ChamferSetWithInputs)
                                                    and edge_set.inputs.total is not None
                                                    for edge_set in self.edge_sets.items):
            raise ValueError("Original inputs are unavailable at this timeline position")
        return self


class ShellInput(IndexedFeatureEntity):
    type: Literal["BRepFace", "BRepBody"]


class Shell(FeatureInspection):
    type: Literal["ShellFeature"]
    shell_type: Literal["sharp", "rounded"] | None
    is_tangent_chain: bool | None
    inside_thickness: NonNegativeLength | None
    outside_thickness: NonNegativeLength | None
    inputs_at_feature_start: bool
    inputs: IndexedCollection[ShellInput]
    generated_faces: IndexedCollection[IndexedFeatureFace]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and (self.inputs_at_feature_start or any(value is not None for value in (
                self.shell_type, self.is_tangent_chain, self.inside_thickness, self.outside_thickness))):
            raise ValueError("The recorded parametric shell definition is unavailable")
        if not self.inputs_at_feature_start and self.inputs.total is not None:
            raise ValueError("Original inputs are unavailable at this timeline position")
        return self


class PatternDirection(ToolResultField):
    quantity: CountParameter | None
    distance: LengthParameter | None
    symmetric: bool | None
    entity: FeatureEntity | None

    @model_validator(mode="after")
    def check_entity(self):
        if self.entity is not None and self.entity.type not in (
                "BRepEdge", "ConstructionAxis", "SketchLine", "RectangularPatternFeature"):
            raise ValueError("Unsupported rectangular pattern direction")
        return self


class PlanarFeatureReference(FeatureEntity):
    type: Literal["ConstructionPlane", "BRepFace"]


class Mirror(FeatureInspection):
    type: Literal["MirrorFeature"]
    plane: PlanarFeatureReference | None
    combine_requested: bool | None
    inputs: IndexedCollection[IndexedFeatureEntity]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and any(value is not None for value in (
                self.plane, self.combine_requested, self.inputs.total)):
            raise ValueError("The recorded parametric mirror definition is unavailable")
        return self


class FeatureBody(FeatureEntity):
    type: Literal["BRepBody"]


class IndexedFeatureBody(FeatureBody):
    index: int = Field(ge=0)


class Combine(FeatureInspection):
    type: Literal["CombineFeature"]
    operation: Literal["join", "cut", "intersect"] | None
    keep_tools: bool | None
    new_component: bool | None
    inputs_at_feature_start: bool
    target_body: FeatureBody | None
    tool_bodies: IndexedCollection[IndexedFeatureBody]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and (self.inputs_at_feature_start or any(value is not None for value in (
                self.operation, self.keep_tools, self.new_component))):
            raise ValueError("The recorded parametric Combine definition is unavailable")
        if not self.inputs_at_feature_start and (self.target_body is not None or self.tool_bodies.total is not None):
            raise ValueError("Original Combine body inputs require the feature start")
        return self


class SplittingTool(FeatureEntity):
    sketch: FeatureEntity | None
    is_solid: bool | None

    @model_validator(mode="after")
    def check_tool(self):
        if self.type not in ("BRepBody", "BRepFace", "ConstructionPlane", "Profile", *SKETCH_CURVE_TYPES):
            raise ValueError("Unsupported Split Body splitting tool")
        if self.is_solid is not None and self.type != "BRepBody":
            raise ValueError("Only a body splitting tool can report whether it is solid")
        if self.sketch is not None and (self.sketch.type != "Sketch" or self.type not in ("Profile", *SKETCH_CURVE_TYPES)):
            raise ValueError("Only a sketch splitting tool can reference a parent sketch")
        return self


class SplitBody(FeatureInspection):
    type: Literal["SplitBodyFeature"]
    extend_splitting_tool: bool | None
    inputs_at_feature_start: bool
    splitting_tool: SplittingTool | None
    split_bodies: IndexedCollection[IndexedFeatureBody]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and (self.inputs_at_feature_start or self.extend_splitting_tool is not None):
            raise ValueError("The recorded parametric Split Body definition is unavailable")
        if not self.inputs_at_feature_start and (self.splitting_tool is not None or self.split_bodies.total is not None):
            raise ValueError("Original Split Body inputs require the feature start")
        return self


class Pattern(FeatureInspection):
    input_kind: Literal["faces", "features", "bodies", "occurrences", "construction_geometry"] | None
    inputs_at_feature_start: bool
    inputs: IndexedCollection[IndexedFeatureEntity]
    position_count: int | None = Field(ge=0)
    suppressed_position_count: int | None = Field(ge=0)

    @model_validator(mode="after")
    def check_pattern(self):
        if self.parametric is not True and (self.inputs_at_feature_start or self.input_kind is not None
                                            or self.suppressed_position_count is not None):
            raise ValueError("The recorded parametric pattern definition is unavailable")
        if not self.inputs_at_feature_start and self.inputs.total is not None:
            raise ValueError("Original inputs are unavailable at this timeline position")
        if self.suppressed_position_count is not None and (self.position_count is None
                or not self.suppressed_position_count <= self.position_count <= MAX_PATTERN_SUPPRESSION_POSITIONS):
            raise ValueError("Suppressed positions require a complete, bounded scan")
        allowed_types = PATTERN_SOURCE_TYPES.get(self.input_kind)
        if allowed_types is not None and any(row.type not in allowed_types for row in self.inputs.items):
            raise ValueError("Original pattern inputs disagree with the recorded input kind")
        return self


class RectangularPattern(Pattern):
    type: Literal["RectangularPatternFeature"]
    distance_mode: Literal["extent", "spacing"] | None
    direction_one: PatternDirection | None
    direction_two: PatternDirection | None

    @model_validator(mode="after")
    def check_direction_settings(self):
        if self.parametric is not True and any(value is not None for value in (
                self.distance_mode, self.direction_one, self.direction_two)):
            raise ValueError("The recorded rectangular pattern settings are unavailable")
        return self


class CircularPattern(Pattern):
    type: Literal["CircularPatternFeature"]
    quantity: CountParameter | None
    total_angle: AngleParameter | None
    symmetric: bool | None
    axis: FeatureEntity | None

    @model_validator(mode="after")
    def check_circular_settings(self):
        if self.parametric is not True and any(value is not None for value in (
                self.quantity, self.total_angle, self.symmetric, self.axis)):
            raise ValueError("The recorded circular pattern settings are unavailable")
        if self.axis is not None and self.axis.type not in CIRCULAR_AXIS_TYPES:
            raise ValueError("Unsupported circular pattern axis")
        return self


class SingleTargetExtent(ToolResultField):
    kind: Literal["to_object"]
    target: FeatureEntity | None

    @model_validator(mode="after")
    def check_target(self):
        if self.target is not None and self.target.type not in LEGACY_TO_OBJECT_TYPES:
            raise ValueError("Unsupported termination target")
        return self


class HoleObjectExtent(SingleTargetExtent):
    match_shape: bool | None


class TwoTargetExtent(ToolResultField):
    kind: Literal["two_to_objects"]
    target_one: FeatureEntity | None
    target_two: FeatureEntity | None

    @model_validator(mode="after")
    def check_targets(self):
        if any(target is not None and target.type not in LEGACY_TO_OBJECT_TYPES
               for target in (self.target_one, self.target_two)):
            raise ValueError("Unsupported termination target")
        return self


class SingleAngleExtent(ToolResultField):
    kind: Literal["angle"]
    angle: AngleParameter | None
    symmetric: bool | None


class TwoAngleExtent(ToolResultField):
    kind: Literal["two_angles"]
    angle_one: AngleParameter | None
    angle_two: AngleParameter | None


RevolveExtent = Annotated[SingleAngleExtent | TwoAngleExtent | SingleTargetExtent | TwoTargetExtent
                          | UnsupportedDefinition, Field(discriminator="kind")]


class FeaturePathCurve(IndexedFeatureEntity):
    sketch: FeatureEntity | None

    @model_validator(mode="after")
    def check_curve(self):
        if self.type not in ("BRepEdge", *SKETCH_CURVE_TYPES):
            raise ValueError("Unsupported feature path curve")
        if self.sketch is not None and (self.type == "BRepEdge" or self.sketch.type != "Sketch"):
            raise ValueError("Only a sketch curve can reference its parent sketch")
        return self


class Revolve(FeatureInspection):
    type: Literal["RevolveFeature"]
    operation: FeatureOperation | None
    is_solid: bool | None
    axis: FeatureEntity | None
    projected_axis: bool | None
    profiles: IndexedCollection[ProfileInput]
    profile_path: IndexedCollection[FeaturePathCurve] | None
    extent: RevolveExtent | None

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and any(value is not None for value in (
                self.operation, self.axis, self.projected_axis, self.profiles.total, self.profile_path, self.extent)):
            raise ValueError("The recorded parametric revolve definition is unavailable")
        if self.axis is not None and self.axis.type not in REVOLVE_AXIS_TYPES:
            raise ValueError("Unsupported revolve axis")
        if self.profile_path is not None and self.profiles.total is not None:
            raise ValueError("A revolve has either recorded profiles or a profile path")
        return self


class DirectedPathSegment(FeaturePathCurve):
    opposes_source: bool | None


class OrderedFeaturePath(IndexedCollection[DirectedPathSegment]):
    closed: bool | None


class SweepGuideFace(IndexedFeatureEntity):
    type: Literal["BRepFace"]


class Sweep(FeatureInspection):
    type: Literal["SweepFeature"]
    operation: FeatureOperation | None
    is_solid: bool | None
    mode: Literal["single_path", "guide_rail", "guide_surface", "solid_body"] | None
    profiles: IndexedCollection[ProfileInput]
    profile_path: OrderedFeaturePath | None
    solid_body: FeatureEntity | None
    path: OrderedFeaturePath | None
    guide_rail: OrderedFeaturePath | None
    guide_surfaces: IndexedCollection[SweepGuideFace] | None
    guide_extent: Literal["perpendicular_to_path", "full_extents"] | None
    guide_scaling: Literal["scale", "stretch", "none"] | None
    guide_chain: bool | None
    guide_direction_flipped: bool | None
    orientation: Literal["perpendicular", "parallel", "aligned"] | None
    aligned_axis: FeatureEntity | None
    twist_axis: FeatureEntity | None
    taper_angle: AngleParameter | None
    twist_angle: AngleParameter | None
    distance_one: FractionParameter | None
    distance_two: FractionParameter | None
    guide_distance: FractionParameter | None

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and any(value is not None for value in (
                self.operation, self.mode, self.profiles.total, self.profile_path, self.path, self.solid_body,
                self.guide_rail, self.guide_surfaces, self.guide_extent, self.guide_scaling, self.guide_chain,
                self.guide_direction_flipped, self.orientation, self.aligned_axis, self.twist_axis,
                self.taper_angle, self.twist_angle, self.distance_one, self.distance_two, self.guide_distance)):
            raise ValueError("The recorded parametric sweep definition is unavailable")
        if self.profile_path is not None and self.profiles.total is not None:
            raise ValueError("A sweep has either recorded profiles or a profile path")
        if self.mode == "solid_body" and (self.profiles.total is not None or self.profile_path is not None):
            raise ValueError("A solid-body sweep does not have a profile")
        if self.solid_body is not None and (self.mode != "solid_body" or self.solid_body.type != "BRepBody"):
            raise ValueError("A solid-body source requires a solid-body sweep")
        if self.mode != "guide_rail" and any(value is not None for value in (
                self.guide_rail, self.guide_extent, self.guide_scaling, self.guide_direction_flipped, self.guide_distance)):
            raise ValueError("Rail settings require a guide rail sweep")
        if self.mode != "guide_surface" and (self.guide_surfaces is not None or self.guide_chain is not None):
            raise ValueError("Guide surfaces require a guide surface sweep")
        if self.guide_distance is not None and self.guide_extent != "full_extents":
            raise ValueError("A separate rail distance requires full extents")
        if self.distance_two is not None and self.mode == "guide_rail":
            raise ValueError("A guide rail sweep reports the active side only")
        if self.orientation is not None and self.mode not in ("solid_body", "single_path"):
            raise ValueError("Guided sweeps have no independent orientation setting")
        if self.orientation == "aligned" and self.mode != "solid_body":
            raise ValueError("Aligned orientation requires a solid-body sweep")
        if self.aligned_axis is not None and (self.orientation != "aligned" or self.aligned_axis.type not in (
                "ConstructionAxis", "SketchLine", "BRepEdge")):
            raise ValueError("Unsupported sweep alignment axis")
        if self.twist_axis is not None and (self.mode != "solid_body" or self.twist_axis.type not in REVOLVE_AXIS_TYPES):
            raise ValueError("Unsupported sweep twist axis")
        if ((self.taper_angle is not None and self.mode != "single_path")
                or (self.twist_angle is not None and self.mode not in ("solid_body", "single_path"))):
            raise ValueError("Taper or twist does not apply to this sweep mode")
        return self


LOFT_SECTION_TYPES = ("Profile", "BRepFace", "BRepEdge", "SketchPoint", "ConstructionPoint", *SKETCH_CURVE_TYPES)
LOFT_GUIDE_TYPES = ("Profile", "BRepEdge", *SKETCH_CURVE_TYPES)


class LoftEntity(FeatureEntity):
    sketch: FeatureEntity | None

    @model_validator(mode="after")
    def check_sketch(self):
        if self.sketch is not None and (self.sketch.type != "Sketch" or self.type not in (
                "Profile", "SketchPoint", *SKETCH_CURVE_TYPES)):
            raise ValueError("Only loft sketch inputs reference a parent sketch")
        return self


class LoftEntitySource(ToolResultField):
    kind: Literal["entity"]
    entity: LoftEntity


class LoftPathSource(ToolResultField):
    kind: Literal["path"]
    path: OrderedFeaturePath


class LoftGroupedProfile(ProfileInput):
    type: Literal["Profile"]


class LoftProfilesSource(ToolResultField):
    kind: Literal["profiles"]
    profiles: IndexedCollection[LoftGroupedProfile]


LoftSectionSource = Annotated[LoftEntitySource | LoftPathSource | LoftProfilesSource, Field(discriminator="kind")]
LoftGuideSource = Annotated[LoftEntitySource | LoftPathSource, Field(discriminator="kind")]


def _loft_uses_edges(source):
    if isinstance(source, LoftPathSource):
        return bool(source.path.total) and all(row.type == "BRepEdge" for row in source.path.items)
    return isinstance(source, LoftEntitySource) and source.entity.type == "BRepEdge"


class LoftWeight(FeatureParameter):
    unit: Literal["unitless"]
    value: FiniteFloat | None = Field(gt=0)


class LoftEndCondition(ToolResultField):
    kind: Literal["free", "direction", "tangent", "smooth", "point_sharp", "point_tangent"]
    angle: AngleParameter | None
    weight: LoftWeight | None

    @model_validator(mode="after")
    def check_settings(self):
        if (self.angle is not None and self.kind != "direction"
                or self.weight is not None and self.kind in ("free", "point_sharp")):
            raise ValueError("Unsupported settings for this loft end condition")
        return self


class LoftSection(ToolResultField):
    index: int = Field(ge=0)
    source: LoftSectionSource | None
    end_condition: LoftEndCondition | None
    edge_alignment: Literal["free_edges", "align_edges", "align_to_surface"] | None

    @model_validator(mode="after")
    def check_source(self):
        entity_type = self.source.entity.type if isinstance(self.source, LoftEntitySource) else None
        if entity_type is not None and entity_type not in LOFT_SECTION_TYPES:
            raise ValueError("Unsupported loft section entity")
        if self.edge_alignment is not None and (self.end_condition is None or self.end_condition.kind not in (
                "tangent", "smooth") or (entity_type != "BRepFace" and not _loft_uses_edges(self.source))):
            raise ValueError("Loft edge alignment requires a tangent or smooth section on a body edge or face")
        return self


class LoftGuide(ToolResultField):
    index: int = Field(ge=0)
    kind: Literal["centerline", "rail"] | None
    source: LoftGuideSource | None
    edge_condition: Literal["g0", "g1", "g2"] | None

    @model_validator(mode="after")
    def check_source(self):
        if isinstance(self.source, LoftEntitySource) and self.source.entity.type not in LOFT_GUIDE_TYPES:
            raise ValueError("Unsupported loft guide entity")
        if self.edge_condition is not None and (self.kind != "rail" or not _loft_uses_edges(self.source)):
            raise ValueError("Loft rail continuity requires an edge rail")
        return self


class Loft(FeatureInspection):
    type: Literal["LoftFeature"]
    operation: FeatureOperation | None
    is_solid: bool | None
    is_closed: bool | None
    tangent_edges_merged: bool | None
    sections: IndexedCollection[LoftSection]
    guides: IndexedCollection[LoftGuide]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and any(value is not None for value in (
                self.operation, self.is_closed, self.tangent_edges_merged, self.sections.total, self.guides.total)):
            raise ValueError("The recorded parametric loft definition is unavailable")
        if any((row.end_condition is not None or row.edge_alignment is not None)
               and (self.is_closed is not False or row.index not in (0, self.sections.total - 1))
               for row in self.sections.items):
            raise ValueError("End settings require an endpoint of an open loft")
        if self.guides.total != 1 and any(row.kind == "centerline" for row in self.guides.items):
            raise ValueError("A loft centerline is the only guide")
        return self


HoleExtent = Annotated[DistanceExtent | ThroughAllExtent | HoleObjectExtent | UnsupportedDefinition,
                       Field(discriminator="kind")]


class Counterbore(ToolResultField):
    diameter: LengthParameter | None
    depth: LengthParameter | None


class Countersink(ToolResultField):
    diameter: LengthParameter | None
    angle: AngleParameter | None


class HolePosition(ToolResultField):
    type: str = Field(min_length=1)
    sketch_point_count: int | None = Field(ge=0)

    @model_validator(mode="after")
    def check_points(self):
        if self.sketch_point_count is None or self.type == "SketchPointsHolePositionDefinition":
            return self
        if self.type != "SketchPointHolePositionDefinition" or self.sketch_point_count != 1:
            raise ValueError("Invalid count for this hole position definition")
        return self


class ThreadSettings(ToolResultField):
    standard: str | None = Field(max_length=256)
    designation: str | None = Field(max_length=256)
    thread_class: str | None = Field(max_length=256)
    right_handed: bool | None
    tapered: bool | None
    modeled: bool | None
    full_length: bool | None
    length: LengthParameter | None
    offset: LengthParameter | None

    @model_validator(mode="after")
    def check_length(self):
        if self.full_length is not False and (self.length is not None or self.offset is not None):
            raise ValueError("Explicit thread length and offset apply only to partial threads")
        return self


class Hole(FeatureInspection):
    type: Literal["HoleFeature"]
    hole_kind: Literal["simple", "counterbore", "countersink"] | None
    tap_kind: Literal["simple", "clearance", "tapped", "taper_tapped"] | None
    diameter_parameter: LengthParameter | None
    tip_angle: AngleParameter | None
    counterbore: Counterbore | None
    countersink: Countersink | None
    extent: HoleExtent | None
    position_definition: HolePosition | None
    thread: ThreadSettings | None

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and any(value is not None for value in (
                self.hole_kind, self.tap_kind, self.diameter_parameter, self.tip_angle, self.counterbore,
                self.countersink, self.extent, self.position_definition, self.thread)):
            raise ValueError("The recorded parametric hole definition is unavailable")
        if (self.counterbore is not None) != (self.hole_kind == "counterbore"):
            raise ValueError("Counterbore geometry requires a counterbored hole")
        if (self.countersink is not None) != (self.hole_kind == "countersink"):
            raise ValueError("Countersink geometry requires a countersunk hole")
        if self.thread is not None and self.tap_kind not in ("tapped", "taper_tapped"):
            raise ValueError("Thread settings require a tapped hole")
        return self


class StandaloneThreadSettings(ThreadSettings):
    nominal_size: str | None = Field(max_length=256)
    internal: bool | None
    pitch_mm: FiniteFloat | None = Field(gt=0)
    reference_end: Literal["low", "high"] | None


class Thread(FeatureInspection):
    type: Literal["ThreadFeature"]
    thread: StandaloneThreadSettings
    from_tapped_hole: bool | None
    inputs_at_feature_start: bool
    input_cylindrical_faces: IndexedCollection[IndexedFeatureFace]
    associated_bodies: IndexedCollection[IndexedFeatureBody]
    associated_faces: IndexedCollection[IndexedFeatureFace]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and self.inputs_at_feature_start:
            raise ValueError("A thread without recorded history has no feature start")
        if ((not self.inputs_at_feature_start or self.from_tapped_hole is True)
                and self.input_cylindrical_faces.total is not None):
            raise ValueError("Original cylindrical faces require a standalone thread at the feature start")
        if (self.thread.reference_end is not None
                and (self.thread.full_length is not False or self.from_tapped_hole is not False)):
            raise ValueError("The reference end applies only to a partial standalone thread")
        return self


class ThickenInput(IndexedFeatureEntity):
    type: Literal["BRepBody", "BRepFace"]


class Thicken(FeatureInspection):
    type: Literal["ThickenFeature"]
    thickness: LengthParameter | None
    is_symmetric: bool | None
    operation: FeatureOperation | None
    is_tangent_chain: bool | None
    corner_type: Literal["sharp", "rounded"] | None
    inputs_at_feature_start: bool
    inputs: IndexedCollection[ThickenInput]
    associated_bodies: IndexedCollection[IndexedFeatureBody]
    associated_faces: IndexedCollection[IndexedFeatureFace]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and (self.inputs_at_feature_start or any(value is not None for value in (
                self.thickness, self.is_symmetric, self.operation, self.is_tangent_chain, self.corner_type))):
            raise ValueError("Thicken settings require recorded parametric history")
        if not self.inputs_at_feature_start and self.inputs.total is not None:
            raise ValueError("Original Thicken inputs require the feature start")
        return self


DraftDefinition = Annotated[SingleAngleExtent | TwoAngleExtent | UnsupportedDefinition, Field(discriminator="kind")]


class Draft(FeatureInspection):
    type: Literal["DraftFeature"]
    definition: DraftDefinition | None
    pull_reference: PlanarFeatureReference | None
    is_direction_flipped: bool | None
    is_tangent_chain: bool | None
    inputs_at_feature_start: bool
    inputs: IndexedCollection[IndexedFeatureFace]
    associated_bodies: IndexedCollection[IndexedFeatureBody]
    associated_faces: IndexedCollection[IndexedFeatureFace]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and (self.inputs_at_feature_start or any(value is not None for value in (
                self.definition, self.pull_reference, self.is_direction_flipped, self.is_tangent_chain))):
            raise ValueError("Draft settings require recorded parametric history")
        if not self.inputs_at_feature_start and self.inputs.total is not None:
            raise ValueError("Original Draft faces require the feature start")
        return self


class RibOrWebInspection(FeatureInspection):
    thickness: LengthParameter | None
    is_symmetric: bool | None
    is_direction_flipped: bool | None
    extent_type: Literal["distance", "to_next"] | None
    depth: LengthParameter | None
    inputs_at_feature_start: bool
    profile_curves: IndexedCollection[FeaturePathCurve]
    associated_bodies: IndexedCollection[IndexedFeatureBody]
    associated_faces: IndexedCollection[IndexedFeatureFace]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and (self.inputs_at_feature_start or any(value is not None for value in (
                self.thickness, self.is_symmetric, self.is_direction_flipped, self.extent_type, self.depth))):
            raise ValueError("Rib and Web settings require recorded parametric history")
        if not self.inputs_at_feature_start and self.profile_curves.total is not None:
            raise ValueError("Original Rib and Web curves require the feature start")
        if any(curve.type not in SKETCH_CURVE_TYPES for curve in self.profile_curves.items):
            raise ValueError("Rib and Web inputs require sketch curves")
        if self.depth is not None and self.extent_type != "distance":
            raise ValueError("Depth applies only to a fixed-distance Rib or Web extent")
        return self


class Rib(RibOrWebInspection):
    type: Literal["RibFeature"]


class Web(RibOrWebInspection):
    type: Literal["WebFeature"]
    extend_curves: bool | None

    @model_validator(mode="after")
    def check_extension(self):
        if self.parametric is not True and self.extend_curves is not None:
            raise ValueError("Extend Curves requires recorded parametric history")
        return self


class OffsetFaces(FeatureInspection):
    type: Literal["OffsetFacesFeature"]
    distance: LengthParameter | None
    inputs_at_feature_start: bool
    inputs: IndexedCollection[IndexedFeatureFace]
    associated_bodies: IndexedCollection[IndexedFeatureBody]
    associated_faces: IndexedCollection[IndexedFeatureFace]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and (self.distance is not None or self.inputs_at_feature_start):
            raise ValueError("Offset Face settings require recorded parametric history")
        if not self.inputs_at_feature_start and self.inputs.total is not None:
            raise ValueError("Original offset faces require the feature start")
        return self


class ScaleInput(IndexedFeatureEntity):
    type: Literal["BRepBody", "Sketch", "TSplineBody"]


class ScalePivot(FeatureEntity):
    type: Literal["ConstructionPoint", "BRepVertex", "SketchPoint"]


class Scale(FeatureInspection):
    type: Literal["ScaleFeature"]
    is_uniform: bool | None
    scale_factor: ScaleFactor | None
    x_scale: ScaleFactor | None
    y_scale: ScaleFactor | None
    z_scale: ScaleFactor | None
    inputs_at_feature_start: bool
    pivot: ScalePivot | None
    inputs: IndexedCollection[ScaleInput]
    associated_bodies: IndexedCollection[IndexedFeatureBody]
    associated_faces: IndexedCollection[IndexedFeatureFace]

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True and (self.is_uniform is not None or self.inputs_at_feature_start):
            raise ValueError("Scale settings require recorded parametric history")
        if not self.inputs_at_feature_start and (self.pivot is not None or self.inputs.total is not None):
            raise ValueError("The Scale pivot and original inputs require the feature start")
        if self.is_uniform is not True and self.scale_factor is not None:
            raise ValueError("A uniform factor requires uniform Scale")
        if self.is_uniform is not False and any(axis is not None for axis in (self.x_scale, self.y_scale, self.z_scale)):
            raise ValueError("Axis factors require non-uniform Scale")
        return self


class Pipe(FeatureInspection):
    type: Literal["PipeFeature"]
    operation: FeatureOperation | None
    section_type: Literal["circular", "square", "triangular"] | None
    section_size: LengthParameter | None
    is_hollow: bool | None
    wall_thickness: LengthParameter | None
    distance_one: FractionParameter | None
    distance_two: FractionParameter | None
    inputs_at_feature_start: bool
    path: OrderedFeaturePath | None

    @model_validator(mode="after")
    def check_definition(self):
        if self.parametric is not True:
            raise ValueError("Pipe inspection requires recorded parametric history")
        if self.wall_thickness is not None and self.is_hollow is not True:
            raise ValueError("Wall thickness requires a hollow pipe")
        if self.path is not None:
            if not self.inputs_at_feature_start:
                raise ValueError("The original Pipe path requires the feature start")
            if self.path.closed is False and self.distance_two is not None:
                raise ValueError("Reverse distance requires a closed Pipe path")
        return self


FEATURE_MODELS = {"ExtrudeFeature": Extrusion, "FilletFeature": Fillet, "HoleFeature": Hole,
                  "ChamferFeature": Chamfer, "ShellFeature": Shell, "RectangularPatternFeature": RectangularPattern,
                  "CircularPatternFeature": CircularPattern, "RevolveFeature": Revolve, "MirrorFeature": Mirror,
                  "SweepFeature": Sweep, "LoftFeature": Loft, "CombineFeature": Combine, "SplitBodyFeature": SplitBody,
                  "ThreadFeature": Thread, "ThickenFeature": Thicken, "DraftFeature": Draft, "RibFeature": Rib,
                  "WebFeature": Web, "OffsetFacesFeature": OffsetFaces, "ScaleFeature": Scale, "PipeFeature": Pipe}
TIMELINE_FEATURE_TYPES = frozenset(f"adsk::fusion::{kind}" for kind in FEATURE_MODELS)


def _path_entities(path):
    if path is not None:
        for row in path["items"]:
            yield row
            if row["sketch"] is not None:
                yield row["sketch"]


def _loft_entities(rows):
    for row in rows:
        source = row["source"]
        if source is None:
            continue
        if source["kind"] == "entity":
            entity = source["entity"]
            yield entity
            if entity["sketch"] is not None:
                yield entity["sketch"]
        else:
            yield from _path_entities(source[source["kind"]])


def feature_entities(result):
    if result["type"] == "HoleFeature":
        extent = result["extent"]
        if extent and extent.get("target") is not None:
            yield extent["target"]
        return
    if result["type"] in ("FilletFeature", "ChamferFeature"):
        yield from result["generated_faces"]["items"]
        for edge_set in result["edge_sets"]["items"]:
            if "inputs" in edge_set:
                yield from edge_set["inputs"]["items"]
        return
    if result["type"] == "ShellFeature":
        yield from result["generated_faces"]["items"]
        yield from result["inputs"]["items"]
        return
    if result["type"] == "MirrorFeature":
        if result["plane"] is not None:
            yield result["plane"]
        yield from result["inputs"]["items"]
        return
    if result["type"] == "LoftFeature":
        yield from _loft_entities(result["sections"]["items"])
        yield from _loft_entities(result["guides"]["items"])
        return
    if result["type"] == "CombineFeature":
        if result["target_body"] is not None:
            yield result["target_body"]
        yield from result["tool_bodies"]["items"]
        return
    if result["type"] == "SplitBodyFeature":
        tool = result["splitting_tool"]
        if tool is not None:
            yield tool
            if tool["sketch"] is not None:
                yield tool["sketch"]
        yield from result["split_bodies"]["items"]
        return
    if result["type"] in ("ThreadFeature", "ThickenFeature", "DraftFeature", "OffsetFacesFeature", "ScaleFeature"):
        if result["type"] == "DraftFeature" and result["pull_reference"] is not None:
            yield result["pull_reference"]
        if result["type"] == "ScaleFeature" and result["pivot"] is not None:
            yield result["pivot"]
        input_key = "input_cylindrical_faces" if result["type"] == "ThreadFeature" else "inputs"
        for key in (input_key, "associated_bodies", "associated_faces"):
            yield from result[key]["items"]
        return
    if result["type"] in ("RibFeature", "WebFeature"):
        yield from _path_entities(result["profile_curves"])
        yield from result["associated_bodies"]["items"]
        yield from result["associated_faces"]["items"]
        return
    if result["type"] == "PipeFeature":
        yield from _path_entities(result["path"])
        return
    if result["type"] in ("RectangularPatternFeature", "CircularPatternFeature"):
        for direction in (result.get("direction_one"), result.get("direction_two")):
            if direction is not None and direction["entity"] is not None:
                yield direction["entity"]
        if result.get("axis") is not None:
            yield result["axis"]
        yield from result["inputs"]["items"]
        return
    for item in result["profiles"]["items"]:
        yield item
        if item.get("sketch") is not None:
            yield item["sketch"]
    if result["type"] == "SweepFeature":
        for key in ("solid_body", "aligned_axis", "twist_axis"):
            if result[key] is not None:
                yield result[key]
        for key in ("path", "profile_path", "guide_rail"):
            yield from _path_entities(result[key])
        if result["guide_surfaces"] is not None:
            yield from result["guide_surfaces"]["items"]
        return
    if result["type"] == "RevolveFeature":
        if result["axis"] is not None:
            yield result["axis"]
        yield from _path_entities(result["profile_path"])
        if result["extent"] is not None:
            for key in ("target", "target_one", "target_two"):
                if result["extent"].get(key) is not None:
                    yield result["extent"][key]
        return
    for definition in (result["start"], result["extent_one"], result["extent_two"]):
        if definition and definition.get("target") is not None:
            yield definition["target"]


def valid_feature(result, target):
    try:
        if not isinstance(result, dict) or not fits_result_budget(result):
            return False
        if FEATURE_MODELS[result["type"]].model_validate(result).document_id != target:
            return False
        return all(entity["ref"] is None or entity["ref"]["document_id"] == target for entity in feature_entities(result))
    except (ValueError, TypeError, KeyError, RecursionError):
        return False

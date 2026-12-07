"""Read one resolved entity, in its occurrence context, on Fusion's main thread."""

import json
import math
from collections import deque

from .result_budget import MAX_BYTES, ResultBudget, json_size
from .selection import optional_text


READ_ERRORS = (RuntimeError, AttributeError, ValueError, TypeError, OverflowError, IndexError)
SUPPORTED = {"BRepFace", "BRepEdge", "BRepVertex", "BRepBody", "Occurrence"}


class InspectionError(Exception):
    pass


def xyz(point):
    values = [point.x, point.y, point.z]
    if not all(math.isfinite(v) for v in values):
        raise ValueError("Invalid coordinates")
    return values


class Inspector:
    def __init__(self, doc, scope, entity):
        self.scope = scope
        self.entity = entity
        self.kind = entity.objectType.split("::")[-1]
        self.properties = {}
        self.unavailable = []
        self.relationships = {}
        self.collections = {}
        self.result = {
            "document_name": doc.name, "type": entity.objectType,
            "label": optional_text(entity, "fullPathName") or optional_text(entity, "name"),
            "assembly_path": None, "coordinate_frame": "design_root",
            "properties": self.properties, "unavailable": self.unavailable, "relationships": self.relationships,
        }
        # Fusion stores lengths in cm. Fall back to those units if the display-unit conversion fails.
        self.unit, self.scale = "cm", 1.0
        try:
            manager = doc.design.unitsManager
            unit = manager.defaultLengthUnits
            scale = manager.convert(1, "cm", unit)
            if not math.isfinite(scale) or scale <= 0:
                raise ValueError("Invalid scale")
            self.unit, self.scale = unit, scale
        except READ_ERRORS:
            self.unavailable.append("display_unit")

    def read(self, name, fn, *, nullable=False):
        try:
            value = fn()
            if value is None and not nullable:
                raise ValueError("Unavailable property")
            return value
        except READ_ERRORS:
            self.unavailable.append(name)
            return None

    def field(self, name, fn):
        def checked():
            value = fn()
            json.dumps(value, allow_nan=False)
            return value
        value = self.read(name, checked)
        if value is not None:
            self.properties[name] = value
        return value

    def length(self, value, power=1):
        number = value * self.scale**power
        if not math.isfinite(number):
            raise ValueError("Invalid magnitude")
        return {"value": number, "unit": self.unit + {1: "", 2: "²", 3: "³"}[power]}

    def point(self, point):
        return {"value": [v * self.scale for v in xyz(point)], "unit": self.unit}

    def relation(self, name, source):
        def collect():
            collection = source()
            total = collection.count
            self.relationships[name] = {"total": total, "omitted": total, "items": []}
            self.collections[name] = collection
        self.read(name, collect, nullable=True)

    def related_item(self, entity):
        token = optional_text(entity, "entityToken")
        return {"label": optional_text(entity, "fullPathName") or optional_text(entity, "name"),
                "ref": {**self.scope, "entity_token": token} if token else None}

    def bounds(self):
        box = self.read("bounding_box", lambda: self.entity.preciseBoundingBox if self.kind == "BRepBody"
                        else self.entity.boundingBox)
        if box is None:
            return
        self.field("bounding_box_min", lambda: self.point(box.minPoint))
        self.field("bounding_box_max", lambda: self.point(box.maxPoint))
        def dimensions():
            lo, hi = xyz(box.minPoint), xyz(box.maxPoint)
            return {"unit": self.unit, "value": [(b-a)*self.scale for a, b in zip(lo, hi)]}
        self.field("bounding_box_dimensions", dimensions)

    def geometry(self):
        geom = self.read("geometry", lambda: self.entity.geometry)
        if geom is None:
            return
        kind = self.field("geometry_type", lambda: geom.objectType.split("::")[-1])
        # Only evaluate parameters that define this particular analytic surface or curve.
        for key, attr, kinds, converter in (
            ("origin", "origin", ("Plane","Cylinder","Cone","Sphere","Torus","EllipticalCylinder","EllipticalCone"), self.point),
            ("axis", "axis", ("Cylinder","Cone","Torus","EllipticalCylinder"), xyz),
            ("radius", "radius", ("Cylinder","Cone","Sphere","Circle3D","Arc3D"), self.length),
            ("center", "center", ("Circle3D","Arc3D","Ellipse3D","EllipticalArc3D"), self.point),
            ("normal", "normal", ("Circle3D","Arc3D","Ellipse3D","EllipticalArc3D"), xyz),
            ("major_radius", "majorRadius", ("Torus","EllipticalCylinder","EllipticalCone","Ellipse3D","EllipticalArc3D"), self.length),
            ("minor_radius", "minorRadius", ("Torus","EllipticalCylinder","EllipticalCone","Ellipse3D","EllipticalArc3D"), self.length),
            ("major_axis", "majorAxis", ("EllipticalCylinder","Ellipse3D","EllipticalArc3D"), xyz),
        ):
            if kind in kinds:
                self.field(key, lambda: converter(getattr(geom, attr)))
        if kind == "EllipticalCone":
            axes = self.read("cone_axes", lambda: geom.getAxes())
            if axes:
                self.field("axis", lambda: xyz(axes[0]))
                self.field("major_axis", lambda: xyz(axes[1]))
        if kind in ("Cone", "EllipticalCone"):
            self.field("half_angle", lambda: {"value": math.degrees(geom.halfAngle), "unit": "deg"})
        if kind == "Plane":
            def normal():
                ok, vector = self.entity.evaluator.getNormalAtPoint(self.entity.pointOnFace)
                if not ok:
                    raise ValueError("Face normal unavailable")
                return xyz(vector)
            self.field("normal", normal)
        if kind in ("Arc3D", "EllipticalArc3D"):
            self.field("start_angle", lambda: {"value": math.degrees(geom.startAngle), "unit": "deg"})
            self.field("end_angle", lambda: {"value": math.degrees(geom.endAngle), "unit": "deg"})
        if kind == "Arc3D":
            self.field("reference_direction", lambda: xyz(geom.referenceVector))
        if kind == "NurbsCurve3D":
            for attr in ("degree", "isRational", "isClosed", "controlPointCount"):
                self.field(attr, lambda: getattr(geom, attr))
        if kind == "NurbsSurface":
            for attr in ("degreeU", "degreeV", "controlPointCountU", "controlPointCountV"):
                self.field(attr, lambda: getattr(geom, attr))

    def body(self):
        body = self.entity
        solid = self.field("solid", lambda: body.isSolid)
        self.field("material", lambda: body.material.name)
        self.bounds()
        physical = None
        if solid:
            from adsk.fusion import CalculationAccuracy
            physical = self.read("physical_properties", lambda: body.getPhysicalProperties(
                CalculationAccuracy.MediumCalculationAccuracy))
            if physical is None:
                self.unavailable.extend(["mass", "center_of_mass", "calculation_accuracy"])
            else:
                self.field("mass", lambda: {"value": float(physical.mass), "unit": "kg"})
                self.field("center_of_mass", lambda: self.point(physical.centerOfMass))
                self.field("calculation_accuracy", lambda: {
                    CalculationAccuracy.LowCalculationAccuracy: "low", CalculationAccuracy.MediumCalculationAccuracy: "medium",
                    CalculationAccuracy.HighCalculationAccuracy: "high", CalculationAccuracy.VeryHighCalculationAccuracy: "very_high",
                }.get(physical.accuracy))
        # Keep independent native measurements if the physical-properties calculation is unavailable.
        self.field("area", lambda: self.length(body.area, 2))
        if solid:
            volume = None
            if physical is not None:
                volume = self.read("calculated_volume", lambda: self.length(physical.volume, 3))
            self.field("volume", lambda: volume if volume is not None else self.length(body.volume, 3))
        for name in ("faces", "edges", "vertices"):
            self.relation(name, lambda: getattr(body, name))

    def occurrence(self):
        occ = self.entity
        self.field("component_name", lambda: occ.component.name)
        self.field("visible", lambda: occ.isVisible)
        self.field("grounded", lambda: occ.isGrounded)
        self.field("grounded_to_parent", lambda: occ.isGroundToParent)
        linked = self.field("externally_linked", lambda: occ.isReferencedComponent)
        if linked and self.field("configured_occurrence", lambda: occ.isConfiguration):
            self.field("configuration_name", lambda: occ.configurationRow.name)
            source = self.read("configuration_source", lambda: occ.configuredDataFile)
            if source is not None:
                self.field("configuration_source_name", lambda: source.name)
                self.field("configuration_source_file_id", lambda: source.id)
                self.field("configuration_source_version_id", lambda: source.versionId)
        axes = self.read("placement", lambda: occ.transform2.getAsCoordinateSystem())
        if axes:
            self.field("position", lambda: self.point(axes[0]))
            for index, name in enumerate(("x_axis", "y_axis", "z_axis"), start=1):
                self.field(name, lambda: xyz(axes[index]))
        self.relation("bodies", lambda: occ.bRepBodies)
        self.relation("children", lambda: occ.childOccurrences)

    def build(self, root):
        e = self.entity
        if self.kind == "Occurrence":
            self.result["assembly_path"] = self.read("assembly_path", lambda: e.fullPathName)
            self.occurrence()
        else:
            ctx = self.read("assembly_context", lambda: e.assemblyContext, nullable=True)
            body = e if self.kind == "BRepBody" else self.read("owning_body", lambda: e.body)
            if ctx is not None:
                self.result["assembly_path"] = self.read("assembly_path", lambda: ctx.fullPathName)
            elif body is None or "assembly_context" in self.unavailable:
                self.result["coordinate_frame"] = "unknown"
            else:
                is_root = self.read("coordinate_frame", lambda: body.parentComponent == root)
                if is_root is not True:
                    self.result["coordinate_frame"] = "unknown" if is_root is None else "component_definition"
            if self.kind != "BRepBody" and body is not None:
                self.result["owning_body"] = self.related_item(body)
            if self.kind == "BRepBody":
                self.body()
            elif self.kind == "BRepVertex":
                self.field("position", lambda: self.point(e.geometry))
                self.relation("edges", lambda: e.edges)
                self.relation("faces", lambda: e.faces)
            elif self.kind == "BRepEdge":
                self.field("length", lambda: self.length(e.length))
                for key, attr in (("start_point", "startVertex"), ("end_point", "endVertex")):
                    self.field(key, lambda: self.point(getattr(e, attr).geometry))
                self.geometry()
                self.relation("faces", lambda: e.faces)
            elif self.kind == "BRepFace":
                self.field("area", lambda: self.length(e.area, 2))
                self.field("centroid", lambda: self.point(e.centroid))
                self.field("boundary_loop_count", lambda: e.loops.count)
                self.bounds()
                self.geometry()
                self.relation("edges", lambda: e.edges)
        return self.finish()

    def finish(self):
        # Reserve every group's exact counts before fetching potentially large lists of tokens.
        fit_metadata(self.result, self.unavailable)
        budget = ResultBudget(self.result)
        # Interleave the collections so a large face list leaves room for edges and vertices.
        pending = deque(self.collections)
        while pending:
            name = pending.popleft()
            group = self.relationships[name]
            if not group["omitted"]:
                continue
            try:
                item = self.related_item(self.collections[name].item(len(group["items"])))
            except READ_ERRORS:
                item = {"label": None, "ref": None}
            if budget.append(group["items"], item, "omitted", counters=group):
                pending.append(name)
        return self.result


def fit_metadata(result, unavailable):
    if json_size(result) <= MAX_BYTES:
        return
    # A user-controlled name or path can itself exceed the entire response budget.
    candidates = [(result, key) for key in ("assembly_path", "label", "owning_body", "document_name")
                  if result.get(key) is not None]
    properties = result.get("properties", {})
    candidates.extend((properties, key) for key in properties)
    for container, key in sorted(candidates, key=lambda item: json_size(item[0][item[1]]), reverse=True):
        if container is properties:
            del properties[key]
        else:
            container[key] = None
        unavailable.append(key)
        if json_size(result) <= MAX_BYTES:
            break


def resolve_entity(design, token):
    matches = design.findEntityByToken(token)
    if not matches:
        raise InspectionError("entity_stale")
    if len(matches) != 1:
        raise InspectionError("entity_ambiguous")
    return matches[0]


def exact_entity_ref(design, document_id, entity):
    try:
        token = optional_text(entity, "entityToken")
        if token and token.strip() and resolve_entity(design, token) == entity:
            return {"document_id": document_id, "entity_token": token}
    except (*READ_ERRORS, InspectionError):
        pass
    return None


def inspect_entity(doc, target, token, *, file_id=None):
    design = doc.design
    entity = resolve_entity(design, token)
    if entity.objectType.split("::")[-1] not in SUPPORTED:
        result = {"status": "unsupported", "document_name": doc.name, "type": entity.objectType}
        if json_size(result) > MAX_BYTES:
            result["document_name"] = None
        return result
    scope = {"file_id": file_id} if file_id is not None else {"document_id": target}
    return Inspector(doc, scope, entity).build(design.rootComponent)

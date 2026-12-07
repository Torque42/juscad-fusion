"""Find physical materials in Fusion's loaded libraries and assign one solid body."""

import math

from .bounding_boxes import MAX_OFFSET
from .diagnostics import event
from .edit_previews import valid_preview_id
from .inspection import InspectionError, READ_ERRORS, resolve_entity
from .result_budget import MAX_BYTES, ResultBudget, json_size
from .select_entities import require_context


NOT_STARTED = "Material assignment did not start"
PAGE_SIZE = 50


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def valid_search_arguments(args):
    return (isinstance(args, dict) and set(args) == {"query", "offset"}
            and _text(args["query"]) and len(args["query"]) <= 200
            and type(args["offset"]) is int and 0 <= args["offset"] <= MAX_OFFSET)


def valid_assignment_arguments(args):
    return (isinstance(args, dict) and set(args) == {"entity_token", "library_id", "material_id", "expected_change_id"}
            and all(_text(args[key]) for key in ("entity_token", "library_id", "material_id"))
            and valid_preview_id(args["expected_change_id"]))


def search_materials(app, query, offset):
    normalized = " ".join(query.casefold().split())
    terms = normalized.split()
    matches = {}
    unreadable = 0
    for library in app.materialLibraries:
        try:
            name, library_id = library.name, library.id
            entries = library.materials
            if not _text(name) or not _text(library_id):
                raise ValueError("Material library identity unavailable.")
            for index in range(entries.count):
                try:
                    material = entries.item(index)
                    label = material.name
                    if not _text(label):
                        raise ValueError("Material name unavailable.")
                    folded = " ".join(label.casefold().split())
                    if all(term in folded for term in terms):
                        material_id = material.id
                        if not _text(material_id):
                            raise ValueError("Material ID unavailable.")
                        matches[(library_id, material_id)] = {
                            "library_id": library_id, "material_id": material_id, "library_name": name,
                            "material_name": label, "exact": folded == normalized,
                        }
                except READ_ERRORS:
                    unreadable += 1
        except READ_ERRORS:
            unreadable += 1
    ordered = sorted(matches.values(), key=lambda row: (not row["exact"], row["material_name"].casefold(),
                                                        row["library_name"].casefold(), row["library_id"], row["material_id"]))
    result = {"entries": [], "total": len(ordered), "unreadable": unreadable, "next_offset": MAX_OFFSET}
    budget = ResultBudget(result)
    for row in ordered[offset:offset + PAGE_SIZE]:
        if not budget.append(result["entries"], row):
            if not result["entries"]:
                raise InspectionError("The material entry exceeds the tool reply size.")
            break
    continuation = offset + len(result["entries"])
    result["next_offset"] = continuation if continuation < len(ordered) else None
    return result


def _body_scope(design, token):
    from adsk.fusion import BRepBody

    selected = BRepBody.cast(resolve_entity(design, token))
    if not selected or not selected.isValid or selected.isTransient or not selected.isSolid:
        raise ValueError("Choose an exact, persistent solid body.")
    native = selected.nativeObject or selected
    owner = native.parentComponent
    if owner.parentDesign != design:
        raise ValueError("Open the source design to assign material to this linked body.")
    if not native.isValid or native not in list(owner.bRepBodies):
        raise ValueError("Fusion could not verify the editable body definition.")
    root = design.rootComponent
    occurrences = [] if owner == root else list(root.allOccurrencesByComponent(owner))
    placements = {}
    for occurrence in occurrences:
        path = occurrence.fullPathName
        if not occurrence.isValid or occurrence.component != owner or not _text(path) or path in placements:
            raise ValueError("Fusion could not verify all placements of this body.")
        placements[path] = occurrence
    context = selected.assemblyContext
    if (owner != root and not placements
            or context is not None and placements.get(context.fullPathName) != context):
        raise ValueError("Fusion could not verify the body in this assembly context.")
    return native, placements


def _mass_kg(body):
    from adsk.fusion import CalculationAccuracy

    mass = float(body.getPhysicalProperties(CalculationAccuracy.MediumCalculationAccuracy).mass)
    if not math.isfinite(mass) or mass < 0:
        raise ValueError("Fusion did not return a valid body mass.")
    return mass


def _check_writable(app, doc):
    require_context(doc, app.userInterface, action="assigning a material")
    if doc.isSaved and (not doc.dataFile or doc.dataFile.isReadOnly):
        raise ValueError("The design is read-only or unavailable.")


def _material_signature(material):
    # Fusion can keep a library ID and display name on an edited local copy.
    properties = []
    for prop in material.materialProperties:
        if not prop.id.startswith(("structural_", "thermal_")):
            continue
        value = prop.value
        if type(value) not in (str, bool, int, float) or type(value) is float and not math.isfinite(value):
            raise ValueError("Fusion could not verify a physical material property.")
        properties.append((prop.id, value))
    if not properties:
        raise ValueError("Fusion did not expose the material's physical properties.")
    return material.id, material.name, tuple(sorted(properties, key=lambda item: item[0]))


def assign_material(app, doc, document_id, args, previews):
    try:
        design = doc.design
        selected_token = args["entity_token"]
        native, placements = _body_scope(design, selected_token)
        library = app.materialLibraries.itemById(args["library_id"])
        if not library or library.id != args["library_id"]:
            raise ValueError("The discovered material library is unavailable.")
        choice = library.materials.itemById(args["material_id"])
        if not choice or not choice.isValid or choice.id != args["material_id"]:
            raise ValueError("The discovered material is unavailable.")
        old = native.material
        revision, original_volume = native.revisionId, native.volume
        if not old or not all(_text(value) for value in (old.id, old.name, choice.name, native.name, library.name, revision)):
            raise ValueError("Fusion could not verify the body and material identities.")
        if not math.isfinite(original_volume) or original_volume <= 0:
            raise ValueError("Fusion did not return a valid solid-body volume.")
        old_material = _material_signature(old)
        requested_material = _material_signature(choice)
        paths = sorted(placements)
        scope = {None: native, **placements}
        signature = (document_id, revision, old_material, library.id, requested_material, tuple(paths))
        before_mass = _mass_kg(native)
        result = {"status": "already_assigned" if old_material == requested_material else "preview",
                  "document_name": doc.name, "body_name": native.name, "previous_material_name": old.name,
                  "material_name": choice.name, "library_name": library.name, "library_id": library.id,
                  "material_id": choice.id, "affected_placements": paths, "previous_mass_kg": before_mass,
                  "mass_kg": before_mass, "change_id": None}
        if json_size(result) + 128 > MAX_BYTES:
            raise ValueError("There are too many affected placements to preview the complete assignment.")
        expected = args["expected_change_id"]
        if expected is None:
            if result["status"] == "preview":
                result["change_id"] = previews.remember(signature, design, scope)
            return result
        if result["status"] != "preview" or not previews.matches(expected, signature, design, scope):
            raise ValueError("The body, material, or affected placements changed. Preview the assignment again.")
        _check_writable(app, doc)
    except Exception as exc:
        raise InspectionError(f"{NOT_STARTED}: {exc}") from exc

    event("material_assignment.write", placement_count=len(paths))
    previews.discard(expected)
    native.material = choice

    _check_writable(app, doc)
    updated, observed = _body_scope(design, selected_token)
    if (updated != native or observed.keys() != placements.keys()
            or any(observed[path] != placement for path, placement in placements.items())
            or not math.isclose(updated.volume, original_volume, rel_tol=1e-8, abs_tol=1e-9)):
        raise RuntimeError("Fusion could not verify the original body and its placements after assignment.")
    if _material_signature(updated.material) != requested_material:
        raise RuntimeError("Fusion did not confirm the exact material on the body definition.")
    for occurrence in observed.values():
        body = updated.createForAssemblyContext(occurrence)
        if (not body or not body.isValid or body.nativeObject != updated or body.assemblyContext != occurrence
                or body.material.id != result["material_id"] or body.material.name != result["material_name"]):
            raise RuntimeError("Fusion did not confirm the exact material on all affected placements.")
    result.update(status="assigned", mass_kg=_mass_kg(updated), change_id=expected)
    event("material_assignment.verify", placement_count=len(paths))
    return result

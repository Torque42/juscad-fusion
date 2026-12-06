"""Reversibly remove one independently placed occurrence from an open design."""

import json
import math
import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import chain
from uuid import uuid4

from .diagnostics import event
from .inspection import READ_ERRORS, InspectionError, resolve_entity, xyz
from .replacement import check_independent, pose, same_pose
from .select_entities import entities


TAG_GROUP = "JusCAD"
TAG_NAME = "componentSuppressionV1"
NOT_STARTED = "Component suppression did not start"
ROLLED_BACK = "Component suppression was rolled back"
OCCURRENCE_TYPE = "adsk::fusion::Occurrence"
SUPPRESSION_ID = re.compile("[0-9a-f]{32}")


def valid_arguments(arguments):
    if not isinstance(arguments, dict) or type(arguments.get("suppressed")) is not bool:
        return False
    if set(arguments) == {"entity_token", "suppressed"}:
        token = arguments["entity_token"]
        return isinstance(token, str) and bool(token.strip())
    if set(arguments) == {"suppression_id", "suppressed"}:
        identifier = arguments["suppression_id"]
        return isinstance(identifier, str) and SUPPRESSION_ID.fullmatch(identifier) is not None
    return False


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing Fusion occurrence identity")
    return value


def _tags(root):
    for feature in root.features.removeFeatures:
        attribute = feature.attributes.itemByName(TAG_GROUP, TAG_NAME)
        if attribute is None:
            continue
        try:
            data = json.loads(attribute.value)
            if set(data) != {"id", "token", "path"} or not SUPPRESSION_ID.fullmatch(data["id"]):
                raise ValueError("Invalid suppression tag")
            _text(data["token"])
            _text(data["path"])
        except (*READ_ERRORS, KeyError):
            data = None
        yield feature, data


def suppressed_occurrences(design, scope):
    rows, unavailable = [], 0
    try:
        tags = list(_tags(design.rootComponent))
        counts = Counter(data["id"] for _, data in tags if data is not None)
        for feature, data in tags:
            if data is None or counts[data["id"]] != 1:
                unavailable += 1
            elif not feature.isSuppressed and not feature.timelineObject.isRolledBack:
                if design.findEntityByToken(data["token"]):
                    unavailable += 1
                else:
                    rows.append({"path": data["path"], "ref": {**scope, "suppression_id": data["id"]}})
    except READ_ERRORS:
        # An incomplete scan cannot establish that the returned IDs are unique.
        return [], None
    return rows, unavailable


def _branch(occurrence, inventory):
    members = {}
    stack = [occurrence]
    while stack:
        item = stack.pop()
        path = _text(item.fullPathName)
        if inventory.get(path) != item or path in members:
            raise ValueError("The target branch does not match the assembly inventory")
        members[path] = item
        stack.extend(item.childOccurrences)
    return members


def _inventory(design):
    placements = {}
    for occurrence in design.rootComponent.allOccurrences:
        path = _text(occurrence.fullPathName)
        if path in placements:
            raise ValueError(f"Occurrence path {path} is ambiguous")
        placements[path] = occurrence
    return placements


def _body_geometry(bodies):
    shapes = []
    for body in bodies:
        bounds = body.preciseBoundingBox
        measures = (body.area, body.volume, *xyz(bounds.minPoint), *xyz(bounds.maxPoint))
        if not all(math.isfinite(value) for value in measures):
            raise ValueError("A body has unmeasurable geometry")
        shapes.append((body.name, body.isSolid, body.faces.count, body.edges.count, measures))
    return sorted(shapes)


def _verify_geometry(bodies, expected, label):
    actual = _body_geometry(bodies)
    if len(actual) != len(expected) or any(
            new[:4] != old[:4] or not all(math.isclose(a, b, rel_tol=1e-8, abs_tol=1e-8)
                                           for a, b in zip(new[4], old[4]))
            for old, new in zip(expected, actual)):
        raise SuppressionUnverified(f"Fusion changed body geometry in {label}")


def _placement_state(occurrence):
    return (occurrence.component.id, occurrence.isLightBulbOn, occurrence.isVisible,
            occurrence.isGrounded, occurrence.isGroundToParent)


def _snapshot(design, inventory):
    snapshot = {}
    for path, occurrence in inventory.items():
        token = _text(occurrence.entityToken)
        if resolve_entity(design, token) != occurrence:
            raise ValueError(f"Could not verify a distinct occurrence reference for {path}")
        snapshot[path] = (token, pose(occurrence), _placement_state(occurrence), _body_geometry(occurrence.bRepBodies))
    return snapshot


def _verify_inventory(design, actual, expected):
    if actual.keys() != expected.keys():
        raise SuppressionUnverified("Fusion changed an unexpected occurrence or did not change the target")
    for path, (token, matrix, state, bodies) in expected.items():
        occurrence = actual[path]
        if (resolve_entity(design, token) != occurrence or not same_pose(occurrence, matrix)
                or _placement_state(occurrence) != state):
            raise SuppressionUnverified(f"Could not verify occurrence state for {path}")
        _verify_geometry(occurrence.bRepBodies, bodies, path)


def _timeline_health(timeline, omit=None):
    from adsk.fusion import FeatureHealthStates as State, TimelineGroup

    def health(item):
        state = item.healthState
        diagnostic = item.errorOrWarningMessage if state in (
            State.WarningFeatureHealthState, State.ErrorFeatureHealthState) else ""
        return item.name, state, diagnostic

    rows = []
    for index, item in enumerate(timeline):
        if index == omit:
            continue
        if item.isGroup:
            group = TimelineGroup.cast(item)
            rows.append((item.name, tuple(health(group.item(i)) for i in range(group.count))))
        else:
            rows.append(health(item))
    return rows


def _verify_model(design, actual, placements, root_bodies, health, *, omit=None):
    _verify_inventory(design, actual, placements)
    _verify_geometry(design.rootComponent.bRepBodies, root_bodies, "the root component")
    observed = _timeline_health(design.timeline, omit)
    if len(observed) != len(health):
        raise SuppressionUnverified("Fusion changed the existing timeline entries")
    for old, new in zip(health, observed):
        if old != new:
            raise SuppressionUnverified(f"Fusion changed timeline health or state for {new[0]}")


def _top_level(root, occurrence):
    if (occurrence is None or occurrence.objectType != OCCURRENCE_TYPE
            or occurrence.assemblyContext is not None or occurrence not in list(root.occurrences)):
        raise ValueError("Choose one exact top-level occurrence in the open design")


def _check_projections(root, target, inventory, branch):
    path = target.fullPathName
    # Inspect native component sketches once per definition. Linked projections
    # expose their source in assembly context even in native internal sketches.
    components = {root.id: [root]}
    for placement in inventory.values():
        component = placement.component
        bucket = components.setdefault(component.id, [])
        if component not in bucket:
            bucket.append(component)
    target_definitions = [occ.component for occ in branch.values()]
    for component in chain.from_iterable(components.values()):
        for sketch in component.sketches:
            try:
                for entity in chain(sketch.sketchCurves, sketch.sketchPoints):
                    if not entity.isReference:
                        continue
                    source = entity.referencedEntity
                    if source is None:
                        if entity.isLinked:
                            raise ValueError("A linked projection source is unavailable")
                        continue
                    context = source if source.objectType == OCCURRENCE_TYPE else source.assemblyContext
                    if context is not None:
                        context_path = _text(context.fullPathName)
                        if branch.get(context_path) == context:
                            raise InspectionError(f"Sketch {sketch.name} has a linked projection from {path}")
                        if inventory.get(context_path) != context and context.component in target_definitions:
                            raise ValueError("The projection's occurrence context is ambiguous")
                    else:
                        source_component = _source_component(source)
                        if source_component != component and source_component in target_definitions:
                            raise ValueError("The projection source has no verifiable occurrence context")
            except READ_ERRORS as exc:
                raise ValueError(f"Could not verify linked projections in sketch {sketch.name}: {exc}") from exc


def _source_component(source):
    if hasattr(type(source), "parentSketch"):
        return source.parentSketch.parentComponent
    if hasattr(type(source), "body"):
        return source.body.parentComponent
    return getattr(source, "parentComponent", None)


def _find_tag(design, tags, args):
    if "suppression_id" in args:
        matches = [(feature, data) for feature, data in tags if data["id"] == args["suppression_id"]]
        if len(matches) != 1:
            raise ValueError("The suppression reference is stale or ambiguous. Read the design summary again")
        feature, data = matches[0]
        return feature, data, None

    token = args["entity_token"]
    found = design.findEntityByToken(token)
    if not found:
        # The issued token is absent while its placement is suppressed. Only use
        # it to find a candidate tag; rollback still verifies the native identity.
        matches = [(feature, data) for feature, data in tags if data["token"] == token]
        if len(matches) != 1:
            raise ValueError("The occurrence reference is stale or ambiguous. Read the design summary again")
        feature, data = matches[0]
        return feature, data, None
    if len(found) != 1:
        raise ValueError("The occurrence reference matches several entities")
    target, = found
    _top_level(design.rootComponent, target)
    matches = []
    for feature, data in tags:
        found = design.findEntityByToken(data["token"])
        if target in found:
            if len(found) != 1:
                raise ValueError("The occurrence recorded on a Remove feature is ambiguous")
            matches.append((feature, data))
    if len(matches) > 1:
        raise ValueError("Several JusCAD Remove features claim this occurrence")
    if matches:
        feature, data = matches[0]
        return feature, data, target
    return None, None, target


class SuppressionUnverified(RuntimeError):
    """Fusion may have changed the assembly and requires inspection."""


class SuppressionRolledBack(InspectionError):
    """The new Remove was discarded and the original assembly was verified."""


@contextmanager
def _recover_selection(doc, ui, expected):
    try:
        yield
    except Exception as edit_error:
        try:
            _verify_selection(doc, ui, expected())
        except Exception as selection_error:
            raise SuppressionUnverified(f"{edit_error}. {selection_error}") from edit_error
        raise
    else:
        _verify_selection(doc, ui, expected())


def _verify_remove(doc, ui, feature, metadata, baseline, selection):
    design = doc.design
    timeline = design.timeline
    marker = timeline.markerPosition
    was_active = doc.isActive
    entry = feature.timelineObject
    index = entry.index
    if index < 0:
        raise ValueError("Expand the Remove feature’s timeline group in Fusion and retry")
    try:
        if not entry.rollTo(True) or timeline.markerPosition != index:
            raise ValueError("Could not inspect the exact Remove feature")
        occurrence = feature.itemToRemove
        _top_level(design.rootComponent, occurrence)
        if resolve_entity(design, metadata["token"]) != occurrence:
            raise ValueError("The Remove feature no longer targets its recorded occurrence")
        return _text(occurrence.fullPathName), _text(occurrence.component.id)
    finally:
        try:
            with _recover_selection(doc, ui, lambda: selection):
                if timeline.markerPosition != marker and not timeline.moveToEnd():
                    raise RuntimeError("Fusion could not return to the end of the timeline")
                if timeline.markerPosition != marker or doc.isActive != was_active:
                    raise RuntimeError("Fusion changed the edit context during preflight")
                _verify_model(design, _inventory(design), *baseline)
        except Exception as exc:
            raise SuppressionUnverified(f"Fusion could not verify recovery from timeline inspection. {exc}") from exc


@dataclass
class SelectedEntity:
    entity: object
    token: str | None


def _capture_selection(doc, ui):
    if not doc.isActive:
        return None
    selection = []
    design = doc.design
    for entity in entities(ui.activeSelections):
        token = None
        try:
            candidate = _text(entity.entityToken)
            if resolve_entity(design, candidate) == entity:
                token = candidate
        except (InspectionError, *READ_ERRORS):
            # Some transient selections have no document-scoped reference.
            pass
        selection.append(SelectedEntity(entity, token))
    return selection


def _surviving_selection(selection, target_branch):
    if selection is None:
        return None
    survivors = []
    for item in selection:
        entity = item.entity
        context = entity if entity.objectType == OCCURRENCE_TYPE else getattr(entity, "assemblyContext", None)
        if context is None or target_branch.get(context.fullPathName) != context:
            survivors.append(item)
    return survivors


def _verify_selection(doc, ui, selection):
    if selection is None:
        return
    if not doc.isActive or ui.activeCommand != "SelectCommand":
        raise SuppressionUnverified("Fusion changed the selection context")
    resolved = []
    design = doc.design
    for item in selection:
        if item.token is not None:
            try:
                item.entity = resolve_entity(design, item.token)
            except (InspectionError, *READ_ERRORS):
                # Do not guess when a previously verified token is stale or ambiguous.
                continue
        if item.entity not in resolved:
            resolved.append(item.entity)

    active = ui.activeSelections
    if entities(active) != resolved:
        active.clear()
        for entity in resolved:
            try:
                active.add(entity)
            except READ_ERRORS:
                # Recover the rest even when a selected item no longer exists.
                continue
    if len(resolved) != len(selection) or entities(active) != resolved:
        raise SuppressionUnverified("Fusion could not fully recover the selection from exact references")


def _verify_tag(root, feature, metadata):
    if [(f, data) for f, data in _tags(root) if data and data["id"] == metadata["id"]] != [(feature, metadata)]:
        raise RuntimeError("Could not read back the exact suppression tag")


def _add_remove(design, root, target, metadata, baseline, timeline_count):
    feature = root.features.removeFeatures.add(target)
    if feature is None:
        raise SuppressionUnverified("Fusion did not return the new reversible Remove feature")
    try:
        if not feature.attributes.add(TAG_GROUP, TAG_NAME, json.dumps(metadata)):
            raise RuntimeError("Fusion did not persist the suppression tag")
        _verify_tag(root, feature, metadata)
    except Exception as tag_error:
        try:
            deleted = feature.deleteMe()
            remaining = feature in list(root.features.removeFeatures)
        except Exception as delete_error:
            raise SuppressionUnverified(
                "Fusion could not verify deletion of the untagged Remove feature. It may still be in the timeline"
            ) from delete_error
        if remaining:
            raise SuppressionUnverified("The untagged Remove feature still exists in the timeline") from tag_error
        if not deleted:
            raise SuppressionUnverified(
                "Fusion refused to confirm deletion of the untagged Remove feature"
            ) from tag_error
        try:
            timeline = design.timeline
            if timeline.markerPosition != timeline_count or timeline.count != timeline_count:
                raise RuntimeError("The original timeline position could not be verified")
            _verify_model(design, _inventory(design), *baseline)
        except Exception as verify_error:
            raise SuppressionUnverified(
                f"Fusion deleted the untagged Remove feature, but could not verify the recovered design. {verify_error}"
            ) from verify_error
        raise SuppressionRolledBack(
            f"{ROLLED_BACK}: Fusion could not record the Remove. The new feature was deleted and the assembly was verified"
        ) from tag_error
    return feature


def set_component_suppression(doc, document_id, ui, args):
    from adsk.fusion import DesignTypes, FeatureHealthStates as State

    desired = args["suppressed"]
    try:
        design = doc.design
        root = design.rootComponent
        timeline = design.timeline
        if design.designType != DesignTypes.ParametricDesignType:
            raise ValueError("Reversible component suppression requires a parametric design")
        if doc.isSaved and (doc.dataFile is None or doc.dataFile.isReadOnly):
            raise ValueError("The design is read-only")
        timeline_count = timeline.count
        if timeline.markerPosition != timeline_count:
            raise ValueError("Move the timeline marker to the end before changing component suppression")
        edit_object = design.activeEditObject
        if design.activeOccurrence is not None or (edit_object is not None and edit_object != root):
            raise ValueError("Finish editing and activate the root component first")
        if design.snapshots.hasPendingSnapshot:
            raise ValueError("Capture or revert the pending component positions first")
        tags = list(_tags(root))
        if any(data is None for _, data in tags) or len({data["id"] for _, data in tags}) != len(tags):
            raise ValueError("JusCAD Remove feature tags are unreadable or duplicated")
        feature, metadata, target = _find_tag(design, tags, args)
        inventory = _inventory(design)
        before = _snapshot(design, inventory)
        root_bodies = _body_geometry(root.bRepBodies)
        baseline = (before, root_bodies, _timeline_health(timeline))
        selection = _capture_selection(doc, ui)
        was_suppressed = feature is not None and not feature.isSuppressed
        if feature is not None:
            path, component_id = _verify_remove(doc, ui, feature, metadata, baseline, selection)
            if was_suppressed:
                if design.findEntityByToken(metadata["token"]) or path in before:
                    raise ValueError("The supposedly suppressed occurrence is present or its path was reused")
            else:
                target = resolve_entity(design, metadata["token"])
                _top_level(root, target)
                path = _text(target.fullPathName)
        else:
            path = _text(target.fullPathName)
        active_branch = {}
        if not was_suppressed:
            # Timeline rollback can invalidate wrappers even when the restored
            # inventory matches. Bind any post-rollback selection and branch afresh.
            inventory = _inventory(design)
            active_branch = _branch(target, inventory)
            check_independent(root, target)
            _check_projections(root, target, inventory, active_branch)
        siblings = {key: state for key, state in before.items() if key not in active_branch}
        survivors = _surviving_selection(selection, active_branch) if desired else selection
        if feature is None and desired:
            metadata = {"id": uuid4().hex, "token": args["entity_token"], "path": path}
        edited_index = feature.timelineObject.index if feature is not None else None
        health = [row for index, row in enumerate(baseline[2]) if index != edited_index]
    except SuppressionUnverified:
        raise
    except Exception as exc:
        raise InspectionError(f"{NOT_STARTED}: {exc}") from exc

    changed = was_suppressed != desired
    if changed:
        def expected_selection():
            if selection is None or len(survivors) == len(selection):
                return selection
            try:
                return selection if design.findEntityByToken(metadata["token"]) else survivors
            except READ_ERRORS:
                # Even if the target's identity cannot be read, preserve known survivors.
                return survivors

        event("suppression.write", desired=desired, existing_feature=feature is not None)
        with _recover_selection(doc, ui, expected_selection):
            if feature is None:
                feature = _add_remove(design, root, target, metadata, baseline, timeline_count)
            else:
                feature.isSuppressed = not desired
                if desired and metadata["path"] != path:
                    # Re-suppressing after a rename updates the summary label only.
                    metadata = {**metadata, "path": path}
                    feature.attributes.itemByName(TAG_GROUP, TAG_NAME).value = json.dumps(metadata)
                _verify_tag(root, feature, metadata)
            if not design.computeAll():
                raise SuppressionUnverified("Fusion could not recompute after the component edit")
            if timeline.markerPosition != timeline.count:
                raise SuppressionUnverified("Fusion did not finish at the end of the timeline")
            expected_health = State.HealthyFeatureHealthState if desired else State.SuppressedFeatureHealthState
            if feature.isSuppressed == desired or feature.healthState != expected_health:
                raise SuppressionUnverified("The reversible Remove did not reach its requested state")

            actual = _inventory(design)
            if desired:
                if design.findEntityByToken(metadata["token"]):
                    raise SuppressionUnverified("The suppressed occurrence still resolves in the design")
            else:
                # The roll verified the Remove's subject. The restored subject's
                # geometry comes from the current timeline, including later edits.
                restored = resolve_entity(design, metadata["token"])
                _top_level(root, restored)
                if restored.component.id != component_id:
                    raise SuppressionUnverified("Fusion restored a different component definition")
                path = _text(restored.fullPathName)
                for member in _branch(restored, actual):
                    actual.pop(member)
            event("suppression.verify", siblings=len(siblings))
            _verify_model(design, actual, siblings, root_bodies, health, omit=feature.timelineObject.index)

    ref = ({"document_id": document_id, "suppression_id": metadata["id"]} if metadata is not None else
           {"document_id": document_id, "entity_token": before[path][0]})
    return {"path": path, "suppressed": desired, "changed": changed, "ref": ref, "siblings_verified": len(siblings)}

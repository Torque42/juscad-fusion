"""Plan and verify an in-place update of an assembly-owned Fusion reference."""

import re
from collections import OrderedDict
from dataclasses import dataclass
from secrets import token_hex

from .diagnostics import event
from .inspection import InspectionError, READ_ERRORS, resolve_entity
from .replacement import pose, same_pose
from .result_budget import MAX_BYTES, ResultBudget, json_size


NOT_STARTED = "Component link update did not start"


def valid_update_id(value):
    return value is None or isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def valid_arguments(args):
    return (isinstance(args, dict) and set(args) == {"entity_token", "expected_update_id"}
            and isinstance(args["entity_token"], str) and bool(args["entity_token"].strip())
            and valid_update_id(args["expected_update_id"]))


class LinkUpdatePlans:
    def __init__(self):
        self.plans = OrderedDict()

    def matches(self, update_id, signature, design, placements):
        plan = self.plans.get(update_id)
        if plan is None or plan[0] != signature:
            return False
        try:
            return all(resolve_entity(design, token) == placements[path].occurrence
                       for path, token in plan[1].items())
        except InspectionError:
            return False

    def remember(self, signature, design, placements, affected):
        for update_id in reversed(self.plans):
            if self.matches(update_id, signature, design, placements):
                self.plans.move_to_end(update_id)
                return update_id
        update_id = token_hex(32)
        self.plans[update_id] = (signature, {path: placements[path].token for path in affected})
        if len(self.plans) > 64:
            self.plans.popitem(last=False)
        return update_id


@dataclass
class Placement:
    occurrence: object
    token: str
    transform: tuple
    reference: object = None
    variant: object = None
    source: object = None
    row_id: str | None = None
    link: tuple | None = None


def _placements(doc, design):
    """Walk the assembly's placements without entering externally owned definitions."""
    root = design.rootComponent
    pending = list(reversed(list(root.occurrences)))
    placements = {}
    local_components = [root]
    while pending:
        occurrence = pending.pop()
        name = occurrence.fullPathName
        token = occurrence.entityToken
        if not occurrence.isValid or not name or name in placements or not token or resolve_entity(design, token) != occurrence:
            raise ValueError("An assembly placement could not be identified uniquely.")
        item = Placement(occurrence, token, pose(occurrence))
        placements[name] = item
        if occurrence.isReferencedComponent:
            native = occurrence.nativeObject if occurrence.assemblyContext else occurrence
            item.reference = native.documentReference
            if not item.reference or item.reference.parentDocument != doc:
                raise ValueError(f"Fusion could not verify ownership of the link at {name}.")
            item.variant = item.reference.dataFile
            configured = native.isConfiguration
            item.source = native.configuredDataFile if configured else item.variant
            if not item.variant or not item.source or not all(
                    file.id and file.versionId for file in (item.source, item.variant)):
                raise ValueError(f"Fusion could not verify the linked version at {name}.")
            if configured:
                # The generated file retains the row ID even when Fusion's row getter
                # cannot fetch its table immediately after updating.
                item.row_id = item.variant.configurationRowId
                if not item.variant.isConfiguration or not item.row_id:
                    raise ValueError(f"Fusion could not verify the configuration at {name}.")
            item.link = (item.variant.id, item.variant.versionId, item.source.id, item.source.versionId, item.row_id)
        else:
            component = occurrence.component
            if component not in local_components:
                local_components.append(component)
            pending.extend(reversed(list(occurrence.childOccurrences)))
    return placements, local_components


def _health_labels():
    from adsk.fusion import FeatureHealthStates as State

    return {State.HealthyFeatureHealthState: "healthy", State.WarningFeatureHealthState: "warning",
            State.ErrorFeatureHealthState: "error", State.SuppressedFeatureHealthState: "suppressed",
            State.RolledBackFeatureHealthState: "rolled_back"}


def _health(item, labels):
    label = labels.get(item.healthState)
    if label is None:
        raise ValueError("Fusion could not read the health of an assembly feature.")
    message = (item.errorOrWarningMessage or "") if label in ("warning", "error") else ""
    return label, message


def _joint_inventory(design, components):
    labels = _health_labels()
    records = []
    for component in components:
        for kind, joints in (("standard", component.joints), ("as-built", component.asBuiltJoints)):
            for joint in joints:
                health = joint if hasattr(joint, "healthState") else joint.timelineObject
                if not joint.isValid or resolve_entity(design, joint.entityToken) != joint:
                    raise ValueError("An assembly joint could not be verified.")
                level, message = _health(health, labels)
                records.append((joint, joint.entityToken, f"{component.name} / {joint.name} ({kind})",
                                level, message))
    return records


def _joint_issues(design, before, after):
    current = {record[1]: record for record in after}
    if len(before) != len(after) or len(current) != len(after):
        raise RuntimeError("The assembly joint inventory changed after updating the link.")
    issues = []
    for _, token, name, level, message in before:
        observed = current.get(token)
        if observed is None:
            # Fusion can emit a different token for the same surviving entity.
            joint = resolve_entity(design, token)
            observed = next((row for row in current.values() if row[0] == joint), None)
        if observed is None:
            raise RuntimeError("An assembly joint could not be identified after updating the link.")
        _, actual_token, _, actual_level, actual_message = observed
        del current[actual_token]
        if actual_level in ("warning", "error") and (actual_level, actual_message) != (level, message):
            if level == "error" and actual_level == "warning":
                continue
            issues.append({"feature": name, "severity": actual_level, "message": actual_message[:500]})
        elif actual_level != level and actual_level in ("suppressed", "rolled_back"):
            raise RuntimeError("The state of an existing assembly joint changed.")
    return issues


def _timeline_health(design, joints):
    from adsk.fusion import TimelineGroup

    labels = _health_labels()
    issues = {}

    def scan(items, path=()):
        for index, item in enumerate(items):
            if item.isGroup:
                group = TimelineGroup.cast(item)
                scan((group.item(i) for i in range(group.count)), (*path, index))
                continue
            health = _health(item, labels)
            if health[0] in ("warning", "error"):
                entity = item.entity
                if entity is None or not any(entity == joint[0] for joint in joints):
                    issues[(*path, index, item.name)] = health

    scan(design.timeline)
    return issues


def _preview(doc, document_id, target, before):
    from adsk.fusion import ConfigurationTopTable

    latest = target.source.latestVersion
    old_version = target.source.versionNumber
    if (not latest or latest.id != target.source.id or not latest.versionId or not latest.isComplete
            or type(old_version) is not int or old_version < 1
            or type(latest.versionNumber) is not int or latest.versionNumber < old_version):
        raise ValueError("Fusion could not verify the fully processed latest source version.")
    is_current = latest.versionId == target.source.versionId
    if (latest.versionNumber == old_version) != is_current:
        raise ValueError("Fusion reported inconsistent source versions.")
    configuration = None
    row = None
    if target.row_id:
        try:
            table = ConfigurationTopTable.cast(latest.configurationTable)
            if table is None:
                raise ValueError("No configuration table was available.")
            row = table.rows.itemById(target.row_id)
            configuration = row.name if row and row.id == target.row_id else None
        except READ_ERRORS as exc:
            raise ValueError("Fusion could not read the latest saved configuration table. Retry when it is available.") from exc
        if not configuration:
            raise ValueError("The current configuration row is absent or unreadable in the latest version.")
    affected = []
    for path, placement in before.items():
        if placement.reference is None:
            continue
        same_variant = placement.variant.id == target.variant.id
        same_source_row = (placement.source.id, placement.row_id) == (target.source.id, target.row_id)
        if same_variant or same_source_row:
            if placement.link != target.link:
                raise ValueError("Matching placements disagree about the shared reference or current version.")
            affected.append(path)
    affected.sort()
    signature = (document_id, target.link, latest.versionId, tuple(affected))
    result = {"status": "already_current" if is_current else "preview",
              "document_name": doc.name, "source_name": latest.name, "configuration": configuration,
              "from_version": old_version, "to_version": latest.versionNumber,
              "affected_placements": affected, "update_id": None}
    if json_size(result) + 224 > MAX_BYTES:
        raise ValueError("The full set of affected placements is too large to confirm together.")
    return latest, row, result, signature


def _configured_version(app, assembly, row, source_id, source_version_id, variant_id):
    from adsk.core import DocumentTypes, Matrix3D
    from adsk.fusion import DesignIntentTypes, FusionDocument

    # A configuration row has its own version history. Inserting the exact
    # row in a disposable design resolves its generated file in Fusion.
    scratch = app.documents.add(DocumentTypes.FusionDesignDocumentType)
    if not scratch:
        raise ValueError("Fusion could not create a temporary configuration tab.")
    try:
        scratch.name = "JusCAD – Resolve Configuration"
        design = FusionDocument.cast(scratch).design
        design.designIntent = DesignIntentTypes.HybridDesignIntentType
        occurrence = design.rootComponent.occurrences.addFromConfiguration(row, Matrix3D.create())
        variant = occurrence.documentReference.dataFile
        source = occurrence.configuredDataFile
        if (not occurrence.isConfiguration or not variant.isConfiguration or variant.configurationRowId != row.id
                or variant.id != variant_id or not variant.versionId or not variant.isComplete
                or type(variant.versionNumber) is not int or variant.versionNumber < 1
                or source.id != source_id or source.versionId != source_version_id):
            raise ValueError("Fusion could not resolve the exact generated configuration for the approved source version.")
        return variant.versionId, variant.versionNumber
    finally:
        if not scratch.close(False) or scratch.isValid:
            raise ValueError("Fusion could not close the temporary configuration tab. Close it before retrying.")
        if app.activeDocument != assembly:
            raise ValueError("Return to the target assembly in Fusion before retrying.")


def _verified_placements(doc, design, before, result, source_id, version_id, variant_version_id):
    after, components = _placements(doc, design)
    if len(before) != len(after):
        raise RuntimeError("The assembly placement inventory changed after updating the link.")
    affected = set(result["affected_placements"])
    moved = []
    for path, old in before.items():
        current = resolve_entity(design, old.token)
        actual = after.pop(current.fullPathName, None)
        if actual is None or actual.occurrence != current:
            raise RuntimeError("An assembly placement could not be identified after updating the link.")
        if path in affected:
            if (actual.reference is None or actual.source.id != source_id or actual.source.versionId != version_id
                    or actual.source.versionNumber != result["to_version"] or actual.row_id != old.row_id
                    or actual.link[:2] != (old.link[0], variant_version_id)):
                raise RuntimeError("An affected placement did not reach the expected version and configuration.")
        elif old.link != actual.link:
            raise RuntimeError("A reference outside the confirmed set changed.")
        if not same_pose(current, old.transform):
            moved.append(current.fullPathName)
    return moved, components


def _check_write_context(app, doc):
    if app.activeDocument != doc:
        raise ValueError("Activate the target assembly in Fusion before updating its link.")
    command = app.userInterface.activeCommand
    if command != "SelectCommand":
        raise ValueError(f"finish Fusion command {command}")
    if doc.isSaved and (not doc.dataFile or doc.dataFile.isReadOnly):
        raise ValueError("The target assembly is read-only or unavailable.")


def update_component_link(app, doc, document_id, args, plans):
    try:
        if app.isOffLine is not False:
            raise ValueError("Connect Fusion to verify the latest saved source version.")
        design = doc.design
        target = resolve_entity(design, args["entity_token"])
        if not target.isValid or target not in list(design.rootComponent.occurrences) or not target.isReferencedComponent:
            raise ValueError("Choose a top-level linked occurrence owned by this assembly.")
        before, components = _placements(doc, design)
        target_placement = before[target.fullPathName]
        latest, row, result, signature = _preview(doc, document_id, target_placement, before)
        source_id, version_id = latest.id, latest.versionId
        expected = args["expected_update_id"]
        if expected is None:
            if result["status"] == "preview":
                result["update_id"] = plans.remember(signature, design, before, result["affected_placements"])
            return result
        if result["status"] != "preview" or not plans.matches(expected, signature, design, before):
            raise ValueError("The reference, latest version, or affected placements changed. Preview again before updating.")
        _check_write_context(app, doc)
        variant_version_id, variant_version = version_id, result["to_version"]
        if row is not None:
            event("component_link_update.resolve_configuration")
            variant_version_id, variant_version = _configured_version(
                app, doc, row, source_id, version_id, target_placement.link[0])
            before, components = _placements(doc, design)
            target_placement = before[resolve_entity(design, args["entity_token"]).fullPathName]
            _, _, result, observed = _preview(doc, document_id, target_placement, before)
            if observed != signature or not plans.matches(expected, observed, design, before):
                raise ValueError("The reference, latest version, or affected placements changed. Preview again before updating.")
        result["update_id"] = expected
        joints_before = _joint_inventory(design, components)
        timeline_before = _timeline_health(design, joints_before)
        _check_write_context(app, doc)
    except Exception as exc:
        raise InspectionError(f"{NOT_STARTED}: {exc}") from exc

    event("component_link_update.write", affected_count=len(result["affected_placements"]))
    target_placement.reference.version = variant_version
    computed = design.computeAll()
    moved, components = _verified_placements(doc, design, before, result, source_id, version_id, variant_version_id)
    joints_after = _joint_inventory(design, components)
    issues = _joint_issues(design, joints_before, joints_after)
    for key, (level, message) in _timeline_health(design, joints_after).items():
        old = timeline_before.get(key)
        if old != (level, message) and not (old and old[0] == "error" and level == "warning"):
            issues.append({"feature": key[-1][:500], "severity": level, "message": message[:500]})
    requires_inspection = not computed or any(issue["severity"] == "error" for issue in issues)
    issues.sort(key=lambda item: item["severity"] != "error")
    result.update(status="inspection_required" if requires_inspection else "updated",
                  recompute_verified=bool(computed),
                  moved_placements=[], omitted_moved_placements=len(moved),
                  issues=[], omitted_issues=len(issues))
    budget = ResultBudget(result)
    for issue in issues:
        if not budget.append(result["issues"], issue, "omitted_issues"):
            break
    for path in moved:
        if not budget.append(result["moved_placements"], path, "omitted_moved_placements"):
            break
    event("component_link_update.verify", moved_count=len(moved), issue_count=len(issues), computed=bool(computed))
    return result

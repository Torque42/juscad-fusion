"""Observe joint health, suppression and endpoint placements in an open design."""

from .inspection import READ_ERRORS, exact_entity_ref
from .joints import placed_endpoint, read
from .selection import optional_text


def geometry_owner(entity):
    if entity is None or not entity.isValid or getattr(entity, "assemblyContext", None) is not None:
        return None
    parent = getattr(entity, "parentComponent", None)
    if parent is not None:
        return parent
    for attribute in ("body", "parentSketch", "parent"):
        parent = getattr(entity, attribute, None)
        if parent is not None:
            return getattr(parent, "parentComponent", parent)
    return None


def joint_endpoint(joint, source, end, placement, root, design, document_id, *, placed_joint=None, include_ref=True):
    def row(state, path=None, ref=None):
        return {"state": state, "path": path, "ref": ref}

    try:
        endpoint = getattr(joint, "occurrence" + end)
        if endpoint is not None:
            if not endpoint.isValid:
                return row("unreadable")
            if (placement is not None and placed_joint is not None
                    and read(lambda: endpoint.component == placement.component) is True
                    and getattr(placed_joint, "occurrence" + end) == placement):
                # A definition can return the first copy of its own component.
                # Only use the proxy getter to corroborate an owning endpoint.
                endpoint = placement
            else:
                endpoint = placed_endpoint(endpoint, placement)
            if endpoint is None:
                return row("missing")
            path = endpoint.fullPathName
            if not isinstance(path, str) or not path.strip():
                return row("unreadable")
            return row("occurrence", path, exact_entity_ref(design, document_id, endpoint) if include_ref else None)

        # An as-built joint can connect to its root or parent without an
        # occurrence. Its geometry describes the joint, not an individual end.
        if source == "as_built":
            return row("ambiguous")

        # A standard joint can connect to the owning component's geometry,
        # which has no occurrence within that component. Require live geometry
        # evidence so a null endpoint on a broken joint is not treated as ground.
        geometry = getattr(joint, "geometryOrOrigin" + end)
        owner = geometry_owner(geometry)
        if owner is None and geometry is not None and geometry.isValid:
            for attribute in ("entityOne", "entityTwo", "planeOne", "planeTwo"):
                owner = geometry_owner(getattr(geometry, attribute, None))
                if owner is not None:
                    break
        if owner is not None:
            if placement is None and owner == root:
                return row("root")
            if placement is not None and owner == placement.component:
                path = optional_text(placement, "fullPathName")
                if path is None or not path.strip():
                    return row("unreadable")
                return row("occurrence", path, exact_entity_ref(design, document_id, placement) if include_ref else None)
        return row("missing")
    except READ_ERRORS:
        return row("unreadable")


def joint_readings(root):
    for source, attribute in (("standard", "allJoints"), ("as_built", "allAsBuiltJoints")):
        try:
            joints = getattr(root, attribute)
            count = len(joints)
        except READ_ERRORS:
            yield source, None, None
            continue
        for index in range(count):
            yield source, index, read(lambda: joints[index])


def joint_findings(doc, document_id, checks):
    from adsk.fusion import FeatureHealthStates as State

    labels = {State.HealthyFeatureHealthState: "healthy", State.WarningFeatureHealthState: "warning",
              State.ErrorFeatureHealthState: "error", State.SuppressedFeatureHealthState: "suppressed",
              State.RolledBackFeatureHealthState: "rolled_back"}
    reports = {check: {"checked_joints": 0, "findings": [], "issues": []} for check in checks}
    design = read(lambda: doc.design)
    root = read(lambda: design.rootComponent)
    for source, index, joint in joint_readings(root):
        identity = {"source": source, "index": index}
        if read(lambda: joint.isValid) is not True:
            for report in reports.values():
                report["issues"].append({**identity, "reason": "inventory_unavailable" if index is None else "joint_unavailable"})
            continue

        suppressed = read(lambda: joint.isSuppressed)
        health_report = reports.get("joint_health")
        suppressed_report = reports.get("suppressed_joints")
        if suppressed_report is not None:
            if type(suppressed) is bool:
                suppressed_report["checked_joints"] += 1
            else:
                suppressed_report["issues"].append({**identity, "reason": "suppression_unavailable"})

        health = None
        health_entity = joint
        if health_report is not None and suppressed is not True:
            health = labels.get(read(lambda: health_entity.healthState), "unknown")
            if health == "unknown":
                # Fusion exposes as-built joint health through the timeline
                # item on versions without native health on AsBuiltJoint.
                health_entity = read(lambda: joint.timelineObject)
                health = labels.get(read(lambda: health_entity.healthState), "unknown")
            if health == "unknown":
                health_report["issues"].append({**identity, "reason": "health_unavailable"})
            if type(suppressed) is not bool and health not in ("suppressed", "rolled_back"):
                health_report["issues"].append({**identity, "reason": "suppression_unavailable"})
        check_health = health is not None and health not in ("suppressed", "rolled_back")
        report_suppressed = suppressed is True and suppressed_report is not None
        if not (check_health or report_suppressed):
            continue

        name = read(lambda: optional_text(joint, "name"))
        placement_path, endpoints = None, None
        path_unavailable = False
        try:
            placement = joint.assemblyContext
            if placement is not None:
                placement_path = read(lambda: optional_text(placement, "fullPathName"))
                if placement_path is None or not placement_path.strip():
                    placement_path = None
                    path_unavailable = True
            definition = joint.nativeObject if placement is not None else joint
            endpoints = [joint_endpoint(definition, source, end, placement, root, design, document_id, placed_joint=joint)
                         for end in ("One", "Two")]
        except READ_ERRORS:
            pass
        if endpoints is None:
            endpoints = [{"state": "unreadable", "path": None, "ref": None} for _ in range(2)]

        affected = any(endpoint["state"] not in ("root", "occurrence") for endpoint in endpoints)
        if check_health and health != "unknown" and type(suppressed) is bool:
            health_report["checked_joints"] += 1
        for report, include in ((health_report, check_health), (suppressed_report, report_suppressed)):
            if not include:
                continue
            if path_unavailable:
                report["issues"].append({**identity, "reason": "joint_path_unavailable"})
            for end, endpoint in enumerate(endpoints, 1):
                state = endpoint["state"]
                if state in ("unreadable", "ambiguous"):
                    report["issues"].append({**identity, "reason": f"endpoint_{state}", "endpoint": end})
        report_health = check_health and (health in ("warning", "error") or affected)
        if not (report_health or report_suppressed):
            continue

        ref = exact_entity_ref(design, document_id, joint)
        evidence = {**identity, "name": name, "assembly_path": placement_path, "ref": ref, "endpoints": endpoints}
        for report, include in ((health_report, report_health), (suppressed_report, report_suppressed)):
            if not include:
                continue
            if ref is None:
                report["issues"].append({**identity, "reason": "joint_reference_unavailable"})
            if name is None:
                report["issues"].append({**identity, "reason": "joint_name_unavailable"})
            for end, endpoint in enumerate(endpoints, 1):
                if endpoint["state"] == "occurrence" and endpoint["ref"] is None:
                    report["issues"].append({**identity, "reason": "endpoint_reference_unavailable", "endpoint": end})

        if report_health:
            diagnostic = read(lambda: optional_text(health_entity, "errorOrWarningMessage")) if health in ("warning", "error") else None
            if health in ("warning", "error") and diagnostic is None:
                health_report["issues"].append({**identity, "reason": "diagnostic_unavailable"})
            truncated = diagnostic is not None and len(diagnostic) > 1024
            health_report["findings"].append({**evidence, "fusion_health": health,
                                              "diagnostic": diagnostic[:1024] if truncated else diagnostic,
                                              "diagnostic_truncated": truncated,
                                              "severity": "error" if health == "error" else "warning"})
        if report_suppressed:
            suppressed_report["findings"].append({**evidence, "severity": "info"})
    return reports

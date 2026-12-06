"""Find connected sets of placed components without a verified path to ground."""

from .assembly_joints import geometry_owner, joint_endpoint, joint_readings
from .inspection import READ_ERRORS, exact_entity_ref
from .joints import placed_endpoint, read
from .selection import optional_text


UNKNOWN_NODE = object()
RELATIONSHIP_TYPES = {
    "allAssemblyConstraintSets": "assembly_constraint_set",
    "allAssemblyConstraints": "assembly_constraint",
    "allTangentRelationships": "tangent_relationship",
}


def occurrence_path(occurrence):
    if occurrence is None or not occurrence.isValid:
        raise ValueError("Occurrence identity unavailable")
    path = occurrence.fullPathName
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Occurrence identity unavailable")
    return path


class GroundingGraph:
    def __init__(self, design, document_id):
        self.design = design
        self.root = read(lambda: design.rootComponent)
        self.document_id = document_id
        self.occurrences = {}
        self.adjacent = {None: set()}  # None represents the fixed design root.
        self.issues = []
        self.uncertain_edges = []
        self.global_uncertainty = False

    def issue(self, reason, *, path=None, nodes=None, **details):
        self.issues.append({"reason": reason, "path": path, **details})
        if nodes is None:
            self.global_uncertainty = True
        else:
            self.uncertain_edges.append(nodes)

    def relationship_issue(self, reason, kind, relationship, nodes=()):
        paths = list(dict.fromkeys(node for node in nodes if isinstance(node, str)))
        verified_scope = bool(nodes) and UNKNOWN_NODE not in nodes
        details = {"relationship_type": kind}
        name = read(lambda: optional_text(relationship, "name"))
        if name and name.strip():
            details["relationship_name"] = name
        if paths:
            details["known_placement_paths"] = paths
        self.issue(reason, path=paths[0] if paths and verified_scope else None,
                   nodes=nodes if verified_scope else None, **details)

    @staticmethod
    def observe_node(get):
        try:
            return get()
        except READ_ERRORS:
            return UNKNOWN_NODE

    def link(self, first, second):
        self.adjacent[first].add(second)
        self.adjacent[second].add(first)

    def register_occurrences(self):
        placements = read(lambda: tuple(self.root.allOccurrences))
        if placements is None:
            self.issue("occurrence_inventory_unavailable")
            return
        ambiguous_paths = set()
        for occurrence in placements:
            path = read(lambda: occurrence_path(occurrence))
            if path is None or path in ambiguous_paths:
                self.issue("occurrence_identity_unavailable", path=path)
                continue
            if path in self.occurrences:
                self.issue("occurrence_identity_unavailable", path=path)
                ambiguous_paths.add(path)
                del self.occurrences[path]
                del self.adjacent[path]
                continue
            self.occurrences[path] = occurrence
            self.adjacent[path] = set()

    def read_grounding(self):
        for path, occurrence in self.occurrences.items():
            pinned = read(lambda: occurrence.isGrounded)
            to_parent = read(lambda: occurrence.isGroundToParent)
            if pinned is False and to_parent is False:
                continue
            try:
                parent = occurrence.assemblyContext
                parent_path = occurrence_path(parent) if parent is not None else None
                if parent_path not in self.adjacent:
                    raise ValueError("Parent missing from inventory")
            except READ_ERRORS:
                nodes = (path, None) if to_parent is False and "+" not in path else None
                self.issue("grounding_unavailable", path=path, nodes=nodes)
                continue
            if to_parent is True:
                self.link(path, parent_path)
            elif to_parent is not False:
                self.issue("grounding_unavailable", path=path, nodes=(path, parent_path))
            if pinned is not False:
                # A pin inside a referenced document can be local to that document.
                scope = read(lambda: self.linked_pin_scope(parent))
                if pinned is True and scope is not None and not scope:
                    self.link(path, None)
                    continue
                nodes = None if scope is None else (path, *scope, None)
                reason = "linked_pin_scope_unverified" if pinned is True else "grounding_unavailable"
                self.issue(reason, path=path, nodes=nodes)

    def linked_pin_scope(self, parent):
        ancestors = set()
        linked = False
        while parent is not None:
            path = occurrence_path(parent)
            if path in ancestors or path not in self.occurrences:
                raise ValueError("Pin scope unavailable")
            ancestors.add(path)
            linked |= parent.isReferencedComponent is not False
            parent = parent.assemblyContext
        return ancestors if linked else set()

    def read_joints(self, state):
        for source, _, joint in joint_readings(self.root):
            kind = f"{source}_joint"
            if read(lambda: joint.isValid) is not True:
                self.relationship_issue("joint_unavailable", kind, joint)
                continue
            suppressed = read(lambda: joint.isSuppressed)
            if suppressed is True:
                continue
            health = read(lambda: joint.healthState)
            if health is None:
                health = read(lambda: joint.timelineObject.healthState)
            if health in (state.SuppressedFeatureHealthState, state.RolledBackFeatureHealthState):
                continue
            try:
                placement = joint.assemblyContext
                definition = joint.nativeObject if placement is not None else joint
                ends = [joint_endpoint(definition, source, end, placement, self.root, self.design,
                                       self.document_id, placed_joint=joint, include_ref=False) for end in ("One", "Two")]
            except READ_ERRORS:
                self.relationship_issue("joint_endpoints_unavailable", kind, joint)
                continue
            nodes = [end["path"] if end["state"] in ("root", "occurrence") and end["path"] in self.adjacent
                     else UNKNOWN_NODE for end in ends]
            if UNKNOWN_NODE in nodes:
                self.relationship_issue("joint_endpoints_unavailable", kind, joint, nodes)
                continue
            if suppressed is not False or health != state.HealthyFeatureHealthState:
                self.relationship_issue("joint_connectivity_unverified", kind, joint, nodes)
                continue
            self.link(*nodes)

    def read_rigid_groups(self, state):
        groups = read(lambda: tuple(self.root.allRigidGroups))
        if groups is None:
            self.relationship_issue("rigid_group_unavailable", "rigid_group", None)
            return
        for group in groups:
            try:
                if not group.isValid:
                    raise ValueError("Invalid rigid group")
                suppressed = self.observe_node(lambda: group.isSuppressed)
                if suppressed is True:
                    continue
                health = read(lambda: group.timelineObject.healthState)
                if (suppressed is not UNKNOWN_NODE
                        and health in (state.SuppressedFeatureHealthState, state.RolledBackFeatureHealthState)):
                    continue
                placement = group.assemblyContext
                definition = group.nativeObject if placement is not None else group
                members = tuple(definition.occurrences)
                # Fusion emits a leading null for the root selected in the Rigid Group UI.
                root_member = (len(members) > 1 and members[0] is None and placement is None
                               and suppressed is False and health == state.HealthyFeatureHealthState
                               and read(lambda: group.parentComponent == self.root) is True)
                placed_members = members[1:] if root_member else members
                nodes = [self.observe_node(lambda: self.placement_node(member, placement))
                         for member in placed_members]
                if not nodes:
                    raise ValueError("Missing rigid group member")
                if root_member:
                    nodes.insert(0, None)
            except READ_ERRORS:
                self.relationship_issue("rigid_group_unavailable", "rigid_group", group)
                continue
            if UNKNOWN_NODE in nodes or suppressed is UNKNOWN_NODE:
                self.relationship_issue("rigid_group_unavailable", "rigid_group", group, [*nodes, UNKNOWN_NODE])
                continue
            if suppressed is not False or health != state.HealthyFeatureHealthState:
                self.relationship_issue("rigid_group_connectivity_unverified", "rigid_group", group, nodes)
                continue
            for other in nodes[1:]:
                self.link(nodes[0], other)

    def check_other_relationships(self, state):
        constraints_available = False
        sets = ()
        for attribute, kind in RELATIONSHIP_TYPES.items():
            try:
                collection = getattr(self.root, attribute)
            except AttributeError:
                if attribute != "allTangentRelationships":
                    continue
                collection = None
            except READ_ERRORS:
                collection = None
            if attribute != "allTangentRelationships":
                constraints_available = True
            relationships = read(lambda: tuple(collection))
            if relationships is None:
                self.relationship_issue("constraint_inventory_unavailable", kind, None)
                continue
            if attribute == "allAssemblyConstraintSets":
                sets = relationships
            for relation in relationships:
                if attribute == "allAssemblyConstraints" and sets:
                    if read(lambda: relation.parentAssemblyConstraintSet in sets) is True:
                        continue  # This exact placed set was already checked.
                if self.inactive(relation, state):
                    continue
                edges = read(lambda: self.other_relationship_edges(attribute, relation, state))
                if edges is None:
                    self.relationship_issue("unsupported_constraints", kind, relation)
                    continue
                for edge_kind, edge_relationship, nodes in edges:
                    self.relationship_issue("unsupported_constraints", edge_kind, edge_relationship, nodes)
        if not constraints_available:
            self.issue("constraint_inventory_unavailable")

    @staticmethod
    def inactive(relation, state):
        if read(lambda: relation.isSuppressed) is True:
            return True
        health = read(lambda: relation.healthState)
        if health is None:
            health = read(lambda: relation.timelineObject.healthState)
        return health in (state.SuppressedFeatureHealthState, state.RolledBackFeatureHealthState)

    def other_relationship_edges(self, attribute, relation, state):
        if not relation.isValid:
            return None
        placement = relation.assemblyContext
        definition = relation.nativeObject if placement is not None else relation
        if attribute == "allTangentRelationships":
            nodes = [self.observe_node(lambda: self.placement_node(getattr(definition, end), placement))
                     for end in ("occurrenceOne", "occurrenceTwo")]
            return [("tangent_relationship", relation, nodes)]
        # Legacy constraint endpoints can require rolling back the timeline.
        # Only use geometry the current read-only API makes available.
        if attribute == "allAssemblyConstraints":
            return [("assembly_constraint", relation, self.constraint_edge(read(lambda: definition.definition), placement))]
        return [("assembly_constraint", constraint, self.constraint_edge(read(lambda: constraint.definition), placement))
                for constraint in definition.assemblyConstraints if not self.inactive(constraint, state)]

    def placement_node(self, occurrence, placement):
        path = occurrence_path(placed_endpoint(occurrence, placement))
        if path not in self.occurrences:
            raise ValueError("Relationship references an unknown occurrence")
        return path

    def constraint_edge(self, definition, placement):
        first = self.observe_node(lambda: getattr(definition, "entityOne", None))
        if first is None:
            nodes = self.centered_constraint_nodes(definition, placement)
            if UNKNOWN_NODE in nodes:
                # Keep any independently readable direct endpoint. The alternate
                # geometry still determines whether the full scope was verified.
                nodes.append(self.observe_node(lambda: self.geometry_node(definition.entityTwo, placement)))
        else:
            nodes = [self.observe_node(lambda: self.geometry_node(first, placement)),
                     self.observe_node(lambda: self.geometry_node(definition.entityTwo, placement))]
        reference = self.observe_node(lambda: getattr(definition, "angleReferenceEntity", None))
        if reference is not None:
            nodes.append(self.observe_node(lambda: self.geometry_node(reference, placement)))
        return nodes

    def centered_constraint_nodes(self, definition, placement):
        nodes = []
        for end in ("componentOneGeometry", "componentTwoGeometry"):
            side = self.observe_node(lambda: getattr(definition, end))
            plane = self.observe_node(lambda: getattr(side, "planeOne", None))
            if plane is None:
                nodes.append(self.observe_node(lambda: self.geometry_node(side, placement)))
            else:
                nodes.append(self.observe_node(lambda: self.geometry_node(plane, placement)))
                nodes.append(self.observe_node(lambda: self.geometry_node(side.planeTwo, placement)))
        return nodes

    def geometry_node(self, entity, placement):
        if not entity.isValid:
            raise ValueError("Relationship geometry unavailable")
        occurrence = entity.assemblyContext
        if occurrence is not None:
            return self.placement_node(occurrence, placement)
        owner = self.root if placement is None else placement.component
        if geometry_owner(entity) != owner:
            raise ValueError("Relationship geometry owner unavailable")
        return None if placement is None else self.placement_node(placement, None)

    def component(self, start, visited):
        group = []
        visited.add(start)
        stack = [start]
        while stack:
            node = stack.pop()
            group.append(node)
            for other in self.adjacent[node] - visited:
                visited.add(other)
                stack.append(other)
        return group

    def report(self):
        visited = set()
        groups = [self.component(None, visited)]
        for path in sorted(self.occurrences):
            if path not in visited:
                groups.append(self.component(path, visited))
        group_of = {node: index for index, group in enumerate(groups) for node in group}
        affected = set()
        for edge in self.uncertain_edges:
            groups_touched = {group_of[node] for node in edge}
            if len(groups_touched) > 1:
                affected.update(groups_touched)
        anchored = len(groups[0]) - 1
        uncertain = 0
        findings = []
        for index, group in enumerate(groups[1:], start=1):
            if self.global_uncertainty or index in affected:
                uncertain += len(group)
                continue
            findings.append({"count": len(group), "placements": [
                {"path": member, "ref": exact_entity_ref(self.design, self.document_id, self.occurrences[member])}
                for member in sorted(group)]})
        return {"checked_occurrences": len(self.occurrences), "anchored_occurrences": anchored,
                "uncertain_occurrences": uncertain}, findings, self.issues


def unanchored_groups(doc, document_id):
    from adsk.fusion import FeatureHealthStates

    graph = GroundingGraph(read(lambda: doc.design), document_id)
    graph.register_occurrences()
    if graph.occurrences:
        graph.read_grounding()
        graph.read_joints(FeatureHealthStates)
        graph.read_rigid_groups(FeatureHealthStates)
        graph.check_other_relationships(FeatureHealthStates)
    return graph.report()

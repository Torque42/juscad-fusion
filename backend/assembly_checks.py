"""Validate independent, bounded assembly-check results from Fusion."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from .duplicate_placements import Group, Issue, Placement, valid_duplicate_placements
from .interference import ReferencedPair
from .tool_results import EntityRef, ToolResultField, fits_result_budget


CheckName = Literal["interference", "duplicate_placements", "joint_health", "suppressed_joints",
                    "unanchored_groups", "constraint_health"]
CHECKS = CheckName.__args__


class Report(ToolResultField):
    complete: bool
    total_findings: int = Field(ge=0)
    total_issues: int = Field(ge=0)
    omitted_findings: int = Field(ge=0)
    omitted_issues: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_coverage(self):
        if self.complete == bool(self.issues or self.omitted_issues):
            raise ValueError("Inconsistent check coverage")
        if self.total_findings != len(self.findings) + self.omitted_findings or self.total_issues != len(self.issues) + self.omitted_issues:
            raise ValueError("Inconsistent check counts")
        return self


class Interference(Report):
    scope: Literal["all_visible"]
    body_count: int = Field(ge=0)
    findings: list[ReferencedPair]
    issues: list[str]


class Duplicates(Report):
    checked_occurrences: int = Field(ge=0)
    findings: list[Group]
    issues: list[Issue]
    omitted_placements: int = Field(ge=0)


class JointEndpoint(ToolResultField):
    state: Literal["root", "occurrence", "missing", "unreadable", "ambiguous"]
    path: str | None
    ref: EntityRef | None

    @model_validator(mode="after")
    def validate_placement(self):
        if self.state == "occurrence":
            if not self.path:
                raise ValueError("An occurrence endpoint needs an assembly path")
        elif self.path is not None or self.ref is not None:
            raise ValueError("Unexpected placement evidence")
        return self


class JointIdentity(ToolResultField):
    source: Literal["standard", "as_built"]
    index: int | None = Field(ge=0)


class JointIssue(JointIdentity):
    reason: Literal["inventory_unavailable", "joint_unavailable", "suppression_unavailable", "health_unavailable",
                    "endpoint_unreadable", "endpoint_ambiguous", "joint_reference_unavailable",
                    "endpoint_reference_unavailable", "diagnostic_unavailable", "joint_name_unavailable",
                    "joint_path_unavailable"]
    endpoint: Literal[1, 2] | None = None

    @model_validator(mode="after")
    def validate_location(self):
        if (self.index is None) != (self.reason == "inventory_unavailable"):
            raise ValueError("Inconsistent joint inventory")
        if (self.endpoint is not None) != self.reason.startswith("endpoint_"):
            raise ValueError("Inconsistent joint endpoint")
        return self


class JointFinding(JointIdentity):
    index: int = Field(ge=0)
    name: str | None
    assembly_path: str | None
    ref: EntityRef | None
    endpoints: list[JointEndpoint] = Field(min_length=2, max_length=2)


class JointHealthFinding(JointFinding):
    fusion_health: Literal["healthy", "warning", "error", "unknown"]
    diagnostic: str | None
    diagnostic_truncated: bool
    severity: Literal["warning", "error"]

    @model_validator(mode="after")
    def validate_health(self):
        if (self.severity == "error") != (self.fusion_health == "error"):
            raise ValueError("Inconsistent observed joint error")
        if self.diagnostic_truncated and not self.diagnostic:
            raise ValueError("Missing truncated diagnostic")
        if self.fusion_health not in ("warning", "error"):
            if self.diagnostic is not None or all(end.state in ("root", "occurrence") for end in self.endpoints):
                raise ValueError("Unexpected joint health finding")
        return self


class SuppressedJointFinding(JointFinding):
    severity: Literal["info"]


class JointHealth(Report):
    checked_joints: int = Field(ge=0)
    findings: list[JointHealthFinding]
    issues: list[JointIssue]


class SuppressedJoints(Report):
    checked_joints: int = Field(ge=0)
    findings: list[SuppressedJointFinding]
    issues: list[JointIssue]


class ConstraintIssue(ToolResultField):
    source: Literal["constraint", "constraint_set"]
    index: int | None = Field(ge=0)
    reason: Literal["inventory_unavailable", "constraint_unavailable", "health_unavailable", "suppression_unavailable",
                    "name_unavailable", "diagnostic_unavailable"]

    @model_validator(mode="after")
    def validate_location(self):
        if (self.index is None) != (self.reason == "inventory_unavailable"):
            raise ValueError("Inconsistent constraint inventory")
        return self


class ConstraintFinding(ToolResultField):
    source: Literal["constraint", "constraint_set"]
    index: int = Field(ge=0)
    name: str | None = Field(min_length=1)
    severity: Literal["warning", "error"]
    assembly_path: str | None = Field(min_length=1)
    known_placement_paths: list[Annotated[str, Field(min_length=1)]]
    paths_complete: bool
    diagnostic: str | None = Field(min_length=1, max_length=1024)
    diagnostic_source: Literal["constraint", "timeline"] | None
    diagnostic_truncated: bool

    @model_validator(mode="after")
    def validate_evidence(self):
        if (self.diagnostic is None) != (self.diagnostic_source is None) or (
                self.diagnostic_truncated and (self.diagnostic is None or len(self.diagnostic) != 1024)):
            raise ValueError("Inconsistent constraint diagnostic")
        if len(self.known_placement_paths) != len(set(self.known_placement_paths)):
            raise ValueError("Duplicate constraint placement paths")
        return self


class ConstraintHealth(Report):
    checked_constraints: int = Field(ge=0)
    inactive_constraints: int = Field(ge=0)
    unreadable_constraints: int = Field(ge=0)
    findings: list[ConstraintFinding]
    issues: list[ConstraintIssue]

    @model_validator(mode="after")
    def validate_counts(self):
        identities = {(finding.source, finding.index) for finding in self.findings}
        unreadable = {(issue.source, issue.index) for issue in self.issues
                      if issue.reason in ("constraint_unavailable", "health_unavailable", "suppression_unavailable")}
        if (len(identities) != len(self.findings)
                or self.total_findings > self.checked_constraints + self.unreadable_constraints
                or not len(unreadable) <= self.unreadable_constraints <= len(unreadable) + self.omitted_issues):
            raise ValueError("Inconsistent constraint coverage")
        return self


class UnanchoredGroup(ToolResultField):
    count: int = Field(ge=1)
    placements: list[Placement] = Field(min_length=1)


class GroundingIssue(ToolResultField):
    path: str | None
    reason: Literal["occurrence_inventory_unavailable", "occurrence_identity_unavailable", "grounding_unavailable",
                    "linked_pin_scope_unverified", "joint_unavailable", "joint_endpoints_unavailable",
                    "joint_connectivity_unverified", "rigid_group_unavailable", "rigid_group_connectivity_unverified",
                    "constraint_inventory_unavailable", "unsupported_constraints"]
    relationship_type: Literal["standard_joint", "as_built_joint", "rigid_group", "assembly_constraint",
                               "assembly_constraint_set", "tangent_relationship"] | None = None
    relationship_name: str | None = Field(default=None, min_length=1)
    known_placement_paths: list[Annotated[str, Field(min_length=1)]] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_relationship(self):
        if self.relationship_type is None and (self.relationship_name is not None or self.known_placement_paths is not None):
            raise ValueError("Missing relationship type")
        if self.known_placement_paths is not None:
            paths = set(self.known_placement_paths)
            if len(paths) != len(self.known_placement_paths) or (self.path is not None and self.path not in paths):
                raise ValueError("Inconsistent relationship paths")
        return self


class UnanchoredGroups(Report):
    checked_occurrences: int = Field(ge=0)
    anchored_occurrences: int = Field(ge=0)
    uncertain_occurrences: int = Field(ge=0)
    omitted_placements: int = Field(ge=0)
    findings: list[UnanchoredGroup]
    issues: list[GroundingIssue]

    @model_validator(mode="after")
    def validate_groups(self):
        placements = [p for group in self.findings for p in group.placements]
        paths = {p.path for p in placements}
        tokens = [p.ref.entity_token for p in placements if p.ref is not None]
        shown = len(placements)
        if (len(paths) != shown or len(tokens) != len(set(tokens))
                or any(len(group.placements) > group.count for group in self.findings)):
            raise ValueError("Inconsistent unanchored groups")
        unanchored = shown + self.omitted_placements
        hidden = unanchored - sum(group.count for group in self.findings)
        if (self.anchored_occurrences + self.uncertain_occurrences + unanchored != self.checked_occurrences
                or (self.complete and self.uncertain_occurrences)
                or hidden < self.omitted_findings or (not self.omitted_findings and hidden)):
            raise ValueError("Inconsistent grounding coverage")
        return self


REPORTS = {"interference": Interference, "duplicate_placements": Duplicates,
           "joint_health": JointHealth, "suppressed_joints": SuppressedJoints, "unanchored_groups": UnanchoredGroups,
           "constraint_health": ConstraintHealth}


def assembly_refs(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "ref":
                yield item
            else:
                yield from assembly_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from assembly_refs(item)


def pilot_check_result(value):
    if isinstance(value, dict):
        return {key: pilot_check_result(item) for key, item in value.items() if key != "ref"}
    if isinstance(value, list):
        return [pilot_check_result(item) for item in value]
    return value


def valid_assembly_result(result, target, args):
    try:
        if (not isinstance(result, dict) or set(result) != {"document_name", "checks"}
                or not isinstance(result["document_name"], str) or not fits_result_budget(result)):
            return False
        reports = result["checks"]
        requested = CHECKS if args is None or args["checks"] is None else args["checks"]
        if not isinstance(reports, dict) or set(reports) != set(requested):
            return False
        name = result["document_name"]
        for check, report in reports.items():
            parsed = REPORTS[check].model_validate(report)
            if check == "duplicate_placements":
                legacy = {key: report[key] for key in ("checked_occurrences", "complete", "issues", "omitted_issues",
                                                       "omitted_placements")}
                if not valid_duplicate_placements({**legacy, "document_name": name, "groups": report["findings"],
                                                   "omitted_groups": parsed.omitted_findings}, target):
                    return False
            elif check == "suppressed_joints" and len(parsed.findings) + parsed.omitted_findings > parsed.checked_joints:
                return False
            if check in ("joint_health", "suppressed_joints"):
                identities = {(row.source, row.index) for row in parsed.findings}
                if len(identities) != len(parsed.findings):
                    return False
                if parsed.complete and any(end.state in ("ambiguous", "unreadable")
                                           for row in parsed.findings for end in row.endpoints):
                    return False
        return all(ref is None or ref["document_id"] == target for ref in assembly_refs(reports))
    except (ValueError, TypeError, KeyError, RecursionError):
        return False

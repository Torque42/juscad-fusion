"""Coordinate read-only assembly checks."""

from itertools import zip_longest

from .diagnostics import event
from .assembly_joints import joint_findings
from .constraint_health import constraint_health
from .duplicate_placements import duplicate_placement_findings
from .grounding import unanchored_groups
from .interference import interference_findings
from .result_budget import ResultBudget


CHECKS = ("interference", "duplicate_placements", "joint_health", "suppressed_joints",
          "unanchored_groups", "constraint_health")
GROUP_PREVIEW = {"duplicate_placements": 2, "unanchored_groups": 1}


def valid_checks(checks):
    return checks is None or (
        isinstance(checks, list) and bool(checks) and all(check in CHECKS for check in checks))


def _empty_report(coverage, findings, issues):
    report = {**coverage, "complete": not issues,
              "total_findings": len(findings), "findings": [], "omitted_findings": len(findings),
              "total_issues": len(issues), "issues": [], "omitted_issues": len(issues)}
    if "checked_occurrences" in report:
        report["omitted_placements"] = sum(group["count"] for group in findings)
    return report


def _append_issue(budget, report, issue):
    for excluded in ((), ("known_placement_paths",), ("relationship_name",),
                     ("known_placement_paths", "relationship_name")):
        if any(key not in issue for key in excluded):
            continue
        row = {key: value for key, value in issue.items() if key not in excluded}
        if budget.append(report["issues"], row, "omitted_issues", counters=report):
            return
    if "relationship_type" in issue and issue["path"] is not None:
        summary = {"reason": issue["reason"], "path": None, "relationship_type": issue["relationship_type"]}
        if "relationship_name" in issue:
            named = {**summary, "relationship_name": issue["relationship_name"]}
            if budget.append(report["issues"], named, "omitted_issues", counters=report):
                return
        budget.append(report["issues"], summary, "omitted_issues", counters=report)


def _append_constraint_finding(budget, report, finding, extra_paths):
    # Retain the severity and diagnostic when optional identity or path details
    # would push an otherwise useful finding outside the reply budget.
    name = {"name": None}
    owner = {"assembly_path": None}
    for changes in ({}, name, owner, name | owner):
        if changes and all(finding[key] == value for key, value in changes.items()):
            continue
        if budget.append(report["findings"], finding | changes, "omitted_findings", counters=report):
            return
    if not finding["known_placement_paths"]:
        return
    for changes in ({}, name, owner, name | owner):
        row = finding | changes | {"known_placement_paths": [], "paths_complete": False}
        if budget.append(report["findings"], row, "omitted_findings", counters=report):
            extra_paths.append((row["known_placement_paths"], finding["known_placement_paths"]))
            return


def _fill_reports(result, details):
    # Reserve every summary first, then share the remaining byte budget across
    # the requested reports. Empty checks leave more room for larger ones.
    budget = ResultBudget(result)
    reports = result["checks"]
    checks = tuple(reports)
    extras = []
    extra_constraint_paths = []
    for check, (_, issues) in details.items():
        if issues:
            report = reports[check]
            _append_issue(budget, report, issues[0])
    for batch in zip_longest(*(details[check][0] for check in checks)):
        for check, finding in zip(checks, batch):
            if finding is None:
                continue
            report = reports[check]
            if check in GROUP_PREVIEW:
                preview = GROUP_PREVIEW[check]
                row = {**finding, "placements": finding["placements"][:preview]}
                if budget.append(report["findings"], row, "omitted_findings", counters=report):
                    report["omitted_placements"] -= len(row["placements"])
                    extras.append((report, row["placements"], finding["placements"][preview:]))
            elif check == "constraint_health":
                _append_constraint_finding(budget, report, finding, extra_constraint_paths)
            else:
                budget.append(report["findings"], finding, "omitted_findings", counters=report)
    for check, (_, issues) in details.items():
        report = reports[check]
        for issue in issues[1:]:
            _append_issue(budget, report, issue)
    for report, placements, remaining in extras:
        for placement in remaining:
            budget.append(placements, placement, "omitted_placements", counters=report)
    for paths, remaining in extra_constraint_paths:
        for path in remaining:
            budget.append(paths, path)


def check_assembly(doc, document_id, checks):
    if not valid_checks(checks):
        raise ValueError("invalid_assembly_checks")
    requested = CHECKS if checks is None else dict.fromkeys(checks)
    result = {"document_name": doc.name, "checks": {}}
    details = {}
    joint_checks = [check for check in requested if check in ("joint_health", "suppressed_joints")]
    joint_reports = joint_findings(doc, document_id, joint_checks) if joint_checks else {}
    for check in requested:
        if check == "interference":
            scope, count, findings, issues = interference_findings(doc, (), document_id)
            coverage = {"scope": scope, "body_count": count}
        elif check == "duplicate_placements":
            count, findings, issues = duplicate_placement_findings(doc, document_id)
            coverage = {"checked_occurrences": count}
        elif check == "unanchored_groups":
            coverage, findings, issues = unanchored_groups(doc, document_id)
        elif check == "constraint_health":
            coverage, findings, issues = constraint_health(doc)
        else:
            raw = joint_reports[check]
            coverage = {"checked_joints": raw["checked_joints"]}
            findings, issues = raw["findings"], raw["issues"]
        result["checks"][check] = _empty_report(coverage, findings, issues)
        details[check] = findings, issues
        event("assembly.check_finished", check=check, findings=len(findings), issues=len(issues))
    _fill_reports(result, details)
    return result

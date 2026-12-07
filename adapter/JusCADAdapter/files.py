"""Read the Fusion hub catalogue without opening or activating a design."""

from .bounding_boxes import MAX_OFFSET
from .inspection import InspectionError, READ_ERRORS
from .result_budget import MAX_BYTES, ResultBudget, json_size


def valid_configuration_arguments(target, args):
    if target is not None or not isinstance(args, dict) or set(args) != {"file_id", "offset", "expected_version_id"}:
        return False
    file_id, offset, expected = args["file_id"], args["offset"], args["expected_version_id"]
    return (isinstance(file_id, str) and bool(file_id.strip())
            and type(offset) is int and 0 <= offset <= MAX_OFFSET
            and ((offset == 0 and expected is None)
                 or (offset > 0 and isinstance(expected, str) and bool(expected.strip()))))


def list_design_configurations(data, file_id, offset, expected_version_id):
    from adsk.fusion import ConfigurationTopTable

    try:
        file = data.findFileById(file_id)
        if not file or file.id != file_id or file.fileExtension.casefold() != "f3d":
            raise InspectionError("Saved Fusion design is unavailable.")
        latest = file.latestVersion
        if not latest or latest.id != file_id or not latest.isComplete or not latest.versionId:
            raise InspectionError("The latest saved Fusion design is unavailable or still processing.")
        if expected_version_id is not None and latest.versionId != expected_version_id:
            raise InspectionError("The saved design version changed. Restart configuration discovery at offset 0.")
        if latest.isConfiguration:
            raise InspectionError("Choose the configured source design to list its configuration rows.")

        configured = latest.isConfiguredDesign
        total = 0
        if configured:
            table = ConfigurationTopTable.cast(latest.configurationTable)
            rows = table.rows if table else None
            total = rows.count if rows is not None else 0
            if total < 1:
                raise InspectionError("Fusion could not read the saved configuration table.")
        result = {"file_id": file_id, "name": latest.name, "version_id": latest.versionId,
                  "version": latest.versionNumber, "configured": configured, "total": total,
                  "configurations": [], "next_offset": MAX_OFFSET}
    except READ_ERRORS as exc:
        raise InspectionError("Fusion could not read the saved design's configuration inventory.") from exc

    try:
        budget = ResultBudget(result)
    except ValueError as exc:
        raise InspectionError("Configuration inventory metadata exceeds the result limit.") from exc
    items = result["configurations"]
    for index in range(offset, min(total, offset + 100)):
        try:
            row = rows.item(index)
            name, row_id = row.name, row.id
            if not (isinstance(name, str) and name.strip() and isinstance(row_id, str) and row_id.strip()):
                raise ValueError("Configuration row identity is unavailable")
        except READ_ERRORS as exc:
            raise InspectionError("Fusion could not read a saved configuration row.") from exc
        if not budget.append(items, {"name": name, "row_id": row_id}):
            if not items:
                raise InspectionError("A configuration row exceeds the result limit.")
            break
    end = offset + len(items)
    result["next_offset"] = end if end < total else None
    return result


def project_for(data, doc, selector):
    project = doc.dataFile.parentProject if doc and doc.isSaved else data.activeProject
    if project is None:
        raise InspectionError("No Fusion project is available")
    if selector is None:
        return project
    matches = [p for p in project.parentHub.dataProjects
               if p.id == selector or p.name.casefold() == selector.casefold()]
    if len(matches) != 1:
        raise InspectionError(f"Expected one accessible project named {selector!r}, found {len(matches)}")
    return matches[0]


def folder_path(folder):
    names = []
    while not folder.isRoot:
        names.append(folder.name)
        folder = folder.parentFolder
    return "/".join(reversed(names))


def catalogue(data, doc, tool, args):
    project = project_for(data, doc, args["project"])
    search = tool == "search_designs"
    root = project.rootFolder
    if not search and args["folder_id"] is not None:
        root = data.findFolderById(args["folder_id"])
        if root is None or root.parentProject.id != project.id:
            raise InspectionError("Folder is unavailable in the selected project")
    query = args["query"].strip().casefold() if search else ""
    terms = query.split()
    rows = []
    unreadable = 0
    stack = [(root, folder_path(root))]
    while stack:
        folder, prefix = stack.pop()
        try:
            for file in folder.dataFiles:
                if file.fileExtension.casefold() != "f3d":
                    continue
                name = file.name
                path = f"{prefix}/{name}" if prefix else name
                if all(term in path.casefold() for term in terms):
                    rows.append({"kind": "design", "name": name, "path": path, "file_id": file.id,
                                 "version_id": file.versionId, "version": file.versionNumber})
        except (RuntimeError, ValueError):
            unreadable += 1
        try:
            for child in folder.dataFolders:
                name = child.name
                path = f"{prefix}/{name}" if prefix else name
                if search:
                    stack.append((child, path))
                else:
                    rows.append({"kind": "folder", "name": name, "path": path, "folder_id": child.id})
        except (RuntimeError, ValueError):
            unreadable += 1
    rows.sort(key=lambda r: (r["name"].casefold() != query, r["kind"] != "folder",
                             r["path"].casefold(), r.get("folder_id") or r["file_id"]))
    offset = args["offset"]
    result = {"project": project.name, "project_id": project.id, "folder_id": root.id,
              "entries": [], "next_offset": None, "unreadable_collections": unreadable}
    size = json_size({**result, "next_offset": len(rows)}) + 4
    for index in range(offset, len(rows)):
        row = rows[index]
        size += json_size(row) + 1
        if size > MAX_BYTES or len(result["entries"]) == 100:
            if not result["entries"]:
                raise InspectionError("A catalogue entry exceeds the tool result limit")
            result["next_offset"] = index
            break
        result["entries"].append(row)
    return result

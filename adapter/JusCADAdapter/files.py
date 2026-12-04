"""Read the Fusion hub catalogue without opening or activating a design."""

from .inspection import InspectionError
from .result_budget import MAX_BYTES, json_size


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

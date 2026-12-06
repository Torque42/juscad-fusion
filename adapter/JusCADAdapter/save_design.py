"""Save one open Fusion design in place."""

from .diagnostics import event
from .inspection import InspectionError


def save_design(doc, document_id, ui):
    result = {"document_id": document_id, "document_name": doc.name}
    try:
        if not doc.isSaved:
            return {**result, "status": "first_save_required"}
        if not doc.isModified:
            return {**result, "status": "already_saved"}
        data_file = doc.dataFile
        if not data_file:
            raise InspectionError("Save did not start: Fusion could not find the design's existing file.")
        if data_file.isReadOnly:
            return {**result, "status": "read_only"}
        command = ui.activeCommand
    except InspectionError:
        raise
    except Exception as exc:
        raise InspectionError("Save did not start: Fusion could not read the design's save state.") from exc
    if command != "SelectCommand":
        return {**result, "status": "fusion_command_active", "command_id": command}
    event("save.write")
    if not doc.save("JusCAD"):
        return {**result, "status": "refused"}
    if doc.isModified:
        return {**result, "status": "inspection_required"}
    # The API return and dirty flag describe the desktop save. Cloud processing is asynchronous.
    return {**result, "status": "saved", "cloud_completion": "unverified"}

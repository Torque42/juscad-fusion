"""Open saved designs by file lineage, visibly or for background inspection."""

from contextlib import contextmanager

import adsk.fusion

from .diagnostics import event
from .inspection import InspectionError, READ_ERRORS


OPEN_NOT_STARTED = "Opening the saved design did not start"


def file_for(doc):
    return doc.dataFile if doc and doc.isValid else None


def is_standalone_design(doc):
    if not doc or not doc.isValid or not doc.isVisible:
        return False
    try:
        # Fusion can report a loaded assembly reference as visible even when
        # it has no tab. Only a standalone document exposes its references.
        doc.documentReferences.count
    except RuntimeError as exc:
        if "non-top-level document" not in str(exc).casefold():
            raise
        return False
    return True


def open_saved_design(app, file_id):
    try:
        matches = []
        for item in app.documents:
            existing = adsk.fusion.FusionDocument.cast(item)
            if not existing or not existing.isValid or not existing.isVisible:
                continue
            file = file_for(existing)
            if file and file.id == file_id and is_standalone_design(existing) and existing not in matches:
                matches.append(existing)
        if len(matches) > 1:
            raise InspectionError("Multiple standalone tabs show this file. Choose a tab in Fusion.")
        if matches:
            doc = matches[0]
            already_active = app.activeDocument == doc
        else:
            file = app.data.findFileById(file_id)
            if not file or file.id != file_id or file.fileExtension.casefold() != "f3d":
                raise InspectionError("The saved Fusion design is unavailable.")
            latest = file.latestVersion
            if not latest or latest.id != file_id or not latest.isComplete or not latest.versionId:
                raise InspectionError("The latest saved version is unavailable or still processing.")
            expected_version = latest.versionId
    except (InspectionError, *READ_ERRORS) as exc:
        raise InspectionError(f"{OPEN_NOT_STARTED}: {exc}") from exc

    if matches:
        status = "already_active" if already_active else "activated"
    else:
        event("design.visible_open")
        doc = adsk.fusion.FusionDocument.cast(app.documents.open(latest, True))
        status = "opened"
    file = file_for(doc)
    if (not file or file.id != file_id or not is_standalone_design(doc)
            or (status == "opened" and file.versionId != expected_version)):
        raise RuntimeError("Fusion did not open the requested design as a standalone tab.")
    if app.activeDocument != doc:
        event("design.activate")
        if not doc.activate() or app.activeDocument != doc:
            raise RuntimeError("Fusion did not activate the requested design.")
    return doc, status


def release_background(app, file_id, background_documents):
    item, active_on_open = background_documents[file_id]
    try:
        # Fusion can give the engineer the same handle if they open the file
        # after a failed close. Leave that document in their hands.
        if item.isValid and not item.isVisible and (active_on_open or item != app.activeDocument):
            event("design.background_close")
            item.close(False)
            if item.isValid:
                raise InspectionError("Fusion could not close the background design")
    except RuntimeError as exc:
        raise InspectionError("Fusion could not close the background design") from exc
    del background_documents[file_id]


@contextmanager
def saved_design(app, file_id, background_documents):
    if file_id in background_documents:
        # Dispose of a leftover hidden version before looking for a live document.
        release_background(app, file_id, background_documents)

    opened = list(app.documents)
    matches = []
    for item in opened:
        doc = adsk.fusion.FusionDocument.cast(item)
        file = file_for(doc)
        if file and file.id == file_id:
            matches.append(doc)
    if len(matches) > 1:
        # Opening a linked source by name can leave the assembly's loaded
        # document beside the engineer's standalone tab.
        matches = [doc for doc in matches if is_standalone_design(doc)]
        if len(matches) != 1:
            raise InspectionError("Multiple open designs share this saved file ID. Choose an open design.")
    if matches:
        event("design.borrow_open")
        yield matches[0]
        return

    try:
        file = app.data.findFileById(file_id)
        if not file or file.id != file_id or file.fileExtension.casefold() != "f3d":
            raise InspectionError("Saved Fusion design is unavailable")
        latest = file.latestVersion
        if not latest:
            raise InspectionError("The latest saved Fusion design is unavailable")
        opened = list(app.documents)
        previous_active = app.activeDocument
        event("design.background_open")
        item = app.documents.open(latest, False)
    except RuntimeError as exc:
        raise InspectionError("Fusion could not open the saved design in the background") from exc
    if not item:
        raise InspectionError("Fusion could not open the saved design in the background")

    # An open may return an existing document. Never close a borrowed document.
    owned = item not in opened
    event("design.open_resolved", owned=owned)
    if owned:
        # With no tabs open, Fusion reports the hidden document as active.
        background_documents[file_id] = (item, item == app.activeDocument)
    try:
        doc = adsk.fusion.FusionDocument.cast(item)
        file = file_for(doc)
        if not file or file.id != file_id:
            raise InspectionError("Fusion did not open the requested saved design")
        if owned and (doc.isVisible or file.versionId != latest.versionId
                      or (previous_active is not None and item == app.activeDocument)):
            raise InspectionError("Fusion did not open the latest saved design in the background")
        yield doc
    finally:
        if owned:
            release_background(app, file_id, background_documents)

"""Set the ordinary UI selection on Fusion's main thread."""

from .diagnostics import event
from .inspection import InspectionError, resolve_entity
from .selection import read_selection


def entities(selections):
    return [selections.item(i).entity for i in range(selections.count)]


def select_entities(doc, document_id, ui, tokens):
    try:
        if not doc.isActive:
            raise ValueError("activate the target design before selecting")
        if ui.activeCommand != "SelectCommand":
            raise ValueError("finish the current Fusion command before selecting")
        requested = []
        for token in tokens:
            entity = resolve_entity(doc.design, token)
            if entity in requested:
                raise ValueError("two references identify the same entity")
            requested.append(entity)
        selections = ui.activeSelections
        previous = entities(selections)
    except Exception as exc:
        raise InspectionError(f"Selection did not start: {exc}") from exc

    try:
        if previous != requested:
            event("selection.write", count=len(requested))
            if previous and not selections.clear():
                raise ValueError("Clear failed")
            for entity in requested:
                if not selections.add(entity):
                    raise ValueError("Entity refused")
            if entities(selections) != requested:
                raise ValueError("Selection readback differs")
        return read_selection(document_id, doc.name, selections, status="applied")
    except Exception as exc:
        event("selection.restore", error_type=type(exc).__name__)
        # Even if one previous item can no longer be selected, restore the rest.
        if not doc.isActive or ui.activeCommand != "SelectCommand":
            raise InspectionError("Selection could not be verified after the Fusion context changed")
        try:
            if entities(selections) != previous:
                selections.clear()
                for entity in previous:
                    try:
                        selections.add(entity)
                    except (RuntimeError, ValueError):
                        continue
        except (RuntimeError, ValueError):
            pass
        status = "restored" if entities(selections) == previous else "partially_restored"
        return read_selection(document_id, doc.name, selections, status=status)

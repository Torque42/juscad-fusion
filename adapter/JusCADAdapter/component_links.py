"""Read the versions of externally linked occurrences without updating any links."""

from .bounding_boxes import MAX_OFFSET
from .inspection import InspectionError, READ_ERRORS
from .result_budget import ResultBudget


FILTERS = ("attention", "all")
PAGE_SIZE = 100


def valid_arguments(args):
    return (isinstance(args, dict) and set(args) == {"filter", "offset"}
            and args["filter"] in FILTERS and type(args["offset"]) is int
            and 0 <= args["offset"] <= MAX_OFFSET)


def _read(get):
    try:
        return get()
    except READ_ERRORS:
        return None


def _version(number):
    return number if type(number) is int and number > 0 else None


def _latest(source, lineage):
    latest = _read(lambda: source.latestVersion)
    if _read(lambda: latest.id) == lineage:
        version = _version(_read(lambda: latest.versionNumber))
        if version is not None:
            return version, _read(lambda: latest.isComplete) is True
    return None


def _observe(occurrence, latest_by_source, online):
    ref = _read(lambda: occurrence.documentReference)
    flagged = _read(lambda: ref.isOutOfDate)
    configured = _read(lambda: occurrence.isConfiguration)
    source = None
    if configured is True:
        # The generated variant's version history need not track the configured source.
        source = _read(lambda: occurrence.configuredDataFile)
    elif configured is False:
        source = _read(lambda: ref.dataFile)
        if source is None:
            # A child of an external assembly can expose a loaded file while
            # rejecting direct document-reference reads in that assembly context.
            source = _read(lambda: occurrence.component.parentDesign.parentDocument.dataFile)
    linked = _version(_read(lambda: source.versionNumber))
    lineage = _read(lambda: source.id)
    if online and lineage:
        known = latest_by_source.get(lineage)
        if known is None or not known[1] or (linked is not None and linked > known[0]):
            reported = _latest(source, lineage)
            if reported is not None and (known is None or reported > known):
                latest_by_source[lineage] = reported
    return source, lineage, linked, configured, flagged if type(flagged) is bool else None


def _comparison(lineage, linked, latest_by_source):
    latest, complete = latest_by_source.get(lineage, (None, False))
    status = "unverified"
    if complete and linked is not None and latest is not None and latest >= linked:
        status = "newer" if latest > linked else "current"
    return latest, status


def _row(occurrence, source, linked, latest, status, configured, flagged):
    return {"occurrence_path": _read(lambda: occurrence.fullPathName),
            "source_name": _read(lambda: source.name),
            "configuration": _read(lambda: occurrence.configurationRow.name) if configured is True else None,
            "linked_version": linked, "latest_version": latest, "source_status": status,
            "fusion_out_of_date": flagged, "metadata_omitted": False}


def list_component_links(app, doc, view, offset):
    try:
        occurrences = doc.design.rootComponent.allOccurrences
        count = occurrences.count
    except READ_ERRORS as exc:
        raise InspectionError("Fusion could not read the occurrence inventory.") from exc

    offline = _read(lambda: app.isOffLine)
    online = not offline if type(offline) is bool else None
    result = {"document_name": doc.name, "filter": view, "total_links": count, "matching": count,
              "unreadable_occurrences": count, "fusion_online": online, "entries": [], "next_offset": MAX_OFFSET}
    # Reserve space for the largest possible counts and continuation.
    budget = ResultBudget(result)
    rows = result["entries"]
    latest_by_source = {}
    observed = []
    total = unreadable = 0
    for index in range(count):
        occurrence = _read(lambda: occurrences.item(index))
        linked = _read(lambda: occurrence.isReferencedComponent)
        if type(linked) is not bool:
            unreadable += 1
            continue
        if not linked:
            continue
        total += 1
        observed.append((index, occurrence, _observe(occurrence, latest_by_source, online)))

    # A loaded higher version disproves a purported latest version from Fusion's cache.
    for _, _, (_, lineage, linked, _, _) in observed:
        known = latest_by_source.get(lineage)
        if known is not None and linked is not None and linked > known[0]:
            del latest_by_source[lineage]

    # Use indices from the unfiltered inventory. A version change in an earlier
    # page cannot move the cursor past a later occurrence that still matches.
    matched = total if view == "all" else 0
    continuation = None
    for index, occurrence, (source, lineage, linked, configured, flagged) in observed:
        latest, status = _comparison(lineage, linked, latest_by_source)
        if view == "attention":
            if status == "current" and flagged is not True:
                continue
            matched += 1
        if index < offset or continuation is not None:
            continue
        if len(rows) == PAGE_SIZE:
            continuation = index
            continue
        row = _row(occurrence, source, linked, latest, status, configured, flagged)
        if not budget.append(rows, row):
            if rows:
                continuation = index
                continue
            row.update(occurrence_path=None, source_name=None, configuration=None, metadata_omitted=True)
            if not budget.append(rows, row):
                raise InspectionError("The component link result exceeds the result size limit.")
    result.update(total_links=total, matching=matched, unreadable_occurrences=unreadable, next_offset=continuation)
    return result

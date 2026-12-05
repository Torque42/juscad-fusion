"""Verify the placement of as-built joints before using Fusion's motion scalar."""

from .inspection import READ_ERRORS
from .selection import optional_text


REPEATED = "repeated"
UNVERIFIED = "unverified"


class AsBuiltJointPlacements:
    def __init__(self, root):
        self.root = root
        self.by_component = {}

    def issue(self, joint, assembly_path):
        try:
            owner = joint.parentComponent
            if assembly_path is None:
                if owner == self.root and joint.assemblyContext is None:
                    return None
            elif isinstance(assembly_path, str) and assembly_path.strip() and owner is not None:
                count, only_path = self._placements(owner)
                if count > 1:
                    return REPEATED
                if count == 1 and only_path == assembly_path:
                    return None
        except READ_ERRORS:
            pass
        return UNVERIFIED

    def _placements(self, owner):
        # Linked component definitions can share an ID. Confirm actual Fusion
        # object equality before reusing any lookup within the current read.
        key = optional_text(owner, "id")
        bucket = self.by_component.setdefault(key, [])
        for component, count, only_path in bucket:
            if component == owner:
                return count, only_path

        count, only_path = 0, None
        try:
            # Query from the root to include copies inherited via ancestors.
            placements = self.root.allOccurrencesByComponent(owner)
            reported = placements.count
            if type(reported) is int:
                count = reported
                if count == 1:
                    only_path = placements.item(0).fullPathName
        except READ_ERRORS:
            pass
        bucket.append((owner, count, only_path))
        return count, only_path

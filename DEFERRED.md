# Deferred work

- **Additional Pilots.** The Palette Pilot add-in and CLI Pilot are deferred.
- **Accounts and freemium enforcement.** Implement sign-in, per-account adapter access, and free and paid plan enforcement after the trusted shared test phase. Plan entitlements and usage limits are pending.
- **Adapter selection UX.** Revisit automatic selection when exactly one adapter is connected and a browser control for switching the target of future runs.
- **Adapter restart recovery.** Consider an on-disk journal for edit outcomes and tool-specific checks that can verify an ambiguous result after restart.
- **Backend crash recovery.** Consider automatically resuming interrupted runs from persisted state.
- **Background execution across Fusion tabs.** Continuing a design-specific run against its original document while another document is active.
- **Edit approvals.** Pausing a proposed CAD edit for the user to approve or deny it in the Pilot, and recording that decision against the tool call. Which edits would require approval remains open.
- **Replacement of jointed occurrences.** Revisit when the adapter can reliably reattach affected joints or roll back a failed replacement. Rollback must restore the original component reference, placement, and joint function while preserving unrelated edits.

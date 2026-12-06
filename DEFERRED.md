# Deferred work

- **Additional Pilots.** The Palette Pilot add-in and CLI Pilot are deferred.
- **Accounts and freemium enforcement.** Implement sign-in, per-account adapter access, and free and paid plan enforcement after the trusted shared test phase. Plan entitlements and usage limits are pending.
- **Adapter selection UX.** Revisit automatic selection when exactly one adapter is connected and a browser control for switching the target of future runs.
- **Adapter restart recovery.** If lost edit confirmations become a recurring problem, consider a short-lived journal with the tool-call ID and verified outcome. Delete entries after upload or expiry. Exclude prompts, CAD payloads, and credentials. Use tool-specific checks to verify ambiguous results where possible.
- **Backend crash recovery.** Consider automatically resuming interrupted runs from persisted state.
- **Langfuse LLM tracing dashboard.** Add optional backend export of timings, token counts, and outcomes linked to the JusCAD run ID. Trial Langfuse Cloud Hobby. Keep exact model requests and responses, retry attempts, and CAD payloads in PostgreSQL.
- **Background execution across Fusion tabs.** Continuing a design-specific run against its original document while another document is active.
- **Edit approvals.** Pausing a proposed CAD edit for the user to approve or deny it in the Pilot, and recording that decision against the tool call. Which edits would require approval remains open.
- **Replacement of jointed occurrences.** Revisit when the adapter can reliably reattach affected joints or roll back a failed replacement. Rollback must restore the original component reference, placement, and joint function while preserving unrelated edits.

## Hosted logging

- Implement with the authenticated hosted backend before the first public beta. Use cloud PostgreSQL as the permanent store for both existing run traces and operational events. Define access and retention for full traces containing customer prompts and CAD data before release.
- Send batched Pilot and adapter events over authenticated HTTPS. Buffer and retry in memory in public builds. Accept the loss of unsent routine diagnostics on client exit or crash, and keep file logging available for local development.
- Send backend events through the same ingestion pipeline. Deduplicate writes by event ID and correlate events with run, request, and tool-call IDs. Use a short-lived cloud queue if startup or outage events must survive PostgreSQL downtime or a backend restart.

## Additional static assembly checks

- **Floating or underconstrained components.** Trace connections to ground and determine which degrees of freedom remain. Account for rigid groups, grounding to a parent, and assembly constraints before concluding that a component can move.
- **Overconstrained components.** Identify components whose constraints conflict, with the affected connections and supporting Fusion diagnostics where available.
- **Redundant constraints.** Identify connections that constrain the same relative motion between components, even when the assembly still solves.
- **Unclassified connections.** Identify connection types the harness cannot interpret and indicate which conclusions about assembly mobility they limit.
- **Drives or travel limits on immobile joints.** Identify a drive or limit on a joint whose motion is blocked by a lock or by the surrounding assembly constraints.

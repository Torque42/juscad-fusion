# JusCAD Fusion

This parked harness is the reference for migrating capabilities into the JusCAD release harness.

## Runtime and deployment

**Local runtime · Implemented.** The TypeScript browser Pilot and Python/FastAPI backend run as separate servers. One backend process owns the PostgreSQL run store and agent loop. The Python adapter add-in runs inside Autodesk Fusion and connects outbound over WebSocket. macOS and Windows share the adapter source and manifest. For local development, load the add-in from the checkout and run PostgreSQL through Docker Compose. The optional read-only pgweb dashboard binds to loopback.

**Distribution and hosting · Pending.** The local workflow has been verified with desktop Fusion on macOS. Windows verification and packaging for both platforms remain pending. AWS will run the same backend and adapter protocol used locally. The hosted Pilot will use HTTPS and the adapter will use a configurable secure WebSocket endpoint.

**Access.** The implemented shared test environment allows any connected Pilot to access the backend’s adapters and conversations. Production will require per-account adapter access and free and paid plans. Each account represents one engineer, who can open multiple Pilot sessions. See [DEFERRED.md](DEFERRED.md) for deferred work.

**Planned deployments · Pending.** Stop accepting new runs, allow active and paused runs a bounded interval to finish, then stop dispatching and mark unfinished runs interrupted. Clients reconnect to the replacement backend.

### Diagnostics

- PostgreSQL stores run transcripts, model attempts and usage, tool arguments and outcomes, and correlated adapter messages. Provider request and response traces redact provider credentials and replace inline attachment bytes with references or omission markers. Attachment bytes are stored separately.
- The Pilot emits operational events to the browser console. The backend and adapter emit correlated events to rotating local files for development. Hosted operational log ingestion and retention are tracked in [DEFERRED.md](DEFERRED.md#hosted-logging).
- With Langfuse configured, the backend exports run traces after the run finishes. Traces include model requests and responses, usage, retries, and tool activity. The Langfuse trace ID matches the JusCAD run ID. Exported fields are subject to redaction and size limits.

## Pilot and conversations · Implemented

- A fresh Pilot explicitly selects an adapter, including when one is available. The cube label below the composer shows the selected Fusion instance’s currently active design, or **No active design**. It refreshes with adapter discovery and clears on disconnect. A fresh Pilot can open a busy adapter’s active run in another tab.
- A chat has a persistent `conversation_id` and shareable URL. A new chat starts independent history. A follow-up uses the existing conversation ID. Older standalone runs appear as individual chats. Switching chats preserves the Pilot shell.
- The sidebar shows up to 100 recent chats. Search matches saved titles of unarchived chats, with up to 100 results ordered by most recent update. Clearing the search restores the recent list. The open chat gets a **Current chat** row when it is outside the visible list.
- Chat-row menus rename the chat, copy its URL, archive it, or download its transcript as Markdown. Renaming updates the title in PostgreSQL, the header, the sidebar and search while preserving its history and URL. Markdown download includes prompts, answers, attachment names, clarification and tool statuses. Archived chats can be read and restored through Settings. Archiving is blocked while the chat has an active run. Restore a chat before sending a new message.
- **Branch** on a completed turn creates a new chat with the transcript through that turn, including earlier failed or stopped turns, attachments, tool evidence and the run checklist. The branch receives new identifiers and an independent history. The original keeps its queued follow-ups. Branching performs no Fusion operations.
- Enter sends. Shift+Enter inserts a newline. The engineer can draft a follow-up while a run is active. Text drafts survive reload in the same tab. From an empty composer, **↑** recalls earlier prompts in the current chat, skipping consecutive exact duplicates. **↓** advances toward newer prompts and clears the composer past the latest. Editing ends recall. Sending always requires an explicit action.
- The Pilot renders Markdown and inline and display math in saved and streaming answers. **Copy response** copies the original answer Markdown. **Jump to latest** returns to the newest transcript content when the engineer scrolls back. The theme preference persists.

### Model and mode selection

The backend uses the OpenAI Responses API with `OPENAI_API_KEY`. The Pilot offers GPT-6.2 Sol and GPT-6.2 Astra in the model and effort menu. The default is Sol unless `OPENAI_MODEL` overrides it. Both named models default to Medium effort. The backend advertises and validates the choices. The composer remembers the latest run’s accepted model, effort and mode. Changes during a run apply to a future submission. A run uses the settings accepted for that request throughout. The answer displays the response model reported by the provider when available.

- **Default.** Enable the implemented tool catalogue and apply edit safeguards.
- **Plan.** Allow reads, clarification and previews for link updates and material assignments. Block applied edits, saves, visible design switches, selection changes and motion sweeps. Ground proposals in the current design when possible, name the target, and explain how to verify the change. To execute a proposal, switch to Default and send a new prompt.

### Image attachments

Accept static PNG and JPEG files via the file picker, paste or drag and drop. Allow up to 12 images and 10 MiB combined per message. Validate file content and dimensions up to 40 megapixels per image. Attachment drafts live in the current page’s memory. Accepted attachments persist with their messages and appear in the transcript.

Replay recent attachments in chronological order within the provider payload budget. When a prefix crosses 25 MiB of base64-encoded image data, replace the oldest images with references until the retained data is at most 15 MiB. Earlier images remain available to the model through `read_chat_turn` by turn and image number.

## Run lifecycle · Implemented

### Admission and queue

- The Pilot submits and cancels runs over HTTP. A started prompt has a `run_id` bound to its `conversation_id`, selected `adapter_session_id` and starting design. The backend returns the conversation and run IDs. PostgreSQL enforces one active run per adapter and per conversation. Different conversations on different adapters can run concurrently. A conflicting direct submission receives HTTP 409.
- Sending in a busy chat, or a chat with a queue, queues a follow-up by default. A chat supports up to 64 queued prompts in PostgreSQL. Each preserves its text, images, model, effort, mode and Fusion context. A queued prompt gets its own run when it starts. Pending text can be edited or removed.
- Start eligible follow-ups in order after a successful run. Stop, failure, a change of the active design, adapter disconnection, archive, or backend restart can pause the queue. Switching away and back still requires resuming because the design revision changed. The engineer resumes from the head once the required Fusion context is available. Restoring an archived chat leaves the paused queue available to resume.
- The Pilot polls adapters and recent chats two seconds after each refresh completes. A lost submission acknowledgment retains an unconfirmed draft. Queued submissions can be checked by request ID. The engineer can check recent chats for a direct submission and explicitly resend.

### Steering

**Steer run** adds a text instruction to the active run in Default or Plan mode. Each run accepts up to eight instructions of 4,000 characters each. Enter follows the regular follow-up queue.

An already-dispatched Fusion call settles first. If steering is accepted before dispatch, the agent discards the superseded proposal and includes the instruction in its next model request. Multiple instructions enter in acceptance order. Stop and required Fusion decisions retain their normal behavior.

Retries reconcile against the original run and instruction ID. A late rejection keeps the composer draft. PostgreSQL stores instructions and their assigned model steps for reload, history, branches and Markdown export. Pilot marks a pending instruction as undelivered if the run ends before it is assigned to a model step.

### Agent loop and history

The backend validates model tool calls, routes Fusion calls to the selected adapter, persists results, and sends outcomes back to the model. Record rejected calls and reasons before returning validation feedback. Recoverable errors include execution state and verified edit outcomes. Allow one tool call per model step and 12 work steps per run. Three recoverable work errors require a final answer. Default mode gives checklist updates up to six separate attempts. At the work-step limit, an existing checklist can still be updated within that allowance before answering.

Store each turn regardless of outcome, including the starting document ID, prompt, timestamps, status, answer or error, tool arguments and results, and warning decisions. Replay recent turns in order, up to 32 turns and 64,000 characters of transcript context. Compact large traces and retrieve the original evidence on demand. Re-read current Fusion state before acting on historical CAD observations.

| Backend tool | Contract |
|---|---|
| `read_chat_turn` | Read an earlier turn in the same chat with its outcome and tool evidence. Read up to 8,000 characters per page and follow `next_offset`, or request one attachment by image number. |
| `ask_user` | Ask one focused question and offer up to three choices. Always accept a free-text answer. Pause inline while keeping the run reserved. The first accepted answer resumes the same run and is recorded in its history. Available in Default and Plan. |
| `update_plan` | In Default mode, replace the current run’s checklist for substantial multi-step work. Supply two to eight short steps with pending, in-progress or completed status. At most one step can be in progress. The last valid checklist survives reload and is shown above tool activity. Each run starts with a fresh checklist. |

### Streaming and inline decisions

Each tab viewing an active run receives persisted snapshots and updates over Server-Sent Events keyed by `run_id`. Closing the tab leaves the run and reservation alive. The Pilot streams model text tagged as a final answer. An untagged final answer appears at completion. Reconnecting restores the preview. Completion replaces the preview with the saved answer, and Stop or failure clears it.

Tool rows stay in order as work progresses and show resolved design names where available. **Thinking…** appears between calls. Clarification and required Fusion decisions appear inline. When the answer starts, tool rows fold into a summary and preserve expanded details.

### Stop, disconnect and restart

- **Stop.** Prevent further dispatch. Before a Fusion call is dispatched, release the reservation immediately. After dispatch, keep the run canceling and reserved until the call settles, including across a network drop. Keep the confirmed outcome in the trace. Pending parameter warnings use the restoration rules below.
- **Disconnect.** Socket closure or heartbeat timeout marks the adapter disconnected. Pilot shows the connection state, retains drafts, and disables submission to that adapter. A run needing Fusion waits for the same session. A run with its required CAD results can finish. On reconnect with the resume credential, the backend queries the status of any outstanding dispatched call and uses the adapter’s recorded outcome. A lost acknowledgment alone never causes a second execution.
- **Adapter or Fusion restart.** The in-memory session and outcome record are lost and registration yields a new session. Confirmed results remain in PostgreSQL.
- **Backend restart.** Startup interrupts unfinished runs, marks dispatched or received calls with unresolved outcomes unknown, and closes pending clarifications. The adapter lets accepted work settle before registering again. Where an unresolved CAD edit or state change requires inspection, the Pilot shows operation-specific guidance and the design name when known. Inspect before retrying, and never replay a write to determine its outcome. Recoverable queue entries remain paused. A claimed entry with a journaled provider attempt is treated as an interrupted run.

## Fusion sessions, targeting and edit safety · Implemented

### Adapter protocol

Registration creates an in-memory `adapter_session_id` and private resume credential for one running adapter across Fusion tabs and windows. The adapter reports visible document IDs and names and the active document ID on connection, reconnection and document changes. A document ID lasts for that opening. Equal names can have different IDs. The adapter uses Fusion’s `isVisible` flag, which can include a linked design without a separate tab in the current window. A null active ID clears the prior active design while leaving the adapter selectable.

The network thread receives versioned JSON and signals Fusion’s main thread through a custom event. Calls execute serially. An accepted `execute_tool` gets a receipt and then an outcome associated with the `run_id` and backend-generated `tool_call_id`. A rejected command returns an error. The adapter records accepted outcomes in memory, uses that record for duplicate calls and `get_tool_status`, and the backend persists results before reporting completion.

### Targeting, references and activation

- A run may address multiple open documents. Its implicit target is the active design recorded at submission, or the preserved design context of a queued request. With no active design at submission, ask for the intended design when a target is required. Resolve named targets explicitly. Live UI reads use the state at execution time. The adapter resolves the target before each call and executes directly where Fusion supports the operation in that context.
- An open-document reference contains `{document_id, entity_token}`. A saved-file reference contains `{file_id, entity_token}` and is supported by `inspect_entity`. Capture Fusion’s `entityToken` from the entity to preserve placement context. Pass it unchanged and resolve it in the addressed design using `Design.findEntityByToken`. Calls that need one entity require one match. Zero matches are stale, and multiple matches require a fresh reference. Keep document IDs and entity tokens internal to the harness.
- For `select_entities` on an inactive target, the adapter reports `activation_required` and the run stays reserved. Every viewing Pilot tab names the target and offers **Switch & Continue**. The backend atomically accepts one resume for the run, call and attempt. Duplicate requests return current status. Older Pilot versions use the manual-switch behavior.
- `resume_tool` uses the original IDs and attempt. Resolve the target again, activate it if needed, verify activation, then execute the original call once. If activation fails while the target remains open, pause for fresh confirmation. If the adapter reports a targeted document closed at either check or during a dispatched call, cancel the run, retain completed work and show **Run canceled because “{document_name}” was closed.**
- Before a model change or motion sweep, check `ui.activeCommand`. If it is other than `SelectCommand`, leave the command open, skip the edit and report the blocker. The guard ends runs for blocked parameter edits, joint-limit edits, motion sweeps, component replacements and design saves. Read-only tools skip the edit guard. Interpret Fusion’s return value or exception and verify the resulting state where required.

## CAD tool contracts · Implemented

For paged reads, use the same target and query with the returned continuation. Tool-specific result budgets are measured in compact UTF-8 JSON. Design summaries, selection and entity inspection use a 32 KiB budget including omission counts.

### Open designs, selection and entity inspection

| Tool | Status | Contract |
|---|---|---|
| `get_active_document_name` | Implemented | Read the active Fusion design name at execution time. Return null when no design is active. |
| `list_open_documents` | Implemented | Takes no arguments. Each call reads visible open designs and the active design on Fusion’s main thread. Returns the active ID and each design’s ID, name, `is_saved`, `is_modified`, and `is_read_only`. The flags describe whether Fusion has saved the design before, reports pending changes, and reports its saved file as read-only. Unavailable or inapplicable flags are null. The active ID is null when no design is active. |
| `get_design_summary` | Implemented | Read one open or saved design without activating it. Return its name, length unit, component groups, and solid and surface B-Rep bodies, including root bodies. Group occurrences under each parent by Fusion component identity and report each group’s name and exact count. |
| `get_selection` | Implemented | Takes no arguments. Read the active design and its ordinary canvas or browser-tree selection together on Fusion’s main thread at execution time. Command-dialog inputs are outside its scope. |
| `select_entities` | Implemented | Replace the ordinary selection in the specified active design by default. With `append=true`, preserve the existing order and add missing entities in the requested order. An empty list clears in replacement mode and preserves selection in append mode. Resolve exact document-scoped references before editing. Stop if the active document or command changes. Verify the selection and attempt restoration on failure within the same context. Append rollback removes only attempted additions. Report the observed selection when available. |
| `inspect_entity` | Implemented | Resolve one exact entity reference in its owning design. Return the design name, Fusion type, available label and assembly path, and the properties below. |

- **Design summary budget.** Prioritize group names and exact counts, then placement paths and references in assembly order, then bodies. Return exact omitted group, placement and body counts.
- **Saved-design inspection.** Supply either an open `target_document_id` or an exact saved `file_id` from current-turn discovery. Use the live document, including unsaved changes, if already open. Prefer a unique standalone tab when multiple documents share the file ID. Ask for the exact design if still ambiguous. Otherwise open the latest saved design in the background. Close only a document opened by this operation, including on failure. After a failed close, retain ownership and retry cleanup before the next read of the same file. Preserve a document the engineer has taken over. Saved-file lookups issue file-scoped references for current-turn `inspect_entity` calls. Both reads preserve the active tab and selection.
- **Selection result.** Return `document_id`, `document_name`, exact `total`, ordered `items` and exact `omitted`. Include complete entries in Fusion selection order until the next entry exceeds the budget. Each item contains the Fusion object type, a label drawn from assembly path or name, and an entity reference. An unavailable label or reference is null. Empty selection returns zero counts and the active design ID and name. With no active design, both document fields are null. PostgreSQL keeps the original result. Pilot tool activity shows the design name, counts, types and labels. The agent reports the exact total and describes the returned items.
- **Entity inspection.** Report defining geometry and relationships for faces and edges, and position and connectivity for vertices. Bodies include geometry, material where available and applicable physical properties with calculation accuracy. Occurrences expose placement, visibility, grounding, external-link status and child counts. Identify units and coordinate frame. Relationship lists give exact totals and omission counts.

### Geometry and measurements

| Tool | Status | Contract |
|---|---|---|
| `list_body_faces(body_ref, offset)` | Implemented and verified end to end on macOS | List the faces of one body in an open design using its exact current-turn reference. Each page returns the face count, surface type, area in mm², centroid in design-root mm, and an exact face reference when available. Follow `next_offset` with the same body reference to read more. |
| `list_body_edges(body_ref, offset)` | Implemented and verified end to end on macOS | List the edges of one body in an open design using its exact current-turn reference. Each page returns exact edge references when available, curve types, lengths, and endpoints in design-root mm. Circular edges and arcs also include their center and radius when available. Follow `next_offset` with the same body reference. |
| `list_body_vertices(body_ref, offset)` | Implemented and verified end to end on macOS | List the vertices of one body in an open design using its exact current-turn reference. Each page returns exact vertex references and XYZ positions in design-root mm when available. Follow `next_offset` with the same body reference. |
| `list_body_holes(body_ref, offset)` | Implemented | Read one solid body in an open design, including imported STEP, using its exact current-turn body reference. List verified straight, constant-diameter through-holes and flat-bottom blind holes. Report opening centers, diameter and axial depth in design-root mm, a unit axis from the first opening toward the second opening or floor, and an exact wall reference when available. Report unclassified candidate walls and unreadable faces. Follow `next_offset` with the same body reference. |
| `measure_distance` | Implemented | Use Fusion’s minimum-distance measurement for two references in the same open design. Support faces, edges, vertices, bodies, occurrences and supported sketch or construction geometry. Preserve placement context and ask for a specific occurrence if ambiguous. Return the distance in the design’s length unit and available closest points in design-root coordinates. Zero is a valid minimum. |
| `measure_angle(first, second)` | Implemented and verified end to end on macOS | Take two exact references in the same open design. Support planar faces and straight edges, including mixed pairs. Return Fusion’s native angle in degrees in the design-root frame. Preserve valid zero and obtuse readings and report when Fusion cannot measure the pair. |
| `get_bounding_boxes` | Implemented and verified on macOS | Read axis-aligned XYZ minima and maxima in millimeters in an open design’s root coordinates. With `refs=null`, page through visible solid and surface B-Rep bodies. With explicit document-scoped body or occurrence refs, preserve request order and include hidden geometry. An occurrence’s bounds include descendant bodies. Follow `next_offset` with the same query. Report errors per item and keep replies within 32 KiB. Preserve the active tab and selection. |
| `get_physical_properties` | Implemented and verified end to end on macOS | Measure an open design by document ID, or one occurrence and its descendants by document ID and entity token. Include hidden placements and count each placement separately. Return the document name, occurrence path when applicable, mass in kg, volume in mm³, and center of mass in mm in the design root coordinate system. Reject stale, ambiguous, or non-occurrence tokens. Preserve the active tab and selection. |

### Timeline and sketches

| Tool | Status | Contract |
|---|---|---|
| `list_timeline` | Implemented | Read an open design’s recorded timeline without activating or recomputing it. Filter all entries or warnings/errors before paginating. Return original positions, names, entity types, health and Fusion diagnostics. Report observed warning/error counts, unknown health, unreadable groups and unavailable history. |
| `inspect_feature(feature_ref)` | Implemented | Read recorded settings, available original inputs and associated geometry for a feature. See the feature-specific fields below. |
| `list_sketches` | Implemented | Reports Fusion’s recorded constraint status and available diagnostics for sketches owned by an open design. It supports an underconstrained-only filter, paginates results, and flags incomplete coverage. It is read-only. |
| `list_sketch_entities(sketch_ref, filter, offset, include_relationships)` | Implemented | Reads one open sketch using an exact reference from selection or `list_sketches`. It reports Fusion’s recorded constraint status separately for curves and points, with identifying geometry in sketch-local millimeters. It excludes the implicit origin, marks deferred readings as unverified, and paginates results. With `include_relationships=true`, report constraints and dimensions attached directly to each entity and to a curve’s start, end, or center points where available. Identify shared points, distinguish driving dimensions from reference measurements, and report incomplete attachment lists. |

#### Recorded feature settings

`inspect_feature` reads a feature selected in Fusion or found in the timeline. It preserves the active document and timeline position, reports unavailable or partial history, and distinguishes recorded settings and original inputs from surviving geometry. Original references depend on what Fusion exposes at the current timeline position. Direct-modeling designs can lack recorded history.

| Feature | Details returned where available |
|---|---|
| Extrude | Input profiles or faces, operation, start and extent settings, parameter values and expressions. Distinguish through-all and to-object termination. |
| Fillet | Constant radii, variable-radius stations or chord lengths by edge set, plus readable original inputs and separately identified surviving generated faces. |
| Hole | Recorded dimensions, tip angle, termination, sketch-point count, counterbore or countersink settings and thread settings. |
| Chamfer | Dimensions and expressions per edge set, tangent chaining, flip state where applicable and corner treatment. Original edges require the feature start. Report surviving bevel faces separately. |
| Shell | Inward and outward thickness values and expressions, corner type, tangent chaining and surviving generated faces. Original face and body inputs require the feature start. |
| Rectangular and circular pattern | Quantities, signed dimensions, directions or axis, and symmetry. Distinguish pattern positions from generated objects. Report suppression counts when all flags are readable and the pattern has at most 1,000 positions. Original inputs require the feature start. |
| Revolve | Operation, solid or surface mode, axis and projection setting, input profiles, faces or open-profile curves, signed angles and exact termination targets. Symmetric angles are per side. |
| Mirror | Recorded plane, readable original inputs, requested Combine setting and Fusion diagnostics. |
| Sweep | Source geometry, operation, recorded travel fractions, orientation, taper, twist and ordered path and guide-rail references. |
| Loft | Ordered source sections, rails or centerline, operation, solid or surface mode and applicable end and edge settings. Report whether the loft is closed. |
| Combine | Operation, Keep Tools and new-component status. Return exact original target and tool body references at the feature start when available. |
| Split Body | Extend Splitting Tool setting and exact original body and splitting-tool references at the feature start when available. |
| Thread | Standalone thread settings and associated geometry. Original cylindrical faces require the feature start. Direct modeling omits partial length and offset. |
| Thicken | Signed thickness and expression, symmetry, operation, tangent chaining, corner type and associated geometry. Symmetric thickness is per side. Original inputs require the feature start. Direct modeling exposes associated geometry only. |
| Draft | Signed angles and expressions, symmetry, pull reference, direction flip, tangent chaining and associated geometry. Original faces require the feature start. Direct modeling exposes associated geometry only. Fusion’s draft subtype is unavailable. |
| Rib | Total thickness and expression, symmetry, direction flip, To Next or fixed-distance termination, and depth and expression where available. Original curves and parent sketches require the feature start. Direct modeling exposes associated geometry only. |
| Web | Total thickness and expression, symmetry, direction flip, Extend Curves setting, termination, and fixed-distance depth and expression. At the feature start, report original curves and parent sketches in Fusion’s order. Direct modeling exposes associated geometry only. |
| Offset Face | Signed distance. Original offset faces require the feature start. |
| Scale | Uniform or per-axis factors. Original inputs and pivot require the feature start. |
| Parametric Pipe | Section, wall and travel settings. The ordered original path requires the feature start. |

### Saved files, component links and placements

| Tool | Status | Contract |
|---|---|---|
| `search_designs` | Implemented | Recursively search saved design names and folder paths in the target assembly’s project or a named project in the same hub. Return paths, file IDs and exact version IDs. |
| `list_folder` | Implemented | Browse one folder’s immediate subfolders and saved Fusion designs. Start at the project root. Both discovery tools paginate and report incomplete reads. With no saved target, use the current Data Panel project as the default. |
| `open_saved_design(file_id)` | Implemented | On explicit request, activate the existing standalone tab for an exact discovered saved design, preserving its unsaved changes. If the design is loaded only as an assembly reference or is closed, visibly open its latest saved version once Fusion has finished processing that version. Verify the active tab and return its document ID, version, and unsaved status where available. Preserve parent assembly links. Decline ambiguous matches and stop for inspection when Fusion cannot verify the outcome. Subsequent saved-file inspection prefers a unique standalone tab over a loaded assembly reference. |
| `save_design` | Implemented and verified end to end on macOS | On an explicit save request, save all pending changes to the open design identified by `target_document_id` in its existing file. A tab switch preserves the original target. Report an already-saved design when it has no pending changes. Explain when a first save is required, the file is read-only, or Fusion refuses the save. A confirmed desktop save does not establish that cloud processing has finished. |
| `list_design_configurations(file_id, offset)` | Implemented | Read configuration names and stable row IDs from the latest saved source version Fusion reports for a currently discovered design. Return the exact source version and whether the design is configured. Read metadata without opening the source. Start at 0 and follow `next_offset` with the same file ID. Restart at 0 if the saved version changes. |
| `switch_component_configuration(occurrence_ref, configuration_ref)` | Implemented | On explicit request, switch one independent top-level occurrence to a discovered row from its exact linked source version. Occurrence inspection provides the source and current row. Ask the engineer to update the link if discovery reports a different version. Reject attached joints or rigid groups, pattern membership, and attached or unverifiable assembly constraints. Verify the requested row, target pose, and each sibling’s reference, configuration and pose. Stop for inspection if the outcome cannot be verified. |
| `list_component_links(target_document_id, filter, offset)` | Implemented | Report externally linked occurrences throughout an open design, including nested placements. Show the occurrence path, source design, configuration name where available, and linked and latest saved source versions. Keep source-version comparison separate from Fusion’s per-occurrence out-of-date flag, which is null when unavailable. Mark comparisons unverified while offline. Default to newer or unverified source versions and links Fusion flags as out of date. Provide an all-links filter and page the live inventory within the result budget. Report unreadable occurrences. Read only. |
| `update_component_link(occurrence_ref, expected_update_id)` | Implemented | Preview the latest fully processed source version and all placements sharing a top-level reference owned by the target assembly. If the engineer names one placement and the scope includes others, name the affected placements and ask before applying. Recheck the approved version and placement identities using the preview ID. Pin the version in the active assembly. For a configured link, retain the row, decline a missing row, and resolve the exact generated version in a temporary unsaved Fusion tab that closes before the update. Report verified placement motion and new diagnostics. A healthy joint-driven move can succeed. Leave the assembly unsaved and stop for inspection after an unverified result or a new recompute error. |
| `replace_component` | Implemented | Replace one independently placed, top-level external occurrence using its document-scoped occurrence reference and the exact replacement version ID from discovery. Before editing, check for attached joints and pattern membership. Decline if either is present or cannot be determined. Name any blocking joints. After replacement, verify the new file reference, the target’s placement, and that sibling occurrences retained their references and placements. |
| `insert_linked_component(target_document_id, source_version_id, offset_mm)` | Implemented | On explicit request, insert one linked top-level occurrence into an open, previously saved assembly from an exact, fully processed design version discovered in the same Fusion project. Use the assembly origin for a null offset or an explicit root-frame XYZ offset in mm. Preserve source orientation. Verify exactly one occurrence was added, its link version, and its placement. Leave the assembly unsaved. Stop for inspection if Fusion cannot verify the edit. |
| `set_component_suppression` | Implemented | Suppress or restore one independently placed, top-level occurrence in a parametric design using a tagged, reversible Remove feature. Decline pattern members and occurrences with detected joint or projected-sketch dependencies before editing. The design summary provides exact restore references across saves and reports omissions. If the requested occurrence cannot be identified, leave it unchanged. |
| `set_component_visibility(occurrence_ref, visible)` | Implemented | On explicit request, hide or show one exact top-level placement in the active Fusion design. Verify that other placements retain their visibility, and report both the Browser control state and effective visibility. |
| `set_component_isolation(target)` | Implemented | Isolate one visible top-level or nested placement in the active Fusion design. Exit ends single-placement isolation through Fusion’s native restore behavior and requires no selection. Show a hidden target or exit an existing isolation before isolating a different placement. |

### Assembly, joints and motion

| Tool | Status | Contract |
|---|---|---|
| `list_joints` | Implemented | Page standard and as-built joints across the target design, including nested placements. Report endpoint paths, type, lock and suppression where available, and hinge or slider position and independently enabled limits in degrees or mm. Give design-root `origins_mm` for both sides of a standard joint or the single as-built origin, `motion_axes` with rotation or translation type and unit direction, and `nominal_dof` independent of locks, suppression and other constraints. Use null for unavailable directions. If a repeated or unverified as-built placement makes the position ambiguous, return null with the reason and report geometry, axes and limits independently. |
| `set_joint_limits` | Implemented | Set or remove requested hinge/slider bounds after reading the current limits. Preserve other limits and the assembly pose. Reject ranges excluding the current position and edits to definitions shared by several placements. Verify applied bounds and pose, restore after partial failure, and require inspection if the outcome is uncertain. |
| `check_motion` | Implemented | Sweep one hinge or slider over a range with a positive step and both endpoints, or visit explicit positions in order, including repeats and reversals. Sample within enabled limits and verify each achieved position. Check visible solids against the original-position baseline and report sampled interference and incomplete checks. Report placements moved since the prior sample, comparing the first with the starting pose. Flag a requested position change that moved no placements. The current position is a valid baseline. Decline as-built joints with repeated owners, including through a repeated ancestor, and identify the requested placement because Fusion may move another copy. Restore and verify the initial position on every exit after movement starts. Stop for inspection if restoration is unverified. |
| `check_assembly(target_document_id, checks)` | Implemented | Check the specified open design. A null value runs all six checks. A nonempty list selects from `interference`, `duplicate_placements`, `joint_health`, `suppressed_joints`, `unanchored_groups`, and `constraint_health`. Reject an empty list. Check visible solids for positive-volume overlaps. Find coincident leaf placements of the same part, revision and configuration, including hidden and nested placements. Report joint diagnostics and list suppressed joints as informational. Report connected placement groups without a verified path to the design root through grounding, joints, or rigid groups. Unverified relationships mark the grounding check incomplete and withhold affected findings. Grounding issues report the relationship type, Fusion name, and any verified component paths that fit within the reply budget. Partial paths leave the scope incomplete. Preserve a summary for every requested check and report incomplete coverage separately from findings omitted to fit the reply. |
| `check_target_interference(target_document_id, targets)` | Implemented | One target checks against the visible remainder. Multiple targets check between explicit targets. Reject an empty list. Explicit occurrence targets include hidden and descendant solids. Report positive-volume overlaps with body names, paths and available volumes in mm³, including any incomplete coverage or omitted results. |

**Constraint health.** Check assembly constraints and constraint sets for Fusion warnings and errors. Use the timeline message when the constraint message is unavailable. Include verified component paths where readable without moving the timeline. Count inactive and unreadable entries separately. If assembly-wide inventory fails, return readable top-level diagnostics and mark coverage incomplete.

### Parameters and materials

| Tool | Status | Contract |
|---|---|---|
| `list_parameters` | Implemented | Read numeric user and model parameters from the target design without activating it. Return each name, Fusion expression, Fusion-reported upstream names in `depends_on` (can include indirect dependencies, empty for none, null or absent when unavailable), evaluated value in its reported unit, and owning feature or sketch name when available. Unitless parameters are included. An unavailable value is null. Read up to 100 numeric entries per page, starting at offset zero and continuing with the returned `next_offset` until null. |
| `get_fusion_expression_reference` | Implemented | The backend supplies a compact numeric Fusion Design expression reference on demand. |
| `set_parameter` | Implemented and verified end to end on macOS | Address one numeric parameter by its target document ID and exact current name. Supply the expected current expression and the proposed right-hand-side Fusion expression. |
| `search_materials(query, offset)` | Implemented | Search physical materials by name in Fusion’s loaded libraries. Return exact matches first, include the library for each candidate, and paginate within the reply budget. |
| `set_body_material(body_ref, material_ref, expected_change_id)` | Implemented | Preview the exact library material and every affected placement of one solid body. Ask before changing shared copies when the engineer names just one. Apply only an unchanged, single-use preview in the active design that owns the body. Verify the assigned physical material and report before-and-after mass per body. Linked bodies are edited in their source design. |

**Parameter edits.** Runtime instructions live in `backend/prompts/system.md`. Read the current expression before proposing an edit and use it to identify direct references. If a request can mean replacing a formula or changing its inputs, explain which relationship each choice preserves and ask. Proceed on an explicit choice.

**Parameter writes.** Reject a stale expected expression. Before writing, record the original expression, evaluated value and timeline feature health. Recompute after the edit, read back the expression and value, and compare feature health against the baseline.

- **Failed rebuild or new feature error.** Attempt to restore the original expression, including when a warning becomes an error. Identify the affected feature when Fusion reports it.
- **New warning after a successful rebuild.** Leave the edit applied and show the change, affected features and Fusion messages in Pilot. **Keep edit** accepts the change and resumes the run. **Restore previous expression** restores the parameter. The reservation and decision survive closing the browser. Re-read the parameter before Keep, Restore or Stop. If the expression differs from the edit’s read-back value, preserve the engineer’s expression, end the run and report the change. Otherwise Stop restores the parameter before cancellation settles.
- **Successful rebuild without a new warning or error.** Keep the edit and continue, including when an existing warning stays the same.

After restoration, recompute and verify the original expression, evaluated value and affected feature health against the baseline. Report what requires inspection if restoration or verification fails.

### Verification scope

macOS desktop tests cover document targeting, assembly-context references, selection, measurements and saved-file inspection. Duplicate-placement tests cover hidden and nested occurrences in desktop Fusion. Linked revisions and configured assembly variants have been tested with simulated Fusion objects. The tool tables indicate additional per-tool macOS verification.

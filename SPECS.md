# JusCAD Fusion

**Platforms.** Autodesk Fusion desktop on macOS and Windows.

**Implementation stack · Pending.** The browser Pilot is written in TypeScript. The backend uses Python with FastAPI. The repository contains one Fusion adapter. Fusion on macOS and Windows loads the same Python source files and add-in manifest. Platform-specific installation steps belong outside the add-in.

**Deployment · Pending.** JusCAD supports local development and shared deployment on AWS. The Fusion adapter runs on the engineer’s machine in both environments and connects to a configurable backend address. Both environments use the same agent loop and protocol.

**Local development · Pending.** Starting with the first end-to-end run, the developer starts two servers separately on their machine: the Pilot frontend dev server and the FastAPI backend. Opening the frontend URL loads the browser Pilot, which automatically requests the adapter list from the backend. The adapter connects independently from inside Fusion. The user selects the target adapter in the Pilot.

**Accounts and plans · Pending.** Each JusCAD account represents one engineer working in their own Fusion environment. JusCAD will support free and paid plans. An engineer can open multiple Pilot sessions, such as separate browser tabs, and select an adapter independently in each.

**Shared test environment.** The backend permits account-free access to all connected adapters from any browser Pilot that can reach it. Production requires user accounts and adapter access controls.

**Components · Pending.** The browser Pilot is the initial client for submitting requests and displaying answers. The Fusion adapter is an independently installable add-in that executes CAD tools in its running Fusion instance. The hosted backend runs the agent, holds model-provider credentials, and routes tool calls to the selected adapter.

**Model provider · Pending.** The FastAPI backend calls the OpenAI Responses API and reads `OPENAI_API_KEY` from its environment. Only the backend has access to the key.

**Agent loop · Pending.** The hosted backend owns the agent loop and calls the model through a provider API. The model proposes tool calls or a final answer. The backend validates and dispatches tool calls, records their outcomes, and supplies results to the model. After **Switch & Continue**, the backend resumes the pending tool call without asking the model to generate it again.

## Connections and routing · Pending

1. **Register the adapter.** The adapter opens an outbound WebSocket to the backend. On registration the backend issues a unique `adapter_session_id` and a private resume credential. The adapter keeps both in memory. One session covers the running adapter across document tabs and windows in its Fusion instance.
2. **Reconnect.** The backend keeps an in-memory registry mapping each connected `adapter_session_id` to its current WebSocket. The same adapter can present its resume credential after a network interruption to rebind the session to a new connection. Restarting the adapter creates a new session.
3. **Select a target.** The browser Pilot retrieves connected adapters and their display labels over HTTPS. The user must select one explicitly, even when only one is connected. The browser holds this selection locally. If the selected adapter disconnects, the Pilot shows its status. Choosing a different target requires explicit selection.
4. **Start a run.** The Pilot submits the prompt and selected `adapter_session_id` over HTTPS. The backend verifies the adapter is connected and atomically reserves it when accepting the run. It returns a `run_id` to the Pilot. The run stays bound to that adapter session. The Pilot uses the run ID to follow progress, retrieve the result, or request cancellation.
5. **Execute a tool call.** The backend assigns a `tool_call_id` to each operation and sends the run ID, tool-call ID, tool name, and arguments over the target adapter’s WebSocket. The adapter executes the tool through Fusion and returns its result with both IDs.

**Backend–adapter protocol · Pending.** The backend and adapter exchange versioned JSON messages over WebSocket and check compatibility when connecting. The adapter sends `register` or `reconnect`. The backend sends `execute_tool`, `resume_tool`, or `get_tool_status`.

For each accepted `execute_tool` or `resume_tool` request, the adapter first acknowledges receipt, then reports success, failure, or `activation_required`. A rejected request gets one error reply. All tool replies carry the `run_id` and `tool_call_id`. Resuming a paused call preserves both IDs. After a disconnect, `get_tool_status` returns the call’s current status, recorded outcome, or `unknown`.

**Adapter execution · Pending.** A background thread handles the WebSocket and signals Fusion through a custom event. The main-thread handler resolves the target document for document-specific operations, executes the tool, and records its outcome in memory before the background thread sends the result. A repeated `execute_tool` returns the call’s recorded status or outcome. A `resume_tool` with the same IDs continues the call only while it is waiting for activation. Once it starts resuming, retries return its current status or outcome.

**Active Fusion command · Pending.** Immediately before a model change, the adapter checks `ui.activeCommand`. If a command other than `SelectCommand` is active, the adapter leaves it open, skips the edit, and returns `fusion_command_active` with the command ID. The backend ends the run and the Pilot explains what blocked the edit. Read-only tools skip this check.

## Interface responses · Pending

**Pilot communication · Pending.** The browser Pilot sends prompts, cancellations, and **Switch & Continue** actions to the backend over HTTP. Each request receives an acknowledgment or error. Each tab viewing a run subscribes to Server-Sent Events (SSE) for that `run_id`. On connection or reconnection, the backend sends the current persisted run state, then streams subsequent updates. Closing a tab leaves the run active.

**Unconfirmed submission · Pending.** If the connection drops after Send and before the Pilot receives a `run_id`, the Pilot retains the draft and displays “Couldn’t confirm whether your prompt was sent.” On reconnect, it shows the selected adapter’s active and recent runs, including runs completed during the outage. The user can open a run or explicitly resend the draft. The Pilot never resends it automatically.

| Interface | Response contract |
|---|---|
| Pilot ↔ backend | Submission returns a run ID or a rejection. Continue acknowledges whether the waiting call has started resuming. Subsequent run updates report progress, waits, and the eventual outcome. |
| Backend ↔ model provider | A model turn returns a final answer, a proposed tool call, or a provider error. The backend supplies the outcome of an executed tool call on the next model turn. |
| Backend ↔ adapter | Execute and resume responses identify the run and original tool call. The adapter reports a result, a failure, or a required action such as document activation. Loss of an acknowledgment does not establish failure. |
| Adapter ↔ Fusion | The adapter interprets each API’s return value or exception and, where necessary, verifies the resulting CAD state before reporting the tool outcome. |
| Backend ↔ run store (internal) | The backend persists a completed tool result before reporting completion to the Pilot. |

## Run concurrency · Pending

**Tool-call ordering.** Each adapter executes one CAD tool call at a time, in order, including calls from the same run.

Multiple Pilot sessions can select the same adapter without reserving it. Each adapter admits one active run at a time, including read-only runs and runs targeting different documents, because its documents share Fusion’s active tab. While the adapter is reserved, the backend immediately rejects another submission with **Adapter busy** and does not queue it. Separate adapters can run in parallel.

The reservation belongs to the run. It survives a Pilot tab closing and stays in effect while the run is paused at **Switch & Continue**. The backend releases it on completion or failure. On cancellation it stops dispatching new tool calls and waits for any in-flight CAD operation to settle before admitting another run on that adapter session.

**New Pilot** always opens a fresh browser Pilot with an empty draft. If the selected adapter is busy, a banner at the top reads **This adapter is busy.** Its **Open active run in a new tab** link opens the existing run by `run_id` in a separate browser tab. The user can keep drafting in the fresh Pilot. When the adapter becomes free, the banner clears and Send becomes available. The draft is sent only when the user submits it.

## Document targeting · Pending

Document IDs are internal to the harness. The backend tracks active-document changes without forwarding them to the Pilot. The Pilot shows a document name when the engineer needs it to make a decision or understand an outcome, such as **Switch & Continue** or a cancellation because the target closed.

**Document targeting.** The adapter reports its active document ID to the backend on connection, reconnection, and each change of active document. The Pilot submits the prompt and selected adapter session ID. When the backend accepts the run, it records the latest active document ID reported by that adapter as the run’s fixed starting context.

When no design is active, the adapter reports a null active document ID and the backend clears the previous ID. The adapter remains selectable. Tools that require an active design use the existing failure response.

The adapter exposes the open documents in its Fusion instance, including their names, IDs, and active status. Each ID identifies one open document for the lifetime of that opening. A run can target multiple documents. Each document-specific tool call names its `target_document_id`. A live UI query such as `get_active_document_name()` takes no target ID.

**Execution.** The adapter resolves the target immediately before the operation. It proceeds directly when supported. If the target is open and must be activated, the Pilot names it and shows **Switch & Continue**. On click, the adapter checks the ID again, activates the target if needed, verifies it is active, and resumes only the blocked operation. If activation fails while the target is still open, the operation stays paused.

**Switch & Continue across browser tabs.** When the adapter reports that activation is required, the backend records the original tool call as waiting. The Pilot sends the run ID and tool-call ID on Continue and immediately disables the clicked button. The backend accepts Continue only for that pending activation, atomically marks the call as resuming, and sends one resume command. Duplicate clicks and network retries return the current status. All Pilots viewing the run remove the button when they receive the resuming state. A fresh Pilot displaying only the busy banner has no Continue button.

**Closed target.** If either check finds the target closed, the backend cancels the run. The Pilot displays the template **Run canceled because “{document_name}” was closed.** A reopened document receives a new ID. Completed steps remain in the run record.

## Run records and interruptions · Pending

**Run store · Pending.** The backend persists run and tool-call records in PostgreSQL in both environments. It creates a run and reserves its adapter in one transaction. A database constraint enforces at most one active run per adapter session, including paused runs.

The backend persists each run’s ID, prompt, target adapter session ID, starting document ID, status, timestamps, and final answer or error. For each tool call it records the tool-call ID, name, arguments, dispatch status, and confirmed result or error. The Pilot can retrieve active or completed run state after a refresh or reconnect. Individual streamed text fragments may remain transient.

**Disconnect and waiting.** A socket closure or WebSocket heartbeat timeout marks the adapter **Disconnected**. The Pilot shows that status, keeps any draft, and disables Send for that adapter. A run that needs Fusion shows **Waiting for Fusion to reconnect** and keeps the adapter reserved. A run that already has all its CAD results can finish offline. Cancel remains available and stops further dispatch. An in-flight edit retains an unknown outcome until confirmed. Elapsed time alone never fails the run or retries an edit. When the same session reconnects, the backend checks outstanding tool-call status before proceeding.

The adapter keeps tool-call status and outcomes in memory for the lifetime of its session, keyed by `tool_call_id`. If the connection drops before the backend receives the edit’s outcome, the backend records the outcome as unknown, even if it received the initial receipt. When the same adapter session reconnects, the backend requests the original call’s status. The adapter reports its status or recorded outcome without executing the edit again.

Restarting Fusion or the adapter clears this in-memory record and starts a new session. Outcomes already confirmed by the backend remain in the run record. If the backend lacks a confirmed outcome for a dispatched edit, the Pilot directs the user to inspect the design before retrying. The new session cannot take over the old run.

**Unexpected backend restart · Pending.** The backend persists each CAD edit’s tool-call ID and arguments before dispatch. On restart, it marks unfinished runs interrupted and preserves confirmed results. If a dispatched edit has no confirmed outcome, the Pilot identifies the edit and target document for inspection. The adapter lets previously accepted operations settle before registering a fresh session. The backend never automatically repeats an uncertain edit.

**Planned deployment · Pending.** The single backend process stops accepting new runs, keeps existing connections open, and gives active runs a bounded interval to finish. At the deadline, it stops dispatching tool calls, preserves confirmed results, and marks unfinished runs interrupted. Clients reconnect after the replacement process starts. A paused run cannot hold up deployment indefinitely.

## First end-to-end test · Pending

The user asks, “What is the name of the design I currently have open in Fusion?” The model calls `get_active_document_name()`. The adapter reads the active document name from Fusion at execution time, and the backend returns the answer to the client. The run trace records the tool call and result.

**Acceptance.** Test with Fusion on macOS and Windows. For each platform, select its adapter in the browser Pilot and submit the query. Switch to a differently named design in that Fusion instance and repeat. Each answer must match the document active when the tool executes.


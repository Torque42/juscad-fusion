import MarkdownIt from "markdown-it";

type Reading = {expression: string; value: number; unit: string | null};
type EditWarning = {
  document_name: string; before: Reading; current: Reading; issues: {feature: string; message: string}[];
  reason?: string; command_id?: string;
};
type Activation = {attempt: number; document_name: string; reason: string; resuming: boolean};
type ToolCall = {tool_call_id: string; name: string; status: string; arguments: {name?: string; apply?: boolean};
  result: unknown; error: string | null; warning?: EditWarning | null; decision?: string | null;
  activation?: Activation | null; updated_at?: string};
export type Turn = {
  run_id: string; conversation_id: string; adapter_session_id: string; prompt: string;
  conversation_title?: string;
  requested_model?: string | null; requested_reasoning_effort?: string | null; response_model?: string | null;
  status: string; answer: string | null; error: string | null; updated_at?: string;
  tool_calls: ToolCall[];
};
export function active(turn?: Turn) {
  return !!turn && ["running", "waiting_for_fusion", "canceling"].includes(turn.status);
}
function turnRevision(turn: Turn) {
  return JSON.stringify([turn.status, turn.updated_at, turn.response_model,
    turn.tool_calls.map(call => [call.tool_call_id, call.status, call.updated_at])]);
}
export function unchangedFinishedTurn(article: HTMLElement | undefined, turn: Turn) {
  return !active(turn) && article?.dataset.run === turn.run_id && article.dataset.revision === turnRevision(turn);
}
const markdown = new MarkdownIt({html: false}).disable("image");
const phases: Record<string, string> = {
  running: "Working…", waiting_for_fusion: "Waiting for Fusion to reconnect…",
  canceling: "Stopping after the current tool call…", canceled: "Stopped",
  failed: "Request failed", interrupted: "Interrupted by a backend restart",
};
const toolStatuses: Record<string, string> = {
  pending: "Queued", dispatched: "Dispatched", received: "Received by adapter",
  unknown: "Outcome unknown", completed: "Completed", failed: "Failed",
};
const inFlightToolStatuses = ["dispatched", "received", "unknown"];

function node(tag: string, cls: string, text: string) {
  const el = document.createElement(tag);
  el.className = cls;
  el.textContent = text;
  return el;
}
function warningCard(turn: Turn, call: ToolCall, warning: EditWarning) {
  const card = node("section", "edit-warning", "");
  card.setAttribute("aria-label", "Parameter edit warning");
  card.append(node("strong", "", `${call.arguments.name} · ${warning.document_name}`));
  const display = (r: Reading) => r.expression + " (" + r.value + (r.unit ? " " + r.unit : "") + ")";
  card.append(node("p", "", `Applied ${display(warning.current)}. Previous expression: ${display(warning.before)}.`));
  for (const issue of warning.issues) card.append(node("p", "", issue.feature + " — " + issue.message));
  if (warning.reason === "fusion_command_active")
    card.append(node("p", "", `Finish the active Fusion command (${warning.command_id}) and retry.`));
  if (warning.reason === "fusion_event_unavailable")
    card.append(node("p", "", "Fusion could not receive the decision. Retry when Fusion is ready."));
  if (warning.reason === "document_unavailable")
    card.append(node("p", "", "Fusion could not verify the target tab. Try again once the tab is available."));
  if (call.decision) {
    card.append(node("p", "", call.decision === "keep" ? "Keeping the edit…" : "Restoring the previous expression…"));
  } else {
    const choices = turn.status === "canceling" ? [["cancel", "Retry restoration"]] :
      [["keep", "Keep edit"], ["restore", "Restore previous expression"]];
    for (const [choice, label] of choices) {
      const button = node("button", "", label) as HTMLButtonElement;
      button.type = "button";
      button.dataset.decision = choice;
      button.dataset.call = call.tool_call_id;
      card.append(button);
    }
  }
  return card;
}

function activationCard(turn: Turn, call: ToolCall, activation: Activation) {
  const card = node("section", "edit-warning", "");
  card.setAttribute("aria-label", "Fusion design switch");
  card.append(node("strong", "", `Switch to “${activation.document_name}”`));
  if (activation.resuming) {
    const status = node("p", "", "Switching designs…");
    status.setAttribute("role", "status");
    card.append(status);
    return card;
  }
  const guidance: Record<string, string> = {
    activation_failed: "Fusion could not switch to this design. Try again when it is ready.",
    fusion_command_active: "Finish the active command in Fusion, then try again.",
    document_unavailable: "Fusion could not verify the target tab. Try again once the tab is available.",
    fusion_event_unavailable: "Fusion could not receive the request. Try again when Fusion is ready.",
  };
  card.append(node("p", "", guidance[activation.reason] ?? "Fusion needs this design active to apply the selection."));
  const button = node("button", "", "Switch & Continue") as HTMLButtonElement;
  button.type = "button";
  button.dataset.decision = "resume";
  button.dataset.call = call.tool_call_id;
  button.dataset.attempt = String(activation.attempt);
  button.disabled = turn.status !== "running";
  card.append(button);
  return card;
}

function responseActions(markdownSource: string, responseModel?: string | null) {
  const actions = node("div", "response-actions", "");
  const copy = document.createElement("button");
  copy.type = "button";
  copy.textContent = "Copy response";
  const status = node("span", "", "");
  status.setAttribute("role", "status");
  copy.addEventListener("click", async () => {
    if (copy.getAttribute("aria-disabled") === "true") return;
    copy.setAttribute("aria-disabled", "true");
    status.textContent = "";
    try {
      await navigator.clipboard.writeText(markdownSource);
      status.textContent = "Copied";
    } catch {
      status.textContent = "Couldn’t copy response.";
    } finally {
      copy.removeAttribute("aria-disabled");
    }
  });
  actions.append(copy);
  if (responseModel) actions.append(node("span", "response-model", responseModel));
  actions.append(status);
  return actions;
}

function toolActivity(turn: Turn, previous?: HTMLElement) {
  const activity = document.createElement("details");
  activity.className = "tool-activity";
  const previousActivity = previous?.querySelector<HTMLDetailsElement>("details.tool-activity");
  activity.open = previousActivity?.open ?? false;
  const expandedCalls = new Set(Array.from(
    previousActivity?.querySelectorAll<HTMLDetailsElement>(".tool-call[open]") ?? [],
    row => row.dataset.call,
  ));
  const count = turn.tool_calls.length;
  activity.append(node("summary", "", count === 1 ? "1 tool call" : count + " tool calls"));

  for (const tool of turn.tool_calls) {
    const row = document.createElement("details");
    row.className = "tool-call";
    row.dataset.call = tool.tool_call_id;
    row.open = expandedCalls.has(tool.tool_call_id);
    const name = tool.name.replaceAll("_", " ").trim();
    let status = toolStatuses[tool.status] ?? tool.status;
    if (active(turn) && inFlightToolStatuses.includes(tool.status)) {
      if (tool.activation) status = tool.activation.resuming ? "Resuming" : "Waiting for design switch";
      else if (tool.warning) status = tool.decision ? "Applying decision" : "Waiting for edit decision";
    }
    const summary = node("summary", "", "");
    const labels = node("span", "tool-call-labels", "");
    labels.append(node("span", "tool-call-name", name.charAt(0).toUpperCase() + name.slice(1)),
                  node("span", "", status));
    summary.append(labels);

    const showResult = tool.result !== null &&
      (!tool.error || ["select_entities", "update_component_link"].includes(tool.name));
    const data = [tool.name + " · " + tool.status, tool.error,
                  showResult ? JSON.stringify(tool.result, null, 2) : null].filter(Boolean).join("\n");
    row.append(summary, node("pre", "", data));
    activity.append(row);
  }
  return activity;
}

export function renderTurn(turn: Turn, previous?: HTMLElement): HTMLElement {
  const article = document.createElement("article");
  article.dataset.run = turn.run_id;
  article.dataset.revision = turnRevision(turn);
  const label = node("div", "agent-label", "JusCAD");
  const mark = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(mark.namespaceURI, "use");
  use.setAttribute("href", "#mark");
  mark.setAttribute("aria-hidden", "true");
  mark.append(use);
  label.prepend(mark);
  article.append(node("div", "question", turn.prompt), label);
  if (turn.tool_calls.length) article.append(toolActivity(turn, previous));
  const pending = turn.tool_calls.find(c => c.warning && inFlightToolStatuses.includes(c.status));
  if (pending?.warning && active(turn)) article.append(warningCard(turn, pending, pending.warning));
  const switching = active(turn) && turn.tool_calls.find(c => c.activation && inFlightToolStatuses.includes(c.status));
  if (switching && switching.activation) article.append(activationCard(turn, switching, switching.activation));
  if (turn.answer) {
    const answer = node("div", "response", "");
    answer.innerHTML = markdown.render(turn.answer);
    // Keep the open conversation available when following a reference.
    for (const link of answer.querySelectorAll("a")) {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
    article.append(answer, responseActions(turn.answer, turn.response_model));
  }
  if (turn.status !== "completed" && !((pending || switching) && turn.status === "running")) {
    const lastCall = turn.tool_calls.at(-1);
    const tool = lastCall?.name ?? "";
    const applyingPreview = ["update_component_link", "set_body_material"].includes(tool) && lastCall?.arguments.apply;
    const fusionPhase = tool === "open_saved_design" ? "Opening in Fusion…" :
      (applyingPreview || ["set_parameter", "set_joint_limits", "replace_component", "insert_linked_component", "switch_component_configuration", "set_component_suppression", "set_component_visibility", "set_component_isolation", "check_motion", "save_design"].includes(tool)
        ? "Updating Fusion…" : "Reading from Fusion…");
    const phase = turn.status === "running" && turn.tool_calls.some(c => ["dispatched","received"].includes(c.status))
      ? fusionPhase : phases[turn.status] ?? turn.status;
    const toolErrors: Record<string, string> = {
      measurement_different_documents: "Select two entities in the same Fusion design.",
      measurement_placement_required: "Select the specific component placement in the assembly and retry.",
      unsupported_measurement: "Fusion cannot measure this entity type. Select measurable geometry and retry.",
      measurement_unavailable: "Fusion could not measure the minimum distance for this pair of entities.",
      measurement_units_unavailable: "Fusion could not convert the distance to the design’s length unit.",
      physical_properties_occurrence_required: "Select a specific component placement in the assembly and retry.",
      physical_properties_unavailable: "Fusion could not calculate physical properties for this target.",
      entity_stale: "Fusion could no longer find that entity. Select it again and retry.",
      entity_ambiguous: "That reference now matches multiple entities. Select the intended one and retry.",
    };
    const message = toolErrors[turn.error ?? ""] ?? (turn.status === "canceled" && turn.error?.startsWith("Run canceled because ")
      ? turn.error : phase + (turn.error ? " · " + (/^[a-z_]+$/.test(turn.error) ? turn.error.replaceAll("_", " ") : turn.error) : ""));
    const status = node("p", "phase", message);
    status.setAttribute("role", "status");
    article.append(status);
  }
  return article;
}

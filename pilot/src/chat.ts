import "katex/dist/katex.min.css";
import {answerMarkdown} from "./answer-markdown";
import {transcriptImages, type ChatImage} from "./chat-images";

type Reading = {expression: string; value: number; unit: string | null};
type EditWarning = {
  document_name: string; before: Reading; current: Reading; issues: {feature: string; message: string}[];
  reason?: string; command_id?: string;
};
type Activation = {attempt: number; document_name: string; reason: string; resuming: boolean};
type ToolCall = {tool_call_id: string; name: string; status: string;
  arguments: {name?: string; apply?: boolean; question?: string; options?: string[]};
  result: unknown; error: string | null; document_name?: string | null; warning?: EditWarning | null; decision?: string | null;
  activation?: Activation | null; updated_at?: string};
export type RunMode = "default" | "plan";
type ProgressStep = {step: string; status: "pending" | "in_progress" | "completed"};
type SteeringMessage = {id: string; prompt: string; model_step: number | null};
export type Turn = {
  run_id: string; conversation_id: string; adapter_session_id: string; prompt: string;
  conversation_title?: string;
  conversation_archived?: boolean;
  requested_model?: string | null; requested_reasoning_effort?: string | null; response_model?: string | null;
  requested_mode?: RunMode;
  status: string; answer: string | null; error: string | null; updated_at?: string;
  answer_preview?: string;
  images?: ChatImage[];
  progress_plan?: ProgressStep[];
  steering?: SteeringMessage[];
  tool_calls: ToolCall[];
};
export function active(turn?: Turn) {
  return !!turn && ["running", "waiting_for_fusion", "canceling"].includes(turn.status);
}
function turnRevision(turn: Turn) {
  return JSON.stringify([turn.status, turn.updated_at, turn.response_model, turn.requested_mode,
    turn.progress_plan, turn.steering, turn.tool_calls.map(call => [call.tool_call_id, call.status, call.document_name, call.updated_at])]);
}
function waitingForAnswer(turn: Turn, call: ToolCall) {
  return turn.status === "running" && call.name === "ask_user" && call.status === "pending";
}
export function canReuseTurn(article: HTMLElement | undefined, turn: Turn) {
  return (!active(turn) || turn.tool_calls.some(call => waitingForAnswer(turn, call))) &&
    article?.dataset.run === turn.run_id && article.dataset.revision === turnRevision(turn);
}
const phases: Record<string, string> = {
  running: "Thinking…", waiting_for_fusion: "Waiting for Fusion to reconnect…",
  canceling: "Stopping after the current tool call…", canceled: "Stopped",
  failed: "Request failed", interrupted: "Interrupted by a backend restart",
};
const toolStatuses: Record<string, string> = {
  pending: "Queued", dispatched: "Dispatched", received: "Received by adapter",
  unknown: "Outcome unknown", completed: "Completed", failed: "Failed",
};
const inFlightToolStatuses = ["dispatched", "received", "unknown"];

function toolAction(call: ToolCall) {
  const specific: Record<string, string> = {
    get_active_document_name: "Checking the active design", get_design_summary: "Inspecting the design",
    get_bounding_boxes: "Measuring bounds",
    get_selection: "Reading the Fusion selection", get_physical_properties: "Calculating physical properties",
    get_fusion_expression_reference: "Looking up Fusion expression syntax", read_chat_turn: "Looking up an earlier chat turn",
    check_motion: "Checking joint motion", check_assembly: "Checking the assembly",
    check_target_interference: "Checking for interference", check_duplicate_placements: "Checking for duplicate placements",
    replace_component: "Replacing a component", insert_linked_component: "Inserting a linked component",
    open_saved_design: "Opening a saved design", save_design: "Saving the design",
    set_component_suppression: "Changing component suppression", set_component_visibility: "Changing component visibility",
    set_component_isolation: "Changing component isolation",
    set_parameter: call.arguments.name ? `Changing ${call.arguments.name}` : "Changing a design parameter",
    update_component_link: call.arguments.apply ? "Updating a component link" : "Checking a component link update",
    set_body_material: call.arguments.apply ? "Assigning a body material" : "Checking a body material assignment",
  };
  if (specific[call.name]) return specific[call.name];
  const [verb, ...object] = call.name.split("_");
  const verbs: Record<string, string> = {list: "Listing", inspect: "Inspecting", measure: "Measuring", get: "Reading",
    select: "Selecting", set: "Changing", switch: "Switching", search: "Searching for", check: "Checking"};
  return verbs[verb] ? `${verbs[verb]} ${object.join(" ")}` : `Running ${call.name.replaceAll("_", " ")}`;
}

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

function clarificationCard(turn: Turn, call: ToolCall) {
  const {question, options} = call.arguments;
  if (!question || !Array.isArray(options)) return;
  if (!waitingForAnswer(turn, call)) {
    const card = node("section", "clarification", "");
    const result = call.result as {answer?: string} | null;
    card.append(node("p", "clarification-question", question),
      node("p", "clarification-answer", result?.answer ? "You answered: " + result.answer : "Question closed."));
    return card;
  }

  const form = document.createElement("form");
  form.className = "clarification";
  form.dataset.clarification = call.tool_call_id;
  const fields = document.createElement("fieldset");
  fields.append(node("legend", "clarification-question", question));
  if (options.length) {
    const choices = node("div", "clarification-options", "");
    for (const option of options) {
      const button = node("button", "", option) as HTMLButtonElement;
      button.type = "button";
      button.dataset.clarificationOption = "";
      button.value = option;
      choices.append(button);
    }
    fields.append(choices);
  }
  const custom = node("div", "clarification-custom", "");
  const input = document.createElement("input");
  input.name = "answer";
  input.placeholder = "Type an answer";
  input.setAttribute("aria-label", "Type an answer");
  input.maxLength = 2000;
  input.required = true;
  const send = node("button", "", "Send answer") as HTMLButtonElement;
  send.type = "submit";
  custom.append(input, send);
  fields.append(custom);
  const notice = node("p", "clarification-notice", "");
  notice.setAttribute("role", "status");
  form.append(fields, notice);
  return form;
}

function responseAction(label: string, icon: string) {
  const control = node("span", "reply-action", "");
  const tooltip = node("span", "reply-action-tooltip", label);
  tooltip.setAttribute("aria-hidden", "true");
  const button = document.createElement("button");
  button.type = "button";
  button.setAttribute("aria-label", label);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("aria-hidden", "true");
  const glyph = document.createElementNS(svg.namespaceURI, "use");
  glyph.setAttribute("href", icon);
  svg.append(glyph);
  button.append(svg);
  control.append(button, tooltip);
  return {control, button, glyph, tooltip};
}

function responseActions(turn: Turn) {
  const actions = node("div", "response-actions", "");
  const answer = turn.answer;
  if (answer) {
    const {control, button: copy, glyph, tooltip} = responseAction("Copy response", "#copy-reply");
    const status = node("span", "response-copy-status", "");
    status.setAttribute("role", "status");
    let resetAfter: number | undefined;
    const reset = () => {
      glyph.setAttribute("href", "#copy-reply");
      tooltip.textContent = "Copy response";
      status.textContent = "";
      status.classList.remove("copy-error");
    };
    copy.addEventListener("click", async () => {
      if (copy.getAttribute("aria-disabled") === "true") return;
      copy.setAttribute("aria-disabled", "true");
      window.clearTimeout(resetAfter);
      reset();
      try {
        await navigator.clipboard.writeText(answer);
        glyph.setAttribute("href", "#reply-copied");
        tooltip.textContent = "Copied";
        status.textContent = "Copied";
        resetAfter = window.setTimeout(reset, 1600);
      } catch {
        status.classList.add("copy-error");
        status.textContent = "Couldn’t copy response.";
      } finally {
        copy.removeAttribute("aria-disabled");
      }
    });
    actions.append(control, status);
  }
  if (turn.status === "completed") {
    const {control, button: branch} = responseAction("Branch from here", "#branch-reply");
    branch.dataset.fork = "";
    branch.setAttribute("aria-description", "Start a new chat through this turn using Fusion’s current design.");
    actions.append(control);
  }
  if (turn.response_model) actions.append(node("span", "response-model", turn.response_model));
  return actions;
}

function toolActivity(turn: Turn, live: boolean, current: ToolCall | undefined, previous?: HTMLElement) {
  const activity = document.createElement("details");
  activity.className = "tool-activity";
  activity.classList.toggle("tool-activity-live", live);
  const previousActivity = previous?.querySelector<HTMLDetailsElement>("details.tool-activity");
  const expandedCalls = new Set(Array.from(
    previousActivity?.querySelectorAll<HTMLDetailsElement>(".tool-call[open]") ?? [],
    row => row.dataset.call,
  ));
  const keepOpen = previousActivity?.classList.contains("tool-activity-live")
    ? expandedCalls.size > 0 || previousActivity.contains(document.activeElement)
    : previousActivity?.open ?? false;
  activity.open = live || keepOpen;
  const count = turn.tool_calls.length;
  const summary = node("summary", "tool-summary", "");
  summary.hidden = live;
  const failed = turn.tool_calls.filter(call => call.status === "failed").length;
  const unknown = turn.tool_calls.filter(call => call.status === "unknown").length;
  const counts = [`${count} tool ${count === 1 ? "call" : "calls"}`];
  if (failed) counts.push(`${failed} failed`);
  if (unknown) counts.push(`${unknown} unconfirmed`);
  summary.append(node("span", "tool-count", counts.join(" · ")));
  activity.append(summary);

  for (const tool of turn.tool_calls) {
    const row = document.createElement("details");
    row.className = "tool-call";
    row.dataset.call = tool.tool_call_id;
    row.open = expandedCalls.has(tool.tool_call_id);
    const clarification = tool.name === "ask_user";
    const awaitingAnswer = waitingForAnswer(turn, tool);
    const working = live && turn.status === "running" && tool === current && !awaitingAnswer;
    const name = clarification ? "Clarification" : tool.name.replaceAll("_", " ").trim();
    let status = awaitingAnswer ? "Waiting for your answer" : toolStatuses[tool.status] ?? tool.status;
    if (active(turn) && inFlightToolStatuses.includes(tool.status)) {
      if (tool.activation) status = tool.activation.resuming ? "Resuming" : "Waiting for design switch";
      else if (tool.warning) status = tool.decision ? "Applying decision" : "Waiting for edit decision";
    }
    const summary = node("summary", "", "");
    const labels = node("span", "tool-call-labels", "");
    const action = working
      ? (tool.status === "unknown" ? "Checking Fusion for the tool result…" : toolAction(tool) + "…")
      : name.charAt(0).toUpperCase() + name.slice(1);
    labels.append(node("span", "tool-call-name", action));
    if (tool.document_name) labels.append(node("span", "tool-call-design", tool.document_name));
    labels.append(node("span", "", status));
    if (working || awaitingAnswer) labels.setAttribute("role", "status");
    summary.append(labels);

    const showResult = !clarification && tool.result !== null &&
      (!tool.error || ["select_entities", "update_component_link"].includes(tool.name));
    const data = [tool.error,
                  showResult ? JSON.stringify(tool.result, null, 2) : null].filter(Boolean).join("\n");
    if (data) {
      row.append(summary, node("pre", "", data));
      activity.append(row);
    } else {
      const line = node("div", "tool-call tool-call-without-details", "");
      line.append(labels);
      activity.append(line);
    }
  }
  return activity;
}

export function renderAnswer(answer: HTMLElement, source: string, preview = false) {
  answer.innerHTML = answerMarkdown.render(source);
  for (const link of answer.querySelectorAll("a")) {
    if (preview) link.replaceWith(...link.childNodes);
    else {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
  }
}

function progressChecklist(steps: ProgressStep[], live: boolean) {
  const checklist = node("div", "run-progress", "");
  const list = document.createElement("ol");
  list.setAttribute("role", "list");
  list.setAttribute("aria-label", "Run progress");
  const statuses = {pending: "Pending", in_progress: live ? "In progress" : "Unfinished", completed: "Done"};
  for (const {step, status} of steps) {
    const row = node("li", "run-progress-step", "");
    row.dataset.status = status;
    if (live && status === "in_progress") row.setAttribute("aria-current", "step");
    row.append(node("span", "run-progress-label", step), node("span", "run-progress-status", statuses[status]));
    list.append(row);
  }
  checklist.append(node("div", "run-progress-title", "Progress"), list);
  return checklist;
}

export function renderTurn(turn: Turn, previous?: HTMLElement): HTMLElement {
  const article = document.createElement("article");
  article.dataset.run = turn.run_id;
  article.dataset.conversation = turn.conversation_id;
  article.dataset.revision = turnRevision(turn);
  const label = node("div", "agent-label", "JusCAD");
  const mark = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(mark.namespaceURI, "use");
  use.setAttribute("href", "#mark");
  mark.setAttribute("aria-hidden", "true");
  mark.append(use);
  label.prepend(mark);
  if (turn.requested_mode === "plan") label.append(node("span", "plan-label", "Plan"));
  const question = node("div", "question", turn.prompt);
  if (turn.images?.length) question.append(transcriptImages(turn.run_id, turn.images));
  article.append(question);
  for (const instruction of turn.steering ?? []) {
    const status = instruction.model_step !== null ? "Run instruction" :
      active(turn) ? "Run instruction · Pending" : "Run instruction · Run ended before delivery";
    const correction = node("div", "question run-instruction", "");
    correction.append(node("div", "run-instruction-label", status), node("div", "", instruction.prompt));
    article.append(correction);
  }
  article.append(label);
  if (turn.progress_plan?.length) article.append(progressChecklist(turn.progress_plan, active(turn)));
  const pending = turn.tool_calls.find(c => c.warning && inFlightToolStatuses.includes(c.status));
  const switching = active(turn) && turn.tool_calls.find(c => c.activation && inFlightToolStatuses.includes(c.status));
  const preview = turn.status === "running" && !turn.tool_calls.some(call => waitingForAnswer(turn, call))
    ? turn.answer_preview : undefined;
  const live = active(turn) && !preview;
  const current = turn.tool_calls.find(c => ["pending", "dispatched", "received"].includes(c.status) ||
    (c.status === "unknown" && c.error === null && c.result === null));
  if (turn.tool_calls.length) article.append(toolActivity(turn, live, current, previous));
  if (pending?.warning && active(turn)) article.append(warningCard(turn, pending, pending.warning));
  if (switching && switching.activation) article.append(activationCard(turn, switching, switching.activation));
  for (const call of turn.tool_calls) {
    if (call.name !== "ask_user") continue;
    const retained = waitingForAnswer(turn, call)
      ? previous?.querySelector(`form[data-clarification="${CSS.escape(call.tool_call_id)}"]`) : null;
    const card = retained ?? clarificationCard(turn, call);
    if (card) article.append(card);
  }
  if (live && (turn.status !== "running" || !(current || pending || switching))) {
    const status = node("p", "phase tool-live", phases[turn.status]);
    status.setAttribute("role", "status");
    article.append(status);
  }
  if (turn.answer || preview) {
    const answer = node("div", preview ? "response response-preview" : "response", "");
    renderAnswer(answer, turn.answer ?? preview ?? "", !!preview);
    article.append(answer);
  }
  if (!active(turn) && turn.status !== "completed") {
    const phase = phases[turn.status] ?? turn.status;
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
  if (turn.answer || turn.status === "completed") article.append(responseActions(turn));
  return article;
}

import MarkdownIt from "markdown-it";

export type Turn = {
  run_id: string; conversation_id: string; adapter_session_id: string; prompt: string;
  status: string; answer: string | null; error: string | null;
  tool_calls: {name: string; status: string; result: unknown; error: string | null}[];
};
export function active(turn?: Turn) {
  return !!turn && ["running", "waiting_for_fusion", "canceling"].includes(turn.status);
}
const markdown = new MarkdownIt({html: false}).disable("image");
const phases: Record<string, string> = {
  running: "Working…", waiting_for_fusion: "Waiting for Fusion to reconnect…",
  canceling: "Stopping after the current tool call…", canceled: "Stopped",
  failed: "Request failed", interrupted: "Interrupted by a backend restart",
};
function node(tag: string, cls: string, text: string) {
  const el = document.createElement(tag);
  el.className = cls;
  el.textContent = text;
  return el;
}
export function renderTurn(turn: Turn, previous?: HTMLElement): HTMLElement {
  const article = document.createElement("article");
  article.dataset.run = turn.run_id;
  const label = node("div", "agent-label", "JusCAD");
  const mark = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(mark.namespaceURI, "use");
  use.setAttribute("href", "#mark");
  mark.setAttribute("aria-hidden", "true");
  mark.append(use);
  label.prepend(mark);
  article.append(node("div", "question", turn.prompt), label);
  if (turn.tool_calls.length) {
    const detail = document.createElement("details");
    detail.open = previous?.querySelector("details")?.open ?? false;
    detail.append(node("summary", "", turn.tool_calls.length === 1 ? "1 tool call" : turn.tool_calls.length + " tool calls"));
    for (const tool of turn.tool_calls) {
      const data = tool.error ?? (tool.result === null ? "" : JSON.stringify(tool.result, null, 2));
      detail.append(node("pre", "", tool.name + " · " + tool.status + (data ? "\n" + data : "")));
    }
    article.append(detail);
  }
  if (turn.answer) {
    const answer = node("div", "response", "");
    answer.innerHTML = markdown.render(turn.answer);
    // Keep the open conversation available when following a reference.
    for (const link of answer.querySelectorAll("a")) {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
    article.append(answer);
  }
  if (turn.status !== "completed") {
    const phase = turn.status === "running" && turn.tool_calls.some(c => ["dispatched","received"].includes(c.status))
      ? "Reading from Fusion…" : phases[turn.status] ?? turn.status;
    const toolErrors: Record<string, string> = {
      measurement_different_documents: "Select two entities in the same Fusion design.",
      measurement_placement_required: "Select the specific component placement in the assembly and retry.",
      unsupported_measurement: "Fusion cannot measure this entity type. Select measurable geometry and retry.",
      measurement_unavailable: "Fusion could not measure the minimum distance for this pair of entities.",
      measurement_units_unavailable: "Fusion could not convert the distance to the design’s length unit.",
      entity_stale: "Fusion could no longer find that entity. Select it again and retry.",
      entity_ambiguous: "That reference now matches multiple entities. Select the intended one and retry.",
    };
    const message = toolErrors[turn.error ?? ""] ?? (turn.status === "canceled" && turn.error?.startsWith("Run canceled because ")
      ? turn.error : phase + (turn.error ? " · " + turn.error.replaceAll("_", " ") : ""));
    const status = node("p", "phase", message);
    status.setAttribute("role", "status");
    article.append(status);
  }
  return article;
}

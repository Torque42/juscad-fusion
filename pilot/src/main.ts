import "./style.css";

type Adapter = {adapter_session_id: string; label: string; status: string; active_run_id?: string};
type Tool = {name: string; status: string; result: unknown; error: string | null};
type Run = {prompt: string; status: string; answer: string | null; error: string | null; tool_calls: Tool[]};

function element<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error("Missing element " + id);
  return node as T;
}
const select = element<HTMLSelectElement>("adapter");
const prompt = element<HTMLTextAreaElement>("prompt");
const send = element<HTMLButtonElement>("send");
const error = element("error");
const runUrl = (id: string) => "/?run=" + encodeURIComponent(id);
let adapters: Adapter[] = [];
let submitting = false;
let online = false;

async function request(path: string, init?: RequestInit) {
  const response = await fetch("/api" + path, {cache: "no-store", ...init});
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(typeof body.detail === "string" ? body.detail : "Backend returned HTTP " + response.status);
  }
  return response.json();
}

function updateComposer() {
  const selected = adapters.find(a => a.adapter_session_id === select.value);
  const busy = selected?.active_run_id;
  element("busy").hidden = !busy;
  if (busy) element<HTMLAnchorElement>("active").href = runUrl(busy);
  select.disabled = submitting;
  prompt.readOnly = submitting;
  send.disabled = submitting || !online || !selected || selected.status !== "connected" || !!busy || !prompt.value.trim();
  element("connection").textContent = !online ? "Waiting for backend connection…" :
    selected?.status === "connected" ? "Connected" : select.value ? "Disconnected · waiting for Fusion to reconnect" :
    adapters.length ? "Choose the Fusion instance to work with." : "Waiting for a Fusion adapter…";
}

async function discover() {
  try {
    const list: Adapter[] = await request("/adapters");
    const id = select.value;
    if (id && !list.some(a => a.adapter_session_id === id)) {
      const response = await fetch("/api/adapters/" + encodeURIComponent(id), {cache: "no-store"});
      if (response.ok) list.push(await response.json());
      else if (response.status !== 404) throw new Error("Adapter status unavailable");
      if (select.value !== id) return;
    }
    const previous = select.selectedOptions[0]?.text;
    const options = [new Option("Select an adapter", "")];
    for (const a of list) options.push(new Option(a.label + " · " + a.adapter_session_id.slice(0, 6), a.adapter_session_id));
    if (id && !list.some(a => a.adapter_session_id === id)) options.push(new Option(previous, id));
    if (JSON.stringify(list) !== JSON.stringify(adapters) || !online) {
      select.replaceChildren(...options);
      select.value = id;
    }
    adapters = list;
    online = true;
  } catch {
    online = false;
    adapters = [];
  }
  updateComposer();
}
async function pollAdapters() {
  await discover();
  window.setTimeout(pollAdapters, 1200);
}

element("form").addEventListener("submit", async e => {
  e.preventDefault();
  if (send.disabled) return;
  submitting = true;
  updateComposer();
  error.textContent = "";
  try {
    const reply = await request("/runs", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({adapter_session_id: select.value, prompt: prompt.value})});
    location.assign(runUrl(reply.run_id));
  } catch (failure) {
    error.textContent = failure instanceof TypeError ? "Couldn’t confirm whether your prompt was sent. Your draft is still here." :
      String(failure instanceof Error ? failure.message : failure);
    await discover();
    submitting = false;
    updateComposer();
  }
});
prompt.addEventListener("keydown", e => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    if (!e.repeat && !send.disabled) element<HTMLFormElement>("form").requestSubmit();
  }
});
prompt.addEventListener("input", updateComposer);
select.addEventListener("change", updateComposer);

const cancel = element<HTMLButtonElement>("cancel");
let cancelPending = false;
function render(run: Run) {
  const terminal = ["completed", "failed", "interrupted", "canceled"].includes(run.status);
  cancel.hidden = terminal || run.status === "canceling";
  cancel.disabled = cancelPending;
  const phases: Record<string,string> = {running:"Running", waiting_for_fusion:"Waiting for Fusion to reconnect",
    canceling:"Canceling · waiting for Fusion to settle the tool call", canceled:"Canceled", completed:"Completed", failed:"Failed", interrupted:"Interrupted"};
  element("phase").textContent = phases[run.status] ?? run.status;
  element("question").textContent = run.prompt;
  element("trace").hidden = !run.tool_calls.length;
  element("calls").replaceChildren(...run.tool_calls.map(call => {
    const row = document.createElement("li");
    const label = document.createElement("code");
    label.textContent = call.name + "()";
    row.append(label, " · " + call.status);
    if (call.result !== null) row.append("\n" + JSON.stringify(call.result));
    if (call.error) row.append("\n" + call.error);
    return row;
  }));
  element("output").hidden = run.answer === null;
  element("answer").textContent = run.answer;
  error.textContent = run.error?.replaceAll("_", " ") ?? "";
  return terminal;
}

async function viewRun(id: string) {
  element("compose").hidden = true;
  element("run").hidden = false;
  const path = "/runs/" + encodeURIComponent(id);
  cancel.onclick = async () => {
    cancelPending = true;
    cancel.disabled = true;
    try {
      await request(path + "/cancel", {method: "POST"});
    } catch {
      error.textContent = "Couldn’t confirm cancellation. You can retry.";
    } finally {
      cancelPending = false;
      cancel.disabled = false;
    }
  };
  const stream = new EventSource("/api" + path + "/events");
  element("phase").textContent = "Loading run…";
  stream.onmessage = e => {
    if (render(JSON.parse(e.data))) stream.close();
  };
  stream.onerror = async () => {
    if (stream.readyState !== EventSource.CLOSED) {
      element("phase").textContent = "Connection lost · reconnecting…";
      return;
    }
    try {
      if (render(await request(path))) return;
      error.textContent = "Run updates stopped. Refresh to reconnect.";
    } catch (failure) {
      error.textContent = failure instanceof Error ? failure.message : "Unable to load run";
    }
    element("phase").textContent = "Run updates unavailable";
  };
}
const id = new URLSearchParams(location.search).get("run");
if (id) void viewRun(id);
else void pollAdapters();

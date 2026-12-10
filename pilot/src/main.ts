import "./style.css";
import {active, renderTurn, unchangedFinishedTurn, type Turn} from "./chat";

type Adapter = {adapter_session_id: string; label: string; active_run_id?: string};
type Recent = {conversation_id: string; title: string; last_run_id: string};
function el<T extends HTMLElement = HTMLElement>(id: string): T {
  return document.getElementById(id) as T;
}
const select = el<HTMLSelectElement>("adapter"), prompt = el<HTMLTextAreaElement>("prompt");
const form = el<HTMLFormElement>("form"), send = el<HTMLButtonElement>("send"), stop = el<HTMLButtonElement>("stop");
const feed = el("feed"), turns = el("turns"), error = el("error"), connection = el("connection");
const chatSearch = el<HTMLInputElement>("chat-search"), searchStatus = el("chat-search-status");
const url = (id: string) => "/?chat=" + encodeURIComponent(id);
let chat: string | null = null, latest: Turn | undefined;
let routeVersion = 0;
let adapters: Adapter[] = [], recents: Recent[] = [], online = false, loaded = false;
let searchMatches: Recent[] | null = null;
let searchRequest: AbortController | undefined, searchTimer: number | undefined;
let sending = false, stopping = false, stream: EventSource | null = null, watching = "";
let discoveryError = "";
let streamOffline = false, lastList = "", lastOptions = "", loadingHistory = false;

function diagnostic(event: string, fields: Record<string, unknown>) {
  console.info("JusCAD", {time: new Date().toISOString(), event, ...fields});
}

window.addEventListener("error", e => {
  diagnostic("pilot.error", {conversation_id: chat, run_id: latest?.run_id, error_type: e.error?.name,
    line: e.lineno, column: e.colno});
});
window.addEventListener("unhandledrejection", e => {
  diagnostic("pilot.unhandled_rejection", {conversation_id: chat, run_id: latest?.run_id,
    error_type: e.reason instanceof Error ? e.reason.name : typeof e.reason});
});

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const method = init?.method ?? "GET";
  const polling = path === "/adapters" || path === "/conversations";
  const headers = new Headers(init?.headers);
  const request_id = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");
  headers.set("X-Request-ID", request_id);
  const started = performance.now();
  if (!polling) diagnostic("api.start", {method, path, request_id});
  let response: Response;
  try {
    response = await fetch("/api" + path, {cache: "no-store", ...init, headers});
  } catch (failure) {
    if (!polling && !init?.signal?.aborted) diagnostic("api.unreachable", {method, path, request_id});
    throw failure;
  }
  if (!polling) diagnostic("api.response", {method, path, request_id, status: response.status,
    duration_ms: Math.round(performance.now() - started)});
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === "string" ? data.detail : "Backend returned HTTP " + response.status);
  }
  try {
    return await response.json();
  } catch (failure) {
    if (!init?.signal?.aborted) diagnostic("api.invalid_json", {method, path, request_id, status: response.status});
    throw failure;
  }
}

turns.addEventListener("click", async event => {
  const button = (event.target as Element).closest<HTMLButtonElement>("button[data-decision]");
  const id = button?.closest<HTMLElement>("article")?.dataset.run;
  if (!button || !id || latest?.run_id !== id) return;
  const choices = button.parentElement!.querySelectorAll("button");
  choices.forEach(b => b.disabled = true);
  const version = routeVersion;
  try {
    const call = "/calls/" + encodeURIComponent(button.dataset.call!);
    const path = button.dataset.decision === "cancel" ? "/cancel" : button.dataset.decision === "resume" ?
      call + "/resume/" + encodeURIComponent(button.dataset.attempt!) : call + "/decisions/" + button.dataset.decision;
    await request("/runs/" + encodeURIComponent(id) + path, {method: "POST"});
    if (version === routeVersion) error.textContent = "";
  } catch (e) {
    if (version === routeVersion) error.textContent = (e as Error).message;
    choices.forEach(b => b.disabled = false);
  }
});

function draftKey() { return "juscad.draft." + (chat ?? "new"); }
function fit() {
  prompt.style.height = "auto";
  prompt.style.height = Math.min(prompt.scrollHeight, 160) + "px";
}
function controls() {
  const adapter = adapters.find(a => a.adapter_session_id === select.value);
  const current = active(latest);
  const busy = adapter?.active_run_id;
  const elsewhere = !!busy && busy !== latest?.run_id;
  el("busy").hidden = !elsewhere;
  if (elsewhere) el<HTMLAnchorElement>("active").href = "/?run=" + encodeURIComponent(busy);
  select.disabled = current || sending || !loaded;
  prompt.readOnly = sending;
  stop.hidden = !current;
  stop.disabled = stopping || latest?.status === "canceling";
  send.hidden = current;
  send.disabled = sending || current || !loaded || !online || !adapter || elsewhere || !prompt.value.trim();
  el("dot").classList.toggle("connected", online && !!adapter);
  connection.textContent = loadingHistory && !loaded ? "Opening chat…" : !online ? discoveryError || "Connecting to the backend…" : streamOffline ? "Reconnecting to live updates…" :
    select.value && !adapter ? "Fusion disconnected. Waiting for reconnection or another instance." :
    !adapters.length ? "Waiting for Fusion. Start the JusCAD adapter in Fusion to connect." :
    !adapter ? "Choose a Fusion instance above to send a message." : sending ? "Sending…" : "";
}

function updateTurns(update: () => void) {
  const focused = document.activeElement;
  const details = focused?.matches(".tool-activity summary") && turns.contains(focused)
    ? focused.parentElement : null;
  const runId = details?.closest<HTMLElement>("article")?.dataset.run;
  const callId = details?.dataset.call;
  update();
  if (!runId || focused?.isConnected) return;
  const article = turns.querySelector(`article[data-run="${CSS.escape(runId)}"]`);
  const summary = callId === undefined ? "details.tool-activity > summary" :
    `details.tool-call[data-call="${CSS.escape(callId)}"] > summary`;
  article?.querySelector<HTMLElement>(summary)?.focus({preventScroll:true});
}

function applyTurn(turn: Turn, forceScroll = false) {
  const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 90;
  const previous = turns.lastElementChild as HTMLElement | null;
  const replacing = previous && previous.dataset.run === turn.run_id;
  const next = renderTurn(turn, replacing ? previous : undefined);
  if (replacing) updateTurns(() => previous.replaceWith(next));
  else turns.append(next);
  latest = turn;
  el("empty").hidden = true;
  if (forceScroll || atBottom) feed.scrollTop = feed.scrollHeight;
}
function watch() {
  const id = active(latest) ? latest!.run_id : "";
  if (id === watching && (!stream || stream.readyState !== EventSource.CLOSED)) return;
  stream?.close();
  stream = null;
  watching = id;
  streamOffline = false;
  if (!id) return;
  const source = new EventSource("/api/runs/" + encodeURIComponent(id) + "/events");
  stream = source;
  source.onopen = () => {
    if (stream === source) diagnostic("stream.open", {run_id: id});
  };
  source.onmessage = event => {
    if (stream !== source) return;
    if (streamOffline) diagnostic("stream.recovered", {run_id: id});
    streamOffline = false;
    let turn: Turn;
    try {
      turn = JSON.parse(event.data);
    } catch {
      diagnostic("stream.invalid_json", {run_id: id});
      return;
    }
    if (turn.status !== latest?.status) diagnostic("run.state", {run_id: id, status: turn.status});
    if (!active(turn)) diagnostic("run.finished", {run_id: id, status: turn.status, calls: turn.tool_calls.length});
    applyTurn(turn);
    watch();
    controls();
  };
  source.onerror = () => {
    if (stream === source && !streamOffline) {
      diagnostic("stream.disconnected", {run_id: id});
      streamOffline = true;
      controls();
    }
  };
}
function renderChatList() {
  const list = searchMatches ?? recents;
  const stamp = JSON.stringify(list.map(c => [c.conversation_id,c.title])) + chat;
  if (stamp === lastList) return;
  lastList = stamp;
  el("chats").replaceChildren(...list.map(c => {
    const a = document.createElement("a");
    a.href = url(c.conversation_id);
    a.textContent = chatTitle(c.title);
    a.title = c.title;
    if (chat === c.conversation_id) a.setAttribute("aria-current", "page");
    return a;
  }));
}

async function searchChats(query: string, signal: AbortSignal) {
  try {
    const matches = await request<Recent[]>("/conversations/search", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({query}), signal,
    });
    if (signal.aborted) return;
    searchMatches = matches;
    searchStatus.textContent = matches.length ? "" : "No matching chats.";
    renderChatList();
  } catch {
    if (!signal.aborted) searchStatus.textContent = "Couldn’t search chats. Change the search to try again.";
  }
}

chatSearch.oninput = () => {
  window.clearTimeout(searchTimer);
  searchRequest?.abort();
  const query = chatSearch.value.trim();
  searchMatches = query ? [] : null;
  el("chat-list-heading").textContent = query ? "Search results" : "Recent chats";
  searchStatus.textContent = query ? "Searching chats…" : "";
  renderChatList();
  if (!query) return;
  searchRequest = new AbortController();
  const {signal} = searchRequest;
  searchTimer = window.setTimeout(() => { void searchChats(query, signal); }, 200);
};

function showAdapters() {
  const id = select.value;
  const options = adapters.map(a => [a.adapter_session_id, a.label + " · " + a.adapter_session_id.slice(0,6)]);
  if (id && !options.some(([key]) => key === id)) options.push([id, "Offline · " + id.slice(0,6)]);
  const stamp = JSON.stringify(options);
  if (stamp === lastOptions) return;
  lastOptions = stamp;
  select.replaceChildren(new Option("Select Fusion instance", ""), ...options.map(([key,label]) => new Option(label, key)));
  select.value = id;
}
function restoreAdapter(id: string) {
  if (!Array.from(select.options).some(o => o.value === id)) select.add(new Option("Fusion · " + id.slice(0,6), id));
  select.value = id;
  lastOptions = "";
  showAdapters();
}
function chatTitle(prompt: string) {
  const line = prompt.trim().replace(/\s+/g, " ");
  return line.length <= 64 ? line : line.slice(0, 61).trimEnd() + "…";
}
function title(text: string) {
  el("title").textContent = text;
  document.title = text + " · JusCAD";
}
async function loadChat(id: string) {
  const version = routeVersion;
  loadingHistory = true;
  controls();
  const old = latest;
  try {
    const history = await request<Turn[]>("/conversations/" + encodeURIComponent(id));
    if (version !== routeVersion || sending || latest !== old) return;
    const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 90;
    const last = history.at(-1)!;
    const existing = Array.from(turns.children) as HTMLElement[];
    const previousTurns = new Map(existing.map(article => [article.dataset.run, article]));
    // Keep finished turns mounted during background refreshes so their controls retain focus and feedback.
    const changed = history.findIndex((turn, index) => !unchangedFinishedTurn(existing[index], turn));
    const keep = changed === -1 ? history.length : changed;
    const replacements = history.slice(keep).map(turn => renderTurn(turn, previousTurns.get(turn.run_id)));
    updateTurns(() => {
      for (const article of existing.slice(keep)) article.remove();
      turns.append(...replacements);
    });
    latest = last;
    if (!loaded || active(last) || !select.value) restoreAdapter(last.adapter_session_id);
    loaded = true;
    title(chatTitle(history[0].prompt));
    el("empty").hidden = true;
    if (!old || atBottom) feed.scrollTop = feed.scrollHeight;
    watch();
    error.textContent = "";
  } catch (failure) {
    if (version !== routeVersion) return;
    diagnostic("chat.load_failed", {conversation_id: id, error_type: failure instanceof Error ? failure.name : typeof failure});
    if (!loaded) {
      turns.replaceChildren();
      el("empty").hidden = true;
      title("Chat unavailable");
    }
    error.textContent = (failure as Error).message;
  } finally {
    if (version === routeVersion) {
      loadingHistory = false;
      controls();
    }
  }
}
async function refresh() {
  // Capture the route before the fetch: a first submission can establish a chat meanwhile.
  const route = chat;
  try {
    const [instances, list] = await Promise.all([request<Adapter[]>("/adapters"), request<Recent[]>("/conversations")]);
    adapters = instances;
    if (!online) diagnostic("backend.connected", {});
    online = true;
    showAdapters();
    recents = list;
    renderChatList();
    const lastId = list.find(c => c.conversation_id === chat)?.last_run_id;
    if (route && route === chat && !sending && !loadingHistory &&
        (!loaded || (lastId && lastId !== latest?.run_id) || streamOffline)) {
      await loadChat(route);
    }
  } catch (failure) {
    if (online || !discoveryError) diagnostic("backend.unavailable", {});
    online = false;
    discoveryError = failure instanceof TypeError ? "Backend disconnected. Reconnecting…" :
      "Chat service unavailable. " + (failure as Error).message;
  }
  controls();
}
async function poll() {
  await refresh();
  window.setTimeout(poll, 2000);
}
form.onsubmit = async event => {
  event.preventDefault();
  if (send.disabled || sending) return;
  const version = routeVersion;
  const text = prompt.value, adapter = select.value, key = draftKey();
  sending = true;
  controls();
  error.textContent = "";
  try {
    const reply = await request<{run_id: string; conversation_id: string}>("/runs", {
      method: "POST", headers: {"Content-Type": "application/json", "X-JusCAD-Activation": "1"},
      body: JSON.stringify({adapter_session_id: adapter, prompt: text, conversation_id: chat}),
    });
    diagnostic("run.accepted", {run_id: reply.run_id, conversation_id: reply.conversation_id, adapter_session_id: adapter});
    if (sessionStorage.getItem(key) === text) sessionStorage.removeItem(key);
    if (version !== routeVersion) return;
    if (!chat) {
      chat = reply.conversation_id;
      window.history.replaceState(null, "", url(chat));
      title(chatTitle(text));
    }
    prompt.value = "";
    fit();
    applyTurn({run_id: reply.run_id, conversation_id: chat, adapter_session_id: adapter, prompt: text,
      status:"running", answer:null, error:null, tool_calls:[]}, true);
    recents = [{conversation_id: chat, title: el("title").textContent!, last_run_id:reply.run_id},
      ...recents.filter(c => c.conversation_id !== chat)];
    renderChatList();
    watch();
  } catch (failure) {
    if (version !== routeVersion) return;
    error.textContent = failure instanceof TypeError ? "Couldn’t confirm delivery. Check recent chats before sending again. Your draft is saved." : (failure as Error).message;
  } finally {
    if (version === routeVersion) {
      sending = false;
      controls();
      prompt.focus();
    }
  }
};
stop.onclick = async () => {
  if (!latest || stop.disabled) return;
  const version = routeVersion;
  stopping = true;
  controls();
  try { await request("/runs/" + encodeURIComponent(latest.run_id) + "/cancel", {method:"POST"}); }
  catch { if (version === routeVersion) error.textContent = "Couldn’t confirm the stop request. You can try again."; }
  finally { if (version === routeVersion) { stopping = false; controls(); } }
};
select.onchange = () => {
  diagnostic("adapter.selected", {adapter_session_id: select.value, conversation_id: chat});
  controls();
};
prompt.oninput = () => { sessionStorage.setItem(draftKey(), prompt.value); fit(); controls(); };
prompt.onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    if (!event.repeat && !send.disabled) form.requestSubmit();
  }
};

const mobile = matchMedia("(max-width:720px)");
function nav(toggle = false) {
  const cls = mobile.matches ? "nav-open" : "nav-closed";
  if (toggle) document.body.classList.toggle(cls);
  el("menu").setAttribute("aria-expanded", String(mobile.matches === document.body.classList.contains(cls)));
}
el("menu").onclick = () => nav(true);
el("scrim").onclick = () => { nav(true); el("menu").focus(); };
document.onkeydown = e => { if (e.key === "Escape" && document.body.classList.contains("nav-open") && mobile.matches) el("scrim").click(); };
mobile.addEventListener("change", () => nav());
nav();
function theme(value: string) {
  document.documentElement.dataset.theme = value;
  const label = "Switch to " + (value === "night" ? "day" : "night") + " theme";
  el("theme").title = label;
  el("theme").setAttribute("aria-label", label);
}
theme(localStorage.getItem("juscad.theme") ?? (matchMedia("(prefers-color-scheme:dark)").matches ? "night" : "day"));
el("theme").onclick = () => {
  const value = document.documentElement.dataset.theme === "night" ? "day" : "night";
  theme(value);
  localStorage.setItem("juscad.theme", value);
};

function openChat(id: string | null) {
  const initial = routeVersion === 0;
  routeVersion++;
  chat = id;
  latest = undefined;
  watch();
  sending = false;
  stopping = false;
  loadingHistory = false;
  loaded = !id;
  error.textContent = "";
  select.value = "";
  prompt.value = sessionStorage.getItem(draftKey()) ?? "";
  fit();
  renderChatList();
  if (id) {
    if (initial) {
      el("empty").hidden = true;
      title("Opening chat…");
    }
    // Keep the last view painted until the incoming transcript can replace it in one update.
    void loadChat(id);
  } else {
    turns.replaceChildren();
    el("empty").hidden = false;
    title("New chat");
  }
  controls();
}

el("sidebar").addEventListener("click", event => {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
  if (!link) return;
  event.preventDefault();
  if (mobile.matches && document.body.classList.contains("nav-open")) {
    nav(true);
    el("menu").focus();
  }
  if (link.href === location.href) return;
  window.history.pushState(null, "", link.href);
  openChat(new URL(link.href).searchParams.get("chat"));
});

async function readRoute() {
  const params = new URLSearchParams(location.search);
  const legacy = params.get("run");
  if (legacy && !params.has("chat")) {
    const version = ++routeVersion;
    try {
      const turn = await request<Turn>("/runs/" + encodeURIComponent(legacy));
      if (version !== routeVersion) return;
      window.history.replaceState(null, "", url(turn.conversation_id));
      openChat(turn.conversation_id);
    } catch (failure) {
      if (version === routeVersion) error.textContent = (failure as Error).message;
    }
  } else {
    openChat(params.get("chat"));
  }
}
window.addEventListener("popstate", () => { void readRoute(); });
void readRoute();
void poll();

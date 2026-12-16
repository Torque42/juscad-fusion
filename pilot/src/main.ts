import "./style.css";
import {active, canReuseTurn, renderAnswer, renderTurn, type RunMode, type Turn} from "./chat";
import {createModelMenu, createRunModeMenu, type ModelChoice} from "./composer-menus";
import {createImageComposer, encodeImages, type ChatImage} from "./chat-images";
import {chatMarkdown, chatMarkdownFilename} from "./chat-export";
import {createFollowups, type Followup} from "./followups";

type Adapter = {adapter_session_id: string; label: string; active_run_id?: string; active_document_name?: string};
type Recent = {conversation_id: string; title: string; custom_title?: string | null; last_run_id: string; updated_at?: string};
type Sidebar = {
  chats: Recent[];
  current_archived: boolean | null;
  current_last_run_id: string | null;
  current_queue?: Followup[];
  archive_revision: string;
};
type ModelCatalogue = {default_model: string; models: ModelChoice[]};
type SubmittedPrompt = Pick<Turn, "run_id" | "prompt">;
function el<T extends HTMLElement = HTMLElement>(id: string): T {
  return document.getElementById(id) as T;
}
const select = el<HTMLSelectElement>("adapter"), prompt = el<HTMLTextAreaElement>("prompt");
const form = el<HTMLFormElement>("form"), send = el<HTMLButtonElement>("send"), stop = el<HTMLButtonElement>("stop");
const steer = el<HTMLButtonElement>("steer");
const composer = el("composer"), imageComposer = createImageComposer(composer, prompt, updateSteerButton);
const feed = el("feed"), turns = el("turns"), error = el("error"), connection = el("connection");
const jumpToLatest = el<HTMLButtonElement>("jump-to-latest");
const activeDesign = el("active-design"), activeDesignLabel = el("active-design-label");
const activeDesignName = el("active-design-name");
const chatSearch = el<HTMLInputElement>("chat-search"), searchStatus = el("chat-search-status");
const chatList = el("chats"), chatActions = el("chat-actions");
const actionStatus = el("chat-action-status"), renameChat = el<HTMLButtonElement>("rename-chat");
const copyChatLink = el<HTMLButtonElement>("copy-chat-link");
const downloadChat = el<HTMLButtonElement>("download-chat");
const renameDialog = el<HTMLDialogElement>("rename-dialog"), renameForm = el<HTMLFormElement>("rename-form");
const renameTitle = el<HTMLInputElement>("rename-title"), renameSave = el<HTMLButtonElement>("rename-save");
const renameCancel = el<HTMLButtonElement>("rename-cancel"), renameError = el("rename-error");
const archiveChat = el<HTMLButtonElement>("archive-chat"), restoreCurrent = el<HTMLButtonElement>("restore-current-chat");
const layout = el("layout"), settingsPage = el("settings-page"), settingsButton = el("settings-button");
const archivesNav = el<HTMLAnchorElement>("archives-nav"), archivesSearch = el<HTMLInputElement>("archives-search");
const archivesList = el("archives-list"), archivesStatus = el("archives-status"), archivesEmpty = el("archives-empty");
const retryArchives = el("retry-archives");
const archiveDate = new Intl.DateTimeFormat(undefined, {dateStyle:"medium", timeStyle:"short"});
const url = (id: string) => "/?chat=" + encodeURIComponent(id);
let chat: string | null = null, latest: Turn | undefined;
let modelCatalogue: ModelCatalogue | undefined;
let nextMode: RunMode | undefined;
let nextModel: string | undefined;
let nextEffort: string | undefined;
let modelRefreshAt = 0;
let submittedPrompts: SubmittedPrompt[] = [];
let recalledPrompt: {runId: string; value: string} | undefined;
let routeVersion = 0;
let titleVersion = 0, currentTitleVersion = 0, renameDialogVersion = 0, actionNoticeTimer: number | undefined;
let actionNoticeVersion = 0;
let renameInFlight = false;
let currentCustomTitle: string | null = null;
let actionTarget: Recent | null = null, actionTrigger: HTMLButtonElement | null = null;
let renameTarget: string | null = null;
let currentArchived: boolean | undefined;
let archiveVersion = 0, archiveChange = false;
let lastArchiveRevision: string | undefined;
let archivesRequest: AbortController | undefined;
let feedScrollBeforeSettings: number | undefined;
let adapters: Adapter[] = [], recents: Recent[] = [], online = false, loaded = false;
let searchMatches: Recent[] | null = null;
let searchRequest: AbortController | undefined, searchTimer: number | undefined;
let sending = false, stopping = false, stream: EventSource | null = null, watching = "";
const pendingSubmissions = new Set<string>();
const pendingForks = new Set<string>();
let previewFrame = 0;
let discoveryError = "";
let streamOffline = false, lastList = "", lastOptions = "", loadingHistory = false;
let queued: Followup[] = [];
let queueRead = 0, latestQueueRead = 0;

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
  const polling = method === "GET" && (path === "/adapters" || path === "/conversations/sidebar" ||
    path.startsWith("/conversations/sidebar?"));
  const headers = new Headers(init?.headers);
  const request_id = headers.get("X-Request-ID") ?? requestId();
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
    const failure = new Error(typeof data.detail === "string" ? data.detail : "Backend returned HTTP " + response.status);
    throw Object.assign(failure, {status: response.status});
  }
  try {
    return await response.json();
  } catch (failure) {
    if (!init?.signal?.aborted) diagnostic("api.invalid_json", {method, path, request_id, status: response.status});
    throw failure;
  }
}

function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
}

function queuePath(id: string) {
  return "/conversations/" + encodeURIComponent(chat!) + "/queue/" + encodeURIComponent(id);
}
const followups = createFollowups(
  id => request(queuePath(id)),
  async (id, method, text) => {
    const version = routeVersion;
    const path = queuePath(id);
    await request(path + (method === "POST" ? "/resume" : ""), {
      method,
      ...(text !== undefined ? {headers: {"Content-Type": "application/json"}, body: JSON.stringify({prompt: text})} : {}),
    });
    if (version !== routeVersion) return;
    error.textContent = "";
    latestQueueRead = queueRead;
    await refresh();
  },
  failure => { error.textContent = failure instanceof Error ? failure.message : "Couldn’t update the queue."; },
);

async function answerClarification(form: HTMLFormElement, text: string) {
  const run = form.closest("article")?.dataset.run;
  const call = form.dataset.clarification;
  if (!form.isConnected || !run || !call || latest?.run_id !== run || latest.status !== "running") return;
  const fields = form.querySelector("fieldset")!;
  const notice = form.querySelector(".clarification-notice")!;
  if (fields.disabled) return;
  const answer = text.trim();
  if (!answer) {
    notice.textContent = "Enter an answer.";
    return;
  }
  fields.disabled = true;
  notice.textContent = "Sending answer…";
  const signal = AbortSignal.timeout(10000);
  try {
    await request(`/runs/${encodeURIComponent(run)}/calls/${encodeURIComponent(call)}/answer`, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({answer}), signal,
    });
  } catch (failure) {
    fields.disabled = false;
    notice.textContent = signal.aborted || failure instanceof TypeError
      ? "Couldn’t confirm your answer. Try again."
      : (failure as Error).message;
  }
}

turns.addEventListener("submit", event => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || !form.dataset.clarification) return;
  event.preventDefault();
  const input = form.elements.namedItem("answer") as HTMLInputElement;
  void answerClarification(form, input.value);
});

turns.addEventListener("click", async event => {
  const target = event.target as Element;
  const branch = target.closest<HTMLButtonElement>("button[data-fork]");
  if (branch) {
    await forkChat(branch);
    return;
  }
  const option = target.closest<HTMLButtonElement>("button[data-clarification-option]");
  if (option?.form) {
    await answerClarification(option.form, option.value);
    return;
  }
  const button = target.closest<HTMLButtonElement>("button[data-decision]");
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

async function forkChat(button: HTMLButtonElement) {
  const article = button.closest("article");
  const run = article?.dataset.run, source = article?.dataset.conversation;
  if (!loaded || !run || !source || source !== chat || pendingForks.has(source)) return;
  const version = routeVersion, sourceUrl = location.href;
  pendingForks.add(source);
  button.disabled = true;
  try {
    const fork = await request<{conversation_id: string}>(
      "/conversations/" + encodeURIComponent(source) + "/fork/" + encodeURIComponent(run), {method: "POST"});
    if (chatSearch.value.trim()) refreshChatSearch(true);
    if (version !== routeVersion || location.href !== sourceUrl) {
      void refresh();
      return;
    }
    history.pushState(null, "", url(fork.conversation_id));
    openChat(fork.conversation_id);
    el("title").focus({preventScroll:true});
  } catch (failure) {
    if (version === routeVersion && location.href === sourceUrl) {
      error.textContent = failure instanceof TypeError
        ? "Couldn’t confirm that the branch was created. Check recent chats before trying again."
        : (failure as Error).message;
    }
  } finally {
    pendingForks.delete(source);
    button.disabled = false;
  }
}

function draftKey() { return "juscad.draft." + (chat ?? "new"); }
function fit() {
  prompt.style.height = "auto";
  prompt.style.height = Math.min(prompt.scrollHeight, 160) + "px";
}
function saveDraft() {
  sessionStorage.setItem(draftKey(), prompt.value);
  fit();
  controls();
}

const modelMenu = createModelMenu(
  id => { nextModel = id; modelControls(); },
  id => { nextEffort = id; modelControls(); },
);
const modeMenu = createRunModeMenu(mode => { nextMode = mode; modelControls(); });
const composerMode = () => nextMode ?? latest?.requested_mode ?? "default";

function composerModel() {
  const preferred = nextModel ?? latest?.requested_model;
  const model = modelCatalogue?.models.find(choice => choice.id === preferred) ??
    modelCatalogue?.models.find(choice => choice.id === modelCatalogue?.default_model);
  const preferredEffort = nextEffort ?? latest?.requested_reasoning_effort;
  const effort = model?.reasoning_efforts?.find(choice => choice === preferredEffort) ?? model?.default_reasoning_effort;
  return {model, effort};
}
function modelControls() {
  const {model, effort} = composerModel();
  modeMenu.update(composerMode(), loaded, !currentArchived && !sending);
  modelMenu.update(modelCatalogue?.models ?? [], model, effort, !currentArchived && !sending && online && loaded);
  modeMenu.reposition();
}

function updateSteerButton() {
  steer.hidden = !loaded || !!currentArchived || !active(latest);
  const hasImages = imageComposer.current().length > 0;
  const length = Array.from(prompt.value.trim()).length;
  steer.disabled = steer.hidden || !online || sending || stopping || latest?.status === "canceling" ||
    hasImages || length === 0 || length > 4000;
  steer.title = hasImages ? "Steering accepts text only" : length > 4000 ?
    "Use up to 4,000 characters to steer a run" : "Send this instruction to the active run";
}

function controls() {
  const adapter = adapters.find(a => a.adapter_session_id === select.value);
  const current = active(latest);
  const queueMode = !!chat && !!latest && (current || queued.length > 0);
  const queueAdapter = queueMode && adapters.some(a => a.adapter_session_id === latest?.adapter_session_id);
  const busy = adapter?.active_run_id;
  const elsewhere = !!busy && busy !== latest?.run_id;
  el("busy").hidden = currentArchived || !elsewhere;
  renameChat.disabled = !online || renameInFlight;
  archiveChat.disabled = !online || archiveChange;
  restoreCurrent.disabled = !online || archiveChange;
  if (elsewhere) el<HTMLAnchorElement>("active").href = "/?run=" + encodeURIComponent(busy);
  select.disabled = !!currentArchived || queueMode || sending || !loaded;
  prompt.readOnly = sending;
  stop.hidden = !current;
  stop.disabled = stopping || latest?.status === "canceling";
  send.title = queueMode ? "Queue follow-up" : "Send message";
  send.setAttribute("aria-label", send.title);
  send.disabled = !!currentArchived || sending || stopping || !loaded || !online || !prompt.value.trim() ||
    (queueMode ? !queueAdapter || latest?.status === "canceling" : !adapter || elsewhere);
  updateSteerButton();
  followups.update(queued, online && !currentArchived, current);
  el("archived-chat").hidden = !currentArchived;
  const revealingComposer = !currentArchived && composer.hidden;
  composer.hidden = el("composer-context").hidden = !!currentArchived;
  imageComposer.setEnabled(!currentArchived && !sending && loaded);
  if (revealingComposer) fit();
  el("dot").classList.toggle("connected", online && !!adapter);
  const designName = online ? adapter?.active_document_name : undefined;
  const hasDesign = designName !== undefined;
  const designStatus = online && adapter ? (hasDesign ? designName.trim() || "Unnamed design" : "No active design") : "";
  if (activeDesignLabel.hidden === hasDesign) {
    activeDesignLabel.hidden = !hasDesign;
    activeDesign.title = hasDesign ? "Current Fusion design" : "";
  }
  if (activeDesignName.textContent !== designStatus) activeDesignName.textContent = designStatus;
  modelControls();
  connection.textContent = loadingHistory && !loaded ? "Opening chat…" : !online ? discoveryError || "Connecting to the backend…" : streamOffline ? "Reconnecting to live updates…" :
    currentArchived ? "" :
    select.value && !adapter ? "Fusion disconnected. Waiting for reconnection or another instance." :
    !adapters.length ? "Waiting for Fusion. Start the JusCAD adapter in Fusion to connect." :
    !adapter ? "Choose a Fusion instance above to send a message." : sending ? "Sending…" : "";
}

function updateTurns(update: () => void) {
  const focused = document.activeElement;
  const clarification = focused?.closest("form[data-clarification]") && turns.contains(focused);
  const details = focused?.matches(".tool-activity summary, .tool-activity .tool-call > pre") && turns.contains(focused)
    ? focused.parentElement : null;
  const runId = details?.closest<HTMLElement>("article")?.dataset.run;
  const callId = details?.dataset.call;
  const resultScroll = details && focused instanceof HTMLPreElement ? [focused.scrollLeft, focused.scrollTop] : null;
  update();
  if (clarification && focused instanceof HTMLElement && focused.isConnected && document.activeElement !== focused) {
    focused.focus({preventScroll:true});
  }
  if (!runId || focused?.isConnected) return;
  const article = turns.querySelector(`article[data-run="${CSS.escape(runId)}"]`);
  const selector = callId === undefined ? "details.tool-activity" : `details.tool-call[data-call="${CSS.escape(callId)}"]`;
  const replacement = article?.querySelector(selector);
  if (resultScroll) {
    const result = replacement?.querySelector<HTMLPreElement>(":scope > pre");
    if (result) {
      result.scrollLeft = resultScroll[0];
      result.scrollTop = resultScroll[1];
      result.focus({preventScroll:true});
      if (document.activeElement === result) return;
    }
  }
  replacement?.querySelector<HTMLElement>(":scope > summary")?.focus({preventScroll:true});
}

function atLatest() {
  return feed.scrollHeight - feed.scrollTop - feed.clientHeight < 90;
}

function updateJumpToLatest() {
  const hidden = !loaded || !turns.childElementCount || atLatest();
  if (hidden && document.activeElement === jumpToLatest) {
    el(loaded && turns.childElementCount ? "transcript-end" : "title").focus({preventScroll:true});
  }
  jumpToLatest.hidden = hidden;
}

function scrollToLatest() {
  feed.scrollTop = feed.scrollHeight;
  updateJumpToLatest();
}

feed.addEventListener("scroll", updateJumpToLatest, {passive:true});
const transcriptResize = new ResizeObserver(updateJumpToLatest);
transcriptResize.observe(feed);
transcriptResize.observe(turns);
jumpToLatest.onclick = scrollToLatest;

function applyTurn(turn: Turn, forceScroll = false) {
  cancelAnimationFrame(previewFrame);
  previewFrame = 0;
  const following = atLatest();
  const previous = turns.lastElementChild as HTMLElement | null;
  const replacing = previous && previous.dataset.run === turn.run_id;
  if (replacing) {
    if (!canReuseTurn(previous, turn)) updateTurns(() => previous.replaceWith(renderTurn(turn, previous)));
  } else {
    turns.append(renderTurn(turn));
    submittedPrompts.push({run_id: turn.run_id, prompt: turn.prompt});
  }
  latest = turn;
  el("empty").hidden = true;
  if (forceScroll || following) scrollToLatest();
}
function watch() {
  const id = active(latest) ? latest!.run_id : "";
  if (id === watching && (!stream || stream.readyState !== EventSource.CLOSED)) return;
  cancelAnimationFrame(previewFrame);
  previewFrame = 0;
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
  source.addEventListener("answer_preview", event => {
    if (stream !== source || latest?.run_id !== id || latest.status !== "running") return;
    try {
      const update: {append?: unknown; text?: unknown} = JSON.parse(event.data);
      const preview = typeof update.text === "string" ? update.text :
        typeof update.append === "string" ? (latest.answer_preview ?? "") + update.append : undefined;
      if (preview === undefined) return;
      latest = {...latest, answer_preview: preview};
    } catch {
      diagnostic("stream.invalid_preview", {run_id: id});
      return;
    }
    if (previewFrame) return;
    previewFrame = requestAnimationFrame(() => {
      previewFrame = 0;
      if (stream !== source || latest?.run_id !== id || latest.status !== "running") return;
      const answer = turns.lastElementChild?.querySelector<HTMLElement>(".response-preview");
      if (!answer || !latest.answer_preview) {
        applyTurn(latest);
        return;
      }
      const following = atLatest();
      renderAnswer(answer, latest.answer_preview, true);
      if (following) scrollToLatest();
    });
  });
  source.onerror = () => {
    if (stream === source && !streamOffline) {
      diagnostic("stream.disconnected", {run_id: id});
      streamOffline = true;
      controls();
    }
  };
}
function chatRow(item: Recent) {
  const row = document.createElement("div");
  row.className = "chat-row";
  row.dataset.chatId = item.conversation_id;
  const link = document.createElement("a");
  link.href = url(item.conversation_id);
  link.textContent = item.custom_title ?? chatTitle(item.title);
  link.title = item.title;
  if (chat === item.conversation_id) link.setAttribute("aria-current", "page");
  const actions = document.createElement("button");
  actions.className = "chat-row-actions";
  actions.type = "button";
  actions.textContent = "⋯";
  actions.setAttribute("aria-label", "Actions for " + item.title);
  actions.setAttribute("aria-controls", "chat-actions");
  actions.setAttribute("aria-expanded", "false");
  actions.onclick = () => openChatActions(item, actions);
  row.append(link, actions);
  return row;
}

function focusChatRow(id: string, control: "a" | "button") {
  const row = el("sidebar").querySelector(`.chat-row[data-chat-id="${CSS.escape(id)}"]`);
  (row?.querySelector<HTMLElement>(control) ?? chatSearch).focus({preventScroll:true});
}

function renderChatList() {
  // Keep the open menu and its row mounted until the engineer finishes with it.
  if (actionTrigger) return;
  const list = (searchMatches ?? recents).filter(item => !currentArchived || item.conversation_id !== chat);
  const current = chat && loaded && latest && !currentArchived && !list.some(item => item.conversation_id === chat)
    ? {conversation_id: chat, title: el("title").textContent!, custom_title: currentCustomTitle, last_run_id: latest.run_id}
    : null;
  const stamp = JSON.stringify([chat, current, list.map(c => [c.conversation_id, c.title, c.custom_title])]);
  if (stamp === lastList) return;
  lastList = stamp;
  const focused = document.activeElement;
  const rowId = focused?.closest<HTMLElement>(".chat-row")?.dataset.chatId;
  el("current-chat").hidden = !current;
  el("current-chat-row").replaceChildren(...(current ? [chatRow(current)] : []));
  chatList.replaceChildren(...list.map(chatRow));
  if (rowId) focusChatRow(rowId, focused instanceof HTMLButtonElement ? "button" : "a");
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

function refreshChatSearch(keepMatches = false) {
  window.clearTimeout(searchTimer);
  searchRequest?.abort();
  const query = chatSearch.value.trim();
  if (!query) searchMatches = null;
  else if (!keepMatches) searchMatches = [];
  el("chat-list-heading").textContent = query ? "Search results" : "Recent chats";
  searchStatus.textContent = query ? "Searching chats…" : "";
  renderChatList();
  if (!query) return;
  searchRequest = new AbortController();
  const {signal} = searchRequest;
  searchTimer = window.setTimeout(() => { void searchChats(query, signal); }, 200);
}
chatSearch.oninput = () => refreshChatSearch();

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
  el("title").title = text;
  if (settingsPage.hidden) document.title = text + " · JusCAD";
}

function closeChatActions(restoreFocus = false) {
  const trigger = actionTrigger;
  if (!trigger) return;
  actionTrigger = actionTarget = null;
  chatActions.hidePopover();
  trigger.setAttribute("aria-expanded", "false");
  el("sidebar").append(chatActions);
  if (restoreFocus) (trigger.getClientRects().length ? trigger : el("menu")).focus({preventScroll:true});
  queueMicrotask(renderChatList);
}
function openChatActions(item: Recent, button: HTMLButtonElement) {
  const togglingOff = actionTrigger === button;
  closeChatActions();
  if (togglingOff) return;
  actionTrigger = button;
  actionTarget = item;
  button.setAttribute("aria-expanded", "true");
  button.after(chatActions);
  chatActions.showPopover();
  const anchor = button.getBoundingClientRect();
  const {width, height} = chatActions.getBoundingClientRect();
  const left = Math.min(anchor.right - width, innerWidth - width - 8);
  const top = anchor.bottom + height + 8 <= innerHeight ? anchor.bottom : anchor.top - height;
  chatActions.style.left = Math.max(8, left) + "px";
  chatActions.style.top = Math.max(8, top) + "px";
  (renameChat.disabled ? copyChatLink : renameChat).focus({preventScroll:true});
}
document.addEventListener("click", event => {
  if (event.target instanceof Node && !actionTrigger?.contains(event.target) && !chatActions.contains(event.target)) {
    closeChatActions();
  }
});
chatActions.addEventListener("focusout", event => {
  const next = event.relatedTarget;
  if (next instanceof Node && next !== actionTrigger && !chatActions.contains(next)) closeChatActions();
});
chatActions.addEventListener("keydown", event => {
  if (event.key === "Tab" && event.shiftKey && event.target === (renameChat.disabled ? copyChatLink : renameChat)) {
    event.preventDefault();
    closeChatActions(true);
  }
});
chatList.addEventListener("scroll", () => closeChatActions(chatActions.contains(document.activeElement)));
window.addEventListener("resize", () => closeChatActions(chatActions.contains(document.activeElement)));

async function changeArchive(id: string, archived: boolean, status: HTMLElement) {
  if (archiveChange) return;
  const version = routeVersion;
  archiveChange = true;
  archivesList.querySelectorAll("button").forEach(button => button.disabled = true);
  controls();
  status.textContent = "";
  const signal = AbortSignal.timeout(10000);
  try {
    await request("/conversations/" + encodeURIComponent(id) + "/archive", {
      method: "PATCH", headers: {"Content-Type": "application/json"}, body: JSON.stringify({archived}), signal,
    });
    archiveVersion++;
    if (archived) {
      recents = recents.filter(item => item.conversation_id !== id);
      if (searchMatches) searchMatches = searchMatches.filter(item => item.conversation_id !== id);
      status.textContent = "Chat archived.";
    }
    if (chat === id) currentArchived = archived;
    refreshChatSearch(true);
    if (!settingsPage.hidden) void loadArchives();
    void refresh();
  } catch (failure) {
    if (status !== error || version === routeVersion) {
      status.textContent = signal.aborted || failure instanceof TypeError
        ? "Couldn’t confirm the change. Check Archived chats in Settings before trying again."
        : (failure as Error).message;
    }
  } finally {
    archiveChange = false;
    archivesList.querySelectorAll("button").forEach(button => button.disabled = false);
    controls();
  }
}

archiveChat.onclick = () => {
  const id = actionTarget?.conversation_id;
  if (!id) return;
  closeChatActions(true);
  void changeArchive(id, true, actionStatus);
};
restoreCurrent.onclick = async () => {
  const id = chat;
  if (!id) return;
  await changeArchive(id, false, error);
  if (id === chat && !currentArchived && settingsPage.hidden) prompt.focus();
};

function filterArchives() {
  const query = archivesSearch.value.trim().toLocaleLowerCase().replace(/\s+/g, " ");
  let matches = 0;
  for (const row of archivesList.children as HTMLCollectionOf<HTMLElement>) {
    row.hidden = !row.dataset.title?.includes(query);
    if (!row.hidden) matches++;
  }
  archivesEmpty.hidden = matches > 0;
  archivesEmpty.textContent = query && archivesList.children.length ? "No matching archived chats." : "No archived chats.";
}

async function loadArchives() {
  archivesRequest?.abort();
  archivesRequest = new AbortController();
  const {signal} = archivesRequest;
  retryArchives.hidden = true;
  if (!archivesList.children.length && archivesEmpty.hidden) archivesStatus.textContent = "Loading archived chats…";
  try {
    const list = await request<Recent[]>("/conversations?archived=true", {
      signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
    });
    if (signal.aborted) return;
    const focused = document.activeElement?.closest<HTMLElement>("li[data-chat-id]");
    const restoreFocused = focused && document.activeElement instanceof HTMLButtonElement;
    archivesList.replaceChildren(...list.map(item => {
      const row = document.createElement("li");
      const name = item.custom_title ?? item.title.trim().replace(/\s+/g, " ");
      row.dataset.chatId = item.conversation_id;
      row.dataset.title = name.toLocaleLowerCase();
      const detail = document.createElement("div");
      detail.className = "archive-detail";
      const link = document.createElement("a");
      link.href = url(item.conversation_id);
      link.textContent = name;
      link.setAttribute("aria-label", "Open " + name);
      link.onclick = event => { navigateChat(event, link); };
      detail.append(link);
      if (item.updated_at) {
        const date = new Date(item.updated_at);
        if (Number.isFinite(date.getTime())) {
          const time = document.createElement("time");
          time.dateTime = date.toISOString();
          time.textContent = archiveDate.format(date);
          time.title = "Last chat activity";
          detail.append(time);
        }
      }
      const restore = document.createElement("button");
      restore.type = "button";
      restore.disabled = archiveChange;
      restore.textContent = "Unarchive";
      restore.setAttribute("aria-label", "Unarchive " + name);
      restore.onclick = async () => {
        await changeArchive(item.conversation_id, false, archivesStatus);
        if (!settingsPage.hidden && document.activeElement === document.body) {
          (restore.isConnected ? restore : archivesSearch).focus({preventScroll:true});
        }
      };
      row.append(detail, restore);
      return row;
    }));
    archivesStatus.textContent = "";
    filterArchives();
    if (focused) {
      const row = archivesList.querySelector(`li[data-chat-id="${CSS.escape(focused.dataset.chatId!)}"]:not([hidden])`);
      (row?.querySelector<HTMLElement>(restoreFocused ? "button:enabled" : "a") ?? archivesSearch).focus({preventScroll:true});
    }
  } catch (failure) {
    if (!signal.aborted) {
      archivesStatus.textContent = "Couldn’t load archived chats. " + (failure as Error).message;
      retryArchives.hidden = false;
    }
  }
}
retryArchives.onclick = () => {
  archivesSearch.focus({preventScroll:true});
  void loadArchives();
};
archivesSearch.oninput = () => {
  if (archivesList.children.length || !archivesEmpty.hidden) filterArchives();
};

function showSettings(open: boolean) {
  if (open === !settingsPage.hidden) return;
  if (open) {
    closeChatActions();
    modelMenu.dismiss();
    modeMenu.dismiss();
    renameDialogVersion++;
    closeRenameDialog();
    feedScrollBeforeSettings = atLatest() ? undefined : feed.scrollTop;
  }
  layout.hidden = open;
  settingsPage.hidden = !open;
  if (open) {
    document.title = "Archived chats · JusCAD";
    archivesNav.href = location.href;
    archivesSearch.value = "";
    archivesList.replaceChildren();
    archivesEmpty.hidden = true;
    el("settings-content").scrollTop = 0;
    el("archives-heading").focus({preventScroll:true});
    void loadArchives();
  } else {
    archivesRequest?.abort();
    document.title = el("title").textContent + " · JusCAD";
    fit();
    feed.scrollTop = feedScrollBeforeSettings ?? feed.scrollHeight;
    updateJumpToLatest();
  }
}
settingsButton.onclick = () => {
  const target = new URL(location.href);
  // The chat can acquire its ID while either history entry is current.
  const settingsChatKey = "juscad.settings-chat." + crypto.randomUUID();
  const state = {settingsChatKey};
  history.replaceState(state, "");
  target.searchParams.set("settings", "archived");
  history.pushState(state, "", target);
  showSettings(true);
};
archivesNav.onclick = event => {
  if (!event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey) event.preventDefault();
};
function closeSettings() {
  if (history.state?.settingsChatKey) {
    history.back();
    return;
  }
  const target = new URL(location.href);
  target.searchParams.delete("settings");
  history.replaceState(null, "", target);
  showSettings(false);
  focusSettingsButton();
}
el("close-settings").onclick = closeSettings;

function focusSettingsButton() {
  (settingsButton.getClientRects().length ? settingsButton : el("menu")).focus({preventScroll:true});
}

function replaceChatUrl(id: string) {
  const target = new URL(location.href);
  target.searchParams.delete("run");
  target.searchParams.set("chat", id);
  const key = history.state?.settingsChatKey;
  if (key) sessionStorage.setItem(key, id);
  history.replaceState(history.state, "", target);
  if (!settingsPage.hidden) archivesNav.href = target.href;
}

function closeRenameDialog(restoreFocus = false) {
  const target = renameTarget;
  renameTarget = null;
  renameDialog.close();
  if (restoreFocus && target) focusChatRow(target, "button");
}

renameChat.onclick = () => {
  if (!actionTarget) return;
  renameDialogVersion++;
  renameTarget = actionTarget.conversation_id;
  renameTitle.value = actionTarget.custom_title ?? chatTitle(actionTarget.title);
  renameError.textContent = "";
  closeChatActions(true);
  renameDialog.showModal();
  renameTitle.select();
};
renameCancel.onclick = () => closeRenameDialog(true);
renameDialog.addEventListener("cancel", event => {
  event.preventDefault();
  if (!renameInFlight) closeRenameDialog(true);
});
renameTitle.oninput = () => { renameError.textContent = ""; };
renameForm.onsubmit = async event => {
  event.preventDefault();
  if (!renameTarget || renameSave.disabled) return;
  const name = renameTitle.value.trim().replace(/\s+/g, " ");
  if (!name || Array.from(name).length > 80) {
    renameError.textContent = "Enter a chat title of 1 to 80 characters.";
    renameTitle.focus();
    return;
  }
  const id = renameTarget, dialogVersion = renameDialogVersion;
  renameInFlight = true;
  renameTitle.readOnly = true;
  renameCancel.disabled = true;
  renameSave.disabled = true;
  renameSave.textContent = "Saving…";
  controls();
  renameError.textContent = "";
  try {
    const saved = await request<{title: string}>("/conversations/" + encodeURIComponent(id), {
      method: "PATCH", headers: {"Content-Type": "application/json"}, body: JSON.stringify({title: name}),
      signal: AbortSignal.timeout(10000),
    });
    titleVersion++;
    if (chat === id) {
      currentTitleVersion++;
      currentCustomTitle = saved.title;
      title(saved.title);
    }
    const renamed = (item: Recent) => item.conversation_id === id ? {...item, title: saved.title, custom_title: saved.title} : item;
    recents = recents.map(renamed);
    if (searchMatches !== null) searchMatches = searchMatches.map(renamed);
    if (dialogVersion === renameDialogVersion) closeRenameDialog(true);
    if (searchMatches === null) renderChatList();
    else refreshChatSearch(true);
  } catch (failure) {
    if (dialogVersion === renameDialogVersion && renameDialog.open) {
      const timedOut = failure instanceof DOMException && failure.name === "TimeoutError";
      renameError.textContent = failure instanceof TypeError || timedOut
        ? "Couldn’t confirm the rename. Try again." : (failure as Error).message;
      renameTitle.focus();
    }
  } finally {
    renameInFlight = false;
    renameTitle.readOnly = false;
    renameCancel.disabled = false;
    renameSave.disabled = false;
    renameSave.textContent = "Save";
    controls();
  }
};

function showActionNotice(message: string) {
  window.clearTimeout(actionNoticeTimer);
  actionStatus.textContent = message;
  actionNoticeTimer = window.setTimeout(() => { actionStatus.textContent = ""; }, 4000);
}

copyChatLink.onclick = async () => {
  if (!actionTarget) return;
  const id = actionTarget.conversation_id;
  const version = routeVersion;
  const notice = ++actionNoticeVersion;
  closeChatActions(true);
  let message = "Link copied";
  try {
    await navigator.clipboard.writeText(new URL(url(id), location.origin).href);
  } catch {
    message = id === chat ? "Couldn’t copy the link. Copy it from the address bar."
      : "Couldn’t copy the link. Open the chat to copy its URL.";
  }
  if (version === routeVersion && notice === actionNoticeVersion) showActionNotice(message);
};

downloadChat.onclick = async () => {
  const target = actionTarget;
  if (!target || downloadChat.disabled) return;
  const version = routeVersion;
  const notice = ++actionNoticeVersion;
  closeChatActions(true);
  downloadChat.disabled = true;
  let message = "Download started.";
  try {
    const history = await request<Turn[]>("/conversations/" + encodeURIComponent(target.conversation_id), {
      signal: AbortSignal.timeout(10000),
    });
    const name = history[0].conversation_title ?? chatTitle(history[0].prompt);
    const file = new Blob([chatMarkdown(name, history)], {type: "text/markdown;charset=utf-8"});
    const href = URL.createObjectURL(file);
    const link = document.createElement("a");
    link.href = href;
    link.download = chatMarkdownFilename(name);
    link.hidden = true;
    document.body.append(link);
    try {
      link.click();
    } finally {
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(href), 30000);
    }
  } catch {
    message = "Couldn’t download the chat. Try again.";
  } finally {
    downloadChat.disabled = false;
  }
  if (version === routeVersion && notice === actionNoticeVersion) showActionNotice(message);
};

async function loadChat(id: string) {
  const version = routeVersion;
  const titleAtStart = currentTitleVersion;
  loadingHistory = true;
  controls();
  const old = latest;
  try {
    const history = await request<Turn[]>("/conversations/" + encodeURIComponent(id));
    if (version !== routeVersion || sending || latest !== old) return;
    const following = atLatest();
    const last = history.at(-1)!;
    if (old?.run_id === last.run_id && last.status === "running" &&
        !last.steering?.some(message => message.model_step === null) &&
        JSON.stringify(old.steering ?? []) === JSON.stringify(last.steering ?? [])) last.answer_preview = old.answer_preview;
    const existing = Array.from(turns.children) as HTMLElement[];
    const previousTurns = new Map(existing.map(article => [article.dataset.run, article]));
    // Keep finished turns mounted during background refreshes so their controls retain focus and feedback.
    const changed = history.findIndex((turn, index) => !canReuseTurn(existing[index], turn));
    const keep = changed === -1 ? history.length : changed;
    updateTurns(() => {
      const replacements = history.slice(keep).map(turn => renderTurn(turn, previousTurns.get(turn.run_id)));
      for (const article of existing.slice(keep)) article.remove();
      turns.append(...replacements);
    });
    submittedPrompts = history.map(({run_id, prompt}) => ({run_id, prompt}));
    latest = last;
    if (!loaded || active(last) || !select.value) restoreAdapter(last.adapter_session_id);
    if (currentArchived === undefined) {
      currentArchived = !!history[0].conversation_archived;
    }
    loaded = true;
    if (titleAtStart === currentTitleVersion) {
      currentCustomTitle = history[0].conversation_title ?? null;
      title(currentCustomTitle ?? chatTitle(history[0].prompt));
    }
    renderChatList();
    el("empty").hidden = true;
    if (!old || following) scrollToLatest();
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
async function loadModels() {
  modelRefreshAt = Date.now() + 10000;
  try {
    modelCatalogue = await request<ModelCatalogue>("/models", {signal: AbortSignal.timeout(5000)});
    if (nextModel && !modelCatalogue.models.some(choice => choice.id === nextModel)) nextModel = undefined;
    modelRefreshAt = Infinity;
    controls();
  } catch {
    // Model discovery is independent of chat history and adapter discovery.
  }
}
async function refresh() {
  // Capture the route before the fetch: a first submission can establish a chat meanwhile.
  const route = chat;
  const version = routeVersion, archiveAtStart = archiveVersion;
  const titleAtStart = titleVersion;
  const queueAtStart = ++queueRead;
  try {
    const [instances, sidebar] = await Promise.all([
      request<Adapter[]>("/adapters"),
      request<Sidebar>("/conversations/sidebar" + (route ? "?current_id=" + encodeURIComponent(route) : "")),
    ]);
    const {chats: list, current_archived: archived, current_last_run_id: lastId, archive_revision: revision} = sidebar;
    adapters = instances;
    if (!online) diagnostic("backend.connected", {});
    online = true;
    showAdapters();
    const current = list.find(c => c.conversation_id === chat);
    const sameRoute = version === routeVersion && route === chat;
    const archiveFresh = archiveAtStart === archiveVersion;
    if (sameRoute && archiveFresh && queueAtStart > latestQueueRead) {
      queued = sidebar.current_queue ?? [];
      latestQueueRead = queueAtStart;
    }
    if (sameRoute && archiveFresh && archived !== null && currentArchived !== archived) {
      const wasFocused = composer.contains(document.activeElement) || document.activeElement === restoreCurrent;
      currentArchived = archived;
      controls();
      if (wasFocused) (archived ? restoreCurrent : prompt).focus({preventScroll:true});
    }
    if (titleAtStart === titleVersion && archiveFresh) {
      recents = list;
      if (loaded && current?.custom_title && currentCustomTitle !== current.custom_title) {
        currentCustomTitle = current.custom_title;
        title(currentCustomTitle);
      }
      renderChatList();
    }
    if (archiveFresh && lastArchiveRevision !== revision) {
      lastArchiveRevision = revision;
      if (chatSearch.value.trim()) refreshChatSearch(true);
      if (!settingsPage.hidden) void loadArchives();
    }
    if (route && sameRoute && !sending && !loadingHistory && archiveFresh &&
        (!loaded || (lastId && lastId !== latest?.run_id) || (currentArchived && active(latest)) || streamOffline)) {
      await loadChat(route);
    }
  } catch (failure) {
    if (online || !discoveryError) diagnostic("backend.unavailable", {});
    online = false;
    modelRefreshAt = 0;
    discoveryError = failure instanceof TypeError ? "Backend disconnected. Reconnecting…" :
      "Chat service unavailable. " + (failure as Error).message;
  }
  controls();
}
async function poll() {
  await refresh();
  if (online && Date.now() >= modelRefreshAt) await loadModels();
  window.setTimeout(poll, 2000);
}
form.onsubmit = async event => {
  event.preventDefault();
  if (send.disabled || sending) return;
  const version = routeVersion;
  const queueAfter = chat && latest && (active(latest) || queued.length) ? latest : undefined;
  const text = prompt.value, adapter = queueAfter?.adapter_session_id ?? select.value, key = draftKey();
  const conversation = chat, images = imageComposer.current();
  const mode = composerMode();
  const selection = composerModel();
  const preferred = nextModel ?? (nextEffort && selection.effort ? selection.model?.id : latest?.requested_model ?? undefined);
  // The backend supplies its current default when there is no available saved or explicit choice.
  const model = !modelCatalogue || selection.model?.id === preferred ? preferred : undefined;
  const reasoning_effort = model ? (modelCatalogue ? selection.effort : latest?.requested_reasoning_effort ?? undefined) : undefined;
  sending = true;
  pendingSubmissions.add(key);
  controls();
  error.textContent = "";
  let acceptedHere = false;
  let reloadTranscript = false;
  let reloadQueue = false;
  const queuedRequest = queueAfter ? requestId() : undefined;
  async function receivedFollowup() {
    if (!queuedRequest || !conversation) return false;
    try {
      const reply = await request<{received: boolean}>(
        "/conversations/" + encodeURIComponent(conversation) + "/queue-receipts/" + queuedRequest,
        {signal: AbortSignal.timeout(4000)});
      return reply.received;
    } catch {
      return false;
    }
  }
  function clearAcceptedDraft() {
    if (sessionStorage.getItem(key) === text) sessionStorage.removeItem(key);
    imageComposer.accept(key, images);
    if (draftKey() !== key) return false;
    acceptedHere = true;
    nextMode = undefined;
    nextModel = undefined;
    nextEffort = undefined;
    prompt.value = "";
    recalledPrompt = undefined;
    fit();
    return true;
  }
  try {
    const uploads = images.length ? await encodeImages(images) : undefined;
    const reply = await request<{followup_id: string} | {
      run_id: string; conversation_id: string; requested_model: string; requested_reasoning_effort?: string | null;
      requested_mode?: RunMode; images?: ChatImage[];
    }>("/runs", {
      method: "POST", headers: {"Content-Type": "application/json", "X-JusCAD-Activation": "1",
        ...(queuedRequest ? {"X-Request-ID": queuedRequest} : {})},
      body: JSON.stringify({adapter_session_id: adapter, prompt: text, conversation_id: conversation,
        model, reasoning_effort, mode: mode === "plan" ? mode : undefined, images: uploads,
        queue_after_run_id: queueAfter?.run_id}),
    });
    if (!clearAcceptedDraft()) return;
    if ("followup_id" in reply) {
      diagnostic("followup.queued", {conversation_id: conversation, followup_id: reply.followup_id});
      latestQueueRead = queueRead;
      reloadQueue = true;
      return;
    }
    diagnostic("run.accepted", {run_id: reply.run_id, conversation_id: reply.conversation_id, adapter_session_id: adapter});
    if (selection.model?.id !== reply.requested_model) modelRefreshAt = 0;
    if (!chat) {
      chat = reply.conversation_id;
      imageComposer.select(draftKey());
      replaceChatUrl(chat);
      title(chatTitle(text));
    }
    // This chat may have been reopened while the original draft was sending.
    // Load its full transcript instead of appending to the previously painted chat.
    if (version !== routeVersion) {
      reloadTranscript = true;
      return;
    }
    applyTurn({run_id: reply.run_id, conversation_id: chat, adapter_session_id: adapter, prompt: text,
      requested_model: reply.requested_model, requested_reasoning_effort: reply.requested_reasoning_effort,
      requested_mode: reply.requested_mode,
      status:"running", answer:null, error:null, tool_calls:[], images:reply.images}, true);
    recents = [{conversation_id: chat, title: el("title").textContent!, custom_title: currentCustomTitle, last_run_id:reply.run_id},
      ...recents.filter(c => c.conversation_id !== chat)];
    renderChatList();
    watch();
  } catch (failure) {
    if (queuedRequest && await receivedFollowup()) {
      if (clearAcceptedDraft()) {
        latestQueueRead = queueRead;
        reloadQueue = true;
      }
      return;
    }
    if (draftKey() !== key) return;
    if (model && !(failure instanceof TypeError)) modelRefreshAt = 0;
    error.textContent = failure instanceof TypeError ?
      (queueAfter ? "Couldn’t confirm queuing. Check the queue and chat before sending again. Your draft is saved." :
        "Couldn’t confirm delivery. Check recent chats before sending again. Your draft is saved.") : (failure as Error).message;
  } finally {
    pendingSubmissions.delete(key);
    if (acceptedHere || draftKey() === key) {
      sending = pendingSubmissions.has(draftKey());
      controls();
      if (chat && (reloadTranscript || !loaded)) void loadChat(chat);
      if (reloadQueue) void refresh();
      if (settingsPage.hidden) prompt.focus();
    }
  }
};
steer.onclick = async () => {
  if (steer.disabled || !latest) return;
  const activeRun = latest.run_id, version = routeVersion, key = draftKey(), text = prompt.value;
  const receiptKey = key + ".steering";
  let prior: {run: string; prompt: string; id: string} | null = null;
  try {
    prior = JSON.parse(sessionStorage.getItem(receiptKey) ?? "null");
  } catch {
    sessionStorage.removeItem(receiptKey);
  }
  // Reconcile an uncertain receipt against its original run, even if a queued run has since started.
  const retry = prior?.prompt === text.trim() ? prior : null;
  const target = retry?.run ?? activeRun;
  const id = retry?.id ?? requestId();
  const receipt = JSON.stringify({run: target, prompt: text.trim(), id});
  sessionStorage.setItem(receiptKey, receipt);
  function forgetReceipt() {
    if (sessionStorage.getItem(receiptKey) === receipt) sessionStorage.removeItem(receiptKey);
  }
  const submit = () => request("/runs/" + encodeURIComponent(target) + "/steering/" + id, {
    method: "PUT", headers: {"Content-Type": "application/json", "X-Request-ID": id},
    body: JSON.stringify({prompt: text.trim()}), signal: AbortSignal.timeout(5000),
  });
  const interrupted = (failure: unknown) => failure instanceof TypeError || failure instanceof SyntaxError ||
    (failure instanceof DOMException && failure.name === "TimeoutError") ||
    (failure instanceof Error && "status" in failure && typeof failure.status === "number" && failure.status >= 500);
  sending = true;
  pendingSubmissions.add(key);
  error.textContent = "";
  controls();
  try {
    try {
      await submit();
    } catch (failure) {
      if (!interrupted(failure)) throw failure;
      await submit();
    }
    forgetReceipt();
    if (version === routeVersion && target !== activeRun) showActionNotice("The previous run already has this instruction.");
    if (sessionStorage.getItem(key) === text) sessionStorage.removeItem(key);
    if (draftKey() === key && prompt.value === text) {
      prompt.value = "";
      recalledPrompt = undefined;
      fit();
    }
  } catch (failure) {
    if (!interrupted(failure)) forgetReceipt();
    if (version === routeVersion) error.textContent = interrupted(failure)
      ? "Couldn’t confirm steering. Check the run before trying again. Your draft is saved."
      : (failure as Error).message;
  } finally {
    pendingSubmissions.delete(key);
    if (draftKey() === key) {
      sending = pendingSubmissions.has(key);
      controls();
      if (version === routeVersion && settingsPage.hidden) prompt.focus();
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
function recallPrompt(event: KeyboardEvent) {
  const up = event.key === "ArrowUp";
  if ((!up && event.key !== "ArrowDown") || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
  if (!chat || !loaded || sending || prompt.selectionStart !== prompt.selectionEnd) return;

  const {value, selectionStart} = prompt;
  if (!value && !up) return;
  if (value && (value !== recalledPrompt?.value || (selectionStart !== 0 && selectionStart !== value.length))) return;

  // Anchor recall to a run so the same position survives another Pilot adding prompts to this chat.
  const entries = submittedPrompts.filter((entry, index, all) => entry.prompt !== all[index - 1]?.prompt);
  const current = value ? entries.findIndex(entry => entry.run_id === recalledPrompt?.runId) : entries.length;
  if (!entries.length || current < 0) return;
  event.preventDefault();
  const index = current + (up ? -1 : 1);
  if (index < 0) return;
  const next = entries[index];
  prompt.value = next?.prompt ?? "";
  recalledPrompt = next && {runId: next.run_id, value: prompt.value};
  prompt.setSelectionRange(prompt.value.length, prompt.value.length);
  saveDraft();
}

prompt.oninput = () => {
  recalledPrompt = undefined;
  saveDraft();
};
prompt.onkeydown = event => {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    if (!event.repeat && !send.disabled) form.requestSubmit();
  } else {
    recallPrompt(event);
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
document.onkeydown = event => {
  if (event.key !== "Escape" || renameDialog.open || event.defaultPrevented) return;
  if (!settingsPage.hidden) {
    event.preventDefault();
    if (document.activeElement === archivesSearch && archivesSearch.value) {
      archivesSearch.value = "";
      archivesSearch.oninput?.(event);
    } else closeSettings();
    return;
  }
  if (actionTrigger) {
    event.preventDefault();
    closeChatActions(true);
  } else if (document.body.classList.contains("nav-open") && mobile.matches) {
    el("scrim").click();
  }
};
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
  modelMenu.dismiss();
  modeMenu.dismiss();
  chat = id;
  nextMode = undefined;
  nextModel = undefined;
  nextEffort = undefined;
  submittedPrompts = [];
  recalledPrompt = undefined;
  currentCustomTitle = null;
  currentArchived = undefined;
  closeChatActions();
  renameDialogVersion++;
  closeRenameDialog();
  window.clearTimeout(actionNoticeTimer);
  actionStatus.textContent = "";
  latest = undefined;
  queued = [];
  followups.reset();
  watch();
  sending = pendingSubmissions.has(draftKey());
  stopping = false;
  loadingHistory = false;
  loaded = !id;
  error.textContent = "";
  select.value = "";
  prompt.value = sessionStorage.getItem(draftKey()) ?? "";
  imageComposer.select(draftKey());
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
  fit();
  updateJumpToLatest();
}

function navigateChat(event: MouseEvent, link: HTMLAnchorElement) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return false;
  event.preventDefault();
  const fromSettings = !settingsPage.hidden;
  if (fromSettings) showSettings(false);
  if (mobile.matches && document.body.classList.contains("nav-open")) {
    nav(true);
    el("menu").focus();
  }
  if (link.href !== location.href) {
    const wasLegacy = new URLSearchParams(location.search).has("run");
    window.history.pushState(null, "", link.href);
    const id = new URL(link.href).searchParams.get("chat");
    if (chat !== id || !routeVersion || wasLegacy) openChat(id);
  }
  if (fromSettings) el("title").focus({preventScroll:true});
  return true;
}
el("sidebar").addEventListener("click", event => {
  const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
  if (link) navigateChat(event, link);
});

async function readRoute() {
  const params = new URLSearchParams(location.search);
  const key = history.state?.settingsChatKey;
  const linkedChat = key ? sessionStorage.getItem(key) : null;
  if (linkedChat && !params.has("chat")) {
    replaceChatUrl(linkedChat);
    params.delete("run");
    params.set("chat", linkedChat);
  }
  const settingsOpen = params.get("settings") === "archived";
  const returning = settingsPage.hidden === false && !settingsOpen;
  showSettings(settingsOpen);
  const legacy = params.get("run");
  if (legacy && !params.has("chat")) {
    const version = ++routeVersion;
    try {
      const turn = await request<Turn>("/runs/" + encodeURIComponent(legacy));
      if (version !== routeVersion || new URLSearchParams(location.search).get("run") !== legacy) return;
      replaceChatUrl(turn.conversation_id);
      openChat(turn.conversation_id);
    } catch (failure) {
      if (version === routeVersion) error.textContent = (failure as Error).message;
    }
  } else {
    const id = params.get("chat");
    if (chat !== id || !routeVersion) openChat(id);
  }
  if (returning) focusSettingsButton();
}
window.addEventListener("popstate", () => { void readRoute(); });
void readRoute();
void poll();

export type Followup = {
  followup_id: string;
  preview: string;
  document_name: string | null;
  pause_reason: string | null;
  image_count: number;
  starting: boolean;
};

const pauseMessages: Record<string, string> = {
  run_stopped: "Queue paused after Stop.",
  run_failed: "Queue paused after a failed or interrupted run.",
  design_changed: "Queue paused after the active Fusion design changed.",
  adapter_disconnected: "Queue paused while Fusion is disconnected.",
  adapter_busy: "Queue paused because Fusion is busy.",
  backend_restarted: "Queue paused after the backend restarted.",
  archived: "Queue paused when the chat was archived.",
};

export function createFollowups(
  read: (id: string) => Promise<{prompt: string}>,
  change: (id: string, method: "PATCH" | "DELETE" | "POST", prompt?: string) => Promise<void>,
  report: (issue: unknown) => void,
) {
  const panel = document.querySelector<HTMLElement>("#followups")!;
  const list = panel.querySelector("ol")!;
  const status = panel.querySelector<HTMLElement>("#queue-status")!;
  const resume = panel.querySelector<HTMLButtonElement>("#resume-queue")!;
  const edit = panel.querySelector("form")!;
  const text = edit.querySelector("textarea")!;
  const save = edit.querySelector<HTMLButtonElement>("button[type=submit]")!;
  const cancel = edit.querySelector<HTMLButtonElement>("#cancel-followup-edit")!;
  const copy = edit.querySelector<HTMLButtonElement>("#copy-followup-edit")!;
  const editStatus = edit.querySelector<HTMLElement>("#followup-edit-status")!;
  let entries: Followup[] = [];
  let signature = "";
  let editing = "", original = "", epoch = 0;
  let departed = false;
  let online = false, runActive = false, busy = false;

  function resetEditor() {
    editing = "";
    original = "";
    departed = false;
    edit.hidden = true;
    text.value = "";
    panel.hidden = !entries.length;
  }

  function buttons() {
    const head = entries[0];
    resume.hidden = !head?.pause_reason;
    resume.disabled = busy || !online || runActive || !!head?.starting;
    save.disabled = busy || !online;
    save.hidden = !edit.hidden && departed;
    copy.hidden = !departed;
    editStatus.hidden = !departed;
    text.readOnly = departed;
    cancel.textContent = departed ? "Close" : "Cancel";
    cancel.disabled = busy;
    for (const button of list.querySelectorAll("button")) {
      button.disabled = busy || !online || button.dataset.starting === "true";
    }
  }

  function paint() {
    const revision = JSON.stringify(entries);
    if (revision === signature) return;
    signature = revision;
    const focused = document.activeElement instanceof HTMLButtonElement ? document.activeElement : null;
    const target = focused && list.contains(focused) ? [focused.dataset.entry, focused.dataset.action] : null;
    const head = entries[0];
    const message = head?.pause_reason ? pauseMessages[head.pause_reason] ?? "Queue paused." :
      `${entries.length} queued ${entries.length === 1 ? "message" : "messages"}`;
    status.textContent = entries.length ? message : "";
    if (editing && !entries.some(entry => entry.followup_id === editing && !entry.starting)) {
      if (text.value === original) resetEditor();
      else if (!departed) {
        departed = true;
        editStatus.textContent = "This message has left the editable queue. You can copy your unsaved edit.";
      }
    }
    panel.hidden = !entries.length && edit.hidden;
    list.replaceChildren(...entries.map(entry => {
      const row = document.createElement("li");
      const description = document.createElement("div");
      const prompt = document.createElement("span");
      prompt.className = "queued-preview";
      prompt.textContent = entry.preview;
      description.append(prompt);
      const context = document.createElement("small");
      context.textContent = [entry.document_name ?? "No active design",
        entry.starting ? "Starting…" : "",
        entry.image_count ? `${entry.image_count} ${entry.image_count === 1 ? "image" : "images"}` : ""]
        .filter(Boolean).join(" · ");
      description.append(context);
      row.append(description);
      for (const label of ["Edit", "Remove"]) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label;
        button.dataset.action = label;
        button.dataset.entry = entry.followup_id;
        button.dataset.starting = String(entry.starting);
        button.setAttribute("aria-label", `${label} queued message: ${entry.preview}`);
        row.append(button);
      }
      return row;
    }));
    if (target) {
      Array.from(list.querySelectorAll("button")).find(button =>
        button.dataset.entry === target[0] && button.dataset.action === target[1])?.focus({preventScroll: true});
    }
  }

  async function operate(action: (version: number) => Promise<void>) {
    if (busy || !online) return;
    const version = epoch;
    busy = true;
    buttons();
    try {
      await action(version);
    } catch (failure) {
      if (version === epoch) report(failure);
    } finally {
      if (version === epoch) {
        busy = false;
        buttons();
      }
    }
  }

  list.onclick = event => {
    const button = (event.target as Element).closest<HTMLButtonElement>("button[data-entry]");
    const id = button?.dataset.entry;
    if (!id) return;
    void operate(async version => {
      if (button.dataset.action === "Remove") {
        await change(id, "DELETE");
        return;
      }
      const item = await read(id);
      if (version !== epoch || !entries.some(entry => entry.followup_id === id)) return;
      editing = id;
      original = item.prompt;
      departed = false;
      edit.hidden = false;
      text.value = item.prompt;
      text.focus();
    });
  };
  edit.onsubmit = event => {
    event.preventDefault();
    if (!editing || departed || !text.value.trim()) return;
    void operate(async version => {
      await change(editing, "PATCH", text.value);
      if (version === epoch) resetEditor();
    });
  };
  cancel.onclick = () => { resetEditor(); buttons(); };
  copy.onclick = () => {
    void operate(async version => {
      await navigator.clipboard.writeText(text.value);
      if (version === epoch) editStatus.textContent = "Edit copied.";
    });
  };
  resume.onclick = () => {
    const head = entries[0];
    if (!head || resume.disabled) return;
    void operate(async () => { await change(head.followup_id, "POST"); });
  };

  return {
    update(queue: Followup[], connected: boolean, running: boolean) {
      entries = queue;
      online = connected;
      runActive = running;
      paint();
      buttons();
    },
    reset() {
      epoch++;
      busy = false;
      resetEditor();
      this.update([], false, false);
    },
  };
}

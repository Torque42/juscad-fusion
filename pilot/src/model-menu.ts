export type ModelChoice = {id: string; label: string; reasoning_efforts?: string[]; default_reasoning_effort?: string};
type Choice = {id: string; label: string};
const effortLabels: Record<string, string> = {low: "Low", medium: "Medium", high: "High", xhigh: "Extra High", max: "Max"};

export function createModelMenu(onModel: (id: string) => void, onEffort: (id: string) => void) {
  const trigger = document.querySelector<HTMLButtonElement>("#run-settings-button")!;
  const popup = document.getElementById("run-settings")!;
  const modelMenu = document.getElementById("model-menu")!;
  const effortMenu = document.getElementById("effort-menu")!;
  const effortRow = document.querySelector<HTMLButtonElement>("#open-effort")!;
  const back = document.querySelector<HTMLButtonElement>("#effort-back")!;
  const modelLabel = document.getElementById("settings-model")!;
  const effortLabel = document.getElementById("settings-effort")!;
  const effortValue = document.getElementById("menu-effort-value")!;
  let effortOpen = false;

  function expanded() { return popup.matches(":popover-open"); }

  function position() {
    const focused = document.activeElement;
    const anchor = trigger.getBoundingClientRect();
    const sideBySide = anchor.right >= 530;
    popup.classList.toggle("settings-side-by-side", sideBySide);
    popup.style.right = Math.max(8, innerWidth - anchor.right) + "px";
    popup.style.bottom = innerHeight - anchor.top + 6 + "px";
    popup.style.setProperty("--settings-room", Math.max(0, anchor.top - 14) + "px");
    modelMenu.hidden = effortOpen && !sideBySide;
    effortMenu.hidden = !effortOpen;
    effortRow.setAttribute("aria-expanded", String(effortOpen));
    back.hidden = sideBySide;
    if (effortOpen && ((modelMenu.hidden && modelMenu.contains(focused)) || (back.hidden && focused === back))) {
      focusChoice(effortMenu);
    }
  }

  function focusChoice(panel: HTMLElement, preferred?: string) {
    const items = Array.from(panel.querySelectorAll<HTMLButtonElement>("[data-value]"));
    const selected = items.find(item => item.getAttribute("aria-checked") === "true");
    (items.find(item => item.dataset.value === preferred) ?? selected ?? items[0])?.focus();
  }

  function dismiss(focus = false) {
    if (!expanded()) return;
    popup.hidePopover();
    if (focus) trigger.focus({preventScroll:true});
  }

  function showEffort(focus = true) {
    if (effortRow.hidden) return;
    effortOpen = true;
    position();
    if (focus) focusChoice(effortMenu);
  }

  function showModels() {
    effortOpen = false;
    position();
    effortRow.focus({preventScroll:true});
  }

  function options(groupId: string, choices: Choice[], selected: string | undefined, onChoose: (id: string) => void) {
    const group = document.getElementById(groupId)!;
    const key = JSON.stringify(choices);
    if (key !== group.dataset.choices) {
      group.dataset.choices = key;
      group.replaceChildren(...choices.map(({id, label}) => {
        const option = document.createElement("button");
        option.type = "button";
        option.tabIndex = -1;
        option.dataset.value = id;
        option.setAttribute("role", "menuitemradio");
        const check = document.createElement("span");
        check.className = "settings-check";
        check.setAttribute("aria-hidden", "true");
        check.textContent = "✓";
        option.append(label, check);
        option.onclick = () => { dismiss(true); onChoose(id); };
        return option;
      }));
    }
    for (const option of group.querySelectorAll("button")) {
      const checked = String(option.dataset.value === selected);
      if (option.getAttribute("aria-checked") !== checked) option.setAttribute("aria-checked", checked);
    }
  }

  trigger.onkeydown = event => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!expanded()) {
        trigger.click();
        if (expanded()) focusChoice(modelMenu);
      }
    }
  };
  popup.addEventListener("beforetoggle", event => {
    const opening = event.newState === "open";
    trigger.setAttribute("aria-expanded", String(opening));
    if (opening) {
      effortOpen = false;
      position();
    }
  });
  popup.addEventListener("toggle", () => {
    if (expanded() && !effortOpen && !popup.contains(document.activeElement)) focusChoice(modelMenu);
  });
  effortRow.onclick = () => showEffort();
  effortRow.onpointerenter = event => {
    if (event.pointerType === "mouse" && popup.classList.contains("settings-side-by-side")) showEffort(false);
  };
  back.onclick = showModels;
  window.addEventListener("resize", () => { if (expanded()) position(); });

  popup.addEventListener("keydown", event => {
    const inEffort = event.target instanceof Node && effortMenu.contains(event.target);
    if ((event.key === "ArrowLeft" && inEffort) || (event.key === "Escape" && effortOpen)) {
      showModels();
    } else if (event.key === "ArrowRight" && event.target === effortRow) {
      showEffort();
    } else if (event.key === "Escape") {
      dismiss(true);
    } else if (event.key === "Tab") {
      dismiss(true);
      return;
    } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      const panel = inEffort ? effortMenu : modelMenu;
      const items = Array.from(panel.querySelectorAll<HTMLButtonElement>("button:not([hidden])"));
      const index = items.indexOf(document.activeElement as HTMLButtonElement);
      const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 :
        (index + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
      items[next]?.focus();
    } else {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
  });

  return {
    update(choices: ModelChoice[], model: ModelChoice | undefined, effort: string | undefined, enabled: boolean) {
      const focused = document.activeElement;
      const hadFocus = popup.contains(focused);
      const inEffort = effortMenu.contains(focused);
      trigger.hidden = !model;
      trigger.disabled = !enabled;
      if (!enabled) dismiss();
      const modelName = model?.label ?? "";
      const effortName = effort ? effortLabels[effort] ?? effort : "";
      if (modelLabel.textContent !== modelName) modelLabel.textContent = modelName;
      if (effortLabel.textContent !== effortName) effortLabel.textContent = effortName;
      if (effortValue.textContent !== effortName) effortValue.textContent = effortName;
      const label = ["Model settings for next message", modelName, effortName].filter(Boolean).join(", ");
      if (trigger.getAttribute("aria-label") !== label) trigger.setAttribute("aria-label", label);
      const efforts = model?.reasoning_efforts ?? [];
      effortRow.hidden = efforts.length === 0;
      if (effortRow.hidden) effortOpen = false;
      options("model-options", choices, model?.id, onModel);
      options("effort-options", efforts.map(id => ({id, label: effortLabels[id] ?? id})), effort, onEffort);
      if (expanded()) {
        position();
        if (hadFocus && focused instanceof HTMLElement && !focused.getClientRects().length) {
          const panel = inEffort && !effortMenu.hidden ? effortMenu : modelMenu;
          focusChoice(panel, focused.dataset.value);
        }
      }
    },
    dismiss,
  };
}

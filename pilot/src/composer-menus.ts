import type {RunMode} from "./chat";

export type ModelChoice = {id: string; label: string; reasoning_efforts?: string[]; default_reasoning_effort?: string};
type Choice<Id extends string> = {id: Id; label: string};
const effortLabels: Record<string, string> = {low: "Low", medium: "Medium", high: "High", xhigh: "Extra High", max: "Max"};
const runModes: Choice<RunMode>[] = [{id: "default", label: "Default"}, {id: "plan", label: "Plan"}];

function focusChoice(panel: HTMLElement, preferred?: string) {
  const items = Array.from(panel.querySelectorAll<HTMLButtonElement>("[data-value]"));
  const selected = items.find(item => item.getAttribute("aria-checked") === "true");
  (items.find(item => item.dataset.value === preferred) ?? selected ?? items[0])?.focus();
}

function moveFocus(panel: HTMLElement, key: string) {
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(key)) return false;
  const items = Array.from(panel.querySelectorAll<HTMLButtonElement>("button:not([hidden])"));
  const index = items.indexOf(document.activeElement as HTMLButtonElement);
  const next = key === "Home" ? 0 : key === "End" ? items.length - 1 :
    (index + (key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
  items[next]?.focus();
  return true;
}

function positionPopover(trigger: HTMLElement, popup: HTMLElement) {
  const anchor = trigger.getBoundingClientRect();
  popup.style.right = `clamp(8px, ${innerWidth - anchor.right}px, calc(100vw - var(--settings-panel-width) - 8px))`;
  popup.style.bottom = innerHeight - anchor.top + 6 + "px";
  popup.style.setProperty("--settings-room", Math.max(0, anchor.top - 14) + "px");
  return anchor;
}

function setupPopover(trigger: HTMLButtonElement, popup: HTMLElement, focusInitial: () => void,
                      position: () => void, onOpen?: () => void) {
  const expanded = () => popup.matches(":popover-open");

  function dismiss(focus = false) {
    if (!expanded()) return;
    popup.hidePopover();
    if (focus) trigger.focus({preventScroll:true});
  }

  trigger.onkeydown = event => {
    if (event.key === "Tab" && expanded()) {
      dismiss();
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    if (!expanded()) {
      trigger.click();
      if (expanded()) focusInitial();
    }
  };
  popup.addEventListener("beforetoggle", event => {
    const opening = event.newState === "open";
    trigger.setAttribute("aria-expanded", String(opening));
    if (opening) {
      onOpen?.();
      position();
    }
  });
  popup.addEventListener("toggle", () => {
    if (expanded() && !popup.contains(document.activeElement)) focusInitial();
  });
  window.addEventListener("resize", () => { if (expanded()) position(); });
  return {expanded, dismiss};
}

function options<Id extends string>(groupId: string, choices: Choice<Id>[], selected: Id | undefined, onChoose: (id: Id) => void) {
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
      option.onclick = () => onChoose(id);
      return option;
    }));
  }
  for (const option of group.querySelectorAll("button")) {
    const checked = String(option.dataset.value === selected);
    if (option.getAttribute("aria-checked") !== checked) option.setAttribute("aria-checked", checked);
  }
}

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

  const {expanded, dismiss} = setupPopover(trigger, popup, () => focusChoice(effortOpen ? effortMenu : modelMenu),
    position, () => { effortOpen = false; });

  function position() {
    const focused = document.activeElement;
    const anchor = positionPopover(trigger, popup);
    const sideBySide = anchor.right >= 530;
    popup.classList.toggle("settings-side-by-side", sideBySide);
    modelMenu.hidden = effortOpen && !sideBySide;
    effortMenu.hidden = !effortOpen;
    effortRow.setAttribute("aria-expanded", String(effortOpen));
    back.hidden = sideBySide;
    if (effortOpen && ((modelMenu.hidden && modelMenu.contains(focused)) || (back.hidden && focused === back))) {
      focusChoice(effortMenu);
    }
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

  effortRow.onclick = () => showEffort();
  effortRow.onpointerenter = event => {
    if (event.pointerType === "mouse" && popup.classList.contains("settings-side-by-side")) showEffort(false);
  };
  back.onclick = showModels;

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
    } else if (!moveFocus(inEffort ? effortMenu : modelMenu, event.key)) {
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
      options("model-options", choices, model?.id, id => { dismiss(true); onModel(id); });
      options("effort-options", efforts.map(id => ({id, label: effortLabels[id] ?? id})), effort,
        id => { dismiss(true); onEffort(id); });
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

export function createRunModeMenu(onMode: (mode: RunMode) => void) {
  const trigger = document.querySelector<HTMLButtonElement>("#run-mode")!;
  const popup = document.getElementById("run-mode-popover")!;
  const position = () => positionPopover(trigger, popup);
  const {expanded, dismiss} = setupPopover(trigger, popup, () => focusChoice(popup), position);

  popup.addEventListener("keydown", event => {
    if (event.key === "Tab") {
      dismiss(true);
      return;
    }
    if (event.key === "Escape") dismiss(true);
    else if (!moveFocus(popup, event.key)) return;
    event.preventDefault();
    event.stopPropagation();
  });

  return {
    update(mode: RunMode, visible: boolean, enabled: boolean) {
      trigger.hidden = !visible;
      trigger.disabled = !enabled;
      if (!visible || !enabled) dismiss();
      const label = mode === "plan" ? "Plan" : "Default";
      if (trigger.textContent !== label) {
        trigger.textContent = label;
        trigger.setAttribute("aria-label", "Run mode for next message, " + label);
      }
      options("mode-options", runModes, mode, value => { dismiss(true); onMode(value); });
    },
    reposition() { if (expanded()) position(); },
    dismiss,
  };
}

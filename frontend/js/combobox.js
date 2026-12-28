// Выбор из длинного списка с поиском по мере ввода (docs/TZ.md, раздел 40, «Детали 32.2»).
// Обычный <select> остаётся источником значения (его читают формы и проверки), поверх него — поле ввода:
// набираете часть названия или ИНН — ниже появляются подходящие строки; стрелки, Enter или щелчок — выбрать.
import { el } from "./ui.js";

const LIMIT = 200;

const norm = (text) => String(text).toLowerCase().replace(/ё/g, "е");

export function comboSelect(select, { placeholder = "начните вводить…" } = {}) {
  const input = el("input", {
    type: "text", class: "combo-input", placeholder, autocomplete: "off",
    "aria-label": `${select.getAttribute("aria-label") || select.labels?.[0]?.textContent?.trim() || "Выбор"}: поиск`,
  });
  const list = el("div", { class: "combo-list", hidden: true, role: "listbox" });
  select.classList.add("combo-native");
  select.tabIndex = -1;
  const node = el("span", { class: "combo" }, input, list, select);
  let shown = []; // [option]
  let active = 0;
  let query = ""; // подпись выбранной записи не ограничивает список при открытии

  const options = () => [...select.options];
  const labelOf = () => (select.value ? select.selectedOptions[0]?.textContent ?? "" : "");
  const sync = () => {
    query = "";
    input.value = labelOf();
    input.disabled = select.disabled;
    input.title = input.value;
    node.hidden = select.hidden;
    input.setCustomValidity("");
  };

  function render() {
    const words = norm(query).split(/\s+/).filter(Boolean);
    const all = options();
    shown = all.filter((o) => !words.length || words.every((w) => norm(o.textContent).includes(w)));
    active = Math.max(0, Math.min(active, Math.min(shown.length, LIMIT) - 1));
    list.replaceChildren(
      ...shown.slice(0, LIMIT).map((o, i) => el("div", {
        class: `combo-item${i === active ? " active" : ""}${o.value === "" ? " muted" : ""}`, role: "option",
        // mousedown, а не click: иначе поле теряет фокус раньше, чем выбор сработает
        onmousedown: (e) => { e.preventDefault(); pick(o); },
      }, o.textContent)),
      ...(shown.length > LIMIT ? [el("div", { class: "combo-more muted small" }, `ещё ${shown.length - LIMIT} — уточните поиск`)] : []),
      ...(shown.length ? [] : [el("div", { class: "combo-more muted small" }, "Ничего не найдено")]),
    );
    list.querySelector(".combo-item.active")?.scrollIntoView({ block: "nearest" });
  }

  function open() {
    if (select.disabled) return;
    list.hidden = false;
    render();
  }
  function close() {
    list.hidden = true;
    sync();
  }
  function pick(option) {
    delete select.dataset.searchQuery;
    const changed = select.value !== option.value;
    select.value = option.value;
    close();
    if (changed) select.dispatchEvent(new Event("change", { bubbles: true }));
  }

  input.addEventListener("focus", () => {
    delete select.dataset.searchQuery;
    query = "";
    input.select();
    active = Math.max(0, options().findIndex((o) => o.value === select.value));
    open();
  });
  input.addEventListener("click", () => {
    if (list.hidden) {
      query = "";
      active = Math.max(0, options().findIndex((o) => o.value === select.value));
      open();
    }
  });
  input.addEventListener("input", () => {
    query = input.value;
    select.dataset.searchQuery = input.value;
    active = 0;
    open();
  });
  input.addEventListener("blur", () => {
    // поле очистили — значит «не выбрано»; иначе остаётся прежний выбор
    if (!input.value.trim() && select.value) pick(options().find((o) => o.value === "") ?? options()[0]);
    else close();
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (list.hidden) open();
      active = Math.max(0, Math.min(Math.min(shown.length, LIMIT) - 1, active + (e.key === "ArrowDown" ? 1 : -1)));
      render();
    } else if (e.key === "Enter") {
      if (!list.hidden && shown[active]) {
        e.preventDefault();  // не отправлять форму
        pick(shown[active]);
      }
    } else if (e.key === "Escape" && !list.hidden) {
      e.preventDefault();
      e.stopPropagation();  // не закрывать окно операции
      close();
    }
  });
  // значение могли поменять снаружи (перерисовка, выбор программой или проверкой)
  select.addEventListener("change", () => { delete select.dataset.searchQuery; sync(); });
  select.addEventListener("focus", () => input.focus());
  select.addEventListener("invalid", (e) => {
    e.preventDefault();
    input.setCustomValidity(select.validationMessage);
    input.focus();
    input.reportValidity();
  });
  input.addEventListener("input", () => input.setCustomValidity(""));
  new MutationObserver(sync).observe(select, { attributes: true, attributeFilter: ["disabled", "hidden"], childList: true, subtree: true });
  sync();
  return node;
}

export function searchSelects(form, names) {
  for (const name of names) {
    const select = form.elements[name];
    if (!select || select.tagName !== "SELECT" || select.closest(".combo")) continue;
    const parent = select.parentNode, next = select.nextSibling;
    parent.insertBefore(comboSelect(select), next);
  }
}

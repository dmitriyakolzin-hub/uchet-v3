// «Модель года» (docs/TZ.md, раздел 36, «Детали 28.3»): план версии бюджета одним деревом по месяцам —
// ОПиУ, ДДС, остаток денег и долг по графикам кредитов и лизинга. Блоки раскрываются, как в платёжном календаре;
// что раскрыто — запоминается в браузере.
import { api } from "./api.js";
import { date, money } from "./format.js";
import { el, instruction, toast } from "./ui.js";

const STRONG = new Set(["block", "total", "balance"]);

function load(key) {
  try {
    const saved = JSON.parse(localStorage.getItem(key) ?? "null");
    return Array.isArray(saved) ? new Set(saved) : null;
  } catch {
    return null;
  }
}

function save(key, set) {
  try {
    localStorage.setItem(key, JSON.stringify([...set]));
  } catch {
    // браузер не даёт сохранить — раскрытие просто не запомнится
  }
}

export async function openYearModel(view, { org, budget, version, onBack }) {
  const storeKey = `yearmodel.open:${org.id}`;
  const tableBox = el("div", { class: "sheet-scroll model-scroll" });
  const note = el("p", { class: "muted" });
  let data = null;
  let open = load(storeKey);

  view.replaceChildren(
    el("div", { class: "page-head" },
      el("h1", {}, `Модель года: ${budget.title} — ${version.name}`),
      el("button", { type: "button", class: "secondary", onclick: onBack }, "← К бюджетам")),
    instruction("План версии одним деревом по месяцам: ОПиУ и ДДС — те же цифры, что в «План/факт»; «Деньги» — "
      + "фактический остаток плюс плановый денежный поток (красным — месяцы, где остаток уходит в минус); "
      + "«Кредиты и лизинг» — долг по графикам на конец месяца. ▸ раскрывает строку; «Развернуть всё» — все уровни. "
      + "План меняется в сетке «Ввести план», кредиты — на вкладке «Кредиты и лизинг»."),
    el("div", { class: "filters" },
      el("button", { type: "button", class: "secondary", onclick: () => expandAll(true) }, "Развернуть всё"),
      el("button", { type: "button", class: "secondary", onclick: () => expandAll(false) }, "Свернуть всё"),
      el("button", { type: "button", class: "secondary", onclick: () => api.download(
        `/api/budget-versions/${version.id}/model.xlsx`, `модель ${budget.title} ${version.name}.xlsx`) }, "Скачать в Excel")),
    note, tableBox);

  function expandAll(value) {
    if (!data) return;
    const parents = new Set(data.rows.map((r) => r.parent).filter(Boolean));
    open = value ? parents : new Set();
    save(storeKey, open);
    render();
  }

  function render() {
    const byKey = new Map(data.rows.map((r) => [r.key, r]));
    const parents = new Set(data.rows.map((r) => r.parent).filter(Boolean));
    const visible = (row) => {
      for (let p = row.parent; p; p = byKey.get(p)?.parent) if (!open.has(p)) return false;
      return true;
    };
    const head = el("tr", {}, el("th", { class: "sticky" }, ""), ...data.columns.map((c) => el("th", {}, c.title)));
    const body = [];
    for (const row of data.rows) {
      if (!visible(row)) continue;
      const hasChildren = parents.has(row.key);
      const isOpen = open.has(row.key);
      const toggle = hasChildren
        ? el("button", { type: "button", class: "tree-toggle", "aria-expanded": String(isOpen),
          "aria-label": `${isOpen ? "Свернуть" : "Раскрыть"}: ${row.title}`,
          onclick: () => { if (isOpen) open.delete(row.key); else open.add(row.key); save(storeKey, open); render(); } },
        isOpen ? "▾" : "▸")
        : el("span", { class: "tree-toggle" }, "");
      const negative = new Set(row.negative);
      body.push(el("tr", { class: `model-${row.kind}`, "data-key": row.key, "data-level": row.level },
        el("td", { class: "sticky", style: `padding-left: ${6 + row.level * 16}px`, title: row.title }, toggle, " ", row.title),
        ...data.columns.map((c) => {
          const v = row.values[c.key];
          const gap = negative.has(c.key) || (c.key === "total" && negative.size && row.key.startsWith("cash"));
          return el("td", { class: `num${gap ? " gap" : ""}${STRONG.has(row.kind) ? " strong" : ""}`,
            title: gap ? "Кассовый разрыв: остаток денег меньше нуля" : undefined },
          v !== undefined && Number(v) ? money(v) : "");
        })));
    }
    tableBox.replaceChildren(el("table", { class: "pay-sheet year-model" }, el("thead", {}, head), el("tbody", {}, ...body)));
  }

  try {
    data = await api.get(`/api/budget-versions/${version.id}/model`);
  } catch (err) {
    tableBox.replaceChildren(el("p", { class: "error" }, err.message));
    toast(err.message, "error");
    return;
  }
  if (!open) open = new Set(data.rows.filter((r) => r.kind === "block").map((r) => r.key));  // сначала — блоки раскрыты
  note.textContent = `Остаток денег на начало — фактический на ${date(data.cash_date)}.`;
  render();
}

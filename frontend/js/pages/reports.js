// «Отчёты»: общие фильтры и вкладки отчётов. Каждый отчёт раскрывается до проводок.
import { api } from "../api.js";
import { balanceReport } from "../reports/balance.js";
import { ddsReport } from "../reports/dds.js";
import { debtsReport } from "../reports/debts.js";
import { investmentsReport } from "../reports/investments.js";
import { managementReport } from "../reports/management.js";
import { osvReport } from "../reports/osv.js";
import { planFactReport } from "../reports/planfact.js";
import { plReport } from "../reports/pl.js";
import { reportFilters } from "../reports/common.js";
import { stockReport } from "../reports/stock.js";
import { notesButton, takePendingNote } from "../notes.js";
import { openOperation } from "../opform.js";
import { el, toast } from "../ui.js";
import { loadReferences } from "./journal.js";

const ORG_KEY = "uchet3_org";
const TAB_KEY = "uchet3_report";

function recall(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}
function remember(key, value) {
  try { localStorage.setItem(key, value); } catch { /* не страшно */ }
}

const REPORTS = {
  osv: { title: "ОСВ", make: osvReport },
  dds: { title: "ДДС", make: ddsReport },
  pl: { title: "ОПиУ", make: plReport },
  management: { title: "Управленческий", make: managementReport },
  balance: { title: "Баланс", make: balanceReport },
  debts: { title: "Дебиторка и кредиторка", make: debtsReport },
  stock: { title: "Склад", make: stockReport },
  planfact: { title: "План/факт", make: planFactReport },
  investments: { title: "Инвестиции", make: investmentsReport, hideRestricted: true },
};

export async function renderReports(view) {
  const orgs = await api.get("/api/organizations");
  if (!orgs.length) {
    view.replaceChildren(el("h1", {}, "Отчёты"), el("p", { class: "muted" }, "У вас нет доступа ни к одной организации."));
    return;
  }
  // переход к примечанию со страницы журнала — сразу нужная организация
  const pendingNote = takePendingNote();
  let org = orgs.find((o) => o.id === pendingNote?.organization_id) ?? orgs.find((o) => String(o.id) === recall(ORG_KEY)) ?? orgs[0];
  let ref = await loadReferences(org.id);
  let tab = REPORTS[recall(TAB_KEY)] && !(REPORTS[recall(TAB_KEY)].hideRestricted && org.restricted) ? recall(TAB_KEY) : "osv";
  let report = null;

  const orgSelect = el("select", { class: "inline-select", "aria-label": "Организация" },
    ...orgs.map((o) => el("option", { value: o.id, selected: o.id === org.id }, o.name)));
  const filters = reportFilters({ ref, scope: org.cfo_scope, onChange: () => reload(), onExcel: () => excel() });
  const tabs = el("div", { class: "tabs" });
  const box = el("div");

  const notes = notesButton({ getOrg: () => org, onGo: (n) => goToNote(n) });
  view.replaceChildren(
    el("div", { class: "page-head" }, el("h1", {}, "Отчёты"), el("label", { class: "inline" }, "Организация ", orgSelect),
      notes.button),
    tabs, filters.box, box,
  );

  const ctx = { org: () => org, ref: () => ref, filters, reload: () => reload() };

  async function reload() {
    if (!report || !filters.valid()) return;
    try {
      await report.load();
      notes.refresh();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // Переход к примечанию (docs/TZ.md, раздел 23, «Детали 13.2»): нужный отчёт, фильтры и подсвеченная цифра
  async function goToNote(n) {
    if (n.report === "operation") {
      try {
        const op = await api.get(`/api/operations/${n.operation_id}`);
        openOperation({ ref, org, op, perms: org.permissions, onChanged: () => reload() });
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }
    if (n.report === "plan") {
      toast(`Примечание к плану: «Бюджеты» → ${n.row_title}, ${n.column_title}`);
      if (!report) await open(tab);
      return;
    }
    if (!REPORTS[n.report]) {
      toast("Этот отчёт пока без перехода к примечанию", "error");
      return;
    }
    filters.set(n);
    await open(n.report, (r) => {
      if (n.variant) r.setVariant?.(n.variant);
      r.setColumn?.(n.column_key);
    });
    report.notes?.focus(n.row_key, n.column_key);
  }

  async function excel() {
    if (!filters.valid()) return;
    try {
      await report.excel();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function open(key, prepare = null) {
    tab = key;
    remember(TAB_KEY, key);
    tabs.replaceChildren(...Object.entries(REPORTS).filter(([, r]) => !(r.hideRestricted && org.restricted)).map(([k, r]) =>
      el("button", { type: "button", class: `tab${k === key ? " active" : ""}`, onclick: () => open(k) }, r.title)));
    const reportBox = el("div");
    box.replaceChildren(reportBox);
    if (key === "management") filters.defaultYear();
    report = REPORTS[key].make({ box: reportBox, ctx });
    await report.ready;
    prepare?.(report);
    await reload();
  }

  orgSelect.addEventListener("change", async () => {
    org = orgs.find((o) => String(o.id) === orgSelect.value);
    remember(ORG_KEY, org.id);
    ref = await loadReferences(org.id);
    filters.setRef(ref, org.cfo_scope);
    await report.reset();
    await reload();
  });

  if (pendingNote) await goToNote(pendingNote);
  else await open(tab);
}

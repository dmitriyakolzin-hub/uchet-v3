// «Журнал операций»: фильтры, таблица операций, массовые действия, форма операции.
import { api } from "../api.js";
import { articleIndex } from "../articles.js";
import { openBulkEdit } from "../bulkedit.js";
import { date, isoDate, money, parseNumber, sumMoney, yearBounds } from "../format.js";
import { notesButton, setPendingNote } from "../notes.js";
import { openOperation } from "../opform.js";
import { multiSelect } from "../multiselect.js";
import { el, makeTable, toast } from "../ui.js";
import { openTransfers } from "../transfers.js";

const ORG_KEY = "uchet3_org";
const LIMIT = 1000;  // больше сервер не отдаёт — за год операций бывает больше, тогда «уточните фильтр»
const STATUSES = [["", "Все статусы"], ["draft", "Черновики"], ["posted", "Проведённые"], ["cancelled", "Аннулированные"]];
const STATUS_TITLES = { draft: "Черновик", posted: "Проведена", cancelled: "Аннулирована" };
const BULK = [
  { action: "post", label: "Провести", perm: "post" },
  { action: "unpost", label: "Вернуть в черновик", perm: "post" },
  { action: "cancel", label: "Аннулировать", perm: "post" },
  { action: "restore", label: "Восстановить", perm: "post" },
  { action: "delete", label: "Удалить черновики", perm: "draft", confirm: true },
];

function recall(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}
function remember(key, value) {
  try { localStorage.setItem(key, value); } catch { /* не страшно */ }
}

const withCode = (item, label) => (item.code ? `${item.code} ${label}` : label);

// Все справочники, нужные форме операции и фильтрам
export async function loadReferences(orgId) {
  const o = `/api/organizations/${orgId}`;
  const [accounts, articles, currencies, entities, bankAccounts, counterparties, contracts, employees, nomenclature, warehouses, cfos,
    fixedAssets, executors, projects] =
    await Promise.all([
      api.get("/api/accounts"), api.get(`${o}/articles`), api.get("/api/currencies"),
      api.get(`${o}/legal-entities`), api.get(`${o}/bank-accounts`), api.get(`${o}/counterparties`),
      api.get(`${o}/contracts`), api.get(`${o}/employees`), api.get(`${o}/nomenclature`),
      api.get(`${o}/warehouses`), api.get(`${o}/cfos`), api.get(`${o}/fixed-assets`),
      api.get(`${o}/executors`), api.get(`${o}/investment-projects`),
    ]);
  const cfoNames = new Map(cfos.map((c) => [String(c.id), c.name]));
  const activeOnly = (items) => items.filter((i) => i.is_active);
  const index = articleIndex(articles);
  return {
    accounts, articles, currencies, entities,
    // статьи без подстатей (только их ставят в операции), подпись «код путь», системные статьи по ключу
    leafArticles: index.leaves, articleLabel: index.label, articleByKey: index.byKey,
    bankAccounts: activeOnly(bankAccounts), counterparties: activeOnly(counterparties), contracts: activeOnly(contracts),
    employees: activeOnly(employees), nomenclature: activeOnly(nomenclature), warehouses: activeOnly(warehouses),
    cfos: activeOnly(cfos), fixedAssets: activeOnly(fixedAssets), executors: activeOnly(executors), projects,
    // в подписи — код, если указан: по нему удобно искать в списках
    executorLabel: new Map(executors.map((e) => [e.id, withCode(e, e.parent_id
      ? `${executors.find((x) => x.id === e.parent_id)?.name ?? ""} / ${e.name}` : e.name)])),
    cfoLabel: new Map(cfos.map((c) => [c.id, withCode(c, c.path.split(".").map((id) => cfoNames.get(id)).join(" / "))])),
    counterpartyName: new Map(counterparties.map((c) => [c.id, c.name])),
    rubId: currencies.find((c) => c.is_base)?.id,
    today: isoDate(new Date()),
  };
}

export async function renderJournal(view) {
  const orgs = await api.get("/api/organizations");
  if (!orgs.length) {
    view.replaceChildren(el("h1", {}, "Журнал операций"), el("p", { class: "muted" }, "У вас нет доступа ни к одной организации."));
    return;
  }
  let org = orgs.find((o) => String(o.id) === recall(ORG_KEY)) ?? orgs[0];
  let ref = await loadReferences(org.id);
  const [periodStart, periodEnd] = yearBounds();  // по умолчанию — весь текущий год

  // --- Фильтры ---
  const orgSelect = el("select", { class: "inline-select", "aria-label": "Организация" },
    ...orgs.map((o) => el("option", { value: o.id, selected: o.id === org.id }, o.name)));
  const f = {
    date_from: el("input", { type: "date", "aria-label": "С даты" }),
    date_to: el("input", { type: "date", "aria-label": "По дату" }),
    q: el("input", { type: "search", placeholder: "Поиск в описании", "aria-label": "Поиск" }),
  };
  // фильтры с выбором нескольких значений (docs/TZ.md, раздел 25)
  const ms = {
    status: multiSelect({ label: "Статусы", allLabel: "Все статусы", onChange: () => load() }),
    legal_entity_id: multiSelect({ label: "Юрлица", allLabel: "Все юрлица", onChange: () => load() }),
    account_id: multiSelect({ label: "Счета", allLabel: "Все счета", onChange: () => load() }),
    counterparty_id: multiSelect({ label: "Контрагенты", allLabel: "Все контрагенты", onChange: () => load() }),
    article_id: multiSelect({ label: "Статьи", allLabel: "Все статьи", onChange: () => load() }),
  };
  // фильтр по сумме операции: равно / больше / меньше / от–до (docs/TZ.md, раздел 40, «Детали 35.1»)
  const amountOp = el("select", { "aria-label": "Сумма: условие" },
    ...[["", "Сумма — любая"], ["eq", "Сумма ="], ["gt", "Сумма >"], ["lt", "Сумма <"], ["between", "Сумма от–до"]]
      .map(([v, t]) => el("option", { value: v }, t)));
  const amountFrom = el("input", { type: "text", inputmode: "decimal", class: "amount-input", placeholder: "сумма", "aria-label": "Сумма", hidden: true });
  const amountTo = el("input", { type: "text", inputmode: "decimal", class: "amount-input", placeholder: "до", "aria-label": "Сумма до", hidden: true });
  const amountBox = el("span", { class: "amount-filter" }, amountOp, amountFrom, amountTo);
  function syncAmount() {
    amountFrom.hidden = !amountOp.value;
    amountTo.hidden = amountOp.value !== "between";
    amountFrom.placeholder = amountOp.value === "between" ? "от" : "сумма";
  }
  amountOp.addEventListener("change", () => { syncAmount(); if (amountFrom.value || amountTo.value) load(); });
  for (const node of [amountFrom, amountTo]) node.addEventListener("change", load);
  function amountParams(params) {
    if (!amountOp.value) return;
    const a = parseNumber(amountFrom.value);
    const b = amountOp.value === "between" ? parseNumber(amountTo.value) : null;
    for (const [key, v] of [["amount", a], ["amount_to", b]]) {
      if (v !== null && !/^-?\d+(\.\d{1,2})?$/.test(v)) throw new Error(`Сумма: «${key === "amount" ? amountFrom.value : amountTo.value}» — не число`);
    }
    if (a === null && b === null) return;
    params.set("amount_op", amountOp.value);
    if (a !== null) params.set("amount", a);
    if (b !== null) params.set("amount_to", b);
  }
  f.date_from.value = periodStart;
  f.date_to.value = periodEnd;

  // в списках фильтров — только значения, которые есть у операций, отобранных остальными фильтрами
  // (facets с сервера; пока их нет — все значения справочника)
  let facets = null;
  function fillFilterLists() {
    const only = (key, items) => {
      if (!facets) return items;
      const allowed = new Set(facets[key].map(String));
      return items.filter(([v]) => allowed.has(String(v)));
    };
    ms.status.setOptions(only("status", STATUSES.filter(([v]) => v)));
    ms.legal_entity_id.setOptions(only("legal_entity_id", ref.entities.map((e) => [e.id, e.short_name])));
    ms.account_id.setOptions(only("account_id", ref.accounts.map((a) => [a.id, `${a.code} ${a.name}`])));
    ms.counterparty_id.setOptions(only("counterparty_id",
      ref.counterparties.map((c) => [c.id, c.inn ? `${c.name} (${c.inn})` : c.name])));
    ms.article_id.setOptions(only("article_id", ref.articles.map((a) => [a.id, ref.articleLabel.get(a.id) ?? a.name])));
  }
  fillFilterLists();

  const newButton = el("button", { type: "button", onclick: () => openForm(null) }, "Новая операция");
  // внутренние передачи между направлениями — бюджет ЦФО (docs/TZ.md, раздел 29, «Детали 20.1», «Детали 20.4»)
  const internalButton = el("button", { type: "button", class: "secondary", onclick: () => openTransfers({
    org, ref, canPost: org.permissions.includes("post"), onChanged: load }) }, "Внутренние передачи");
  const canInternal = () => !org.restricted;
  const bulkBar = el("div", { class: "bulk-bar", hidden: true });
  const summary = el("p", { class: "muted" });
  const tableBox = el("div");

  // примечания организации: к операции — открыть её, к цифре отчёта — перейти в «Отчёты»
  const notes = notesButton({ getOrg: () => org, onGo: async (n) => {
    if (n.report !== "operation") {
      setPendingNote(n);
      location.hash = "#/reports";
      return;
    }
    try {
      openForm(await api.get(`/api/operations/${n.operation_id}`));
    } catch (err) {
      toast(err.message, "error");
    }
  } });
  view.replaceChildren(
    el("div", { class: "page-head" }, el("h1", {}, "Журнал операций"), el("label", { class: "inline" }, "Организация ", orgSelect),
      notes.button),
    el("div", { class: "filters" }, f.date_from, f.date_to, ...Object.values(ms).map((m) => m.node), amountBox, f.q),
    el("div", { class: "page-head" }, summary, el("div", { class: "inline" }, internalButton, newButton)),
    bulkBar,
    tableBox,
  );

  const accountCode = () => new Map(ref.accounts.map((a) => [a.id, a.code]));
  let codes = accountCode();
  const entityName = () => new Map(ref.entities.map((e) => [e.id, e.short_name]));
  let entities = entityName();
  const articleName = () => ref.articleLabel;
  let articles = articleName();

  const table = makeTable(tableBox, {
    index: "id",
    fitWindow: true,  // шапка остаётся вверху окна при прокрутке (32.1)
    selectableRows: "highlight",  // отмечают только флажки; щелчок по строке открывает операцию
    columns: [
      { formatter: "rowSelection", titleFormatter: "rowSelection", hozAlign: "center", headerSort: false, width: 44 },
      { title: "№", field: "number", width: 75, sorter: "number" },
      { title: "Дата", field: "op_date", width: 110, formatter: (c) => date(c.getValue()) },
      {
        title: "Статус", field: "status", width: 130,
        formatter: (c) => `<span class="status status-${c.getValue()}">${STATUS_TITLES[c.getValue()]}</span>`,
      },
      { title: "Юрлицо", field: "legal_entity_id", width: 120, formatter: (c) => escape(entities.get(c.getValue()) ?? "") },
      { title: "Статья", field: "article_id", widthGrow: 2, formatter: (c) => escape(articles.get(c.getValue()) ?? "") },
      {
        title: "Проводки", field: "postings", widthGrow: 2, headerSort: false,
        formatter: (c) => escape(c.getValue().map((p) => `${codes.get(p.debit_account_id) ?? "?"} → ${codes.get(p.credit_account_id) ?? "?"}`).join(", ")),
      },
      { title: "Описание", field: "description", widthGrow: 3, tooltip: true },
      { title: "Сумма, ₽", field: "total_rub", width: 140, hozAlign: "right", sorter: "number", formatter: (c) => money(c.getValue()) },
    ],
    rowFormatter: (row) => row.getElement().classList.toggle("row-archived", row.getData().status === "cancelled"),
  });
  // щелчок по строке открывает операцию; по флажку — только отмечает
  table.on("cellClick", (_e, cell) => {
    if (cell.getColumn().getDefinition().formatter === "rowSelection") return;
    openForm(cell.getRow().getData());
  });
  table.on("rowSelectionChanged", () => renderBulk());

  function escape(text) {
    return String(text).replace(/[&<>"]/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[ch]);
  }

  function renderBulk() {
    const selected = table.getSelectedData();
    const allowed = BULK.filter((b) => org.permissions.includes(b.perm));
    bulkBar.hidden = selected.length === 0 || allowed.length === 0;
    bulkBar.replaceChildren(
      el("span", {}, `Отмечено: ${selected.length}`),
      ...allowed.map((b) => el("button", { type: "button", class: "secondary", onclick: () => runBulk(b, selected) }, b.label)),
      el("button", { type: "button", onclick: () => openBulkEdit({ ref, org, ops: selected, onDone: load }) }, "Изменить выбранные"),
    );
  }

  async function runBulk(b, selected) {
    if (b.confirm && !confirm(`${b.label}: ${selected.length} шт.?`)) return;
    try {
      const result = await api.post(`/api/organizations/${org.id}/operations/bulk`, { action: b.action, ids: selected.map((o) => o.id) });
      const numbers = new Map(selected.map((o) => [o.id, o.number]));
      if (result.failed === 0) {
        toast(`${b.label}: выполнено ${result.done}`);
      } else {
        showBulkErrors(b.label, result, numbers);
      }
      await load();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function showBulkErrors(label, result, numbers) {
    const dialog = el(
      "dialog",
      { class: "dialog wide" },
      el("h2", {}, `${label}: выполнено ${result.done}, не выполнено ${result.failed}`),
      el("ul", { class: "error-list" }, ...result.results.filter((r) => !r.ok).map((r) => el("li", {}, `№ ${numbers.get(r.id) ?? r.id}: ${r.error}`))),
      el("div", { class: "form-actions" }, el("button", { type: "button", onclick: () => dialog.close() }, "Понятно")),
    );
    document.body.append(dialog);
    dialog.addEventListener("close", () => dialog.remove());
    dialog.showModal();
  }

  let loadToken = 0;  // запоздавший ответ прежнего запроса не затирает новый
  async function load() {
    const token = ++loadToken;
    const params = new URLSearchParams({ limit: LIMIT, opening: "false" });
    for (const [key, node] of Object.entries(f)) if (node.value) params.set(key, node.value);
    for (const [key, m] of Object.entries(ms)) for (const v of m.values()) params.append(key, v);
    try {
      amountParams(params);
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const facetParams = new URLSearchParams(params);
    facetParams.delete("limit");
    const [data, found] = await Promise.all([
      api.get(`/api/organizations/${org.id}/operations?${params}`),
      api.get(`/api/organizations/${org.id}/operations/facets?${facetParams}`),
    ]);
    if (token !== loadToken) return;
    facets = found;
    fillFilterLists();
    await table.setData(data.items);
    const total = sumMoney(data.items.filter((o) => o.status === "posted").map((o) => o.total_rub));
    summary.textContent = data.total > data.items.length
      ? `Показано ${data.items.length} из ${data.total} — уточните фильтр`
      : `Операций: ${data.total}`;
    if (data.items.length) summary.textContent += ` · сумма проведённых: ${money(total)} ₽`;
    renderBulk();
  }

  function openForm(op) {
    // после формы: в фильтрах — и контрагенты, добавленные прямо из операции
    openOperation({ ref, org, op, perms: org.permissions, onChanged: async () => { fillFilterLists(); await load(); notes.refresh(); } });
  }

  newButton.hidden = !org.permissions.includes("draft");
  internalButton.hidden = !canInternal();
  for (const node of Object.values(f)) node.addEventListener("change", load);
  f.q.addEventListener("input", () => { clearTimeout(f.q.timer); f.q.timer = setTimeout(load, 400); });
  orgSelect.addEventListener("change", async () => {
    org = orgs.find((o) => String(o.id) === orgSelect.value);
    remember(ORG_KEY, org.id);
    ref = await loadReferences(org.id);
    facets = null;
    notes.refresh();
    codes = accountCode();
    entities = entityName();
    articles = articleName();
    fillFilterLists();
    newButton.hidden = !org.permissions.includes("draft");
    internalButton.hidden = !canInternal();
    await load();
  });

  await table.ready;
  await load();
}

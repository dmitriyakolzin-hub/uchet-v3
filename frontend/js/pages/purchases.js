// «Закупки» (docs/TZ.md, раздел 37): приходные накладные поставщиков — загрузка из Excel учётной программы, список
// накладных; товары с ценами по месяцам и аномалии цен — шаги 29.2–29.3.
import { api } from "../api.js";
import { date as ruDate, money, quantity, yearBounds } from "../format.js";
import { el, instruction, makeTable, toast } from "../ui.js";

const ORG_KEY = "uchet3_org";
const OP_STATUS = { draft: "черновик", posted: "проведена", cancelled: "аннулирована" };
const MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь",
  "декабрь"];
const monthTitle = (m) => `${MONTHS[Number(m.slice(5, 7)) - 1]} ${m.slice(0, 4)}`;

function recall(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}
function remember(key, value) {
  try { localStorage.setItem(key, value); } catch { /* не страшно */ }
}

export async function renderPurchases(view) {
  const orgs = (await api.get("/api/organizations")).filter((o) => o.permissions.includes("view") && !o.restricted);
  if (!orgs.length) {
    view.replaceChildren(el("h1", {}, "Закупки"), el("p", { class: "muted" }, "Раздел недоступен."));
    return;
  }
  let org = orgs.find((o) => String(o.id) === recall(ORG_KEY)) ?? orgs[0];
  const orgSelect = el("select", { class: "inline-select", "aria-label": "Организация" },
    ...orgs.map((o) => el("option", { value: o.id, selected: o.id === org.id }, o.name)));
  const tabsBox = el("div", { class: "tabs" });
  const body = el("div");
  view.replaceChildren(
    el("div", { class: "page-head" }, el("h1", {}, "Закупки"), el("label", { class: "inline" }, "Организация ", orgSelect)),
    tabsBox, body);

  const TABS = [["receipts", "Накладные", renderReceipts]];
  let current = recall("purchases.tab") ?? "receipts";
  if (!TABS.some(([key]) => key === current)) current = "receipts";
  function show() {
    tabsBox.replaceChildren(...TABS.map(([key, title]) => el("button", {
      type: "button", class: `tab${key === current ? " active" : ""}`,
      onclick: () => { current = key; remember("purchases.tab", key); show(); },
    }, title)));
    const box = el("div");
    body.replaceChildren(box);
    TABS.find(([key]) => key === current)[2](box, org);
  }
  orgSelect.addEventListener("change", () => {
    org = orgs.find((o) => String(o.id) === orgSelect.value);
    remember(ORG_KEY, String(org.id));
    show();
  });
  show();
}

// --- Накладные ---

async function renderReceipts(box, org) {
  const canLoad = org.permissions.includes("post");
  const [from, to] = yearBounds();
  const filters = { date_from: from, date_to: to, q: "" };
  const fromInput = el("input", { type: "date", value: filters.date_from });
  const toInput = el("input", { type: "date", value: filters.date_to });
  const search = el("input", { type: "search", placeholder: "№ накладной или поставщик" });
  const summary = el("p", { class: "muted" });
  const tableBox = el("div");
  box.replaceChildren(
    instruction(
      "Накладные загружаются из выгрузки учётной программы «Образ: Приходная накладная» (Excel): строка — товар. "
      + "Сначала программа проверяет файл и показывает, что будет создано, — ничего не сохраняя; затем «Загрузить». "
      + "Большой файл загружается по месяцам — дождитесь окончания.",
      el("br"),
      "Чего нет в справочниках, создаётся: поставщики (по наименованию; вид «физлицо» без ИНН — ИНН можно дописать), "
      + "товары (по коду номенклатуры), склады. По накладной — операция журнала Дт 10 (или выбранный счёт) — Кт 60.01 "
      + "и накладная в «Платёжном календаре → Накладные поставщиков» (уже загруженная там с той же суммой и датой "
      + "привязывается, а не дублируется).",
      el("br"),
      "Повторная загрузка не задваивает: неизменённые накладные пропускаются, изменённые — заменяются (операция журнала "
      + "и сумма в календаре обновляются). Цена товара — сумма ÷ количество: в файле цена бывает за тару (мешок, пачку)."),
    el("div", { class: "filters" },
      el("label", {}, "с ", fromInput), el("label", {}, "по ", toInput), search,
      canLoad ? el("button", { type: "button", onclick: () => openUpload(org, load) }, "Загрузить накладные…") : null),
    summary, tableBox);

  let table = null;
  async function load() {
    filters.date_from = fromInput.value;
    filters.date_to = toInput.value;
    const params = new URLSearchParams(Object.entries({ ...filters, q: search.value.trim() }).filter(([, v]) => v));
    let data;
    try {
      data = await api.get(`/api/organizations/${org.id}/purchase-receipts?${params}`);
    } catch (err) {
      summary.textContent = err.message;
      return;
    }
    summary.textContent = `Накладных: ${data.total}, на сумму ${money(data.amount)} ₽`
      + (data.truncated ? ` (показаны последние ${data.receipts.length})` : "");
    const rows = data.receipts.map((r) => ({ ...r, op: r.operation_number ? `№ ${r.operation_number} · ${OP_STATUS[r.operation_status]}` : "—" }));
    if (!table) {
      table = makeTable(tableBox, {
        data: rows, fitWindow: true, pagination: true, paginationSize: 100,
        columns: [
          { title: "Дата", field: "doc_date", formatter: (c) => ruDate(c.getValue()), width: 100 },
          { title: "№", field: "number", width: 100 },
          { title: "Вх. №", field: "in_number", width: 100 },
          { title: "Поставщик", field: "counterparty_name", minWidth: 180 },
          { title: "Строк", field: "lines", hozAlign: "right", width: 80 },
          { title: "Сумма", field: "amount", hozAlign: "right", formatter: (c) => money(c.getValue()), width: 130 },
          { title: "Операция журнала", field: "op", width: 170 },
          { title: "Юрлицо", field: "legal_entity_name", width: 120 },
        ],
      });
      table.on("rowClick", (_e, row) => openReceipt(row.getData().id, canLoad, load));
    } else {
      table.replaceData(rows);
    }
  }
  for (const input of [fromInput, toInput]) input.addEventListener("change", load);
  let timer;
  search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(load, 300); });
  await load();
}

async function openReceipt(id, canDelete, onChanged) {
  let r;
  try {
    r = await api.get(`/api/purchase-receipts/${id}`);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const rows = r.items.map((x) => el("tr", {},
    el("td", {}, x.article), el("td", {}, x.nomenclature_name), el("td", {}, x.warehouse_name),
    el("td", { class: "num" }, `${quantity(x.quantity)} ${x.unit}`),
    el("td", { class: "num" }, x.price ? money(x.price) : "—"),
    el("td", { class: "num" }, money(x.amount)),
    el("td", { class: "muted" }, [x.tare, x.file_price && x.price && Number(x.file_price) !== Number(x.price) ? `цена в файле ${money(x.file_price)}` : null].filter(Boolean).join(" · "))));
  const close = el("button", { type: "button", class: "secondary" }, "Закрыть");
  const remove = canDelete ? el("button", { type: "button", class: "secondary danger" }, "Удалить накладную") : null;
  const error = el("p", { class: "error" });
  const dialog = el("dialog", { class: "dialog wide" },
    el("h2", {}, `Накладная № ${r.number} от ${ruDate(r.doc_date)}`),
    el("p", {}, r.counterparty_name, r.in_number ? ` · вх. № ${r.in_number}${r.in_date ? ` от ${ruDate(r.in_date)}` : ""}` : "",
      ` · ${r.legal_entity_name}`),
    el("p", { class: "muted" }, r.operation_number ? `Операция журнала № ${r.operation_number} (${OP_STATUS[r.operation_status]})` : "Без операции журнала (нулевая сумма)",
      r.supplier_invoice_id ? " · есть в «Накладных поставщиков» платёжного календаря" : ""),
    el("div", { class: "table-scroll" }, el("table", { class: "receipt-lines" },
      el("thead", {}, el("tr", {}, ...["Код", "Товар", "Склад", "Количество", "Цена за ед.", "Сумма", ""].map((t) => el("th", {}, t)))),
      el("tbody", {}, ...rows),
      el("tfoot", {}, el("tr", {}, el("td", { colspan: 5 }, "Итого"), el("td", { class: "num" }, money(r.amount)), el("td"))))),
    error, el("div", { class: "form-actions" }, remove, close));
  document.body.append(dialog);
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.remove());
  remove?.addEventListener("click", async () => {
    if (!confirm(`Удалить накладную № ${r.number}? Черновик операции журнала и накладная в календаре удалятся.`)) return;
    try {
      await api.delete(`/api/purchase-receipts/${id}`);
      dialog.close();
      toast("Накладная удалена");
      onChanged();
    } catch (err) {
      error.textContent = err.message;
    }
  });
  dialog.showModal();
}

// --- Загрузка ---

function mergeResults(parts) {
  const sum = (key) => parts.reduce((s, p) => s + p[key], 0);
  const uniq = (key) => [...new Set(parts.flatMap((p) => p[key]))];
  return {
    documents: sum("documents"), created: sum("created"), updated: sum("updated"), unchanged: sum("unchanged"),
    lines: sum("lines"), zero_lines: sum("zero_lines"), operations: sum("operations"), posted: sum("posted"),
    invoices_created: sum("invoices_created"), invoices_linked: sum("invoices_linked"),
    amount: parts.reduce((s, p) => s + Number(p.amount), 0),
    new_counterparties: uniq("new_counterparties"), new_items: uniq("new_items"), new_warehouses: uniq("new_warehouses"),
    new_units: uniq("new_units"), not_posted: parts.flatMap((p) => p.not_posted), errors: parts.flatMap((p) => p.errors),
  };
}

function resultView(r, dryRun, scanErrors) {
  const errors = [...scanErrors, ...r.errors];
  const list = (title, items, limit = 30) => (items.length ? el("details", {}, el("summary", {}, `${title}: ${items.length}`),
    el("ul", {}, ...items.slice(0, limit).map((x) => el("li", {}, x)), items.length > limit ? el("li", { class: "muted" }, `… и ещё ${items.length - limit}`) : null)) : null);
  return el("div", {},
    el("p", {}, `${dryRun ? "Будет" : "Загружено"}: новых накладных ${r.created}, изменённых ${r.updated}, без изменений ${r.unchanged}; `
      + `строк ${r.lines} (с нулевой суммой ${r.zero_lines}) на ${money(r.amount.toFixed(2))} ₽.`),
    el("p", {}, `Операций журнала: ${r.operations}${dryRun ? "" : `, проведено ${r.posted}`}. `
      + `Накладных в календаре: новых ${r.invoices_created}, привязано к уже загруженным ${r.invoices_linked}.`),
    list("Новые поставщики", r.new_counterparties),
    list("Новые товары", r.new_items),
    list("Новые склады", r.new_warehouses),
    list("Новые единицы измерения", r.new_units),
    list("Не проведены", r.not_posted.map(([doc, why]) => `${doc}: ${why}`)),
    errors.length ? el("div", { class: "error" }, list("Ошибки (эти накладные не загружаются)", errors.map(([, msg]) => msg), 100)) : null);
}

async function openUpload(org, onDone) {
  let entities;
  let accounts;
  try {
    [entities, accounts] = await Promise.all([
      api.get(`/api/organizations/${org.id}/legal-entities`),
      api.get(`/api/organizations/${org.id}/purchase-receipts/accounts`),
    ]);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  entities = entities.filter((e) => e.is_active);
  const entity = el("select", { name: "legal_entity_id" }, ...entities.map((e) => el("option", { value: e.id }, e.short_name || e.full_name)));
  const account = el("select", { name: "account_id" }, ...accounts.map((a) => el("option", { value: a.id, selected: a.code === "10" }, `${a.code} ${a.name}`)));
  const post = el("input", { type: "checkbox", name: "post" });
  const file = el("input", { type: "file", accept: ".xlsx" });
  const progress = el("p", { class: "muted" });
  const output = el("div");
  const check = el("button", { type: "button" }, "Проверить файл");
  const load = el("button", { type: "button", disabled: true }, "Загрузить");
  const close = el("button", { type: "button", class: "secondary" }, "Закрыть");
  const dialog = el("dialog", { class: "dialog wide" }, el("h2", {}, "Загрузка приходных накладных"),
    el("div", { class: "form" },
      el("label", {}, "Юрлицо-покупатель"), entity,
      el("label", {}, "Счёт прихода"), account,
      el("label", { class: "check" }, post, " Провести операции журнала сразу (иначе — черновики)"),
      el("label", {}, "Файл Excel (.xlsx)"), file),
    progress, output, el("div", { class: "form-actions" }, close, check, load));
  document.body.append(dialog);
  let busy = false;
  close.addEventListener("click", () => { if (!busy) dialog.close(); });
  dialog.addEventListener("cancel", (e) => { if (busy) e.preventDefault(); });
  dialog.addEventListener("close", () => dialog.remove());
  file.addEventListener("change", () => { load.disabled = true; output.replaceChildren(); progress.textContent = ""; });
  let scan = null;

  async function run(dryRun) {
    const f = file.files[0];
    if (!f) {
      progress.textContent = "Выберите файл";
      return;
    }
    busy = true;
    check.disabled = load.disabled = close.disabled = true;
    output.replaceChildren();
    try {
      if (dryRun || !scan) {
        progress.textContent = "Читаю файл…";
        scan = await api.upload(`/api/organizations/${org.id}/purchase-receipts/scan`, f);
      }
      if (!scan.months.length) {
        progress.textContent = "В файле нет накладных";
        return;
      }
      const parts = [];
      for (const [i, m] of scan.months.entries()) {
        progress.textContent = `${dryRun ? "Проверяю" : "Загружаю"} ${monthTitle(m.month)} (${i + 1} из ${scan.months.length})…`;
        const params = new URLSearchParams({ legal_entity_id: entity.value, account_id: account.value, post: post.checked,
          dry_run: dryRun, month: m.month });
        parts.push(await api.upload(`/api/organizations/${org.id}/purchase-receipts/import?${params}`, f));
      }
      const merged = mergeResults(parts);
      progress.textContent = dryRun
        ? `Проверка закончена: ${scan.months.map((m) => monthTitle(m.month)).join(", ")}. Ничего не сохранено.`
        : "Загрузка закончена.";
      output.replaceChildren(resultView(merged, dryRun, scan.errors));
      if (dryRun) load.disabled = false;
      else {
        toast("Накладные загружены");
        onDone();
      }
    } catch (err) {
      progress.textContent = "";
      output.replaceChildren(el("p", { class: "error" }, err.message));
      if (!dryRun) onDone();
    } finally {
      busy = false;
      check.disabled = close.disabled = false;
    }
  }
  check.addEventListener("click", () => run(true));
  load.addEventListener("click", () => run(false));
  dialog.showModal();
}

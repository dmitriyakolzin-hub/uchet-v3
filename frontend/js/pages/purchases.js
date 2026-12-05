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

  const TABS = [["receipts", "Накладные", renderReceipts], ["items", "Товары", renderItems], ["anomalies", "Аномалии цен", renderAnomalies]];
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
      + "и сумма в календаре обновляются). Цена товара — сумма ÷ количество: в файле цена бывает за тару (мешок, пачку).",
      el("br"),
      "«Сопоставление поставщиков (Excel)» — поставщики из накладных и из оплат (выписки, реестр «ПОСТАВЩИКИ»): один "
      + "поставщик может быть заведён под разными названиями. На листе «Сопоставление» — поставщики из накладных без оплат, "
      + "подсказка похожего названия и жёлтая колонка для выбора из списка (или полное название — поставщик будет переименован). "
      + "Заполненный файл — «Загрузить сопоставление…»: поставщики объединяются, старые названия запоминаются."),
    el("div", { class: "filters" },
      el("label", {}, "с ", fromInput), el("label", {}, "по ", toInput), search,
      canLoad ? el("button", { type: "button", onclick: () => openUpload(org, load) }, "Загрузить накладные…") : null,
      canLoad ? el("button", { type: "button", class: "secondary",
        title: "Поставщики из накладных и из оплат — два списка и лист для сопоставления",
        onclick: () => api.download(`/api/organizations/${org.id}/purchase-receipts/supplier-match.xlsx`, "Сопоставление поставщиков.xlsx")
          .catch((err) => toast(err.message, "error")) }, "Сопоставление поставщиков (Excel)") : null,
      canLoad ? el("button", { type: "button", class: "secondary", onclick: () => pickMatchFile(org, load) },
        "Загрузить сопоставление…") : null),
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

// --- Товары: цены, количество и суммы по месяцам (docs/TZ.md, раздел 37, «Детали 29.2») ---

const GROUPS = [["item", "Товар → поставщики"], ["supplier", "Поставщик → товары"], ["warehouse", "Склад → товары"]];
const METRICS = [["price", "Цена"], ["quantity", "Количество"], ["amount", "Сумма"]];
const shortMonth = (m) => `${m.slice(5, 7)}.${m.slice(2, 4)}`;
const num = (v) => (v == null ? null : Number(v));

const THRESHOLD_KEY = "purchases.threshold";
function thresholdInput(onChange) {
  const input = el("input", { type: "number", min: 1, max: 1000, step: 1, class: "short", value: recall(THRESHOLD_KEY) ?? 15,
    title: "Цена отличается от средней за три предыдущих месяца не меньше чем на столько процентов" });
  input.addEventListener("change", () => {
    if (!(Number(input.value) > 0)) input.value = 15;
    remember(THRESHOLD_KEY, input.value);
    onChange();
  });
  return input;
}
const signed = (dev) => `${Number(dev) > 0 ? "+" : ""}${String(dev).replace(".", ",")} %`;

function nest(rows) {
  const byKey = new Map(rows.map((r) => [r.key, r]));
  const roots = [];
  for (const r of rows) {
    const parent = r.parent ? byKey.get(r.parent) : null;
    if (parent) (parent._children ??= []).push(r);
    else roots.push(r);
  }
  return roots;
}

async function renderItems(box, org) {
  const [from, to] = yearBounds();
  const state = {
    group: recall("purchases.items.group") ?? "item",
    metric: recall("purchases.items.metric") ?? "price",
  };
  const fromInput = el("input", { type: "date", value: from });
  const toInput = el("input", { type: "date", value: to });
  const search = el("input", { type: "search", placeholder: "Товар или код" });
  const group = el("select", { "aria-label": "Группировка" },
    ...GROUPS.map(([k, t]) => el("option", { value: k, selected: k === state.group }, t)));
  const metric = el("select", { "aria-label": "По месяцам" },
    ...METRICS.map(([k, t]) => el("option", { value: k, selected: k === state.metric }, t)));
  const summary = el("p", { class: "muted" });
  const tableBox = el("div");
  const xlsx = el("button", { type: "button", class: "secondary" }, "В Excel");
  const threshold = thresholdInput(() => load());
  box.replaceChildren(
    instruction(
      "Строки приходных накладных по товарам: количество, сумма и цены за период и по месяцам. Цена — за единицу "
      + "товара (сумма ÷ количество), средняя — сумма ÷ количество по строкам с суммой: строки с нулевой суммой идут "
      + "только в количество.",
      el("br"),
      "Если товар покупался у нескольких поставщиков, строку можно раскрыть — цены каждого поставщика. Группировка "
      + "«Поставщик → товары» и «Склад → товары» показывает сумму группы и товары внутри. Щелчок по товару — график цены "
      + "по месяцам и все его накладные.",
      el("br"),
      "Цена месяца сравнивается со средней ценой товара за три предыдущих месяца: отличие не меньше порога — ячейка "
      + "красная (дороже) или зелёная (дешевле), наведите — подробности. Порог меняется в поле «Порог, %»."),
    el("div", { class: "filters" },
      el("label", {}, "с ", fromInput), el("label", {}, "по ", toInput), search,
      el("label", {}, "Группировка ", group), el("label", {}, "По месяцам ", metric),
      el("label", {}, "Порог, % ", threshold), xlsx),
    summary, tableBox);

  let data = null;
  let table = null;
  let token = 0;
  const params = () => new URLSearchParams(Object.entries({
    date_from: fromInput.value, date_to: toInput.value, q: search.value.trim(), group: state.group,
    threshold: threshold.value,
  }).filter(([, v]) => v));

  function cellValue(r, m) {
    const c = r.months[m];
    if (!c) return null;
    return state.metric === "price" ? num(c.price) : state.metric === "quantity" ? (r.kind === "item" ? num(c.quantity) : null) : num(c.amount);
  }

  function draw() {
    const fmt = state.metric === "quantity" ? quantity : money;
    const rows = data.rows.map((r) => {
      const row = { ...r };
      for (const m of data.months) row[`m${m}`] = cellValue(r, m);
      return row;
    });
    const priceCol = (title, field) => ({ title, field, hozAlign: "right", width: 100,
      formatter: (c) => (c.getValue() == null ? "" : money(c.getValue())) });
    const columns = [
      { title: state.group === "item" ? "Товар / поставщик" : "Группа / товар", field: "name", minWidth: 240, frozen: true,
        formatter: (c) => {  // наименования из файла — только текстом, не HTML
          const r = c.getRow().getData();
          if (r.kind === "group") return el("b", {}, r.name);
          return el("span", {}, r.name, r.article && !r.parent ? el("span", { class: "muted" }, ` ${r.article}`) : null);
        } },
      { title: "Ед.", field: "unit", width: 60 },
      { title: "Количество", field: "quantity", hozAlign: "right", width: 110,
        formatter: (c) => (c.getValue() == null ? "" : quantity(c.getValue())) },
      { title: "Сумма", field: "amount", hozAlign: "right", width: 130, formatter: (c) => money(c.getValue()) },
      priceCol("Ср. цена", "avg_price"), priceCol("Мин.", "min_price"), priceCol("Макс.", "max_price"),
      priceCol("Последняя", "last_price"),
      ...(state.group === "item" ? [{ title: "Поставщик", field: "supplier", width: 160,
        formatter: (c) => { const r = c.getRow().getData(); return r.supplier ? el("span", {}, r.supplier) : r.suppliers > 1 ? el("span", { class: "muted" }, `${r.suppliers} поставщ.`) : ""; } }] : []),
      { title: METRICS.find(([k]) => k === state.metric)[1] + " по месяцам", columns: data.months.map((m) => ({
        title: shortMonth(m), field: `m${m}`, hozAlign: "right", width: 95, headerSort: false,
        formatter: (c) => {
          const cellData = c.getRow().getData().months[m];
          const td = c.getElement();
          td.classList.remove("price-up", "price-down");
          td.removeAttribute("title");
          if (cellData?.dev != null) {
            td.title = `Цена ${money(cellData.price)} к средней за 3 мес. ${money(cellData.base)}: ${signed(cellData.dev)}`;
            if (cellData.anomaly && state.metric === "price") td.classList.add(Number(cellData.dev) > 0 ? "price-up" : "price-down");
          }
          return c.getValue() == null ? "" : fmt(c.getValue());
        } })) },
    ];
    table?.destroy();
    tableBox.replaceChildren();
    table = makeTable(tableBox, {
      data: nest(rows), columns, fitWindow: true, layout: "fitDataStretch",
      dataTree: true, dataTreeStartExpanded: false, dataTreeChildIndent: 18, dataTreeElementColumn: "name",
      placeholder: "Нет накладных за период",
    });
    table.on("rowClick", (e, row) => {
      if (e.target.closest(".tabulator-data-tree-control")) return;
      const r = row.getData();
      if (r.kind === "item" && r.nomenclature_id) openItem(org, r.nomenclature_id, fromInput.value, toInput.value, threshold.value);
    });
  }

  async function load() {
    const my = ++token;
    try {
      const result = await api.get(`/api/organizations/${org.id}/purchases/items?${params()}`);
      if (my !== token) return;
      data = result;
    } catch (err) {
      summary.textContent = err.message;
      return;
    }
    const items = new Set(data.rows.filter((r) => r.nomenclature_id).map((r) => r.nomenclature_id)).size;
    summary.textContent = `Товаров: ${items}, строк накладных: ${data.lines}, на сумму ${money(data.amount)} ₽`;
    draw();
  }
  for (const input of [fromInput, toInput]) input.addEventListener("change", load);
  let timer;
  search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(load, 300); });
  group.addEventListener("change", () => { state.group = group.value; remember("purchases.items.group", state.group); load(); });
  metric.addEventListener("change", () => { state.metric = metric.value; remember("purchases.items.metric", state.metric); if (data) draw(); });
  xlsx.addEventListener("click", () => {
    const p = params();
    p.set("value", state.metric);
    api.download(`/api/organizations/${org.id}/purchases/items.xlsx?${p}`, "Закупки — товары.xlsx")
      .catch((err) => toast(err.message, "error"));
  });
  await load();
}

// --- Аномалии цен (docs/TZ.md, раздел 37, «Детали 29.3») ---

async function renderAnomalies(box, org) {
  const [from, to] = yearBounds();
  const fromInput = el("input", { type: "date", value: from });
  const toInput = el("input", { type: "date", value: to });
  const search = el("input", { type: "search", placeholder: "Товар или код" });
  const direction = el("select", { "aria-label": "Направление" },
    el("option", { value: "" }, "Рост и снижение"), el("option", { value: "up" }, "Только рост"),
    el("option", { value: "down" }, "Только снижение"));
  const threshold = thresholdInput(() => load());
  const summary = el("p", { class: "muted" });
  const tableBox = el("div");
  box.replaceChildren(
    instruction(
      "Строки накладных, где цена за единицу отличается от средней цены этого товара за три предыдущих месяца "
      + "(по всем поставщикам) не меньше порога. Красным — дороже, зелёным — дешевле. «Разница» — (цена − средняя) × "
      + "количество: сколько переплачено или сэкономлено по строке. Товар без закупок в трёх предыдущих месяцах "
      + "не сравнивается. Щелчок по строке — накладная."),
    el("div", { class: "filters" },
      el("label", {}, "с ", fromInput), el("label", {}, "по ", toInput), search, direction,
      el("label", {}, "Порог, % ", threshold)),
    summary, tableBox);
  let table = null;
  let all = [];
  let token = 0;

  function show() {
    const rows = all.filter((a) => !direction.value || (direction.value === "up") === (Number(a.dev) > 0));
    if (!table) {
      table = makeTable(tableBox, {
        data: rows, fitWindow: true, pagination: true, paginationSize: 100, placeholder: "Аномалий нет",
        rowFormatter: (row) => {
          const up = Number(row.getData().dev) > 0;
          row.getElement().classList.toggle("anomaly-up", up);
          row.getElement().classList.toggle("anomaly-down", !up);
        },
        columns: [
          { title: "Дата", field: "doc_date", formatter: (c) => ruDate(c.getValue()), width: 100 },
          { title: "№", field: "number", width: 90 },
          { title: "Поставщик", field: "counterparty_name", minWidth: 160 },
          { title: "Товар", field: "name", minWidth: 200 },
          { title: "Кол-во", field: "quantity", hozAlign: "right", width: 100,
            formatter: (c) => `${quantity(c.getValue())} ${c.getRow().getData().unit}` },
          { title: "Цена", field: "price", hozAlign: "right", width: 100, formatter: (c) => money(c.getValue()) },
          { title: "Средняя за 3 мес.", field: "base", hozAlign: "right", width: 130, formatter: (c) => money(c.getValue()) },
          { title: "Отклонение", field: "dev", hozAlign: "right", width: 110, sorter: "number",
            formatter: (c) => signed(c.getValue()) },
          { title: "Разница, ₽", field: "overpay", hozAlign: "right", width: 120, sorter: "number",
            formatter: (c) => money(c.getValue()) },
        ],
      });
      table.on("rowClick", (_e, row) => openReceipt(row.getData().receipt_id, false, () => {}));
    } else {
      table.replaceData(rows);
    }
    const up = rows.filter((a) => Number(a.dev) > 0).length;
    summary.textContent = `Строк: ${rows.length} (дороже — ${up}, дешевле — ${rows.length - up}). Переплата: ${money(all.overpay)} ₽, `
      + `экономия: ${money(String(all.savings).replace("-", ""))} ₽.`;
  }

  async function load() {
    const my = ++token;
    const params = new URLSearchParams(Object.entries({ date_from: fromInput.value, date_to: toInput.value,
      q: search.value.trim(), threshold: threshold.value }).filter(([, v]) => v));
    try {
      const r = await api.get(`/api/organizations/${org.id}/purchases/anomalies?${params}`);
      if (my !== token) return;
      all = Object.assign(r.anomalies, { overpay: r.overpay, savings: r.savings });
    } catch (err) {
      summary.textContent = err.message;
      return;
    }
    show();
  }
  for (const input of [fromInput, toInput]) input.addEventListener("change", load);
  direction.addEventListener("change", show);
  let timer;
  search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(load, 300); });
  await load();
}

const COLORS = ["#2a6fdb", "#d9822b", "#1f9d55", "#9b59b6", "#c0392b", "#16a085", "#7f8c8d"];

async function openItem(org, nomenclatureId, dateFrom, dateTo, threshold) {
  let d;
  try {
    d = await api.get(`/api/organizations/${org.id}/purchases/items/${nomenclatureId}?${new URLSearchParams({ date_from: dateFrom, date_to: dateTo, threshold })}`);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const t = d.total;
  const canvas = el("canvas", { "aria-label": "Цена по месяцам" });
  const close = el("button", { type: "button", class: "secondary" }, "Закрыть");
  const lines = d.lines.map((x) => el("tr", { class: "clickable", title: "Открыть накладную", onclick: () => openReceipt(x.receipt_id, false, () => {}) },
    el("td", {}, ruDate(x.doc_date)), el("td", {}, x.number), el("td", {}, x.counterparty_name), el("td", {}, x.warehouse_name),
    el("td", { class: "num" }, quantity(x.quantity)), el("td", { class: "num" }, x.price ? money(x.price) : "—"),
    el("td", { class: `num${x.anomaly ? (Number(x.dev) > 0 ? " price-up" : " price-down") : ""}`,
      title: x.base ? `Средняя за 3 предыдущих месяца ${money(x.base)}` : "" }, x.dev != null ? signed(x.dev) : ""),
    el("td", { class: "num" }, money(x.amount))));
  const dialog = el("dialog", { class: "dialog wide" },
    el("h2", {}, d.name, d.article ? ` (${d.article})` : ""),
    el("p", {}, `За период: ${quantity(t.quantity ?? 0)} ${d.unit} на ${money(t.amount)} ₽ · средняя цена ${t.avg_price ? money(t.avg_price) : "—"}`
      + ` · мин. ${t.min_price ? money(t.min_price) : "—"} · макс. ${t.max_price ? money(t.max_price) : "—"}`
      + ` · последняя ${t.last_price ? `${money(t.last_price)} (${ruDate(t.last_date)})` : "—"}`),
    el("div", { class: "item-chart" }, canvas),
    el("h3", {}, `Накладные (${d.lines.length})`),
    el("div", { class: "table-scroll item-lines" }, el("table", { class: "receipt-lines" },
      el("thead", {}, el("tr", {}, ...["Дата", "№", "Поставщик", "Склад", `Кол-во, ${d.unit}`, "Цена", "К 3 мес.", "Сумма"].map((x) => el("th", {}, x)))),
      el("tbody", {}, ...lines))),
    el("div", { class: "form-actions" }, close));
  document.body.append(dialog);
  let chart = null;
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => { chart?.destroy(); dialog.remove(); });
  dialog.showModal();
  if (window.Chart) {
    const series = (r) => d.months.map((m) => num(r.months[m]?.price));
    const datasets = [{ label: "Средняя", data: series(t), borderColor: "#333", backgroundColor: "#333", borderWidth: 3, spanGaps: true }];
    if (d.suppliers.length > 1) {
      d.suppliers.forEach((s, i) => datasets.push({ label: s.name, data: series(s), borderColor: COLORS[i % COLORS.length],
        backgroundColor: COLORS[i % COLORS.length], borderWidth: 1.5, borderDash: [4, 3], spanGaps: true }));
    }
    chart = new window.Chart(canvas, {
      type: "line",
      data: { labels: d.months.map(monthTitle), datasets },
      options: { maintainAspectRatio: false, plugins: { tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${money(c.parsed.y)}` } } },
        scales: { y: { ticks: { callback: (v) => Number(v).toLocaleString("ru-RU") } } }, animation: false,
        elements: { point: { radius: 4 } } },
    });
  }
}

// --- Сопоставление поставщиков (29.6): объединить / переименовать по заполненному файлу ---

const MATCH_ACTIONS = { merge: "объединить с", rename: "переименовать в", same: "без изменений", error: "ошибка" };

function pickMatchFile(org, onDone) {
  const input = el("input", { type: "file", accept: ".xlsx", hidden: true });
  input.addEventListener("change", () => { if (input.files[0]) openMatch(org, input.files[0], onDone); input.remove(); });
  document.body.append(input);
  input.click();
}

async function openMatch(org, file, onDone) {
  let plan;
  try {
    plan = await api.upload(`/api/organizations/${org.id}/supplier-match/preview`, file);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const boxes = new Map();
  const count = (a) => plan.rows.filter((r) => r.action === a).length;
  const rows = plan.rows.map((r) => {
    const box = el("input", { type: "checkbox", checked: ["merge", "rename"].includes(r.action),
      disabled: !["merge", "rename"].includes(r.action), "aria-label": `Выполнить для «${r.source_name}»` });
    boxes.set(r, box);
    return el("tr", { class: r.action === "error" ? "error" : "" }, el("td", {}, box), el("td", {}, r.source_name),
      el("td", { class: "num" }, r.amount != null ? money(r.amount) : ""), el("td", {}, MATCH_ACTIONS[r.action]),
      el("td", {}, r.target_name), el("td", { class: "muted" }, r.message));
  });
  const output = el("div");
  const apply = el("button", { type: "button" }, "Выполнить отмеченное");
  const close = el("button", { type: "button", class: "secondary" }, "Закрыть");
  const dialog = el("dialog", { class: "dialog wide" }, el("h2", {}, "Сопоставление поставщиков"),
    el("p", {}, `Объединить: ${count("merge")}, переименовать: ${count("rename")}, без изменений: ${count("same")}`
      + `${count("error") ? `, с ошибкой: ${count("error")}` : ""}.`),
    el("p", { class: "muted" }, "Объединение переносит на выбранного контрагента всё, что было у поставщика из накладных "
      + "(накладные, проводки, заявки, договоры, имущество), и удаляет лишнего. Старое название запоминается — "
      + "следующие загрузки найдут контрагента и по нему. Отменить объединение нельзя — перед этим сделайте бэкап."),
    el("table", { class: "plain list-import" },
      el("thead", {}, el("tr", {}, el("th", {}, ""), el("th", {}, "Поставщик из накладных"), el("th", {}, "Сумма накладных"),
        el("th", {}, "Действие"), el("th", {}, "Контрагент"), el("th", {}, ""))),
      el("tbody", {}, ...rows)),
    output, el("div", { class: "form-actions" }, close, apply));
  document.body.append(dialog);
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.remove());
  apply.addEventListener("click", async () => {
    const chosen = plan.rows.filter((r) => boxes.get(r).checked);
    if (!chosen.length) return;
    if (!window.confirm(`Выполнить ${chosen.length} объединений и переименований? Отменить будет нельзя.`)) return;
    apply.disabled = true;
    try {
      const r = await api.post(`/api/organizations/${org.id}/supplier-match/apply`, { rows: chosen });
      output.replaceChildren(
        el("p", {}, el("b", {}, `Объединено: ${r.merged}, переименовано: ${r.renamed}`), r.errors.length ? `, с ошибкой: ${r.errors.length}` : ""),
        r.errors.length ? el("ul", { class: "error" }, ...r.errors.map((e) => el("li", {}, e))) : "",
        el("details", {}, el("summary", {}, "Что сделано"), el("ul", {}, ...r.done.map((e) => el("li", {}, e)))));
      for (const row of chosen) boxes.get(row).disabled = true;
      toast(`Объединено: ${r.merged}, переименовано: ${r.renamed}`, r.errors.length ? "error" : "ok");
      await onDone();
    } catch (err) {
      output.replaceChildren(el("p", { class: "error" }, err.message));
      apply.disabled = false;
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

// Новые поставщики подсвечиваются (29.6): возможно, это уже заведённый контрагент под другим названием —
// «Это он» запоминает название за контрагентом, при следующей проверке файла он найдётся.
function newSuppliersBox(org, names, dryRun) {
  if (!names.length) return null;
  const listId = `cp-list-${org.id}`;
  const datalist = el("datalist", { id: listId });
  const byName = new Map();
  api.get(`/api/organizations/${org.id}/counterparties`).then((cps) => {
    for (const c of cps.filter((x) => x.is_active).sort((a, b) => a.name.localeCompare(b.name, "ru"))) {
      const label = c.inn ? `${c.name} (ИНН ${c.inn})` : c.name;
      byName.set(label, c.id);
      datalist.append(el("option", { value: label }));
    }
  }).catch(() => {});
  const rows = names.map((name) => {
    const input = el("input", { list: listId, placeholder: "существующий контрагент…", "aria-label": `Контрагент для «${name}»` });
    const status = el("span", { class: "muted" });
    const button = el("button", { type: "button", class: "secondary" }, "Это он");
    button.addEventListener("click", async () => {
      const id = byName.get(input.value);
      if (!id) { status.textContent = "выберите контрагента из списка"; return; }
      button.disabled = true;
      try {
        const r = await api.post(`/api/organizations/${org.id}/counterparty-aliases`, { name, counterparty_id: id });
        status.textContent = `запомнено → ${r.counterparty_name}`;
        input.disabled = true;
      } catch (err) {
        status.textContent = err.message;
        button.disabled = false;
      }
    });
    return el("tr", {}, el("td", {}, name), el("td", {}, input), el("td", {}, button, " ", status));
  });
  return el("div", { class: "new-suppliers" },
    el("p", {}, el("b", {}, `Нет в справочнике — ${dryRun ? "будут заведены" : "заведены"} новые поставщики: ${names.length}. `),
      dryRun ? "Если это уже известный контрагент под другим названием, выберите его и нажмите «Это он», "
        + "затем «Проверить файл» ещё раз." : "Если это известный контрагент — объедините через файл сопоставления."),
    datalist, el("table", { class: "plain list-import" }, el("tbody", {}, ...rows)));
}

function resultView(r, dryRun, scanErrors, org) {
  const errors = [...scanErrors, ...r.errors];
  const list = (title, items, limit = 30) => (items.length ? el("details", {}, el("summary", {}, `${title}: ${items.length}`),
    el("ul", {}, ...items.slice(0, limit).map((x) => el("li", {}, x)), items.length > limit ? el("li", { class: "muted" }, `… и ещё ${items.length - limit}`) : null)) : null);
  return el("div", {},
    el("p", {}, `${dryRun ? "Будет" : "Загружено"}: новых накладных ${r.created}, изменённых ${r.updated}, без изменений ${r.unchanged}; `
      + `строк ${r.lines} (с нулевой суммой ${r.zero_lines}) на ${money(r.amount.toFixed(2))} ₽.`),
    el("p", {}, `Операций журнала: ${r.operations}${dryRun ? "" : `, проведено ${r.posted}`}. `
      + `Накладных в календаре: новых ${r.invoices_created}, привязано к уже загруженным ${r.invoices_linked}.`),
    newSuppliersBox(org, r.new_counterparties, dryRun),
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
      output.replaceChildren(resultView(merged, dryRun, scan.errors, org));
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

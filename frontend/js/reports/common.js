// Общее для отчётов: панель фильтров и расшифровка цифры до проводок.
import { api } from "../api.js";
import { date, money, monthBounds, sumMoney, yearBounds } from "../format.js";
import { openOperation } from "../opform.js";
import { el, makeTable, toast } from "../ui.js";

const STATUS_TITLES = { draft: "Черновик", posted: "Проведена", cancelled: "Аннулирована" };

/** Деньги в ячейке отчёта: ноль — пусто; ячейка с суммой кликабельна (класс drill). */
export function moneyCell(cell) {
  const v = cell.getValue();
  if (v === null || v === undefined || Number(v) === 0) return "";
  return `<span class="drill">${money(v)}</span>`;
}

/**
 * Панель фильтров: юрлицо, период, ЦФО, ЦФУ (если есть), «с черновиками». onChange вызывается при изменении.
 * filters.params() — URLSearchParams для запросов отчёта; filters.describe() — для заголовка расшифровки.
 */
export function reportFilters({ ref, scope = null, onChange, onExcel }) {
  const [monthStart, monthEnd] = monthBounds();
  const dateFrom = el("input", { type: "date", "aria-label": "С даты", value: monthStart });
  const dateTo = el("input", { type: "date", "aria-label": "По дату", value: monthEnd });
  dateFrom.value = monthStart;
  dateTo.value = monthEnd;
  // быстрый выбор периода (27.7): год + «весь год / квартал / месяц»; ручные даты — «свой период»
  const MONTH_NAMES = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
    "Ноябрь", "Декабрь"];
  const thisYear = new Date().getFullYear();
  const yearSelect = el("select", { "aria-label": "Год отчёта" },
    ...[thisYear - 3, thisYear - 2, thisYear - 1, thisYear, thisYear + 1].map((y) => el("option", { value: y }, String(y))));
  const periodSelect = el("select", { "aria-label": "Период отчёта" },
    el("option", { value: "year" }, "Весь год"),
    ...[1, 2, 3, 4].map((q) => el("option", { value: `q${q}` }, `${q} квартал`)),
    ...MONTH_NAMES.map((m, i) => el("option", { value: `m${i + 1}` }, m)),
    el("option", { value: "custom" }, "Свой период"));
  const iso = (y, m, d) => `${y}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
  const lastDay = (y, m) => new Date(y, m, 0).getDate();
  function applyPeriod() {
    const y = Number(yearSelect.value);
    const v = periodSelect.value;
    let from;
    let to;
    if (v === "year") [from, to] = [[1], [12]];
    else if (v.startsWith("q")) {
      const q = Number(v.slice(1));
      [from, to] = [[q * 3 - 2], [q * 3]];
    } else if (v.startsWith("m")) [from, to] = [[Number(v.slice(1))], [Number(v.slice(1))]];
    else return false;
    dateFrom.value = iso(y, from[0], 1);
    dateTo.value = iso(y, to[0], lastDay(y, to[0]));
    return true;
  }
  // по датам — какой это период (год, квартал, месяц или свой)
  function syncPeriod() {
    const [fy, fm, fd] = dateFrom.value.split("-").map(Number);
    const [ty, tm, td] = dateTo.value.split("-").map(Number);
    let value = "custom";
    if (fy && fy === ty && fd === 1 && td === lastDay(ty, tm)) {
      if (fm === 1 && tm === 12) value = "year";
      else if (fm === tm) value = `m${fm}`;
      else if (tm - fm === 2 && fm % 3 === 1) value = `q${(fm + 2) / 3}`;
    }
    if (fy && [...yearSelect.options].some((o) => o.value === String(fy))) yearSelect.value = String(fy);
    periodSelect.value = value;
  }
  syncPeriod();
  let touched = false;  // период выбирал пользователь — «Управленческий» его не меняет на год
  for (const node of [yearSelect, periodSelect, dateFrom, dateTo]) node.addEventListener("change", () => { touched = true; });
  for (const select of [yearSelect, periodSelect]) {
    select.addEventListener("change", () => {
      if (applyPeriod()) onChange();
    });
  }
  for (const input of [dateFrom, dateTo]) input.addEventListener("change", syncPeriod);
  const entity = el("select", { "aria-label": "Юрлицо" });
  const cfo = el("select", { "aria-label": "ЦФО" });
  const executor = el("select", { "aria-label": "ЦФУ" });
  const drafts = el("input", { type: "checkbox", "aria-label": "С черновиками" });
  // бюджет ЦФО — с внутренними оборотами направлений, бюджет CEO — без них (docs/TZ.md, раздел 29)
  const VIEW_KEY = "reports.view";
  const view = el("select", { "aria-label": "Бюджет ЦФО / CEO",
    title: "ЦФО — с внутренней выручкой и закупками направлений; CEO — только продажи клиентам" },
  el("option", { value: "cfo" }, "Бюджет ЦФО"), el("option", { value: "ceo" }, "Бюджет CEO"));
  try {
    if (localStorage.getItem(VIEW_KEY) === "ceo") view.value = "ceo";
  } catch { /* без памяти браузера */ }
  view.addEventListener("change", () => {
    try {
      localStorage.setItem(VIEW_KEY, view.value);
    } catch { /* без памяти браузера */ }
  });

  function fillLists(r, branchRoot = scope) {
    scope = branchRoot;
    entity.replaceChildren(el("option", { value: "" }, "Все юрлица"),
      ...r.entities.map((e) => el("option", { value: e.id }, e.short_name)));
    // руководителю ЦФО — только его ветка (сервер всё равно ограничит отчёт веткой)
    const inBranch = (c) => !scope || c.path.split(".").includes(String(scope));
    const cfos = r.cfos.filter(inBranch).sort((a, b) => r.cfoLabel.get(a.id).localeCompare(r.cfoLabel.get(b.id)));
    cfo.replaceChildren(el("option", { value: "" }, scope ? "Вся моя ветка" : "Все ЦФО"),
      ...cfos.map((c) => el("option", { value: c.id }, r.cfoLabel.get(c.id))));
    const executors = [...(r.executors ?? [])].sort((a, b) => r.executorLabel.get(a.id).localeCompare(r.executorLabel.get(b.id)));
    executor.replaceChildren(el("option", { value: "" }, "Все ЦФУ"),
      ...executors.map((e) => el("option", { value: e.id }, r.executorLabel.get(e.id))));
    executor.hidden = !executors.length;
  }
  fillLists(ref);
  for (const input of [dateFrom, dateTo, entity, cfo, executor, drafts, view]) input.addEventListener("change", () => onChange());

  const box = el("div", { class: "filters" },
    yearSelect, periodSelect, dateFrom, dateTo, entity, cfo, executor, view,
    el("label", { class: "inline check-inline" }, drafts, "с черновиками"),
    onExcel ? el("button", { type: "button", class: "secondary push-right", onclick: () => onExcel() }, "Скачать в Excel") : null,
  );

  return {
    box,
    setRef(r, branchRoot = null) { fillLists(r, branchRoot); },
    // поставить фильтры (переход к примечанию): период, юрлицо, ЦФО, ЦФУ; корень ветки руководителя — «вся ветка»
    // «Управленческий» открывается за весь текущий год, если период ещё не выбирали
    defaultYear() {
      if (touched) return;
      [dateFrom.value, dateTo.value] = yearBounds();
      syncPeriod();
    },
    set({ date_from: from, date_to: to, legal_entity_id: le, cfo_id: c, executor_id: ex }) {
      touched = true;
      if (from) dateFrom.value = from;
      if (to) dateTo.value = to;
      syncPeriod();
      const pick = (select, value) => {
        select.value = value && [...select.options].some((o) => o.value === String(value)) ? String(value) : "";
      };
      pick(entity, le);
      pick(cfo, c && String(c) !== String(scope) ? c : null);
      pick(executor, ex);
    },
    valid() {
      if (!dateFrom.value || !dateTo.value) return false;
      if (dateFrom.value > dateTo.value) { toast("Начало периода позже его конца", "error"); return false; }
      return true;
    },
    params(extra = {}) {
      const p = new URLSearchParams({ date_from: dateFrom.value, date_to: dateTo.value });
      if (entity.value) p.set("legal_entity_id", entity.value);
      if (cfo.value) p.set("cfo_id", cfo.value);
      if (executor.value) p.set("executor_id", executor.value);
      if (drafts.checked) p.set("drafts", "true");
      if (view.value === "ceo") p.set("view", "ceo");
      for (const [k, v] of Object.entries(extra)) {
        if (Array.isArray(v)) v.forEach((x) => p.append(k, x));
        else if (v !== null && v !== undefined) p.set(k, v);
      }
      return p;
    },
    // юрлицо, ЦФО и ЦФУ отчёта — те же ограничения для окна плановых операций
    scope() {
      const result = {};
      if (entity.value) result.legal_entity_id = entity.value;
      if (cfo.value) result.cfo_id = cfo.value;
      if (executor.value) result.executor_id = executor.value;
      return result;
    },
    period() { return `${date(dateFrom.value)} — ${date(dateTo.value)}`; },
    dateFrom: () => dateFrom.value,
    dateTo: () => dateTo.value,
  };
}

/** Статья строки отчёта для окна плановых операций: из условий расшифровки (a или a_tree — «pl_item:12»). */
export function planArticle(drill) {
  const items = [].concat(drill?.a ?? [], drill?.a_tree ?? []);
  const item = items.find((x) => /^(pl_item|cash_flow_item):\d+$/.test(x));
  return item ? Number(item.split(":")[1]) : null;
}

/** Окно расшифровки: проводки, из которых сложилась цифра; итог равен цифре отчёта. */
// Окно расшифровки: прокрутка внутри таблицы, «Во весь экран», «Показать все», «В Excel» (docs/TZ.md, раздел 36, «Детали 28.9»)
const DRILL_MAX = 50000;
const DRILL_FULL_KEY = "reports.drill.full";

export async function openDrill({ org, ref, filters, extra, title, onChanged }) {
  const base = `/api/organizations/${org.id}/reports/lines`;
  const load = (limit) => api.get(`${base}?${filters.params({ ...extra, ...(limit ? { limit } : {}) })}`);
  let data;
  try {
    data = await load();
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  let full = false;
  try { full = localStorage.getItem(DRILL_FULL_KEY) === "1"; } catch { /* без памяти браузера */ }
  const tableBox = el("div", { class: "drill-table" });
  const info = el("p", { class: "muted" });
  const allButton = el("button", { type: "button" });
  const fullButton = el("button", { type: "button" });
  const excelButton = el("button", { type: "button" }, "В Excel");
  const dialog = el("dialog", { class: "dialog wide drill-dialog" },
    el("div", { class: "drill-head" }, el("h2", {}, `Расшифровка: ${title}`),
      el("div", { class: "drill-tools" }, allButton, excelButton, fullButton)),
    info,
    tableBox,
    el("div", { class: "form-actions" }, el("button", { type: "button", onclick: () => dialog.close() }, "Закрыть")),
  );
  // высота таблицы — по окну: так работает прокрутка и подгрузка строк (раньше таблица вылезала за окно без прокрутки)
  const tableHeight = () => Math.max(240, window.innerHeight - (full ? 190 : 300));
  const showInfo = () => {
    const net = sumMoney([data.debit, `-${data.credit}`]); // обе суммы неотрицательны
    info.textContent = `Проводок: ${data.count}. Дебет: ${money(data.debit)}, кредит: ${money(data.credit)}, разница: ${money(net)}.`
      + (data.count > data.rows.length ? ` Показаны первые ${data.rows.length}.` : "");
    allButton.hidden = data.count <= data.rows.length;
    allButton.textContent = data.count > DRILL_MAX ? `Показать ${DRILL_MAX}` : `Показать все (${data.count})`;
  };
  const setFull = (value) => {
    full = value;
    dialog.classList.toggle("full", full);
    fullButton.textContent = full ? "Обычный размер" : "Во весь экран";
    try { localStorage.setItem(DRILL_FULL_KEY, full ? "1" : "0"); } catch { /* без памяти браузера */ }
    table?.setHeight(tableHeight());
  };
  let table = null;
  setFull(full);
  showInfo();
  document.body.append(dialog);
  const onResize = () => table?.setHeight(tableHeight());
  window.addEventListener("resize", onResize);
  dialog.addEventListener("close", () => { window.removeEventListener("resize", onResize); dialog.remove(); });
  dialog.showModal();
  table = makeTable(tableBox, {
    height: tableHeight(),
    columns: [
      { title: "Дата", field: "op_date", width: 100, formatter: (c) => date(c.getValue()) },
      { title: "№", field: "number", width: 65 },
      { title: "Статус", field: "status", width: 110, formatter: (c) => STATUS_TITLES[c.getValue()] },
      { title: "Счёт", field: "account", width: 75 },
      { title: "Корр.", field: "corr_account", width: 75 },
      { title: "Аналитика", field: "analytics", widthGrow: 2, tooltip: true },
      { title: "Описание", field: "description", widthGrow: 2, tooltip: true },
      { title: "Дебет", field: "debit", width: 120, hozAlign: "right", formatter: (c) => money(c.getValue()),
        sorter: (a, b) => Number(a ?? 0) - Number(b ?? 0) },
      { title: "Кредит", field: "credit", width: 120, hozAlign: "right", formatter: (c) => money(c.getValue()),
        sorter: (a, b) => Number(a ?? 0) - Number(b ?? 0) },
    ],
    data: data.rows,
  });
  table.on("rowClick", async (_e, row) => {
    const op = await api.get(`/api/operations/${row.getData().operation_id}`);
    openOperation({ ref, org, op, perms: org.permissions, onChanged });
  });
  fullButton.addEventListener("click", () => setFull(!full));
  allButton.addEventListener("click", async () => {
    allButton.disabled = true;
    try {
      data = await load(Math.min(data.count, DRILL_MAX));
      await table.replaceData(data.rows);
      showInfo();
    } catch (err) {
      toast(err.message, "error");
    } finally {
      allButton.disabled = false;
    }
  });
  excelButton.addEventListener("click", async () => {
    excelButton.disabled = true;
    try {
      await api.download(`${base}.xlsx?${filters.params({ ...extra, limit: Math.min(Math.max(data.count, 1), DRILL_MAX) })}`,
        "rasshifrovka.xlsx");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      excelButton.disabled = false;
    }
  });
}

/** Строки отчёта деревом статей (docs/TZ.md, раздел 19): строка с parent — внутри строки-группы статей.
 *  Возвращает строки верхнего уровня; _indent — отступ строки, не считая отступа дерева. */
export function nestRows(rows) {
  const byKey = new Map(rows.map((r) => [r.key, r]));
  const roots = [];
  for (const r of rows) {
    const parent = r.parent ? byKey.get(r.parent) : null;  // группа всегда идёт раньше своих подстатей
    r._depth = parent ? parent._depth + 1 : 0;
    r._indent = (r.level - r._depth) * 18;
    if (parent) (parent._children ??= []).push(r);
    else roots.push(r);
  }
  return roots;
}

export const TREE_OPTIONS = { dataTree: true, dataTreeStartExpanded: false, dataTreeChildIndent: 18,
  dataTreeElementColumn: "title" };

// --- Сравнение с другим периодом и «косты» (docs/TZ.md, раздел 27, «Детали 17.1») ---
const COMPARE_MODES = [["", "Без сравнения"], ["year", "С прошлым годом"], ["month", "С прошлым месяцем"],
  ["avg6", "Со средним за 6 мес."]];
const COMPARE_KEY = "reports.compare";

function loadCompare() {
  try {
    return { compare: "", costs: false, ...JSON.parse(localStorage.getItem(COMPARE_KEY) || "{}") };
  } catch {
    return { compare: "", costs: false };
  }
}

/** Переключатели «Сравнить» и «Косты»; состояние общее для отчётов и запоминается в браузере. */
export function compareBar(onChange, { highlight = false } = {}) {
  const state = loadCompare();
  // подсветка «к среднему» (27.6): только там, где её передали — в «Управленческом»
  const level = highlight ? el("input", { type: "checkbox", "aria-label": "Подсветка к среднему", checked: state.highlight !== false }) : null;
  const select = el("select", { "aria-label": "Сравнить" },
    ...COMPARE_MODES.map(([v, t]) => el("option", { value: v, selected: v === state.compare }, t)));
  const costs = el("input", { type: "checkbox", "aria-label": "Косты", checked: state.costs });
  const save = () => {
    state.compare = select.value;
    state.costs = costs.checked;
    if (level) state.highlight = level.checked;
    try {
      localStorage.setItem(COMPARE_KEY, JSON.stringify(state));
    } catch { /* без памяти браузера — только на эту страницу */ }
    onChange();
  };
  select.addEventListener("change", save);
  costs.addEventListener("change", save);
  level?.addEventListener("change", save);
  const node = el("div", { class: "filters compare-bar" },
    el("label", {}, "Сравнить ", select),
    el("label", { class: "check", title: "Доля каждой цифры к выручке того же месяца" }, costs, " Косты (% к выручке)"),
    level ? el("label", { class: "check", title: "Месяц выше среднего за период — зелёный у доходов и красный у расходов, "
      + "около среднего (±5 %) — жёлтый; с «Костами» сравнивается доля в выручке" }, level, " Подсветка к среднему") : null);
  return {
    node,
    highlight: () => Boolean(level?.checked),
    params: () => ({ compare: select.value || null, costs: costs.checked ? "true" : null }),
  };
}

/** Отклонение в процентах — как в Excel: изменение суммы по модулю (для сумм одного знака). */
function changePct(value, base) {
  const v = Number(value || 0);
  const b = Number(base || 0);
  if (!b) return null;
  return (v >= 0) === (b > 0) ? (Math.abs(v) - Math.abs(b)) / Math.abs(b) * 100 : (v - b) / Math.abs(b) * 100;
}

const pctText = (x) => `${x > 0 ? "+" : x < 0 ? "−" : ""}${Math.abs(x).toLocaleString("ru-RU", { maximumFractionDigits: 1 })} %`;

/** Строки под суммой ячейки: сумма для сравнения и отклонение (зелёное — лучше, красное — хуже), % выручки. */
export function extraHtml(value, base, better, revenue) {
  let html = "";
  if (base !== undefined && base !== null) {
    const pct = changePct(value, base);
    const diff = Number(value || 0) - Number(base || 0);
    const tone = !better || !diff ? "" : diff * better > 0 ? " good" : " bad";
    html += `<div class="cmp">${Number(base) ? money(base) : "0"}${pct === null ? "" : ` · <span class="pct${tone}">${pctText(pct)}</span>`}</div>`;
  }
  if (revenue !== undefined && revenue !== null && Number(value || 0)) {
    const r = Number(revenue);
    html += `<div class="share">${r > 0 ? `${(Math.abs(Number(value)) / r * 100).toLocaleString("ru-RU", { maximumFractionDigits: 1 })} % выручки` : "нет выручки"}</div>`;
  }
  return html;
}

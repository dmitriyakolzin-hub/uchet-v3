// Сценарии поверх формы «Управленческий». Деньги и формулы рассчитывает сервер.
import { api } from "../api.js";
import { isoDate, money, parseNumber } from "../format.js";
import { nestRows, reportFilters, TREE_OPTIONS } from "../reports/common.js";
import { el, instruction, makeTable, openForm, toast } from "../ui.js";
import { loadReferences } from "./journal.js";

const MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
const PARTS = [["scenario", "Сценарий"], ["base", "База"], ["dev", "Изменение к базе"]];
const read = (key, fallback) => { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } };
const label = (row) => `${row.code ?? ""} ${row.title}`.trim();
const formatted = (row, value) => row.value_format === "percent"
  ? `${(Number(value) * 100).toLocaleString("ru-RU", { maximumFractionDigits: 2 })} %` : money(value);
const costPercent = (value) => value === null ? "не определена" : `${(Number(value) * 100).toLocaleString("ru-RU", {maximumFractionDigits: 2})} %`;

export async function renderFinancialModel(view, { me }) {
  const orgs = await api.get("/api/organizations");
  if (!orgs.length) {
    view.replaceChildren(el("h1", {}, "Финансовая модель"), el("p", {}, "Нет доступных организаций."));
    return;
  }
  let remembered;
  try { remembered = localStorage.getItem("uchet3_org"); } catch { /* без памяти браузера */ }
  let org = orgs.find((o) => String(o.id) === remembered) ?? orgs[0];
  let ref = await loadReferences(org.id);
  let data = null;
  let part = "scenario";
  let adjustments = [];
  let overrides = [];
  let costLinks = null;
  let serial = 0;
  let table = null;
  let timer;
  let busy = false;
  const storageKey = () => `financialmodel:${me.id}:${org.id}`;
  const recipes = () => { const value = read(storageKey(), []); return Array.isArray(value) ? value : []; };
  const orgSelect = el("select", { class: "inline-select", "aria-label": "Организация" },
    ...orgs.map((o) => el("option", { value: o.id, selected: o.id === org.id }, o.name)));
  const year = el("input", { type: "number", min: 2000, max: 2100, value: 2027, "aria-label": "Год модели" });
  const name = el("input", { value: "Базовый сценарий", maxlength: 100, "aria-label": "Название сценария" });
  const method = el("select", { "aria-label": "Способ построения базы" },
    el("option", { value: "average" }, "Средний месяц базы"),
    el("option", { value: "same_month" }, "Одноимённые месяцы базы"));
  const saved = el("select", { "aria-label": "Сохранённые сценарии" });
  const status = el("p", { class: "muted", role: "status", "aria-live": "polite" });
  const warnings = el("div", { class: "fm-warnings", role: "status" });
  const cards = el("div", { class: "fm-cards" });
  const tableBox = el("div", { class: "fm-table" });
  const rules = el("div", { class: "fm-rules" });
  const costRules = el("div", { class: "fm-rules" });
  const costHint = el("p", { class: "muted" });
  const costArticle = el("select", { "aria-label": "Зависимый расход" });
  const linkCost = el("button", { type: "button", onclick: () => {
    const id = Number(costArticle.value);
    if (!busy && id && !(costLinks ?? []).includes(id)) { costLinks = [...(costLinks ?? []), id]; schedule(); }
  } }, "Связать с выручкой");
  const article = el("select", { "aria-label": "Статья для изменения" });
  const percent = el("input", { type: "text", inputmode: "decimal", value: "10", "aria-label": "Изменение, %" });
  const month = el("select", { "aria-label": "Месяц изменения" }, el("option", { value: "" }, "Весь год"),
    ...MONTHS.map((m, i) => el("option", { value: i + 1 }, m)));
  const add = el("button", { type: "button", onclick: addRule }, "Применить %");
  const recalc = el("button", { type: "button", class: "secondary", onclick: () => reload() }, "Пересчитать");
  const save = el("button", { type: "button", onclick: () => saveRecipe() }, "Сохранить сценарий");
  const filters = reportFilters({ ref, scope: org.cfo_scope, onChange: () => schedule() });
  const today = new Date();
  // По умолчанию — завершённые месяцы 2026 года; пользователь может выбрать любую базу.
  const baseEnd = today.getFullYear() === 2026 && today.getMonth() > 0
    ? isoDate(new Date(2026, today.getMonth(), 0)) : "2026-12-31";
  filters.set({ date_from: "2026-01-01", date_to: baseEnd });
  const modeTabs = el("div", { class: "tabs" });
  const detail = instruction(
    el("p", {}, "Модель повторяет строки, знаки, формулы, проценты и накопительные показатели формы «Управленческий». База — проекция выбранного факта на год модели."),
    el("p", {}, "Меняйте статьи на процент или нажмите сумму конечной статьи в месяце, чтобы задать её вручную. Процент группы распространяется на все её подстатьи. Изменения группы и подстатьи перемножаются; ручная сумма применяется последней."),
    el("p", {}, "Фудкост 2.1 связан с выручкой по умолчанию: каждый месяц сохраняется доля расхода из базы. Можно связать и другие расходы. Отдельный процент изменения расхода применяется дополнительно — например, −5 % снижает его долю на 5 %, а не на 5 процентных пунктов. Ручная месячная сумма имеет приоритет над связью."),
    el("p", {}, "Средний месяц делит сумму базы на все выбранные месяцы, включая нулевые. Для одноимённых месяцев при отсутствии месяца используется последний месяц с операциями — это отмечается в предупреждениях."),
    el("p", {}, "Накопительные показатели используют начальный остаток и предыдущие фактические обороты по правилам управленческой формы. Изменение — разница сценария и базы, а не оценка выгодности."),
    el("p", {}, "Сценарии сохраняются только в этом браузере для текущего пользователя и организации. Сохраняются параметры: при открытии база заново рассчитывается по текущему факту. Журнал и утверждённые бюджеты не изменяются."));
  view.replaceChildren(
    el("div", { class: "page-head" }, el("h1", {}, "Финансовая модель"), orgSelect),
    el("p", { class: "muted" }, "Меняйте предположения и сразу смотрите результат в структуре управленческого отчёта."),
    el("div", { class: "fm-scenario" },
      el("label", {}, "Год модели", year), el("label", {}, "Сценарий", name),
      el("label", {}, "Проекция факта", method), save,
      el("button", { type: "button", class: "secondary", onclick: () => saveRecipe(true) }, "Сохранить копию"),
      el("button", { type: "button", class: "secondary", onclick: reset }, "Сбросить изменения")),
    el("div", { class: "fm-saved" }, saved,
      el("button", { type: "button", class: "secondary", onclick: loadRecipe }, "Открыть"),
      el("button", { type: "button", class: "secondary", onclick: deleteRecipe }, "Удалить"),
      el("small", { class: "muted" }, "Сценарии сохранены в этом браузере")),
    el("details", { class: "instruction" }, el("summary", {}, "Фактическая база и разрезы"), filters.box),
    detail, status, warnings, cards,
    el("section", { class: "fm-assumptions", "aria-label": "Связь расходов с выручкой" },
      el("h2", {}, "Связь расходов с выручкой"), costHint,
      el("div", { class: "fm-rule-form" }, costArticle, linkCost), costRules),
    el("section", { class: "fm-assumptions", "aria-label": "Предположения сценария" },
      el("h2", {}, "Предположения"),
      el("div", { class: "fm-rule-form" }, article, percent, el("span", {}, "%"), month, add, recalc), rules),
    el("div", { class: "fm-report-head" }, el("h2", {}, "Управленческий · модель"), modeTabs),
    el("p", { class: "muted" }, "В режиме «Сценарий» нажмите сумму статьи в месяце для ручного ввода. Жёлтым отмечены ручные суммы."), tableBox);

  function fillSaved(selected = "") {
    saved.replaceChildren(el("option", { value: "" }, "Выберите сохранённый сценарий"),
      ...recipes().map((r) => el("option", { value: r.id, selected: r.id === selected }, `${r.name} · ${r.year}`)));
  }
  function renderModes() {
    modeTabs.replaceChildren(...PARTS.map(([key, title]) => el("button", {
      type: "button", class: `tab${key === part ? " active" : ""}`,
      onclick: () => { part = key; renderModes(); if (data) renderTable(); },
    }, title)));
  }
  function setBusy(value) {
    busy = value;
    tableBox.classList.toggle("fm-pending", value);
    tableBox.setAttribute("aria-busy", String(value));
    add.disabled = value || !data?.rows.length;
    save.disabled = value || !data;
    linkCost.disabled = value || !data?.rows.some((r) => r.cost_linkable);
  }
  function schedule() {
    serial++; // Любое изменение делает уже отправленный ответ устаревшим.
    clearTimeout(timer);
    setBusy(true);
    cards.replaceChildren();
    status.textContent = "Параметры изменены, пересчитываем…";
    timer = setTimeout(() => reload(), 300);
  }
  async function reload() {
    clearTimeout(timer);
    const requestId = ++serial;
    setBusy(true);
    cards.replaceChildren();
    warnings.replaceChildren();
    if (!filters.valid() || !year.checkValidity()) {
      data = null;
      table?.destroy(); table = null;
      tableBox.replaceChildren();
      status.textContent = "Проверьте даты базы и год модели (2000–2100).";
      setBusy(false);
      return;
    }
    status.textContent = "Рассчитываем модель…";
    try {
      const result = await api.post(`/api/organizations/${org.id}/reports/financial-model?${filters.params()}`, {
        year: Number(year.value), method: method.value, adjustments, overrides, cost_links: costLinks,
      });
      if (requestId !== serial || !view.isConnected) return;
      data = result;
      costLinks = [...data.cost_links];
      const errors = data.rows.filter((r) => r.error);
      const notes = [...data.warnings, ...errors.map((r) => `${label(r)}: ${r.error}`)];
      if (!data.rows.length) notes.push("В организации не загружена форма управленческого отчёта. Сначала настройте её в разделе «Отчёты». ");
      warnings.replaceChildren(...(notes.length ? [el("details", { open: true },
        el("summary", {}, `Проверьте базу и формулы (${notes.length})`), el("ul", {}, ...notes.map((n) => el("li", {}, n))))] : []));
      status.textContent = `${data.year} · база: ${data.source_title} · ${data.source_months.length} мес. · изменения: ${adjustments.length}, ручные суммы: ${overrides.length}, связи расходов: ${costLinks.length}.`;
      const current = article.value;
      const unique = new Map(data.rows.filter((r) => r.kind === "article" && r.article_id).map((r) => [r.article_id, r]));
      article.replaceChildren(...[...unique.values()].map((r) => el("option", { value: r.article_id }, label(r))));
      if ([...article.options].some((o) => o.value === current)) article.value = current;
      renderCostLinks();
      renderRules();
      renderCards(errors.length > 0);
      renderTable();
    } catch (err) {
      if (requestId !== serial || !view.isConnected) return;
      data = null;
      table?.destroy(); table = null;
      tableBox.replaceChildren();
      status.textContent = `Не удалось рассчитать: ${err.message}`;
    } finally {
      if (requestId === serial) setBusy(false);
    }
  }
  function renderCards(hasErrors) {
    const desired = ["1.0", "3.2", "3.4"];
    cards.replaceChildren(...desired.map((code) => data.rows.find((r) => r.code?.replace(/\.$/, "") === code)).filter(Boolean).map((row) =>
      el("article", { class: "fm-card" }, el("span", { class: "muted" }, row.title),
        el("strong", {}, hasErrors ? "Проверьте формулы" : formatted(row, row.values.total.scenario)),
        el("small", {}, hasErrors ? "В форме есть ошибки расчёта" : `База: ${formatted(row, row.values.total.base)}`),
        el("small", {}, hasErrors ? "" : `Изменение: ${formatted(row, row.values.total.dev)}`))));
  }
  function renderRules() {
    const title = (id) => label(data.rows.find((r) => r.article_id === id) ?? { title: `Статья ${id}` });
    rules.replaceChildren(...adjustments.map((r, i) => el("div", { class: "fm-rule" },
      el("span", {}, `${title(r.article_id)} · ${r.percent.replace(".", ",")} % · ${r.month ? MONTHS[r.month - 1] : "весь год"}`),
      el("button", { type: "button", class: "secondary", onclick: () => { adjustments.splice(i, 1); schedule(); } }, "Убрать"))),
    ...overrides.map((r, i) => el("div", { class: "fm-rule" },
      el("span", {}, `${label(data.rows.find((row) => row.id === r.row_id) ?? { title: `Строка ${r.row_id}` })} · ${MONTHS[r.month - 1]} · ${money(r.amount)} ₽ вручную`),
      el("button", { type: "button", class: "secondary", onclick: () => { overrides.splice(i, 1); schedule(); } }, "Убрать"))));
    if (!adjustments.length && !overrides.length) rules.append(el("p", { class: "muted" }, "Пока без изменений: сценарий равен базе. Например, увеличьте выручку на 10 % или ФОТ на 5 %."));
  }
  function renderCostLinks() {
    costHint.textContent = `База связи: ${data.revenue_title || "выручка не найдена"}. Фудкост 2.1 включён по умолчанию. Выбранные расходы меняются пропорционально выручке каждого месяца; ручная сумма заменяет этот расчёт.`;
    const current = costArticle.value;
    const options = new Map(data.rows.filter((r) => r.cost_linkable).map((r) => [r.article_id, r]));
    costArticle.replaceChildren(...[...options.values()].map((r) => el("option", { value: r.article_id }, label(r))));
    if ([...costArticle.options].some((o) => o.value === current)) costArticle.value = current;
    costRules.replaceChildren(...data.cost_summary.map((r) => el("div", { class: "fm-rule" },
      el("span", {}, `${r.title} · доля за год: база ${costPercent(r.base_share)} → сценарий ${costPercent(r.scenario_share)}`),
      el("button", { type: "button", class: "secondary", onclick: () => {
        costLinks = (costLinks ?? []).filter((id) => id !== r.article_id); schedule();
      } }, "Отключить связь"))));
    if (!costLinks.length) costRules.append(el("p", {class: "muted"}, "Связей нет. Расходы рассчитываются независимо от выручки; выберите статью для связи."));
  }
  function addRule() {
    const value = parseNumber(percent.value);
    if (!value || !/^-?\d+(\.\d{1,4})?$/.test(value) || Number(value) < -100 || Number(value) > 10000) {
      toast("Введите процент от −100 до 10 000 (до четырёх знаков после запятой).", "error"); return;
    }
    const rule = { article_id: Number(article.value), percent: value, month: month.value ? Number(month.value) : null };
    const index = adjustments.findIndex((r) => r.article_id === rule.article_id && r.month === rule.month);
    if (index >= 0) adjustments[index] = rule;
    else adjustments.push(rule);
    schedule();
  }
  function renderTable() {
    table?.destroy(); table = null;
    tableBox.replaceChildren();
    if (!data.rows.length) return;
    const columns = [
      { title: "Статья / показатель", field: "title", frozen: true, width: 340, formatter: (cell) => {
        const row = cell.getRow().getData();
        return el("span", { title: row.error || row.formula || row.title, class: row.error ? "error" : "" }, `${row.error ? "⚠ " : ""}${label(row)}`);
      } },
      ...[data.columns.find((c) => c.key === "total"), ...data.columns.filter((c) => c.key !== "total")].filter(Boolean).map((c) => ({
        title: c.key === "total" ? "Итого за год" : c.title, field: c.key, width: 150, hozAlign: "right", headerSort: false,
        formatter: (cell) => {
          const row = cell.getRow().getData();
          if (row.kind === "header") return "";
          const manual = overrides.some((r) => r.row_id === row.id && `${data.year}-${String(r.month).padStart(2, "0")}` === c.key);
          return el("span", { class: `${row.editable && part === "scenario" && c.key !== "total" ? "fm-editable " : ""}${manual && part === "scenario" ? "fm-manual" : ""}` }, formatted(row, cell.getValue()));
        },
      })),
    ];
    const rows = data.rows.map((r) => ({ ...r, ...Object.fromEntries(data.columns.map((c) => [c.key, r.values[c.key]?.[part]])) }));
    table = makeTable(tableBox, { index: "key", ...TREE_OPTIONS, dataTreeStartExpanded: true, columns,
      layout: "fitData", height: 560, data: nestRows(rows),
      rowFormatter: (row) => {
        row.getElement().classList.toggle("row-total", row.getData().kind === "header");
        row.getElement().classList.toggle("row-key", row.getData().kind === "indicator");
      },
    });
    table.on("cellClick", (_event, cell) => {
      const row = cell.getRow().getData();
      const key = cell.getField();
      if (busy || part !== "scenario" || !row.editable || !/^\d{4}-\d{2}$/.test(key)) return;
      const monthNumber = Number(key.slice(-2));
      openForm({ title: `${label(row)} · ${MONTHS[monthNumber - 1]}`,
        fields: [{ name: "amount", label: "Сумма в отчёте, ₽", required: true, hint: "Знак — как в управленческом отчёте. Ручная сумма заменяет результат процентных изменений в этом месяце." }],
        values: { amount: row.values[key].scenario.replace(".", ",") }, submitText: "Задать сумму",
        onSubmit: async ({ amount }) => {
          const value = parseNumber(amount);
          if (!value || !/^-?\d+(\.\d{1,2})?$/.test(value)) throw new Error("Введите сумму, до двух знаков после запятой.");
          overrides = overrides.filter((r) => !(r.row_id === row.id && r.month === monthNumber));
          overrides.push({ row_id: row.id, month: monthNumber, amount: value });
          schedule();
        },
      });
    });
  }
  function reset() {
    adjustments = []; overrides = []; costLinks = null; name.value = "Базовый сценарий"; saved.value = ""; schedule();
  }
  function saveRecipe(asCopy = false) {
    if (busy || !data) return;
    if (!name.value.trim()) { toast("Укажите название сценария.", "error"); return; }
    const items = recipes();
    const id = (!asCopy && saved.value) || crypto.randomUUID();
    const recipe = { id, name: name.value.trim(), year: Number(year.value), method: method.value,
      filters: Object.fromEntries(filters.params()), adjustments, overrides, cost_links: costLinks };
    try {
      localStorage.setItem(storageKey(), JSON.stringify([...items.filter((r) => r.id !== id), recipe]));
      fillSaved(id); toast("Сценарий сохранён в этом браузере.");
    } catch { toast("Браузер не разрешил сохранить сценарий.", "error"); }
  }
  function loadRecipe() {
    const recipe = recipes().find((r) => r.id === saved.value);
    if (!recipe) { toast("Выберите сценарий.", "error"); return; }
    name.value = recipe.name; year.value = recipe.year; method.value = recipe.method;
    adjustments = structuredClone(recipe.adjustments ?? []); overrides = structuredClone(recipe.overrides ?? []);
    costLinks = structuredClone(recipe.cost_links ?? []);
    if (!Object.hasOwn(recipe, "cost_links")) toast("Старый сценарий открыт без связей расходов. При необходимости включите фудкост в разделе связей.");
    filters.set(recipe.filters ?? {});
    // Эти два параметра не входят в старый метод set() общих фильтров.
    filters.box.querySelector('[aria-label="С черновиками"]').checked = recipe.filters?.drafts === "true";
    filters.box.querySelector('[aria-label="Бюджет ЦФО / CEO"]').value = recipe.filters?.view === "ceo" ? "ceo" : "cfo";
    schedule();
  }
  function deleteRecipe() {
    if (!saved.value) return;
    try { localStorage.setItem(storageKey(), JSON.stringify(recipes().filter((r) => r.id !== saved.value))); fillSaved(); }
    catch { toast("Не удалось удалить сценарий.", "error"); }
  }
  orgSelect.addEventListener("change", async () => {
    clearTimeout(timer);
    serial++; setBusy(true); cards.replaceChildren(); table?.destroy(); table = null; tableBox.replaceChildren(); data = null;
    const next = orgs.find((o) => String(o.id) === orgSelect.value);
    try {
      const nextRef = await loadReferences(next.id);
      if (String(next.id) !== orgSelect.value || !view.isConnected) return;
      org = next; ref = nextRef; filters.setRef(ref, org.cfo_scope); adjustments = []; overrides = []; costLinks = null;
      name.value = "Базовый сценарий";
      try { localStorage.setItem("uchet3_org", org.id); } catch { /* без памяти браузера */ }
      fillSaved(); await reload();
    } catch (err) { orgSelect.value = org.id; status.textContent = err.message; setBusy(false); }
  });
  year.addEventListener("change", schedule);
  method.addEventListener("change", schedule);
  fillSaved(); renderModes(); await reload();
}

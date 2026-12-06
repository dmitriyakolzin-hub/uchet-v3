// Управленческий отчёт по форме организации: статьи и показатели в порядке загруженного справочника
// (docs/TZ.md, раздел 19, «Детали 9.4»); факт, план или план и факт по месяцам.
import { api } from "../api.js";
import { money, parseNumber } from "../format.js";
import { el, instruction, makeTable, openForm, toast } from "../ui.js";
import { tableNotes } from "../notes.js";
import { openPlanCells } from "../plancells.js";
import { methodPlan } from "./methodplan.js";
import { anomalyBar, anomalyList, findAnomalies, formatValue } from "./anomalies.js";
import { compareBar, extraHtml, nestRows, openDrill, planArticle, TREE_OPTIONS } from "./common.js";

const MODES = [["fact", "Факт"], ["plan", "План"], ["methods", "План по методам"], ["plan_fact", "План и факт"]];
const PARTS = { fact: [["fact", "Факт"]], plan: [["plan", "План"]], plan_fact: [["plan", "План"], ["fact", "Факт"], ["dev", "Откл."], ["pct", "%"]] };

// доля → «25,3 %» (27.1)
function percent(value) {
  return `${(Number(value) * 100).toLocaleString("ru-RU", { minimumFractionDigits: 1, maximumFractionDigits: 2 })} %`;
}

function escape(text) {
  return String(text).replace(/[&<>"]/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[ch]);
}

export function managementReport({ box, ctx }) {
  let mode = "fact";
  let data = null;
  const modeTabs = el("div", { class: "tabs" });
  // пояснение — в свёрнутой «Инструкции», предупреждения — отдельной строкой (шаг 24.1)
  const hintText = el("p");
  const hint = instruction(hintText);
  const warning = el("p", { class: "muted" });
  const tableBox = el("div");
  // «Сравнить» и «Косты» — у факта (шаг 17.1); выручка — строка «Выручка со скидками» формы
  const bar = compareBar(() => load(), { highlight: true });
  // аномалии от среднего (шаг 28.4) — у факта, когда в отчёте 3 месяца и больше
  const anomalies = anomalyBar(() => load());
  bar.node.append(anomalies.node);
  const anomalyBox = el("div", { class: "anomaly-box" });
  let found = new Map();
  // «План по методам» (шаг 23.2) — своя таблица на месяц
  const methodBox = el("div", { hidden: true });
  const methods = methodPlan({ box: methodBox, ctx });
  const addButton = el("button", { type: "button", class: "secondary", hidden: true, onclick: () => addRow(null) },
    "+ Свой показатель");
  const addArticleButton = el("button", { type: "button", class: "secondary", hidden: true, onclick: () => addArticleRow(null) },
    "+ Статья в отчёт");
  // разделы формы (заголовки: операционная, инвестиционная, финансовая деятельность, балансовые показатели)
  // сворачиваются; свёрнутое запоминается в браузере (32.1)
  const collapsedKey = () => `management.collapsed:${ctx.org().id}`;
  const loadCollapsed = () => {
    try { return new Set(JSON.parse(localStorage.getItem(collapsedKey()) ?? "[]")); } catch { return new Set(); }
  };
  let collapsed = new Set();
  const saveCollapsed = () => {
    try { localStorage.setItem(collapsedKey(), JSON.stringify([...collapsed])); } catch { /* без сохранения */ }
  };
  const sectionRows = () => table.getRows().filter((row) => row.getData().kind === "header" && row.getTreeChildren().length);
  const setSections = (open) => {
    for (const row of sectionRows()) (open ? row.treeExpand() : row.treeCollapse());
  };
  const sectionTools = el("div", { class: "section-tools", hidden: true },
    el("button", { type: "button", class: "secondary", onclick: () => setSections(false) }, "Свернуть разделы"),
    el("button", { type: "button", class: "secondary", onclick: () => setSections(true) }, "Развернуть разделы"));
  box.replaceChildren(modeTabs, hint, warning, el("div", { class: "report-tools" }, addButton, " ", addArticleButton),
    bar.node, sectionTools, tableBox, anomalyBox, methodBox);
  const params = () => ctx.filters.params({ mode, ...(mode === "fact" ? bar.params() : {}) });
  const canEdit = () => ctx.org().permissions.includes("edit_reference");

  const table = makeTable(tableBox, {
    index: "key",
    ...TREE_OPTIONS,
    dataTreeStartExpanded: (row) => !collapsed.has(row.getData().key),
    columns: [{ title: "Строка", field: "title" }],
    columnDefaults: { headerWordWrap: true, resizable: true },
    fitWindow: true,  // таблица до низа окна: шапка на месте, строки прокручиваются
    rowFormatter: (row) => {
      const r = row.getData();
      row.getElement().classList.toggle("row-total", r.kind === "header");
      row.getElement().classList.toggle("row-key", r.kind === "indicator");
    },
  });

  table.on("dataTreeRowCollapsed", (row) => { collapsed.add(row.getData().key); saveCollapsed(); });
  table.on("dataTreeRowExpanded", (row) => { collapsed.delete(row.getData().key); saveCollapsed(); });

  const PART_TITLES = { plan: "план", fact: "факт", dev: "откл.", pct: "% исполнения" };
  const notes = tableNotes(table, { report: "management", ctx, rowTitle: (r) => `${r.code ?? ""} ${r.title}`.trim(),
    columnTitle: (field) => {
      const [colKey, part] = field.split("|");
      const col = data?.columns.find((c) => c.key === colKey);
      return `${col?.key === "total" ? "Итого" : col?.title ?? colKey}, ${PART_TITLES[part] ?? part}`;
    } });

  function renderTabs() {
    modeTabs.replaceChildren(...MODES.map(([k, title]) => el("button", {
      type: "button", class: `tab${k === mode ? " active" : ""}`, onclick: () => { mode = k; renderTabs(); load(); },
    }, title)));
  }

  table.on("cellClick", (e, cell) => {
    const r = cell.getRow().getData();
    if (cell.getField() === "title") {
      // щелчок по разделу — свернуть или развернуть его
      if (r.kind === "header" && !e.target.closest(".tabulator-data-tree-control") && cell.getRow().getTreeChildren().length) {
        cell.getRow().treeToggle();
        return;
      }
      if (canEdit() && r.kind !== "header" && !e.target.closest(".tabulator-data-tree-control")) editRow(r);
      return;
    }
    const [colKey, part] = cell.getField().split("|");
    const col = data?.columns.find((c) => c.key === colKey);
    if (!col || !r.drill) return;
    if (part === "plan") {
      // плановые операции статьи: ОПиУ и ДДС — из своих версий по месяцам
      const articleId = planArticle(r.drill);
      const kind = r.drill.a_tree?.[0]?.startsWith("pl_item") ? "pl" : "cf";
      const byMonth = data.plan_versions?.[kind] ?? {};
      const monthCols = colKey === "total" ? data.columns.filter((c) => c.key !== "total") : [col];
      const versions = new Set(monthCols.map((c) => byMonth[c.key]).filter(Boolean));
      if (!articleId) return;
      if (versions.size !== 1) {
        toast(versions.size ? "Месяцы взяты из разных бюджетов — щёлкните по плану нужного месяца" : "Нет утверждённого плана на этот период");
        return;
      }
      openPlanCells({
        org: ctx.org(), ref: ctx.ref(), versionId: [...versions][0], kind, articleId, scope: ctx.filters.scope(),
        months: monthCols.filter((c) => byMonth[c.key]).map((c) => c.key),
        title: `${r.code ?? ""} ${r.title}`.trim(), onChanged: () => load(),
      });
      return;
    }
    if (part !== "fact" || !Number(cell.getValue() ?? 0)) return;
    openDrill({
      org: ctx.org(), ref: ctx.ref(), filters: ctx.filters, onChanged: () => ctx.reload(),
      title: `${r.code ?? ""} ${r.title}, ${col.title.toLowerCase()}`,
      extra: {
        period: r.drill.period, a_tree: r.drill.a_tree, opening: r.drill.opening,
        date_from: col.date_from, date_to: col.date_to,
        ...(r.drill.account_id ? { account_id: r.drill.account_id } : {}),
        ...(r.drill.exclude_corr_ids?.length ? { exclude_corr_account_id: r.drill.exclude_corr_ids } : {}),
      },
    });
  });

  // свой показатель и правка строки (27.1): формула с «×» и «÷», проценты, накопительный итог
  const FORMAT_OPTIONS = [["money", "Сумма"], ["percent", "Процент (формула даёт долю: 2.1 ÷ 1.0)"]];
  const FORMULA_HINT = "Коды строк формы, «+», «−», «×» (*), «÷» (/) и скобки. Деление на ноль даёт ноль. Пусто — строка не рассчитывается.";

  function indicatorFields(r) {
    return [
      { name: "formula", label: "Формула", placeholder: "например, 3.2 + 1.3 или 2.1 / 1.0", hint: FORMULA_HINT },
      { name: "value_format", label: "Показывать как", type: "select", options: FORMAT_OPTIONS },
      { name: "cumulative", label: "Накопительно (каждый месяц — сумма с начала накопления, как инвестиционный фонд)", type: "checkbox" },
      { name: "opening", label: "Начальное значение накопления, ₽", placeholder: "0" },
      { name: "opening_from", label: "Копить с месяца", type: "month",
        hint: "Пусто — с января года, с которого начинается отчёт. Начальное значение — на начало этого месяца." },
    ];
  }

  function indicatorBody(v) {
    return {
      formula: v.formula ?? "", invert: v.invert, value_format: v.value_format, cumulative: v.cumulative,
      opening: parseNumber(v.opening) ?? "0", opening_from: v.opening_from ? `${v.opening_from}-01` : null,
    };
  }

  function rowValues(r) {
    return { name: r.title, code: r.code ?? "", formula: r.formula, invert: r.invert, value_format: r.value_format,
      cumulative: r.cumulative, opening: Number(r.opening ?? 0) ? String(r.opening).replace(".", ",") : "",
      opening_from: r.opening_from ? r.opening_from.slice(0, 7) : "" };
  }

  function addRow(after) {
    const rows = data?.rows ?? [];
    openForm({
      title: "Свой показатель",
      fields: [
        { name: "name", label: "Название", required: true, placeholder: "например, Фудкост общий" },
        { name: "code", label: "Код", placeholder: "например, 7.1", hint: "Нужен, если на строку будут ссылаться другие формулы." },
        { name: "after_id", label: "Поставить после строки", type: "select",
          options: [["", "— в начало отчёта —"], ...rows.map((x) => [String(x.id), `${x.code ?? ""} ${x.title}`.trim()])] },
        ...indicatorFields({}),
        { name: "invert", label: "Обратный знак", type: "checkbox" },
      ],
      values: { after_id: after ? String(after.id) : "", value_format: "percent" },
      onSubmit: async (v) => {
        await api.post(`/api/organizations/${ctx.org().id}/report-form-rows`, {
          ...indicatorBody(v), name: v.name, code: v.code || null, after_id: v.after_id ? Number(v.after_id) : null,
        });
        toast("Показатель добавлен");
        await load();
      },
    });
  }

  // статья справочника строкой отчёта (27.2): например, новые подстатьи ФОТ, которых нет в загруженном файле
  async function addArticleRow(after) {
    const rows = data?.rows ?? [];
    const inForm = new Set(rows.filter((x) => x.kind === "article").map((x) => x.drill?.a_tree?.[0]?.split(":")[1]).filter(Boolean));
    const articles = await api.get(`/api/organizations/${ctx.org().id}/articles`);
    const options = articles.filter((a) => a.is_active !== false && !inForm.has(String(a.id)))
      .sort((a, b) => String(a.code ?? "").localeCompare(String(b.code ?? ""), "ru", { numeric: true }))
      .map((a) => [String(a.id), `${a.code ?? ""} ${a.name}`.trim()]);
    if (!options.length) {
      toast("Все статьи справочника уже есть в отчёте");
      return;
    }
    const parentRow = (a) => rows.filter((x) => x.kind === "article").find((x) => x.drill?.a_tree?.[0] === `pl_item:${a.parent_id}`
      || x.drill?.a_tree?.[0] === `cash_flow_item:${a.parent_id}`);
    openForm({
      title: "Статья в отчёт",
      fields: [
        { name: "article_id", label: "Статья", type: "select", required: true, options: [["", "— выберите —"], ...options] },
        { name: "after_id", label: "Поставить после строки", type: "select",
          hint: "Пусто — сразу после вышестоящей статьи (если она есть в отчёте), иначе в начало.",
          options: [["", "— после вышестоящей статьи —"], ...rows.map((x) => [String(x.id), `${x.code ?? ""} ${x.title}`.trim()])] },
      ],
      values: { after_id: after ? String(after.id) : "" },
      onSubmit: async (v) => {
        const article = articles.find((a) => String(a.id) === v.article_id);
        if (!article) throw new Error("Выберите статью");
        // после вышестоящей статьи и уже добавленных её подстатей с меньшим кодом
        let afterId = v.after_id ? Number(v.after_id) : null;
        if (!afterId) {
          const parent = parentRow(article);
          if (parent) {
            const idx = rows.indexOf(parent);
            let last = parent;
            for (const x of rows.slice(idx + 1)) {
              if (!(x.level > parent.level)) break;
              last = x;
            }
            afterId = last.id;
          }
        }
        await api.post(`/api/organizations/${ctx.org().id}/report-form-rows`, { article_id: article.id, after_id: afterId });
        toast("Статья добавлена в отчёт");
        await load();
      },
    });
  }

  // Перенос строки (28.5): место в отчёте и, у статьи, — в сумму какой статьи она входит (в справочнике статья
  // переносится туда же). Сохраняется при повторной загрузке справочника.
  function moveRow(r) {
    const rows = (data?.rows ?? []).filter((x) => x.id !== r.id);
    const label = (x) => `${x.code ?? ""} ${x.title}`.trim();
    const article = r.kind === "article";
    const byKey = new Map(rows.map((x) => [x.key, x]));
    const hasChildren = new Set(rows.map((x) => x.parent).filter(Boolean));
    const current = byKey.get(r.parent);
    const currentId = current ? String(current.id) : "";
    // в какую статью входит строка, если поставить её после row: после статьи-группы — в неё саму,
    // после подстатьи — в её группу, после показателя или заголовка — ни в какую
    const groupAfter = (row) => {
      if (!row || row.kind !== "article") return "";
      if (hasChildren.has(row.key)) return String(row.id);
      const parent = byKey.get(row.parent);
      return parent ? String(parent.id) : "";
    };
    const dialog = openForm({
      title: `Переместить: ${label(r)}`,
      fields: [
        { name: "after_id", label: "Поставить после строки", type: "select",
          options: [["", "— в начало отчёта —"], ...rows.map((x) => [String(x.id), label(x)])] },
        ...(article ? [
          { name: "into_id", label: "Входит в сумму статьи", type: "select",
            hint: "Подставляется по месту: после подстатьи — её статья. Статья переносится и в справочнике статей; "
              + "её суммы входят в выбранную статью и в формулы с ней.",
            options: [["", "— не входит (верхний уровень) —"],
              ...rows.filter((x) => x.kind === "article").map((x) => [String(x.id), label(x)])] },
        ] : []),
      ],
      values: { after_id: (() => { const i = data.rows.indexOf(r); return i > 0 ? String(data.rows[i - 1].id) : ""; })(),
        into_id: currentId },
      onSubmit: async (v) => {
        const body = { after_id: v.after_id ? Number(v.after_id) : null };
        if (article && (v.into_id ?? "") !== currentId) {
          Object.assign(body, { change_sum: true, into_id: v.into_id ? Number(v.into_id) : null });
        }
        await api.post(`/api/report-form-rows/${r.id}/move`, body);
        toast("Строка перемещена");
        await load();
      },
    });
    const after = dialog.querySelector("[name=after_id]");
    const into = dialog.querySelector("[name=into_id]");
    if (after && into) {
      after.addEventListener("change", () => { into.value = groupAfter(rows.find((x) => String(x.id) === after.value)); });
    }
  }

  function editRow(r) {
    const indicator = r.kind === "indicator";
    let dialog = null;
    const extra = el("div", { class: "form-actions" },
      el("button", { type: "button", class: "secondary", onclick: () => { dialog?.close(); addRow(r); } },
        "+ Свой показатель после этой строки"),
      el("button", { type: "button", class: "secondary", onclick: () => { dialog?.close(); moveRow(r); } }, "Переместить…"),
      ...(r.added ? [el("button", { type: "button", class: "danger", onclick: async () => {
        if (!window.confirm(r.kind === "article" ? `Убрать статью «${r.title}» из отчёта? Проводки не меняются.` : `Удалить показатель «${r.title}»?`)) return;
        await api.delete(`/api/report-form-rows/${r.id}`);
        dialog?.close();
        toast("Показатель удалён");
        await load();
      } }, r.kind === "article" ? "Убрать статью из отчёта" : "Удалить показатель")] : []));
    dialog = openForm({
      title: `${r.code ?? ""} ${r.title}`,
      fields: [
        ...(r.added && indicator ? [{ name: "name", label: "Название", required: true }, { name: "code", label: "Код" }] : []),
        ...(indicator ? indicatorFields(r) : []),
        { name: "invert", label: "Обратный знак (показывать сумму с противоположным знаком)", type: "checkbox" },
      ],
      values: rowValues(r),
      extra,
      onSubmit: async (v) => {
        const body = indicator ? indicatorBody(v) : { formula: "", invert: v.invert };
        if (r.added && indicator) Object.assign(body, { name: v.name, code: v.code || null });
        await api.put(`/api/report-form-rows/${r.id}`, body);
        toast("Сохранено");
        await load();
      },
    });
  }

  async function load() {
    const byMethods = mode === "methods";
    methodBox.hidden = !byMethods;
    hint.hidden = warning.hidden = tableBox.hidden = anomalyBox.hidden = byMethods;
    addButton.hidden = addArticleButton.hidden = true;
    if (byMethods) {
      bar.node.hidden = sectionTools.hidden = true;
      await methods.load();
      return;
    }
    bar.node.hidden = mode !== "fact";
    data = await api.get(`/api/organizations/${ctx.org().id}/reports/management?${params()}`);
    if (!data.form_loaded) {
      hint.hidden = true;
      warning.textContent = "Форма отчёта не загружена: загрузите справочник статей из Excel на странице «Статьи ДДС и ОПиУ» "
        + "(загрузка сохраняет и строки показателей).";
      sectionTools.hidden = true;
      await table.setData([]);
      return;
    }
    hint.hidden = false;
    addButton.hidden = addArticleButton.hidden = !canEdit();
    warning.textContent = "";
    hintText.textContent = "Строки — в порядке загруженного справочника. Статьи: ОПиУ — по начислению, статьи только ДДС — по деньгам; "
      + "доходы, расходы, поступления и выплаты — положительными числами. Показатели считаются по формулам"
      + (canEdit() ? " (щёлкните по названию строки, чтобы поправить формулу, знак, проценты или накопление; «+ Свой показатель» — "
        + "добавить строку, например фудкост = 2.1 ÷ 1.0 в процентах)" : "")
      + ". Разделы (операционная, инвестиционная, финансовая деятельность, балансовые показатели) сворачиваются щелчком "
      + "по названию раздела или кнопками «Свернуть разделы» / «Развернуть разделы»; свёрнутое запоминается"
      + ". Щёлкните по сумме факта статьи — откроются проводки, по плану (или «·») — плановые операции."
      + (data.compare ? ` Синим — сравнение ${data.compare_title}: зелёный процент — лучше, красный — хуже.` : "")
      + (mode === "plan_fact" ? " % — исполнение плана (факт ÷ план). Откл. и % зелёным — лучше плана (доход и прибыль выше, "
        + "расход ниже), красным — хуже." : "")
      + (data.revenue ? ` «Косты» — доля к строке «${data.revenue_title || "выручка не найдена в форме"}».` : "")
      + (mode === "fact" && bar.highlight() ? " Подсветка к среднему: месяц выше среднего за период — зелёный у доходов и прибыли, "
        + "красный у расходов; ниже — наоборот; около среднего (±5 %) — жёлтый. С «Костами» сравнивается доля в выручке." : "")
      + (mode === "fact" && anomalies.on() ? ` Аномалии (от 3 месяцев в отчёте): месяц отличается от среднего за месяц по строке `
        + `на ${anomalies.threshold()} % и больше — жирным, со значком ⚠ и пояснением при наведении; зелёным — если это лучше, `
        + "красным — если хуже; разница меньше 1 000 ₽ не считается. Список — под отчётом." : "");
    const parts = PARTS[mode];
    // подсветка к среднему (27.6): месяц сравнивается со средним строки за месяцы отчёта; с «Костами» — доля в выручке
    const monthKeys = data.columns.filter((c) => c.key !== "total").map((c) => c.key);
    const levelOn = mode === "fact" && bar.highlight() && monthKeys.length > 1;
    const LEVELS = ["lvl-good", "lvl-bad", "lvl-mid", "anomaly-good", "anomaly-bad", "anomaly-neutral"];
    const fmt = formatValue(percent);
    const monthCols = data.columns.filter((c) => c.key !== "total");
    found = mode === "fact" && anomalies.on() ? findAnomalies(data.rows, monthCols, anomalies.threshold(), fmt) : new Map();
    const levelOf = (r, key) => {
      if (!levelOn || key === "total" || r.kind === "header" || !r.better) return "";
      const value = (k) => {
        const v = Number(r.values?.[k]?.fact ?? 0);
        if (data.revenue && r.value_format !== "percent") {
          const rev = Number(data.revenue[k] ?? 0);
          return rev ? v / rev : null;
        }
        return v;
      };
      const values = monthKeys.map(value).filter((x) => x !== null);
      const x = value(key);
      if (values.length < 2 || x === null) return "";
      const avg = values.reduce((a, b) => a + b, 0) / values.length;
      if (!avg && !x) return "";
      const diff = avg ? (x - avg) / Math.abs(avg) : Math.sign(x);
      if (Math.abs(diff) <= 0.05) return "lvl-mid";
      return (diff > 0) === (r.better > 0) ? "lvl-good" : "lvl-bad";
    };
    // план и факт (28.8): отклонение и % исполнения — зелёные, если лучше плана (доход выше, расход ниже), красные — если хуже
    const planTone = (r, key) => {
      const dev = Number(r.values?.[key]?.dev ?? 0);
      if (r.kind === "header" || !r.better || !dev) return "";
      return (dev > 0) === (r.better > 0) ? "lvl-good" : "lvl-bad";
    };
    const cellText = (c) => {
      const v = c.getValue();
      const r = c.getRow().getData();
      const [colKey0, part0] = c.getField().split("|");
      if (part0 === "dev" || part0 === "pct") {
        c.getElement().classList.remove("lvl-good", "lvl-bad");
        const tone = planTone(r, colKey0);
        if (tone) c.getElement().classList.add(tone);
        if (part0 === "pct") return v === null || v === undefined ? "" : `${Number(v).toLocaleString("ru-RU", { minimumFractionDigits: 1, maximumFractionDigits: 1 })} %`;
      }
      if (c.getField().endsWith("|fact")) {
        const cls = levelOf(r, c.getField().split("|")[0]);
        c.getElement().classList.remove(...LEVELS);
        if (cls) c.getElement().classList.add(cls);
        const a = found.get(`${r.key}|${c.getField().split("|")[0]}`);
        if (a) {
          c.getElement().classList.add(`anomaly-${a.tone}`);
          c.getElement().title = `Аномалия: ${a.note}`;
        } else c.getElement().removeAttribute("title");
      }
      const text = v === null || v === undefined || Number(v) === 0 ? "" : r.value_format === "percent" ? percent(v) : money(v);
      if (r.drill && c.getField().endsWith("|plan") && planArticle(r.drill)) return `<span class="drill">${text || "·"}</span>`;
      const flag = text && found.has(`${r.key}|${c.getField().split("|")[0]}`) ? "⚠ " : "";
      const main = text && r.drill && c.getField().endsWith("|fact") ? `${flag}<span class="drill">${text}</span>` : flag + text;
      if (mode !== "fact" || r.kind === "header" || r.value_format === "percent") return main;
      const colKey = c.getField().split("|")[0];
      return main + extraHtml(v, r.compare?.[colKey], r.better, data.revenue?.[colKey]);
    };
    const sub = (c, part, title) => ({ title, field: `${c.key}|${part}`, hozAlign: "right", minWidth: found.size ? 125 : 105, headerSort: false,
      formatter: cellText, cssClass: part === "dev" || part === "pct" ? "dev-cell" : c.key === "total" ? "strong" : "",
      ...(part === "pct" ? { minWidth: 70 } : {}) });
    table.setColumns([
      { title: "Строка", field: "title", minWidth: 300, widthGrow: 3, headerSort: false, frozen: true,
        formatter: (c) => {
          const r = c.getRow().getData();
          const code = r.code ? `<span class="muted">${escape(r.code)}</span> ` : "";
          const error = r.error ? ` <span class="over-budget" title="${escape(r.error)}">⚠ ${escape(r.error)}</span>` : "";
          const formula = r.kind === "indicator" && r.formula ? ` <span class="muted small">= ${escape(r.formula)}</span>` : "";
          const marks = [r.value_format === "percent" ? "%" : "", r.cumulative ? "накопительно" : ""].filter(Boolean);
          const mark = marks.length ? ` <span class="muted small">(${marks.join(", ")})</span>` : "";
          return `<span style="padding-left:${r._indent}px">${code}${escape(r.title)}${mark}${formula}${error}</span>`;
        } },
      ...data.columns.map((c) => (parts.length === 1
        ? sub(c, parts[0][0], c.key === "total" ? "Итого" : c.title)
        : { title: c.key === "total" ? "Итого" : c.title, columns: parts.map(([part, title]) => sub(c, part, title)) })),
    ]);
    const rows = data.rows.map((r) => {
      const flat = { ...r, level: r.level };
      for (const [key, v] of Object.entries(r.values)) {
        for (const [part, x] of Object.entries(v)) flat[`${key}|${part}`] = x;
        const plan = Number(v.plan ?? 0);
        flat[`${key}|pct`] = mode === "plan_fact" && plan && r.kind !== "header" && r.value_format !== "percent"
          ? Math.round((Number(v.fact ?? 0) / plan) * 1000) / 10 : null;
      }
      return flat;
    });
    // строки после заголовка формы — внутри его раздела до следующего заголовка (32.1)
    let section = null;
    for (const r of rows) {
      if (r.kind === "header") { section = r; continue; }
      if (!section) continue;
      if (!r.parent) r.parent = section.key;
      r.level += 1;
    }
    collapsed = loadCollapsed();
    sectionTools.hidden = !rows.some((r) => r.kind === "header" && rows.some((x) => x.parent === r.key));
    await table.setData(nestRows(rows));
    await notes.refresh();
    anomalyBox.replaceChildren(mode === "fact" && anomalies.on() && monthCols.length >= 3
      ? anomalyList(found, fmt, (a) => notes.focus(a.row.key, `${a.month.key}|fact`)) : "");
  }

  return {
    ready: table.ready.then(renderTabs),
    load,
    reset: async () => {},
    notes,
    // переход к примечанию: колонка «…|plan» или «…|dev» — в режиме с планом
    setColumn: (field) => {
      const part = String(field).split("|")[1];
      mode = part === "fact" ? (mode === "plan" ? "plan_fact" : mode) : part === "plan" ? (mode === "fact" ? "plan_fact" : mode)
        : part === "dev" ? "plan_fact" : mode;
      renderTabs();
    },
    excel: () => (mode === "methods" ? methods.excel() : api.download(`/api/organizations/${ctx.org().id}/reports/management.xlsx?${params()}`,
      `management_${ctx.filters.dateFrom()}_${ctx.filters.dateTo()}.xlsx`)),
  };
}

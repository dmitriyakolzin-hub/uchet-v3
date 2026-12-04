// План/факт: ОПиУ или ДДС; по месяцам план, факт, отклонение; в итоге — % выполнения.
import { api } from "../api.js";
import { money } from "../format.js";
import { el, makeTable, toast } from "../ui.js";
import { tableNotes } from "../notes.js";
import { openPlanCells } from "../plancells.js";
import { nestRows, openDrill, planArticle, TREE_OPTIONS } from "./common.js";

const BOLD = new Set(["title", "section", "total"]);

function escape(text) {
  return String(text).replace(/[&<>"]/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[ch]);
}

export function planFactReport({ box, ctx }) {
  let kind = "pl";
  let versionId = "";
  let data = null;
  const kindTabs = el("div", { class: "tabs" });
  const versionSelect = el("select", { class: "inline-select wide-select", "aria-label": "План" });
  const hint = el("p", { class: "muted" });
  const tableBox = el("div");
  box.replaceChildren(
    kindTabs,
    el("div", { class: "filters" }, el("label", { class: "inline" }, "План: ", versionSelect)),
    hint, tableBox,
  );

  const table = makeTable(tableBox, {
    index: "key",
    ...TREE_OPTIONS,
    columns: [{ title: "Статья", field: "title" }],
    columnDefaults: { headerWordWrap: true },
    fitWindow: true,
    rowFormatter: (row) => {
      const r = row.getData();
      row.getElement().classList.toggle("row-total", BOLD.has(r.kind));
      row.getElement().classList.toggle("row-group", r.kind === "item_group");
      row.getElement().classList.toggle("row-key", r.kind === "total");
    },
  });

  const PARTS = { plan: "план", fact: "факт", dev: "откл.", pct: "%" };
  const notes = tableNotes(table, { report: "planfact", ctx, variant: () => kind, rowTitle: (r) => r.title,
    columnTitle: (field) => {
      const [colKey, part] = field.split("|");
      const col = data?.columns.find((c) => c.key === colKey);
      return `${col?.key === "total" ? "Итого" : col?.title ?? colKey}, ${PARTS[part] ?? part}`;
    } });

  function renderTabs() {
    kindTabs.replaceChildren(...[["pl", "ОПиУ"], ["cf", "ДДС"]].map(([k, title]) =>
      el("button", { type: "button", class: `tab${k === kind ? " active" : ""}`, onclick: () => { kind = k; renderTabs(); load(); } }, title)));
  }

  async function fillVersions() {
    const years = new Set();
    for (let y = Number(ctx.filters.dateFrom().slice(0, 4)); y <= Number(ctx.filters.dateTo().slice(0, 4)); y += 1) years.add(y);
    const budgets = (await Promise.all([...years].map((y) =>
      api.get(`/api/organizations/${ctx.org().id}/budgets?year=${y}`)))).flat();
    const STATUS = { draft: "черновик", approved: "утверждена", archived: "архив" };
    versionSelect.replaceChildren(
      el("option", { value: "" }, "Актуальный утверждённый бюджет (месяц → квартал → год)"),
      ...budgets.flatMap((b) => b.versions.map((v) =>
        el("option", { value: v.id, selected: String(v.id) === versionId }, `${b.title}: ${v.name} (${STATUS[v.status]})`))),
    );
    if (![...versionSelect.options].some((o) => o.value === versionId)) versionId = "";
  }

  const cellValue = (r, colKey, part) => r.values?.[colKey]?.[part];

  table.on("cellClick", (_e, cell) => {
    const [colKey, part] = cell.getField().split("|");
    const r = cell.getRow().getData();
    const col = data?.columns.find((c) => c.key === colKey);
    if (!col || !r.drill || !["plan", "fact"].includes(part)) return;
    if (part === "plan") {
      // план — окно плановых операций (просмотр, правка, добавление); у итога — если версия у всех месяцев одна
      const articleId = planArticle(r.drill);
      const monthCols = colKey === "total" ? data.columns.filter((c) => c.key !== "total") : [col];
      const versions = new Set(monthCols.map((c) => (versionId ? Number(versionId) : c.version_id)).filter(Boolean));
      if (!articleId) return;
      if (versions.size !== 1) {
        toast(versions.size ? "Месяцы взяты из разных бюджетов — щёлкните по плану нужного месяца" : "Нет плана на этот период");
        return;
      }
      openPlanCells({
        org: ctx.org(), ref: ctx.ref(), versionId: [...versions][0], kind, articleId, scope: ctx.filters.scope(),
        months: monthCols.filter((c) => versionId || c.version_id).map((c) => c.key),
        title: `${r.title}, ${col.key === "total" ? "весь период" : col.title.toLowerCase()}`, onChanged: () => load(),
      });
      return;
    }
    if (Number(cellValue(r, colKey, part) ?? 0) === 0) return;
    const m = data.money_account_ids;
    openDrill({
      org: ctx.org(), ref: ctx.ref(), filters: ctx.filters, onChanged: () => ctx.reload(),
      title: `${r.title}, ${col.title.toLowerCase()}, факт`,
      extra: {
        period: r.drill.period, a: r.drill.a, a_tree: r.drill.a_tree, opening: r.drill.opening,
        date_from: col.date_from, date_to: col.date_to,
        ...(m.length ? { account_id: m } : {}),
        ...(r.drill.exclude_corr ? { exclude_corr_account_id: m } : {}),
        ...(r.drill.exclude_corr_ids?.length ? { exclude_corr_account_id: r.drill.exclude_corr_ids } : {}),
        ...(r.drill.side ? { side: r.drill.side } : {}),
        ...(r.drill.intragroup ? { intragroup: "true" } : {}),
      },
    });
  });

  async function load() {
    const params = ctx.filters.params({ kind, ...(versionId ? { version_id: versionId } : {}) });
    data = await api.get(`/api/organizations/${ctx.org().id}/reports/plan-fact?${params}`);
    const noPlan = data.columns.filter((c) => c.key !== "total" && !c.version_id).map((c) => c.title.toLowerCase());
    hint.textContent = "План и факт считаются одинаково: факт — проведённые операции, план — плановые операции бюджета. "
      + "Отклонение = факт − план; расходы — со знаком минус. % — исполнение плана (факт ÷ план). Зелёным — лучше плана "
      + "(доход выше, расход ниже), красным — хуже. Щёлкните по сумме факта — откроются операции, "
      + "по плану (или «·») — плановые операции: их можно поправить и добавить."
      + (noPlan.length ? ` Нет утверждённого плана: ${noPlan.join(", ")}.` : "");
    const money0 = (c) => {
      const v = c.getValue();
      const r = c.getRow().getData();
      const [, part] = c.getField().split("|");
      const text = v === null || v === undefined || Number(v) === 0 ? "" : money(v);
      if (part === "dev" || part === "pct") {  // 28.8: отклонение > 0 — лучше плана (расходы здесь со знаком минус)
        const dev = Number(r[`${c.getField().split("|")[0]}|dev`] ?? 0);
        c.getElement().classList.remove("lvl-good", "lvl-bad");
        if (dev) c.getElement().classList.add(dev > 0 ? "lvl-good" : "lvl-bad");
        if (part === "pct") return v === null || v === undefined ? "" : `${Number(v).toLocaleString("ru-RU", { minimumFractionDigits: 1, maximumFractionDigits: 1 })} %`;
      }
      if (part === "plan" && r.drill && planArticle(r.drill)) return `<span class="drill">${text || "·"}</span>`;
      return text && r.drill && part === "fact" ? `<span class="drill">${text}</span>` : text;
    };
    const sub = (c, part, title) => ({
      title, field: `${c.key}|${part}`, hozAlign: "right", minWidth: 100, headerSort: false, formatter: money0,
      cssClass: part === "dev" || part === "pct" ? "dev-cell" : "",
    });
    table.setColumns([
      { title: "Статья", field: "title", minWidth: 240, widthGrow: 3, headerSort: false, frozen: true,
        formatter: (c) => {
          const r = c.getRow().getData();
          return `<span style="padding-left:${r._indent ?? r.level * 18}px">${escape(c.getValue())}</span>`;
        } },
      ...data.columns.map((c) => ({
        title: c.key === "total" ? "Итого" : c.title,
        columns: [sub(c, "plan", "План"), sub(c, "fact", "Факт"), sub(c, "dev", "Откл."),
          { ...sub(c, "pct", "%"), minWidth: 70 }],
      })),
    ]);
    const rows = data.rows.map((r) => {
      const flat = { ...r };
      for (const [key, v] of Object.entries(r.values)) for (const [part, x] of Object.entries(v)) flat[`${key}|${part}`] = x;
      return flat;
    });
    await table.setData(nestRows(rows));
    await notes.refresh();
  }

  versionSelect.addEventListener("change", () => { versionId = versionSelect.value; load(); });

  return {
    ready: table.ready.then(renderTabs),
    load: async () => { await fillVersions(); await load(); },
    reset: async () => { versionId = ""; },
    notes,
    // переход к примечанию: вид отчёта (ОПиУ или ДДС)
    setVariant: (v) => { if (v === "pl" || v === "cf") { kind = v; renderTabs(); } },
    excel: () => api.download(
      `/api/organizations/${ctx.org().id}/reports/plan-fact.xlsx?${ctx.filters.params({ kind, ...(versionId ? { version_id: versionId } : {}) })}`,
      `plan_fact_${kind}_${ctx.filters.dateFrom()}_${ctx.filters.dateTo()}.xlsx`),
  };
}

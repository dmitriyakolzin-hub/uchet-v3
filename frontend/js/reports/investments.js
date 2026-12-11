// Инвестиционный бюджет: проекты, подпроекты, заявки и исполнение.
import { api } from "../api.js";
import { money, parseNumber } from "../format.js";
import { tableNotes } from "../notes.js";
import { openPlanGrid } from "../plangrid.js";
import { el, editButton, makeTable, openForm, toast } from "../ui.js";
import { moneyCell, openDrill } from "./common.js";

const DRILL = {
  fact: { part: "fact", account: "08", period: "turnover", title: "вложено за период" },
  fact_total: { part: "fact", account: "08", period: "closing", title: "вложено с начала" },
  paid: { part: "paid", period: "turnover", title: "оплачено за период" },
};
const STATUS = { draft: "черновик", approved: "утверждена", archived: "архив" };
const idOrNull = (v) => Number(v) || null;

export function investmentsReport({ box, ctx }) {
  let versionId = "";
  let data = null;
  let projects = [];
  let versions = new Map();
  const canProjects = () => ctx.org().permissions.includes("edit_reference");
  const canBudget = () => ctx.org().permissions.includes("supervise");
  const versionSelect = el("select", { class: "inline-select wide-select", "aria-label": "План инвестиций" });
  const hint = el("p", { class: "muted" });
  const tableBox = el("div");
  const selectedVersion = () => versions.get(versionId);
  const act = (fn) => Promise.resolve().then(fn).catch((err) => toast(err.message, "error"));
  const newProject = el("button", { type: "button", onclick: () => editProject() }, "+ Инвестпроект");
  const newSub = el("button", { type: "button", onclick: () => editProject(null, true) }, "+ Подпроект");
  const planButton = el("button", { type: "button", onclick: () => act(openPlan) }, "Бюджет по месяцам");
  const addBudgetButton = el("button", { type: "button", onclick: () => newBudget() }, "Новый бюджет");
  const versionButton = el("button", { type: "button", onclick: () => newVersion() }, "Новая версия");
  const approveButton = el("button", { type: "button", onclick: () => act(approveVersion) }, "Утвердить версию");
  const mainBox = el("div", {},
    el("div", { class: "filters" }, newProject, newSub),
    el("div", { class: "filters" }, el("label", { class: "inline" }, "План: ", versionSelect),
      planButton, addBudgetButton, versionButton, approveButton), hint, tableBox);
  box.replaceChildren(mainBox);

  const plain = (c) => (Number(c.getValue()) ? money(c.getValue()) : "");
  const col = (field, title, drill = false) => ({
    title, field, hozAlign: "right", minWidth: 120, headerSort: false,
    formatter: drill ? (c) => (c.getRow().getData().project_id ? moneyCell(c) : plain(c)) : plain,
  });
  const table = makeTable(tableBox, {
    fitWindow: true, index: "key", dataTree: true, dataTreeStartExpanded: true,
    dataTreeChildField: "_children", columnDefaults: { headerWordWrap: true },
    columns: [
      { title: "Инвестпроект / подпроект", field: "name", minWidth: 250, widthGrow: 3, headerSort: false },
      { title: "Источник инвестиций", field: "funding_source", minWidth: 160, headerSort: false, formatter: "plaintext" },
      { title: "Инвестор / банк", field: "funding_party", minWidth: 160, headerSort: false, formatter: "plaintext" },
      { title: "Откуда оплачено", field: "payment_sources", minWidth: 160, headerSort: false, formatter: "plaintext" },
      col("limit", "Бюджет на весь срок"), col("plan", "План за период"),
      col("fact", "Вложено за период", true), col("fact_total", "Вложено с начала", true),
      col("requested", "В резерве под заявки", true),
      { title: "В лизинге, ед.", field: "leasing_quantity", hozAlign: "right", minWidth: 100, headerSort: false,
        formatter: (c) => Number(c.getValue()) || "" },
      col("leasing_amount", "В лизинге: стоимость с удорожанием", true),
      col("paid", "Оплачено за период", true), col("available", "Доступно с учётом заявок"),
      editButton((row) => editProject(projects.find((p) => p.id === row.project_id)), (row) => canProjects() && Boolean(row.project_id)),
    ],
  });
  table.on("cellClick", (_e, cell) => {
    const row = cell.getRow().getData();
    if (!row.project_id || !Number(cell.getValue())) return;
    if (["requested", "leasing_amount", "leasing_quantity"].includes(cell.getField())) {
      act(() => showRequests(row, cell.getField() !== "requested"));
      return;
    }
    const d = DRILL[cell.getField()];
    if (!d) return;
    openDrill({
      org: ctx.org(), ref: ctx.ref(), filters: ctx.filters, onChanged: () => ctx.reload(),
      title: row.name + ": " + d.title,
      extra: { period: d.period, side: "debit", ...(d.account ? { account_id: data.accounts[d.account] } : {}),
        project_id: row.project_id, project_part: d.part },
    });
  });
  const params = () => ctx.filters.params(versionId ? { version_id: versionId } : {});
  const notes = tableNotes(table, { report: "investments", ctx, rowKey: (d) => d.key, rowTitle: (d) => d.name,
    skip: (f) => ["name", "funding_source", "funding_party", "payment_sources", "cfo", "executor", "period", "status"].includes(f) || f?.startsWith("_") });

  async function fillVersions() {
    const years = [];
    for (let y = Number(ctx.filters.dateFrom().slice(0, 4)); y <= Number(ctx.filters.dateTo().slice(0, 4)); y += 1) years.push(y);
    const budgets = (await Promise.all(years.map((year) => api.get("/api/organizations/" + ctx.org().id + "/budgets?year=" + year)))).flat();
    versions = new Map(budgets.flatMap((budget) => budget.versions.map((version) => [String(version.id), { budget, version }])));
    if (!versions.has(versionId)) versionId = "";
    versionSelect.replaceChildren(el("option", { value: "" }, "Актуальный утверждённый бюджет (месяц → квартал → год)"),
      ...[...versions].map(([id, { budget, version }]) => el("option", { value: id, selected: id === versionId },
        budget.title + ": " + version.name + " (" + STATUS[version.status] + ")")));
    newProject.hidden = newSub.hidden = !canProjects();
    newSub.disabled = !projects.some((p) => !p.parent_id && p.is_active);
    addBudgetButton.hidden = versionButton.hidden = approveButton.hidden = !canBudget();
    versionButton.disabled = !selectedVersion();
    approveButton.disabled = selectedVersion()?.version.status !== "draft";
  }

  function editProject(project = null, child = false) {
    const ref = ctx.ref();
    const parent = projects.find((p) => p.id === project?.parent_id)
      ?? (child ? projects.find((p) => !p.parent_id && p.is_active) : null);
    if (child && !parent) { toast("Сначала добавьте инвестпроект", "error"); return; }
    const dialog = openForm({
      title: project ? "Бюджет и параметры: " + project.name : child ? "Новый подпроект" : "Новый инвестпроект",
      fields: [
        { name: "name", label: "Название", required: true },
        { name: "parent_id", label: "Входит в инвестпроект", type: "select", options: [
          ["", "— самостоятельный проект —"], ...projects.filter((p) => !p.parent_id && p.id !== project?.id && p.is_active)
            .map((p) => [String(p.id), p.name])], required: child },
        { name: "funding_source", label: "Источник инвестиций", placeholder: "Укажите вручную" },
        { name: "funding_party", label: "Инвестор / банк", placeholder: "Укажите вручную" },
        { name: "limit_amount", label: "Бюджет на весь срок, ₽", required: true },
        { name: "cfo_id", label: "ЦФО", type: "select", required: true,
          options: ref.cfos.map((c) => [String(c.id), ref.cfoLabel.get(c.id)]) },
        { name: "executor_id", label: "Ответственный ЦФУ", type: "select",
          options: [["", "— не указан —"], ...ref.executors.map((e) => [String(e.id), ref.executorLabel.get(e.id)])] },
        { name: "start_on", label: "Начало", type: "date" },
        { name: "finish_on", label: "Окончание", type: "date" },
        { name: "status", label: "Статус", type: "select",
          options: [["planned", "План"], ["active", "В работе"], ["done", "Завершён"]] },
        { name: "payment_lag_months", label: "Сдвиг оплаты, месяцев", type: "number" },
      ],
      values: { name: project?.name ?? "", parent_id: String(project?.parent_id ?? parent?.id ?? ""),
        funding_source: project?.funding_source ?? "", funding_party: project?.funding_party ?? "",
        limit_amount: project?.limit_amount ?? "0",
        cfo_id: String(project?.cfo_id ?? parent?.cfo_id ?? ref.cfos[0]?.id ?? ""),
        executor_id: String(project?.executor_id ?? parent?.executor_id ?? ""),
        start_on: project?.start_on ?? "", finish_on: project?.finish_on ?? "",
        status: project?.status ?? "planned", payment_lag_months: project?.payment_lag_months ?? 0 },
      extra: el("p", { class: "muted" }, "Лимит — на весь срок проекта. Помесячный план задаётся кнопкой «Бюджет по месяцам». Сумма лимитов подпроектов укладывается в лимит проекта."),
      onSubmit: async (v) => {
        const body = { name: v.name, parent_id: idOrNull(v.parent_id), funding_source: v.funding_source,
          funding_party: v.funding_party,
          limit_amount: parseNumber(v.limit_amount), cfo_id: idOrNull(v.cfo_id), executor_id: idOrNull(v.executor_id),
          start_on: v.start_on || null, finish_on: v.finish_on || null, status: v.status,
          payment_lag_months: Number(v.payment_lag_months) || 0 };
        if (project) await api.patch("/api/investment-projects/" + project.id, body);
        else await api.post("/api/organizations/" + ctx.org().id + "/investment-projects", body);
        await ctx.reload();
      },
    });
    if (!project) dialog.querySelector('[name="parent_id"]').addEventListener("change", (event) => {
      const parentProject = projects.find((p) => String(p.id) === event.target.value);
      if (parentProject) dialog.querySelector('[name="cfo_id"]').value = String(parentProject.cfo_id);
    });
  }

  async function openPlan() {
    const item = selectedVersion();
    if (!item) { toast("Выберите версию плана или создайте новый бюджет", "error"); return; }
    await openPlanGrid(box, { org: ctx.org(), ...item, initialKind: "inv", backTitle: "← К инвестициям",
      onBack: () => { box.replaceChildren(mainBox); table.redraw(true); ctx.reload(); } });
  }
  function newBudget() {
    openForm({ title: "Новый инвестиционный план в годовом бюджете",
      fields: [{ name: "year", label: "Год", type: "number", required: true }],
      values: { year: ctx.filters.dateFrom().slice(0, 4) },
      onSubmit: async (v) => {
        const budget = await api.post("/api/organizations/" + ctx.org().id + "/budgets", { kind: "year", year: Number(v.year), period: 1 });
        ctx.filters.set({ date_from: v.year + "-01-01", date_to: v.year + "-12-31" });
        versionId = String(budget.versions[0].id);
        await ctx.reload();
        await openPlan();
      } });
  }
  function newVersion() {
    const item = selectedVersion();
    if (!item) return;
    openForm({ title: "Новая версия: " + item.budget.title,
      fields: [{ name: "name", label: "Название", required: true }],
      onSubmit: async (v) => {
        const version = await api.post("/api/budgets/" + item.budget.id + "/versions", { name: v.name, copy_from_id: item.version.id });
        versionId = String(version.id); await ctx.reload(); await openPlan();
      } });
  }
  async function approveVersion() {
    const item = selectedVersion();
    if (!item || item.version.status !== "draft") return;
    if (!confirm("Утвердить версию бюджета целиком: " + item.version.name + "? Она включает все виды плана, не только инвестиции.")) return;
    await api.post("/api/budget-versions/" + item.version.id + "/approve");
    await ctx.reload();
  }
  async function showRequests(row, leasing) {
    let rows = await api.get("/api/organizations/" + ctx.org().id + "/asset-requests?project_id=" + row.project_id);
    rows = rows.filter((r) => leasing ? r.purchase_kind === "leasing" && ["approved", "ordered", "shipped", "delivered", "received"].includes(r.status)
      : Number(r.reserved_amount) > 0);
    const dialog = el("dialog", { class: "dialog wide" }, el("h2", {}, row.name + (leasing ? ": лизинг" : ": заявки в резерве")),
      el("table", { class: "recon" },
        el("thead", {}, el("tr", {}, ...["№", "Имущество", "Статус", "Договор", "Сумма", "В резерве"].map((t) => el("th", {}, t)))),
        el("tbody", {}, ...rows.map((r) => el("tr", {}, el("td", {}, String(r.number)), el("td", {}, r.model_name || r.name),
          el("td", {}, r.status_title), el("td", {}, r.contract_name),
          el("td", { class: "num" }, money(r.total || r.amount)), el("td", { class: "num" }, money(r.reserved_amount)))))),
      el("button", { type: "button", onclick: () => dialog.close() }, "Закрыть"));
    document.body.append(dialog);
    dialog.addEventListener("close", () => dialog.remove());
    dialog.showModal();
  }
  async function load() {
    projects = await api.get("/api/organizations/" + ctx.org().id + "/investment-projects");
    ctx.ref().projects = projects;
    await fillVersions();
    data = await api.get("/api/organizations/" + ctx.org().id + "/reports/investments?" + params());
    const titles = [...new Set(Object.values(data.plan_versions).map((v) => data.version_titles[v]))];
    hint.textContent = "Итоги проекта включают его подпроекты. Доступно = бюджет − вложено с начала − резерв под заявки. "
      + "Оплаты учитываются отдельно. Лизинг — стоимость с удорожанием по договорам, входит в резерв, повторно не прибавляется. "
      + "До оформления лизинга в резерве остаётся оценка из заявки, стоимость договора ещё не показана. "
      + (titles.length ? "План: " + titles.join("; ") + "." : "Утверждённого плана на этот период нет.");
    const byId = new Map(data.rows.map((r) => [r.project_id, { key: String(r.project_id), ...r }]));
    const roots = [];
    byId.forEach((row) => {
      const parent = byId.get(row.parent_id);
      if (parent) (parent._children ??= []).push(row); else roots.push(row);
    });
    await table.setData([...roots, { key: "total", name: "Итого", ...data.total }]);
    await notes.refresh();
    table.getRow("total")?.getElement().classList.add("row-total");
  }
  versionSelect.addEventListener("change", () => { versionId = versionSelect.value; ctx.reload(); });
  return { notes, ready: table.ready, load, reset: async () => { versionId = ""; },
    excel: () => api.download("/api/organizations/" + ctx.org().id + "/reports/investments.xlsx?" + params(),
      "investments_" + ctx.filters.dateFrom() + "_" + ctx.filters.dateTo() + ".xlsx") };
}

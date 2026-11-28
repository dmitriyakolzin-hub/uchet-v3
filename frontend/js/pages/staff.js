// Вкладка «Штатное расписание» страницы «Бюджеты» (docs/TZ.md, раздел 33, «Детали 25.2»): должности по ЦФО и ЦФУ,
// ставки, оклад, надбавки в % (с месяца), ФОТ в месяц без взносов, сотрудники на должностях и вакансии.
// Меняют финансовый директор и администратор; руководители ЦФО и ЦФУ смотрят свою ветку.
import { api } from "../api.js";
import { articleIndex } from "../articles.js";
import { money, parseNumber } from "../format.js";
import { el, instruction, openForm, toast } from "../ui.js";

const MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
  "ноябрь", "декабрь"];
const monthTitle = (iso) => `${MONTHS[Number(iso.slice(5, 7)) - 1]} ${iso.slice(0, 4)}`;
const thisMonth = () => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`; };
const num = (v) => (v === null || v === undefined ? "" : String(Number(v)).replace(".", ","));

export async function renderStaff(box, org) {
  let refs;
  try {
    const [cfos, executors, articles] = await Promise.all([
      api.get(`/api/organizations/${org.id}/cfos`),
      api.get(`/api/organizations/${org.id}/executors`).catch(() => []),
      api.get(`/api/organizations/${org.id}/articles`).catch(() => []),
    ]);
    refs = { cfos, executors, articles, index: articleIndex(articles) };
  } catch (err) {
    box.replaceChildren(el("p", { class: "error" }, err.message));
    return;
  }
  let month = thisMonth();
  // вид (25.3): штатка на месяц или план ФОТ на год (ФОТ без взносов, взносы по тарифу юрлица, ФОТ со взносами)
  let view = "month";
  let year = Number(month.slice(0, 4));
  const viewBar = el("div", { class: "tabs" });
  const yearInput = el("input", { type: "number", min: 2000, max: 2100, value: year, "aria-label": "Год плана ФОТ", style: "width:90px" });
  const yearBox = el("div", { class: "filters" }, el("label", { class: "inline" }, "Год ", yearInput));
  const fotBox = el("div");
  let cfoFilter = "";
  let withArchive = false;
  const monthInput = el("input", { type: "month", value: month, "aria-label": "Месяц штатки" });
  const cfoSelect = el("select", { "aria-label": "ЦФО штатки" }, el("option", { value: "" }, "— все ЦФО —"),
    ...refs.cfos.filter((c) => c.is_active).map((c) => el("option", { value: c.id }, c.name)));
  const archiveBox = el("input", { type: "checkbox", "aria-label": "Показывать должности в архиве" });
  const addButton = el("button", { type: "button", onclick: () => editPosition(null) }, "+ Должность");
  const summary = el("p", { class: "muted" });
  const tableBox = el("div");
  box.replaceChildren(
    instruction("Штатное расписание: должность — в ЦФО (и, если нужно, в ЦФУ), со статьёй затрат. Ставки, оклад и надбавки "
      + "в % к окладу задаются с месяца и действуют до следующих условий; 0 ставок — должность сокращена. ФОТ в месяц = "
      + "ставки × оклад × (1 + надбавки %), без страховых взносов. Сотрудника на должность назначают в «Справочниках» → "
      + "«Сотрудники» (поле «Должность по штатке»); вакансии — ставки без людей. Меняют финансовый директор и администратор, "
      + "руководители ЦФО и ЦФУ видят свою ветку."),
    viewBar,
    el("div", { class: "staff-month" }, el("div", { class: "filters" }, el("label", { class: "inline" }, "Месяц ", monthInput),
      el("label", { class: "inline" }, "ЦФО ", cfoSelect), el("label", { class: "inline" }, archiveBox, " архивные"), addButton),
    summary, tableBox),
    el("div", { class: "staff-year" }, yearBox,
      el("p", { class: "muted" }, "ФОТ без взносов = ставки × оклад × (1 + надбавки %); взносы — по тарифу юрлица ЦФО "
        + "(«Организации» → юрлицо), с начислений одной ставки нарастающим итогом с января, × ставки; ФОТ со взносами — сумма. "
        + "В бюджет: «Отчёты» → «Управленческий» → «План по методам» — ФОТ по штатке в колонке «1. Нормативный» статьи "
        + "затрат должности, взносы — в «4. Расчётный» статьи страховых взносов; «Зафиксировать план» записывает их по ЦФО."),
      fotBox));
  const monthPart = box.querySelector(".staff-month");
  const yearPart = box.querySelector(".staff-year");
  function showView() {
    viewBar.replaceChildren(...[["month", "Штатка на месяц"], ["year", "План ФОТ на год"]].map(([k, t]) =>
      el("button", { type: "button", class: `tab${k === view ? " active" : ""}`, onclick: () => { view = k; showView(); } }, t)));
    monthPart.hidden = view !== "month";
    yearPart.hidden = view !== "year";
    if (view === "year") loadYear();
  }
  yearInput.addEventListener("change", () => { year = Number(yearInput.value) || year; loadYear(); });
  const expanded = new Set();

  async function loadYear() {
    let plan;
    try {
      plan = await api.get(`/api/organizations/${org.id}/staff/fot-plan?year=${year}`);
    } catch (err) {
      fotBox.replaceChildren(el("p", { class: "error" }, err.message));
      return;
    }
    const months = Array.from({ length: 12 }, (_, i) => i + 1);
    const cells = (line, key, cls = "") => [...months.map((m) => el("td", { class: `num ${cls}`.trim() },
      Number(line[key][m] ?? 0) ? money(line[key][m]) : "")), el("td", { class: `num strong ${cls}`.trim() },
      money(line[`year_${key}`]))];
    const head = el("tr", {}, el("th", {}, ""), ...months.map((m) => el("th", { class: "num" }, MONTHS[m - 1].slice(0, 3))),
      el("th", { class: "num" }, "Год"));
    const rows = [];
    const lines = (line, title, cls = "") => [
      el("tr", { class: cls }, el("td", {}, title === "Итого" ? "Итого ФОТ без взносов" : "ФОТ без взносов"), ...cells(line, "fot")),
      el("tr", { class: cls }, el("td", { class: "muted" }, "взносы"), ...cells(line, "insurance", "muted")),
      el("tr", { class: `${cls} strong` }, el("td", {}, "ФОТ со взносами"), ...cells(line, "total"))];
    for (const c of plan.cfos) {
      const open = expanded.has(c.cfo_id);
      rows.push(el("tr", { class: "row-total" }, el("td", { colspan: 14 },
        el("button", { type: "button", class: "tree-toggle", "aria-label": `Должности: ${c.cfo_name}`,
          onclick: () => { open ? expanded.delete(c.cfo_id) : expanded.add(c.cfo_id); loadYear(); } }, open ? "▾" : "▸"),
        c.cfo_name)));
      rows.push(...lines(c, "ЦФО"));
      if (open) for (const p of c.positions) {
        rows.push(el("tr", { class: "muted" }, el("td", { style: "padding-left:28px" }, p.title,
          p.executor_name ? ` (${p.executor_name})` : "", " — со взносами"), ...cells(p, "total")));
      }
    }
    rows.push(el("tr", { class: "row-total" }, el("td", { colspan: 14 }, "Итого")), ...lines(plan.total, "Итого", "row-key"));
    fotBox.replaceChildren(plan.cfos.length
      ? el("div", { class: "table-scroll" }, el("table", { class: "recon staff-fot" }, el("thead", {}, head), el("tbody", {}, ...rows)))
      : el("p", { class: "muted" }, "В штатном расписании нет должностей на этот год."));
  }
  monthInput.addEventListener("change", () => { if (monthInput.value) { month = monthInput.value; load(); } });
  cfoSelect.addEventListener("change", () => { cfoFilter = cfoSelect.value; load(); });
  archiveBox.addEventListener("change", () => { withArchive = archiveBox.checked; load(); });

  const plItems = refs.index.leaves.filter((a) => a.is_pl && a.is_active);
  let data = null;

  function editPosition(p) {
    const fields = [
      { name: "cfo_id", label: "ЦФО", type: "select", required: true,
        options: [["", "— выберите —"], ...refs.cfos.filter((c) => c.is_active).map((c) => [String(c.id), c.name])] },
      { name: "executor_id", label: "ЦФУ", type: "select",
        options: [["", "— не указан —"], ...refs.executors.filter((e) => e.is_active).map((e) => [String(e.id), e.name])] },
      { name: "title", label: "Должность", required: true },
      { name: "pl_item_id", label: "Статья затрат (ОПиУ)", type: "select",
        options: [["", "— не указана —"], ...plItems.map((a) => [String(a.id), refs.index.label.get(a.id)])] },
    ];
    if (!p) {
      fields.push({ name: "valid_from", label: "Действует с месяца", type: "month", required: true },
        { name: "headcount", label: "Ставок", required: true, placeholder: "1" },
        { name: "salary", label: "Оклад за ставку в месяц, ₽", required: true, placeholder: "0,00" },
        { name: "bonus_percent", label: "Надбавки и премии, % к окладу", placeholder: "0" });
    } else {
      fields.push({ name: "is_active", label: "Действует (снять — в архив)", type: "checkbox" });
    }
    fields.push({ name: "comment", label: "Комментарий", type: "textarea" });
    openForm({
      title: p ? `Должность: ${p.title}` : "Новая должность",
      fields,
      values: p ? { cfo_id: String(p.cfo_id), executor_id: p.executor_id ? String(p.executor_id) : "", title: p.title,
        pl_item_id: p.pl_item_id ? String(p.pl_item_id) : "", comment: p.comment, is_active: p.is_active }
        : { valid_from: month, headcount: "1", bonus_percent: "0", cfo_id: cfoFilter },
      submitText: "Сохранить",
      onSubmit: async (v) => {
        const body = { cfo_id: Number(v.cfo_id), executor_id: v.executor_id ? Number(v.executor_id) : null, title: v.title,
          pl_item_id: v.pl_item_id ? Number(v.pl_item_id) : null, comment: v.comment ?? "" };
        if (p) {
          await api.put(`/api/staff-positions/${p.id}`, { ...body, is_active: Boolean(v.is_active) });
        } else {
          await api.post(`/api/organizations/${org.id}/staff-positions`, { ...body, term: {
            valid_from: `${v.valid_from}-01`, headcount: parseNumber(v.headcount), salary: parseNumber(v.salary),
            bonus_percent: parseNumber(v.bonus_percent || "0") } });
        }
        toast("Должность сохранена");
        await load();
      },
    });
  }

  function editTerm(p) {
    openForm({
      title: `Условия с месяца: ${p.title}`,
      fields: [
        { name: "valid_from", label: "С месяца", type: "month", required: true },
        { name: "headcount", label: "Ставок (0 — сокращена)", required: true },
        { name: "salary", label: "Оклад за ставку в месяц, ₽", required: true },
        { name: "bonus_percent", label: "Надбавки и премии, % к окладу" },
      ],
      values: { valid_from: month, headcount: num(p.term?.headcount ?? 1), salary: p.term ? money(p.term.salary) : "",
        bonus_percent: num(p.term?.bonus_percent ?? 0) },
      extra: el("p", { class: "muted small" }, "Условия действуют с выбранного месяца до следующих; условия того же месяца заменяются."),
      submitText: "Сохранить",
      onSubmit: async (v) => {
        await api.post(`/api/staff-positions/${p.id}/terms`, { valid_from: `${v.valid_from}-01`,
          headcount: parseNumber(v.headcount), salary: parseNumber(v.salary), bonus_percent: parseNumber(v.bonus_percent || "0") });
        toast("Условия сохранены");
        await load();
      },
    });
  }

  async function history(p) {
    const terms = await api.get(`/api/staff-positions/${p.id}/terms`);
    const dialog = el("dialog", { class: "dialog wide" }, el("h2", {}, `История условий: ${p.title}`),
      el("table", { class: "plain plan-cells" },
        el("thead", {}, el("tr", {}, ...["С месяца", "Ставок", "Оклад", "Надбавки, %", "ФОТ в месяц", ""].map((t, i) =>
          el("th", { class: i && i < 5 ? "num" : "" }, t)))),
        el("tbody", {}, ...terms.map((t) => el("tr", {},
          el("td", {}, monthTitle(t.valid_from)), el("td", { class: "num" }, num(t.headcount)),
          el("td", { class: "num" }, money(t.salary)), el("td", { class: "num" }, num(t.bonus_percent)),
          el("td", { class: "num" }, money(t.fot)),
          el("td", {}, data.can_edit && terms.length > 1 ? el("button", { type: "button", class: "link danger", onclick: async () => {
            if (!confirm(`Удалить условия с ${monthTitle(t.valid_from)}?`)) return;
            try { await api.delete(`/api/staff-position-terms/${t.id}`); dialog.close(); await load(); } catch (err) { toast(err.message, "error"); }
          } }, "Удалить") : ""))))),
      el("div", { class: "form-actions" }, el("button", { type: "button", onclick: () => dialog.close() }, "Закрыть")));
    dialog.addEventListener("close", () => dialog.remove());
    document.body.append(dialog);
    dialog.showModal();
  }

  async function remove(p) {
    if (!confirm(`Удалить должность «${p.title}»?`)) return;
    try {
      await api.delete(`/api/staff-positions/${p.id}`);
      await load();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  const people = (list) => (list.length
    ? el("div", { class: "staff-people" }, ...list.map((x) => el("div", {}, x.full_name,
      el("span", { class: "muted" }, x.salary !== null ? ` — ${money(x.salary)}` : " — оклад не указан"))))
    : el("span", { class: "muted" }, "—"));

  function render() {
    addButton.hidden = !data.can_edit;
    const filtered = data.positions.filter((p) => !cfoFilter || p.cfo_id === Number(cfoFilter));
    const vacancies = filtered.reduce((s, p) => s + Number(p.vacancies), 0);
    const fot = filtered.reduce((s, p) => s + Number(p.fot), 0);
    summary.textContent = `${monthTitle(`${month}-01`)}: должностей ${filtered.length}, ставок `
      + `${num(filtered.reduce((s, p) => s + Number(p.term?.headcount ?? 0), 0))}, сотрудников на должностях `
      + `${filtered.reduce((s, p) => s + p.people.length, 0)}, вакансий ${num(vacancies)}, ФОТ без взносов ${money(fot.toFixed(2))}.`;
    const head = el("tr", {}, ...["Должность", "ЦФУ", "Статья затрат", "Ставок", "Оклад", "Надбавки, %", "ФОТ в месяц",
      "Сотрудники (оклад)", "Вакансии", ""].map((t, i) => el("th", { class: [3, 4, 5, 6, 8].includes(i) ? "num" : "" }, t)));
    const rows = [];
    let lastCfo = null;
    for (const p of filtered) {
      if (p.cfo_id !== lastCfo) {
        lastCfo = p.cfo_id;
        const sum = filtered.filter((x) => x.cfo_id === p.cfo_id).reduce((s, x) => s + Number(x.fot), 0);
        rows.push(el("tr", { class: "row-total" }, el("td", { colspan: 6 }, p.cfo_name),
          el("td", { class: "num" }, money(sum.toFixed(2))), el("td", { colspan: 3 })));
      }
      rows.push(el("tr", { class: p.is_active ? "" : "muted" },
        el("td", {}, p.title, p.is_active ? "" : " (архив)", p.comment ? el("div", { class: "muted small" }, p.comment) : ""),
        el("td", {}, p.executor_name), el("td", {}, p.pl_item_name
          || el("span", { class: "over-budget", title: "ФОТ этой должности не попадёт в «Нормативный» — укажите статью затрат" },
            "⚠ не указана")),
        el("td", { class: "num" }, num(p.term?.headcount)), el("td", { class: "num" }, p.term ? money(p.term.salary) : ""),
        el("td", { class: "num" }, num(p.term?.bonus_percent)), el("td", { class: "num strong" }, money(p.fot)),
        el("td", {}, people(p.people)),
        el("td", { class: `num${Number(p.vacancies) ? " over-budget" : ""}` }, Number(p.vacancies) ? num(p.vacancies) : ""),
        el("td", {}, el("span", { class: "quick-actions" },
          data.can_edit ? el("button", { type: "button", class: "link", onclick: () => editTerm(p) }, "Условия с месяца…") : "",
          el("button", { type: "button", class: "link", onclick: () => history(p) }, "История"),
          data.can_edit ? el("button", { type: "button", class: "link", onclick: () => editPosition(p) }, "Изменить") : "",
          data.can_edit && !p.people.length ? el("button", { type: "button", class: "link danger", onclick: () => remove(p) }, "Удалить") : ""))));
    }
    const unassigned = data.unassigned.filter((x) => !cfoFilter || x.cfo_id === Number(cfoFilter));
    tableBox.replaceChildren(
      filtered.length ? el("div", { class: "table-scroll" }, el("table", { class: "recon staff" }, el("thead", {}, head), el("tbody", {}, ...rows)))
        : el("p", { class: "muted" }, "Должностей пока нет."),
      unassigned.length ? el("section", {}, el("h3", {}, `Сотрудники без должности в штатке: ${unassigned.length}`),
        el("table", { class: "recon" }, el("thead", {}, el("tr", {}, ...["ФИО", "Должность", "ЦФО", "ЦФУ", "Оклад"].map((t, i) =>
          el("th", { class: i === 4 ? "num" : "" }, t)))),
          el("tbody", {}, ...unassigned.map((x) => el("tr", {}, el("td", {}, x.full_name), el("td", {}, x.position),
            el("td", {}, x.cfo_name), el("td", {}, x.executor_name),
            el("td", { class: "num" }, x.salary !== null ? money(x.salary) : "")))))) : "");
  }

  async function load() {
    try {
      data = await api.get(`/api/organizations/${org.id}/staff?month=${month}${withArchive ? "&include_inactive=true" : ""}`);
      render();
    } catch (err) {
      tableBox.replaceChildren(el("p", { class: "error" }, err.message));
    }
  }
  showView();
  await load();
}

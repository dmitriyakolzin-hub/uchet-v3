// «Дашборд» (docs/TZ.md, раздел 34): деньги — остатки, остаток по дням с прогнозом платёжного календаря,
// поступления и выплаты по месяцам. Фильтры и права — как у отчётов; щелчок по столбику — расшифровка проводок.
import { api } from "../api.js";
import { date, isoDate, money } from "../format.js";
import { openDrill, reportFilters } from "../reports/common.js";
import { el, instruction, toast } from "../ui.js";
import { loadReferences } from "./journal.js";

const ORG_KEY = "uchet3_org";
const MONTHS = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
const COLORS = { inflow: "#2e7d32", outflow: "#c62828", balance: "#2557a7", forecast: "#7a9fd6", gap: "#c62828" };

function recall(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

const num = (v) => Number(v);
const short = (v) => {
  const n = Math.abs(num(v));
  const sign = num(v) < 0 ? "−" : "";
  if (n >= 1e6) return `${sign}${(n / 1e6).toFixed(1).replace(".", ",")} млн`;
  if (n >= 1e4) return `${sign}${Math.round(n / 1e3)} тыс`;
  if (n >= 1e3) return `${sign}${(n / 1e3).toFixed(1).replace(".", ",")} тыс`;
  return `${sign}${Math.round(n)}`;
};
const monthTitle = (key) => `${MONTHS[Number(key.slice(5)) - 1]} ${key.slice(2, 4)}`;

export async function renderDashboard(view) {
  const orgs = await api.get("/api/organizations");
  if (!orgs.length) {
    view.replaceChildren(el("h1", {}, "Дашборд"), el("p", { class: "muted" }, "У вас нет доступа ни к одной организации."));
    return;
  }
  let org = orgs.find((o) => String(o.id) === recall(ORG_KEY)) ?? orgs[0];
  let ref = await loadReferences(org.id);
  const orgSelect = el("select", { class: "inline-select", "aria-label": "Организация" },
    ...orgs.map((o) => el("option", { value: o.id, selected: o.id === org.id }, o.name)));
  const filters = reportFilters({ ref, scope: org.cfo_scope, onChange: () => load() });
  // период графика остатка по умолчанию — три месяца до сегодня; столбики — 12 месяцев по концу периода
  const today = new Date();
  filters.set({ date_from: isoDate(new Date(today.getFullYear(), today.getMonth() - 2, 1)), date_to: isoDate(today) });

  const cards = el("div", { class: "dash-cards" });
  const balanceCanvas = el("canvas", { "aria-label": "Остаток денег по дням" });
  const flowCanvas = el("canvas", { "aria-label": "Поступления и выплаты по месяцам" });
  const sourcesBox = el("div");
  const note = el("p", { class: "muted small" });
  view.replaceChildren(
    el("div", { class: "page-head" }, el("h1", {}, "Дашборд"), el("label", { class: "inline" }, "Организация ", orgSelect)),
    instruction("Деньги по журналу (проведённые операции; «с черновиками» — и черновики): остатки на расчётных счетах "
      + "и в кассах, остаток по дням за период и прогноз на 30 дней из платёжного календаря (пунктир; красная точка — "
      + "день, когда остаток уходит в минус). Столбики — поступления и выплаты за 12 месяцев по концу периода, без "
      + "переводов между своими счетами и ввода остатков; щелчок по столбику — проводки. Фильтры — как в «Отчётах»."),
    filters.box, cards,
    el("div", { class: "dash-grid" },
      el("section", { class: "dash-panel" }, el("h2", {}, "Остаток денег по дням"), el("div", { class: "dash-chart" }, balanceCanvas), note),
      el("section", { class: "dash-panel" }, el("h2", {}, "Поступления и выплаты по месяцам"), el("div", { class: "dash-chart" }, flowCanvas)),
      el("section", { class: "dash-panel" }, el("h2", {}, "Деньги по счетам и кассам"), sourcesBox)),
  );
  orgSelect.addEventListener("change", async () => {
    org = orgs.find((o) => String(o.id) === orgSelect.value);
    try { localStorage.setItem(ORG_KEY, org.id); } catch { /* не страшно */ }
    ref = await loadReferences(org.id);
    filters.setRef(ref, org.cfo_scope);
    load();
  });

  let charts = [];
  let data = null;

  function card(title, value, cls = "", hint = "") {
    return el("div", { class: `dash-card ${cls}`.trim(), title: hint }, el("div", { class: "muted small" }, title),
      el("div", { class: "dash-value" }, value));
  }

  function render() {
    charts.forEach((c) => c.destroy());
    charts = [];
    const last = data.months[data.months.length - 1];
    cards.replaceChildren(
      card(`Деньги на ${date(data.as_of)}`, money(data.total), num(data.total) < 0 ? "bad" : ""),
      card(`Поступления, ${monthTitle(last.month)}`, money(last.inflow), "good"),
      card(`Выплаты, ${monthTitle(last.month)}`, money(last.outflow), "bad"),
      data.first_gap
        ? card("Кассовый разрыв по прогнозу", `${date(data.first_gap.date)}: ${money(data.first_gap.balance)}`, "bad",
          "Первый день в ближайшие 30 дней, когда остаток уходит в минус")
        : card("Кассовый разрыв по прогнозу", data.forecast.length ? "не ожидается" : "—", data.forecast.length ? "good" : ""),
    );
    note.textContent = data.forecast_note;

    // остаток по дням + прогноз
    const labels = [...new Set([...data.daily.map((d) => d.date), ...data.forecast.map((d) => d.date)])].sort();
    const fact = new Map(data.daily.map((d) => [d.date, num(d.balance)]));
    const plan = new Map(data.forecast.map((d) => [d.date, num(d.balance)]));
    charts.push(new window.Chart(balanceCanvas, {
      type: "line",
      data: {
        labels: labels.map((d) => date(d).slice(0, 5)),
        datasets: [
          { label: "Факт", data: labels.map((d) => fact.get(d) ?? null), borderColor: COLORS.balance,
            backgroundColor: COLORS.balance, pointRadius: 0, borderWidth: 2, tension: 0.2 },
          { label: "Прогноз календаря", data: labels.map((d) => plan.get(d) ?? null), borderColor: COLORS.forecast,
            borderDash: [6, 4], pointRadius: labels.map((d) => (data.first_gap?.date === d ? 5 : 0)),
            pointBackgroundColor: COLORS.gap, borderWidth: 2, tension: 0.2 },
        ],
      },
      options: {
        maintainAspectRatio: false, interaction: { mode: "index", intersect: false }, spanGaps: false,
        scales: { y: { ticks: { callback: (v) => short(v) } }, x: { ticks: { maxTicksLimit: 12 } } },
        plugins: { tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${money(c.parsed.y)}` } } },
      },
    }));

    // поступления и выплаты по месяцам; щелчок — расшифровка
    const ids = data.money_account_ids;
    charts.push(new window.Chart(flowCanvas, {
      type: "bar",
      data: {
        labels: data.months.map((m) => monthTitle(m.month)),
        datasets: [
          { label: "Поступления", data: data.months.map((m) => num(m.inflow)), backgroundColor: COLORS.inflow },
          { label: "Выплаты", data: data.months.map((m) => num(m.outflow)), backgroundColor: COLORS.outflow },
          { type: "line", label: "Сальдо", data: data.months.map((m) => num(m.net)), borderColor: COLORS.balance,
            backgroundColor: COLORS.balance, pointRadius: 3, borderWidth: 2 },
        ],
      },
      options: {
        maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
        scales: { y: { ticks: { callback: (v) => short(v) } } },
        plugins: { tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${money(c.parsed.y)}` } } },
        onClick: (_e, items) => {
          const item = items.find((i) => i.datasetIndex < 2);
          if (!item) return;
          const m = data.months[item.index];
          const [y, mo] = m.month.split("-").map(Number);
          const from = isoDate(new Date(y, mo - 1, 1));
          const to = isoDate(new Date(y, mo, 0));
          const side = item.datasetIndex === 0 ? "debit" : "credit";
          openDrill({ org, ref, filters, title: `${side === "debit" ? "поступления" : "выплаты"}, ${monthTitle(m.month)}`,
            extra: { date_from: from, date_to: to, period: "turnover", side, opening: "false", account_id: ids,
              exclude_corr_account_id: ids }, onChanged: () => load() });
        },
      },
    }));

    sourcesBox.replaceChildren(data.sources.length
      ? el("table", { class: "recon" }, el("tbody", {}, ...data.sources.map((s) => el("tr", {},
        el("td", {}, s.name), el("td", { class: `num${num(s.balance) < 0 ? " over-budget" : ""}` }, money(s.balance)))),
        el("tr", { class: "row-total" }, el("td", {}, "Итого"), el("td", { class: "num" }, money(data.total)))))
      : el("p", { class: "muted" }, "Денег на счетах и в кассах нет."));
  }

  async function load() {
    if (!filters.valid()) return;
    try {
      data = await api.get(`/api/organizations/${org.id}/dashboard/money?${filters.params()}`);
      render();
    } catch (err) {
      toast(err.message, "error");
    }
  }
  await load();
}

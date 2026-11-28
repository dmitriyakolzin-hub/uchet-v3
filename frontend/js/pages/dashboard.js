// «Дашборд» (docs/TZ.md, раздел 34): деньги — остатки, остаток по дням с прогнозом платёжного календаря,
// поступления и выплаты по месяцам; расходы ОПиУ — по месяцам и разделам, крупнейшие статьи, ЦФО, исполнение
// бюджета; аномалии — рост расхода, крупные платежи, дубли, перерасход, старые черновики (пороги задаёт финансовый
// директор). Фильтры и права — как у отчётов; щелчок по столбику или строке — расшифровка проводок или операция.
import { api } from "../api.js";
import { date, isoDate, money } from "../format.js";
import { openDrill, reportFilters } from "../reports/common.js";
import { openOperation } from "../opform.js";
import { el, instruction, openForm, toast } from "../ui.js";
import { loadReferences } from "./journal.js";

const ORG_KEY = "uchet3_org";
const MONTHS = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
const COLORS = { inflow: "#2e7d32", outflow: "#c62828", balance: "#2557a7", forecast: "#7a9fd6", gap: "#c62828" };
// разделы расходов: себестоимость, коммерческие, управленческие, прочие
const SECTION_COLORS = ["#8d6e63", "#2557a7", "#f9a825", "#78909c"];
const pct = (v) => (v == null ? "—" : `${String(v).replace(".", ",")} %`);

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
  const costCards = el("div", { class: "dash-cards" });
  const costCanvas = el("canvas", { "aria-label": "Расходы по месяцам и разделам" });
  const topCanvas = el("canvas", { "aria-label": "Крупнейшие статьи расходов" });
  const cfoCanvas = el("canvas", { "aria-label": "Расходы по ЦФО" });
  const budgetBox = el("div");
  const anomalyKinds = el("div", { class: "dash-kinds" });
  const anomalyBox = el("div");
  const thresholdsButton = el("button", { type: "button", class: "secondary", hidden: true, onclick: () => editThresholds() },
    "Пороги аномалий");
  let anomalyKind = null; // выбранный вид; null — все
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
    el("h2", { class: "dash-section" }, "Расходы"),
    instruction("Расходы ОПиУ по журналу — как в отчёте ОПиУ (без ввода остатков и закрытия года), по разделам "
      + "«Себестоимость», «Коммерческие», «Управленческие», «Прочие расходы». Столбики — 12 месяцев по концу периода; "
      + "статьи и ЦФО — за период фильтра. «Исполнение бюджета» — план актуального утверждённого бюджета и факт "
      + "за период; красным — перерасход. Щелчок по столбику, полосе или строке — проводки."),
    costCards,
    el("div", { class: "dash-grid" },
      el("section", { class: "dash-panel" }, el("h2", {}, "Расходы по месяцам"), el("div", { class: "dash-chart" }, costCanvas)),
      el("section", { class: "dash-panel" }, el("h2", {}, "Крупнейшие статьи за период"), el("div", { class: "dash-chart" }, topCanvas)),
      el("section", { class: "dash-panel" }, el("h2", {}, "Расходы по ЦФО за период"), el("div", { class: "dash-chart" }, cfoCanvas)),
      el("section", { class: "dash-panel" }, el("h2", {}, "Исполнение бюджета расходов"), budgetBox)),
    el("div", { class: "page-head" }, el("h2", { class: "dash-section" }, "Аномалии"), thresholdsButton),
    instruction("Что стоит проверить за период фильтра: рост расхода статьи в последнем месяце к среднему за 3 "
      + "предыдущих, крупные выплаты, возможные дубли (та же сумма тому же контрагенту за несколько дней), перерасход "
      + "бюджета расходов, черновики, которые давно не проведены (за любой период). Пороги — стандартные, финансовый "
      + "директор меняет их кнопкой «Пороги аномалий». Щелчок по строке — операция или проводки."),
    anomalyKinds, el("section", { class: "dash-panel" }, anomalyBox),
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
  let costs = null;
  let anomalies = null;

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
    renderCosts();
    renderAnomalies();
  }

  async function showOperation(id) {
    try {
      const op = await api.get(`/api/operations/${id}`);
      openOperation({ ref, org, op, perms: org.permissions, onChanged: () => load() });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function renderAnomalies() {
    thresholdsButton.hidden = !anomalies.can_edit;
    const total = anomalies.kinds.reduce((a, k) => a + k.count, 0);
    const chip = (key, title, count) => el("button", {
      type: "button", class: `tab${anomalyKind === key ? " active" : ""}${count ? " has-anomalies" : ""}`,
      onclick: () => { anomalyKind = key; renderAnomalies(); } }, `${title} (${count})`);
    anomalyKinds.replaceChildren(chip(null, "Все", total), ...anomalies.kinds.map((k) => chip(k.key, k.title, k.count)));
    const titles = Object.fromEntries(anomalies.kinds.map((k) => [k.key, k.title]));
    const items = anomalies.items.filter((a) => anomalyKind == null || a.kind === anomalyKind);
    if (!items.length) {
      anomalyBox.replaceChildren(el("p", { class: "muted" }, "Аномалий не найдено."));
      return;
    }
    anomalyBox.replaceChildren(el("table", { class: "recon anomalies" },
      el("thead", {}, el("tr", {}, el("th", {}, "Вид"), el("th", {}, "Что"), el("th", {}, "Подробно"),
        el("th", { class: "num" }, "Сумма"), el("th", {}, "Открыть"))),
      el("tbody", {}, ...items.map((a) => {
        const open = a.drill
          ? [el("button", { type: "button", class: "link", onclick: () => openDrill({ org, ref, filters, title: a.title,
            onChanged: () => load(), extra: { period: "turnover", opening: "false",
              exclude_corr_account_id: anomalies.reformation_ids, ...a.drill } }) }, "проводки")]
          : a.operation_ids.map((id, i) => el("button", { type: "button", class: "link", onclick: () => showOperation(id) },
            `№ ${a.operation_numbers[i]}`));
        return el("tr", { "data-kind": a.kind }, el("td", {}, titles[a.kind]), el("td", {}, a.title),
          el("td", {}, a.detail), el("td", { class: "num" }, money(a.amount)), el("td", { class: "anomaly-open" }, ...open));
      }))));
  }

  function editThresholds() {
    const fields = anomalies.settings.map((t) => ({ name: t.key, label: t.title, type: "number", required: true,
      hint: `Стандартно: ${t.default.toLocaleString("ru-RU")}` }));
    openForm({
      title: "Пороги аномалий", fields,
      values: Object.fromEntries(anomalies.settings.map((t) => [t.key, t.value])),
      onSubmit: async (values) => {
        const body = Object.fromEntries(Object.entries(values).map(([k, v]) => [k, Number(v)]));
        if (Object.values(body).some((v) => !Number.isInteger(v) || v < 0)) throw new Error("Нужны целые числа не меньше нуля");
        await api.put(`/api/organizations/${org.id}/anomaly-settings`, body);
        toast("Пороги сохранены");
        load();
      },
    });
  }

  // расшифровка расходов: только статьи разделов расходов, без ввода остатков и реформации (как в ОПиУ)
  function costDrill(title, extra) {
    openDrill({ org, ref, filters, title, onChanged: () => load(),
      extra: { period: "turnover", opening: "false", pl_section: costs.sections.map((s) => s.key),
        exclude_corr_account_id: costs.reformation_ids, ...extra } });
  }

  // пустой график — надпись вместо осей с нулями
  function empty(canvas, isEmpty) {
    const box = canvas.parentElement;
    box.querySelector(".dash-empty")?.remove();
    canvas.hidden = isEmpty;
    if (isEmpty) box.append(el("p", { class: "muted dash-empty" }, "Расходов за период нет."));
    return isEmpty;
  }

  function hbar(canvas, items, color, onPick) {
    if (empty(canvas, !items.length)) return null;
    return new window.Chart(canvas, {
      type: "bar",
      data: { labels: items.map((i) => i.title), datasets: [{ label: "Расходы", data: items.map((i) => num(i.amount)),
        backgroundColor: color, maxBarThickness: 28 }] },
      options: {
        indexAxis: "y", maintainAspectRatio: false,
        scales: { x: { ticks: { callback: (v) => short(v) } },
          y: { ticks: { callback(v) { const t = this.getLabelForValue(v); return t.length > 28 ? `${t.slice(0, 27)}…` : t; } } } },
        plugins: { legend: { display: false }, tooltip: { callbacks: { label: (c) => {
          const share = num(costs.total) ? ` (${Math.round((c.parsed.x / num(costs.total)) * 100)} %)` : "";
          return `${money(c.parsed.x)}${share}`;
        } } } },
        onClick: (_e, picked) => { if (picked.length) onPick(items[picked[0].index]); },
      },
    });
  }

  function renderCosts() {
    if (!costs) return;
    const last = costs.months[costs.months.length - 1];
    const prev = costs.months[costs.months.length - 2];
    const change = prev && num(prev.total) ? Math.round(((num(last.total) - num(prev.total)) / num(prev.total)) * 100) : null;
    const planned = costs.budget.reduce((a, b) => a + num(b.plan), 0);
    const spent = costs.budget.reduce((a, b) => a + num(b.fact), 0);
    costCards.replaceChildren(
      card("Расходы за период", money(costs.total)),
      card(`Расходы, ${monthTitle(last.month)}`, money(last.total), change != null && change > 0 ? "bad" : "",
        change == null ? "" : `К предыдущему месяцу: ${change > 0 ? "+" : ""}${change} %`),
      card("Изменение к прошлому месяцу", change == null ? "—" : `${change > 0 ? "+" : ""}${change} %`,
        change == null ? "" : change > 0 ? "bad" : "good"),
      card("Бюджет расходов исполнен", planned ? `${Math.round((spent / planned) * 100)} %` : "нет плана",
        planned && spent > planned ? "bad" : "", "По статьям из таблицы «Исполнение бюджета расходов»"),
    );

    if (!empty(costCanvas, !costs.months.some((m) => num(m.total)))) charts.push(new window.Chart(costCanvas, {
      type: "bar",
      data: {
        labels: costs.months.map((m) => monthTitle(m.month)),
        datasets: costs.sections.map((s, i) => ({ label: s.title, data: costs.months.map((m) => num(m[s.key])),
          backgroundColor: SECTION_COLORS[i % SECTION_COLORS.length], stack: "costs" })),
      },
      options: {
        maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
        scales: { x: { stacked: true }, y: { stacked: true, ticks: { callback: (v) => short(v) } } },
        plugins: { tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${money(c.parsed.y)}`,
          footer: (items) => `Итого: ${money(costs.months[items[0].dataIndex].total)}` } } },
        onClick: (_e, picked) => {
          if (!picked.length) return;
          const m = costs.months[picked[0].index];
          const s = costs.sections[picked[0].datasetIndex];
          const [y, mo] = m.month.split("-").map(Number);
          costDrill(`${s.title.toLowerCase()}, ${monthTitle(m.month)}`, { date_from: isoDate(new Date(y, mo - 1, 1)),
            date_to: isoDate(new Date(y, mo, 0)), pl_section: [s.key] });
        },
      },
    }));

    charts.push(hbar(topCanvas, costs.top, COLORS.outflow, (item) => {
      if (item.key === "other") { toast("Остальные статьи — в отчёте ОПиУ"); return; }
      costDrill(item.title, { a: item.key });
    }));
    charts.push(hbar(cfoCanvas, costs.by_cfo, COLORS.balance, (item) => {
      // «своё» у ЦФО — только его собственные проводки, иначе — вся ветка подчинённого
      const extra = item.ref_id == null ? { a: "cfo:none" }
        : item.ref_id === costs.cfo_root ? { a: `cfo:${item.ref_id}` } : { cfo_id: item.ref_id };
      costDrill(`расходы, ${item.title}`, extra);
    }));
    charts = charts.filter(Boolean);

    budgetBox.replaceChildren(costs.budget.length
      ? el("table", { class: "recon" },
        el("thead", {}, el("tr", {}, el("th", {}, "Статья"), el("th", { class: "num" }, "План"),
          el("th", { class: "num" }, "Факт"), el("th", { class: "num" }, "Исполнено"))),
        el("tbody", {}, ...costs.budget.map((b) => el("tr", { class: "clickable-row", title: "Проводки по статье",
          onclick: () => costDrill(b.title, { a: `pl_item:${b.article_id}` }) },
        el("td", {}, b.title), el("td", { class: "num" }, money(b.plan)), el("td", { class: "num" }, money(b.fact)),
        b.pct == null ? el("td", { class: "num muted" }, "без плана")
          : el("td", { class: `num${num(b.fact) > num(b.plan) ? " over-budget" : ""}` }, pct(b.pct))))))
      : el("p", { class: "muted" }, "Нет утверждённого бюджета расходов на этот период."));
  }

  async function load() {
    if (!filters.valid()) return;
    try {
      const query = filters.params();
      [data, costs, anomalies] = await Promise.all([
        api.get(`/api/organizations/${org.id}/dashboard/money?${query}`),
        api.get(`/api/organizations/${org.id}/dashboard/costs?${query}`),
        api.get(`/api/organizations/${org.id}/dashboard/anomalies?${query}`),
      ]);
      render();
    } catch (err) {
      toast(err.message, "error");
    }
  }
  await load();
}

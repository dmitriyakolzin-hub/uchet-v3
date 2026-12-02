// Распределения в «Закрытии периода» (docs/TZ.md, раздел 35, «Детали 27.3»): страховые по доле ФОТ,
// эквайринг по выручке точек, фонд отпускных — процентом от ФОТ.
import { api } from "./api.js";
import { money, parseNumber } from "./format.js";
import { articleIndex } from "./articles.js";
import { el, openForm, toast } from "./ui.js";

const METHODS = [["share", "Сумма по доле базы (страховые, эквайринг)"], ["percent", "Процент от базы (фонд отпускных)"]];

export function allocationsBlock({ box, getOrg, getPeriod, act, showOperation }) {
  let refs = null;

  async function references() {
    const org = getOrg();
    if (refs?.orgId === org.id) return refs;
    const [accounts, articles, counterparties] = await Promise.all([
      api.get("/api/accounts"), api.get(`/api/organizations/${org.id}/articles`),
      api.get(`/api/organizations/${org.id}/counterparties`),
    ]);
    const index = articleIndex(articles);
    const parents = new Set(accounts.map((a) => a.parent_id).filter(Boolean));
    const pl = articles.filter((a) => a.is_pl && a.is_active);
    refs = {
      orgId: org.id,
      accounts: accounts.filter((a) => a.is_active && !parents.has(a.id)).sort((a, b) => a.code.localeCompare(b.code, "ru", { numeric: true })),
      accountCode: new Map(accounts.map((a) => [a.id, a.code])),
      plArticles: pl.sort((a, b) => (index.label.get(a.id) ?? "").localeCompare(index.label.get(b.id) ?? "", "ru", { numeric: true })).map((a) => [String(a.id), index.label.get(a.id) ?? a.name]),
      leafPl: index.leaves.filter((a) => a.is_pl && a.is_active).map((a) => [String(a.id), index.label.get(a.id) ?? a.name]),
      articleLabel: index.label,
      counterparties: counterparties.filter((c) => c.is_active).map((c) => [String(c.id), c.name]),
    };
    return refs;
  }

  async function editRule(rule) {
    const r = await references();
    const accountOptions = r.accounts.map((a) => [String(a.id), `${a.code} ${a.name}`]);
    openForm({
      title: rule ? `Правило: ${rule.name}` : "Новое правило распределения",
      fields: [
        { name: "name", label: "Название", required: true, placeholder: "например, Страховые взносы по ФОТ" },
        { name: "method", label: "Как распределять", type: "select", options: METHODS },
        { name: "percent", label: "Процент (для «процент от базы»)", placeholder: "например, 6,6667 (= 0,8 / 12)" },
        { name: "base1", label: "База: статья ОПиУ (с подстатьями)", type: "select", required: true,
          options: [["", "— выберите —"], ...r.plArticles],
          hint: "Доля ЦФО = его оборот по этой статье за месяц. ФОТ — статья оплаты труда, эквайринг — выручка." },
        { name: "base2", label: "База: ещё статья (необязательно)", type: "select", options: [["", "—"], ...r.plArticles],
          hint: "Например, скидки вместе с выручкой — тогда база — выручка со скидками." },
        { name: "article_id", label: "Статья проводки", type: "select", required: true, options: [["", "— выберите —"], ...r.leafPl] },
        { name: "debit_account_id", label: "Счёт дебета", type: "select",
          options: [["", "— как у базы (20 / 26 / 44, где был ФОТ) —"], ...accountOptions],
          hint: "Для выручки как базы выберите счёт затрат, например 44." },
        { name: "credit_account_id", label: "Счёт кредита", type: "select", required: true,
          options: [["", "— выберите —"], ...accountOptions], hint: "Страховые — 69, отпускные — 96, эквайринг — 62.01 или 76." },
        { name: "credit_counterparty_id", label: "Контрагент на счёте кредита (если на счёте ведётся)", type: "select",
          options: [["", "—"], ...r.counterparties] },
        { name: "is_active", label: "Действует", type: "checkbox" },
      ],
      values: rule ? {
        ...rule, percent: rule.percent ? String(Number(rule.percent)).replace(".", ",") : "",
        base1: String(rule.base_article_ids[0] ?? ""), base2: String(rule.base_article_ids[1] ?? ""),
        article_id: String(rule.article_id), debit_account_id: rule.debit_account_id ? String(rule.debit_account_id) : "",
        credit_account_id: String(rule.credit_account_id),
        credit_counterparty_id: rule.credit_counterparty_id ? String(rule.credit_counterparty_id) : "",
      } : { method: "share", is_active: true },
      onSubmit: async (v) => {
        const body = {
          name: v.name, method: v.method, percent: v.method === "percent" ? parseNumber(v.percent) : null,
          base_article_ids: [v.base1, v.base2].filter(Boolean).map(Number), article_id: Number(v.article_id) || null,
          debit_account_id: v.debit_account_id ? Number(v.debit_account_id) : null,
          credit_account_id: Number(v.credit_account_id) || null,
          credit_counterparty_id: v.credit_counterparty_id ? Number(v.credit_counterparty_id) : null, is_active: v.is_active,
        };
        if (rule) await api.put(`/api/allocation-rules/${rule.id}`, body);
        else await api.post(`/api/organizations/${getOrg().id}/allocation-rules`, body);
        toast("Правило сохранено");
        await load();
      },
    });
  }

  function partsTable(parts) {
    if (!parts.length) return el("p", { class: "muted" }, "База за этот месяц пустая.");
    return el("table", { class: "recon versions assets" },
      el("thead", {}, el("tr", {}, ...["ЦФО", "Счёт", "База", "Сумма"].map((t) => el("th", {}, t)))),
      el("tbody", {}, ...parts.map((p) => el("tr", {}, el("td", {}, p.cfo_name), el("td", {}, p.account_code),
        el("td", { class: "num" }, money(p.base)), el("td", { class: "num" }, Number(p.amount) ? money(p.amount) : "")))));
  }

  function runForm(rule, row) {
    const period = getPeriod();
    const base = { rule_id: rule.id, legal_entity_id: row.legal_entity_id, ...period };
    const previewBox = el("div");
    const share = rule.method === "share";
    const showPreview = async (form) => {
      const total = share ? parseNumber(form?.elements.total.value) : null;
      try {
        previewBox.replaceChildren(partsTable(await api.post("/api/allocations/preview", { ...base, total })));
      } catch (err) {
        previewBox.replaceChildren(el("p", { class: "error" }, err.message));
      }
    };
    const dialog = openForm({
      title: `${rule.name}: ${row.legal_entity_name}`,
      fields: share ? [{ name: "total", label: "Сумма к распределению, ₽", required: true,
        hint: "Например, начисленные страховые взносы юрлица за месяц или комиссия эквайринга." }] : [],
      values: { total: row.done ? String(row.done).replace(".", ",") : "" },
      extra: el("div", {},
        share ? el("button", { type: "button", class: "secondary", onclick: (e) => showPreview(e.target.form) }, "Показать раскладку") : null,
        previewBox),
      submitText: row.done ? "Распределить заново" : "Распределить",
      onSubmit: async (v) => {
        const done = await api.post("/api/allocations", { ...base, total: share ? parseNumber(v.total) : null });
        toast(`Распределено: ${money(done.amount)} ₽, операция № ${done.operation_numbers.join(", ")}`);
        await load();
      },
    });
    if (!share) showPreview(dialog.querySelector("form"));
  }

  function render(rules, rows) {
    const byId = new Map(rules.map((r) => [r.id, r]));
    const code = (id) => (id ? refs?.accountCode.get(id) ?? "" : "как у базы");
    box.replaceChildren(
      el("div", { class: "page-head section" }, el("h2", {}, "Распределения"),
        el("button", { type: "button", class: "secondary", onclick: () => editRule(null) }, "+ Правило")),
      el("p", { class: "muted" }, "Сумма за месяц раскладывается по ЦФО пропорционально базе — обороту по статьям ОПиУ "
        + "(ФОТ, выручка); «процент от базы» начисляет процент от базы каждого ЦФО. Операция — последним днём месяца, "
        + "повтор заменяет прежнее распределение."),
      rows.length
        ? el("table", { class: "recon versions assets" },
          el("thead", {}, el("tr", {}, ...["Правило", "Юрлицо", "База месяца", "По правилу", "Распределено", ""].map((t) => el("th", {}, t)))),
          el("tbody", {}, ...rows.map((row) => {
            const rule = byId.get(row.rule_id);
            return el("tr", {},
              el("td", {}, rule?.name ?? ""), el("td", {}, row.legal_entity_name), el("td", { class: "num" }, money(row.base)),
              el("td", { class: "num" }, row.expected === null ? "вводится" : money(row.expected)),
              el("td", {}, row.done === null ? el("span", { class: "status status-draft" }, "нет")
                : el("span", {}, money(row.done), " ", ...row.operation_ids.map((id, i) => el("button", {
                  type: "button", class: "link", onclick: () => showOperation(id) }, `№ ${row.operation_numbers[i]}`)))),
              el("td", { class: "actions" },
                el("button", { type: "button", class: "link", onclick: () => runForm(rule, row) },
                  row.done === null ? "Распределить…" : "Заново…"),
                row.done === null ? null : el("button", { type: "button", class: "link danger", onclick: () => {
                  if (!confirm("Удалить операции распределения за месяц?")) return;
                  const p = getPeriod();
                  act(api.delete(`/api/allocations?rule_id=${row.rule_id}&legal_entity_id=${row.legal_entity_id}&year=${p.year}&month=${p.month}`),
                    "Распределение отменено");
                } }, "Отменить")));
          })))
        : el("p", { class: "muted" }, rules.length ? "За этот месяц базы по правилам нет." : "Правил пока нет — добавьте «+ Правило»."),
      rules.length
        ? el("details", {}, el("summary", {}, `Правила (${rules.length})`),
          el("table", { class: "recon versions assets" },
            el("thead", {}, el("tr", {}, ...["Название", "Как", "База", "Статья", "Дт — Кт", ""].map((t) => el("th", {}, t)))),
            el("tbody", {}, ...rules.map((rule) => el("tr", { class: rule.is_active ? "" : "muted" },
              el("td", {}, rule.name + (rule.is_active ? "" : " (архив)")),
              el("td", {}, rule.method === "share" ? "по доле" : `${Number(rule.percent).toLocaleString("ru-RU")} %`),
              el("td", {}, rule.base_article_ids.map((id) => refs?.articleLabel.get(id) ?? id).join(" + ")),
              el("td", {}, refs?.articleLabel.get(rule.article_id) ?? ""),
              el("td", {}, `${code(rule.debit_account_id)} — ${code(rule.credit_account_id)}`),
              el("td", { class: "actions" },
                el("button", { type: "button", class: "link", onclick: () => editRule(rule) }, "Изменить"),
                el("button", { type: "button", class: "link danger", onclick: () => {
                  if (confirm(`Удалить правило «${rule.name}»?`)) act(api.delete(`/api/allocation-rules/${rule.id}`), "Правило удалено");
                } }, "Удалить")))))))
        : null,
    );
  }

  async function load() {
    const org = getOrg();
    const p = getPeriod();
    const [rules, rows] = await Promise.all([
      api.get(`/api/organizations/${org.id}/allocation-rules`),
      api.get(`/api/organizations/${org.id}/allocations?year=${p.year}&month=${p.month}`),
      references(),
    ]);
    render(rules, rows);
  }

  return { load };
}

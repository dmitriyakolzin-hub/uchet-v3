// «Загрузить сводку…» на вкладке «Кредиты и лизинг» (docs/TZ.md, раздел 39, «Детали 31.1»): сводка обязательств
// из Excel → договоры, оплаты из журнала по договорам, графики «факт + прогноз до конца договора».
import { api } from "./api.js";
import { date, money } from "./format.js";
import { el, toast } from "./ui.js";

const KINDS = { loan: "Кредит / займ", leasing: "Лизинг" };
const WHAT = { draw: "получение", principal: "погашение", interest: "проценты" };

function recall(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}
function remember(key, value) {
  try { localStorage.setItem(key, value); } catch { /* не страшно */ }
}

export function pickDebtSummary(org, refs, onDone) {
  const input = el("input", { type: "file", accept: ".xlsx", hidden: true });
  input.addEventListener("change", () => {
    if (input.files[0]) openDebtSummary(org, refs, input.files[0], onDone);
    input.remove();
  });
  document.body.append(input);
  input.click();
}

async function openDebtSummary(org, refs, file, onDone) {
  let parsed;
  try {
    parsed = await api.upload(`/api/organizations/${org.id}/debt-summary/parse`, file);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const entityKey = `debtsummary.entity:${org.id}`;
  const entitySelect = el("select", { "aria-label": "Юрлицо" },
    ...refs.entities.map((e) => el("option", { value: e.id, selected: String(e.id) === recall(entityKey) }, e.short_name || e.full_name)));
  const firstYear = parsed.rows.map((r) => r.as_of.slice(0, 4)).sort()[0];
  const fromInput = el("input", { type: "date", value: `${firstYear}-01-01`, "aria-label": "Оплаты с" });
  const stamp = el("input", { type: "checkbox", checked: true });
  const parties = {};
  const assignments = {};
  const selected = new Set(parsed.rows.map((r) => r.key));
  const status = el("p", { class: "muted summary-status" }, "Сопоставляю…");
  const partiesBox = el("div");
  const rowsBox = el("div");
  const unmatchedBox = el("div");
  const output = el("div");
  const apply = el("button", { type: "button" }, "Создать графики");
  const close = el("button", { type: "button", class: "secondary" }, "Закрыть");
  const body = () => ({ legal_entity_id: Number(entitySelect.value), date_from: fromInput.value, rows: parsed.rows,
    parties, assignments });

  async function match() {
    status.textContent = "Сопоставляю…";
    let m;
    try {
      m = await api.post(`/api/organizations/${org.id}/debt-summary/match`, body());
    } catch (err) {
      status.textContent = err.message;
      return;
    }
    const found = m.rows.reduce((s, r) => s + r.payments, 0);
    status.textContent = `Договоров: ${m.rows.length}, оплат по ним: ${found}, не распознано: ${m.unmatched.length}.`;
    renderParties(m);
    renderRows(m);
    renderUnmatched(m);
  }

  function renderParties(m) {
    partiesBox.replaceChildren(el("h3", {}, "Контрагенты"),
      el("table", { class: "plain list-import" },
        el("thead", {}, el("tr", {}, el("th", {}, "В сводке"), el("th", {}, "В справочнике"))),
        el("tbody", {}, ...m.parties.map((p) => {
          const known = new Set(p.candidates.map((c) => c.id));
          const select = el("select", { "aria-label": `Контрагент для «${p.name}»` },
            el("option", { value: "" }, "— завести нового —"),
            ...p.candidates.map((c) => el("option", { value: c.id }, `${c.name} (${Math.round(c.score * 100)} %)`)),
            ...refs.counterparties.filter((c) => !known.has(c.id)).map((c) => el("option", { value: c.id }, c.name)));
          select.value = p.counterparty_id ?? "";
          select.addEventListener("change", () => { parties[p.key] = select.value ? Number(select.value) : null; match(); });
          return el("tr", { class: p.counterparty_id ? "" : "warn" }, el("td", {}, p.name),
            el("td", {}, select, p.auto ? el("span", { class: "muted" }, " найден") : ""));
        }))));
  }

  function renderRows(m) {
    const all = el("input", { type: "checkbox", checked: selected.size === m.rows.length, "aria-label": "Все договоры" });
    all.addEventListener("change", () => {
      for (const r of m.rows) all.checked ? selected.add(r.key) : selected.delete(r.key);
      renderRows(m);
    });
    rowsBox.replaceChildren(el("h3", {}, "Договоры"),
      el("div", { class: "sheet-scroll", style: "max-height: 45vh" },
        el("table", { class: "recon versions" },
          el("thead", {}, el("tr", {}, el("th", {}, all), ...["Вид", "Контрагент", "№ договора", "Остаток по сводке", "Оплаты с начала",
            "Долг сейчас", "Платёж в месяц", "Прогноз", "Замечания"].map((t) => el("th", {}, t)))),
          el("tbody", {}, ...m.rows.map((r) => {
            const box = el("input", { type: "checkbox", checked: selected.has(r.key), "aria-label": `Договор ${r.number}` });
            box.addEventListener("change", () => (box.checked ? selected.add(r.key) : selected.delete(r.key)));
            const months = Object.entries(r.fact_by_month).sort().map(([k, v]) => `${k}: ${money(v)}`).join("\n");
            const last = r.forecast.at(-1);
            const regular = r.regular ? money(r.regular) : "—";
            const fact = r.fact_regular && r.fact_regular !== r.regular ? ` (по оплатам ${money(r.fact_regular)})` : "";
            return el("tr", { class: r.warnings.length ? "warn" : "" },
              el("td", {}, box), el("td", {}, KINDS[r.kind]), el("td", {}, r.party),
              el("td", {}, r.number, r.contract_date ? ` от ${date(r.contract_date)}` : "",
                r.contract_id ? "" : el("span", { class: "muted" }, " (новый)")),
              el("td", { class: "num" }, money(r.balance), el("br"), el("small", { class: "muted" }, `на ${date(r.as_of)}`)),
              el("td", { class: "num", title: months }, r.payments ? `${r.payments} шт., ${money(r.paid)}` : "нет"),
              el("td", { class: "num" }, money(r.remaining)),
              el("td", { class: "num" }, regular, fact),
              el("td", {}, r.forecast.length ? `${r.forecast.length} мес., до ${date(last.pay_date)}` : "—",
                r.rate_source ? el("br") : "", r.rate_source ? el("small", { class: "muted" }, r.rate_source) : ""),
              el("td", {}, r.warnings.join("; ")));
          })))));
  }

  function renderUnmatched(m) {
    if (!m.unmatched.length) {
      unmatchedBox.replaceChildren();
      return;
    }
    const byParty = new Map();
    for (const r of m.rows) {
      if (!byParty.has(r.party_key)) byParty.set(r.party_key, []);
      byParty.get(r.party_key).push(r);
    }
    unmatchedBox.replaceChildren(el("h3", {}, `Не распознаны: ${m.unmatched.length}`),
      el("p", { class: "muted" }, "Оплаты контрагентам из сводки, которые не удалось отнести к договору. Выберите договор "
        + "или «не относится» — и списки пересчитаются."),
      el("div", { class: "sheet-scroll", style: "max-height: 35vh" },
        el("table", { class: "plain list-import" },
          el("thead", {}, el("tr", {}, ...["Дата", "№", "Сумма", "Что", "Назначение", "Почему", "Договор"].map((t) => el("th", {}, t)))),
          el("tbody", {}, ...m.unmatched.map((p) => {
            const select = el("select", { "aria-label": `Договор для операции ${p.op_number}` },
              el("option", { value: "?" }, "— выберите —"), el("option", { value: "" }, "не относится"),
              ...(byParty.get(p.party_key) ?? []).map((r) => el("option", { value: r.key }, `№ ${r.number}`)));
            select.value = p.posting_id in assignments ? assignments[p.posting_id] : "?";
            select.addEventListener("change", () => {
              if (select.value === "?") delete assignments[p.posting_id];
              else assignments[p.posting_id] = select.value;
              match();
            });
            return el("tr", {}, el("td", {}, date(p.op_date)), el("td", {}, String(p.op_number)),
              el("td", { class: "num" }, money(p.amount)), el("td", {}, WHAT[p.what]),
              el("td", {}, p.description), el("td", { class: "muted" }, p.reason), el("td", {}, select));
          })))));
  }

  const dialog = el("dialog", { class: "dialog wide" }, el("h2", {}, "Сводка кредитов и лизинга"),
    parsed.warnings.length ? el("ul", { class: "error" }, ...parsed.warnings.map((w) => el("li", {}, w))) : "",
    el("div", { class: "filters" }, el("label", {}, "Юрлицо ", entitySelect), el("label", {}, "Оплаты с ", fromInput)),
    el("p", { class: "muted" }, "Оплаты — операции юрлица по деньгам с контрагентом договора (черновики и проведённые). "
      + "К договору относятся: по договору в операции, по номеру или дате договора в назначении платежа, иначе — если у "
      + "контрагента в сводке один договор. Прогноз — от остатка на дату сводки за вычетом оплат после неё: лизинг — платёж "
      + "в месяц, в месяц окончания — всё, что осталось; кредит — погашение в месяц и проценты от остатка, без ежемесячного "
      + "погашения — весь долг в дату окончания."),
    status, partiesBox, rowsBox, unmatchedBox,
    el("label", { class: "inline" }, stamp, " Записать договор в операции оплат (где договор не указан)"),
    output, el("div", { class: "form-actions" }, close, apply));
  document.body.append(dialog);
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.remove());
  entitySelect.addEventListener("change", () => { remember(entityKey, entitySelect.value); match(); });
  fromInput.addEventListener("change", match);
  apply.addEventListener("click", async () => {
    if (!selected.size) { toast("Отметьте хотя бы один договор", "error"); return; }
    apply.disabled = true;
    try {
      const r = await api.post(`/api/organizations/${org.id}/debt-summary/apply`,
        { ...body(), selected: [...selected], stamp: stamp.checked });
      output.replaceChildren(el("p", {}, el("b", {}, `Графиков создано: ${r.created}, обновлено: ${r.updated}`),
        `. Договоров заведено: ${r.contracts}, контрагентов: ${r.counterparties}, договор записан в операций: ${r.stamped}.`),
      r.errors.length ? el("ul", { class: "error" }, ...r.errors.map((e) => el("li", {}, e))) : "");
      toast(`Графиков создано: ${r.created}, обновлено: ${r.updated}`);
      await onDone();
      await match();
    } catch (err) {
      output.replaceChildren(el("p", { class: "error" }, err.message));
    } finally {
      apply.disabled = false;
    }
  });
  dialog.showModal();
  await match();
}

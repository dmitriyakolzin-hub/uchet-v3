// Вкладка «Залоги» на странице «Имущество» (docs/TZ.md, раздел 38, «Детали 30.1»): залогодержатель, договор залога,
// сумма обязательства, статус; сколько имущества в залоге и на какую сумму. Имущество в залог ставится в реестре
// (карточка или «Изменить выбранные» → «Залог»).
import { api } from "../api.js";
import { date as ruDate, money, parseNumber } from "../format.js";
import { el, instruction, openForm, toast } from "../ui.js";

const STATUSES = [["active", "Действует"], ["proposed", "Предложено"], ["closed", "Снят"]];

/** box — контейнер вкладки; ctx: { org, canEdit, showItems(pledgeId), changed() — обновить списки реестра } */
export function assetPledgesTab(box, ctx) {
  const listBox = el("div");
  const actions = el("div", { class: "filters" });

  async function form(pledge) {
    const o = `/api/organizations/${ctx.org().id}`;
    let counterparties;
    let entities;
    try {
      [counterparties, entities] = await Promise.all([api.get(`${o}/counterparties`), api.get(`${o}/legal-entities`)]);
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const opts = (items, label, empty) => [["", empty], ...items.map((i) => [String(i.id), label(i)])];
    openForm({
      title: pledge ? "Залог" : "Новый залог",
      fields: [
        { name: "counterparty_id", label: "Залогодержатель (банк)", type: "select", required: true,
          options: opts(counterparties.filter((c) => c.is_active || c.id === pledge?.counterparty_id), (c) => c.name, "— выберите —"),
          hint: "Банка нет в списке — заведите его в «Справочниках» → «Контрагенты»" },
        { name: "legal_entity_id", label: "Залогодатель (юрлицо)", type: "select", options: opts(entities, (e) => e.short_name, "— не указано —") },
        { name: "number", label: "Договор залога №" },
        { name: "pledge_date", label: "Дата договора", type: "date" },
        { name: "amount", label: "Сумма обязательства (кредита), ₽", placeholder: "0,00" },
        { name: "status", label: "Статус", type: "select", options: STATUSES },
        { name: "closed_on", label: "Дата снятия залога", type: "date", hint: "Для статуса «Снят»" },
        { name: "note", label: "Примечание", type: "textarea" },
      ],
      values: pledge ? { ...Object.fromEntries(Object.entries(pledge).map(([k, v]) => [k, v === null ? "" : String(v)])),
        amount: pledge.amount ? money(pledge.amount) : "" } : { status: "active" },
      submitText: "Сохранить",
      onSubmit: async (v) => {
        const body = { counterparty_id: Number(v.counterparty_id), legal_entity_id: v.legal_entity_id ? Number(v.legal_entity_id) : null,
          number: v.number ?? "", pledge_date: v.pledge_date || null, amount: v.amount ? parseNumber(v.amount) : null,
          status: v.status, closed_on: v.status === "closed" ? v.closed_on || null : null, note: v.note ?? "" };
        if (pledge) await api.put(`/api/asset-pledges/${pledge.id}`, body);
        else await api.post(`${o}/asset-pledges`, body);
        toast("Сохранено");
        await ctx.changed();
        await load();
      },
    });
  }

  async function load() {
    const org = ctx.org();
    actions.replaceChildren(ctx.canEdit() ? el("button", { type: "button", onclick: () => form(null) }, "+ Залог") : "");
    let rows;
    try {
      rows = await api.get(`/api/organizations/${org.id}/asset-pledges`);
    } catch (err) {
      listBox.replaceChildren(el("p", { class: "error" }, err.message));
      return;
    }
    if (!rows.length) {
      listBox.replaceChildren(el("p", { class: "muted" }, "Залогов пока нет."));
      return;
    }
    listBox.replaceChildren(el("table", { class: "recon pledges" },
      el("thead", {}, el("tr", {}, ...["Залогодержатель", "Договор", "Залогодатель", "Сумма обязательства", "Статус",
        "Имущество", "Стоимость имущества", ""].map((t) => el("th", {}, t)))),
      el("tbody", {}, ...rows.map((p) => el("tr", {},
        el("td", {}, p.counterparty_name),
        el("td", {}, `${p.number ? `№ ${p.number}` : "без номера"}${p.pledge_date ? ` от ${ruDate(p.pledge_date)}` : ""}`,
          p.note ? el("div", { class: "muted small" }, p.note) : ""),
        el("td", {}, p.legal_entity_name),
        el("td", { class: "num" }, p.amount ? money(p.amount) : ""),
        el("td", {}, p.status_title + (p.closed_on ? ` ${ruDate(p.closed_on)}` : "")),
        el("td", { class: "num" }, p.items ? `${p.items} карт.${p.quantity > p.items ? `, ${p.quantity} шт.` : ""}` : "—"),
        el("td", { class: "num" }, money(p.value), p.without_price ? el("div", { class: "muted small" }, `без цены: ${p.without_price}`) : ""),
        el("td", {},
          el("button", { type: "button", class: "link", onclick: () => ctx.showItems(p.id) }, "Имущество"),
          el("button", { type: "button", class: "link", onclick: () => api.download(
            `/api/organizations/${org.id}/asset-items.xlsx?pledge_id=${p.id}`, `залог_${p.number || p.id}.xlsx`)
            .catch((err) => toast(err.message, "error")) }, "Excel"),
          ctx.canEdit() ? el("button", { type: "button", class: "link", onclick: () => form(p) }, "Изменить") : "",
          ctx.canEdit() && !p.items ? el("button", { type: "button", class: "link danger", "aria-label": `Удалить залог ${p.number}`,
            onclick: async () => {
              if (!confirm("Удалить залог?")) return;
              try { await api.delete(`/api/asset-pledges/${p.id}`); await ctx.changed(); await load(); } catch (err) { toast(err.message, "error"); }
            } }, "×") : ""))))));
  }

  return { show: async () => {
    box.replaceChildren(
      instruction("Залог — договор с банком, по которому имущество заложено. Заведите залог здесь, затем в реестре отметьте "
        + "заложенное имущество: в карточке поле «Залог» или «Изменить выбранные» → «Залог». «Имущество» показывает реестр "
        + "по залогу, «Excel» — список для банка. Снятый залог отметьте статусом «Снят» — история сохранится."),
      actions, listBox);
    await load();
  } };
}

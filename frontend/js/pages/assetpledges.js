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

  // отметить имущество по списку номеров из файла (docs/TZ.md, «Детали 34.2»)
  const listInput = el("input", { type: "file", accept: ".txt,.csv,.xlsx", hidden: true, "aria-label": "Файл номеров залога" });
  let listPledge = null;
  listInput.addEventListener("change", async () => {
    const file = listInput.files[0];
    listInput.value = "";
    if (!file || !listPledge) return;
    const pledge = listPledge;
    let r;
    try {
      r = await api.upload(`/api/asset-pledges/${pledge.id}/match?dry_run=true`, file);
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const STATE = { will: "будет отмечено", already: "уже в этом залоге", other: "в другом залоге — перенесём", disposed: "выбыло — не меняем" };
    const dialog = el("dialog", { class: "dialog wide" },
      el("h2", {}, `Залог: ${pledge.counterparty_name}${pledge.number ? `, № ${pledge.number}` : ""}`),
      el("ul", {},
        el("li", {}, `Номеров в файле: ${r.numbers}`),
        el("li", {}, `Найдено в реестре: ${r.items.length}, будет отмечено: ${r.marked}`),
        r.missing.length ? el("li", { class: "error" }, `Не найдено в реестре: ${r.missing.length}`) : "",
        r.in_pledge_not_in_file ? el("li", {}, `В этом залоге, но нет в списке: ${r.in_pledge_not_in_file} (не меняются)`) : ""),
      r.missing.length ? el("details", { open: true }, el("summary", {}, "Не найдены"),
        el("p", { class: "small" }, r.missing.join(", "))) : "",
      el("div", { class: "table-scroll" }, el("table", { class: "recon" },
        el("thead", {}, el("tr", {}, ...["Номер в файле", "Инв. №", "Наименование", "Что будет"].map((t) => el("th", {}, t)))),
        el("tbody", {}, ...r.items.map((i) => el("tr", { class: i.status === "will" || i.status === "other" ? "" : "muted" },
          el("td", {}, i.file_number), el("td", {}, i.number), el("td", {}, i.name),
          el("td", {}, STATE[i.status] + (i.other_pledge ? ` (${i.other_pledge})` : ""))))))),
      el("div", { class: "form-actions" },
        r.marked ? el("button", { type: "button", onclick: async () => {
          try {
            const done = await api.upload(`/api/asset-pledges/${pledge.id}/match?dry_run=false`, file);
            toast(`Отмечено в залоге: ${done.marked}`);
            dialog.close();
            await ctx.changed();
            await load();
          } catch (err) { toast(err.message, "error"); }
        } }, `Отметить ${r.marked}`) : "",
        el("button", { type: "button", class: "secondary", onclick: () => dialog.close() }, r.marked ? "Отмена" : "Закрыть")));
    document.body.append(dialog);
    dialog.addEventListener("close", () => dialog.remove());
    dialog.showModal();
  });
  function pickList(pledge) {
    listPledge = pledge;
    listInput.click();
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
          ctx.canEdit() && p.status !== "closed" ? el("button", { type: "button", class: "link", "aria-label": `Отметить по списку: ${p.counterparty_name}`,
            onclick: () => pickList(p) }, "Отметить по списку") : "",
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
        + "по залогу, «Excel» — список для банка. Снятый залог отметьте статусом «Снят» — история сохранится. "
        + "«Отметить по списку» — файл с номерами (уведомление из реестра залогов в .txt или Excel): номера вида «БП-001412» "
        + "сверяются с инв. № бухгалтерии, инвентарным № и № 1С; перед отметкой покажем, что найдено и чего нет в реестре."),
      actions, listBox, listInput);
    await load();
  } };
}

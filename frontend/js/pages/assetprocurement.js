import { api } from "../api.js";
import { el, toast } from "../ui.js";
import { assetForm as openForm, fieldAddButton } from "../assetforms.js";
import { money, parseNumber } from "../format.js";
import { loadReferences } from "./journal.js";
import { projectFields, projectValue, wireProjectFields } from "../investprojects.js";
import { conditionsButton, termsSummary } from "./assetleaseterms.js";

export const PROCUREMENT_STAGES = [
  ["draft", "Черновики"], ["ceo_review", "Решение CEO"], ["selection", "Подбор и мониторинг"],
  ["offer_review", "Утверждение варианта CEO"], ["financing", "Источники финансирования и договоры"],
  ["legal_review", "Согласование договора — ЦФУ 2.5"], ["ordered", "Заказано"], ["shipped", "Отгружено"],
  ["delivered", "Доставлено"], ["waiting", "Ожидание"], ["received", "Принято"], ["trash", "Корзина"], ["rejected", "Отказ"],
];
export const PROCUREMENT_COLUMNS = [
  ["draft", "Черновики"], ["ceo", "Решение и утверждение CEO"], ["selection", "Подбор и мониторинг"],
  ["funding", "Финансирование и согласование договора"], ["ordered", "Заказано"],
  ["delivery", "Отгружено и доставлено"], ["waiting", "Ожидание"], ["received", "Принято"], ["trash", "Корзина"], ["rejected", "Отказ"],
];
const groupedStages = {ceo:["ceo_review","offer_review"], funding:["financing","legal_review"], delivery:["shipped","delivered"]};
export const columnStages = key => groupedStages[key] || [key];
export const procurementColumn = stage => Object.keys(groupedStages).find(k => groupedStages[k].includes(stage)) || stage;
const options = (rows, label, empty = "— выберите —") => [["", empty], ...rows.map(x => [String(x.id), label(x)])];
const id = value => value ? Number(value) : null;

function leaseFields(required) {
  return [
    {name:"lease_payment", label:"Ежемесячный платёж по этой заявке, ₽", required},
    {name:"lease_months", label:"Срок лизинга, месяцев", type:"number", required},
  ];
}

function leaseNotice(r, count) {
  const check = el("input", {type:"checkbox"});
  const confirm = el("label", {class:"check", hidden:true}, check,
    " Применить новый срок и первую дату ко всем заявкам договора (" + count + ")");
  const element = el("div", {},
    el("p", {class:"muted small"}, "При сохранении обновится график договора. Оплаченные, согласованные, отправленные в банк и исправленные вручную платежи сохранятся."),
    count > 1 && el("p", {}, "Заявок в договоре — " + count + ". Срок и дата первого платежа общие. Сумма и срок поставки относятся к этой заявке."),
    confirm);
  function watch(form) {
    const {pay_date, lease_months} = form.elements;
    lease_months.min = 1;
    lease_months.max = 120;
    if (count < 2) return;
    const refresh = () => {
      check.checked = false;
      confirm.hidden = pay_date.value === r.pay_date && Number(lease_months.value) === r.lease_months;
      check.required = !confirm.hidden;
    };
    pay_date.addEventListener("input", refresh);
    lease_months.addEventListener("input", refresh);
    refresh();
  }
  return {element, watch, confirmed: () => check.checked ? count : 0};
}

export function procurementUI(ctx, reload) {
  const endpoint = r => `/api/asset-requests/${r.id}/workflow`;
  const post = async (r, action, body) => { await api.post(`${endpoint(r)}/${action}`, body); await reload(); };
  function actions(r) {
    const p = r.workflow_permissions, s = r.workflow_stage;
    const list = [["wf-details", "Предложения и договоры…"]];
    if (p.admin && r.return_stages?.length) list.push(["wf-return", "Вернуть на предыдущий этап…"]);
    if (p.cfo && !["trash","rejected"].includes(s)) list.push(["wf-planning",
      r.purchase_kind === "leasing" && r.contract_id ? "Срок поставки и условия лизинга…" : "Срок поставки и план оплат…"]);
    if (["ceo_review", "waiting", "trash", "rejected"].includes(s) && p.ceo) list.push(["wf-ceo", "Решение CEO…"]);
    if (s === "selection" && p.buyer) list.push(["wf-offer", "+ Вариант закупки…"], ["wf-submit", "Передать варианты CEO"]);
    if (s === "offer_review" && p.ceo) list.push(["wf-review", "Рассмотреть варианты…"]);
    if (s === "financing" && p.cfo) list.push(["wf-finance", "Финансирование и договор…"], ["wf-hold", "Ожидание / отказ…"]);
    if (s === "legal_review" && p.legal) list.push(["wf-legal", "Согласовать договор…"], ["wf-hold", "Вернуть договор / ожидание…"]);
    return list;
  }
  function run(r, action, defaults={}) {
    Promise.resolve(execute(r, action, defaults)).catch(e => toast(e.message, "error"));
  }
  async function execute(r, action, defaults) {
    if (action === "wf-return") return openForm({title:`Возврат заявки № ${r.number}`,fields:[
      {name:"stage",label:"Вернуть на этап",type:"select",required:true,options:PROCUREMENT_STAGES.filter(([key])=>r.return_stages.includes(key))},
      {name:"comment",label:"Причина возврата",type:"textarea",required:true}],values:{stage:defaults.stage},
      extra:el("p",{class:"muted small"},"Оплаты, договоры и файлы сохраняются. Если имущество уже принято, сначала отмените приёмку. Условия существующих оплат защищены от изменения."),
      submitText:"Вернуть заявку",onSubmit:v=>post(r,"return",v)});
    if (action === "wf-planning") {
      const data = await api.get(endpoint(r));
      const contract = data.lease_contract;
      if (contract && (contract.lease_monthly || !data.lease_request_count)) {
        const dialog = openForm({title:"Поставка по заявке № "+r.number,
          fields:[{name:"expected_on",label:"Плановый срок поставки",type:"date"}], values:r,
          extra:el("div",{},el("strong",{},r.contract_name),termsSummary(contract),
            r.lease_total_share != null ? el("p",{},"Доля стоимости по заявке — "+money(r.lease_total_share)+" ₽"):"",
            conditionsButton(contract.id,contract.lease_monthly?"Изменить условия договора…":"Задать общие условия…",
              async()=>{dialog.close();await reload();})),
          submitText:"Сохранить срок поставки",onSubmit:v=>post(r,"planning",{expected_on:v.expected_on||null})});
        return dialog;
      }
      if (data.lease_request_count) {
        const notice = leaseNotice(r, data.lease_request_count);
        const dialog = openForm({title:"Условия лизинга по заявке № " + r.number, fields:[
          {name:"expected_on",label:"Плановый срок поставки",type:"date"},
          {name:"pay_date",label:"Дата первого платежа",type:"date",required:true},
          ...leaseFields(true)], values:r,
          extra:el("div", {}, el("strong", {}, r.contract_name), notice.element,
            conditionsButton(r.contract_id,"Перевести на общие условия договора…",async()=>{dialog.close();await reload();})),
          submitText:"Сохранить условия", onSubmit:v => post(r,"planning",{
            expected_on:v.expected_on || null,
            lease:{pay_date:v.pay_date, lease_months:id(v.lease_months), lease_payment:parseNumber(v.lease_payment),
              confirmed_lease_count:notice.confirmed()}})});
        notice.watch(dialog.querySelector("form"));
        return dialog;
      }
      const plan = paymentEditor(data.payment_plan);
      return openForm({title:`Сроки и оплаты: заявка № ${r.number}`, fields:[
        {name:"expected_on",label:"Плановый срок поставки",type:"date"}],values:r,
        extra:r.price && r.purchase_kind!=="leasing" ? plan.element : el("p",{class:"muted"},
          r.purchase_kind==="leasing"?"Оплаты лизинга задаются графиком договора":"График оплат заполняется CFO при подтверждении стоимости и финансирования"),
        submitText:"Сохранить план",onSubmit:v=>post(r,"planning",{...v,expected_on:v.expected_on||null,
          payment_plan:r.purchase_kind === "leasing" || !r.price ? null : plan.value()})});
    }
    if (action === "wf-submit") return post(r, "submit-offers");
    if (action === "wf-offer") return addOffer(r);
    if (action === "wf-finance") return finance(r);
    if (action === "wf-legal") return legal(r);
    if (action === "wf-ceo") {
      const choices = [["selection", "В подбор — назначить / подтвердить ответственного"], ["waiting", "Ожидание"],
        ["trash", "Отправить в корзину"], ["rejected", "Отказ"]];
      if (["waiting", "trash", "rejected"].includes(r.workflow_stage)) choices.unshift(["resume", "Вернуть на сохранённый этап"]);
      return openForm({title: `Решение CEO: заявка № ${r.number}`, fields: [
        {name: "decision", label: "Решение", type: "select", options: choices},
        {name: "employee_id", label: "Ответственный за закупку", type: "select",
          options: options(ctx.ref().employees, x => x.full_name)},
        {name: "comment", label: "Комментарий / причина ожидания или отказа", type: "textarea"}],
        values: {decision:defaults.decision,employee_id: String(r.procurement_employee_id ?? "")}, submitText: "Сохранить решение",
        onSubmit: v => post(r, "ceo", {...v, employee_id: id(v.employee_id)})});
    }
    if (action === "wf-review") {
      const data = await api.get(endpoint(r));
      return openForm({title: `Утверждение варианта CEO: заявка № ${r.number}`, fields: [
        {name: "offer_id", label: "Вариант", type: "select", options: options(data.offers.filter(o => !o.rejected),
          o => `${o.supplier_name}: ${o.model_name} — ${money(o.total)} ₽`)},
        {name: "decision", label: "Решение", type: "select", options: [["approve", "Утвердить вариант → CFO"],
          ["selection", "Отклонить вариант и продолжить подбор"], ["waiting", "Ожидание"], ["rejected", "Отказ"], ["trash", "В корзину"]]},
        {name: "comment", label: "Комментарий / причина", type: "textarea"}], values:defaults, submitText: "Сохранить решение",
        onSubmit: v => post(r, "review-offer", {...v, offer_id: id(v.offer_id)})});
    }
    if (action === "wf-hold") return openForm({title: `Решение по заявке № ${r.number}`, fields: [
      {name: "decision", label: "Решение", type: "select", options: [
        ...(r.workflow_stage === "legal_review" ? [["financing", "Вернуть CFO на исправление договора"]] : []),
        ["waiting", "Ожидание"], ["rejected", "Отказ"]]},
      {name: "comment", label: "Причина", type: "textarea", required: true}], values:defaults, submitText: "Сохранить", onSubmit: v => post(r, "hold", v)});
  }

  function fileInput() {
    return el("input", {type: "file", multiple: true, accept: ".pdf,.doc,.docx,.xls,.xlsx,.jpg,.jpeg,.png",
      "aria-label": "Файлы коммерческого предложения"});
  }
  function paymentEditor(initial = []) {
    const body = el("tbody");
    const add = row => {
      const date=el("input",{type:"date",disabled:row.locked,"aria-label":"Плановая дата оплаты",value:row.pay_date||""});
      const amount=el("input",{type:"text",disabled:row.locked,inputmode:"decimal","aria-label":"Сумма плановой оплаты",value:row.amount||""});
      const comment=el("input",{type:"text","aria-label":"Назначение части оплаты",value:row.comment||""});
      const tr=el("tr",{"data-plan-id":row.id||""},el("td",{},date),el("td",{},amount),el("td",{},comment));
      tr.append(el("td",{},row.locked?el("small",{},row.status==="paid"?"Оплачено":"Отправлено в банк"):el("button",{type:"button",class:"secondary",onclick:()=>tr.remove(),"aria-label":"Убрать дату оплаты"},"×")));
      body.append(tr);
    };
    initial.forEach(add);
    return {element:el("section",{class:"payment-plan-editor"},el("h3",{},"План оплат по датам"),
      el("p",{class:"muted small"},"Каждая строка — отдельная сумма и дата в платёжном календаре. Итог должен совпадать со стоимостью заявки. Лизинг — по графику договора."),
      el("table",{class:"recon"},el("thead",{},el("tr",{},...["Плановая дата","Сумма, ₽","Назначение",""] .map(x=>el("th",{},x)))),body),
      el("button",{type:"button",class:"secondary",onclick:()=>add({})},"+ Дата оплаты")),
      value:()=>[...body.children].map(tr=>({id:id(tr.dataset.planId),pay_date:tr.querySelector('input[type="date"]').value,
        amount:parseNumber(tr.querySelectorAll("input")[1].value),comment:tr.querySelectorAll("input")[2].value}))};
  }
  async function uploadFiles(r, files, kind, offerId = null) {
    for (const file of files) {
      const p = new URLSearchParams({filename: file.name, kind});
      if (offerId) p.set("offer_id", String(offerId));
      await api.upload(`${endpoint(r)}/files?${p}`, file);
    }
  }
  function addSupplier(r, select, ref) {
    const search = (select.dataset.searchQuery ?? select.closest(".combo").querySelector(".combo-input").value).trim();
    openForm({title:"Новый поставщик", fields:[
      {name:"name",label:"Наименование",required:true},
      {name:"kind",label:"Вид",type:"select",options:[["legal","Организация"],["entrepreneur","ИП"],["person","Физическое лицо"]]},
      {name:"inn",label:"ИНН (для организации и ИП обязателен)"}], values:{name:search===select.selectedOptions[0]?.textContent ? "" : search,kind:"legal"},
      submitText:"Добавить и выбрать", onSubmit:async v=>{
        const supplier=await api.post(`${endpoint(r)}/suppliers`,{...v,inn:v.inn||null});
        ref.counterparties.push(supplier);
        select.append(el("option",{value:supplier.id},supplier.name));
        select.value=String(supplier.id); select.dispatchEvent(new Event("change",{bubbles:true}));
      }});
  }
  async function addOffer(r) {
    const ref=await loadReferences(ctx.org().id);
    const input = fileInput();
    let createdId = null;
    const dialog=openForm({title: `Вариант закупки: заявка № ${r.number}`, fields: [
      {name: "counterparty_id", label: "Поставщик", type:"select",required:true,options:options(ref.counterparties,c=>c.inn ? `${c.name} (ИНН ${c.inn})` : c.name)},
      {name: "model_name", label: "Наименование / модель", required: true},
      {name: "unit_price", label: "Цена за единицу, ₽", required: true},
      {name: "payment_terms", label: "Условия оплаты", type: "textarea"},
      {name: "delivery_terms", label: "Срок и условия поставки", type: "textarea"},
      {name: "comment", label: "Комментарий", type: "textarea"}], values: {model_name: r.name},
      extra: el("div", {class: "procurement-upload"}, el("label", {}, "Коммерческое предложение — файлы до 10 МБ", input)),
      submitText: "Добавить вариант", onSubmit: async v => {
        if (!createdId) createdId = (await api.post(`${endpoint(r)}/offers`, {...v,counterparty_id:id(v.counterparty_id),
          supplier_name:ref.counterparties.find(c=>c.id===id(v.counterparty_id)).name,unit_price: parseNumber(v.unit_price)})).id;
        await uploadFiles(r, [...input.files], "offer", createdId);
        await reload();
      }});
    const form=dialog.querySelector("form");
    fieldAddButton(form,"counterparty_id","Добавить поставщика",()=>addSupplier(r,form.elements.counterparty_id,ref));
  }

  async function legal(r) {
    const ref=await loadReferences(ctx.org().id);
    const summary=el("div");
    const matches=c=>c.counterparty_id===r.counterparty_id && c.legal_entity_id===r.legal_entity_id &&
      (c.kind==="leasing")===(r.purchase_kind==="leasing") && (c.is_active || c.id===r.contract_id);
    const label=c=>`№ ${c.number}${c.contract_date ? ` от ${c.contract_date.split("-").reverse().join(".")}` : ""}${c.name ? ` · ${c.name}` : ""}`;
    const files=fileInput(); files.setAttribute("aria-label","Файлы договора");
    const save=el("button",{type:"button",class:"secondary",onclick:async()=>{
      save.disabled=true;
      try {await uploadFiles(r,[...files.files],"contract");
        await post(r,"contract",{contract_id:id(form.elements.contract_id.value)});dialog.close();toast("Договор сохранён без согласования");}
      catch(e){toast(e.message,"error");} finally{save.disabled=false;}
    }},"Сохранить договор без согласования");
    const dialog=openForm({title:`Согласование договора: заявка № ${r.number}`,fields:[
      {name:"contract_id",label:"Договор",type:"select",required:true,options:options(ref.contracts.filter(matches),label)},
      {name:"comment",label:"Отметка юридической службы",type:"textarea"}],
      values:{contract_id:String(r.contract_id||"")},
      extra:el("div",{},el("p",{},`${r.purchase_kind==="leasing"?"Лизингодатель":"Поставщик"}: ${r.counterparty_name}; юрлицо: ${r.legal_entity_name}`),
        summary,el("p",{class:"muted small"},"Проверьте выбранный договор или добавьте его кнопкой «+». Для уточнения условий сохраните договор и верните заявку CFO."),
        el("label",{},"Файлы договора",files),save),
      submitText:"Договор согласован → Заказано",onSubmit:async v=>{
        await uploadFiles(r,[...files.files],"contract"); await post(r,"legal-approve",{...v,contract_id:id(v.contract_id)});
      }});
    const form=dialog.querySelector("form");
    const showTerms=()=>summary.replaceChildren(termsSummary(ref.contracts.find(c=>c.id===id(form.elements.contract_id.value))));
    form.elements.contract_id.addEventListener("change",showTerms);
    showTerms();
    fieldAddButton(form,"contract_id","Добавить договор",()=>openForm({title:`Новый договор: заявка № ${r.number}`,fields:[
      {name:"number",label:"Номер договора",required:true},{name:"contract_date",label:"Дата договора",type:"date"},
      {name:"name",label:"Название (если нужно)"},
      {name:"currency_id",label:"Валюта",type:"select",required:true,options:options(ref.currencies,c=>c.code)}],
      values:{currency_id:String(ref.currencies.find(c=>c.code==="RUB")?.id||"")},
      extra:el("p",{},`Контрагент: ${r.counterparty_name}; юрлицо: ${r.legal_entity_name}. ${r.purchase_kind==="leasing"?"Договор лизинга":"Договор с поставщиком"}.`),
      submitText:"Создать и выбрать",onSubmit:async v=>{
        const c=await api.post(`${endpoint(r)}/contracts`,{...v,contract_date:v.contract_date||null,currency_id:Number(v.currency_id)});
        ref.contracts.push(c);form.elements.contract_id.append(el("option",{value:c.id},label(c)));
        form.elements.contract_id.value=String(c.id);form.elements.contract_id.dispatchEvent(new Event("change",{bubbles:true}));
      }}));
  }

  async function finance(r) {
    const [ref, data] = await Promise.all([loadReferences(ctx.org().id), api.get(endpoint(r))]);
    const selected = data.offers.find(o => o.id === data.selected_offer_id);
    const banks = le => options(ref.bankAccounts.filter(b => String(b.legal_entity_id) === le), b => `${b.name} ··${b.number.slice(-4)}`);
    const le = String(r.legal_entity_id ?? ref.entities.find(e => e.is_active)?.id ?? "");
    const kind = r.purchase_kind || "prepay";
    const cp = String(selected?.counterparty_id ?? (kind === "leasing" ? "" : r.counterparty_id) ?? "");
    const lessor = kind === "leasing" ? String(r.counterparty_id ?? "") : "";
    const locked = !!data.lease_request_count;
    const notice = locked && !data.lease_contract?.lease_monthly ? leaseNotice(r, data.lease_request_count) : null;
    const leaseHint = notice?.element || el("p",{class:"muted small"},"Выберите готовый договор или оставьте поле пустым для юридической службы. Для нескольких заявок есть кнопка «Собрать в один договор» в списке.");
    const contractPanel = el("div",{class:"contract-lease-panel"});
    let shared = false;
    const plan = paymentEditor(data.payment_plan);
    const dialog = openForm({title: `Источники финансирования и договоры: № ${r.number}`, fields: [
      {name: "funding_source", label: "Источник финансирования", type: "textarea", required: true,
        placeholder: "Собственные средства, кредит, заём, лизинг; банк / контрагент и условия"},
      ...projectFields(ref.projects),
      {name: "legal_entity_id", label: "Юрлицо покупателя", type: "select", required: true, options: options(ref.entities, e => e.short_name)},
      {name: "counterparty_id", label: "Поставщик в справочнике", type: "select", required: true, options: options(ref.counterparties, c => c.inn ? `${c.name} (ИНН ${c.inn})` : c.name)},
      {name: "purchase_kind", label: "Вариант оплаты", type: "select", options: [["prepay", "Предоплата"], ["deferral", "Отсрочка"], ["leasing", "Лизинг"]]},
      {name: "lessor_id", label: "Лизингодатель", type: "select", options: options(ref.counterparties, c => c.inn ? `${c.name} (ИНН ${c.inn})` : c.name)},
      {name: "contract_id", label: "Договор", type: "select", options: []},
      {name: "employee_id", label: "МОЛ после получения имущества", type: "select", options: options(ref.employees, e => e.full_name)},
      {name: "pay_date", label: notice ? "Дата первого платежа" : "Плановая дата оплаты / первого платежа (если без разбивки)", type: "date", required: !!notice},
      {name: "bank_account_id", label: "Расчётный счёт", type: "select", options: banks(le)},
      {name: "article_id", label: "Статья ДДС", type: "select", options: options(ref.leafArticles.filter(a => a.is_active && a.is_cash_flow && a.cash_flow_direction === "outflow" && !a.is_transfer), a => a.display_name || a.name)},
      ...leaseFields(!!notice),
      {name: "expected_on", label: "Ожидаемая поставка", type: "date"}],
      values: {...r, funding_source: data.funding_source, legal_entity_id: le, counterparty_id: cp, lessor_id: lessor, purchase_kind: kind,
        employee_id: String(r.employee_id ?? ""),
        bank_account_id: String(r.bank_account_id ?? ""), article_id: String(r.article_id ?? "")},
      extra: el("div", {}, el("p", {}, selected ? `CEO утвердил: ${selected.supplier_name}, ${selected.model_name}; ${money(selected.total)} ₽`
        : "Перенесено прежнее решение о закупке. Платежи сохраняются."), leaseHint,
        plan.element),
      submitText: "Передать юридической службе", onSubmit: async v => {
        await post(r, "finance", {funding_source: v.funding_source, legal_entity_id: Number(v.legal_entity_id),
          contract_id: locked ? r.contract_id : id(v.contract_id),
          counterparty_id: locked ? r.counterparty_id : id(v.purchase_kind === "leasing" ? v.lessor_id : v.counterparty_id),
          employee_id: id(v.employee_id),
          project_id: locked ? r.project_id : projectValue(v),
          model_name: selected?.model_name || r.model_name || r.name, price: selected?.unit_price || r.price || null,
          purchase_kind: v.purchase_kind, pay_date: shared ? null : v.pay_date || null, bank_account_id: locked ? r.bank_account_id : id(v.bank_account_id),
          article_id: locked ? r.article_id : id(v.article_id), lease_payment: !shared && v.purchase_kind === "leasing" && v.lease_payment ? parseNumber(v.lease_payment) : null,
          confirmed_lease_count: notice?.confirmed() || 0,
          lease_months: !shared && v.purchase_kind === "leasing" ? id(v.lease_months) : null, expected_on: v.expected_on || null,
          payment_plan: v.purchase_kind === "leasing" ? null : plan.value().length ? plan.value() : null});
      }});
    const form = dialog.querySelector("form");
    for (const name of ["counterparty_id","lessor_id"]) fieldAddButton(form,name,"Добавить контрагента",()=>addSupplier(r,form.elements[name],ref));
    if (selected?.counterparty_id) {
      form.elements.counterparty_id.disabled=true;
      form.elements.counterparty_id.closest(".combo").querySelector("button").hidden=true;
    }
    wireProjectFields(form, ref.projects, r.project_id);
    if (locked) {
      notice?.watch(form);
      for (const name of ["purchase_kind","legal_entity_id","lessor_id","contract_id","bank_account_id","article_id","project_id","subproject_id"])
        form.elements[name].disabled = true;
      form.elements.lessor_id.closest(".combo").querySelector("button").hidden = true;
    }
    const select=form.elements.contract_id;
    select.closest(".combo").after(contractPanel);
    const toggleLease = () => {
      const lease=form.elements.purchase_kind.value === "leasing";
      const contract=ref.contracts.find(c=>c.id===id(select.value)) || (locked && data.lease_contract);
      shared=!!(lease && contract?.lease_monthly);
      contractPanel.replaceChildren();
      if (lease && contract) {
        if (shared) contractPanel.append(termsSummary(contract));
        else contractPanel.append(el("p",{class:"muted small"},"При расчёте по заявкам платёж каждой позиции увеличивает сумму договора."));
        contractPanel.append(conditionsButton(contract.id,shared ? "Изменить общие условия…" : "Задать общие условия на договор…",
          async saved=>{
            Object.assign(contract,saved);
            if (locked) {dialog.close();await reload();}
            else toggleLease();
          }));
      } else if (contract) {
        contractPanel.append(el("p",{class:"muted small"},"Этот договор можно выбрать в нескольких заявках. Оплаты ведутся отдельно по каждой заявке."));
      }
      leaseHint.hidden=shared;
      for (const [name,visible] of [["counterparty_id",!lease],["lessor_id",lease],["lease_payment",lease&&!shared],["lease_months",lease&&!shared],["pay_date",!shared]]) {
        form.elements[name].hidden=!visible;
        form.querySelector(`label[for="f-${name}"]`).hidden=!visible;
      }
      form.elements.counterparty_id.required=!lease;
      form.elements.lessor_id.required=lease;
      form.querySelector('label[for="f-lessor_id"]').textContent="Лизингодатель *";
      plan.element.hidden=lease;
    };
    const refillContracts = keep => {
      const leasing=form.elements.purchase_kind.value==="leasing";
      const party=id(form.elements[leasing?"lessor_id":"counterparty_id"].value);
      const list=ref.contracts.filter(c=>c.legal_entity_id===id(form.elements.legal_entity_id.value) &&
        (!party || c.counterparty_id===party) && c.kind===(leasing?"leasing":"supplier"));
      select.replaceChildren(el("option",{value:""},"— выберет юридическая служба —"),
        ...list.map(c=>el("option",{value:c.id,selected:c.id===keep},
          "№ "+c.number+(c.contract_date?" от "+c.contract_date.split("-").reverse().join("."):"")+
          (c.name?" · "+c.name:"")+" · "+(ref.counterparties.find(p=>p.id===c.counterparty_id)?.name||"")+
          (c.lease_monthly?" · общие условия":""))));
      toggleLease();
    };
    select.addEventListener("change",()=>{
      const contract=ref.contracts.find(c=>c.id===id(select.value));
      if (contract) {
        const party=form.elements[contract.kind==="leasing"?"lessor_id":"counterparty_id"];
        if (!party.value) {
          party.value=String(contract.counterparty_id);
          party.dispatchEvent(new Event("change",{bubbles:true}));
        }
      }
      toggleLease();
    });
    for (const name of ["purchase_kind","legal_entity_id","counterparty_id","lessor_id"])
      form.elements[name].addEventListener("change",()=>refillContracts(id(select.value)));
    refillContracts(r.contract_id);
    form.elements.legal_entity_id.addEventListener("change", () => form.elements.bank_account_id.replaceChildren(
      ...banks(form.elements.legal_entity_id.value).map(([v,t]) => el("option", {value:v},t))));
  }

  async function panel(r, dialog) {
    if (!r.workflow_stage) return "";
    const d = await api.get(endpoint(r));
    const buttons = actions(r).filter(([a]) => a !== "wf-details").map(([a,t]) => el("button", {type:"button",
      onclick: () => {dialog.close(); run(r,a);}}, t));
    const files = (offerId, kind) => el("div", {class:"asset-files"},
      ...d.files.filter(f => f.offer_id === offerId && f.kind === kind).map(f => el("button", {type:"button",class:"link",
        onclick: () => api.download(`/api/asset-request-documents/${f.id}`, f.filename).catch(e => toast(e.message,"error"))},f.filename)),
      ((kind === "offer" && d.stage === "selection" && d.permissions.buyer) ||
       (kind === "contract" && ((d.stage === "financing" && d.permissions.cfo) || (d.stage === "legal_review" && d.permissions.legal))))
        ? (() => { const input=fileInput(); input.hidden=true; input.addEventListener("change",async()=>{
          try {await uploadFiles(r,[...input.files],kind,offerId); dialog.close(); await reload(); toast("Файлы добавлены");}
          catch(e){toast(e.message,"error");} }); return el("span",{},input,el("button",{type:"button",class:"link",onclick:()=>input.click()},"+ файл")); })() : "");
    return el("section", {class:"procurement-details"}, el("h3",{},"Закупка и согласования"),
      el("p",{}, `Ответственный за закупку: ${r.procurement_employee_name || "не назначен"}`),
      d.resume_stage && d.stage === "waiting" ? el("p",{},`После ожидания: ${d.stages[d.resume_stage]}`) : "",
      el("div",{class:"form-actions"},...buttons),
      el("h3",{},"Варианты закупки и коммерческие предложения"),
      ...d.offers.map(o => el("article",{class:`procurement-offer${o.selected ? " selected" : ""}`},
        el("strong",{},`№ ${o.id}. ${o.supplier_name} — ${o.model_name}${o.selected ? " · УТВЕРЖДЁН" : o.rejected ? " · ОТКЛОНЁН" : ""}`),
        el("p",{},`${money(o.unit_price)} ₽ за ед. · Итого ${money(o.total)} ₽`),
        el("p",{},`Оплата: ${o.payment_terms || "не указано"}. Поставка: ${o.delivery_terms || "не указано"}`),
        o.comment ? el("p",{},o.comment) : "", files(o.id,"offer"))),
      !d.offers.length ? el("p",{class:"muted"},"Варианты ещё не добавлены") : "",
      el("h3",{},"Финансирование и договор"), el("p",{},d.funding_source || "Источник не указан"), files(null,"contract"),
      termsSummary(d.lease_contract),
      r.lease_total_share!=null ? el("p",{},"Доля стоимости по заявке — "+money(r.lease_total_share)+" ₽") : "",
      d.files.some(f=>f.kind==="supply") ? el("section",{},el("h3",{},"Документы поставщика"),files(null,"supply")) : "",
      d.payment_plan.length ? el("section",{},el("h3",{},"Плановые оплаты"),...d.payment_plan.map(p=>el("p",{},
        `${p.status==="paid"?"Оплачено · ":"План · "}${p.pay_date.split("-").reverse().join(".")} — ${money(p.amount)} ₽${p.comment ? ` · ${p.comment}` : ""}`))) : "",
      d.offer_approved_at ? el("p",{},`Вариант утверждён CEO: ${d.offer_approved_by}, ${new Date(d.offer_approved_at).toLocaleString("ru-RU")}`) : "",
      d.financing_at ? el("p",{},`Финансирование подтвердил CFO: ${d.financing_by}, ${new Date(d.financing_at).toLocaleString("ru-RU")}`) : "",
      d.legal_at ? el("p",{class:"legal-stamp"},`ДОГОВОР СОГЛАСОВАН: ${d.legal_by}, ${new Date(d.legal_at).toLocaleString("ru-RU")}. ${d.legal_comment}`) : "");
  }
  function allocate() {
    let found=null;
    const box=el("div");
    const error=el("p",{class:"error"});
    const form=openForm({title:"Распределить общий банковский платёж",fields:[
      {name:"operation_number",label:"Номер операции в журнале",type:"number",required:true}],
      extra:el("section",{},el("p",{class:"muted"},"Выберите уже проведённый банковский платёж и укажите сумму по каждой заявке. Новых проводок и банковских переводов не создаётся."),
        el("button",{type:"button",class:"secondary",onclick:async()=>{
          error.textContent="";found=null;box.replaceChildren();
          try{const number=form.querySelector('[name="operation_number"]').value;
            found=await api.get(`/api/organizations/${ctx.org().id}/asset-payment-allocation?operation_number=${encodeURIComponent(number)}`);
            box.append(el("p",{},`${found.paid_on}: ${found.description}`),el("strong",{},
              `Платёж ${money(found.amount)} ₽ · Уже распределено ${money(found.allocated)} ₽ · Остаток ${money(found.remaining)} ₽`));
            for(const p of found.plans)box.append(el("label",{class:"allocation-row"},
              el("span",{},`№ ${p.request_number} · ${p.name} · план ${p.pay_date} · ${money(p.amount)} ₽`),
              el("input",{type:"text",inputmode:"decimal","data-plan-id":p.plan_id,"aria-label":`Сумма по заявке ${p.request_number}, строка ${p.plan_id}`,placeholder:"Сумма к распределению"})));
            if(!found.plans.length)box.append(el("p",{},"Подходящих неоплаченных строк графика нет"));
          }catch(e){error.textContent=e.message;}
        }},"Найти платёж"),error,box),submitText:"Сохранить распределение",onSubmit:async v=>{
          if(!found || String(found.operation_number)!==v.operation_number)throw Error("Сначала найдите указанный платёж");
          const parts=[...box.querySelectorAll("input[data-plan-id]")].filter(x=>x.value.trim()).map(x=>({plan_id:Number(x.dataset.planId),amount:parseNumber(x.value)}));
          if(!parts.length)throw Error("Укажите суммы распределения хотя бы для одной заявки");
          const result=await api.post(`/api/organizations/${ctx.org().id}/asset-payment-allocation`,{operation_number:Number(v.operation_number),parts});
          await reload();toast(`Распределено ${money(result.allocated)} ₽. Остаток платежа ${money(result.remaining)} ₽`);
        }});
  }
  return {actions, run, panel, allocate};
}

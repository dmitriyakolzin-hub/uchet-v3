import { api } from "../api.js";
import { assetForm } from "../assetforms.js";
import { date as ruDate } from "../format.js";
import { el, toast } from "../ui.js";
import { openConditions, termsSummary } from "./assetleaseterms.js";

export const contractStage = r => ["financing", "legal_review"].includes(r.workflow_stage);
const options = (rows, label) => [["", "— выберите —"], ...rows.map(r => [String(r.id), label(r)])];
const distinct = values => [...new Set(values.filter(Boolean))];

export async function groupContract(org, rows, saved) {
  const url = "/api/organizations/" + org.id;
  const [allContracts, allEntities, allParties, currencies] = await Promise.all([
    api.get(url + "/contracts"), api.get(url + "/legal-entities"),
    api.get(url + "/counterparties"), api.get("/api/currencies")
  ]);
  const entities = allEntities.filter(e => e.is_active);
  const parties = allParties.filter(p => p.is_active);
  const entity = new Map(entities.map(e => [e.id, e.short_name]));
  const party = new Map(parties.map(p => [p.id, p.name]));
  const contracts = allContracts.filter(c => c.is_active && party.has(c.counterparty_id) && entity.has(c.legal_entity_id));
  const label = c => "№ " + c.number + (c.contract_date ? " от " + ruDate(c.contract_date) : "") +
    (c.name ? " · " + c.name : "") + " · " + party.get(c.counterparty_id) + " · " + entity.get(c.legal_entity_id);
  const legalIds = distinct(rows.map(r => r.legal_entity_id));
  const kinds = distinct(rows.map(r => r.purchase_kind && (r.purchase_kind === "leasing" ? "leasing" : "supplier")));
  const existing = distinct(rows.map(r => r.contract_id));
  const canSetTerms = org.permissions.includes("supervise");
  const preview = el("div", {class:"bulk-contract-preview"}, el("strong", {}, "Выбрано заявок · " + rows.length),
    el("ul", {}, ...rows.map(r => el("li", {}, "№ " + r.number + " · " + r.name + " × " + r.quantity,
      el("div", {class:"muted small"}, [r.workflow_stage === "financing" ? "Финансирование" : "Согласование",
        entity.get(r.legal_entity_id), party.get(r.counterparty_id || r.selected_supplier_id),
        r.contract_name && "Договор " + r.contract_name].filter(Boolean).join(" · "))))));
  const hint = el("p", {class:"muted small",role:"status"});
  const terms = el("div");
  const replace = el("input", {type:"checkbox"});
  const replaceText = el("span");
  const confirm = el("label", {class:"check"}, replace, " ", replaceText);
  const setup = el("input", {type:"checkbox"});
  const setupLabel = el("label", {class:"check"}, setup, " Открыть общие условия лизинга после сохранения");
  const createFields = [
    {name:"legal_entity_id",label:"Юрлицо покупателя",type:"select",required:true,options:options(entities,e=>e.short_name)},
    {name:"counterparty_id",label:"Поставщик / лизингодатель",type:"select",required:true,
      options:options(parties,p=>p.name + (p.inn ? " · ИНН " + p.inn : ""))},
    {name:"number",label:"Номер договора",required:true},
    {name:"contract_date",label:"Дата договора",type:"date"},
    {name:"name",label:"Название договора"},
    {name:"currency_id",label:"Валюта",type:"select",required:true,options:options(currencies,c=>c.code)}
  ];
  const replaced = target => rows.filter(r => r.contract_id && r.contract_id !== target);
  let incompatible = "", fixedParty = false;
  const dialog = assetForm({
    title:"Собрать в один договор",
    fields:[
      {name:"mode",label:"Действие",type:"select",options:[["existing","Выбрать договор"],["new","Создать договор"]]},
      {name:"kind",label:"Вид договора",type:"select",options:[["supplier","Поставка"],["leasing","Лизинг"]]},
      {name:"contract_id",label:"Договор",type:"select",required:true,options:[]},
      ...createFields
    ],
    values:{kind:kinds[0] || "supplier", legal_entity_id:String(legalIds[0] || (entities.length === 1 ? entities[0].id : "")),
      currency_id:String(currencies.find(c=>c.code === "RUB")?.id || "")},
    extra:el("div",{},hint,terms,setupLabel,confirm,
      el("p",{class:"muted small"},"Этапы и планы оплат сохранятся. Финансирование и согласование проходят по каждой заявке отдельно.")),
    submitText:"Собрать заявки (" + rows.length + ")",
    onSubmit:async v => {
      if (incompatible) throw new Error(incompatible);
      const creating = v.mode === "new";
      const target = creating ? null : Number(v.contract_id);
      const changes = replaced(target);
      if (changes.length && !replace.checked) throw new Error("Подтвердите замену прежних договоров");
      const payload = {ids:rows.map(r=>r.id), replacements:Object.fromEntries(changes.map(r=>[r.id,r.contract_id]))};
      if (creating) {
        payload.new_contract = {kind:v.kind,legal_entity_id:Number(v.legal_entity_id),counterparty_id:Number(v.counterparty_id),
          number:v.number,contract_date:v.contract_date || null,name:v.name,currency_id:Number(v.currency_id)};
      } else {
        payload.contract_id = target;
      }
      const result = await api.post(url + "/asset-requests/workflow/bulk-contract",payload);
      const c = result.contract;
      const editTerms = !setupLabel.hidden && setup.checked;
      toast("Договор № " + c.number + " · выбрано заявок " + rows.length + ", обновлено " + result.changed);
      await saved(c);
      if (editTerms) {
        try { await openConditions(c.id, saved); }
        catch (err) { toast("Заявки связаны. Не удалось открыть условия лизинга. " + err.message,"error"); }
      }
    }
  });
  const form = dialog.querySelector("form");
  form.prepend(preview);
  const f = form.elements;
  f.number.maxLength = 100;
  f.namedItem("name").maxLength = 255;
  const submit = form.querySelector('button[type="submit"]');
  const labelFor = name => form.querySelector('label[for="f-' + name + '"]');
  function toggle(field, show) {
    const input = f.namedItem(field.name);
    labelFor(field.name).hidden = input.hidden = input.disabled = !show;
    input.required = show && !!field.required;
  }
  function review() {
    const creating = f.mode.value === "new";
    const lease = f.kind.value === "leasing";
    const target = creating ? null : Number(f.contract_id.value);
    const contract = contracts.find(c=>c.id === target);
    const missing = !creating && f.contract_id.options.length === 1;
    f.legal_entity_id.disabled = !creating || !!legalIds.length;
    f.counterparty_id.disabled = !creating || fixedParty;
    hint.className = incompatible ? "error" : "muted small";
    hint.textContent = incompatible || (missing ? "Подходящих договоров нет. Выберите «Создать договор»." :
      creating ? "Будет создан один договор для всех выбранных заявок." : "Для поиска введите номер, название или контрагента.");
    submit.disabled = Boolean(incompatible || missing);
    const changes = replaced(target);
    confirm.hidden = !changes.length || (!creating && !target) || !!incompatible;
    replace.checked = false;
    replace.required = !confirm.hidden;
    replaceText.textContent = "Заменить прежний договор в заявках № " + changes.map(r=>r.number).join(", ");
    setupLabel.hidden = !canSetTerms || !lease || (!creating && !target) || !!contract?.lease_monthly;
    setup.checked = creating && !setupLabel.hidden;
    terms.replaceChildren(termsSummary(contract));
    if (lease && !contract?.lease_monthly) terms.append(el("p",{class:"muted small"},
      "Для единого графика CFO задаёт общие условия договора до согласования. Действующие графики без подтверждения не изменятся."));
  }
  function chooseKind() {
    const kind = f.kind.value;
    const lease = kind === "leasing";
    const partyIds = distinct(rows.flatMap(r=>[r.counterparty_id, !lease && r.selected_supplier_id]));
    fixedParty = partyIds.length > 0;
    const conflicting = rows.filter(r=>r.purchase_kind && (r.purchase_kind === "leasing") !== lease);
    incompatible = legalIds.length > 1 ? "Выбраны разные юрлица покупателя. Разделите заявки по юрлицу." :
      conflicting.length ? "Другой вариант закупки в заявках № " + conflicting.map(r=>r.number).join(", ") :
      legalIds.some(id=>!entity.has(id)) || partyIds.some(id=>!party.has(id)) ? "Проверьте активность юрлица и контрагента в справочниках." :
      partyIds.length > 1 ? (lease ? "В заявках разные лизингодатели." : "В заявках разные поставщики. Для поставки нужен один поставщик.") : "";
    const matches = contracts.filter(c=>c.kind === kind && (!legalIds.length || legalIds[0] === c.legal_entity_id) &&
      (!partyIds.length || partyIds[0] === c.counterparty_id));
    f.contract_id.replaceChildren(...options(matches,label).map(([v,t])=>el("option",{value:v},t)));
    if (existing.length === 1 && matches.some(c=>c.id === existing[0])) f.contract_id.value = String(existing[0]);
    labelFor("counterparty_id").textContent = lease ? "Лизингодатель *" : "Поставщик *";
    f.counterparty_id.value = String(partyIds[0] || "");
    f.counterparty_id.dispatchEvent(new Event("change"));
    review();
  }
  function chooseMode() {
    const creating = f.mode.value === "new";
    toggle({name:"contract_id",required:true},!creating);
    for (const field of createFields) toggle(field,creating);
    review();
  }
  f.mode.addEventListener("change",chooseMode);
  f.kind.addEventListener("change",chooseKind);
  f.contract_id.addEventListener("change",review);
  chooseKind();
  chooseMode();
  return dialog;
}

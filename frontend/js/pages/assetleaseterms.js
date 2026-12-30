import {api} from "../api.js";
import {el, openForm, toast} from "../ui.js";
import {date as ruDate, money, parseNumber} from "../format.js";

export function termsSummary(c) {
  if (!c?.lease_monthly) return "";
  return el("div", {class:"check-box"},
    el("strong", {}, "Общие условия договора № " + c.number),
    el("p", {}, "Первоначальный взнос — " + dated(c.lease_advance, c.lease_advance_on)),
    el("p", {}, money(c.lease_monthly) + " ₽ в месяц × " + c.lease_months + " мес. с " + ruDate(c.lease_first_on)),
    el("p", {}, "Выкупная стоимость — " + dated(c.lease_buyout, c.lease_buyout_on)),
    el("small", {class:"muted"}, "После согласования стоимость распределяется по цене и количеству. Сумма договора не увеличивается."));
}

export function dated(amount, day) {
  return day ? money(amount) + " ₽ · " + ruDate(day) : "нет";
}

export async function openConditions(contractId, onSaved) {
  const url="/api/contracts/"+contractId+"/asset-lease";
  edit(url, await api.get(url), onSaved);
}

export function conditionsButton(contractId, label, onSaved) {
  return el("button", {type:"button",class:"secondary",onclick:async event => {
    event.stopPropagation();
    const button=event.currentTarget;
    button.disabled=true;
    try {
      await openConditions(contractId, onSaved);
    } catch (e) { toast(e.message, "error"); }
    finally {button.disabled=false;}
  }}, label);
}

function edit(url, info, onSaved) {
  const c=info.contract;
  const converting=!c.lease_monthly && info.members.length>0;
  const shared=info.members.length>0;
  const basis=info.basis || [];
  const dialog=openForm({title:"Лизинг по договору № "+c.number, fields:[
    {name:"lease_advance",label:"Первоначальный взнос, ₽",placeholder:"0,00"},
    {name:"lease_advance_on",label:"Дата первоначального взноса",type:"date"},
    {name:"lease_monthly",label:"Ежемесячный платёж по всему договору, ₽",required:true},
    {name:"lease_months",label:"Срок, месяцев",type:"number",required:true},
    {name:"lease_first_on",label:"Дата первого ежемесячного платежа",type:"date",required:true},
    {name:"lease_buyout",label:"Выкупная стоимость, ₽",placeholder:"0,00"},
    {name:"lease_buyout_on",label:"Дата выкупа",type:"date"},
    ...basis.map(r=>({name:"basis_"+r.id,required:true,label:"Цена за единицу для распределения, ₽ · № "+
      r.number+" "+r.name+" × "+r.quantity,hint:"В исходной заявке нет цены. Указанная здесь цена используется только для распределения."})),
    ...(shared ? [{name:"confirm",type:"checkbox",required:true,
      label:(converting?"Перевести на общие условия и перераспределить стоимость":"Изменить условия и пересчитать стоимость")+
        " для всех заявок договора ("+info.members.length+")"}] : [])
  ],values:{...c,...Object.fromEntries(basis.map(r=>["basis_"+r.id,money(r.price)])),
    lease_monthly:money(c.lease_monthly ?? info.monthly),lease_months:c.lease_months ?? info.months,
    lease_first_on:c.lease_first_on ?? info.first_on,lease_advance:money(c.lease_advance),lease_buyout:money(c.lease_buyout)},
    extra:el("div",{class:"muted small"},
      shared ? el("p",{},"Заявки № "+info.members.join(", ")+". Проведённые оплаты сохранятся.") :
        el("p",{},"Платежи появятся после согласования первой заявки юридической службой."),
      converting ? el("p",{},"Сейчас платёж складывается из платежей заявок. После перевода сумма договора фиксируется и распределяется по стоимости позиций с учётом количества.") : "",
      el("p",{},"Взнос и выкуп укажите сверх ежемесячных платежей. Каждый попадёт в календарь один раз на свою дату. Если платежа нет, оставьте сумму пустой.")),
    submitText:converting ? "Перевести на общие условия" : "Сохранить условия договора",
    onSubmit:async v=>{
      const result=await api.put(url,{
        basis_prices:Object.fromEntries(basis.map(r=>[r.id,parseNumber(v["basis_"+r.id])])),
        lease_advance:parseNumber(v.lease_advance)||"0",lease_advance_on:v.lease_advance_on||null,
        lease_buyout:parseNumber(v.lease_buyout)||"0",lease_buyout_on:v.lease_buyout_on||null,
        lease_monthly:parseNumber(v.lease_monthly),lease_months:Number(v.lease_months),
        lease_first_on:v.lease_first_on,confirmed_count:v.confirm ? info.members.length : 0});
      toast("Общие условия договора сохранены");
      await onSaved(result);
    }});
  const form=dialog.querySelector("form");
  form.elements.lease_months.min=1;
  form.elements.lease_months.max=120;
  for (const part of ["lease_advance","lease_buyout"]) {
    const input=form.elements[part], day=form.elements[part+"_on"];
    const update=()=>{day.required=/[1-9]/.test(input.value);};
    input.addEventListener("input", update);
    update();
  }
}

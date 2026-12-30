// Вкладка «Заявки на имущество» (docs/TZ.md, раздел 28, «Детали 19.2», «Детали 21.1»): что нужно → согласование
// руководителями ЦФО снизу вверх → отметка о бюджете → CEO (сверх бюджета) → решение ФД (наименование, поставщик,
// ответственный, вариант закупки) → оплаты в платёжном календаре → поставка (АХО или ЦФУ, который закупает).
import { api } from "../api.js";
import { date as ruDate, money, parseNumber, sumMoney } from "../format.js";
import { openManualStatus } from "../manualstatus.js";
import { el, instruction, toast } from "../ui.js";
import { assetForm as openForm } from "../assetforms.js";
import { projectFields, projectValue, wireProjectFields } from "../investprojects.js";
import { loadReferences } from "./journal.js";
import { groupContract, contractStage } from "./assetbulkcontract.js";
import { procurementUI, PROCUREMENT_COLUMNS, PROCUREMENT_STAGES, columnStages, procurementColumn } from "./assetprocurement.js";

// «to_act» — ждут моего решения, «over» — сверх бюджета (рассматриваются отдельно)
const STATUS_FILTER = [["", "Все"], ["to_act", "Ждут моего действия"], ["over", "Сверх бюджета"],
  ...PROCUREMENT_COLUMNS.map(([key,title]) => [`stage:${key}`,title])];
const KINDS = [["prepay", "Предоплата"], ["deferral", "Отсрочка"], ["leasing", "Лизинг"]];
const COST_KINDS = [["", "— выберите —"], ["invest", "Инвестиционная (капвложение)"], ["opex", "Операционная (расход)"]];
const OPEN = ["pending", "approved", "ordered", "shipped", "delivered"];
const EDITABLE = ["draft", "revision", "rejected"];
const ACTIONS = { created: "создал(а)", edited: "изменил(а)", submitted: "подал(а) на согласование", recalled: "отозвал(а)",
  step_approved: "согласовал(а)", revised: "вернул(а) на доработку", budget: "поставил(а) отметку о бюджете",
  lease: "заполнил(а) лизинг", lease_edited: "изменил(а) условия лизинга",
  lease_removed: "снял(а) сведения о лизинге", cost: "указал(а) вид затрат",
  approved: "принял(а) решение", rejected: "отклонил(а)", unapproved: "вернул(а) на решение", cancelled: "отменил(а)",
  status: "сменил(а) статус вручную:",
  workflow: "изменил(а) этап", buyer_assigned: "назначил(а) ответственного за закупку",
  offer_added: "добавил(а) вариант закупки", workflow_migrated: "перевёл(а) заявку на новый маршрут",
  planning: "уточнил(а) срок поставки и график оплат", payment_allocated: "распределил(а) общий платёж",
  financing_saved: "сохранил(а) финансирование, ожидается договор лизинга",
  project: "уточнил(а) инвестпроект / подпроект",
  contract: "указал(а) договор", supplier: "добавил(а) поставщика",
  bulk_stage: "изменил(а) этап массово", delivery: "отметил(а) поставку", received: "принял(а)", receipt_undone: "отменил(а) приёмку",
  file: "приложил(а) файл", file_removed: "убрал(а) файл" };
const idOrNull = (v) => (v ? Number(v) : null);
const options = (items, label, empty = "— не указано —") => [["", empty], ...items.map((i) => [String(i.id), label(i)])];

/** box — контейнер вкладки; ctx: { org, ref } (ref — справочники страницы «Имущество»). */
export function assetRequestsTab(box, ctx) {
  let filter = "";
  let mine = false;
  let organizationId = null;
  let loadVersion = 0;
  let searchTimer;
  let viewMode = "kanban";
  let showClosed = false;
  let dragged = null;
  let boardScroll = 0;
  const filters = { search: "", counterparty_id: "", cfo_id: "", executor_id: "", project_id:"", subproject_id:"", responsible_id:"", contract_id:"" };
  const filterSelects = new Map();
  const knownOptions = Object.fromEntries(Object.keys(filters).filter(k=>k!=="search").map(k=>[k,new Map()]));
  const can = (perm) => ctx.org().permissions.includes(perm);
  const listBox = el("div");
  const procurement = procurementUI(ctx, load);
  const selectedIds=new Set();
  let currentRows=[], selectionCount, selectAll, bulkButton, bulkBar, groupButton, groupHint;
  let toolbarObserver;
  let legalStaff=false;
  const canStage=()=>can("manage_users") || ctx.org().role==="ceo";
  const canGroup=()=>can("supervise") || can("manage_users") || legalStaff;
  const canBulk=()=>canStage() || canGroup();
  const selectable=r=>r.workflow_stage && (canStage() || (canGroup() && contractStage(r)));
  const selectableRows=()=>currentRows.filter(r=>selectable(r) && (viewMode!=="kanban" || showClosed ||
    !["received","trash","rejected"].includes(procurementColumn(r.workflow_stage)) ||
    filter===`stage:${procurementColumn(r.workflow_stage)}`));
  function selectionChanged() {
    const selectable=selectableRows(), visibleIds=new Set(selectable.map(r=>r.id));
    for(const id of selectedIds)if(!visibleIds.has(id))selectedIds.delete(id);
    if(selectionCount) selectionCount.textContent=`Выбрано: ${selectedIds.size}`;
    bulkBar.hidden=!canBulk();
    bulkButton.hidden=!canStage();
    bulkButton.disabled=!selectedIds.size || selectedIds.size>200;
    groupButton.hidden=!canGroup();
    const invalid=selectable.filter(r=>selectedIds.has(r.id) && !contractStage(r));
    groupButton.disabled=selectedIds.size<2 || selectedIds.size>200 || invalid.length>0;
    groupHint.hidden=!canGroup() || !groupButton.disabled;
    groupHint.textContent=invalid.length ? "Для договора снимите выделение с других этапов · № "+invalid.slice(0,4).map(r=>r.number).join(", ")+(invalid.length>4?" и ещё "+(invalid.length-4):"")
      : "Для договора выберите от 2 до 200 заявок на финансировании или согласовании.";
    if(selectAll) {
      selectAll.checked=Boolean(selectable.length)&&selectable.every(r=>selectedIds.has(r.id));
      selectAll.disabled=!selectable.length;
      selectAll.indeterminate=selectedIds.size>0&&!selectAll.checked;
    }
    for(const input of box.querySelectorAll("[data-request-select]")) {
      input.checked=selectedIds.has(Number(input.dataset.requestSelect));
      input.closest(".kanban-card,tr")?.classList.toggle("request-selected",input.checked);
    }
  }
  function selectionBox(r) {
    return selectable(r) ? el("input",{type:"checkbox",checked:selectedIds.has(r.id),
      "data-request-select":r.id,"aria-label":`Выбрать заявку № ${r.number}`,onclick:e=>e.stopPropagation(),
      onchange:e=>{if(e.target.checked)selectedIds.add(r.id);else selectedIds.delete(r.id);selectionChanged();}}) : "";
  }
  async function bulkContract() {
    const chosen=selectableRows().filter(r=>selectedIds.has(r.id));
    if(!canGroup() || chosen.length<2 || chosen.length>200 || !chosen.every(contractStage)) return;
    groupButton.disabled=true;
    try {
      await groupContract(ctx.org(),chosen,async contract=>{
        selectedIds.clear();
        const counterparty=ctx.ref().counterparties?.find(p=>p.id===contract.counterparty_id);
        knownOptions.contract_id.set(String(contract.id),["№ "+contract.number,contract.name,counterparty?.name].filter(Boolean).join(" · "));
        await load();
      });
    } catch (err) { toast(err.message,"error"); }
    finally { selectionChanged(); }
  }
  function bulkStage() {
    const chosen=selectableRows().filter(r=>selectedIds.has(r.id));
    if(!chosen.length)return;
    const isAdmin=can("manage_users");
    const allowed=isAdmin ? PROCUREMENT_STAGES.filter(([k])=>k!=="received") : PROCUREMENT_STAGES.filter(([k])=>
      ["ceo_review","selection","offer_review","financing","shipped","delivered","waiting","trash","rejected"].includes(k));
    const dialog=openForm({title:`Массовая смена этапа (${chosen.length})`,fields:[
      {name:"stage",label:"Новый этап",type:"select",required:true,options:[["","— выберите —"],...allowed]},
      {name:"on",label:"Дата доставки",type:"date"},
      {name:"comment",label:"Комментарий / причина",type:"textarea",required:true}],
      values:{on:new Date().toISOString().slice(0,10)},
      extra:el("div",{},el("p",{},`Выбраны заявки: ${chosen.map(r=>`№ ${r.number}`).join(", ")}`),
        el("p",{class:"muted small"},"Проверяются данные каждой заявки. Если хотя бы одна не готова к переходу, изменения не сохранятся ни по одной. Приёмка с документом поставщика выполняется отдельно.")),
      submitText:`Изменить этап (${chosen.length})`,onSubmit:async v=>{
        const result=await api.post(`/api/organizations/${ctx.org().id}/asset-requests/workflow/bulk-stage`,
          {...v,on:v.stage==="delivered"?v.on||null:null,ids:chosen.map(r=>r.id)});
        selectedIds.clear(); await load();toast(`Этап изменён: ${result.changed} заявок`);
      }});
    const form=dialog.querySelector("form");
    const toggle=()=>{const show=form.elements.stage.value==="delivered";form.elements.on.hidden=!show;
      form.elements.on.required=show;form.querySelector('label[for="f-on"]').hidden=!show;};
    form.elements.stage.addEventListener("change",toggle);toggle();
  }

  function render() {
    box.classList.add("asset-request-page");
    const ref = ctx.ref();
    for (const [key, items, label] of [
      ["counterparty_id", ref.counterparties, (r) => r.name],
      ["cfo_id", ref.cfos, (r) => ref.cfoLabel.get(r.id)],
      ["executor_id", ref.executors, (r) => r.name],
      ["project_id", (ref.projects||[]).filter(p=>!p.parent_id), p=>p.name],
      ["subproject_id", (ref.projects||[]).filter(p=>p.parent_id), p=>p.name],
      ["responsible_id",ref.employees,e=>e.full_name],
      ["contract_id",ref.contracts||[],c=>`№ ${c.number}${c.name?` · ${c.name}`:""} · ${ref.counterparties.find(p=>p.id===c.counterparty_id)?.name||""}`],
    ]) for (const item of items ?? []) knownOptions[key].set(String(item.id), label(item));
    const select = (key, title, empty) => {
      const node = el("select", { "aria-label": title });
      filterSelects.set(key, { node, empty });
      node.addEventListener("change", () => { filters[key] = node.value;
        if(key==="project_id"){filters.subproject_id="";refreshFilterOptions();} load(); });
      return el("label", { class: "inline" }, `${title} `, node);
    };
    const search = el("input", { type: "search", "aria-label": "Наименование заявки",
      placeholder: "Наименование или модель", value: filters.search, maxLength: 255 });
    const searchChanged = () => {
      clearTimeout(searchTimer);
      filters.search = search.value.trim();
      load();
    };
    search.addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(searchChanged, 250); });
    search.addEventListener("change", searchChanged);
    search.addEventListener("keydown", (e) => { if (e.key === "Enter") searchChanged(); });
    const status = el("select", { "aria-label": "Статус заявок" },
      ...STATUS_FILTER.map(([v, t]) => el("option", { value: v, selected: v === filter }, t)));
    status.addEventListener("change", () => { filter = status.value; load(); });
    const mineBox = el("input", { type: "checkbox", checked: mine, "aria-label": "Мои заявки" });
    mineBox.addEventListener("change", () => { mine = mineBox.checked; load(); });
    box.replaceChildren(
      instruction("Карточки можно перетаскивать мышью между доступными колонками: перенос открывает нужное решение или форму. "
        + "Для прокрутки всей ленты используйте стрелки слева / справа. CEO сначала направляет заявку в подбор, "
        + "а после подбора утверждает вариант в той же общей колонке CEO. "
        + "Канбан закупки имущества: руководитель ЦФО или ЦФУ создаёт заявку и передаёт CEO. "
        + "CEO направляет в подбор, ожидание или корзину и назначает ответственного сотрудника за закупку. "
        + "Ответственный собирает варианты и файлы коммерческих предложений; CEO утверждает вариант. "
        + "CFO указывает источник и условия финансирования; юридическая служба ЦФУ 2.5 выбирает или создаёт договор кнопкой «+» и согласовывает его. "
        + "Для выбора поставщика, МОЛ или закупщика начните вводить название или ФИО и выберите подсказку. "
        + "После её отметки заявка переходит в «Заказано», затем — отгрузка, доставка и приёмка. "
        + "В ожидании сохраняется этап возврата. Ответственный за закупку и МОЛ — отдельные поля. "
        + "Администратор может вернуть заявку на предыдущий этап с причиной; если есть приёмки, сначала нужно отменить их. "
        + "Администратор и CEO могут выделить несколько заявок и сменить этап общей кнопкой; проверяются права и готовность каждой заявки. "
        + "На финансировании и согласовании CFO, администратор и юристы могут выделить несколько заявок и нажать «Собрать в один договор». "
        + "При приёмке обязательны номер, дата и файл документа поставщика. На каждую фактически принятую партию создаётся одна карточка имущества с количеством партии; остаток принимается отдельно. "
        + "Фильтры проекта, подпроекта, ответственного / МОЛ и договора работают вместе. Шапка и заголовки остаются видны при прокрутке списка. "
        + "PDF, Word, Excel и изображения прикрепляются к вариантам и договору, до 10 МБ на файл. "
        + "Закрытые этапы можно показать переключателем; доступен также вид таблицы."),
      el("div", { class: "filters" },
        can("asset_request") ? el("button", { type: "button", onclick: () => editRequest(null) }, "+ Заявка на имущество") : "",
        ...(can("asset_request") ? excelButtons() : []),
        can("supervise") ? el("button",{type:"button",class:"secondary",onclick:()=>procurement.allocate()},"Распределить общий платёж…") : "",
        el("label", { class: "inline" }, "Статус ", status),
        el("label", { class: "check" }, mineBox, " Мои"),
        el("button", {type:"button", class: viewMode === "kanban" ? "" : "secondary", onclick:()=>{viewMode="kanban";render();load();}},"Канбан"),
        el("button", {type:"button", class: viewMode === "table" ? "" : "secondary", onclick:()=>{viewMode="table";render();load();}},"Таблица"),
        el("label", {class:"check"},el("input",{type:"checkbox",checked:showClosed,"aria-label":"Показать закрытые этапы",
          onchange:e=>{showClosed=e.target.checked;load();}})," Закрытые этапы")),
      el("div", { class: "filters" },
        search,
        select("counterparty_id", "Поставщик", "Все поставщики"),
        select("cfo_id", "ЦФО", "Все ЦФО"),
        select("executor_id", "ЦФУ", "Все ЦФУ"),
        select("project_id","Проект","Все проекты"),
        select("subproject_id","Подпроект","Все подпроекты"),
        select("responsible_id","Ответственный / МОЛ","Все ответственные"),
        select("contract_id","Договор","Все договоры"),
        el("button", { type: "button", class: "secondary", onclick: () => {
          clearTimeout(searchTimer);
          for (const key of Object.keys(filters)) filters[key] = "";
          filter = ""; mine = false;
          render(); load();
        } }, "Сбросить фильтры")),
      listBox,
    );
    const controls=[...box.children].filter(node=>node.classList.contains("filters"));
    const toolbar=el("div",{class:"asset-request-toolbar"});
    controls[0].before(toolbar);controls.forEach(node=>toolbar.append(node));
    const workspace=el("div",{class:"asset-request-workspace"});
    toolbar.before(workspace);workspace.append(toolbar,listBox);
    toolbarObserver?.disconnect();
    toolbarObserver=new ResizeObserver(()=>box.style.setProperty("--asset-toolbar-height",`${toolbar.offsetHeight}px`));
    toolbarObserver.observe(toolbar);
    selectionCount=el("span",{});
    selectAll=el("input",{type:"checkbox","aria-label":"Выбрать все доступные заявки",onchange:e=>{
      selectedIds.clear();if(e.target.checked)selectableRows().forEach(r=>selectedIds.add(r.id));selectionChanged();}});
    bulkButton=el("button",{type:"button",onclick:bulkStage},"Изменить этап выбранных…");
    groupButton=el("button",{type:"button",onclick:bulkContract},"Собрать в один договор");
    groupHint=el("span",{class:"muted small"});
    bulkBar=el("div",{class:"asset-bulk-toolbar"},el("label",{class:"check"},selectAll," Выбрать все доступные"),
      selectionCount,bulkButton,groupButton,el("button",{type:"button",class:"secondary",onclick:()=>{
        selectedIds.clear();selectionChanged();}},"Снять выделение"),groupHint);
    toolbar.append(bulkBar);
    refreshFilterOptions();
    selectionChanged();
  }

  function refreshFilterOptions(rows = []) {
    for (const r of rows) {
      for (const [key, name] of [["counterparty_id", "counterparty_name"], ["cfo_id", "cfo_name"], ["executor_id", "executor_name"]]) {
        if (r[key] != null) knownOptions[key].set(String(r[key]), r[name]);
      }
      for(const [key,name] of [["procurement_employee_id","procurement_employee_name"],["employee_id","employee_name"]])
        if(r[key]!=null)knownOptions.responsible_id.set(String(r[key]),r[name]);
      if(r.contract_id!=null && !knownOptions.contract_id.has(String(r.contract_id))) knownOptions.contract_id.set(String(r.contract_id),r.contract_name);
    }
    for (const [key, { node, empty }] of filterSelects) {
      const entries=[...knownOptions[key]].filter(([v])=>key!=="subproject_id" || !filters.project_id ||
        String(ctx.ref().projects?.find(p=>String(p.id)===v)?.parent_id)===filters.project_id);
      const items = [["", empty], ...entries.sort((a, b) => a[1].localeCompare(b[1], "ru"))];
      node.replaceChildren(...items.map(([v, t]) => el("option", { value: v, selected: v === filters[key] }, t)));
    }
  }

  /** Загрузка заявок из Excel (docs/TZ.md, «Детали 34.1»): черновики; ошибка в строке — не грузится ничего. */
  function excelButtons() {
    const input = el("input", { type: "file", accept: ".xlsx", hidden: true, "aria-label": "Файл заявок" });
    input.addEventListener("change", async () => {
      const file = input.files[0];
      input.value = "";
      if (!file) return;
      let r;
      try {
        r = await api.upload(`/api/organizations/${ctx.org().id}/asset-requests/import`, file);
      } catch (err) {
        toast(err.message, "error");
        return;
      }
      const dialog = el("dialog", { class: "dialog wide" },
        el("h2", {}, r.errors.length ? `Заявки не загружены: ${file.name}` : `Заявки загружены: ${file.name}`),
        el("ul", {},
          el("li", {}, `Строк в файле: ${r.rows}`),
          r.errors.length
            ? el("li", {}, "Есть ошибки — не загружено ничего. Исправьте строки и загрузите файл снова.")
            : el("li", {}, `Создано черновиков: ${r.created.length}` + (r.created.length ? ` (№ ${r.created[0]}–${r.created[r.created.length - 1]})` : ""))),
        ...(r.errors.length ? [el("h3", {}, `Строки с ошибками: ${r.errors.length}`),
          el("ul", { class: "error-list" }, ...r.errors.map((e) => el("li", {}, `Строка ${e.row}: ${e.error}`)))] : []),
        el("div", { class: "form-actions" }, el("button", { type: "button", onclick: () => dialog.close() }, "Понятно")));
      document.body.append(dialog);
      dialog.addEventListener("close", () => dialog.remove());
      dialog.showModal();
      if (!r.errors.length) load();
    });
    return [
      el("button", { type: "button", class: "secondary", onclick: () => api.download(
        `/api/organizations/${ctx.org().id}/asset-requests/template.xlsx`, "zayavki_na_imushchestvo.xlsx")
        .catch((err) => toast(err.message, "error")) }, "Шаблон Excel"),
      el("button", { type: "button", class: "secondary", onclick: () => input.click() }, "Загрузить из Excel"),
      input,
    ];
  }

  async function load() {
    const version = ++loadVersion;
    const orgId = ctx.org().id;
    const p = new URLSearchParams();
    if (filter.startsWith("stage:")) p.set("stage", columnStages(filter.slice(6)).join(","));
    else if (filter === "to_act") p.set("to_act", "true");
    else if (filter === "over") p.set("budget", "over");
    else if (filter) p.set("status", filter);
    if (mine) p.set("mine", "true");
    for (const [key, value] of Object.entries(filters)) if (value) p.set(key, value);
    let rows;
    try {
      rows = await api.get(`/api/organizations/${orgId}/asset-requests?${p}`);
    } catch (err) {
      if (version !== loadVersion || orgId !== ctx.org().id) return;
      currentRows=[];
      selectionChanged();
      listBox.replaceChildren(el("p", { class: "error" }, err.message));
      return;
    }
    if (version !== loadVersion || orgId !== ctx.org().id) return;
    currentRows=rows;
    legalStaff=rows.some(r=>r.workflow_permissions?.legal);
    for(const id of selectedIds) if(!rows.some(r=>r.id===id))selectedIds.delete(id);
    selectionChanged();
    refreshFilterOptions(rows);
    if (viewMode === "kanban") { renderKanban(rows); return; }
    if (!rows.length) {
      listBox.replaceChildren(el("p", { class: "muted" }, p.size ? "По выбранным фильтрам заявок нет." : "Заявок пока нет."));
      return;
    }
    listBox.replaceChildren(filter === "over" ? overSummary(rows) : "", el("div",{class:"asset-request-table"},el("table", { class: "recon requests asset-requests" },
      el("thead", {}, el("tr", {}, ...[...(canBulk()?["Выбор"]:[]),"№", "Дата", "Что нужно", "ЦФО", "Когда нужно", "Поставщик", "Закупка", "Сумма", "Бюджет", "Поставка", "Статус", "Действие"]
        .map((t) => el("th", {}, t)))),
      el("tbody", {}, ...rows.map((r) => {
        const tr = el("tr", { "data-number": r.number },
          canBulk() ? el("td",{},selectionBox(r)) : "",
          el("td", {}, String(r.number)),
          el("td", {}, ruDate(r.created_at.slice(0, 10))),
          el("td", {}, `${r.name} × ${r.quantity}`, r.model_name && r.model_name !== r.name ? el("div", { class: "muted small" }, r.model_name) : ""),
          el("td", {}, r.cfo_name, r.executor_name ? el("div", { class: "muted small" }, `закупает: ${r.executor_name}`) : ""),
          el("td", {}, r.needed_on ? ruDate(r.needed_on) : ""),
          el("td", {}, r.counterparty_name, r.contract_name ? el("div",{class:"muted small"},"Договор "+r.contract_name) : ""),
          el("td", {}, r.purchase_kind_title, r.lease_total_share!=null
            ? el("div",{class:"muted small"},"Доля по договору · "+money(r.lease_total_share)+" ₽")
            : r.purchase_kind === "leasing" && r.lease_payment ? el("div", { class: "muted small" }, `${money(r.lease_payment)} × ${r.lease_months ?? "?"} мес.${r.lease_pending ? " (ориентир)" : ""}`) : ""),
          el("td", { class: "num" }, r.total ? money(r.total) : r.amount ? `≈ ${money(r.amount)}` : ""),
          el("td", {}, budgetBadge(r)),
          el("td", {}, r.delivered_on ? `доставлено ${ruDate(r.delivered_on)}` : r.expected_on ? `ожидается ${ruDate(r.expected_on)}` : "",
            r.received_quantity ? el("div", { class: "muted small" }, `принято ${r.received_quantity} из ${r.quantity}`) : ""),
          el("td", {}, el("span", { class: `badge areq-${r.status}` }, r.status_title),
            r.lease_pending ? el("div", { class: "lease-pending small" }, "ждём договор лизинга") : "",
            r.step_title ? el("div", { class: "muted small" }, `у: ${r.step_title}`) : ""),
          el("td", { class: "req-actions" }, actions(r)));
        tr.addEventListener("click", (e) => { if (!e.target.closest("select, button, input, label")) openCard(r); });
        return tr;
      })))));
    selectionChanged();
  }

  function renderKanban(rows) {
    const closed = new Set(["received","trash","rejected"]);
    const columns = PROCUREMENT_COLUMNS.filter(([key]) => showClosed || !closed.has(key) || filter === `stage:${key}`);
    boardScroll = listBox.querySelector(".asset-kanban")?.scrollLeft ?? boardScroll;
    const board = el("div", {class:"asset-kanban",tabindex:"0", "aria-label":"Канбан заявок на имущество"});
    const track=el("div",{class:"asset-kanban-track"});board.append(track);
    const dropAction = (r,key) => {
      const s=r.workflow_stage,p=r.workflow_permissions||{};
      if (key===procurementColumn(s)) return null;
      if(p.admin) {
        const earlier=(r.return_stages||[]).filter(stage=>procurementColumn(stage)===key);
        if(earlier.length)return ["wf-return",earlier.at(-1)];
      }
      if(s==="draft" && key==="ceo" && r.can_edit) return ["submit"];
      if(s==="ceo_review" && key==="selection" && p.ceo) return ["wf-ceo","selection"];
      if(s==="selection" && key==="ceo" && p.buyer) return ["wf-submit"];
      if(s==="offer_review" && key==="funding" && p.ceo) return ["wf-review","approve"];
      if(s==="offer_review" && key==="selection" && p.ceo) return ["wf-review","selection"];
      if(s==="financing" && key==="ordered" && p.cfo) return ["wf-finance"];
      if(s==="legal_review" && key==="ordered" && p.legal) return ["wf-legal"];
      if(["waiting","rejected","trash"].includes(key)) {
        if(s==="ceo_review" && p.ceo) return ["wf-ceo",key];
        if(s==="offer_review" && p.ceo) return ["wf-review",key];
        if(["financing","legal_review"].includes(s) && (s==="financing" ? p.cfo : p.legal) && key!=="trash") return ["wf-hold",key];
      }
      if(["waiting","trash","rejected"].includes(s) && p.ceo && key==="selection") return ["wf-ceo","selection"];
      if(s==="ordered" && key==="delivery" && r.can_delivery) return ["delivery"];
      if(["ordered","shipped","delivered"].includes(s) && key==="received" && r.can_receive) return ["receive"];
      return null;
    };
    for (const [key,title] of columns) {
      const group = rows.filter(r => procurementColumn(r.workflow_stage || r.status) === key);
      const column=el("section", {class:`kanban-column stage-${key}`, "aria-label": title,
        ondragover:e=>{if(dragged && dropAction(dragged,key)){e.preventDefault();e.dataTransfer.dropEffect="move";e.currentTarget.classList.add("drop-target");}},
        ondragleave:e=>{if(!e.currentTarget.contains(e.relatedTarget))e.currentTarget.classList.remove("drop-target");},
        ondrop:e=>{e.preventDefault();e.currentTarget.classList.remove("drop-target");const r=dragged;dragged=null;const a=r&&dropAction(r,key);
          if(!a)return; if(a[0].startsWith("wf-"))procurement.run(r,a[0],{decision:a[1],stage:a[1]});else run(r,a[0]);}},
        el("h2",{},title,el("span",{class:"kanban-count"},String(group.length))),
        ...group.map(r => el("article",{class:"kanban-card","data-number":r.number,draggable:"true",
          ondragstart:e=>{dragged=r;e.dataTransfer.setData("text/plain",String(r.id));e.dataTransfer.effectAllowed="move";
            for(const c of track.children)c.classList.toggle("drop-available",Boolean(dropAction(r,c.dataset.column)));},
          ondragend:()=>{dragged=null;for(const c of track.children)c.classList.remove("drop-available","drop-target");}},
          el("div",{class:"kanban-meta"},selectionBox(r),` № ${r.number} · ${ruDate(r.created_at.slice(0,10))}`),
          key==="delivery" ? el("span",{class:"badge"},(r.workflow_stage||r.status)==="shipped" ? "Отгружено" :
            "Доставлено" + (r.delivered_on ? " " + ruDate(r.delivered_on) : "")) : "",
          ["ceo","funding"].includes(key) ? el("span",{class:"badge"},r.workflow_stage==="ceo_review" ? "Направление в подбор" :
            r.workflow_stage==="offer_review" ? "Утверждение варианта" : r.workflow_stage==="financing" ? "Решение CFO" : "Ожидает юристов ЦФУ 2.5") : "",
          el("button",{type:"button",class:"kanban-title",onclick:()=>openCard(r)},`${r.name} × ${r.quantity}`),
          el("p",{},r.cfo_name), r.executor_name ? el("p",{class:"muted small"},`ЦФУ: ${r.executor_name}`) : "",
          el("p",{class:"small"},`Закупка: ${r.procurement_employee_name || "ответственный не назначен"}`),
          r.counterparty_name ? el("p",{class:"small"},r.counterparty_name) : "",
          r.contract_name ? el("p",{class:"small"},"Договор "+r.contract_name) : "",
          el("strong",{},r.total ? `${money(r.total)} ₽` : r.amount ? `≈ ${money(r.amount)} ₽` : "Стоимость уточняется"),
          r.needed_on ? el("p",{class:"small"},`Нужно: ${ruDate(r.needed_on)}`) : "",
          r.expected_on ? el("p",{class:"small"},`Срок поставки: ${ruDate(r.expected_on)}`) : "",
          ...(r.payment_plan||[]).map(p=>el("p",{class:"small"},`${p.status==="paid"?"Оплачено":"План оплаты"}: ${ruDate(p.status==="paid"&&p.paid_on?p.paid_on:p.pay_date)} · ${money(p.amount)} ₽`)),
          !(r.payment_plan||[]).length && r.pay_date ? el("p",{class:"small"},`План оплаты: ${ruDate(r.pay_date)}`) : "",
          r.selected_offer_id ? el("span",{class:"badge"},"Вариант выбран") : "",
          el("div",{class:"kanban-actions"},actions(r)))),
        !group.length ? el("p",{class:"muted small"},"Нет заявок") : "");
      column.dataset.column=key;track.append(column);
    }
    const scroll = direction => board.scrollBy({left:direction*Math.max(300,board.clientWidth*.8),behavior:"smooth"});
    board.addEventListener("scroll",()=>{boardScroll=board.scrollLeft;});
    board.addEventListener("keydown",e=>{if(e.target===board && ["ArrowLeft","ArrowRight"].includes(e.key)){
      e.preventDefault();scroll(e.key==="ArrowLeft"?-1:1);}});
    listBox.replaceChildren(filter === "over" && rows.length ? overSummary(rows) : "",
      el("div",{class:"kanban-navigation"},el("button",{type:"button",class:"secondary",onclick:()=>scroll(-1),"aria-label":"Прокрутить канбан влево"},"← Влево"),
        el("span",{class:"muted small"},"Перетаскивайте карточки между доступными колонками"),
        el("button",{type:"button",class:"secondary",onclick:()=>scroll(1),"aria-label":"Прокрутить канбан вправо"},"Вправо →")),
      !rows.length ? el("p",{class:"muted"},"По выбранным фильтрам заявок нет.") : "",board);
    board.scrollLeft=boardScroll;
    selectionChanged();
  }

  function budgetBadge(r) {
    const what = r.project_name || r.budget_article_name;
    const kind = r.cost_kind ? el("div", { class: "muted small" }, `${r.cost_kind === "invest" ? "инвест." : "расход"}${what ? `: ${what}` : ""}`) : "";
    if (!r.budget_mark) return kind;
    return el("span", {}, el("span", { class: `badge budget-${r.budget_mark}`, title: r.budget_comment || "" },
      r.budget_mark_title + (r.budget_manual ? " (вручную)" : ""),
      r.budget_excess ? el("div", { class: "small" }, `+${money(r.budget_excess)}`) : ""), kind);
  }

  // расчёт бюджета словами (21.3): план, факт, другие заявки, остаток, лимит проекта
  function budgetCalc(r) {
    if (r.budget_plan === null) return "плана на этот месяц нет";
    return `план ${money(r.budget_plan)}${r.budget_fact !== null ? `, факт ${money(r.budget_fact)}` : ""}, другие заявки ${money(r.budget_used)}, `
      + `остаток ${money(r.budget_remaining)}, заявка ${money(r.amount)}`
      + (r.budget_limit_left !== null ? `; остаток лимита проекта ${money(r.budget_limit_left)}` : "");
  }

  // вид затрат, инвестпроект и статья — поля формы заявки и окна «Вид затрат…»
  const loadBudgetOptions = () => api.get(`/api/organizations/${ctx.org().id}/asset-requests/budget-options`);
  const costFields = (opts) => [
    { name: "cost_kind", label: "Вид затрат", type: "select", options: COST_KINDS },
    ...projectFields(opts.projects),
    { name: "budget_article_id", label: "Статья", type: "select", options: [["", "— не указано —"]] },
  ];
  function wireCost(form, opts, value) {
    const projectControls = wireProjectFields(form, opts.projects, null, () => form.elements.cost_kind.value === "invest");
    const nodes = (name) => {
      const input = form.elements[name];
      return [form.querySelector(`label[for="${input.id}"]`), input].filter(Boolean);
    };
    const toggle = () => {
      const kind = form.elements.cost_kind.value;
      projectControls.refresh();
      nodes("budget_article_id").forEach((n) => { n.hidden = !kind; });
      const list = kind === "invest" ? options(opts.invest_articles, (a) => a.name, "— любая статья вложений —")
        : options(opts.opex_articles, (a) => a.name, "— выберите статью расходов —");
      const current = form.elements.budget_article_id.value || value;
      form.elements.budget_article_id.replaceChildren(...list.map(([v, t]) => el("option", { value: v, selected: v === current }, t)));
      form.querySelector(`label[for="${form.elements.budget_article_id.id}"]`).firstChild.textContent =
        kind === "invest" ? "Статья вложений" : "Статья расходов ОПиУ";
    };
    form.elements.cost_kind.addEventListener("change", () => { form.elements.budget_article_id.value = ""; toggle(); });
    toggle();
  }
  const costBody = (v) => ({ cost_kind: v.cost_kind || null, project_id: v.cost_kind === "invest" ? projectValue(v) : null,
    budget_article_id: idOrNull(v.budget_article_id) });

  async function setCost(r) {
    let opts;
    try {
      opts = await loadBudgetOptions();
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const dialog = openForm({ title: `Вид затрат: заявка № ${r.number}`, fields: costFields(opts),
      values: { cost_kind: r.cost_kind ?? "", project_id: String(r.project_id ?? "") },
      extra: el("p", { class: "muted small" }, "Бюджет заявки пересчитается: инвестиционная — план вложений проекта на месяц "
        + "и остаток лимита проекта, операционная — план расходов ОПиУ ветки ЦФО по статье минус факт."),
      submitText: "Сохранить",
      onSubmit: async (v) => { await api.post(`/api/asset-requests/${r.id}/cost`, costBody(v)); await load(); } });
    wireCost(dialog.querySelector("form"), opts, String(r.budget_article_id ?? ""));
  }

  // сверх бюджета — отдельно: по ЦФО бюджета, сколько заявок и насколько сверх
  function overSummary(rows) {
    const groups = new Map();
    for (const r of rows) {
      const key = r.budget_cfo_name || r.cfo_name || "—";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(r);
    }
    const line = (title, list) => el("tr", {}, el("td", {}, title), el("td", { class: "num" }, String(list.length)),
      el("td", { class: "num" }, money(sumMoney(list.map((r) => r.amount ?? "0")))),
      el("td", { class: "num" }, money(sumMoney(list.map((r) => r.budget_excess ?? "0")))));
    return el("div", { class: "over-summary" }, el("h3", {}, "Сверх бюджета по ЦФО"),
      el("table", { class: "recon" },
        el("thead", {}, el("tr", {}, ...["ЦФО бюджета", "Заявок", "Сумма заявок", "Сверх бюджета"].map((t) => el("th", {}, t)))),
        el("tbody", {}, ...[...groups].map(([k, list]) => line(k, list)),
          el("tr", { class: "row-key" }, ...line("Итого", rows).children))));
  }

  function actions(r) {
    const list = [];
    if (r.workflow_stage) {
      list.push(...procurement.actions(r));
      if (r.workflow_stage === "draft" && r.can_edit) list.unshift(["edit","Изменить"],["submit","Передать CEO"]);
      if (r.can_delete) list.push(["delete","Удалить"]);
      if (r.can_delivery && ["ordered","shipped"].includes(r.workflow_stage)) {
        if (r.workflow_stage === "ordered") list.push(["shipped","Отгружено"]);
        list.push(["delivered","Доставлено…"]);
      }
      if (r.can_receive) list.push(["receive","Принять…"]);
      return actionMenu(r,list);
    }
    const editable = EDITABLE.includes(r.status);
    const step = r.route.find((s) => s.state === "current")?.key;
    if (editable && r.can_edit) list.push(["edit", "Изменить"], ["submit", "Подать на согласование"]);
    if (r.can_delete) list.push(["delete", "Удалить"]);
    if (r.status === "pending" && r.can_edit) list.push(["recall", "Отозвать"]);
    if (r.can_act && step === "fd") list.push(["approve", "Принять решение…"]);
    else if (r.can_act) list.push(["step", "Согласовать"]);
    if (r.status === "pending" && (r.can_act || can("supervise"))) list.push(["revise", "Вернуть на доработку"], ["reject", "Отклонить"]);
    if (r.can_mark) list.push(["mark", "Отметка о бюджете…"]);
    if (OPEN.includes(r.status) && can("supervise")) list.push(["cost", "Вид затрат…"]);
    if (r.lease_pending && can("supervise")) list.push(["lease", "Заполнить лизинг…"]);
    if (r.purchase_kind === "leasing" && r.contract_id && !r.lease_pending && r.status !== "cancelled" && can("supervise")) {
      list.push(["unlease", "Снять сведения о лизинге"]);
    }
    if (r.status === "approved" && can("supervise")) list.push(["unapprove", "Вернуть на решение"]);
    if (r.can_delivery) {
      if (r.status === "approved") list.push(["ordered", "Заказано"]);
      if (r.status !== "shipped") list.push(["shipped", "Отгружено"]);
      list.push(["delivered", "Доставлено…"]);
    }
    if (r.can_receive) list.push(["receive", "Принять…"]);
    if (["pending", "approved", "ordered", "shipped", "delivered"].includes(r.status) && can("supervise") && !r.received_quantity) {
      list.push(["cancel", "Отменить закупку"]);
    }
    if (can("supervise")) list.push(["status", "Сменить статус вручную…"]);
    if (!list.length) return "";
    return actionMenu(r,list);
  }

  function actionMenu(r,list) {
    const menu = el("select", { class: "action-menu", "aria-label": `Действие с заявкой ${r.number}` },
      el("option", { value: "" }, "Действие…"), ...list.map(([v, t]) => el("option", { value: v }, t)));
    menu.addEventListener("change", () => { const v = menu.value; menu.value = ""; run(r, v); });
    return menu;
  }

  async function post(r, action, body) {
    try {
      await api.post(`/api/asset-requests/${r.id}/${action}`, body);
      await load();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function run(r, action) {
    if (action === "wf-details") return openCard(r);
    if (action.startsWith("wf-")) return procurement.run(r,action);
    if (action === "edit") editRequest(r);
    else if (action === "status") openManualStatus("asset-requests", r, load);
    else if (action === "delete") {
      const message = `Удалить заявку № ${r.number}?`
        + (EDITABLE.includes(r.status) ? "" : " Неоплаченные заявки на оплату удалятся. Оплаченные и отправленные в банк платежи и операции журнала сохранятся.");
      if (confirm(message)) api.delete(`/api/asset-requests/${r.id}`).then(load).catch((err) => toast(err.message, "error"));
    } else if (["submit", "recall", "unapprove", "ordered", "shipped"].includes(action)) {
      post(r, ["ordered", "shipped"].includes(action) ? "delivery" : action, ["ordered", "shipped"].includes(action) ? { status: action } : undefined);
    } else if (action === "approve") decide(r);
    else if (action === "step") {
      openForm({ title: `Согласовать заявку № ${r.number}: ${r.name} × ${r.quantity}`,
        fields: [{ name: "comment", label: "Комментарий (необязательно)", type: "textarea" }], submitText: "Согласовать",
        onSubmit: async (v) => { await api.post(`/api/asset-requests/${r.id}/approve-step`, { comment: v.comment ?? "" }); await load(); } });
    } else if (action === "mark") markBudget(r);
    else if (action === "cost") setCost(r);
    else if (action === "lease") fillLease(r);
    else if (action === "unlease") {
      if (confirm(`Снять сведения о лизинге по заявке № ${r.number}? Платёж заявки уйдёт из платежа договора.`)) {
        api.delete(`/api/asset-requests/${r.id}/lease`).then(load).catch((err) => toast(err.message, "error"));
      }
    }
    else if (["reject", "cancel", "revise"].includes(action)) {
      const titles = { reject: ["Отклонить", "Отклонить"], cancel: ["Отменить закупку по", "Отменить закупку"], revise: ["Вернуть на доработку", "Вернуть"] };
      openForm({ title: `${titles[action][0]} заявку № ${r.number}`,
        fields: [{ name: "reason", label: action === "revise" ? "Что доработать" : "Причина", type: "textarea", required: true }], submitText: titles[action][1],
        onSubmit: async (v) => { await api.post(`/api/asset-requests/${r.id}/${action}`, { reason: v.reason }); await load(); } });
    } else if (action === "receive") receive(r);
    else if (action === "delivery") {
      const dialog=openForm({title:"Поставка по заявке № " + r.number,fields:[
        {name:"status",label:"Состояние поставки",type:"select",options:[["shipped","Отгружено"],["delivered","Доставлено"]]},
        {name:"on",label:"Дата доставки",type:"date"}],values:{on:new Date().toISOString().slice(0,10)},
        onSubmit:async v=>{await api.post("/api/asset-requests/"+r.id+"/delivery",
          {status:v.status,on:v.status==="delivered"?v.on:null});await load();}});
      const form=dialog.querySelector("form");
      const update=()=>{
        const delivered=form.elements.status.value==="delivered";
        form.elements.on.required=delivered;
        form.elements.on.hidden=form.querySelector('label[for="f-on"]').hidden=!delivered;
      };
      form.elements.status.addEventListener("change",update);update();
    }
    else if (action === "delivered") {
      openForm({ title: `Доставлено: заявка № ${r.number}`, fields: [{ name: "on", label: "Дата доставки", type: "date", required: true }],
        values: { on: new Date().toISOString().slice(0, 10) }, submitText: "Отметить",
        onSubmit: async (v) => { await api.post(`/api/asset-requests/${r.id}/delivery`, { status: "delivered", on: v.on }); await load(); } });
    }
  }

  // отметка о бюджете вручную (финансовый директор) или снова по расчёту
  function markBudget(r) {
    const calc = budgetCalc(r);
    openForm({ title: `Отметка о бюджете: заявка № ${r.number}`,
      fields: [
        { name: "mark", label: "Отметка", type: "select", options: [["", "По расчёту"], ["within", "В рамках бюджета"], ["over", "Сверх бюджета"]] },
        { name: "comment", label: "Почему вручную", type: "textarea" },
      ],
      extra: el("p", { class: "muted small" }, `Расчёт (${r.budget_cfo_name || r.cfo_name}): ${calc}.`
        + " Сверх бюджета заявку согласует CEO, в рамках — сразу финансовый директор."),
      values: { mark: r.budget_manual ? r.budget_mark : "", comment: r.budget_comment },
      submitText: "Сохранить",
      onSubmit: async (v) => {
        await api.post(`/api/asset-requests/${r.id}/budget`, { mark: v.mark || null, comment: v.comment ?? "" });
        await load();
      },
    });
  }

  // сведения о лизинге, когда появился договор (21.2): договор (выбрать или новый) и платёж по этой заявке;
  // у договора, где лизинг уже заполнен, срок, первый платёж, счёт и статья — общие
  async function fillLease(r) {
    let ref;
    let leases;
    try {
      [ref, leases] = await Promise.all([loadReferences(ctx.org().id), api.get(`/api/organizations/${ctx.org().id}/leasing`)]);
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const own = leases.filter((c) => c.legal_entity_id === r.legal_entity_id && c.is_active);
    const label = (c) => `${c.title} — ${c.counterparty_name}` + (c.payment ? ` (${money(c.payment)} в мес. × ${c.months})` : "");
    const banks = options(ref.bankAccounts.filter((b) => b.legal_entity_id === r.legal_entity_id), (b) => `${b.name} ··${b.number.slice(-4)}`);
    const articles = ref.leafArticles.filter((a) => a.is_active && a.is_cash_flow && a.cash_flow_direction === "outflow" && !a.is_transfer);
    const dialog = openForm({
      title: `Лизинг по заявке № ${r.number}: ${r.model_name || r.name} × ${r.quantity}`,
      fields: [
        { name: "contract_id", label: "Договор лизинга", type: "select", options: [["", "— новый договор —"], ...own.map((c) => [String(c.id), label(c)])] },
        { name: "counterparty_id", label: "Лизингодатель", type: "select", options: options(ref.counterparties, (c) => c.name) },
        { name: "number", label: "№ договора" },
        { name: "contract_date", label: "Дата договора", type: "date" },
        { name: "lease_payment", label: "Платёж по этой заявке в месяц, ₽", required: true, placeholder: "0,00" },
        { name: "lease_basis_price", label: "Цена за единицу для распределения стоимости, ₽" },
        { name: "lease_months", label: "Срок, месяцев", type: "number" },
        { name: "pay_date", label: "Дата первого платежа", type: "date" },
        { name: "bank_account_id", label: "Расчётный счёт", type: "select", options: banks },
        { name: "article_id", label: "Статья ДДС", type: "select", options: options(articles, (a) => ref.articleLabel.get(a.id)) },
      ],
      values: { lease_payment: r.lease_payment ? money(r.lease_payment) : "", lease_months: r.lease_months ? String(r.lease_months) : "",
        article_id: String(ref.articleByKey.get("asset_purchase")?.id ?? "") },
      extra: el("p", { class: "muted small" }, "При общих условиях стоимость договора делится по цене и количеству. "
        + "При прежнем расчёте платёж договора увеличивается на платёж этой заявки."),
      submitText: "Сохранить",
      onSubmit: async (v) => {
        const body = { lease_payment: parseNumber(v.lease_payment) };
        if (v.contract_id) body.contract_id = Number(v.contract_id);
        else Object.assign(body, { counterparty_id: idOrNull(v.counterparty_id), number: v.number ?? "", contract_date: v.contract_date || null });
        const existing = own.find((c) => String(c.id) === v.contract_id);
        if (existing?.shared && !r.price) body.lease_basis_price=parseNumber(v.lease_basis_price);
        if (!existing?.payment) {
          Object.assign(body, { lease_months: v.lease_months ? Number(v.lease_months) : null, pay_date: v.pay_date || null,
            bank_account_id: idOrNull(v.bank_account_id), article_id: idOrNull(v.article_id) });
        }
        await api.post(`/api/asset-requests/${r.id}/lease`, body);
        toast("Лизинг заполнен: платёж — в периодических платежах календаря");
        await load();
      },
    });
    const form = dialog.querySelector("form");
    const nodes = (name) => {
      const input = form.elements[name];
      return [form.querySelector(`label[for="${input.id}"]`), input].filter(Boolean);
    };
    const toggle = () => {
      const existing = own.find((c) => String(c.id) === form.elements.contract_id.value);
      form.elements.lease_payment.required=!existing?.shared;
      form.elements.lease_basis_price.required=!!existing?.shared && !r.price;
      nodes("lease_basis_price").forEach(x=>{x.hidden=!form.elements.lease_basis_price.required;});
      nodes("lease_payment").forEach(x=>{x.hidden=!!existing?.shared;});
      ["counterparty_id", "number", "contract_date"].forEach((n) => nodes(n).forEach((x) => { x.hidden = Boolean(existing); }));
      ["lease_months", "pay_date", "bank_account_id", "article_id"].forEach((n) => nodes(n).forEach((x) => { x.hidden = Boolean(existing?.payment); }));
    };
    form.elements.contract_id.addEventListener("change", toggle);
    toggle();
  }

  // приёмка: каждая принятая штука — единица имущества в реестре (шаг 19.3)
  function receive(r) {
    const ref = ctx.ref();
    const left = r.quantity - r.received_quantity;
    let documentId=null;
    const documentFile=el("input",{type:"file",required:Boolean(r.workflow_stage),accept:".pdf,.doc,.docx,.xls,.xlsx,.jpg,.jpeg,.png",
      "aria-label":"Файл документа поставщика"});
    documentFile.addEventListener("change",()=>{documentId=null;});
    openForm({
      title: `Приёмка по заявке № ${r.number}: ${r.model_name || r.name}`,
      fields: [
        { name: "received_on", label: "Дата приёмки", type: "date", required: true },
        { name: "quantity", label: `Сколько принято (осталось принять: ${left})`, type: "number", required: true },
        ...(r.workflow_stage ? [{name:"document_number",label:"Номер документа поставщика",required:true},
          {name:"document_date",label:"Дата документа поставщика",type:"date",required:true}] : []),
        { name: "employee_id", label: "Кто принял", type: "select", options: options(ref.employees, (e) => e.full_name) },
        { name: "cfo_id", label: "Место (ЦФО)", type: "select", options: options(ref.cfos, (c) => ref.cfoLabel.get(c.id)) },
        { name: "warehouse_id", label: "Склад", type: "select", options: options(ref.warehouses, (w) => w.name) },
        { name: "mol_id", label: "МОЛ", type: "select", options: options(ref.employees, (e) => e.full_name) },
        { name: "status", label: "Статус", type: "select", options: [["stock", "На складе"], ["in_use", "В эксплуатации"]] },
        { name: "discrepancy", label: "Расхождения (недостача, брак, пересорт)", type: "textarea" },
      ],
      values: { received_on: new Date().toISOString().slice(0, 10), quantity: String(left), employee_id: String(r.employee_id ?? ""),
        cfo_id: String(r.cfo_id ?? ""), mol_id: String(r.employee_id ?? ""), status: "stock" },
      submitText: "Принять",
      extra:r.workflow_stage ? el("div",{},el("p",{class:"muted small"},"Создастся одна карточка имущества на принятую партию. Остаток заявки можно принять отдельно."),
        el("label",{},"Документ поставщика — обязательный файл до 10 МБ",documentFile)) : null,
      onSubmit: async (v) => {
        if (r.workflow_stage && !documentId) {
          const file=documentFile.files[0];
          if (!file) throw new Error("Приложите документ поставщика");
          documentId=(await api.upload(`/api/asset-requests/${r.id}/workflow/files?kind=supply&filename=${encodeURIComponent(file.name)}`,file)).id;
        }
        const res = await api.post(`/api/asset-requests/${r.id}/receive`, {
          received_on: v.received_on, quantity: Number(v.quantity), employee_id: idOrNull(v.employee_id),
          cfo_id: idOrNull(v.cfo_id), warehouse_id: idOrNull(v.warehouse_id), mol_id: idOrNull(v.mol_id),
          status: v.status, discrepancy: v.discrepancy ?? "",
          document_number:v.document_number||"",document_date:v.document_date||null,supplier_document_id:documentId,
        });
        const numbers = res.receipts.at(-1)?.numbers ?? [];
        toast(`Принято: ${v.quantity} шт., карточек: ${numbers.length} (${numbers[0]}${numbers.length > 1 ? ` — ${numbers.at(-1)}` : ""}) — в реестре имущества`);
        await load();
      },
    });
  }

  async function editRequest(r) {
    const ref = ctx.ref();
    let opts;
    try {
      opts = await loadBudgetOptions();
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const dialog = openForm({
      title: r ? `Заявка на имущество № ${r.number}` : "Новая заявка на имущество",
      fields: [
        { name: "name", label: "Что нужно", required: true, placeholder: "Холодильник для магазина" },
        { name: "quantity", label: "Количество", type: "number", required: true },
        { name: "category_id", label: "Категория", type: "select", options: options(ref.categories, (c) => c.name) },
        // ЦФО обязателен: не выбран — вся компания (22.4); руководитель ЦФО выбирает ЦФО своей ветки
        { name: "cfo_id", label: "Для какого ЦФО", type: "select",
          options: options(ref.cfos, (c) => ref.cfoLabel.get(c.id), ctx.org().cfo_scope ? "— выберите —" : "— вся компания —"),
          required: Boolean(ctx.org().cfo_scope) },
        { name: "legal_entity_id", label: "Юрлицо", type: "select", options: options(ref.entities, (e) => e.short_name) },
        { name: "needed_on", label: "Когда нужно (по бюджету этого месяца проверяется заявка)", type: "date" },
        { name: "expected_on", label: "Плановый срок поставки", type: "date" },
        { name: "executor_id", label: "Кто закупает", type: "select",
          options: options(ref.executors ?? [], (e) => e.name, ctx.org().role === "executor_head" ? "— мой ЦФУ —" : "— сам ЦФО —") },
        { name: "estimated_price", label: "Ориентир цены за единицу, ₽", placeholder: "0,00" },
        { name: "procurement_employee_id", label: "Предлагаемый ответственный за закупку", type: "select",
          options: options(ref.employees, e => e.full_name, "— назначит CEO —") },
        ...costFields(opts),
        { name: "justification", label: "Зачем (обоснование)", type: "textarea" },
      ],
      values: r ? { ...Object.fromEntries(Object.entries(r).map(([k, v]) => [k, v === null ? "" : String(v)])),
        estimated_price: r.estimated_price ? money(r.estimated_price) : "" } : { quantity: "1" },
      submitText: r ? "Сохранить" : "Создать",
      onSubmit: async (v) => {
        const body = { name: v.name, quantity: Number(v.quantity || 1), category_id: idOrNull(v.category_id),
          cfo_id: idOrNull(v.cfo_id), legal_entity_id: idOrNull(v.legal_entity_id), needed_on: v.needed_on || null,
          expected_on: v.expected_on || null,
          executor_id: idOrNull(v.executor_id),
          procurement_employee_id: idOrNull(v.procurement_employee_id),
          estimated_price: v.estimated_price ? parseNumber(v.estimated_price) : null, justification: v.justification ?? "",
          ...costBody(v) };
        if (r) await api.put(`/api/asset-requests/${r.id}`, body);
        else await api.post(`/api/organizations/${ctx.org().id}/asset-requests`, body);
        await load();
      },
    });
    wireCost(dialog.querySelector("form"), opts, String(r?.budget_article_id ?? ""));
  }

  async function decide(r) {
    let ref;
    try {
      ref = await loadReferences(ctx.org().id);
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const entityId = String(r.legal_entity_id ?? ref.entities.find((e) => e.is_active)?.id ?? "");
    const contracts = (cp, le) => options(ref.contracts.filter((c) => String(c.counterparty_id) === cp && String(c.legal_entity_id) === le),
      (c) => c.name || `№ ${c.number}`, "— без договора —");
    const banks = (le) => options(ref.bankAccounts.filter((b) => String(b.legal_entity_id) === le), (b) => `${b.name} ··${b.number.slice(-4)}`);
    const articles = ref.leafArticles.filter((a) => a.is_active && a.is_cash_flow && a.cash_flow_direction === "outflow" && !a.is_transfer);
    const dialog = openForm({
      title: `Решение по заявке № ${r.number}: ${r.name} × ${r.quantity}`,
      fields: [
        { name: "model_name", label: "Наименование (модель)", placeholder: r.name },
        { name: "legal_entity_id", label: "Юрлицо, которое покупает", type: "select", required: true,
          options: ref.entities.filter((e) => e.is_active).map((e) => [String(e.id), e.short_name]) },
        { name: "counterparty_id", label: "Поставщик", type: "select", required: true, options: options(ref.counterparties, (c) => c.name) },
        { name: "contract_id", label: "Договор", type: "select", options: contracts("", entityId) },
        { name: "employee_id", label: "Ответственный", type: "select", options: options(ref.employees, (e) => e.full_name) },
        { name: "purchase_kind", label: "Вариант закупки", type: "select", options: KINDS },
        { name: "price", label: "Цена за единицу, ₽", placeholder: "0,00" },
        { name: "lease_payment", label: "Ориентир платежа лизинга в месяц, ₽", placeholder: "0,00" },
        { name: "lease_months", label: "Ориентир срока лизинга, месяцев", type: "number" },
        { name: "pay_date", label: "Дата оплаты", type: "date", required: true },
        { name: "bank_account_id", label: "Расчётный счёт", type: "select", options: banks(entityId) },
        { name: "article_id", label: "Статья ДДС", type: "select", options: options(articles, (a) => ref.articleLabel.get(a.id)) },
        { name: "expected_on", label: "Ожидаемая дата поставки", type: "date" },
      ],
      values: { model_name: r.name, legal_entity_id: entityId, purchase_kind: "prepay",
        price: r.estimated_price ? money(r.estimated_price) : "", article_id: String(ref.articleByKey.get("asset_purchase")?.id ?? "") },
      submitText: "Принять решение",
      onSubmit: async (v) => {
        const leasing = v.purchase_kind === "leasing";
        await api.post(`/api/asset-requests/${r.id}/approve`, {
          model_name: v.model_name ?? "", legal_entity_id: Number(v.legal_entity_id),
          counterparty_id: leasing ? null : idOrNull(v.counterparty_id),
          contract_id: leasing ? null : idOrNull(v.contract_id), employee_id: idOrNull(v.employee_id), purchase_kind: v.purchase_kind,
          price: v.price ? parseNumber(v.price) : null, pay_date: leasing ? null : v.pay_date || null,
          lease_payment: leasing && v.lease_payment ? parseNumber(v.lease_payment) : null,
          lease_months: leasing && v.lease_months ? Number(v.lease_months) : null,
          bank_account_id: idOrNull(v.bank_account_id), article_id: idOrNull(v.article_id), expected_on: v.expected_on || null,
        });
        toast(leasing ? "Решение принято: лизинг. Когда появится договор — «Заполнить лизинг…»" : "Решение принято: оплата в платёжном календаре");
        await load();
      },
    });
    const form = dialog.querySelector("form");
    const { legal_entity_id: entity, counterparty_id: cp, contract_id: contract, bank_account_id: bank, purchase_kind: kind } = form.elements;
    const refill = (node, items) => node.replaceChildren(...items.map(([v, t]) => el("option", { value: v }, t)));
    const nodes = (name) => {
      const input = form.elements[name];
      return [form.querySelector(`label[for="${input.id}"]`), input,
        input.nextElementSibling?.tagName === "SMALL" ? input.nextElementSibling : null].filter(Boolean);
    };
    // лизинг — только отметка: лизингодатель, договор, платёж и дата — потом, «Заполнить лизинг…» (21.2)
    const toggle = () => {
      const leasing = kind.value === "leasing";
      ["lease_payment", "lease_months"].forEach((n) => nodes(n).forEach((x) => { x.hidden = !leasing; }));
      ["counterparty_id", "contract_id", "pay_date", "bank_account_id"].forEach((n) => nodes(n).forEach((x) => { x.hidden = leasing; }));
      cp.required = !leasing;
      form.elements.pay_date.required = !leasing;
    };
    entity.addEventListener("change", () => { refill(contract, contracts(cp.value, entity.value)); refill(bank, banks(entity.value)); });
    cp.addEventListener("change", () => refill(contract, contracts(cp.value, entity.value)));
    kind.addEventListener("change", toggle);
    toggle();
  }

  async function openCard(r) {
    let item;
    let events;
    try {
      [item, events] = await Promise.all([api.get(`/api/asset-requests/${r.id}`), api.get(`/api/asset-requests/${r.id}/events`)]);
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const field = (title, value) => (value ? el("tr", {}, el("th", {}, title), el("td", {}, value)) : "");
    const dialog = el("dialog", { class: "dialog wide" });
    let workflowPanel;
    try { workflowPanel = await procurement.panel(item, dialog); }
    catch (err) { toast(err.message, "error"); return; }
    dialog.append(
      el("h2", {}, `Заявка на имущество № ${item.number}`),
      el("table", { class: "recon request-card" }, el("tbody", {},
        field("Статус", item.status_title + (item.step_title ? ` — у: ${item.step_title}` : "")
          + (item.reject_reason ? `: ${item.reject_reason}` : "")),
        field("Когда нужно", item.needed_on ? ruDate(item.needed_on) : ""),
        field("Кто закупает", item.executor_name || (item.status !== "draft" ? "сам ЦФО" : "")),
        field("Вид затрат", item.cost_kind_title),
        field("Инвестпроект", item.project_name),
        field(item.cost_kind === "invest" ? "Статья вложений" : "Статья расходов", item.budget_article_name),
        field("Бюджет", item.budget_mark ? `${item.budget_mark_title}${item.budget_manual ? ` (вручную: ${item.budget_comment})` : ""}`
          + ` — ${budgetCalc(item)}${item.budget_cfo_name && item.cost_kind !== "invest" ? ` (${item.budget_cfo_name})` : ""}`
          + (item.budget_excess ? `, сверх на ${money(item.budget_excess)}` : "") : ""),
        field("Что нужно", `${item.name} × ${item.quantity}`), field("Категория", item.category_name),
        field("Для ЦФО", item.cfo_name), field("Юрлицо", item.legal_entity_name), field("Обоснование", item.justification),
        field("Ориентир цены", item.estimated_price ? `${money(item.estimated_price)} ₽ за ед.` : ""),
        field("Наименование (модель)", item.model_name), field(item.purchase_kind === "leasing" ? "Лизингодатель" : "Поставщик", item.counterparty_name),
        field("Договор", item.contract_name), field("Ответственный", item.employee_name),
        field("Вариант закупки", item.purchase_kind_title + (item.lease_pending ? " — ждём договор лизинга" : "")),
        field("Договор лизинга", item.purchase_kind === "leasing" ? item.contract_name : ""),
        field("Цена за единицу", item.price ? `${money(item.price)} ₽` : ""),
        field("Лизинг", item.lease_total_share!=null ? "Доля по договору "+money(item.lease_total_share)+" ₽" :
          item.purchase_kind === "leasing" && item.lease_payment
          ? `${money(item.lease_payment)} ₽ × ${item.lease_months ?? "?"} мес.${item.lease_pending ? " (ориентир)" : ""}` : ""),
        field("Стоимость", item.total ? `${money(item.total)} ₽${item.purchase_kind === "leasing" ? " (с удорожанием)" : ""}` : ""),
        field("Дата оплаты", item.pay_date ? ruDate(item.pay_date) : ""),
        field("Поставка", item.delivered_on ? `доставлено ${ruDate(item.delivered_on)}` : item.expected_on ? `ожидается ${ruDate(item.expected_on)}` : ""),
        field("Подал(а)", item.created_by_name), field("Решение", item.decided_by_name))),
      workflowPanel,
      !item.workflow_stage && item.route.length ? el("h3", {}, "Маршрут согласования") : "",
      !item.workflow_stage && item.route.length ? el("ol", { class: "asset-route" }, ...item.route.map((x) => el("li", { class: `route-${x.state}` },
        x.title, x.state === "done" ? " — согласовано" : x.state === "current" ? " — сейчас у него" : ""))) : "",
      item.receipts.length ? el("h3", {}, `Приёмки (принято ${item.received_quantity} из ${item.quantity})`) : "",
      item.receipts.length ? el("ul", { class: "asset-receipts" }, ...item.receipts.map((x) => el("li", {},
        `${ruDate(x.received_on)} — ${x.quantity} шт.${x.employee_name ? `, принял(а) ${x.employee_name}` : ""}: `
          + `${x.numbers[0] ?? ""}${x.numbers.length > 1 ? ` — ${x.numbers.at(-1)}` : ""}`,
        x.discrepancy ? el("div", { class: "muted small" }, `Расхождения: ${x.discrepancy}`) : "",
        x.document_number ? el("p",{},`Документ поставщика № ${x.document_number}${x.document_date ? ` от ${ruDate(x.document_date)}` : ""}`) : "",
        x.supplier_document_id ? el("button",{type:"button",class:"link",onclick:()=>api.download(`/api/asset-request-documents/${x.supplier_document_id}`,x.supplier_document_name)
          .catch(e=>toast(e.message,"error"))},x.supplier_document_name) : "",
        el("div", { class: "asset-files" },
          ...x.files.map((f) => el("button", { type: "button", class: "link", onclick: () => api.download(`/api/asset-receipt-files/${f.id}`, f.filename)
            .catch((err) => toast(err.message, "error")) }, f.filename)),
          item.can_receive || can("assets_edit") ? receiptFile(x, dialog, item) : "",
          can("assets_edit") ? el("button", { type: "button", class: "link danger", onclick: async () => {
            if (!confirm("Отменить приёмку? Её единицы удалятся из реестра.")) return;
            try {
              await api.delete(`/api/asset-receipts/${x.id}`);
              dialog.close();
              await load();
            } catch (err) {
              toast(err.message, "error");
            }
          } }, "Отменить приёмку") : "")))) : "",
      item.payments.length ? el("h3", {}, item.lease_total_share!=null?"Общие платежи договора в календаре":"Оплаты в платёжном календаре") : "",
      item.payments.length ? el("ul", {}, ...item.payments.map((p) => el("li", {},
        p.lease_part==="advance"?"Первоначальный взнос · ":p.lease_part==="buyout"?"Выкуп · ":"",
        `Заявка на оплату № ${p.number} — ${ruDate(p.pay_date)}, ${money(p.amount)} ₽, ${p.status_title}${p.operation_number ? ` · операция № ${p.operation_number}` : ""}`))) : "",
      el("h3", {}, "История"),
      el("ul", { class: "asset-history" }, ...events.map((e) => el("li", {},
        `${new Date(e.at).toLocaleString("ru-RU")} — ${e.user_name} ${ACTIONS[e.action] ?? e.action}`,
        e.details ? el("div", { class: "muted small" }, e.details) : ""))),
      el("div", { class: "form-actions" }, el("button", { type: "button", class: "secondary", onclick: () => dialog.close() }, "Закрыть")));
    document.body.append(dialog);
    dialog.addEventListener("close", () => dialog.remove());
    dialog.showModal();
  }

  // акт, фото к приёмке
  function receiptFile(receipt, dialog, item) {
    const input = el("input", { type: "file", hidden: true, "aria-label": "Акт или фото приёмки" });
    input.addEventListener("change", async () => {
      const file = input.files[0];
      if (!file) return;
      try {
        await api.upload(`/api/asset-receipts/${receipt.id}/files?filename=${encodeURIComponent(file.name)}`, file);
        dialog.close();
        await openCard(item);
      } catch (err) {
        toast(err.message, "error");
      }
    });
    return el("span", {}, input, el("button", { type: "button", class: "link", onclick: () => input.click() }, "+ акт / фото"));
  }

  return { show: async () => {
    if (organizationId !== ctx.org().id) {
      clearTimeout(searchTimer);
      organizationId = ctx.org().id;
      filter = ""; mine = false;
      selectedIds.clear();currentRows=[];legalStaff=false;
      for (const key of Object.keys(filters)) filters[key] = "";
      for (const items of Object.values(knownOptions)) items.clear();
    }
    render(); await load();
  } };
}

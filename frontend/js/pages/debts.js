// Вкладка «Кредиты и лизинг» страницы «Бюджеты» (docs/TZ.md, раздел 36, «Детали 28.1»): графики платежей,
// загрузка графика из Excel, «Заложить в план» версии бюджета (план ДДС и ОПиУ), «учитывать в бюджетах»
// и перенос в платёжный календарь («Детали 33.2»).
import { api } from "../api.js";
import { articleIndex } from "../articles.js";
import { date, money, parseNumber } from "../format.js";
import { el, instruction, openForm, toast } from "../ui.js";
import { pickDebtSummary } from "../debtsummary.js";

const KINDS = { loan: "Кредит / займ", leasing: "Лизинг" };
const STATUS = { draft: "черновик", approved: "утверждена", archived: "архив" };

export async function renderDebts(box, org) {
  const canEdit = org.permissions.includes("supervise");
  let refs;
  let schedules;
  try {
    const [list, articles, entities, counterparties, contracts, cfos] = await Promise.all([
      api.get(`/api/organizations/${org.id}/debt-schedules`),
      api.get(`/api/organizations/${org.id}/articles`),
      api.get(`/api/organizations/${org.id}/legal-entities`),
      api.get(`/api/organizations/${org.id}/counterparties`),
      api.get(`/api/organizations/${org.id}/contracts`),
      api.get(`/api/organizations/${org.id}/cfos`),
    ]);
    schedules = list;
    const index = articleIndex(articles);
    const leaves = index.leaves.filter((a) => a.is_active && a.debit_account_id);
    const opt = (a) => [String(a.id), index.label.get(a.id)];
    refs = {
      index,
      cf: leaves.filter((a) => a.is_cash_flow && !a.is_transfer),
      pl: leaves.filter((a) => a.is_pl),
      opt,
      entities: entities.filter((e) => e.is_active),
      counterparties: counterparties.filter((c) => c.is_active),
      contracts: contracts.filter((c) => c.is_active),
      cfos: cfos.filter((c) => c.is_active).sort((a, b) => String(a.code ?? a.name).localeCompare(String(b.code ?? b.name), "ru", { numeric: true })),
    };
  } catch (err) {
    box.replaceChildren(el("p", { class: "error" }, err.message));
    return;
  }
  const cpName = new Map(refs.counterparties.map((c) => [c.id, c.name]));

  // статья по умолчанию: сначала системная, потом по словам в названии
  function guess(list, key, words) {
    const sys = key ? refs.index.byKey.get(key) : null;
    if (sys && list.some((a) => a.id === sys.id)) return String(sys.id);
    const found = list.find((a) => words.every((w) => a.name.toLowerCase().includes(w)));
    return found ? String(found.id) : "";
  }

  function edit(s, kind) {
    const k = s?.kind ?? kind;
    const leasing = k === "leasing";
    const cfOptions = [["", "—"], ...refs.cf.map(refs.opt)];
    const plOptions = [["", leasing ? "— не в ОПиУ —" : "—"], ...refs.pl.map(refs.opt)];
    const defaults = {
      kind: k, legal_entity_id: refs.entities[0] ? String(refs.entities[0].id) : "", is_active: true,
      draw_article_id: leasing ? "" : guess(refs.cf, "loan_in", ["получ"]),
      principal_article_id: leasing ? guess(refs.cf, null, ["лизинг"]) : guess(refs.cf, "loan_out", ["погаш"]),
      interest_article_id: leasing ? "" : guess(refs.cf, null, ["процент"]),
      pl_article_id: leasing ? guess(refs.pl, null, ["лизинг"]) : guess(refs.pl, null, ["процент"]),
      vat_rate: leasing ? "20" : "",
    };
    const values = s ? Object.fromEntries(Object.entries(s).map(([key, v]) => [key, v === null ? "" : typeof v === "boolean" ? v : String(v)])) : defaults;
    if (s?.vat_rate) values.vat_rate = String(Number(s.vat_rate)).replace(".", ",");
    openForm({
      title: s ? `График: ${s.name}` : `Новый график: ${KINDS[k].toLowerCase()}`,
      fields: [
        { name: "name", label: "Название", required: true, placeholder: leasing ? "например, Лизинг Газель № 12" : "например, Кредит Сбер 2026" },
        { name: "legal_entity_id", label: "Юрлицо", type: "select", required: true,
          options: refs.entities.map((e) => [String(e.id), e.short_name || e.full_name]) },
        { name: "counterparty_id", label: leasing ? "Лизингодатель" : "Банк / кредитор", type: "select",
          options: [["", "—"], ...refs.counterparties.map((c) => [String(c.id), c.name])] },
        { name: "contract_id", label: "Договор", type: "select",
          options: [["", "—"], ...refs.contracts.map((c) => [String(c.id), `№ ${c.number}${cpName.get(c.counterparty_id) ? ` · ${cpName.get(c.counterparty_id)}` : ""}`])] },
        { name: "cfo_id", label: "ЦФО для ОПиУ", type: "select",
          options: [["", "— верхний ЦФО «Компания» —"], ...refs.cfos.map((c) => [String(c.id), `${c.code ? `${c.code} ` : ""}${c.name}`])] },
        ...(leasing ? [] : [{ name: "draw_article_id", label: "ДДС: получение кредита", type: "select", options: cfOptions }]),
        { name: "principal_article_id", label: leasing ? "ДДС: лизинговый платёж" : "ДДС: погашение основного долга",
          type: "select", options: cfOptions },
        { name: "interest_article_id", label: "ДДС: уплата процентов", type: "select", options: cfOptions,
          hint: leasing ? "Пусто — проценты из графика входят в лизинговый платёж" : "" },
        { name: "pl_article_id", label: leasing ? "ОПиУ: расход по лизингу" : "ОПиУ: проценты", type: "select", options: plOptions,
          hint: leasing ? "В ОПиУ — платёж без НДС по ставке ниже" : "В ОПиУ попадают только проценты" },
        ...(leasing ? [{ name: "vat_rate", label: "НДС в платеже, %", placeholder: "20" }] : []),
        { name: "note", label: "Примечание" },
        { name: "is_active", label: "Действует (закладывается в план)", type: "checkbox" },
      ],
      values,
      onSubmit: async (v) => {
        const id = (x) => (x ? Number(x) : null);
        const body = {
          kind: k, name: v.name, legal_entity_id: id(v.legal_entity_id), counterparty_id: id(v.counterparty_id),
          contract_id: id(v.contract_id), cfo_id: id(v.cfo_id), draw_article_id: id(v.draw_article_id),
          principal_article_id: id(v.principal_article_id), interest_article_id: id(v.interest_article_id),
          pl_article_id: id(v.pl_article_id), vat_rate: leasing && v.vat_rate ? parseNumber(v.vat_rate) : null,
          note: v.note, is_active: v.is_active,
        };
        const saved = s ? await api.put(`/api/debt-schedules/${s.id}`, body)
          : await api.post(`/api/organizations/${org.id}/debt-schedules`, body);
        toast("График сохранён");
        await reload();
        if (!s) openLines(saved);
      },
    });
  }

  function openLines(s) {
    const leasing = s.kind === "leasing";
    const rows = s.lines.map((ln) => ({ ...ln }));
    const tbody = el("tbody");
    const totals = el("p", { class: "muted" });
    const fileInput = el("input", { type: "file", accept: ".xlsx", hidden: true, "aria-label": "Файл графика" });
    const num = (value) => (Number(value) ? money(value) : "");

    function draw() {
      tbody.replaceChildren(...rows.map((r, i) => el("tr", {},
        el("td", {}, canEdit ? el("input", { type: "date", value: r.pay_date, "aria-label": "Дата",
          onchange: (e) => { r.pay_date = e.target.value; } }) : date(r.pay_date)),
        ...["draw", "principal", "interest"].filter((f) => !(leasing && f === "draw")).map((f) => el("td", { class: "num" },
          canEdit ? el("input", { class: "num", value: num(r[f]), "aria-label": f, size: 12,
            onchange: (e) => { r[f] = parseNumber(e.target.value) ?? "0"; } }) : num(r[f]))),
        el("td", { class: "num muted" }, r.balance !== undefined ? money(r.balance) : ""),
        canEdit ? el("td", {}, el("button", { type: "button", class: "link danger", "aria-label": "Удалить строку",
          onclick: () => { rows.splice(i, 1); draw(); } }, "×")) : null)));
      const sum = (f) => rows.reduce((t, r) => t + Number(r[f] || 0), 0);
      totals.textContent = `Строк: ${rows.length}. ${leasing ? "" : `Получение: ${money(sum("draw"))} ₽. `}`
        + `${leasing ? "Платежи" : "Погашение"}: ${money(sum("principal"))} ₽. Проценты: ${money(sum("interest"))} ₽.`;
    }

    fileInput.addEventListener("change", async () => {
      const file = fileInput.files[0];
      fileInput.value = "";
      if (!file) return;
      try {
        const result = await api.upload(`/api/debt-schedules/${s.id}/lines.xlsx`, file);
        toast(`Загружено строк: ${result.loaded}${result.skipped.length ? `, пропущено: ${result.skipped.length}` : ""}`);
        if (result.skipped.length) alert(`Пропущено:\n${result.skipped.slice(0, 30).join("\n")}`);
        dialog.close();
        await reload();
        openLines(result.schedule);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    const head = ["Дата", ...(leasing ? [] : ["Получение"]), leasing ? "Лизинговый платёж" : "Основной долг", "Проценты", "Остаток долга"];
    const extra = el("div", {},
      el("div", { class: "quick-actions" },
        canEdit ? el("button", { type: "button", class: "secondary", onclick: () => fileInput.click() }, "Загрузить из Excel") : null,
        el("button", { type: "button", class: "secondary", onclick: () => api.download(`/api/debt-schedules/${s.id}/lines.xlsx`, `график ${s.name}.xlsx`) }, "Скачать в Excel"),
        canEdit ? el("button", { type: "button", class: "secondary", onclick: async () => {
          if (!confirm("Строки по сегодняшний день заменятся фактом из журнала, будущие строки останутся. Продолжить?")) return;
          try {
            const fresh = await api.post(`/api/debt-schedules/${s.id}/refresh-facts`);
            toast("Факт обновлён из журнала");
            dialog.close();
            await reload();
            openLines(fresh);
          } catch (err) {
            toast(err.message, "error");
          }
        } }, "Обновить факт из журнала") : null,
        canEdit ? el("button", { type: "button", class: "secondary", onclick: () => {
          const last = rows.at(-1)?.pay_date;
          let next = "";
          if (last) {
            const d = new Date(`${last}T00:00:00`);
            d.setMonth(d.getMonth() + 1);
            next = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
          }
          rows.push({ pay_date: next, draw: "0", principal: "0", interest: "0" });
          draw();
        } }, "+ строка") : null,
        fileInput),
      el("small", { class: "muted" }, "Excel: колонки «Дата», «Получение», «Основной долг» (или «Лизинговый платёж», "
        + "«Сумма платежа»), «Проценты» — можно прямо файл банка или лизинговой компании; строки «Итого» пропускаются. "
        + "Загрузка заменяет все строки графика."),
      el("div", { class: "sheet-scroll", style: "max-height: 50vh" },
        el("table", { class: "recon versions" }, el("thead", {}, el("tr", {}, ...head.map((t) => el("th", {}, t)), canEdit ? el("th") : null)), tbody)),
      totals);
    draw();
    const dialog = openForm({
      title: `${KINDS[s.kind]}: ${s.name}`, fields: [], extra, submitText: canEdit ? "Сохранить строки" : "Закрыть",
      onSubmit: async () => {
        if (!canEdit) return;
        if (rows.some((r) => !r.pay_date)) throw new Error("У каждой строки должна быть дата");
        const body = rows.map((r) => ({ pay_date: r.pay_date, draw: String(r.draw || 0), principal: String(r.principal || 0),
          interest: String(r.interest || 0) }));
        await api.put(`/api/debt-schedules/${s.id}/lines`, body);
        toast("График сохранён; черновики версий, куда он заложен, пересчитаны");
        await reload();
      },
    });
  }

  async function layForm() {
    const thisYear = new Date().getFullYear();
    const budgets = (await Promise.all([thisYear, thisYear + 1, thisYear + 2].map((y) =>
      api.get(`/api/organizations/${org.id}/budgets?year=${y}`)))).flat();
    const drafts = budgets.flatMap((b) => b.versions.filter((v) => v.status === "draft").map((v) => [String(v.id), `${b.title}: ${v.name}`]));
    if (!drafts.length) {
      toast("Нет черновиков версий бюджета — создайте бюджет или новую версию на вкладке «Бюджеты и версии»", "error");
      return;
    }
    const active = schedules.filter((s) => s.is_active);
    openForm({
      title: "Заложить графики в план",
      fields: [
        { name: "version", label: "Версия бюджета (черновик)", type: "select", options: drafts },
        { name: "which", label: "Графики", type: "select", options: [["all", `Все действующие (${active.length})`],
          ...active.map((s) => [String(s.id), `Только «${s.name}»`])] },
      ],
      values: { version: drafts.at(-1)[0], which: "all" },
      submitText: "Заложить",
      onSubmit: async (v) => {
        const result = await api.post(`/api/budget-versions/${v.version}/debt-plan`,
          { schedule_ids: v.which === "all" ? null : [Number(v.which)] });
        toast(`Заложено графиков: ${result.schedules}, ячеек плана: ${result.cells}`);
        await reload();
      },
    });
  }

  // В платёжный календарь (docs/TZ.md, раздел 36, «Детали 33.2»): периодические платежи с постоянной суммой
  async function calendarForm(s) {
    let accounts;
    let executors;
    try {
      [accounts, executors] = await Promise.all([api.get(`/api/organizations/${org.id}/bank-accounts`),
        api.get(`/api/organizations/${org.id}/executors`)]);
    } catch (err) {
      toast(err.message, "error");
      return;
    }
    const d = s.calendar_defaults;
    const current = Object.fromEntries(s.calendar.map((t) => [t.part, t]));
    const first = s.calendar[0];
    const leasing = s.kind === "leasing";
    const amountOf = (part) => {
      const v = current[part]?.amount ?? d.amounts[part];
      return v === undefined || v === null ? "" : money(v);
    };
    const accountOptions = [["", "— не выбран —"], ...accounts.filter((a) => a.is_active && a.legal_entity_id === s.legal_entity_id)
      .map((a) => [String(a.id), `${a.name}${a.number ? ` (…${String(a.number).slice(-4)})` : ""}`])];
    const fields = [
      { name: "first_date", label: "Первый платёж (с этого месяца создаются заявки)", type: "date", required: true },
      { name: "day", label: "Число списания (выходной — рабочий день раньше)", type: "number", required: true },
      ...(leasing
        ? [{ name: "payment", label: "Лизинговый платёж в месяц", required: true }]
        : [{ name: "principal", label: "Основной долг в месяц (статья погашения)" },
          { name: "interest", label: "Проценты в месяц (статья процентов)" }]),
      { name: "bank_account_id", label: "Расчётный счёт", type: "select", options: accountOptions },
      { name: "cfo_id", label: "ЦФО", type: "select", options: [["", "—"], ...refs.cfos.map((c) => [String(c.id), c.code ? `${c.code} ${c.name}` : c.name])] },
      { name: "executor_id", label: "ЦФУ", type: "select", options: [["", "—"],
        ...executors.filter((e) => e.is_active).map((e) => [String(e.id), e.code ? `${e.code} ${e.name}` : e.name])] },
    ];
    const firstDate = first ? (() => {
      const [y, m] = first.valid_from.split("-").map(Number);
      const day = Math.min(first.day, new Date(Date.UTC(y, m, 0)).getUTCDate());
      return `${first.valid_from.slice(0, 8)}${String(day).padStart(2, "0")}`;
    })() : d.first_date;
    openForm({
      title: `В платёжный календарь: ${s.name}`,
      fields,
      values: {
        first_date: firstDate ?? "", day: String(first?.day ?? d.day ?? ""),
        payment: amountOf("payment"), principal: amountOf("principal"), interest: amountOf("interest"),
        bank_account_id: first?.bank_account_id ? String(first.bank_account_id) : (accountOptions[1]?.[0] ?? ""),
        cfo_id: s.cfo_id ? String(s.cfo_id) : "", executor_id: "",
      },
      extra: el("small", { class: "muted" }, "Суммы подставлены из ближайшей строки графика — можно поправить. Платёж будет "
        + "в календаре ежемесячно до последнего месяца графика, заявки согласует финансовый директор (вкладка «Периодические "
        + "платежи»). Повторный перенос заменяет прежние платежи графика."),
      submitText: "Перенести",
      onSubmit: async (v) => {
        const num = (x) => (x === "" || x === undefined ? "0" : String(parseNumber(x)));
        const amounts = leasing ? { payment: num(v.payment) } : { principal: num(v.principal), interest: num(v.interest) };
        await api.post(`/api/debt-schedules/${s.id}/calendar`, {
          first_date: v.first_date, day: Number(v.day), amounts,
          bank_account_id: v.bank_account_id ? Number(v.bank_account_id) : null,
          cfo_id: v.cfo_id ? Number(v.cfo_id) : null, executor_id: v.executor_id ? Number(v.executor_id) : null,
        });
        toast("График перенесён в платёжный календарь");
        await reload();
      },
    });
  }

  async function fromCalendar(s) {
    if (!confirm(`Убрать «${s.name}» из платёжного календаря? Неутверждённые заявки удалятся, согласованные и оплаченные останутся.`)) return;
    try {
      await api.delete(`/api/debt-schedules/${s.id}/calendar`);
      toast("Убрано из календаря");
      await reload();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function setInBudget(s, value, input) {
    try {
      const result = await api.post(`/api/debt-schedules/${s.id}/in-budget`, { in_budget: value });
      toast(value ? `Учитывается в бюджетах: черновиков версий — ${result.versions}` : "Убран из черновиков бюджетов");
      await reload();
    } catch (err) {
      input.checked = !value;
      toast(err.message, "error");
    }
  }

  const calendarText = (s) => (s.calendar.length
    ? el("div", { class: "small" }, ...s.calendar.map((t) => el("div", { style: "white-space: nowrap" },
      `${money(t.amount)} · ${t.day}-го (${t.part === "interest" ? "проценты" : t.part === "principal" ? "долг" : "платёж"}) · `
      + `${date(t.valid_from).slice(3)}–${t.valid_to ? date(t.valid_to).slice(3) : "…"}`)))
    : "");

  // Кредиты и лизинг из журнала (docs/TZ.md, раздел 36, «Детали 28.10»)
  async function findForm() {
    const nextYearEnd = `${new Date().getFullYear() + 1}-12`;
    const horizonInput = el("input", { type: "month", value: nextYearEnd, "aria-label": "Прогноз по месяц" });
    const tbody = el("tbody");
    const status = el("p", { class: "muted" }, "Ищу…");
    let found = [];
    const entityName = new Map(refs.entities.map((e) => [e.id, e.short_name || e.full_name]));
    const horizon = () => {
      const [y, m] = (horizonInput.value || nextYearEnd).split("-").map(Number);
      return new Date(Date.UTC(y, m, 0)).toISOString().slice(0, 10);
    };
    async function load() {
      status.textContent = "Ищу…";
      try {
        found = await api.get(`/api/organizations/${org.id}/debt-schedules/candidates?horizon=${horizon()}`);
      } catch (err) {
        status.textContent = err.message;
        return;
      }
      status.textContent = found.length
        ? `Найдено: ${found.length}. Отметьте, по каким завести графики. Факт — из проведённых операций, прогноз — по последним платежам.`
        : "В журнале не нашлось операций по счетам 66, 67 и оплат лизинга.";
      tbody.replaceChildren(...found.map((c) => el("tr", { class: c.existing_id ? "muted" : "" },
        el("td", {}, c.existing_id ? "есть" : el("input", { type: "checkbox", value: c.key, "aria-label": `Завести ${c.name}`,
          checked: c.facts > 0 })),
        el("td", {}, KINDS[c.kind]),
        el("td", {}, c.name),
        el("td", {}, entityName.get(c.legal_entity_id) ?? ""),
        el("td", {}, c.first_date ? `${date(c.first_date)} – ${date(c.last_date)}` : "оплат нет"),
        el("td", { class: "num" }, Number(c.total_draw) ? money(c.total_draw) : ""),
        el("td", { class: "num" }, money(c.total_principal)),
        el("td", { class: "num" }, Number(c.total_interest) ? money(c.total_interest) : ""),
        el("td", { class: "num" }, c.balance === null ? "" : money(c.balance)),
        el("td", {}, `${c.forecast ? `${c.forecast} мес.: ` : ""}${c.note}`))));
    }
    horizonInput.addEventListener("change", load);
    const extra = el("div", {},
      el("div", { class: "filters" }, el("label", {}, "Прогноз по ", horizonInput)),
      status,
      el("div", { class: "sheet-scroll", style: "max-height: 55vh" },
        el("table", { class: "recon versions" },
          el("thead", {}, el("tr", {}, ...["", "Вид", "Договор / кредитор", "Юрлицо", "Факт", "Получено", "Погашено / оплачено",
            "Проценты", "Долг сейчас", "Прогноз"].map((t) => el("th", {}, t)))), tbody)),
      el("small", { class: "muted" }, "Кредиты — проводки по счетам 66 и 67 (оплата со статьёй со словом «процент» — проценты). "
        + "Лизинг — оплаты по договорам вида «Лизинг», лизингодателям (в названии «лизинг») и по статьям со словом «лизинг». "
        + "Созданный график можно поправить руками; кнопка «Обновить факт из журнала» в графике подтянет новые платежи."));
    const dialog = openForm({
      title: "Кредиты и лизинг из журнала", fields: [], extra, submitText: "Завести графики",
      onSubmit: async () => {
        const keys = [...tbody.querySelectorAll("input[type=checkbox]:checked")].map((i) => i.value);
        if (!keys.length) throw new Error("Отметьте хотя бы одну строку");
        const made = await api.post(`/api/organizations/${org.id}/debt-schedules/from-journal`, { keys, horizon: horizon() });
        toast(`Заведено графиков: ${made.length}. Проверьте статьи в карточке («Изменить») и строки («График»).`);
        await reload();
      },
    });
    dialog.classList.add("wide");
    await load();
  }

  function render() {
    const rows = schedules.map((s) => el("tr", { class: s.is_active ? "" : "muted" },
      el("td", {}, KINDS[s.kind]),
      el("td", {}, el("button", { type: "button", class: "link", onclick: async () => openLines(await api.get(`/api/debt-schedules/${s.id}`)) }, s.name),
        s.is_active ? "" : " (архив)"),
      el("td", {}, cpName.get(s.counterparty_id) ?? ""),
      el("td", {}, s.first_date ? `${date(s.first_date)} – ${date(s.last_date)}` : el("span", { class: "muted" }, "строк нет")),
      el("td", { class: "num" }, Number(s.total_draw) ? money(s.total_draw) : ""),
      el("td", { class: "num" }, money(s.total_principal)),
      el("td", { class: "num" }, money(s.total_interest)),
      el("td", { class: "num" }, money(s.debt_today)),
      el("td", {}, (() => {
        const box = el("input", { type: "checkbox", checked: s.in_budget, disabled: !canEdit || !s.is_active,
          "aria-label": `Учитывать в бюджетах: ${s.name}` });
        box.addEventListener("change", () => setInBudget(s, box.checked, box));
        return el("label", { class: "inline" }, box, " учитывать");
      })(), el("div", { class: "small muted" }, s.versions.map((v) => `${v.budget_title}: ${v.name} (${STATUS[v.status]})`).join("; "))),
      el("td", {}, calendarText(s) || el("span", { class: "muted" }, "нет")),
      el("td", { class: "actions" },
        el("button", { type: "button", class: "link", onclick: async () => openLines(await api.get(`/api/debt-schedules/${s.id}`)) }, "График"),
        canEdit ? el("button", { type: "button", class: "link", onclick: () => edit(s) }, "Изменить") : null,
        canEdit && s.is_active ? el("button", { type: "button", class: "link", onclick: () => calendarForm(s) },
          s.calendar.length ? "Календарь…" : "В календарь…") : null,
        canEdit && s.calendar.length ? el("button", { type: "button", class: "link", onclick: () => fromCalendar(s) }, "Убрать из календаря") : null,
        canEdit ? el("button", { type: "button", class: "link danger", onclick: async () => {
          if (!confirm(`Удалить график «${s.name}»? Его ячейки уйдут из черновиков версий.`)) return;
          try {
            await api.delete(`/api/debt-schedules/${s.id}`);
            toast("График удалён");
            await reload();
          } catch (err) {
            toast(err.message, "error");
          }
        } }, "Удалить") : null)));
    box.replaceChildren(
      instruction("Графики платежей по кредитам, займам и лизингу. «Заложить в план» раскладывает строки графика по месяцам "
        + "версии бюджета: в план ДДС — получение, погашение и проценты (у лизинга — платёж), в план ОПиУ — проценты "
        + "(у лизинга — платёж без НДС). Ячейки графика видны в сетке плана строкой «(из графиков)» и руками не правятся; "
        + "изменили график — черновики версий пересчитываются сами. Галочка «учитывать» в колонке «В бюджетах» закладывает "
        + "график во все черновики версий (и в новые версии) — так годовой план и «Модель года» считают платежи по кредитам "
        + "и лизингу; снимете — график уйдёт из черновиков.",
        el("br"),
        "«В календарь…» — периодические платежи в платёжном календаре: дата первого платежа, число списания и сумма в месяц "
        + "(у кредита — отдельно основной долг и проценты, по своим статьям ДДС). Платёж идёт до последнего месяца графика; "
        + "график изменился — срок пересчитывается сам.",
        el("br"),
        "«Загрузить сводку…» — расшифровка кредитов и лизинга на дату (Excel: банк / лизингодатель, № и дата договора, остаток, "
        + "дата погашения, платёж или погашение в месяц, проценты). Программа находит договоры и оплаты по ним в журнале, "
        + "заводит графики «факт с начала года + прогноз до конца договора» и может записать договор в операции оплат."),
      el("div", { class: "filters" },
        canEdit ? el("button", { type: "button", onclick: () => edit(null, "loan") }, "+ Кредит / займ") : null,
        canEdit ? el("button", { type: "button", onclick: () => edit(null, "leasing") }, "+ Лизинг") : null,
        canEdit ? el("button", { type: "button", class: "secondary", onclick: () => findForm() }, "Найти в журнале…") : null,
        canEdit ? el("button", { type: "button", class: "secondary", onclick: () => pickDebtSummary(org, refs, reload) }, "Загрузить сводку…") : null,
        canEdit && schedules.length ? el("button", { type: "button", class: "secondary", onclick: () => layForm() }, "Заложить в план…") : null,
        el("button", { type: "button", class: "secondary", onclick: () => api.download("/api/debt-schedules/template.xlsx", "шаблон графика.xlsx") }, "Шаблон графика")),
      schedules.length
        ? el("table", { class: "recon versions debts" },
          el("thead", {}, el("tr", {}, ...["Вид", "Название", "Кредитор", "Период", "Получение", "Погашение / платежи", "Проценты",
            "Долг сегодня", "В бюджетах", "В платёжном календаре", ""].map((t) => el("th", {}, t)))),
          el("tbody", {}, ...rows))
        : el("p", { class: "muted" }, "Графиков пока нет."));
  }

  async function reload() {
    schedules = await api.get(`/api/organizations/${org.id}/debt-schedules`);
    render();
  }

  render();
}

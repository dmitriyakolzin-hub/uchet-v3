// Загрузка общего списка имущества (docs/TZ.md, раздел 38, «Детали 30.2»): файл разбирается, в окне выбираются
// соответствия (места, лизингодатели, поставщики, МОЛ, залоги, строки с количеством), «Проверить» — пробная
// загрузка без записи, «Загрузить» — запись. Выбранное запоминается в браузере для следующей загрузки.

import { api } from "../api.js";
import { date as ruDate, money } from "../format.js";
import { el, toast } from "../ui.js";

const SAVE_KEY = (orgId) => `uchet3_asset_list_map:${orgId}`;

function recall(orgId) {
  try { return JSON.parse(localStorage.getItem(SAVE_KEY(orgId)) || "{}"); } catch { return {}; }
}

function remember(orgId, value) {
  try { localStorage.setItem(SAVE_KEY(orgId), JSON.stringify(value)); } catch { /* приватный режим — не страшно */ }
}

function fileBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] ?? "");
    reader.onerror = () => reject(new Error("Не удалось прочитать файл"));
    reader.readAsDataURL(file);
  });
}

function select(items, value, label) {
  const node = el("select", { "aria-label": label });
  for (const [v, t] of items) node.append(el("option", { value: v, selected: String(value ?? "") === v }, t));
  return node;
}

/** file — выбранный файл; ref — справочники страницы «Имущество»; done() — после загрузки. */
export async function openAssetListImport({ org, ref, file, done }) {
  let preview;
  try {
    preview = await api.upload(`/api/organizations/${org.id}/import/asset-list/preview`, file);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const b64 = await fileBase64(file);
  const saved = recall(org.id);
  const pick = (section, key, fallback) => saved[section]?.[key] ?? fallback;

  const opt = (items, label, empty) => [["", empty], ...items.map((i) => [String(i.id), label(i)])];
  const cfoOptions = opt(ref.cfos, (c) => ref.cfoLabel.get(c.id), "— не выбрано —");
  const whOptions = opt(ref.warehouses, (w) => w.name, "— без склада —");
  const cpItems = [...ref.counterparties].sort((a, b) => a.name.localeCompare(b.name, "ru"));
  const cpOptions = (createName) => [["", createName ? `+ создать «${createName}»` : "— не выбрано —"],
    ...cpItems.map((c) => [String(c.id), c.name])];
  const rowsOf = (section, cols, items, render) => el("details", { class: "list-import-part", open: items.length <= 30 },
    el("summary", {}, `${section} (${items.length})`),
    items.length ? el("table", { class: "plain list-import" },
      el("thead", {}, el("tr", {}, ...cols.map((c) => el("th", {}, c)))),
      el("tbody", {}, ...items.map(render))) : el("p", { class: "muted" }, "В файле нет."));
  const controls = { sheets: {}, places: {}, lessors: {}, suppliers: {}, employees: {}, pledges: {}, split: {} };

  // листы: юрлицо и категория
  const entityOptions = opt(ref.entities, (e) => e.short_name, "— выберите юрлицо —");
  const categoryOptions = opt(ref.categories, (c) => c.name, "— без категории —");
  const sheetsPart = el("table", { class: "plain list-import" },
    el("thead", {}, el("tr", {}, el("th", {}, "Лист"), el("th", {}, "Строк / штук"), el("th", {}, "Загружать"),
      el("th", {}, "Юрлицо"), el("th", {}, "Категория"))),
    el("tbody", {}, ...preview.sheets.map((s) => {
      const conf = saved.sheets?.[s.key] ?? {};
      const load = el("input", { type: "checkbox", checked: conf.load ?? true, "aria-label": `Загружать лист ${s.title}` });
      const entity = select(entityOptions, conf.legal_entity_id ?? (ref.entities.length === 1 ? ref.entities[0].id : ""), `Юрлицо листа ${s.title}`);
      const category = select(categoryOptions, conf.category_id, `Категория листа ${s.title}`);
      controls.sheets[s.key] = { load, entity, category };
      return el("tr", {}, el("td", {}, s.title), el("td", {}, `${s.rows} / ${s.pieces}`), el("td", {}, load),
        el("td", {}, entity), el("td", {}, category));
    })));

  const places = rowsOf("Места → ЦФО и склад", ["В файле", "Строк", "ЦФО", "Склад"], preview.places, (p) => {
    const cfo = select(cfoOptions, pick("places", p.key, {}).cfo_id ?? p.cfo_id, `ЦФО для «${p.text}»`);
    const wh = select(whOptions, pick("places", p.key, {}).warehouse_id ?? p.warehouse_id, `Склад для «${p.text}»`);
    controls.places[p.key] = { cfo, wh };
    return el("tr", {}, el("td", {}, p.text), el("td", {}, p.count), el("td", {}, cfo), el("td", {}, wh));
  });
  const lessors = rowsOf("Лизингодатель / источник", ["В файле", "Строк", "Как учитывать", "Контрагент"], preview.lessors, (l) => {
    const conf = pick("lessors", l.key, {});
    const kind = select([["leasing", "лизинг (договор лизинга)"], ["own", "своё (текст — в примечание)"]], conf.kind ?? l.kind, `Вид для «${l.text}»`);
    const cp = select(cpOptions(l.create_name), conf.counterparty_id ?? l.counterparty_id, `Контрагент для «${l.text}»`);
    const sync = () => { cp.hidden = kind.value !== "leasing"; };
    kind.addEventListener("change", sync);
    sync();
    controls.lessors[l.key] = { kind, cp, create: l.create_name };
    return el("tr", {}, el("td", {}, l.text), el("td", {}, l.count), el("td", {}, kind), el("td", {}, cp));
  });
  const suppliers = rowsOf("Поставщики", ["В файле", "Строк", "Что делать", "Контрагент"], preview.suppliers, (s) => {
    const conf = pick("suppliers", s.key, {});
    const action = select([["use", "контрагент из списка"], ["create", "создать контрагента"], ["note", "только в примечание"]],
      conf.action ?? s.action, `Поставщик «${s.text}»`);
    const cp = select(cpOptions(""), conf.counterparty_id ?? s.counterparty_id, `Контрагент для «${s.text}»`);
    const sync = () => { cp.hidden = action.value !== "use"; };
    action.addEventListener("change", sync);
    sync();
    controls.suppliers[s.key] = { action, cp, create: s.create_name };
    return el("tr", {}, el("td", {}, s.text), el("td", {}, s.count), el("td", {}, action), el("td", {}, cp));
  });
  const employeeOptions = opt(ref.employees, (e) => e.full_name, "— не выбран (в примечание) —");
  const employees = rowsOf("МОЛ", ["В файле", "Строк", "Сотрудник"], preview.employees, (e) => {
    const node = select(employeeOptions, pick("employees", e.key, e.employee_id), `МОЛ «${e.text}»`);
    controls.employees[e.key] = node;
    return el("tr", {}, el("td", {}, e.text), el("td", {}, e.count), el("td", {}, node));
  });
  const pledges = rowsOf("Залоги (из колонки «Ответственный»)", ["В файле", "Строк", "Что делать", "Банк", "№", "Дата", "Сумма"],
    preview.pledges, (p) => {
      const conf = pick("pledges", p.key, {});
      const action = select([["create", "завести залог"], ["skip", "не загружать"]], conf.action ?? p.action, `Залог «${p.text}»`);
      const cp = select(cpOptions(""), conf.counterparty_id ?? p.counterparty_id, `Банк для «${p.text}»`);
      const number = el("input", { value: conf.number ?? p.number ?? "", size: 8, "aria-label": `№ залога «${p.text}»` });
      const date = el("input", { type: "date", value: conf.pledge_date ?? p.pledge_date ?? "", "aria-label": `Дата залога «${p.text}»` });
      const amount = el("input", { value: conf.amount ?? p.amount ?? "", size: 12, "aria-label": `Сумма залога «${p.text}»` });
      controls.pledges[p.key] = { action, cp, number, date, amount };
      return el("tr", {}, el("td", {}, p.text), el("td", {}, p.count), el("td", {}, action), el("td", {}, cp),
        el("td", {}, number), el("td", {}, date), el("td", {}, amount));
    });
  const splitList = new Set(saved.split ?? []);
  const multi = rowsOf(`Строки с количеством (от ${money(preview.split_price)} за штуку — по карточке на штуку)`,
    ["Строка", "Наименование", "Штук", "Цена за штуку", "По карточке на штуку"], preview.multi, (m) => {
      const box = el("input", { type: "checkbox", checked: saved.split ? splitList.has(m.key) : m.split, "aria-label": `Разделить «${m.name}»` });
      controls.split[m.key] = box;
      return el("tr", {}, el("td", {}, `${m.sheet === "os" ? "ОС" : "ЛИЗИНГ"} ${m.row}`), el("td", {}, m.name),
        el("td", {}, m.quantity), el("td", {}, m.price ? money(m.price) : "—"), el("td", {}, box));
    });
  const contracts = rowsOf("Договоры лизинга (найдутся или будут заведены)", ["Лизингодатель", "№", "Дата", "Строк"], preview.contracts,
    (c) => el("tr", {}, el("td", {}, c.lessor), el("td", {}, c.number),
      el("td", {}, c.date ? ruDate(c.date) + (c.dates > 1 ? ` (в файле дат: ${c.dates})` : "") : "—"), el("td", {}, c.count)));
  const warnings = preview.warnings.length ? el("details", { class: "list-import-part" },
    el("summary", {}, `Предупреждения (${preview.warnings.length})`),
    el("ul", {}, ...preview.warnings.map((w) => el("li", {}, w)))) : "";

  const update = el("input", { type: "checkbox", "aria-label": "Обновить уже загруженные" });
  const resultBox = el("div", { class: "list-import-result", role: "status" });
  const errorBox = el("p", { class: "error", role: "alert" });

  function collect() {
    const value = (node) => (node.value === "" ? null : Number(node.value));
    const m = { sheets: {}, places: {}, lessors: {}, suppliers: {}, employees: {}, pledges: {}, split: [] };
    for (const [k, c] of Object.entries(controls.sheets)) {
      m.sheets[k] = { load: c.load.checked, legal_entity_id: value(c.entity), category_id: value(c.category) };
    }
    for (const [k, c] of Object.entries(controls.places)) m.places[k] = { cfo_id: value(c.cfo), warehouse_id: value(c.wh) };
    for (const [k, c] of Object.entries(controls.lessors)) {
      m.lessors[k] = { kind: c.kind.value, counterparty_id: value(c.cp), create_name: c.create };
    }
    for (const [k, c] of Object.entries(controls.suppliers)) {
      m.suppliers[k] = { action: c.action.value, counterparty_id: value(c.cp), create_name: c.create };
    }
    for (const [k, c] of Object.entries(controls.employees)) m.employees[k] = value(c);
    for (const [k, c] of Object.entries(controls.pledges)) {
      m.pledges[k] = { action: c.action.value, counterparty_id: value(c.cp), number: c.number.value.trim(),
        pledge_date: c.date.value || null, amount: c.amount.value.replace(/\s/g, "").replace(",", ".") || null };
    }
    for (const [k, c] of Object.entries(controls.split)) if (c.checked) m.split.push(k);
    return m;
  }

  async function run(dryRun, button) {
    errorBox.textContent = "";
    const mapping = collect();
    for (const s of preview.sheets) {
      if (mapping.sheets[s.key].load && !mapping.sheets[s.key].legal_entity_id) {
        errorBox.textContent = `Лист «${s.title}»: выберите юрлицо`;
        return;
      }
    }
    remember(org.id, { ...mapping, split: mapping.split });
    button.disabled = true;
    try {
      const r = await api.post(`/api/organizations/${org.id}/import/asset-list`, {
        ...mapping, file_b64: b64, update_existing: update.checked, dry_run: dryRun });
      resultBox.replaceChildren(
        el("p", {}, el("b", {}, dryRun ? "Проверка (ничего не записано): " : "Загружено: "),
          `карточек ${r.cards} (штук ${r.pieces}); новых ${r.created}, обновлено ${r.updated}, уже были ${r.skipped}; `
          + `контрагентов создано ${r.counterparties}, договоров лизинга ${r.contracts}, залогов ${r.pledges}.`),
        r.errors.length ? el("details", { open: true }, el("summary", {}, `Строки с ошибками не загружены (${r.errors.length})`),
          el("ul", {}, ...r.errors.map((e) => el("li", {}, e)))) : "",
      );
      if (!dryRun) {
        toast(`Загружено карточек: ${r.created}`, r.errors.length ? "error" : "ok");
        await done();
      }
    } catch (err) {
      errorBox.textContent = err.message;
    } finally {
      button.disabled = false;
    }
  }

  const check = el("button", { type: "button", class: "secondary" }, "Проверить");
  const submit = el("button", { type: "button" }, "Загрузить");
  const close = el("button", { type: "button", class: "secondary" }, "Закрыть");
  check.addEventListener("click", () => run(true, check));
  submit.addEventListener("click", () => run(false, submit));
  const dialog = el("dialog", { class: "dialog wide" },
    el("h2", {}, `Общий список имущества: ${file.name}`),
    el("p", { class: "muted" }, "Лист «ЛИЗИНГ» — имущество в лизинге и купленное (своё), лист «ОС» — основные средства, "
      + "загружаются как «учтено ранее» (без проводок). Что не сопоставлено — попадает в примечание карточки. "
      + "Повторная загрузка того же файла не задваивает карточки."
      + (preview.existing ? ` Уже загружено из этого списка или найдено по номерам: ${preview.existing}.` : "")),
    sheetsPart, places, lessors, suppliers, employees, pledges, multi, contracts, warnings,
    el("label", { class: "check" }, update, " Обновить уже загруженные карточки по файлу (изменения — в историю)"),
    resultBox, errorBox, el("div", { class: "form-actions" }, close, check, submit));
  document.body.append(dialog);
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.remove());
  dialog.showModal();
}

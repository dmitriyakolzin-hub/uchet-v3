// Объединение карточек имущества и разнесение мест из файла по ЦФО (docs/TZ.md, раздел 38, «Детали 30.3»).

import { api } from "../api.js";
import { money, parseNumber } from "../format.js";
import { el, toast } from "../ui.js";

function dialog(title, ...content) {
  const node = el("dialog", { class: "dialog wide" }, el("h2", {}, title), ...content);
  document.body.append(node);
  node.addEventListener("close", () => node.remove());
  node.showModal();
  return node;
}

function priceValue(text) {
  const n = parseNumber(text);
  return n !== null && /^\d+(\.\d{1,2})?$/.test(n) ? n : undefined;
}

function priceInput(value, label) {
  return el("input", { type: "text", inputmode: "decimal", value: value == null ? "" : money(value), size: 12, "aria-label": label });
}

/** «Собрать разбитые строки»: карточки одной строки общего списка, заведённые по штукам, — обратно в одну. */
export async function openSplitGroups({ org, done }) {
  let groups;
  try {
    groups = await api.get(`/api/organizations/${org.id}/asset-items/split-groups`);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  if (!groups.length) {
    toast("Разбитых по штукам строк общего списка нет");
    return;
  }
  const controls = [];
  const rows = groups.map((g) => {
    const box = el("input", { type: "checkbox", checked: !g.problems.length, disabled: g.problems.length > 0,
      "aria-label": `Объединить «${g.name}»` });
    const clear = el("input", { type: "checkbox", checked: g.price_flag, "aria-label": `Стереть цену «${g.name}»` });
    const price = priceInput(g.price, `Цена штуки «${g.name}»`);
    clear.addEventListener("change", () => { price.disabled = clear.checked; });
    price.disabled = clear.checked;
    controls.push({ g, box, clear, price });
    return el("tr", { class: g.price_flag || g.problems.length ? "warn" : "" },
      el("td", {}, box), el("td", {}, g.name),
      el("td", { class: "num" }, String(g.cards)),
      el("td", {}, `${g.first_number} … ${g.last_number}`),
      el("td", {}, [g.cfo_name, g.warehouse_name].filter(Boolean).join(", ") || "—"),
      el("td", {}, price, g.prices > 1 ? el("small", { class: "muted" }, ` (цены разные: ${g.prices})`) : ""),
      el("td", {}, el("label", { class: "inline" }, clear, g.price_flag ? " похоже на сумму договора" : " стереть")),
      el("td", { class: "muted" }, g.problems.join("; ")));
  });
  const all = el("input", { type: "checkbox", checked: true, "aria-label": "Все строки" });
  all.addEventListener("change", () => controls.forEach((c) => { if (!c.box.disabled) c.box.checked = all.checked; }));
  const output = el("div");
  const apply = el("button", { type: "button" }, "Объединить");
  const close = el("button", { type: "button", class: "secondary" }, "Закрыть");
  const node = dialog("Собрать разбитые строки",
    el("p", { class: "muted" }, "Строки общего списка, которые загрузка разбила на отдельные карточки по штукам. Из каждой "
      + "отмеченной строки останется одна карточка (с меньшим номером) с количеством; история, файлы и работы перейдут "
      + "в неё. Дорогие вещи, которые нужно учитывать поштучно (витрины, шкафы), — снимите отметку. Цену можно "
      + "исправить или стереть: жёлтым отмечены строки, где цена похожа на сумму договора."),
    el("div", { class: "sheet-scroll", style: "max-height: 55vh" },
      el("table", { class: "plain list-import" },
        el("thead", {}, el("tr", {}, el("th", {}, all), ...["Наименование", "Карточек", "Номера", "Место",
          "Цена штуки", "Цена", "Почему нельзя"].map((t) => el("th", {}, t)))),
        el("tbody", {}, ...rows))),
    output, el("div", { class: "form-actions" }, close, apply));
  close.addEventListener("click", () => node.close());
  apply.addEventListener("click", async () => {
    const body = { groups: {} };
    for (const c of controls) {
      if (!c.box.checked) continue;
      const choice = { clear_price: c.clear.checked };
      const value = c.price.value.trim();
      if (!c.clear.checked && value) {
        const n = priceValue(value);
        if (n === undefined) { toast(`Цена «${c.g.name}»: не число`, "error"); return; }
        choice.price = n;
      }
      body.groups[c.g.key] = choice;
    }
    if (!Object.keys(body.groups).length) { toast("Отметьте хотя бы одну строку", "error"); return; }
    apply.disabled = true;
    try {
      const r = await api.post(`/api/organizations/${org.id}/asset-items/merge-split`, body);
      output.replaceChildren(el("p", {}, el("b", {}, `Объединено строк: ${r.groups}, карточек убрано: ${r.removed}`)),
        r.errors.length ? el("ul", { class: "error" }, ...r.errors.map((e) => el("li", {}, e))) : "");
      toast(`Объединено строк: ${r.groups}`);
      await done();
      if (!r.errors.length) node.close();
    } catch (err) {
      output.replaceChildren(el("p", { class: "error" }, err.message));
    } finally {
      apply.disabled = false;
    }
  });
}

/** «Объединить…» для отмеченных в реестре карточек. */
export async function mergeSelected({ org, items, done }) {
  const ids = items.map((i) => i.id);
  let check;
  try {
    check = await api.post(`/api/organizations/${org.id}/asset-items/merge/check`, { ids });
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const sorted = [...items].sort((a, b) => a.number.localeCompare(b.number));
  const keep = el("select", { "aria-label": "Какая карточка остаётся" },
    ...sorted.map((i) => el("option", { value: i.id }, `${i.number} ${i.name}`)));
  const name = el("input", { type: "text", value: check.names[0] ?? "", size: 50, "aria-label": "Наименование",
    list: "merge-names" });
  const names = el("datalist", { id: "merge-names" }, ...check.names.map((n) => el("option", { value: n })));
  const price = priceInput(check.prices.length === 1 ? check.prices[0] : null, "Цена штуки");
  const clear = el("input", { type: "checkbox", "aria-label": "Без цены" });
  clear.addEventListener("change", () => { price.disabled = clear.checked; });
  const output = el("div");
  const apply = el("button", { type: "button", disabled: check.problems.length > 0 }, "Объединить");
  const close = el("button", { type: "button", class: "secondary" }, "Закрыть");
  const node = dialog(`Объединить карточки: ${items.length}`,
    check.problems.length
      ? el("div", {}, el("p", {}, "Эти карточки объединить нельзя:"),
        el("ul", { class: "error" }, ...check.problems.map((p) => el("li", {}, p))))
      : el("p", { class: "muted" }, `Останется одна карточка на ${check.quantity} шт. История, файлы и работы `
        + "остальных перейдут в неё, остальные карточки удалятся."),
    el("p", {}, el("label", {}, "Остаётся карточка ", keep)),
    el("p", {}, el("label", {}, "Наименование ", name, names)),
    el("p", {}, el("label", {}, "Цена штуки ", price,
      check.prices.length > 1 ? el("small", { class: "muted" }, " цены разные — пусто: средняя по штукам") : ""),
    " ", el("label", { class: "inline" }, clear, " без цены")),
    output, el("div", { class: "form-actions" }, close, apply));
  close.addEventListener("click", () => node.close());
  apply.addEventListener("click", async () => {
    const body = { ids, keep_id: Number(keep.value), name: name.value.trim(), clear_price: clear.checked };
    if (!clear.checked && price.value.trim()) {
      const n = priceValue(price.value.trim());
      if (n === undefined) { toast("Цена: не число", "error"); return; }
      body.purchase_price = n;
    }
    apply.disabled = true;
    try {
      const r = await api.post(`/api/organizations/${org.id}/asset-items/merge`, body);
      toast(`Объединено: ${r.number}, ${r.quantity} шт.`);
      node.close();
      await done();
    } catch (err) {
      output.replaceChildren(el("p", { class: "error" }, err.message));
      apply.disabled = false;
    }
  });
}

/** «Разнести места по ЦФО»: места из примечаний «Место в файле: …» → ЦФО и склад. */
export async function openPlaces({ org, ref, done }) {
  let places;
  try {
    places = await api.get(`/api/organizations/${org.id}/asset-items/places`);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  if (!places.length) {
    toast("Мест из файла без ЦФО нет — всё разнесено");
    return;
  }
  const cfoOptions = [["", "— не выбрано —"], ...ref.cfos.map((c) => [String(c.id), ref.cfoLabel.get(c.id)])]
    .sort((a, b) => (a[0] === "" ? -1 : b[0] === "" ? 1 : a[1].localeCompare(b[1], "ru")));
  const whOptions = [["", "— без склада —"], ...ref.warehouses.map((w) => [String(w.id), w.name])];
  const select = (items, value, label) => {
    const node = el("select", { "aria-label": label });
    for (const [v, t] of items) node.append(el("option", { value: v, selected: String(value ?? "") === v }, t));
    return node;
  };
  const controls = [];
  const rows = places.map((p) => {
    const cfo = select(cfoOptions, p.cfo_id, `ЦФО для «${p.text}»`);
    const wh = select(whOptions, p.warehouse_id, `Склад для «${p.text}»`);
    controls.push({ p, cfo, wh });
    const hint = p.cfo_id || p.warehouse_id ? el("small", { class: "muted" }, p.exact ? " точно" : " подсказка") : "";
    return el("tr", { class: p.cfo_id || p.warehouse_id ? "" : "warn" },
      el("td", {}, p.text), el("td", { class: "num" }, String(p.cards)), el("td", { class: "num" }, String(p.quantity)),
      el("td", {}, cfo, hint), el("td", {}, wh));
  });
  const output = el("div");
  const apply = el("button", { type: "button" }, "Проставить");
  const close = el("button", { type: "button", class: "secondary" }, "Закрыть");
  const node = dialog("Разнести места по ЦФО",
    el("p", { class: "muted" }, "Места из колонки «Место нахождения», для которых при загрузке не выбран ЦФО (у карточек "
      + "они записаны в примечании «Место в файле: …»). ЦФО выбирается один раз на место и проставляется всем его "
      + "карточкам; «на складе» с ЦФО становится «в эксплуатации», строка «Место в файле» уходит из примечания, "
      + "в историю пишется «место: — → …». Места без выбора остаются в списке — к ним можно вернуться позже."),
    el("div", { class: "sheet-scroll", style: "max-height: 55vh" },
      el("table", { class: "plain list-import" },
        el("thead", {}, el("tr", {}, ...["Место в файле", "Карточек", "Штук", "ЦФО", "Склад"].map((t) => el("th", {}, t)))),
        el("tbody", {}, ...rows))),
    output, el("div", { class: "form-actions" }, close, apply));
  close.addEventListener("click", () => node.close());
  apply.addEventListener("click", async () => {
    const body = { places: {} };
    for (const c of controls) {
      if (c.cfo.value || c.wh.value) {
        body.places[c.p.key] = { cfo_id: c.cfo.value ? Number(c.cfo.value) : null,
          warehouse_id: c.wh.value ? Number(c.wh.value) : null };
      }
    }
    if (!Object.keys(body.places).length) { toast("Не выбрано ни одного ЦФО или склада", "error"); return; }
    apply.disabled = true;
    try {
      const r = await api.post(`/api/organizations/${org.id}/asset-items/places`, body);
      toast(`Место проставлено карточкам: ${r.items}`);
      output.replaceChildren(el("p", {}, el("b", {}, `Место проставлено карточкам: ${r.items}`),
        r.skipped ? `. Пропущено (в перемещении или выбытии): ${r.skipped}` : ""));
      await done();
      node.close();
    } catch (err) {
      output.replaceChildren(el("p", { class: "error" }, err.message));
      apply.disabled = false;
    }
  });
}

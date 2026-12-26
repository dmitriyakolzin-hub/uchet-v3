import { el, openForm } from "./ui.js";
import { searchSelects } from "./combobox.js";

export function assetForm(config) {
  const dialog = openForm(config);
  searchSelects(dialog.querySelector("form"), ["counterparty_id", "lessor_id", "contract_id",
    "employee_id", "mol_id", "procurement_employee_id", "executor_id"]);
  return dialog;
}

export function fieldAddButton(form, name, label, onClick) {
  const combo = form.elements[name].closest(".combo");
  combo.classList.add("combo-with-add");
  combo.append(el("button", {type:"button", class:"secondary", "aria-label":label, title:label, onclick:onClick}, "+"));
}

// В документе хранится подпроект или проект, если подпроект не выбран.
import { el } from "./ui.js";

export function projectLabel(projects, id) {
  const project = projects.find((p) => p.id === id);
  if (!project) return "";
  const parent = projects.find((p) => p.id === project.parent_id);
  return parent ? parent.name + " / " + project.name : project.name;
}

export function projectFields(projects) {
  return [
    { name: "project_id", label: "Инвестиционный проект", type: "select",
      options: [["", "— не указан —"], ...projects.map((p) => [String(p.id), projectLabel(projects, p.id)])] },
    { name: "subproject_id", label: "Подпроект", type: "select", options: [["", "— без подпроекта —"]] },
  ];
}

export const projectValue = (v) => Number(v.subproject_id || v.project_id) || null;

export function wireProjectFields(container, projects, initial = null, visible = () => true) {
  const root = container.querySelector('[name="project_id"]');
  const sub = container.querySelector('[name="subproject_id"]');
  const chosen = projects.find((p) => p.id === Number(initial ?? root.value));
  const active = (p) => p.is_active !== false || p.id === chosen?.id || p.id === chosen?.parent_id;
  root.replaceChildren(el("option", { value: "" }, "— не указан —"),
    ...projects.filter((p) => !p.parent_id && active(p)).map((p) =>
      el("option", { value: p.id, selected: p.id === (chosen?.parent_id ?? chosen?.id) }, p.name)));
  if (!chosen) root.value = "";
  function refill(keep = "") {
    sub.replaceChildren(el("option", { value: "" }, "— без подпроекта —"),
      ...projects.filter((p) => String(p.parent_id) === root.value && active(p)).map((p) =>
        el("option", { value: p.id, selected: String(p.id) === String(keep) }, p.name)));
  }
  function refresh() {
    [root, sub].forEach((input) => {
      const label = input.closest("label") || container.querySelector('label[for="' + input.id + '"]');
      [label, input].filter(Boolean).forEach((n) => { n.hidden = !visible(); });
    });
  }
  refill(chosen?.parent_id ? chosen.id : "");
  root.addEventListener("change", () => { refill(); refresh(); });
  refresh();
  return { refresh, value: () => Number(sub.value || root.value) || null };
}

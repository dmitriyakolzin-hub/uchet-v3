// Аномалии в «Управленческом» (docs/TZ.md, раздел 36, «Детали 28.4»): месяц, сумма которого отличается от среднего
// строки за месяцы отчёта на порог и больше (по умолчанию 50 %), — жирным ярким цветом, ⚠ и пояснение; список под отчётом.
import { money } from "../format.js";
import { el } from "../ui.js";

const KEY = "management.anomalies";
const MIN_RUB = 1000;  // разница меньше 1 000 ₽ — не аномалия (мелкие статьи)
const MIN_SHARE = 0.01;  // у процентных строк — меньше 1 п. п.

function loadState() {
  try {
    const s = JSON.parse(localStorage.getItem(KEY) ?? "{}");
    return { on: s.on !== false, threshold: Number(s.threshold) > 0 ? Number(s.threshold) : 50 };
  } catch {
    return { on: true, threshold: 50 };
  }
}

export function anomalyBar(onChange) {
  const state = loadState();
  const on = el("input", { type: "checkbox", "aria-label": "Аномалии", checked: state.on });
  const threshold = el("input", { type: "number", min: "5", max: "1000", step: "5", value: String(state.threshold),
    "aria-label": "Порог аномалии, %", class: "anomaly-threshold" });
  const save = () => {
    state.on = on.checked;
    state.threshold = Number(threshold.value) > 0 ? Number(threshold.value) : 50;
    try {
      localStorage.setItem(KEY, JSON.stringify(state));
    } catch { /* без памяти браузера — только на эту страницу */ }
    onChange();
  };
  on.addEventListener("change", save);
  threshold.addEventListener("change", save);
  return {
    node: el("label", { class: "check", title: "Месяц отличается от среднего за месяц по строке на порог и больше — "
      + "жирным: зелёным, если это лучше (доходы выше, расходы ниже), красным — если хуже" },
    on, " Аномалии от среднего ≥ ", threshold, " %"),
    on: () => on.checked,
    threshold: () => state.threshold,
  };
}

const pct = (x) => Math.round(Math.abs(x) * 100).toLocaleString("ru-RU");

/** rows — строки отчёта (values[месяц].fact), months — [{key, title}]. Нулевые месяцы входят в среднее, но не отмечаются. */
export function findAnomalies(rows, months, threshold, format) {
  const found = new Map();
  if (months.length < 3) return found;
  for (const r of rows) {
    if (r.kind === "header") continue;
    const percent = r.value_format === "percent";
    const values = months.map((m) => Number(r.values?.[m.key]?.fact ?? 0));
    const avg = values.reduce((a, b) => a + b, 0) / values.length;
    if (!avg) continue;
    months.forEach((m, i) => {
      const x = values[i];
      if (!x) return;
      const diff = (x - avg) / Math.abs(avg);
      if (Math.abs(diff) * 100 < threshold || Math.abs(x - avg) < (percent ? MIN_SHARE : MIN_RUB)) return;
      const up = diff > 0;
      const tone = !r.better ? "neutral" : (up === (r.better > 0) ? "good" : "bad");
      const note = `на ${pct(diff)} % ${up ? "выше" : "ниже"} среднего за месяц (среднее ${format(r, avg)})`;
      found.set(`${r.key}|${m.key}`, { row: r, month: m, value: x, avg, tone, note });
    });
  }
  return found;
}

/** Список «Аномалии (N)» под отчётом; щелчок — переход к ячейке. */
export function anomalyList(found, format, onPick) {
  if (!found.size) return el("p", { class: "muted small anomaly-none" }, "Аномалий от среднего нет.");
  const items = [...found.values()].sort((a, b) => Math.abs(b.value - b.avg) - Math.abs(a.value - a.avg));
  return el("details", { class: "anomaly-list", open: true },
    el("summary", {}, `Аномалии (${found.size})`),
    el("ul", {}, ...items.map((a) => el("li", { class: `anomaly-${a.tone}` },
      el("button", { type: "button", class: "link", onclick: () => onPick(a) },
        `${a.row.code ? `${a.row.code} ` : ""}${a.row.title} — ${a.month.title}`),
      `: ${format(a.row, a.value)} — ${a.note}`))));
}

export const formatValue = (percentText) => (r, v) => (r.value_format === "percent" ? percentText(v) : money(v));

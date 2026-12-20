import { api, clearSession, hasSession, login } from "./api.js";
import { renderAccounts } from "./pages/accounts.js";
import { renderArticles } from "./pages/articles.js";
import { renderAssets } from "./pages/assets.js";
import { renderBudgets } from "./pages/budgets.js";
import { renderCalendar } from "./pages/calendar.js";
import { renderClosing } from "./pages/closing.js";
import { renderCommon } from "./pages/common.js";
import { renderCurrencies } from "./pages/currencies.js";
import { renderDashboard } from "./pages/dashboard.js";
import { renderFixedAssets } from "./pages/fixedassets.js";
import { renderFinancialModel } from "./pages/financialmodel.js";
import { renderImport } from "./pages/import.js";
import { renderJournal } from "./pages/journal.js";
import { renderMoney } from "./pages/money.js";
import { renderOpening } from "./pages/opening.js";
import { renderOrganizations } from "./pages/organizations.js";
import { renderPassword } from "./pages/password.js";
import { renderPayroll } from "./pages/payroll.js";
import { renderPurchases } from "./pages/purchases.js";
import { renderReferences } from "./pages/references.js";
import { renderReports } from "./pages/reports.js";
import { renderUsers } from "./pages/users.js";
import { el } from "./ui.js";

const PAGES = {
  journal: { title: "Журнал операций", render: renderJournal },
  dashboard: { title: "Дашборд", render: renderDashboard },
  money: { title: "Деньги", render: renderMoney },
  calendar: { title: "Платёжный календарь", render: renderCalendar },
  purchases: { title: "Закупки", render: renderPurchases },
  opening: { title: "Начальные остатки", render: renderOpening },
  reports: { title: "Отчёты", render: renderReports },
  financialmodel: { title: "Финансовая модель", render: renderFinancialModel },
  budgets: { title: "Бюджеты", render: renderBudgets },
  payroll: { title: "Зарплата", render: renderPayroll },
  fixedassets: { title: "Основные средства", render: renderFixedAssets },
  assets: { title: "Имущество", render: renderAssets },
  closing: { title: "Закрытие периода", render: renderClosing },
  import: { title: "Загрузка из Excel", render: renderImport },
  organizations: { title: "Организации", render: renderOrganizations },
  references: { title: "Справочники", render: renderReferences },
  accounts: { title: "План счетов", render: renderAccounts },
  articles: { title: "Статьи ДДС и ОПиУ", render: renderArticles },
  currencies: { title: "Валюты", render: renderCurrencies },
  common: { title: "Общие справочники", render: renderCommon },
  users: { title: "Пользователи", render: renderUsers, adminOnly: true },
  password: { title: "Сменить пароль", render: renderPassword },
};
const DEFAULT_PAGE = "journal";

const loginView = document.getElementById("login-view");
const appView = document.getElementById("app-view");
const nav = document.getElementById("nav");
const view = document.getElementById("view");
const form = document.getElementById("login-form");
const loginError = document.getElementById("login-error");

let me = null;

function showLogin() {
  me = null;
  appView.hidden = true;
  loginView.hidden = false;
  form.login.focus();
}

// роли с узким меню: сотрудник — свои операции и заявки (раздел 30); руководитель ЦФУ — только заявки на оплату
// и на имущество (docs/TZ.md, разделы 24, 28); инженер, оператор АХО, МОЛ —
// только имущество (раздел 28). Если во всех организациях у пользователя такие роли — меню из их разделов.
const LIMITED = { employee: ["journal", "calendar", "assets"], executor_head: ["journal", "dashboard", "reports", "financialmodel", "calendar", "assets", "budgets"], engineer: ["assets"], aho_operator: ["assets"], mol: ["assets"] };
const limitedPages = () => {
  if (me.is_admin || !me.memberships?.length || !me.memberships.every((m) => LIMITED[m.role])) return null;
  // «видит все заявки / всё имущество» (22.6) добавляет календарь и имущество в узкое меню
  return new Set(["password", ...me.memberships.flatMap((m) => [...LIMITED[m.role],
    ...(m.see_all_requests ? ["calendar", "assets"] : []), ...(m.see_all_assets ? ["assets"] : [])])]);
};
const allowed = (key, page) => (!page.adminOnly || me.can_manage) && (!limitedPages() || limitedPages().has(key));

function buildNav() {
  nav.replaceChildren(
    ...Object.entries(PAGES)
      .filter(([key, page]) => allowed(key, page))
      .map(([key, page]) => el("a", { href: `#/${key}`, "data-page": key }, page.title)),
  );
}

async function route() {
  if (!me) return;
  const limited = limitedPages();
  const home = limited ? [...limited].find((k) => k !== "password") : DEFAULT_PAGE;
  let key = location.hash.replace(/^#\//, "").split("?")[0] || home;  // «#/assets?item=5» — раздел «assets»
  if (!PAGES[key] || !allowed(key, PAGES[key])) key = home;
  for (const link of nav.querySelectorAll("a")) {
    link.classList.toggle("active", link.dataset.page === key);
  }
  document.title = `${PAGES[key].title} — Учёт v3`;
  // Каждый переход рисует в свой контейнер: если пользователь ушёл со страницы, пока она грузилась,
  // запоздавшая отрисовка попадёт в отсоединённый контейнер и не затрёт новую страницу
  const container = el("div", {}, el("p", { class: "muted" }, "Загрузка…"));
  view.replaceChildren(container);
  try {
    await PAGES[key].render(container, { me });
  } catch (err) {
    if (err.status !== 401) container.replaceChildren(el("p", { class: "error" }, err.message));
  }
}

async function showApp() {
  try {
    me = await api.get("/api/auth/me");
    // финансовый директор — как администратор: пользователи, общие справочники, организации (22.1)
    me.can_manage = me.is_admin || (me.memberships ?? []).some((m) => m.role === "finance_director");
  } catch {
    clearSession();
    showLogin();
    return;
  }
  document.getElementById("user-name").textContent = me.full_name || me.login;
  buildNav();
  loginView.hidden = true;
  appView.hidden = false;
  await route();
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  loginError.textContent = "";
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    await login(form.login.value, form.password.value);
    form.reset();
    await showApp();
  } catch (err) {
    loginError.textContent = err.message;
  } finally {
    button.disabled = false;
  }
});

document.getElementById("logout").addEventListener("click", () => {
  clearSession();
  showLogin();
});

window.addEventListener("hashchange", route);
window.addEventListener("session-expired", showLogin);

if (hasSession()) showApp();
else showLogin();

"""Графики кредитов, займов и лизинга → план ДДС и ОПиУ версии бюджета (docs/TZ.md, раздел 36, «Детали 28.1»).

Строка графика: дата, получение, основной долг (у лизинга — лизинговый платёж), проценты. «Заложить в план» складывает
строки по месяцам бюджета в плановые ячейки, помеченные графиком (operations.plan_debt_id):
  ДДС — получение → статья получения, основной долг → статья погашения (лизинговый платёж), проценты → статья процентов;
  ОПиУ — кредит: проценты; лизинг: платёж (основной долг + проценты) без НДС по ставке графика.
Повтор заменяет ячейки графика; ручной план той же статьи хранится отдельно.
"""

import datetime as dt
import io
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import openpyxl
from openpyxl.styles import Font
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Account,
    Article,
    Budget,
    BudgetVersion,
    Cfo,
    Contract,
    ContractPayment,
    Counterparty,
    DebtSchedule,
    DebtScheduleLine,
    LegalEntity,
    Operation,
    User,
)
from app.schemas.journal import OperationIn
from app.services import journal, plan

CENT = Decimal("0.01")
ZERO = Decimal("0")
MAX_LINES = 1000
MAX_HEADER_ROWS = 30


class DebtError(ValueError):
    """Графиком так распорядиться нельзя; текст — для пользователя."""


@dataclass
class LineIn:
    pay_date: dt.date
    draw: Decimal = ZERO
    principal: Decimal = ZERO
    interest: Decimal = ZERO


@dataclass
class ParseResult:
    lines: list[LineIn] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # «строка N: причина»


def _q(value: Decimal) -> Decimal:
    return value.quantize(CENT, ROUND_HALF_UP)


# --- Проверка карточки ---


def _article_ok(db: Session, organization_id: int, article_id: int | None, kind: str, title: str) -> None:
    if article_id is None:
        return
    allowed = {a.id for a, _ in plan.plan_articles(db, organization_id, kind)}
    if article_id not in allowed:
        article = db.get(Article, article_id)
        name = f"«{article.name}»" if article is not None and article.organization_id == organization_id else "Статья"
        what = "ДДС" if kind == "cf" else "ОПиУ"
        raise DebtError(f"{title}: {name} не подходит — нужна статья {what} без подстатей с шаблоном проводки")


def validate(db: Session, s: DebtSchedule) -> None:
    org = s.organization_id
    entity = db.get(LegalEntity, s.legal_entity_id)
    if entity is None or entity.organization_id != org:
        raise DebtError("Юрлицо не найдено в этой организации")
    if s.counterparty_id is not None:
        cp = db.get(Counterparty, s.counterparty_id)
        if cp is None or cp.organization_id != org:
            raise DebtError("Контрагент не найден в этой организации")
    if s.contract_id is not None:
        contract = db.get(Contract, s.contract_id)
        if contract is None or contract.organization_id != org:
            raise DebtError("Договор не найден в этой организации")
        if contract.lease_monthly is not None and s.id and db.scalar(select(ContractPayment.id).where(
                ContractPayment.debt_schedule_id == s.id).limit(1)):
            raise DebtError("График лизинга по этому договору уже ведётся на вкладке «Имущество → Лизинг»")
        if s.counterparty_id is None:
            s.counterparty_id = contract.counterparty_id
        elif contract.counterparty_id != s.counterparty_id:
            raise DebtError("Договор заключён с другим контрагентом")
    if s.cfo_id is not None:
        cfo = db.get(Cfo, s.cfo_id)
        if cfo is None or cfo.organization_id != org:
            raise DebtError("ЦФО не найден в этой организации")
    if s.vat_rate is not None and not (ZERO <= s.vat_rate < 100):
        raise DebtError("Ставка НДС — от 0 до 99 %")
    _article_ok(db, org, s.draw_article_id, "cf", "Статья получения")
    _article_ok(db, org, s.principal_article_id, "cf",
                "Статья лизингового платежа" if s.kind == "leasing" else "Статья погашения")
    _article_ok(db, org, s.interest_article_id, "cf", "Статья уплаты процентов")
    _article_ok(db, org, s.pl_article_id, "pl", "Статья ОПиУ")


# --- Строки графика ---


def set_lines(db: Session, s: DebtSchedule, lines: list[LineIn]) -> int:
    """Заменить строки графика; строки одной даты складываются, пустые не сохраняются."""
    if len(lines) > MAX_LINES:
        raise DebtError(f"В графике больше {MAX_LINES} строк")
    merged: dict[dt.date, list[Decimal]] = {}
    for line in lines:
        values = [line.draw or ZERO, line.principal or ZERO, line.interest or ZERO]
        if any(v < 0 for v in values):
            raise DebtError(f"{line.pay_date:%d.%m.%Y}: суммы графика не могут быть отрицательными")
        bucket = merged.setdefault(line.pay_date, [ZERO, ZERO, ZERO])
        for i, v in enumerate(values):
            bucket[i] += _q(v)
    s.lines.clear()
    db.flush()
    for day, (draw, principal, interest) in sorted(merged.items()):
        if draw or principal or interest:
            s.lines.append(DebtScheduleLine(pay_date=day, draw=draw, principal=principal, interest=interest))
    db.flush()
    return len(s.lines)


def opening(s: DebtSchedule) -> Decimal:
    """Долг до первой строки: график может начинаться с уже взятого кредита — тогда это погашение сверх получений."""
    return max(sum((ln.principal - ln.draw for ln in s.lines), ZERO), ZERO)


def balances(s: DebtSchedule) -> list[Decimal]:
    """Остаток основного долга после каждой строки."""
    remaining = opening(s)
    result = []
    for ln in s.lines:
        remaining += ln.draw - ln.principal
        result.append(remaining)
    return result


def debt_at(s: DebtSchedule, day: dt.date) -> Decimal:
    """Остаток долга по графику на конец дня."""
    remaining = opening(s)
    for ln in s.lines:
        if ln.pay_date <= day:
            remaining += ln.draw - ln.principal
    return remaining


# --- Excel ---

HEADERS = {
    "date": ("дата",),
    "draw": ("получ", "выдач", "поступ"),
    "interest": ("процент",),
    "principal": ("основн", "погашен", "лизингов", "платеж", "платёж", "сумма"),
}


def _kind_of(header: str) -> str | None:
    text = header.lower().replace("ё", "е")
    if any(w in text for w in HEADERS["date"]):
        return "date"
    if any(w in text for w in HEADERS["interest"]) and "без" not in text:
        return "interest"
    if any(w in text for w in HEADERS["draw"]):
        return "draw"
    if any(w.replace("ё", "е") in text for w in HEADERS["principal"]):
        return "principal"
    return None


def _priority(header: str) -> int:
    """Если колонок «основного долга» несколько: «основной долг» лучше «погашения», та — лучше «суммы платежа»."""
    text = header.lower()
    for i, w in enumerate(("основн", "погашен", "лизингов", "платеж", "платёж", "сумма")):
        if w in text:
            return i
    return 99


def _money(value) -> Decimal | None:
    if value is None or value == "":
        return ZERO
    if isinstance(value, (int, float)):
        return _q(Decimal(str(value)))
    text = re.sub(r"[\s ₽р.]*$", "", str(value).strip()).replace(" ", "").replace(" ", "").replace(",", ".")
    if text in ("", "-", "—"):
        return ZERO
    try:
        return _q(Decimal(text))
    except InvalidOperation:
        return None


def _date(value) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        m = re.match(r"^\s*(\d{1,2})[./](\d{1,2})[./](\d{2,4})\s*$", value)
        if m:
            day, month, year = (int(x) for x in m.groups())
            try:
                return dt.date(year + 2000 if year < 100 else year, month, day)
            except ValueError:
                return None
    return None


def parse_xlsx(raw: bytes) -> ParseResult:
    """Первый лист: строка заголовков — в первых 30 строках (есть «дата» и хотя бы одна сумма)."""
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 — любой битый файл
        raise DebtError("Не удалось прочитать файл — нужен Excel (.xlsx)") from None
    rows = list(wb.worksheets[0].iter_rows(values_only=True))
    columns: dict[str, int] = {}
    start = None
    for index, row in enumerate(rows[:MAX_HEADER_ROWS]):
        found: dict[str, tuple[int, int]] = {}
        for col, cell in enumerate(row):
            if not isinstance(cell, str):
                continue
            kind = _kind_of(cell)
            if kind is None:
                continue
            rank = _priority(cell) if kind == "principal" else 0
            if kind not in found or rank < found[kind][1]:
                found[kind] = (col, rank)
        if "date" in found and set(found) & {"draw", "principal", "interest"}:
            columns = {k: v[0] for k, v in found.items()}
            start = index + 1
            break
    if start is None:
        raise DebtError("Не нашёл заголовки: нужна колонка «Дата» и хотя бы одна из «Получение», "
                        "«Основной долг» (или «Лизинговый платёж»), «Проценты»")
    result = ParseResult()
    for number, row in enumerate(rows[start:], start=start + 1):
        cells = list(row) + [None] * 10
        text = " ".join(str(c) for c in row if isinstance(c, str)).lower()
        day = _date(cells[columns["date"]])
        if day is None:
            if any(c not in (None, "") for c in row) and "итог" not in text:
                result.skipped.append(f"строка {number}: нет даты")
            continue
        if "итог" in text:
            continue
        amounts = {}
        for kind in ("draw", "principal", "interest"):
            value = _money(cells[columns[kind]]) if kind in columns else ZERO
            if value is None:
                result.skipped.append(f"строка {number}: не число в колонке «{kind}»")
                break
            amounts[kind] = abs(value)
        else:
            if any(amounts.values()):
                result.lines.append(LineIn(day, **amounts))
    if not result.lines:
        raise DebtError("В файле нет строк графика с датой и суммой")
    return result


def template_xlsx(s: DebtSchedule | None = None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "График"
    leasing = s is not None and s.kind == "leasing"
    ws.append(["Дата", "Получение", "Лизинговый платёж" if leasing else "Основной долг", "Проценты", "Остаток долга"])
    if s is not None:
        for ln, rest in zip(s.lines, balances(s)):
            ws.append([ln.pay_date, float(ln.draw), float(ln.principal), float(ln.interest), float(rest)])
    for c in ws[1]:
        c.font = Font(bold=True)
    for cell in ws["A"][1:]:
        cell.number_format = "DD.MM.YYYY"
    for col in "BCDE":
        ws.column_dimensions[col].width = 18
        for cell in ws[col][1:]:
            cell.number_format = "#,##0.00"
    ws.column_dimensions["A"].width = 12
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# --- План ---


def _root_cfo(db: Session, organization_id: int) -> int:
    roots = list(db.scalars(select(Cfo.id).where(Cfo.organization_id == organization_id, Cfo.parent_id.is_(None),
                                                 Cfo.is_active)))
    if len(roots) != 1:
        raise DebtError("Укажите в графике ЦФО: в организации не один верхний ЦФО")
    return roots[0]


def _with_party(db: Session, posting, s: DebtSchedule):
    """Контрагент и договор графика — на стороне, где они ведутся (66, 67, 76)."""
    for side, account_id in (("debit", posting.debit_account_id), ("credit", posting.credit_account_id)):
        kinds = {a.kind for a in db.get(Account, account_id).analytics}
        analytics = getattr(posting, side)
        if "counterparty" in kinds and s.counterparty_id is not None:
            analytics.counterparty = s.counterparty_id
        if "contract" in kinds and s.contract_id is not None:
            analytics.contract = s.contract_id
    return posting


def cells_of(db: Session, s: DebtSchedule, budget: Budget) -> dict[tuple[str, int, int], Decimal]:
    """(вид плана, статья, месяц) → сумма за месяцы бюджета; без статьи — ошибка, если сумма есть."""
    result: dict[tuple[str, int, int], Decimal] = {}
    leasing = s.kind == "leasing"
    titles = {"draw": "получения", "principal": "лизингового платежа" if leasing else "погашения",
              "interest": "уплаты процентов"}

    def add(kind: str, article_id: int | None, title: str, month: int, amount: Decimal) -> None:
        if not amount:
            return
        if article_id is None:
            raise DebtError(f"«{s.name}»: в графике есть суммы {title}, выберите статью в карточке графика")
        key = (kind, article_id, month)
        result[key] = result.get(key, ZERO) + amount

    for ln in s.lines:
        if ln.pay_date.year != budget.year or ln.pay_date.month not in budget.months:
            continue
        m = ln.pay_date.month
        add("cf", s.draw_article_id, titles["draw"], m, ln.draw)
        add("cf", s.principal_article_id, titles["principal"], m, ln.principal)
        if leasing and s.interest_article_id is None:
            add("cf", s.principal_article_id, titles["principal"], m, ln.interest)  # платёж целиком
        else:
            add("cf", s.interest_article_id, titles["interest"], m, ln.interest)
        if s.pl_article_id is not None:
            expense = ln.principal + ln.interest if leasing else ln.interest
            if leasing and s.vat_rate:
                expense = _q(expense * 100 / (100 + s.vat_rate))
            if expense:
                result[("pl", s.pl_article_id, m)] = result.get(("pl", s.pl_article_id, m), ZERO) + expense
    return result


def unlay(db: Session, version: BudgetVersion, s: DebtSchedule) -> int:
    ops = list(db.scalars(select(Operation).where(Operation.budget_version_id == version.id,
                                                  Operation.plan_debt_id == s.id)))
    for op in ops:
        db.delete(op)
    db.flush()
    return len(ops)


def lay(db: Session, version: BudgetVersion, s: DebtSchedule, user: User) -> int:
    """Заложить график в черновик версии: прежние ячейки графика заменяются. Возвращает число ячеек."""
    budget = db.get(Budget, version.budget_id)
    if budget.organization_id != s.organization_id:
        raise DebtError("График другой организации")
    if version.status != "draft":
        raise DebtError("Закладывать график можно только в черновик версии; для пересмотра создайте новую версию")
    cells = cells_of(db, s, budget) if s.is_active else {}
    unlay(db, version, s)
    articles = {a.id: a for a in db.scalars(select(Article).where(Article.id.in_({k[1] for k in cells})))}
    pl_cfo = None
    if any(k[0] == "pl" for k in cells):
        pl_cfo = s.cfo_id or _root_cfo(db, s.organization_id)
    for (kind, article_id, month), amount in sorted(cells.items()):
        article = articles[article_id]
        cfo_id = pl_cfo if kind == "pl" else None
        op = Operation(organization_id=s.organization_id, number=0, status="plan", created_by=user.id,
                       budget_version_id=version.id, plan_kind=kind, plan_cfo_id=cfo_id, plan_debt_id=s.id)
        posting = _with_party(db, plan._posting(db, kind, article, cfo_id, amount), s)
        body = OperationIn(legal_entity_id=s.legal_entity_id, op_date=dt.date(budget.year, month, 1),
                           article_id=article.id, description=f"План по графику: {s.name}", postings=[posting])
        try:
            journal.save_draft(db, op, body, user)
        except journal.JournalError as exc:
            raise DebtError(f"«{s.name}»: {exc}") from None
        db.add(op)
    db.flush()
    return len(cells)


def laid_versions(db: Session, schedule_id: int) -> list[BudgetVersion]:
    ids = set(db.scalars(select(Operation.budget_version_id).where(Operation.plan_debt_id == schedule_id).distinct()))
    return list(db.scalars(select(BudgetVersion).where(BudgetVersion.id.in_(ids)))) if ids else []


def draft_versions(db: Session, organization_id: int) -> list[BudgetVersion]:
    return list(db.scalars(select(BudgetVersion).join(Budget, Budget.id == BudgetVersion.budget_id)
                           .where(Budget.organization_id == organization_id, BudgetVersion.status == "draft")
                           .order_by(BudgetVersion.id)))


def sync_budgets(db: Session, s: DebtSchedule, user: User) -> int:
    """«Учитывать в бюджетах» (docs/TZ.md, «Детали 33.2»): отметка стоит — график заложен во все черновики версий, куда
    попадают его месяцы; снята (или график в архиве) — убран из черновиков. Утверждённые версии не меняются.
    Возвращает число черновиков, где лежит график."""
    count = 0
    for version in draft_versions(db, s.organization_id):
        budget = db.get(Budget, version.budget_id)
        if s.in_budget and s.is_active and cells_of(db, s, budget):
            lay(db, version, s, user)
            count += 1
        else:
            unlay(db, version, s)
    return count


def lay_auto(db: Session, version: BudgetVersion, user: User) -> int:
    """Новая версия-черновик получает графики с отметкой «учитывать в бюджетах»; график с ошибкой (нет статьи) пропускается."""
    budget = db.get(Budget, version.budget_id)
    count = 0
    for s in db.scalars(select(DebtSchedule).where(DebtSchedule.organization_id == budget.organization_id,
                                                   DebtSchedule.in_budget, DebtSchedule.is_active)):
        try:
            with db.begin_nested():
                if cells_of(db, s, budget):
                    lay(db, version, s, user)
                    count += 1
        except DebtError:
            continue
    return count


def refresh(db: Session, s: DebtSchedule, user: User) -> int:
    """График изменился — пересчитать его ячейки в черновиках версий, куда он заложен
    (с отметкой «учитывать в бюджетах» — во всех черновиках)."""
    if s.in_budget:
        return sync_budgets(db, s, user)
    count = 0
    for version in laid_versions(db, s.id):
        if version.status == "draft":
            lay(db, version, s, user)
            count += 1
    return count


def check_delete(db: Session, s: DebtSchedule) -> None:
    fixed = [v for v in laid_versions(db, s.id) if v.status != "draft"]
    if fixed:
        raise DebtError("График заложен в утверждённую или архивную версию бюджета — удалить нельзя, "
                        "отправьте его в архив (план версии не изменится)")

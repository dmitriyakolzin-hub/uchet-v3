"""Управленческий отчёт по форме организации (docs/TZ.md, раздел 19, «Детали 9.4»).

Строка-статья — сумма по статье с подстатьями (ОПиУ — по начислению, только ДДС — по деньгам) в привычном знаке:
доходы, поступления, расходы и выплаты — положительные. Показатель — формула по кодам строк («3.2 + 1.3»).
Отбор проводок — тот же `ReportFilter.lines` (select_lines), что у ОПиУ и ДДС.
"""

import datetime as dt
import re
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import Account, Article, ReportFormRow
from app.services import reports
from app.services.articles import subtree_ids
from app.services.reports import ZERO, ReportFilter

INCOME_SECTIONS = ("revenue", "other_income")
CENTS = Decimal("0.01")
PERCENT_STEP = Decimal("0.0001")  # доля с точностью до сотой процента
TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)*)\.?|([()+\-*/]))")
OPERATORS = "+-*/()"


class FormulaError(ValueError):
    pass


def parse_formula(text: str) -> list[str]:
    """Формула → токены: коды строк, «+», «−», «×» («*»), «÷» («/»), скобки (27.1). Проверяет, что формула правильная."""
    text = (text or "").replace("−", "-").replace("×", "*").replace("÷", "/").replace(":", "/").strip()
    tokens, pos = [], 0
    while pos < len(text):
        m = TOKEN.match(text, pos)
        if not m or m.end() == pos:
            if not text[pos:].strip():
                break
            raise FormulaError(f"непонятный символ в формуле: «{text[pos:pos + 10].strip()}»")
        tokens.append(m.group(1) or m.group(2))
        pos = m.end()
    _Parser(tokens, lambda code: ZERO).run()  # проверка порядка знаков и скобок
    return tokens


def formula_codes(tokens: list[str]) -> list[str]:
    """Коды строк, на которые ссылается формула."""
    return [t for t in tokens if t not in OPERATORS]


class _Parser:
    """Разбор с приоритетом: сначала скобки и унарный минус, потом «×» и «÷», потом «+» и «−».
    Деление на ноль даёт ноль (как «ЕСЛИ(знаменатель = 0; 0; …)» в Excel)."""

    def __init__(self, tokens: list[str], value_of):
        self.tokens, self.value_of, self.pos = tokens, value_of, 0

    def peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def run(self) -> Decimal:
        if not self.tokens:
            return ZERO
        value = self.expr()
        if self.peek() == ")":
            raise FormulaError("лишняя закрывающая скобка")
        if self.peek() is not None:
            raise FormulaError("между кодами нужен знак «+», «−», «×» или «÷»")
        return value

    def expr(self) -> Decimal:
        value = self.term()
        while self.peek() in ("+", "-"):
            op = self.tokens[self.pos]
            self.pos += 1
            right = self.term()
            value = value + right if op == "+" else value - right
        return value

    def term(self) -> Decimal:
        value = self.unary()
        while self.peek() in ("*", "/"):
            op = self.tokens[self.pos]
            self.pos += 1
            right = self.unary()
            if op == "*":
                value = value * right
            else:
                value = ZERO if right == 0 else value / right
        return value

    def unary(self) -> Decimal:
        t = self.peek()
        if t == "-":
            self.pos += 1
            return -self.unary()
        if t is None:
            raise FormulaError("формула не закончена")
        if t == "(":
            self.pos += 1
            value = self.expr()
            if self.peek() != ")":
                raise FormulaError("формула не закончена: не хватает закрывающей скобки")
            self.pos += 1
            return value
        if t in OPERATORS:
            raise FormulaError("два знака подряд" if t in "+*/" else "лишняя закрывающая скобка")
        self.pos += 1
        return Decimal(self.value_of(t))


def evaluate(tokens: list[str], value_of) -> Decimal:
    """Значение формулы; value_of(код) — значение строки."""
    return _Parser(tokens, value_of).run()


@dataclass
class FormRowResult:
    row: ReportFormRow
    level: int
    parent: str | None
    fact: dict[str, Decimal]
    plan: dict[str, Decimal]
    drill: dict | None
    error: str = ""
    better: int = 1  # рост суммы — лучше (1), хуже (−1: расходы, выплаты), без оценки (0: заголовок)


def _sign(article: Article) -> int:
    """Множитель к «кредит − дебет», чтобы сумма была в привычном знаке: доходы, расходы, поступления, выплаты — плюсом.
    Статья ОПиУ: доход — кредит, расход — дебет; статья только ДДС: поступление — дебет денег, выплата — кредит."""
    if article.is_pl:
        if article.pl_section == "internal":  # внутренняя выручка — доход, внутренняя закупка — расход
            return -1 if article.system_key == "internal_purchase" else 1
        return 1 if article.pl_section in INCOME_SECTIONS else -1
    return -1 if article.cash_flow_direction == "inflow" else 1


def _sums(db: Session, f: ReportFilter, columns) -> tuple[dict, dict]:
    """Суммы по статьям и месяцам: ОПиУ (кредит − дебет по «Статье ОПиУ») и деньги (кредит − дебет по счетам денег)."""
    def collect(lines, item) -> dict[int, dict[str, Decimal]]:
        # месяц и знак — во вложенном запросе, иначе PostgreSQL не узнаёт выражение в GROUP BY
        marked = select(func.to_char(lines.c.op_date, "YYYY-MM").label("month"), item.label("article_id"),
                        case((lines.c.side == "credit", lines.c.amount_rub), else_=-lines.c.amount_rub).label("signed"),
                        ).where(item.is_not(None)).subquery()
        result: dict[int, dict[str, Decimal]] = {}
        for month, article_id, amount in db.execute(
                select(marked.c.month, marked.c.article_id, func.coalesce(func.sum(marked.c.signed), 0))
                .group_by(marked.c.month, marked.c.article_id)).all():
            values = result.setdefault(article_id, {c.key: ZERO for c in columns})
            values[month] = values.get(month, ZERO) + Decimal(amount)
            values["total"] += Decimal(amount)
        return result

    reformation = list(db.scalars(select(Account.id).where(Account.code == "84")))
    pl_lines = f.lines(date_from=f.date_from, date_to=f.date_to, opening=False,
                       exclude_corr_account_ids=reformation).subquery()
    money = reports.money_account_ids(db)
    cash_lines = f.lines(date_from=f.date_from, date_to=f.date_to, opening=False, account_ids=money,
                         exclude_corr_account_ids=money).subquery()
    return collect(pl_lines, pl_lines.c.pl_item), collect(cash_lines, cash_lines.c.cash_flow_item)


def _cumulative_start(row: ReportFormRow, f: ReportFilter) -> dt.date:
    return row.opening_from or dt.date(f.date_from.year, 1, 1)


def build(db: Session, f: ReportFilter, plan_pl: ReportFilter | None, plan_cf: ReportFilter | None,
          cumulate: bool = True, *, amounts_override: tuple[dict, dict] | None = None) -> tuple[list, list[FormRowResult]]:
    """Строки формы с фактом (и планом, если заданы фильтры плана) по месяцам.
    cumulate=False — накопительные строки без накопления (для месяцев до начала отчёта)."""
    form = list(db.scalars(select(ReportFormRow).where(ReportFormRow.organization_id == f.organization_id)
                           .order_by(ReportFormRow.position)))
    columns = reports.month_columns(f.date_from, f.date_to)
    keys = [c.key for c in columns]
    month_keys = keys[:-1]
    # накопительные строки (27.1): месяцы от начала накопления до начала отчёта — тем же отчётом без накопления
    cumulative = {r.id: r for r in form if cumulate and r.cumulative and r.kind == "indicator"}
    before: dict[int, Decimal] = {}
    if cumulative:
        earliest = min(_cumulative_start(r, f) for r in cumulative.values())
        if earliest < f.date_from:
            prefix_f = replace(f, date_from=earliest, date_to=f.date_from - dt.timedelta(days=1))
            prefix_columns, prefix = build(db, prefix_f, None, None, cumulate=False)
            for x in prefix:
                if x.row.id in cumulative:
                    start = f"{_cumulative_start(x.row, f):%Y-%m}"
                    before[x.row.id] = sum((x.fact[c.key] for c in prefix_columns[:-1] if c.key >= start), ZERO)
    zero = lambda: {k: ZERO for k in keys}  # noqa: E731
    # Финансовая модель подставляет только суммы статей. Дерево, знаки,
    # проценты, накопление и формулы остаются общими с управленческим отчётом.
    fact_pl, fact_cf = amounts_override if amounts_override is not None else _sums(db, f, columns)
    plan_sums = (_sums(db, plan_pl, columns)[0] if plan_pl else {}, _sums(db, plan_cf, columns)[1] if plan_cf else {})
    articles = {a.id: a for a in db.scalars(select(Article).where(Article.organization_id == f.organization_id))}
    money = reports.money_account_ids(db)
    reformation = list(db.scalars(select(Account.id).where(Account.code == "84")))

    def article_values(article: Article, pl: dict, cf: dict, invert: bool) -> dict[str, Decimal]:
        source = pl if article.is_pl else cf
        sign = -_sign(article) if invert else _sign(article)
        values = zero()
        for article_id in subtree_ids(db, article.id):
            for k, v in source.get(article_id, {}).items():
                values[k] += sign * v
        return values

    results: list[FormRowResult] = []
    by_code: dict[str, FormRowResult] = {}
    by_article: dict[int, FormRowResult] = {}  # строки-статьи, уже прошедшие (родитель в файле — выше подстатьи)
    for row in form:
        parent, level = None, 0
        if row.kind == "article" and row.article_id in articles:
            up = articles[row.article_id].parent_id
            while up is not None and up in articles:
                if up in by_article:  # ближайшая статья-предок, которая есть в форме
                    parent, level = f"row:{by_article[up].row.id}", by_article[up].level + 1
                    break
                up = articles[up].parent_id
        result = FormRowResult(row, level, parent, zero(), zero(), None)
        if row.kind == "article":
            article = articles.get(row.article_id)
            if article is None:
                result.error = "статья не найдена в справочнике"
            else:
                income = (article.pl_section in INCOME_SECTIONS) if article.is_pl \
                    else article.cash_flow_direction == "inflow"
                result.better = 1 if income else -1  # доход, поступление — рост лучше; расход, выплата — хуже
                if row.invert:
                    result.better = -result.better
                result.fact = article_values(article, fact_pl, fact_cf, row.invert)
                result.plan = article_values(article, *plan_sums, row.invert)
                if article.is_pl:  # те же условия, что у суммы: ОПиУ без реформации, деньги без переводов
                    result.drill = {"period": "turnover", "a_tree": [f"pl_item:{article.id}"], "opening": False,
                                    "exclude_corr_ids": reformation}
                else:
                    result.drill = {"period": "turnover", "a_tree": [f"cash_flow_item:{article.id}"], "opening": False,
                                    "account_id": money, "exclude_corr_ids": money}
        if row.kind == "header":
            result.better = 0
        results.append(result)
        if row.code:
            by_code[row.code] = result
        if row.kind == "article" and row.article_id:
            by_article[row.article_id] = result

    # показатели: формулы по кодам (показатель может ссылаться на показатель ниже по форме)
    done: set[int] = set()

    def compute(result: FormRowResult, trail: tuple[str, ...]) -> None:
        row = result.row
        if row.id in done or row.kind != "indicator" or not row.formula:
            return
        if row.code in trail:
            raise FormulaError("формула ссылается сама на себя: " + " → ".join((*trail, row.code)))
        tokens = parse_formula(row.formula)
        for t in tokens:
            if t not in OPERATORS and t not in by_code:
                raise FormulaError(f"нет строки с кодом {t}")
            if t in by_code:
                compute(by_code[t], (*trail, row.code))
        sign = -1 if row.invert else 1
        step = PERCENT_STEP if row.value_format == "percent" else CENTS
        for part in ("fact", "plan"):
            values = getattr(result, part)
            for k in keys:
                value = sign * evaluate(tokens, lambda code: getattr(by_code[code], part)[k])
                values[k] = value.quantize(step, ROUND_HALF_UP)
            if row.id in cumulative:  # накопительно: начальное значение + месяцы до отчёта + месяцы отчёта
                start = f"{_cumulative_start(row, f):%Y-%m}"
                running = row.opening + before.get(row.id, ZERO)  # план копится от факта прошлых месяцев
                for k in month_keys:
                    if k < start:
                        values[k] = ZERO
                        continue
                    running += values[k]
                    values[k] = running
                values["total"] = values[month_keys[-1]] if month_keys else ZERO
        done.add(row.id)

    for result in results:
        try:
            compute(result, ())
        except FormulaError as exc:
            result.error = str(exc)
            done.add(result.row.id)
    _indicator_direction(results, by_code)
    return columns, results


def _indicator_direction(results: list[FormRowResult], by_code: dict[str, FormRowResult]) -> None:
    """Что лучше у показателя — рост или снижение (подсветка «к среднему», 27.6): как у первой строки формулы
    («3.1 − 2.0» — как у выручки, «2.1 / 1.0» — как у себестоимости); обратный знак меняет направление."""
    found: dict[int, int] = {}

    def direction(result: FormRowResult, trail: tuple[int, ...]) -> int:
        row = result.row
        if row.kind != "indicator":
            return result.better
        if row.id in found:
            return found[row.id]
        value = 1
        if row.id not in trail and row.formula:
            try:
                codes = [t for t in parse_formula(row.formula) if t not in OPERATORS]
            except FormulaError:
                codes = []
            first = by_code.get(codes[0]) if codes else None
            if first is not None:
                value = direction(first, (*trail, row.id)) or 1
        found[row.id] = -value if row.invert else value
        return found[row.id]

    for result in results:
        if result.row.kind == "indicator":
            result.better = direction(result, ())


def plan_filters(db: Session, f: ReportFilter, version_id: int | None = None) -> tuple[ReportFilter, ReportFilter]:
    """Фильтры плана: ОПиУ и ДДС берутся из своих утверждённых версий (как в план/факте) или из выбранной."""
    months = [c.key for c in reports.month_columns(f.date_from, f.date_to)[:-1]]
    result = []
    for kind in ("pl", "cf"):
        versions = (reports.version_plan_months(db, version_id, months) if version_id
                    else reports.actual_plan_versions(db, f.organization_id, months, kind))
        result.append(replace(f, with_drafts=False, plan_versions=tuple(sorted(versions.items()))))
    return result[0], result[1]


REVENUE_CODE = "1.0"  # «Выручка со скидками» в форме «Малины»


def revenue_row(results: list[FormRowResult]) -> FormRowResult | None:
    """Строка выручки для «костов»: код 1.0, иначе «Выручка со скидками», иначе первая «Выручка…»."""
    rows = [r for r in results if r.row.kind != "header"]
    for test in (lambda r: r.row.code == REVENUE_CODE,
                 lambda r: r.row.name.lower().startswith("выручка со скидками"),
                 lambda r: r.row.name.lower().startswith("выручка")):
        found = next((r for r in rows if test(r)), None)
        if found:
            return found
    return None

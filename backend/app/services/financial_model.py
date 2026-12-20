"""Сценарий над суммами управленческого отчёта. Никаких записей в журнал или бюджет.

Суммы меняются на прямых статьях до свёртки дерева: группа и подстатья не
складываются повторно. Все формулы исполняет management_report.build.
"""
import datetime as dt
import calendar
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Article, ReportFormRow
from app.services import management_report as management, reports
from app.core.money import round_money

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")


@dataclass(frozen=True)
class Adjustment:
    article_id: int
    percent: Decimal
    month: int | None = None


@dataclass(frozen=True)
class Override:
    row_id: int
    month: int
    amount: Decimal


def calculate(db: Session, source: reports.ReportFilter, year: int, method: str,
              adjustments: list[Adjustment], overrides: list[Override], cost_links: list[int] | None = None) -> dict:
    if (source.date_to - source.date_from).days > 366:
        raise ValueError("База модели — не более одного года")
    articles = {a.id: a for a in db.scalars(select(Article).where(Article.organization_id == source.organization_id))}
    form = {r.id: r for r in db.scalars(select(ReportFormRow).where(ReportFormRow.organization_id == source.organization_id))}
    children: dict[int, list[int]] = {}
    for a in articles.values():
        if a.parent_id is not None:
            children.setdefault(a.parent_id, []).append(a.id)
    cost_options = {r.article_id for r in form.values() if r.kind == "article" and r.value_format == "money" and r.article_id in articles
                    and articles[r.article_id].is_pl and management._sign(articles[r.article_id]) == -1}
    # Новые сценарии связывают фудкост автоматически. Явный [] сохраняет прежний независимый расчёт.
    selected_costs = ([r.article_id for r in form.values() if (r.code or "").rstrip(".") == "2.1"
                       and r.article_id in cost_options] if cost_links is None else list(cost_links))
    if len(set(selected_costs)) != len(selected_costs) or not set(selected_costs) <= cost_options:
        raise ValueError("Связать с выручкой можно только расходные статьи ОПиУ из формы этой организации, без повторов")
    descendants: dict[int, set[int]] = {}

    def branch(aid):
        if aid not in descendants:
            found, pending = set(), [aid]
            while pending:
                current = pending.pop()
                if current in found:
                    continue
                found.add(current)
                pending.extend(children.get(current, ()))
            descendants[aid] = found
        return descendants[aid]

    seen = set()
    for change in adjustments:
        if change.article_id not in articles:
            raise ValueError("Статья изменения не найдена в этой организации")
        key = change.article_id, change.month
        if key in seen:
            raise ValueError("Повторное изменение одной статьи за тот же период")
        seen.add(key)
    seen.clear()
    for change in overrides:
        row = form.get(change.row_id)
        if row is None or row.kind != "article" or row.article_id not in articles:
            raise ValueError("Строка для ручной суммы не найдена в форме организации")
        if children.get(row.article_id):
            raise ValueError("Ручную сумму можно задать только статье без подстатей")
        key = row.article_id, change.month
        if key in seen:
            raise ValueError("Повторная ручная сумма одной статьи за месяц")
        seen.add(key)

    source_columns = reports.month_columns(source.date_from, source.date_to)
    source_amounts = management._sums(db, source, source_columns)
    lines = source.lines(date_from=source.date_from, date_to=source.date_to, opening=False).subquery()
    observed = sorted(db.scalars(select(func.distinct(func.to_char(lines.c.op_date, "YYYY-MM")))))
    source_months = [c.key for c in source_columns if c.key != "total"]
    available = [k for k in source_months if k in observed]
    fallback = available[-1] if available else None
    # Это проекция факта, а не фильтр плановых операций. Префикс накопительных
    # показателей общий движок должен брать из доступного факта прошлых лет.
    target = replace(source, date_from=dt.date(year, 1, 1), date_to=dt.date(year, 12, 31), plan_versions=None)
    columns = reports.month_columns(target.date_from, target.date_to)
    month_keys = [c.key for c in columns if c.key != "total"]
    mapping, warnings = {}, []
    for key in month_keys:
        matching = next((k for k in reversed(available) if k[-2:] == key[-2:]), None)
        if method == "same_month":
            selected = matching or fallback
            mapping[key] = [selected] if selected else []
            if not matching and selected:
                warnings.append(f"{key}: нет факта одноимённого месяца; использован {selected}")
        else:
            # В среднее входят все месяцы выбранной базы, включая реальные нули.
            mapping[key] = source_months
    if not available:
        warnings.append("В выбранной базе нет операций. Выберите период с фактом; нули не являются подтверждённой базой.")
    if source.date_from.day != 1 or source.date_to.day != calendar.monthrange(source.date_to.year, source.date_to.month)[1]:
        warnings.append("База содержит неполные месяцы: при проекции они учитываются как месяцы без пересчёта на число дней.")

    baseline = ({}, {})
    for part, amounts in enumerate(source_amounts):
        for aid, values in amounts.items():
            projected = {}
            for key, months in mapping.items():
                projected[key] = round_money(sum((values.get(k, ZERO) for k in months), ZERO) / len(months)) if months else ZERO
            projected["total"] = sum(projected.values(), ZERO)
            baseline[part][aid] = projected

    _, base_rows = management.build(db, target, None, None, amounts_override=baseline)
    revenue = management.revenue_row(base_rows)
    linked_articles = set().union(*(branch(aid) for aid in selected_costs)) if selected_costs else set()
    linked_articles &= {aid for aid, a in articles.items() if a.is_pl and management._sign(a) == -1}
    if selected_costs:
        by_code = {r.row.code: r for r in base_rows if r.row.code}

        def revenue_dependencies(result, trail=()):
            if result is None:
                raise ValueError("В форме не найдена строка выручки для связи расходов")
            row = result.row
            if result.error or row.id in trail or row.value_format != "money" or row.cumulative:
                raise ValueError("Связь расходов требует корректной ненакопительной выручки в рублях")
            if row.kind == "article":
                return branch(row.article_id)
            found = set()
            for token in management.parse_formula(row.formula):
                if token not in management.OPERATORS:
                    found |= revenue_dependencies(by_code.get(token), (*trail, row.id))
            return found

        try:
            dependencies = revenue_dependencies(revenue)
            if dependencies & linked_articles:
                raise ValueError("Связь создаёт цикл: формула выручки зависит от выбранного расхода")
        except (ValueError, management.FormulaError) as exc:
            if cost_links is not None:
                raise ValueError(str(exc)) from exc
            warnings.append(f"Автоматическая связь фудкоста не включена: {exc}")
            selected_costs, linked_articles = [], set()

    def adjusted(aid, key, amount, factor=Decimal("1")):
        amount *= factor
        applicable = [c for c in adjustments if aid in branch(c.article_id) and (c.month is None or c.month == int(key[-2:]))]
        for change in sorted(applicable, key=lambda c: (c.month is not None, c.article_id)):
            amount *= 1 + change.percent / HUNDRED
        return round_money(amount)

    scenario = tuple({aid: dict(values) for aid, values in amounts.items()} for amounts in baseline)
    for amounts in scenario:
        for aid, values in amounts.items():
            for key in month_keys:
                # Изменения разных уровней последовательно применяются один раз
                # к прямой сумме статьи; месячная поправка идёт после годовых.
                values[key] = adjusted(aid, key, values[key])
    for change in overrides:
        row = form[change.row_id]
        article = articles[row.article_id]
        part = 0 if article.is_pl else 1
        values = scenario[part].setdefault(article.id, {c.key: ZERO for c in columns})
        sign = management._sign(article) * (-1 if row.invert else 1)
        values[f"{year}-{change.month:02d}"] = round_money(change.amount) * sign
    def totalize():
        for amounts in scenario:
            for values in amounts.values():
                values["total"] = sum((values.get(k, ZERO) for k in month_keys), ZERO)

    totalize()
    if selected_costs:
        # Выручка уже учитывает проценты, скидки и ручные месячные суммы.
        # Проверенная выше независимость формулы исключает циклический расчёт.
        interim = management.build(db, target, None, None, amounts_override=scenario)[1]
        scenario_revenue = next(r for r in interim if r.row.id == revenue.row.id)
        manual_cells = {(form[x.row_id].article_id, x.month) for x in overrides}
        for key in month_keys:
            before, after = revenue.fact[key], scenario_revenue.fact[key]
            if before <= ZERO or after < ZERO:
                warnings.append(f"{key}: связь расходов не рассчитана — нужна положительная базовая и неотрицательная сценарная выручка; суммы оставлены по заданным изменениям")
                continue
            factor = after / before
            for aid in linked_articles:
                if aid not in baseline[0] or (aid, int(key[-2:])) in manual_cells:
                    continue
                # Пересчитываем от исходной суммы: не накапливаем округление и не
                # применяем связь второй раз при выборе группы вместе с подстатью.
                scenario[0][aid][key] = adjusted(aid, key, baseline[0][aid][key], factor)
        totalize()

    _, scenario_rows = management.build(db, target, None, None, amounts_override=scenario)
    base_by_id = {r.row.id: r for r in base_rows}
    rows = []
    for result in scenario_rows:
        row = result.row
        base = base_by_id[row.id]
        rows.append(dict(key=f"row:{row.id}", id=row.id, code=row.code, title=row.name, kind=row.kind,
                         level=result.level, parent=result.parent, formula=row.formula, invert=row.invert,
                         value_format=row.value_format, cumulative=row.cumulative, error=result.error or base.error, better=result.better,
                         article_id=row.article_id, editable=row.kind == "article" and row.article_id in articles and not children.get(row.article_id),
                         cost_linkable=row.kind == "article" and row.article_id in cost_options,
                         values={k: {"base": base.fact[k], "scenario": result.fact[k], "dev": result.fact[k] - base.fact[k]} for k in month_keys + ["total"]}
                         if row.kind != "header" else {}))
    def share(amount, sales):
        return (amount / sales).quantize(Decimal("0.0001"), ROUND_HALF_UP) if sales > ZERO else None

    final_revenue = next((r for r in scenario_rows if revenue and r.row.id == revenue.row.id), None)
    summary = []
    for aid in selected_costs:
        base = next(r for r in base_rows if r.row.article_id == aid)
        result = next(r for r in scenario_rows if r.row.id == base.row.id)
        summary.append(dict(article_id=aid, title=f"{base.row.code or ''} {base.row.name}".strip(),
                            base_share=share(base.fact["total"], revenue.fact["total"]),
                            scenario_share=share(result.fact["total"], final_revenue.fact["total"])))
    return dict(columns=[c.__dict__ for c in columns], rows=rows, year=year, source_months=source_months,
                source_mapping=mapping, warnings=warnings, has_data=bool(available),
                cost_links=selected_costs, cost_summary=summary,
                revenue_title=f"{revenue.row.code or ''} {revenue.row.name}".strip() if revenue else "",
                source_title=f"{source.date_from:%d.%m.%Y} — {source.date_to:%d.%m.%Y}")

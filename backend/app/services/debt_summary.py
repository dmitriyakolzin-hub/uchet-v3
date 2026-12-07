"""Сводка кредитов и лизинга из Excel (docs/TZ.md, раздел 39, «Детали 31.1»).

Файл — расшифровка обязательств на дату: лист кредитов (банк / займодавец, № и дата договора, остаток, дата погашения,
проценты в месяц, погашение основного долга в месяц) и лист лизинга (лизингодатель, «№ … от …», сумма договора,
остаток, ежемесячный платёж, дата погашения). Колонки ищутся по заголовкам, вид листа — по заголовку
(«лизингодател…» — лизинг, иначе кредит).

Строка сводки = договор. Оплаты юрлица с контрагентом договора (с выбранной даты, черновики и проведённые)
относятся к договору: договор в проводке → номер договора в назначении платежа → дата договора в назначении →
единственный договор контрагента в сводке; остальное — «не распознано», назначается вручную.
График договора: факт (оплаты по сегодня) + прогноз до конца договора от остатка на дату сводки:
лизинг — платёж из сводки каждый месяц, в месяц окончания — всё, что осталось (выкуп);
кредит — погашение в месяц (из сводки или по факту), проценты от остатка, без погашения — весь долг в дату окончания.
"""

import datetime as dt
import io
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from statistics import median

import openpyxl
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import (AccountAnalytic, Article, Contract, Counterparty, CounterpartyAlias, Currency,
                        DebtSchedule, LegalEntity, Operation, Posting, User)
from app.services import bulk_edit, debt_calendar, debt_finder, debts
from app.services.debts import LineIn
from app.services.suppliers import _norm
from app.services.supplier_match import similarity

ZERO = Decimal("0")
CENT = Decimal("0.01")
MAX_HEADER_ROWS = 30
AUTO_SIMILARITY = 0.95
SUGGEST_SIMILARITY = 0.6
# латинские двойники кириллицы — номера договоров пишут то так, то так
LOOKALIKE = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")


class SummaryError(ValueError):
    pass


def _q(value: Decimal) -> Decimal:
    return value.quantize(CENT, ROUND_HALF_UP)


def _text(value) -> str:
    return re.sub(r"\s+", " ", str(value)).strip() if value is not None else ""


def _money(value) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float, Decimal)):
        return _q(Decimal(str(value)))
    text = re.sub(r"[\s ]", "", str(value)).replace(",", ".")
    try:
        return _q(Decimal(text))
    except InvalidOperation:
        return None


def _date(value) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return _find_date(_text(value))


def _find_date(text: str) -> dt.date | None:
    m = re.search(r"(\d{1,2})[.\s/](\d{1,2})[.\s/](\d{4}|\d{2})(?!\d)", text)
    if not m:
        return None
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if year < 100:
        year += 2000
    try:
        return dt.date(year, month, day)
    except ValueError:
        return None


def compact(text: str) -> str:
    """Номер для сравнения: заглавные, ё → Е, кириллические двойники → латиница, без пробелов и «№»."""
    return re.sub(r"[\s№]", "", text.upper().replace("Ё", "Е").translate(LOOKALIKE))


def split_number(text: str) -> tuple[str, dt.date | None]:
    """«№OKCD1L от 10.03.2026 (140 000 тыс.)» → («OKCD1L», 10.03.2026); «Договор займа №ЗВ-0000.0000012-09.06.2025г»
    → («ЗВ-0000.0000012», 09.06.2025); «N644500945401-23-2» → («644500945401-23-2», None)."""
    text = re.sub(r"\(.*?\)", " ", _text(text))
    when = None
    parts = re.split(r"\s+от\s+", text, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) == 2:
        text, when = parts[0], _find_date(parts[1])
    tail = re.search(r"[-\s](\d{2}\.\d{2}\.\d{4})\s*г?\.?$", text)
    if tail:
        when = when or _find_date(tail.group(1))
        text = text[:tail.start()]
    if "№" in text:
        text = text.split("№", 1)[1]
    text = re.sub(r"^\s*N(?=\s*\d)", "", text.strip())
    return text.strip(" .,")[:100], when


def tokens(number: str) -> set[str]:
    """Чем номер может встретиться в назначении платежа: целиком и части (≥ 4 знаков, с цифрой)."""
    found = {compact(number)}
    for part in re.split(r"[\s]+", number):
        part = compact(part)
        if len(part) >= 4 and re.search(r"\d", part):
            found.add(part)
    whole = compact(number)
    stripped = re.sub(r"^[A-ZА-Я]+-?", "", whole)  # «ЗB-0000.0000012» → «0000.0000012»
    if len(stripped) >= 4:
        found.add(stripped)
    return {t for t in found if t}


@dataclass
class SummaryRow:
    key: str
    kind: str  # loan / leasing
    sheet: str
    row: int
    party: str
    number: str
    contract_date: dt.date | None
    as_of: dt.date
    balance: Decimal
    end_date: dt.date | None
    payment: Decimal | None = None  # лизинг — платёж в месяц; кредит — погашение долга в месяц
    interest: Decimal | None = None  # кредит — проценты в месяц
    total: Decimal | None = None  # лизинг — сумма договора

    @property
    def party_key(self) -> str:
        return _norm(self.party) or self.party.lower()

    @property
    def title(self) -> str:
        what = "Лизинг" if self.kind == "leasing" else "Кредит"
        return f"{what} {self.party} № {self.number}"[:255]


# --- Разбор файла ---

LOAN_COLUMNS = {
    "party": (("наименование", "банк", "займодав", "кредитор"), ()),
    "number": (("№", "номер"), ("дата",)),
    "contract_date": (("дата",), ("погашен", "№")),
    "balance": (("остаток",), ()),
    "end_date": (("погашен",), ("основного", "процент")),
    "interest": (("процент",), ()),
    "payment": (("основного",), ()),
}
LEASING_COLUMNS = {
    "party": (("лизингодател", "наименование"), ()),
    "number": (("№", "номер"), ()),
    "total": (("сумма договора",), ()),
    "balance": (("остаток",), ()),
    "payment": (("платеж", "платёж"), ()),
    "end_date": (("дата погашен", "окончан"), ()),
}


def _columns(header: list[str], spec: dict) -> dict[str, int]:
    found: dict[str, int] = {}
    for name, (words, without) in spec.items():
        for col, title in enumerate(header):
            low = title.lower().replace("ё", "е")
            if col in found.values() or not any(w.replace("ё", "е") in low for w in words):
                continue
            if any(w in low for w in without):
                continue
            found[name] = col
            break
    return found


def parse(raw: bytes) -> tuple[list[SummaryRow], list[str]]:
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 — любой битый файл
        raise SummaryError("Не удалось прочитать файл — нужен Excel (.xlsx)") from None
    rows: list[SummaryRow] = []
    warnings: list[str] = []
    for ws in wb.worksheets:
        data = list(ws.iter_rows(values_only=True))
        as_of = None
        start, kind, cols = None, None, {}
        for index, row in enumerate(data[:MAX_HEADER_ROWS]):
            texts = [_text(c) for c in row]
            joined = " ".join(texts).lower()
            if as_of is None and "состоянию на" in joined:
                as_of = _find_date(joined.split("состоянию на", 1)[1])
            if "остаток" in joined and ("№" in joined or "номер" in joined):
                kind = "leasing" if "лизингодател" in joined else "loan"
                cols = _columns(texts, LEASING_COLUMNS if kind == "leasing" else LOAN_COLUMNS)
                start = index + 1
                break
        if start is None:
            continue
        missing = [n for n in ("party", "number", "balance") if n not in cols]
        if missing:
            warnings.append(f"Лист «{ws.title}»: не нашёл колонки {', '.join(missing)} — лист пропущен")
            continue
        if as_of is None:
            as_of = dt.date.today()
            warnings.append(f"Лист «{ws.title}»: нет «по состоянию на …» — остатки считаются на сегодня")
        for number, row in enumerate(data[start:], start=start + 1):
            cells = list(row) + [None] * 20
            party = _text(cells[cols["party"]])
            if not party or "итог" in party.lower():
                continue
            balance = _money(cells[cols["balance"]])
            if balance is None:
                warnings.append(f"Лист «{ws.title}», строка {number}: нет остатка — пропущена")
                continue
            num, when = split_number(_text(cells[cols["number"]]))
            if not num:
                warnings.append(f"Лист «{ws.title}», строка {number}: нет номера договора — пропущена")
                continue
            if "contract_date" in cols:
                when = _date(cells[cols["contract_date"]]) or when
            get = lambda name: cells[cols[name]] if name in cols else None  # noqa: E731
            rows.append(SummaryRow(
                key=f"{kind}:{len(rows) + 1}", kind=kind, sheet=ws.title, row=number, party=party, number=num,
                contract_date=when, as_of=as_of, balance=balance, end_date=_date(get("end_date")),
                payment=_money(get("payment")) or None, interest=_money(get("interest")) or None,
                total=_money(get("total"))))
    if not rows:
        raise SummaryError("Не нашёл ни одного договора: нужны заголовки «Наименование…», «№ договора», «Остаток…»")
    return rows, warnings


# --- Контрагенты ---


@dataclass
class PartyResult:
    key: str
    name: str
    counterparty_id: int | None
    counterparty_name: str | None
    auto: bool
    candidates: list[tuple[int, str, float]]


def resolve_parties(db: Session, org: int, rows: list[SummaryRow], chosen: dict[str, int | None]) -> dict[str, PartyResult]:
    cps = list(db.scalars(select(Counterparty).where(Counterparty.organization_id == org,
                                                     Counterparty.is_active.is_(True))))
    by_id = {c.id: c for c in cps}
    by_norm: dict[str, list[Counterparty]] = defaultdict(list)
    for c in cps:
        for n in {_norm(c.name), _norm(c.full_name)} - {""}:
            by_norm[n].append(c)
    for a in db.scalars(select(CounterpartyAlias).where(CounterpartyAlias.organization_id == org)):
        if a.norm not in by_norm and a.counterparty_id in by_id:
            by_norm[a.norm].append(by_id[a.counterparty_id])
    result: dict[str, PartyResult] = {}
    for r in rows:
        if r.party_key in result:
            continue
        scored = sorted(((c, similarity(r.party, c.name)) for c in cps), key=lambda x: (-x[1], x[0].name))
        candidates = [(c.id, c.name, round(s, 2)) for c, s in scored if s >= SUGGEST_SIMILARITY][:5]
        cp, auto = None, False
        if r.party_key in chosen:
            cp = by_id.get(chosen[r.party_key]) if chosen[r.party_key] else None
        else:
            exact = {c.id: c for c in by_norm.get(r.party_key, [])}
            if len(exact) == 1:
                cp, auto = next(iter(exact.values())), True
            elif candidates and candidates[0][2] >= AUTO_SIMILARITY and (
                    len(candidates) == 1 or candidates[1][2] < AUTO_SIMILARITY):
                cp, auto = by_id[candidates[0][0]], True
        result[r.party_key] = PartyResult(r.party_key, r.party, cp.id if cp else None, cp.name if cp else None,
                                          auto, candidates)
    return result


# --- Оплаты ---


@dataclass
class Payment:
    posting_id: int
    operation_id: int
    op_number: int
    op_date: dt.date
    status: str
    amount: Decimal
    what: str  # draw / principal / interest
    description: str
    counterparty_id: int
    contract_id: int | None
    row_key: str | None = None
    reason: str = ""


def _contains(text: str, token: str) -> bool:
    """Номер в назначении: длинный — где угодно (не внутри числа), короткий число — только после «№» / «договор…»."""
    if len(token) >= 5 or not token.isdigit():
        squeezed = compact(text)
        return re.search(rf"(?<![0-9]){re.escape(token)}(?![0-9])", squeezed) is not None
    spaced = text.upper().replace("Ё", "Е").translate(LOOKALIKE)
    return re.search(rf"(?:№|N|NO\.?|ДОГ\S*)\s*(?:ЛИЗИНГА|АРЕНДЫ|ЗАЙМА|ЛИЗ\.?)?\s*(?:№|N)?\s*0*{token}(?![0-9])",
                     spaced) is not None


def _row_tokens(rows: list[SummaryRow]) -> dict[str, set[str]]:
    """Части номера, общие для нескольких договоров контрагента (общий префикс), не различают договоры — убираются."""
    own = {r.key: tokens(r.number) for r in rows}
    counts = Counter(t for ts in own.values() for t in ts)
    return {k: {t for t in ts if counts[t] == 1} for k, ts in own.items()}


def _contract_ids(db: Session, org: int, entity: int, rows: list[SummaryRow],
                  parties: dict[str, PartyResult]) -> dict[str, int]:
    """Строка сводки → уже заведённый договор (тот же контрагент и юрлицо, номер совпадает)."""
    found: dict[str, int] = {}
    for r in rows:
        cp = parties[r.party_key].counterparty_id
        if cp is None:
            continue
        want = compact(r.number)
        for c in db.scalars(select(Contract).where(Contract.organization_id == org, Contract.counterparty_id == cp,
                                                   Contract.legal_entity_id == entity)):
            if compact(split_number(c.number)[0] or c.number) == want or compact(c.number) == want:
                found[r.key] = c.id
                break
    return found


def payments(db: Session, org: int, entity: int, date_from: dt.date, rows: list[SummaryRow],
             parties: dict[str, PartyResult], contracts: dict[str, int],
             assignments: dict[int, str]) -> list[Payment]:
    codes = debt_finder._codes(db)
    interest_accounts = debt_finder._interest_account(db)
    articles = {a.id: a for a in db.scalars(select(Article).where(Article.organization_id == org))}
    by_cp: dict[int, list[SummaryRow]] = defaultdict(list)
    for r in rows:
        cp = parties[r.party_key].counterparty_id
        if cp is not None:
            by_cp[cp].append(r)
    if not by_cp:
        return []
    row_by_contract = {cid: key for key, cid in contracts.items()}
    rows_by_key = {r.key: r for r in rows}
    tokens_by_cp = {cp: _row_tokens(rs) for cp, rs in by_cp.items()}
    found = db.execute(
        select(Posting, Operation)
        .join(Operation, Operation.id == Posting.operation_id)
        .where(Operation.organization_id == org, Operation.legal_entity_id == entity,
               Operation.status.in_(("draft", "posted")), Operation.budget_version_id.is_(None),
               Operation.is_opening.is_(False), Operation.op_date >= date_from,
               or_(Posting.dt_counterparty_id.in_(by_cp), Posting.ct_counterparty_id.in_(by_cp)))
        .order_by(Operation.op_date, Operation.number, Posting.line_no)
    ).all()
    result: list[Payment] = []
    for p, op in found:
        dt_code, ct_code = codes.get(p.debit_account_id, ""), codes.get(p.credit_account_id, "")
        inflow = debt_finder._under(dt_code, debt_finder.MONEY_ROOTS)
        outflow = debt_finder._under(ct_code, debt_finder.MONEY_ROOTS)
        if inflow == outflow:
            continue
        cp = p.ct_counterparty_id if inflow else p.dt_counterparty_id
        contract = p.ct_contract_id if inflow else p.dt_contract_id
        if cp not in by_cp:
            continue
        other = ct_code if inflow else dt_code
        other_id = p.credit_account_id if inflow else p.debit_account_id
        article = articles.get((p.dt_cash_flow_article_id if inflow else p.ct_cash_flow_article_id) or 0)
        is_interest = (article is not None and debt_finder._has(article.name, debt_finder.INTEREST_WORDS)) or \
            other_id in interest_accounts
        kinds = {r.kind for r in by_cp[cp]}
        if "loan" in kinds and debt_finder._under(other, debt_finder.LOAN_ROOTS):
            what = "draw" if inflow else ("interest" if is_interest else "principal")
        elif "loan" in kinds and outflow and is_interest:
            what = "interest"
        elif "leasing" in kinds and outflow:
            what = "principal"
        else:
            continue
        pay = Payment(p.id, op.id, op.number, op.op_date, op.status, p.amount_rub or ZERO, what,
                      op.description or "", cp, contract)
        # кому относится
        candidates = by_cp[cp]
        if p.id in assignments:
            key = assignments[p.id]
            if key and key in rows_by_key and rows_by_key[key] in candidates:
                pay.row_key, pay.reason = key, "назначено вручную"
            else:
                pay.reason = "исключено вручную"
        elif contract is not None and contract in row_by_contract:
            pay.row_key, pay.reason = row_by_contract[contract], "договор в операции"
        else:
            hits = [r for r in candidates if any(_contains(pay.description, t) for t in tokens_by_cp[cp][r.key])]
            if len(hits) == 1:
                pay.row_key, pay.reason = hits[0].key, "номер договора в назначении"
            elif len(hits) > 1:
                pay.reason = "в назначении несколько договоров"
            else:
                dated = [r for r in candidates if r.contract_date and (
                    f"{r.contract_date:%d.%m.%Y}" in pay.description or f"{r.contract_date:%d.%m.%y}" in pay.description)]
                if len(dated) == 1:
                    pay.row_key, pay.reason = dated[0].key, "дата договора в назначении"
                elif len(candidates) == 1:
                    pay.row_key, pay.reason = candidates[0].key, "единственный договор контрагента"
                else:
                    pay.reason = "номер договора не найден"
        result.append(pay)
    return result


# --- График ---


def _add_months(day: dt.date, months: int, pay_day: int) -> dt.date:
    return debt_finder._add_months(day, months, pay_day)


@dataclass
class Plan:
    facts: list[LineIn]
    forecast: list[LineIn]
    fact_by_month: dict[str, Decimal]
    paid: Decimal
    remaining: Decimal  # остаток после факта (на сегодня)
    regular: Decimal | None  # платёж / погашение в месяц в прогнозе
    fact_regular: Decimal | None  # обычный платёж по факту
    rate_source: str = ""
    warnings: list[str] = field(default_factory=list)


def _month(day: dt.date) -> tuple[int, int]:
    return day.year, day.month


def build(r: SummaryRow, pays: list[Payment], today: dt.date) -> Plan:
    by_date: dict[dt.date, LineIn] = {}
    by_month: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for p in pays:
        if p.op_date > today:
            continue
        line = by_date.setdefault(p.op_date, LineIn(pay_date=p.op_date))
        setattr(line, p.what, getattr(line, p.what) + p.amount)
        by_month[f"{p.op_date:%Y-%m}"] += p.amount if p.what != "draw" else -p.amount
    facts = [by_date[d] for d in sorted(by_date)]
    warnings: list[str] = []
    paid = sum((f.principal for f in facts), ZERO)
    after = sum((f.principal - f.draw for f in facts if f.pay_date >= r.as_of), ZERO)
    remaining = r.balance - after
    if remaining < 0:
        warnings.append(f"оплачено после {r.as_of:%d.%m.%Y} больше остатка по сводке на {_q(-remaining)}")
        remaining = ZERO
    # обычный платёж по факту — медиана трёх последних месяцев с погашением
    monthly: dict[tuple[int, int], Decimal] = defaultdict(lambda: ZERO)
    for f in facts:
        if f.principal:
            monthly[_month(f.pay_date)] += f.principal
    recent = [v for _, v in sorted(monthly.items())][-3:]
    fact_regular = _q(Decimal(median(recent))) if recent else None
    days = [f.pay_date.day for f in facts if f.principal or f.interest][-6:]
    pay_day = min(Counter(days).most_common(1)[0][0], 28) if days else (
        min(r.contract_date.day, 28) if r.contract_date else 15)
    first = dt.date(today.year, today.month, 1)
    if any(_month(f.pay_date) == _month(today) and (f.principal or f.interest) for f in facts):
        first = _add_months(first, 1, 1)
    if r.as_of > first:
        first = dt.date(r.as_of.year, r.as_of.month, 1)
    start = _add_months(first, 0, pay_day)
    if start <= today:  # число платежа в этом месяце прошло — прогноз со следующего
        start = _add_months(first, 1, pay_day)
    end = r.end_date
    forecast: list[LineIn] = []
    regular = None
    rate_source = ""
    if remaining <= 0:
        return Plan(facts, [], dict(by_month), paid, ZERO, None, fact_regular, "", warnings)
    if end is not None and _month(end) < _month(start):
        warnings.append(f"срок договора ({end:%d.%m.%Y}) прошёл, а долг {_q(remaining)} остался — поставлен "
                        f"одной суммой на {start:%d.%m.%Y}")
        forecast.append(LineIn(pay_date=start, principal=_q(remaining)))
        return Plan(facts, forecast, dict(by_month), paid, remaining, None, fact_regular, "", warnings)
    if r.kind == "leasing":
        regular = r.payment or fact_regular
        if regular is None:
            warnings.append("нет платежа ни в сводке, ни в оплатах — остаток поставлен на дату окончания")
        if r.payment and fact_regular and abs(fact_regular - r.payment) > max(r.payment * Decimal("0.01"), Decimal("1")):
            warnings.append(f"платёж по сводке {r.payment}, по оплатам {fact_regular}")
        left = remaining
        when = start
        while left > 0:
            last = end is not None and _month(when) >= _month(end)
            amount = left if (last or regular is None) else min(regular, left)
            if regular is None and end is not None and not last:
                when = _add_months(when, 1, pay_day)
                continue
            forecast.append(LineIn(pay_date=when, principal=_q(amount)))
            left -= amount
            when = _add_months(when, 1, pay_day)
            if end is None and len(forecast) > 120:
                break
        if end is not None and r.payment and len(forecast) >= 2 and forecast[-1].principal > r.payment * Decimal("1.5"):
            warnings.append(f"в месяц окончания остаётся {forecast[-1].principal} — больше обычного платежа (выкуп?)")
        return Plan(facts, forecast, dict(by_month), paid, remaining, regular, fact_regular, "", warnings)
    # кредит
    regular = r.payment or (fact_regular if len(recent) >= 2 else None)
    if r.payment and fact_regular and abs(fact_regular - r.payment) > max(r.payment * Decimal("0.01"), Decimal("1")):
        warnings.append(f"погашение по сводке {r.payment}, по оплатам {fact_regular}")
    interest_months: dict[tuple[int, int], Decimal] = defaultdict(lambda: ZERO)
    for f in facts:
        if f.interest:
            interest_months[_month(f.pay_date)] += f.interest
    rate = ZERO
    if interest_months and r.balance > 0:
        last = [v for _, v in sorted(interest_months.items())][-3:]
        rate = Decimal(median(last)) / r.balance
        rate_source = "проценты — как в оплатах, от остатка долга"
    elif r.interest and r.balance > 0:
        rate = r.interest / r.balance
        rate_source = "проценты — по сводке, от остатка долга"
    else:
        rate_source = "процентов нет ни в оплатах, ни в сводке"
    if end is None and regular is None:
        warnings.append("нет ни даты погашения, ни ежемесячного погашения — прогноз только процентов на 12 месяцев")
    left = remaining
    when = _add_months(first, 0, pay_day)
    count = 0
    while left > 0 and count < 120:
        count += 1
        last = end is not None and _month(when) >= _month(end)
        principal = left if last else (min(regular, left) if regular else ZERO)
        forecast.append(LineIn(pay_date=when, principal=_q(principal), interest=_q(left * rate)))
        left -= principal
        when = _add_months(when, 1, pay_day)
        if end is None and regular is None and count >= 12:
            break
    return Plan(facts, forecast, dict(by_month), paid, remaining, regular, fact_regular, rate_source, warnings)


# --- Запись ---


@dataclass
class ApplyResult:
    counterparties: int = 0
    contracts: int = 0
    created: int = 0
    updated: int = 0
    stamped: int = 0
    errors: list[str] = field(default_factory=list)


def _has_contract_analytic(db: Session, account_id: int | None, cache: dict[int, bool]) -> bool:
    if account_id is None:
        return False
    if account_id not in cache:
        cache[account_id] = db.scalar(select(AccountAnalytic.id).where(
            AccountAnalytic.account_id == account_id, AccountAnalytic.kind == "contract").limit(1)) is not None
    return cache[account_id]


def apply(db: Session, user: User, org: int, entity: int, date_from: dt.date, rows: list[SummaryRow],
          chosen: dict[str, int | None], assignments: dict[int, str], selected: set[str], stamp: bool,
          today: dt.date) -> ApplyResult:
    result = ApplyResult()
    le = db.get(LegalEntity, entity)
    if le is None or le.organization_id != org:
        raise SummaryError("Юрлицо не найдено в организации")
    rub = db.scalar(select(Currency.id).where(Currency.code == "RUB"))
    rows = [r for r in rows if r.key in selected]
    parties = resolve_parties(db, org, rows, chosen)
    # контрагенты: не выбран — заводится
    for party in parties.values():
        if party.counterparty_id is None:
            cp = Counterparty(organization_id=org, name=party.name[:255], kind="person")  # без ИНН — допишут
            db.add(cp)
            db.flush()
            party.counterparty_id, party.counterparty_name = cp.id, cp.name
            result.counterparties += 1
    contracts = _contract_ids(db, org, entity, rows, parties)
    for r in rows:
        if r.key in contracts:
            continue
        c = Contract(organization_id=org, counterparty_id=parties[r.party_key].counterparty_id, legal_entity_id=entity,
                     currency_id=rub, kind="leasing" if r.kind == "leasing" else "other", number=r.number,
                     contract_date=r.contract_date,
                     name="Договор лизинга" if r.kind == "leasing" else "Кредитный договор / договор займа")
        db.add(c)
        db.flush()
        contracts[r.key] = c.id
        result.contracts += 1
    pays = payments(db, org, entity, date_from, rows, parties, contracts, assignments)
    by_row: dict[str, list[Payment]] = defaultdict(list)
    for p in pays:
        if p.row_key:
            by_row[p.row_key].append(p)
    existing = list(db.scalars(select(DebtSchedule).where(DebtSchedule.organization_id == org)))
    for r in rows:
        plan_ = build(r, by_row[r.key], today)
        s = next((x for x in existing if x.contract_id == contracts[r.key]), None)
        note = f"Из сводки на {r.as_of:%d.%m.%Y}: остаток {r.balance}" + (
            f", до {r.end_date:%d.%m.%Y}" if r.end_date else "")
        if s is None:
            group = debt_finder.Group(r.kind, entity, parties[r.party_key].counterparty_id, contracts[r.key])
            article_ids = {p.posting_id: p for p in by_row[r.key]}
            for posting in db.scalars(select(Posting).where(Posting.id.in_(article_ids))):
                p = article_ids[posting.id]
                art = posting.dt_cash_flow_article_id if p.what == "draw" else posting.ct_cash_flow_article_id
                if art:
                    group.articles[p.what][art] += 1
            s = DebtSchedule(organization_id=org, kind=r.kind, name=r.title, legal_entity_id=entity,
                             counterparty_id=group.counterparty_id, contract_id=group.contract_id,
                             vat_rate=Decimal("20") if r.kind == "leasing" else None, note=note, is_active=True,
                             **debt_finder.guess_articles(db, group))
            debts.validate(db, s)
            db.add(s)
            db.flush()
            result.created += 1
        else:
            s.note = note[:1000]
            result.updated += 1
        debts.set_lines(db, s, plan_.facts + plan_.forecast)
        debts.refresh(db, s, user)
        debt_calendar.refresh(db, s)  # срок платежей календаря — по новому графику («Детали 33.2»)
    if stamp:
        cache: dict[int, bool] = {}
        by_op: dict[int, set[str]] = defaultdict(set)
        for p in pays:
            if p.row_key:
                by_op[p.operation_id].add(p.row_key)
        for op_id, keys in by_op.items():
            op = db.get(Operation, op_id)
            if len(keys) != 1:
                result.errors.append(f"Операция № {op.number}: оплата по нескольким договорам — договор не проставлен")
                continue
            if any(p.dt_contract_id or p.ct_contract_id for p in op.postings):
                continue
            if not any(_has_contract_analytic(db, p.debit_account_id, cache) or
                       _has_contract_analytic(db, p.credit_account_id, cache) for p in op.postings):
                continue
            cid = contracts[next(iter(keys))]
            done = bulk_edit.run(db, user, org, [op], [bulk_edit.Change(field="contract", new=cid)], can_post=True,
                                 can_change_draft=lambda _: None, branch_check=lambda _: None, dry_run=False)[0]
            if done.ok and done.changed:
                result.stamped += 1
            elif not done.ok:
                result.errors.append(f"Операция № {op.number}: {done.error}")
    db.flush()
    return result

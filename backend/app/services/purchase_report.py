"""«Закупки → Товары» (docs/TZ.md, раздел 37, «Детали 29.2»): количество, сумма и цены товаров по строкам приходных
накладных — за период и по месяцам, с группировкой по товару, поставщику или складу.

Средняя цена = сумма ÷ количество по строкам с суммой (строки с нулевой суммой идут только в количество).
"""

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Counterparty, Nomenclature, PurchaseReceipt, PurchaseReceiptLine, Unit, Warehouse

ZERO = Decimal("0")
GROUPS = ("item", "supplier", "warehouse")


@dataclass
class Filter:
    organization_id: int
    date_from: dt.date
    date_to: dt.date
    legal_entity_id: int | None = None
    counterparty_id: int | None = None
    warehouse_id: int | None = None
    nomenclature_id: int | None = None
    q: str = ""


@dataclass
class Line:
    receipt_id: int
    number: str
    doc_date: dt.date
    counterparty_id: int
    nomenclature_id: int
    warehouse_id: int
    quantity: Decimal
    amount: Decimal
    price: Decimal | None


def lines(db: Session, f: Filter, start: dt.date | None = None) -> list[Line]:
    query = (select(PurchaseReceiptLine.receipt_id, PurchaseReceipt.number, PurchaseReceipt.doc_date,
                    PurchaseReceipt.counterparty_id, PurchaseReceiptLine.nomenclature_id,
                    PurchaseReceiptLine.warehouse_id, PurchaseReceiptLine.quantity, PurchaseReceiptLine.amount,
                    PurchaseReceiptLine.price)
             .join(PurchaseReceipt, PurchaseReceipt.id == PurchaseReceiptLine.receipt_id)
             .where(PurchaseReceipt.organization_id == f.organization_id,
                    PurchaseReceipt.doc_date >= (start or f.date_from), PurchaseReceipt.doc_date <= f.date_to))
    if f.legal_entity_id:
        query = query.where(PurchaseReceipt.legal_entity_id == f.legal_entity_id)
    if f.counterparty_id:
        query = query.where(PurchaseReceipt.counterparty_id == f.counterparty_id)
    if f.warehouse_id:
        query = query.where(PurchaseReceiptLine.warehouse_id == f.warehouse_id)
    if f.nomenclature_id:
        query = query.where(PurchaseReceiptLine.nomenclature_id == f.nomenclature_id)
    if f.q.strip():
        like = f"%{f.q.strip()}%"
        query = query.where(PurchaseReceiptLine.nomenclature_id.in_(select(Nomenclature.id).where(
            Nomenclature.organization_id == f.organization_id,
            Nomenclature.name.ilike(like) | Nomenclature.article.ilike(like))))
    query = query.order_by(PurchaseReceipt.doc_date, PurchaseReceipt.id, PurchaseReceiptLine.line_no)
    return [Line(*row) for row in db.execute(query)]


def months_of(date_from: dt.date, date_to: dt.date) -> list[str]:
    result, y, m = [], date_from.year, date_from.month
    while (y, m) <= (date_to.year, date_to.month):
        result.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return result


def _price(amount: Decimal, quantity: Decimal) -> Decimal | None:
    return (amount / quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if quantity > 0 else None


@dataclass
class Stat:
    """Итоги набора строк: количество — все строки, цена — только строки с суммой."""

    quantity: Decimal = ZERO
    amount: Decimal = ZERO
    priced_quantity: Decimal = ZERO
    priced_amount: Decimal = ZERO
    min_price: Decimal | None = None
    max_price: Decimal | None = None
    last_price: Decimal | None = None
    last_date: dt.date | None = None
    receipts: set = field(default_factory=set)

    def add(self, line: Line) -> None:
        self.quantity += line.quantity
        self.amount += line.amount
        self.receipts.add(line.receipt_id)
        if line.price is not None:
            self.priced_quantity += line.quantity
            self.priced_amount += line.amount
            self.min_price = line.price if self.min_price is None else min(self.min_price, line.price)
            self.max_price = line.price if self.max_price is None else max(self.max_price, line.price)
            if self.last_date is None or line.doc_date >= self.last_date:
                self.last_price, self.last_date = line.price, line.doc_date

    @property
    def avg_price(self) -> Decimal | None:
        return _price(self.priced_amount, self.priced_quantity)


@dataclass
class MonthCell:
    quantity: Decimal
    amount: Decimal
    price: Decimal | None
    base: Decimal | None = None  # средняя цена трёх предыдущих месяцев (шаг 29.3)
    dev: Decimal | None = None  # отклонение цены месяца от base, %
    anomaly: bool = False  # |dev| ≥ порога


BASE_MONTHS = 3
DEFAULT_THRESHOLD = Decimal("15")


def history_start(date_from: dt.date) -> dt.date:
    """Первое число месяца за BASE_MONTHS месяцев до начала периода — база для первого месяца."""
    y, m = date_from.year, date_from.month - BASE_MONTHS
    while m < 1:
        y, m = y - 1, m + 12
    return dt.date(y, m, 1)


def _shift(month: str, back: int) -> str:
    y, m = int(month[:4]), int(month[5:7]) - back
    while m < 1:
        y, m = y - 1, m + 12
    return f"{y:04d}-{m:02d}"


def _deviation(price: Decimal | None, base: Decimal | None) -> Decimal | None:
    if price is None or base is None or base <= 0:
        return None
    return ((price - base) / base * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


class _Priced:
    """Суммы и количество строк с ценой по месяцам — для средней цены нескольких месяцев."""

    def __init__(self, data: list[Line]):
        self.by_month: dict[str, list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
        for x in data:
            if x.price is not None:
                acc = self.by_month[f"{x.doc_date:%Y-%m}"]
                acc[0] += x.amount
                acc[1] += x.quantity

    def base(self, month: str) -> Decimal | None:
        amount = quantity = ZERO
        for back in range(1, BASE_MONTHS + 1):
            a, q = self.by_month.get(_shift(month, back), (ZERO, ZERO))
            amount, quantity = amount + a, quantity + q
        return _price(amount, quantity)


@dataclass
class Row:
    key: str
    parent: str | None
    kind: str  # group — поставщик или склад (разные товары: количество не складывается); item — товар
    name: str
    article: str
    unit: str
    nomenclature_id: int | None
    counterparty_id: int | None
    quantity: Decimal | None
    amount: Decimal
    avg_price: Decimal | None
    min_price: Decimal | None
    max_price: Decimal | None
    last_price: Decimal | None
    last_date: dt.date | None
    receipts: int
    suppliers: int
    supplier: str  # единственный поставщик строки (иначе пусто)
    months: dict[str, MonthCell]


@dataclass
class ItemsResult:
    months: list[str]
    rows: list[Row]
    amount: Decimal
    lines: int


class _Names:
    def __init__(self, db: Session, organization_id: int, data: list[Line]):
        self.items = {n.id: n for n in db.scalars(select(Nomenclature).where(
            Nomenclature.id.in_({x.nomenclature_id for x in data})))}
        self.units = dict(db.execute(select(Unit.id, Unit.short_name)).all())
        self.cps = dict(db.execute(select(Counterparty.id, Counterparty.name).where(
            Counterparty.id.in_({x.counterparty_id for x in data}))).all())
        self.warehouses = dict(db.execute(select(Warehouse.id, Warehouse.name).where(
            Warehouse.organization_id == organization_id)).all())

    def unit(self, nomenclature_id: int) -> str:
        return self.units.get(self.items[nomenclature_id].unit_id, "")


def _row(key: str, parent: str | None, kind: str, name: str, history: list[Line], months: list[str], names: _Names,
         nomenclature_id: int | None = None, counterparty_id: int | None = None,
         threshold: Decimal = DEFAULT_THRESHOLD) -> Row:
    """history — строки с тремя месяцами до периода: они нужны только для базы цены первых месяцев."""
    first = months[0]
    data = [x for x in history if f"{x.doc_date:%Y-%m}" >= first]
    total = Stat()
    by_month: dict[str, Stat] = defaultdict(Stat)
    for x in data:
        total.add(x)
        by_month[f"{x.doc_date:%Y-%m}"].add(x)
    is_item = nomenclature_id is not None
    priced = _Priced(history) if is_item else None

    def cell(m: str, st: Stat) -> MonthCell:
        if not is_item:
            return MonthCell(ZERO, st.amount, None)
        price, base = st.avg_price, priced.base(m)
        dev = _deviation(price, base)
        return MonthCell(st.quantity, st.amount, price, base, dev, dev is not None and abs(dev) >= threshold)
    item = names.items.get(nomenclature_id) if is_item else None
    return Row(
        key=key, parent=parent, kind=kind, name=name, article=item.article if item else "",
        unit=names.unit(nomenclature_id) if is_item else "", nomenclature_id=nomenclature_id,
        counterparty_id=counterparty_id, quantity=total.quantity if is_item else None, amount=total.amount,
        avg_price=total.avg_price if is_item else None, min_price=total.min_price if is_item else None,
        max_price=total.max_price if is_item else None, last_price=total.last_price if is_item else None,
        last_date=total.last_date if is_item else None, receipts=len(total.receipts),
        suppliers=len(cps := {x.counterparty_id for x in data}),
        supplier=names.cps.get(next(iter(cps)), "") if len(cps) == 1 else "",
        months={m: cell(m, st) for m, st in by_month.items() if m in months})


def items(db: Session, f: Filter, group: str = "item", threshold: Decimal = DEFAULT_THRESHOLD) -> ItemsResult:
    """Строки отчёта деревом: товар → поставщики; поставщик → товары; склад → товары. Строки показываются, если
    в периоде есть закупки; строки до периода — только база цены первых месяцев (шаг 29.3)."""
    if group not in GROUPS:
        raise ValueError(group)
    history = lines(db, f, history_start(f.date_from))
    period = [x for x in history if x.doc_date >= f.date_from]
    months = months_of(f.date_from, f.date_to)
    names = _Names(db, f.organization_id, history)
    rows: list[Row] = []

    def item_name(nid: int) -> str:
        return names.items[nid].name

    def split(data: list[Line], attr: str) -> dict[int, list[Line]]:
        """Группы строк, у которых есть строки в периоде."""
        out: dict[int, list[Line]] = defaultdict(list)
        for x in data:
            out[getattr(x, attr)].append(x)
        return {k: v for k, v in out.items() if any(x.doc_date >= f.date_from for x in v)}

    def period_amount(data: list[Line]) -> Decimal:
        return sum((x.amount for x in data if x.doc_date >= f.date_from), ZERO)

    if group == "item":
        by_item = split(history, "nomenclature_id")
        for nid in sorted(by_item, key=lambda i: item_name(i).lower()):
            key = f"n:{nid}"
            rows.append(_row(key, None, "item", item_name(nid), by_item[nid], months, names, nid, threshold=threshold))
            by_cp = split(by_item[nid], "counterparty_id")
            if len(by_cp) > 1:
                for cp in sorted(by_cp, key=lambda c: -period_amount(by_cp[c])):
                    rows.append(_row(f"{key}:c:{cp}", key, "item", names.cps.get(cp, ""), by_cp[cp], months, names,
                                     nid, cp, threshold))
    else:
        attr, title = ("counterparty_id", names.cps) if group == "supplier" else ("warehouse_id", names.warehouses)
        by_group = split(history, attr)
        for gid in sorted(by_group, key=lambda g: -period_amount(by_group[g])):
            key = f"{group[0]}:{gid}"
            rows.append(_row(key, None, "group", title.get(gid, ""), by_group[gid], months, names,
                             counterparty_id=gid if group == "supplier" else None))
            by_item = split(by_group[gid], "nomenclature_id")
            for nid in sorted(by_item, key=lambda i: item_name(i).lower()):
                rows.append(_row(f"{key}:n:{nid}", key, "item", item_name(nid), by_item[nid], months, names, nid,
                                 gid if group == "supplier" else None, threshold))
    return ItemsResult(months=months, rows=rows, amount=sum((x.amount for x in period), ZERO), lines=len(period))


@dataclass
class ItemDetail:
    nomenclature_id: int
    name: str
    article: str
    unit: str
    months: list[str]
    total: Row
    suppliers: list[Row]  # по поставщикам: цены по месяцам
    lines: list[dict]


def _line_dict(x: Line, names: _Names, base: Decimal | None, threshold: Decimal) -> dict:
    dev = _deviation(x.price, base)
    return {"receipt_id": x.receipt_id, "number": x.number, "doc_date": x.doc_date,
            "counterparty_name": names.cps.get(x.counterparty_id, ""),
            "warehouse_name": names.warehouses.get(x.warehouse_id, ""), "quantity": x.quantity,
            "price": x.price, "amount": x.amount, "base": base, "dev": dev,
            "anomaly": dev is not None and abs(dev) >= threshold}


def item_detail(db: Session, f: Filter, nomenclature_id: int, threshold: Decimal = DEFAULT_THRESHOLD) -> ItemDetail:
    f = Filter(**{**f.__dict__, "nomenclature_id": nomenclature_id})
    history = lines(db, f, history_start(f.date_from))
    data = [x for x in history if x.doc_date >= f.date_from]
    months = months_of(f.date_from, f.date_to)
    names = _Names(db, f.organization_id, history)
    item = names.items.get(nomenclature_id) or db.get(Nomenclature, nomenclature_id)
    names.items[nomenclature_id] = item
    by_cp: dict[int, list[Line]] = defaultdict(list)
    for x in history:
        by_cp[x.counterparty_id].append(x)
    by_cp = {k: v for k, v in by_cp.items() if any(x.doc_date >= f.date_from for x in v)}
    priced = _Priced(history)
    return ItemDetail(
        nomenclature_id=nomenclature_id, name=item.name, article=item.article, unit=names.unit(nomenclature_id),
        months=months, total=_row(f"n:{nomenclature_id}", None, "item", item.name, history, months, names,
                                  nomenclature_id, threshold=threshold),
        suppliers=[_row(f"c:{cp}", None, "item", names.cps.get(cp, ""), by_cp[cp], months, names, nomenclature_id, cp,
                        threshold)
                   for cp in sorted(by_cp, key=lambda c: -sum(x.amount for x in by_cp[c] if x.doc_date >= f.date_from))],
        lines=[_line_dict(x, names, priced.base(f"{x.doc_date:%Y-%m}"), threshold) for x in reversed(data)])


@dataclass
class Anomaly:
    receipt_id: int
    number: str
    doc_date: dt.date
    counterparty_id: int
    counterparty_name: str
    nomenclature_id: int
    name: str
    article: str
    unit: str
    quantity: Decimal
    price: Decimal
    base: Decimal
    dev: Decimal
    overpay: Decimal  # (цена − база) × количество: плюс — переплата, минус — экономия


def anomalies(db: Session, f: Filter, threshold: Decimal = DEFAULT_THRESHOLD) -> list[Anomaly]:
    """Строки накладных периода, цена которых отличается от средней цены товара за три предыдущих месяца (все
    поставщики) не меньше чем на порог. Новые сверху."""
    history = lines(db, f, history_start(f.date_from))
    names = _Names(db, f.organization_id, history)
    by_item: dict[int, list[Line]] = defaultdict(list)
    for x in history:
        by_item[x.nomenclature_id].append(x)
    result = []
    for nid, data in by_item.items():
        priced = _Priced(data)
        item = names.items[nid]
        for x in data:
            if x.doc_date < f.date_from or x.price is None:
                continue
            base = priced.base(f"{x.doc_date:%Y-%m}")
            dev = _deviation(x.price, base)
            if dev is None or abs(dev) < threshold:
                continue
            result.append(Anomaly(
                receipt_id=x.receipt_id, number=x.number, doc_date=x.doc_date, counterparty_id=x.counterparty_id,
                counterparty_name=names.cps.get(x.counterparty_id, ""), nomenclature_id=nid, name=item.name,
                article=item.article, unit=names.unit(nid), quantity=x.quantity, price=x.price, base=base, dev=dev,
                overpay=((x.price - base) * x.quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)))
    result.sort(key=lambda a: (a.doc_date, a.receipt_id), reverse=True)
    return result

"""Загрузка общего списка имущества (docs/TZ.md, раздел 38, «Детали 30.2»).

Файл владельца — листы «ЛИЗИНГ» (лизинговое и купленное имущество: номера, место, лизингодатель, договоры, акт,
стоимость, МОЛ и залог в одной колонке, отметки проверки) и «ОС» (форма ОС-6: свои основные средства). Сначала
`preview` — разбор и списки для сопоставления (места → ЦФО/склад, лизингодатели, поставщики, МОЛ, залоги, строки
с количеством), затем `apply` с выбранными соответствиями. Карточка помнит строку файла (`import_key`): повторная
загрузка не задваивает, а по желанию обновляет уже загруженные.
"""

import datetime as dt
import hashlib
import io
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.money import round_money
from app.models import (
    AssetCategory,
    AssetItem,
    AssetPledge,
    Cfo,
    Contract,
    Counterparty,
    Currency,
    Employee,
    LegalEntity,
    User,
    Warehouse,
)
from app.services import assets
from app.services.excel_import import ExcelError
from app.services.suppliers import _norm

SHEETS = {"leasing": "ЛИЗИНГ", "os": "ОС"}
JUNK = re.compile(r"^[\s?\-–—/бн.]*$", re.IGNORECASE)  # «б/н», «-», «????»
ACCOUNTING_NUMBER = re.compile(r"^[A-ZА-ЯЁ]{1,4}-?\d", re.IGNORECASE)  # «БП-001412»
EXCEL_EPOCH = dt.date(1899, 12, 30)
SPLIT_PRICE = Decimal("40000")  # строка с количеством дороже за штуку — по карточке на штуку
SPLIT_MAX_QUANTITY = 10  # от 10 штук разбивать по умолчанию, только если цена сходится с общей стоимостью (30.3)
WHOLE_RATIO = Decimal("1.5")  # «стоимость» × количество больше общей стоимости в 1,5 раза — это стоимость строки
CONTRACT_SUM_MIN = Decimal("500000")
SUM_TOLERANCE = Decimal("10")  # «сумма договора» у разных строк: 4 280 713,80 и 4 280 716,80 — одна
MAX_ROWS = 20000


class ListImportError(ValueError):
    pass


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, (dt.datetime, dt.date)):
        return f"{value:%d.%m.%Y}"
    return re.sub(r"\s+", " ", str(value)).strip()


def _key(text: str) -> str:
    return _text(text).lower().replace("ё", "е")


def _date(value) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, (int, float)) and 20000 < value < 80000:  # дата Excel числом
        return EXCEL_EPOCH + dt.timedelta(days=int(value))
    text = _text(value)
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _money(value) -> Decimal | None:
    if value is None or isinstance(value, bool) or isinstance(value, (dt.date, dt.datetime)):
        return None
    try:
        number = Decimal(str(value).replace(" ", "").replace("\xa0", "").replace(",", "."))
    except InvalidOperation:
        return None
    if not number.is_finite() or number <= 0:
        return None
    return round_money(number)


def contract_number(text: str) -> str:
    """«Договор аренды с правом выкупа №190», «№ 190», «190» → «190»; «442-л» → «442-Л»."""
    text = _text(text)
    match = re.search(r"№\s*([0-9A-Za-zА-Яа-яЁё][\w\-/]*)", text)
    number = match.group(1) if match else text
    return number.strip(" .").upper()[:100]


def party_key(text: str) -> str:
    """Лизингодатель или поставщик: «ООО "ПЕРСПЕКТИВА"» и «ООО «Перспектива»» — одно."""
    return _norm(text) or _key(text)


def is_pledge(text: str) -> bool:
    low = text.lower()
    return "залог" in low or low.startswith("пк") or "предложени" in low


@dataclass
class Row:
    sheet: str
    row: int
    name: str
    quantity: int = 1
    serial: str = ""
    accounting_number: str = ""
    onec_number: str = ""
    lessor_number: str = ""
    year: int | None = None
    place: str = ""
    lessor: str = ""
    supplier: str = ""
    contract_text: str = ""
    contract_number: str = ""
    contract_date: dt.date | None = None
    price: Decimal | None = None
    acquired_on: dt.date | None = None
    accounted_on: dt.date | None = None
    mol: str = ""
    pledge: str = ""
    checked: str = ""
    notes: list[str] = field(default_factory=list)
    key: str = ""
    # цена, как её читала загрузка 30.2: входит в ключ строки, чтобы повторная загрузка узнавала карточки (30.3)
    sig_price: Decimal | None = None
    whole: Decimal | None = None  # «стоимость приобретения» или «общая стоимость» строки
    split_ok: bool = True  # цене штуки можно верить — дорогую строку по умолчанию разбивать на штуки

    def signature(self) -> str:
        price = self.sig_price if self.sig_price is not None else self.price
        parts = (self.sheet, _norm(self.name), self.serial, self.accounting_number, self.onec_number,
                 self.lessor_number, self.contract_number, str(price or ""))
        return hashlib.sha1("|".join(parts).encode()).hexdigest()[:20]


# --- разбор листов ---


def _header(ws, test) -> tuple[int, list[str]] | None:
    for r, values in enumerate(ws.iter_rows(min_row=1, max_row=30, values_only=True), start=1):
        texts = [_key(v) for v in values]
        if test(texts):
            return r, texts
    return None


def _find(texts: list[str], *starts: str) -> int | None:
    for start in starts:
        for i, t in enumerate(texts):
            if t.startswith(start):
                return i
    return None


def _cell(values, index):
    return values[index] if index is not None and index < len(values) else None


def _parse_leasing(ws) -> list[Row]:
    found = _header(ws, lambda t: "наименование" in t and any(x.startswith("лизингодатель") for x in t))
    if not found:
        return []
    head, texts = found
    col = {
        "number": _find(texts, "№"), "name": _find(texts, "наименование"), "qty": _find(texts, "кол-во", "количество"),
        "serial": _find(texts, "идентификационный", "серийный", "заводской"), "inv": _find(texts, "инвентарный"),
        "year": _find(texts, "год выпуска"), "place": _find(texts, "место нахождения", "место"),
        "lessor": _find(texts, "лизингодатель"), "supplier": _find(texts, "поставщик"),
        "sale": _find(texts, "договор к-продажи", "договор купли"), "lease": _find(texts, "договор лизинга"),
        "act": _find(texts, "акт"), "price": texts.index("стоимость") if "стоимость" in texts else None,
        "net": _find(texts, "стоимость приобретения"), "total": _find(texts, "общая стоимость"),
        "os6": _find(texts, "ос-6"), "life": _find(texts, "срок п"), "onec": _find(texts, "инв.№ 1с", "инв. № 1с"),
        "ld": _find(texts, "инв.№ лд", "инв. № лд"), "mol": _find(texts, "ответственный"),
        "from": _find(texts, "адрес перемещения"), "bank": _find(texts, "проверка для"),
    }
    check_from = col["from"] + 1 if col["from"] is not None else None
    check_to = col["bank"] if col["bank"] is not None else None
    rows = []
    for r, values in enumerate(ws.iter_rows(min_row=head + 2, values_only=True), start=head + 2):
        name = _text(_cell(values, col["name"]))
        if not name:
            continue
        row = Row("leasing", r, name[:255])
        qty = _cell(values, col["qty"])
        if isinstance(qty, (int, float)) and qty >= 1 and float(qty).is_integer():
            row.quantity = int(qty)
        elif _text(qty):
            row.notes.append(f"Количество в файле: {_text(qty)}")
        serial = _text(_cell(values, col["serial"]))
        row.serial = "" if JUNK.match(serial) else serial[:100]
        inv = _text(_cell(values, col["inv"]))
        if inv and ACCOUNTING_NUMBER.match(inv):
            row.accounting_number = inv[:50]
        elif inv:
            row.notes.append(f"Инв. № в файле: {inv}")
        onec = _text(_cell(values, col["onec"]))
        row.onec_number = "" if JUNK.match(onec) else onec[:50]
        ld = _text(_cell(values, col["ld"]))
        row.lessor_number = "" if JUNK.match(ld) else ld[:50]
        year = _cell(values, col["year"])
        if isinstance(year, (int, float)) and 1900 <= year <= 2100:
            row.year = int(year)
        row.place = _text(_cell(values, col["place"]))
        lessor = _text(_cell(values, col["lessor"]))
        row.lessor = "" if JUNK.match(lessor) else lessor
        supplier = _text(_cell(values, col["supplier"]))
        row.supplier = "" if JUNK.match(supplier) else supplier
        lease = _text(_cell(values, col["lease"]))
        if lease:
            row.contract_text = lease
            row.contract_number = contract_number(lease)
            row.contract_date = _date(_cell(values, col["lease"] + 1))
        sale = _text(_cell(values, col["sale"]))
        if sale:
            sale_date = _date(_cell(values, col["sale"] + 1))
            row.notes.append(f"Договор купли-продажи № {sale}" + (f" от {sale_date:%d.%m.%Y}" if sale_date else ""))
        act = _text(_cell(values, col["act"]))
        act_date = _date(_cell(values, col["act"] + 1)) if col["act"] is not None else None
        if act or act_date:
            row.notes.append("Акт" + (f" № {act}" if act else "") + (f" от {act_date:%d.%m.%Y}" if act_date else ""))
        os6 = _date(_cell(values, col["os6"]))
        row.acquired_on = act_date or os6
        row.price = _money(_cell(values, col["price"]))
        net, total = _money(_cell(values, col["net"])), _money(_cell(values, col["total"]))
        row.whole = net if net is not None else total
        if row.price is None:
            if total is not None:
                row.price = round_money(total / row.quantity)
            else:
                row.price = net
        elif row.quantity > 1 and row.whole is not None and row.price * row.quantity > row.whole * WHOLE_RATIO:
            # «Стоимость» — за всю строку, а не за штуку (30.3)
            row.sig_price = row.price
            row.notes.append(f"Стоимость в файле {row.price} — за всю строку")
            row.price = round_money(row.price / row.quantity)
        life = _text(_cell(values, col["life"]))
        if life:
            row.notes.append(f"Срок полезного использования: {life}")
        responsible = _text(_cell(values, col["mol"]))
        if responsible:
            if is_pledge(responsible):
                row.pledge = responsible
            else:
                row.mol = responsible.rstrip(",")
        moved = _text(_cell(values, col["from"]))
        if moved:
            row.notes.append(f"Откуда: {moved}")
        if check_from is not None:
            end = check_to if check_to is not None else len(values)
            parts = [_text(v) for v in values[check_from:end] if _text(v)]
            if parts:
                row.checked = ", ".join(parts)
        if check_to is not None:
            parts = [_text(v) for v in values[check_to:] if _text(v)]
            if parts:
                row.notes.append(f"Проверка для банка: {', '.join(parts)}")
        rows.append(row)
    return rows


def _parse_os(ws) -> list[Row]:
    found = _header(ws, lambda t: any(x.startswith("наименование объектов основных средств") for x in t))
    if not found:
        return []
    head, _ = found
    rows = []
    for r, values in enumerate(ws.iter_rows(min_row=head + 1, values_only=True), start=head + 1):
        name = _text(_cell(values, 1))
        if not name or name.isdigit() or name.lower().startswith("документ"):
            continue  # подзаголовок и строка с номерами колонок
        if _key(_cell(values, 3)).startswith("документ"):
            continue
        row = Row("os", r, name[:255])
        inv = _text(_cell(values, 2))
        if inv and ACCOUNTING_NUMBER.match(inv):
            row.accounting_number = inv[:50]
        elif inv:
            row.serial = "" if JUNK.match(inv) else inv[:100]
        doc = _text(_cell(values, 3))
        if doc:
            row.notes.append(f"Поступление: {doc}")
        row.accounted_on = _date(_cell(values, 4))
        row.acquired_on = row.accounted_on
        row.place = _text(_cell(values, 5))
        row.mol = _text(_cell(values, 6))
        row.price = _money(_cell(values, 7))
        life = _text(_cell(values, 8))
        if life:
            row.notes.append(f"Срок полезного использования, мес.: {life}")
        residual = _money(_cell(values, 10))
        if residual is not None and residual != row.price:
            row.notes.append(f"Остаточная стоимость: {residual}")
        reason = _text(_cell(values, 17))
        if reason:
            row.notes.append(f"Выбытие (в файле): {reason}")
        rows.append(row)
    return rows


def letters(name: str) -> str:
    """Наименование без цифр и знаков: «Шкаф Polair CM114-G/3» и «… CM114-G/4» — одно наименование."""
    return re.sub(r"[^a-zа-я]", "", name.lower().replace("ё", "е"))


def _contract_sums(rows: list[Row]) -> None:
    """«Стоимость» — сумма договора, а не цена штуки (30.3): одна и та же сумма (с точностью до 10 ₽) от 500 000 ₽
    у трёх и больше разных наименований. Такая цена не ставится в карточку, а пишется в примечание."""
    priced = sorted((r for r in rows if r.sheet == "leasing" and r.price is not None and r.price >= CONTRACT_SUM_MIN),
                    key=lambda r: r.price)
    clusters: list[list[Row]] = []
    for r in priced:
        if clusters and r.price - clusters[-1][-1].price <= SUM_TOLERANCE:
            clusters[-1].append(r)
        else:
            clusters.append([r])
    for cluster in clusters:
        if len({letters(r.name) for r in cluster}) >= 3:
            for r in cluster:
                if r.sig_price is None:
                    r.sig_price = r.price
                r.notes.append(f"Стоимость в файле {r.price} — похоже, сумма договора")
                r.price = None
    for r in rows:
        trusted = r.price is not None and r.whole is not None and abs(r.price * r.quantity - r.whole) <= r.whole / 100
        r.split_ok = r.price is not None and (trusted or r.quantity < SPLIT_MAX_QUANTITY)


def parse(raw: bytes) -> list[Row]:
    try:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 — не Excel
        raise ExcelError("Не удалось прочитать файл — нужен Excel (.xlsx)") from None
    rows: list[Row] = []
    for ws in wb.worksheets:
        title = ws.title.strip().lower()
        if title == "лизинг":
            rows += _parse_leasing(ws)
        elif title == "ос":
            rows += _parse_os(ws)
    wb.close()
    if not rows:
        raise ExcelError("В файле нет листов «ЛИЗИНГ» или «ОС» с заголовками общего списка")
    if len(rows) > MAX_ROWS:
        raise ExcelError(f"Слишком много строк: {len(rows)} (не больше {MAX_ROWS})")
    # лизингодатель по номеру договора, если в строке он не указан
    by_contract: dict[str, Counter] = defaultdict(Counter)
    for row in rows:
        if row.lessor and row.contract_number:
            by_contract[row.contract_number][row.lessor] += 1
    for row in rows:
        if not row.lessor and row.contract_number in by_contract:
            row.lessor = by_contract[row.contract_number].most_common(1)[0][0]
    _contract_sums(rows)
    seen: Counter = Counter()
    for row in rows:
        sig = row.signature()
        seen[sig] += 1
        row.key = f"list:{sig}#{seen[sig]}"
    return rows


# --- подсказки сопоставления ---


def lessor_kind(text: str) -> str:
    low = text.lower()
    if "лизинг" in low or "перспектив" in low:
        return "leasing"
    return "own"


def looks_like_company(text: str) -> bool:
    return bool(re.search(r"\b(ооо|ао|пао|зао|ип|оао)\b|[«\"]", text.lower()))


def _match_counterparty(cps: list[Counterparty], text: str) -> int | None:
    norm = _norm(text)
    if not norm:
        return None
    exact = [c.id for c in cps if _norm(c.name) == norm]
    if len(exact) == 1:
        return exact[0]
    return None


def person_key(text: str) -> str:
    """МОЛ: «Кузнецов В.С.», «Кузнецов В. С.» и «Кузнецов В.С» — одно."""
    return re.sub(r"[\s.,]+", "", _key(text))


def _surname(text: str) -> str:
    return re.split(r"[\s.,]+", _key(text))[0] if text else ""


def _match_employee(employees: list[Employee], text: str) -> int | None:
    low = _key(text)
    exact = [e.id for e in employees if _key(e.full_name) == low]
    if len(exact) == 1:
        return exact[0]
    surname = _surname(text)
    found = [e.id for e in employees if surname and _surname(e.full_name) == surname]
    return found[0] if len(found) == 1 else None


def pledge_guess(text: str) -> dict:
    low = text.lower()
    action = "skip" if low.startswith("пк") or "предложени" in low or "?" in text else "create"
    amount = None
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*млн", low)
    if match:
        amount = round_money(Decimal(match.group(1).replace(",", ".")) * 1_000_000)
    date_match = re.search(r"\d{2}\.\d{2}\.\d{4}", text)
    pledge_date = _date(date_match.group(0)) if date_match else None
    bank = re.search(r"залог\s+([A-Za-zА-Яа-яЁё]+)", text, re.IGNORECASE)
    return {"action": action, "amount": amount, "pledge_date": pledge_date, "bank": bank.group(1) if bank else ""}


def _cfo_labels(db: Session, organization_id: int) -> dict[int, str]:
    return assets.cfo_labels(db, organization_id)


PLACE_STOP = {"г", "гор", "ул", "улица", "д", "дом", "пл", "площадь", "пр", "пр-т", "просп", "проспект", "пер",
              "переулок", "магазин", "маг", "тц", "трц", "тк", "мкр"}


def _place_tokens(text: str) -> tuple[list[str], set[str]]:
    """Слова (без «г.», «ул.», «д.», «магазин» и т. п.) и номера места: «г. Саратов, ул. Энтузиастов, д.31» →
    [саратов, энтузиастов], {31}."""
    words, numbers = [], set()
    for token in re.findall(r"[a-zа-я0-9]+", _key(text)):
        if token.isdigit():
            numbers.add(token)
        elif token not in PLACE_STOP:
            words.append(token)
    return words, numbers


def _word_match(a: str, b: str) -> bool:
    """«Пугачев» и «Пугачеве», «Энтузиастов» и «Энтузиастов» — да; короткие («ФК», «ЦПС») — только совпадение."""
    if a == b:
        return True
    common = 0
    for x, y in zip(a, b):
        if x != y:
            break
        common += 1
    return common >= 4 and common >= min(len(a), len(b)) - 2


def _best(text: str, named: list[tuple[int, str]], drop: set[str] = frozenset()) -> int | None:
    """Подсказка по похожему названию: все слова места есть в названии или все слова названия есть в месте
    («г. Саратов, ул. Энтузиастов, д.31» → «Энтузиастов»); номера дома, если они есть у обоих, совпадают.
    Несколько подходящих — берётся тот, где совпало больше номеров и слов, иначе подсказки нет."""
    words, numbers = _place_tokens(text)
    words = [w for w in words if w not in drop]
    if not words:
        return None
    found: list[tuple[tuple[int, int], int]] = []
    for item_id, name in named:
        name_words, name_numbers = _place_tokens(name)
        name_words = [w for w in name_words if w not in drop]
        if not name_words:
            continue
        inside = all(any(_word_match(w, n) for n in name_words) for w in words)
        covers = all(any(_word_match(n, w) for w in words) for n in name_words)
        if not (inside or covers):
            continue
        if numbers and name_numbers and not numbers & name_numbers:
            continue
        common = sum(1 for w in words if any(_word_match(w, n) for n in name_words))
        found.append(((len(numbers & name_numbers), common), item_id))
    if not found:
        return None
    top = max(score for score, _ in found)
    best = [item_id for score, item_id in found if score == top]
    return best[0] if len(best) == 1 else None


def suggest_place(text: str, cfos: list[Cfo], labels: dict[int, str],
                  warehouses: list[Warehouse]) -> tuple[int | None, int | None, bool]:
    """ЦФО и склад для места из файла (30.3): точное название ЦФО, кода или конца пути; иначе похожее название.
    Третье значение — подсказка точная."""
    low = _key(text)
    cfo = [c.id for c in cfos if _key(c.name) == low or (c.code and _key(c.code) == low)]
    if len(cfo) != 1:
        cfo = [cid for cid, label in labels.items() if _key(label).endswith(" / " + low)]
    wh = [w.id for w in warehouses if _key(w.name) == low]
    cfo_id = cfo[0] if len(cfo) == 1 else None
    wh_id = wh[0] if len(wh) == 1 else None
    exact = cfo_id is not None or wh_id is not None
    if not exact:
        words, _ = _place_tokens(text)
        if any(w.startswith("склад") for w in words):
            wh_id = _best(text, [(w.id, w.name) for w in warehouses], {"склад"})
        else:
            cfo_id = _best(text, [(c.id, c.name) for c in cfos])
            if cfo_id is None:
                wh_id = _best(text, [(w.id, w.name) for w in warehouses])
    return cfo_id, wh_id, exact


def _existing(db: Session, organization_id: int) -> tuple[dict, dict, dict]:
    by_key, by_acc, by_serial = {}, defaultdict(list), defaultdict(list)
    for item in db.scalars(select(AssetItem).where(AssetItem.organization_id == organization_id)):
        if item.import_key:
            by_key[item.import_key] = item
        if item.accounting_number:
            by_acc[item.accounting_number.lower()].append(item)
        if item.serial_number:
            by_serial[item.serial_number.lower()].append(item)
    return by_key, by_acc, by_serial


def _find_existing(row: Row, key: str, by_key, by_acc, by_serial) -> AssetItem | None:
    if key in by_key:
        return by_key[key]
    for index, value in ((by_acc, row.accounting_number), (by_serial, row.serial)):
        found = [i for i in index.get(value.lower(), []) if not i.import_key] if value else []
        if len(found) == 1:
            return found[0]
    return None


def preview(db: Session, organization_id: int, raw: bytes) -> dict:
    rows = parse(raw)
    org = organization_id
    cps = list(db.scalars(select(Counterparty).where(Counterparty.organization_id == org)))
    employees = list(db.scalars(select(Employee).where(Employee.organization_id == org)))
    cfos = list(db.scalars(select(Cfo).where(Cfo.organization_id == org, Cfo.is_active)))
    warehouses = list(db.scalars(select(Warehouse).where(Warehouse.organization_id == org, Warehouse.is_active)))
    labels = _cfo_labels(db, org)

    def counted(values, key=_key) -> list[tuple[str, str, int]]:
        texts: dict[str, str] = {}
        counter: Counter = Counter()
        for value in values:
            if value:
                k = key(value)
                texts.setdefault(k, value)
                counter[k] += 1
        return sorted(((k, texts[k], n) for k, n in counter.items()), key=lambda x: (-x[2], x[1].lower()))

    sheets = []
    for sheet, title in SHEETS.items():
        part = [r for r in rows if r.sheet == sheet]
        if part:
            sheets.append({"key": sheet, "title": title, "rows": len(part), "pieces": sum(r.quantity for r in part)})
    places = []
    for k, text, n in counted(r.place for r in rows):
        cfo_id, wh_id, exact = suggest_place(text, cfos, labels, warehouses)
        places.append({"key": k, "text": text, "count": n, "cfo_id": cfo_id, "warehouse_id": wh_id, "exact": exact})
    lessors = []
    for k, text, n in counted((r.lessor for r in rows), party_key):
        kind = lessor_kind(text)
        lessors.append({"key": k, "text": text, "count": n, "kind": kind,
                        "counterparty_id": _match_counterparty(cps, text), "create_name": text[:255]})
    suppliers = []
    for k, text, n in counted((r.supplier for r in rows), party_key):
        cp = _match_counterparty(cps, text)
        action = "use" if cp else "create" if looks_like_company(text) else "note"
        suppliers.append({"key": k, "text": text, "count": n, "action": action, "counterparty_id": cp,
                          "create_name": text[:255]})
    employees_out = [{"key": k, "text": text, "count": n, "employee_id": _match_employee(employees, text)}
                     for k, text, n in counted((r.mol for r in rows), person_key)]
    pledges = []
    for k, text, n in counted(r.pledge for r in rows):
        guess = pledge_guess(text)
        bank = _key(guess.pop("bank"))
        bank_ids = [c.id for c in cps if bank and bank in _key(c.name)]
        pledges.append({"key": k, "text": text, "count": n, **guess,
                        "counterparty_id": bank_ids[0] if len(bank_ids) == 1 else None, "number": ""})
    contracts: dict[tuple, dict] = {}
    for r in rows:
        if r.contract_number and lessor_kind(r.lessor) == "leasing":
            c = contracts.setdefault((_norm(r.lessor), r.contract_number), {
                "lessor": r.lessor, "number": r.contract_number, "count": 0, "dates": Counter()})
            c["count"] += 1
            if r.contract_date:
                c["dates"][r.contract_date] += 1
    contracts_out = [{"lessor": c["lessor"], "number": c["number"], "count": c["count"],
                      "date": c["dates"].most_common(1)[0][0] if c["dates"] else None,
                      "dates": len(c["dates"])} for c in contracts.values()]
    contracts_out.sort(key=lambda c: (c["lessor"].lower(), c["number"]))
    multi = [{"key": r.key, "sheet": r.sheet, "row": r.row, "name": r.name, "quantity": r.quantity, "price": r.price,
              "split": r.split_ok and r.price >= SPLIT_PRICE} for r in rows if r.quantity > 1]
    by_key, by_acc, by_serial = _existing(db, org)
    existing = sum(1 for r in rows if _find_existing(r, r.key, by_key, by_acc, by_serial) is not None)
    warnings = []
    for attr, title in (("accounting_number", "инв. № бухгалтерии"), ("serial", "заводской №")):
        counter = Counter(getattr(r, attr).lower() for r in rows if getattr(r, attr))
        for value, n in counter.items():
            if n > 1:
                where = [f"{SHEETS[r.sheet]} стр. {r.row}" for r in rows if getattr(r, attr).lower() == value]
                warnings.append(f"Один {title} «{value.upper() if attr == 'accounting_number' else value}» "
                                f"в {n} строках: {', '.join(where[:6])}")
    names_os = {(_norm(r.name), r.price) for r in rows if r.sheet == "os"}
    for r in rows:
        if r.sheet == "leasing" and (_norm(r.name), r.price) in names_os:
            warnings.append(f"Возможно, одно и то же на двух листах: «{r.name}» ({r.price} ₽), ЛИЗИНГ стр. {r.row}")
    return {"sheets": sheets, "places": places, "lessors": lessors, "suppliers": suppliers,
            "employees": employees_out, "pledges": pledges, "contracts": contracts_out, "multi": multi,
            "existing": existing, "warnings": warnings[:200], "split_price": SPLIT_PRICE}


# --- загрузка ---


@dataclass
class ApplyResult:
    cards: int = 0
    pieces: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    counterparties: int = 0
    contracts: int = 0
    pledges: int = 0
    errors: list[str] = field(default_factory=list)


def _org_ref(db: Session, model, ref_id: int | None, organization_id: int, title: str):
    if ref_id is None:
        return None
    record = db.get(model, ref_id)
    if record is None or record.organization_id != organization_id:
        raise ListImportError(f"{title}: не найдено в организации")
    return record.id


def apply(db: Session, organization_id: int, user: User, raw: bytes, mapping: dict) -> ApplyResult:
    """mapping: sheets {leasing|os: {load, legal_entity_id, category_id}}, places {key: {cfo_id, warehouse_id}},
    lessors {key: {kind, counterparty_id, create_name}}, suppliers {key: {action, counterparty_id, create_name}},
    employees {key: employee_id}, pledges {key: {action, counterparty_id, number, pledge_date, amount}},
    split [ключи строк], update_existing."""
    org = organization_id
    rows = parse(raw)
    result = ApplyResult()
    sheets = mapping.get("sheets", {})
    for sheet, conf in sheets.items():
        if sheet not in SHEETS:
            raise ListImportError(f"Неизвестный лист: {sheet}")
        if conf.get("load"):
            if conf.get("legal_entity_id") is None:
                raise ListImportError(f"Лист «{SHEETS[sheet]}»: выберите юрлицо")
            _org_ref(db, LegalEntity, conf["legal_entity_id"], org, "Юрлицо")
            _org_ref(db, AssetCategory, conf.get("category_id"), org, "Категория")
    rows = [r for r in rows if sheets.get(r.sheet, {}).get("load")]
    places = {k: (_org_ref(db, Cfo, v.get("cfo_id"), org, "ЦФО"), _org_ref(db, Warehouse, v.get("warehouse_id"), org, "Склад"))
              for k, v in mapping.get("places", {}).items()}
    employees = {k: _org_ref(db, Employee, v, org, "Сотрудник") for k, v in mapping.get("employees", {}).items()}

    created_cps: dict[str, int] = {}

    def counterparty(conf: dict) -> int | None:
        if conf.get("counterparty_id") is not None:
            return _org_ref(db, Counterparty, conf["counterparty_id"], org, "Контрагент")
        name = _text(conf.get("create_name"))[:255]
        if not name:
            return None
        norm = _norm(name) or name.lower()
        if norm not in created_cps:
            same = [c.id for c in db.scalars(select(Counterparty).where(Counterparty.organization_id == org))
                    if (_norm(c.name) or c.name.lower()) == norm]
            if same:
                created_cps[norm] = same[0]
            else:
                cp = Counterparty(organization_id=org, name=name, kind="person", is_supplier=True)
                db.add(cp)
                db.flush()
                created_cps[norm] = cp.id
                result.counterparties += 1
        return created_cps[norm]

    lessors: dict[str, tuple[str, int | None]] = {}
    for k, conf in mapping.get("lessors", {}).items():
        kind = conf.get("kind", "own")
        lessors[k] = (kind, counterparty(conf) if kind == "leasing" else None)
        if kind == "leasing" and lessors[k][1] is None:
            raise ListImportError(f"Лизингодатель «{k}»: выберите или создайте контрагента")
    suppliers: dict[str, int | None] = {}
    for k, conf in mapping.get("suppliers", {}).items():
        action = conf.get("action", "note")
        suppliers[k] = counterparty(conf) if action in ("use", "create") else None

    # договоры лизинга: лизингодатель + номер; дата — самая частая
    rub = db.scalar(select(Currency.id).where(Currency.code == "RUB"))
    groups: dict[tuple, dict] = {}
    for r in rows:
        kind, cp_id = lessors.get(party_key(r.lessor), ("own", None))
        if kind == "leasing" and cp_id and r.contract_number:
            le = sheets[r.sheet]["legal_entity_id"]
            g = groups.setdefault((cp_id, le, r.contract_number), {"dates": Counter(), "rent": False})
            if r.contract_date:
                g["dates"][r.contract_date] += 1
            g["rent"] |= "аренд" in r.contract_text.lower()
    contracts: dict[tuple, int] = {}
    for (cp_id, le, number), g in groups.items():
        found = db.scalar(select(Contract).where(Contract.organization_id == org, Contract.counterparty_id == cp_id,
                                                 Contract.legal_entity_id == le, Contract.kind == "leasing",
                                                 Contract.number.ilike(number)).limit(1))
        if found is None:
            found = Contract(organization_id=org, counterparty_id=cp_id, legal_entity_id=le, currency_id=rub,
                             kind="leasing", number=number,
                             contract_date=g["dates"].most_common(1)[0][0] if g["dates"] else None,
                             name="Аренда с правом выкупа" if g["rent"] else "")
            db.add(found)
            db.flush()
            result.contracts += 1
        contracts[(cp_id, le, number)] = found.id

    # залоги
    pledges: dict[str, int | None] = {}
    for k, conf in mapping.get("pledges", {}).items():
        if conf.get("action") != "create":
            pledges[k] = None
            continue
        cp_id = _org_ref(db, Counterparty, conf.get("counterparty_id"), org, "Залогодержатель")
        if cp_id is None:
            raise ListImportError(f"Залог «{k}»: выберите банк-залогодержатель")
        le = next((sheets[r.sheet]["legal_entity_id"] for r in rows if _key(r.pledge) == k), None)
        pledge_date = dt.date.fromisoformat(conf["pledge_date"]) if conf.get("pledge_date") else None
        number = _text(conf.get("number"))[:100]
        found = db.scalar(select(AssetPledge).where(AssetPledge.organization_id == org,
                                                    AssetPledge.counterparty_id == cp_id, AssetPledge.number == number,
                                                    AssetPledge.pledge_date.is_(pledge_date) if pledge_date is None
                                                    else AssetPledge.pledge_date == pledge_date).limit(1))
        if found is None:
            amount = _money(conf.get("amount"))
            found = AssetPledge(organization_id=org, counterparty_id=cp_id, legal_entity_id=le, number=number,
                                pledge_date=pledge_date, amount=amount, status="active", note=k[:2000],
                                created_by=user.id)
            db.add(found)
            db.flush()
            result.pledges += 1
        pledges[k] = found.id

    split = set(mapping.get("split", []))
    update = bool(mapping.get("update_existing"))
    by_key, by_acc, by_serial = _existing(db, org)
    plan: list[tuple[Row, str, int, AssetItem | None]] = []  # строка, ключ карточки, штук, найденная карточка
    for r in rows:
        parts = [(f"{r.key}.{i}", 1) for i in range(1, r.quantity + 1)] if r.key in split and r.quantity > 1 \
            else [(r.key, r.quantity)]
        for key, qty in parts:
            plan.append((r, key, qty, _find_existing(r, key, by_key, by_acc, by_serial)))
    numbers = iter(assets.next_numbers(db, org, sum(1 for p in plan if p[3] is None)))
    labels = assets.Labels.load(db, org) if update else None
    for r, key, qty, item in plan:
        conf = sheets[r.sheet]
        kind, lessor_cp = lessors.get(party_key(r.lessor), ("own", None))
        cfo_id, wh_id = places.get(_key(r.place), (None, None))
        notes = list(r.notes)
        if r.place and cfo_id is None and wh_id is None:
            notes.insert(0, f"Место в файле: {r.place}")
        if r.lessor and kind != "leasing":
            notes.append(f"Лизингодатель / источник в файле: {r.lessor}")
        if r.contract_text and not (kind == "leasing" and lessor_cp):
            notes.append(f"Договор в файле: {r.contract_text}" + (f" от {r.contract_date:%d.%m.%Y}" if r.contract_date else ""))
        supplier_id = suppliers.get(party_key(r.supplier))
        if r.supplier and supplier_id is None:
            notes.append(f"Поставщик в файле: {r.supplier}")
        employee_id = employees.get(person_key(r.mol))
        if r.mol and employee_id is None:
            notes.append(f"МОЛ в файле: {r.mol}")
        values = {
            "name": r.name, "quantity": qty, "serial_number": r.serial, "accounting_number": r.accounting_number,
            "onec_number": r.onec_number, "lessor_number": r.lessor_number, "year_made": r.year,
            "legal_entity_id": conf["legal_entity_id"], "category_id": conf.get("category_id"),
            "cfo_id": cfo_id, "warehouse_id": wh_id, "employee_id": employee_id, "supplier_id": supplier_id,
            "pledge_id": pledges.get(_key(r.pledge)) if r.pledge else None,
            "ownership": "leasing" if kind == "leasing" else "own",
            "lease_contract_id": contracts.get((lessor_cp, conf["legal_entity_id"], r.contract_number))
            if kind == "leasing" else None,
            "purchase_price": r.price, "acquired_on": r.acquired_on, "note": "; ".join(notes)[:2000],
        }
        try:
            with db.begin_nested():
                if item is None:
                    item = AssetItem(organization_id=org, number=next(numbers), created_by=user.id, import_key=key,
                                     status="in_use" if cfo_id else "stock", **values)
                    if r.sheet == "os":
                        item.accounting, item.accounted_on = "earlier", r.accounted_on
                    assets.validate(db, item)
                    db.add(item)
                    db.flush()
                    assets.event(db, item, user, "imported",
                                 f"общий список, лист «{SHEETS[r.sheet]}», строка {r.row}")
                    if r.checked:
                        assets.event(db, item, user, "checked", f"в файле: {r.checked}")
                    result.created += 1
                elif update and item.status != "disposed":
                    before = assets.snapshot(item)
                    for k, v in values.items():
                        setattr(item, k, v)
                    item.import_key = key
                    assets.validate(db, item)
                    details = assets.changes_text(labels, before, values)
                    if details:
                        assets.event(db, item, user, "imported", f"общий список, обновлено: {details}")
                    result.updated += 1
                else:
                    if item.import_key is None:
                        item.import_key = key
                    result.skipped += 1
                result.cards += 1
                result.pieces += qty
        except assets.AssetError as exc:
            result.errors.append(f"{SHEETS[r.sheet]}, строка {r.row} «{r.name}»: {exc}")
    return result

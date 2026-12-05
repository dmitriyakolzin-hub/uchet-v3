"""Объединение и переименование контрагентов, другие названия (docs/TZ.md, раздел 37, «Детали 29.6»).

Один поставщик бывает заведён под разными названиями: коротким — из выгрузки накладных, полным — из выписки банка.
`merge` переносит всё, что ссылается на контрагента-источник (проводки, накладные, заявки, договоры, имущество, образцы
регламентных операций), на контрагента-цель и удаляет источник; его название запоминается как другое название цели
(`CounterpartyAlias`) — следующая загрузка накладных найдёт цель по старому названию. `rename` — новое название,
прежнее тоже запоминается. Лист «Сопоставление» файла из шага 29.5 разбирается `read_match`.
"""

import io
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal

from openpyxl import load_workbook
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import (
    Counterparty,
    CounterpartyAlias,
    CounterpartyMerge,
    PurchaseReceipt,
    RoutineRule,
    SupplierInvoice,
    SupplierPayment,
    User,
)
from app.services.excel_import import ExcelError
from app.services.suppliers import _norm

SKIP_TABLES = {"counterparty_aliases", "counterparty_merges"}  # переносятся отдельно / история
TABLE_TITLES = {
    "postings": "проводок", "purchase_receipts": "приходных накладных", "supplier_invoices": "накладных в календаре",
    "payment_requests": "заявок на оплату", "contracts": "договоров", "contract_payments": "периодических платежей",
    "asset_items": "единиц имущества", "asset_requests": "заявок на имущество",
}


class MergeError(ValueError):
    pass


def _norm_name(text: str) -> str:
    return (_norm(text) or (text or "").strip().lower())[:500]


def _references() -> list[tuple]:
    """(таблица, колонка) — все внешние ключи на контрагентов, кроме своих таблиц этого модуля."""
    result = []
    for table in Base.metadata.tables.values():
        if table.name in SKIP_TABLES:
            continue
        for fk in table.foreign_keys:
            if fk.column.table.name == "counterparties":
                result.append((table, fk.parent))
    return result


def find_by_name(db: Session, organization_id: int, name: str, exclude: int | None = None) -> list[Counterparty]:
    """Контрагенты с таким названием (полным названием или другим названием); без `exclude`."""
    norm = _norm_name(name)
    if not norm:
        return []
    found = {c.id: c for c in db.scalars(select(Counterparty).where(Counterparty.organization_id == organization_id))
             if c.id != exclude and norm in {_norm_name(c.name), _norm_name(c.full_name)} - {""}}
    if not found:
        alias = db.scalar(select(CounterpartyAlias).where(CounterpartyAlias.organization_id == organization_id,
                                                          CounterpartyAlias.norm == norm))
        if alias is not None and alias.counterparty_id != exclude:
            cp = db.get(Counterparty, alias.counterparty_id)
            found[cp.id] = cp
    return list(found.values())


def remember_name(db: Session, organization_id: int, counterparty_id: int, name: str, user: User | None) -> None:
    """Запомнить другое название (если такое уже запомнено за другим — перезаписать)."""
    norm = _norm_name(name)
    if not norm:
        return
    alias = db.scalar(select(CounterpartyAlias).where(CounterpartyAlias.organization_id == organization_id,
                                                      CounterpartyAlias.norm == norm))
    if alias is None:
        db.add(CounterpartyAlias(organization_id=organization_id, counterparty_id=counterparty_id, name=name[:500],
                                 norm=norm, created_by=user.id if user else None))
    else:
        alias.counterparty_id, alias.name = counterparty_id, name[:500]
    db.flush()


def _merge_invoices(db: Session, source_id: int, target_id: int) -> int:
    """Накладная календаря с тем же ключом есть у обоих: пустая копия источника заменяется накладной цели."""
    merged = 0
    for inv in db.scalars(select(SupplierInvoice).where(SupplierInvoice.counterparty_id == source_id)):
        twin = db.scalar(select(SupplierInvoice).where(
            SupplierInvoice.legal_entity_id == inv.legal_entity_id, SupplierInvoice.counterparty_id == target_id,
            SupplierInvoice.kind == inv.kind, SupplierInvoice.number == inv.number,
            SupplierInvoice.doc_date == inv.doc_date))
        if twin is None:
            continue
        paid = db.scalar(select(SupplierPayment.id).where(SupplierPayment.invoice_id == inv.id).limit(1))
        if paid is not None or inv.paid_manually:
            raise MergeError(f"накладная № {inv.number} от {inv.doc_date:%d.%m.%Y} есть у обоих и у обеих есть оплаты — "
                             "объедините вручную")
        db.execute(update(PurchaseReceipt).where(PurchaseReceipt.supplier_invoice_id == inv.id)
                   .values(supplier_invoice_id=twin.id))
        db.execute(delete(SupplierInvoice).where(SupplierInvoice.id == inv.id))
        merged += 1
    return merged


def merge(db: Session, organization_id: int, source_id: int, target_id: int, user: User | None) -> str:
    """Перенести всё с источника на цель, источник удалить. Возвращает «что перенесено»."""
    if source_id == target_id:
        raise MergeError("нельзя объединить контрагента с самим собой")
    source, target = db.get(Counterparty, source_id), db.get(Counterparty, target_id)
    if source is None or target is None or {source.organization_id, target.organization_id} != {organization_id}:
        raise MergeError("контрагент не найден в организации")
    db.flush()
    a, b = PurchaseReceipt.__table__.alias("a"), PurchaseReceipt.__table__.alias("b")
    clash = db.execute(select(a.c.number, a.c.doc_date).where(
        a.c.counterparty_id == source_id, b.c.counterparty_id == target_id, a.c.legal_entity_id == b.c.legal_entity_id,
        a.c.number == b.c.number, a.c.doc_date == b.c.doc_date).limit(1)).first()
    if clash:
        raise MergeError(f"приходная накладная № {clash[0]} от {clash[1]:%d.%m.%Y} есть у обоих — удалите лишнюю")
    counts: Counter = Counter()
    counts["supplier_invoices"] += _merge_invoices(db, source_id, target_id)
    for table, column in _references():
        moved = db.execute(update(table).where(column == source_id).values({column.name: target_id})).rowcount
        if moved:
            counts[table.name] += moved
    # образцы регламентных операций хранят контрагента в проводках образца
    for rule in db.scalars(select(RoutineRule).where(RoutineRule.organization_id == organization_id)):
        template = rule.template or {}
        changed = False
        for posting in template.get("postings", []):
            for key in ("dt_counterparty_id", "ct_counterparty_id"):
                if posting.get(key) == source_id:
                    posting[key], changed = target_id, True
        if changed:
            rule.template = {**template}
            counts["routine_rules"] += 1
    db.execute(update(CounterpartyAlias).where(CounterpartyAlias.counterparty_id == source_id)
               .values(counterparty_id=target_id))
    db.execute(update(CounterpartyMerge).where(CounterpartyMerge.target_id == source_id).values(target_id=target_id))
    # недостающие реквизиты — с источника
    inn = source.inn if not target.inn else None
    extra = {k: getattr(source, k) for k in ("kpp", "account_number", "bank_id")
             if getattr(target, k, None) in (None, "") and getattr(source, k, None) not in (None, "")}
    names = [source.name, source.full_name]
    source_name, source_inn = source.name, source.inn
    target.is_supplier = target.is_supplier or source.is_supplier
    target.is_customer = target.is_customer or source.is_customer
    db.flush()
    db.execute(delete(Counterparty).where(Counterparty.id == source_id))
    db.expire_all()
    target = db.get(Counterparty, target_id)
    if inn and ((target.kind == "legal") == (len(inn) == 10)):  # ИНН подходит виду цели
        target.inn = inn
    for k, v in extra.items():
        setattr(target, k, v)
    for name in names:
        if name and _norm_name(name) not in {_norm_name(target.name), _norm_name(target.full_name)}:
            remember_name(db, organization_id, target_id, name, user)
    details = ", ".join(f"{TABLE_TITLES.get(t, t)}: {n}" for t, n in counts.items()) or "ссылок не было"
    db.add(CounterpartyMerge(organization_id=organization_id, target_id=target_id, target_name=target.name,
                             source_name=source_name, source_inn=source_inn, action="merge", details=details,
                             user_id=user.id if user else None))
    db.flush()
    return details


def rename(db: Session, organization_id: int, counterparty_id: int, new_name: str, user: User | None) -> str:
    """Новое название; если контрагент с таким названием уже есть — объединение с ним."""
    cp = db.get(Counterparty, counterparty_id)
    if cp is None or cp.organization_id != organization_id:
        raise MergeError("контрагент не найден в организации")
    new_name = " ".join((new_name or "").split())[:255]
    if not new_name:
        raise MergeError("не указано новое название")
    same = find_by_name(db, organization_id, new_name, exclude=counterparty_id)
    if len(same) > 1:
        raise MergeError(f"контрагентов с названием «{new_name}» несколько — выберите нужного")
    if same:
        return merge(db, organization_id, counterparty_id, same[0].id, user)
    old = cp.name
    cp.name = new_name
    db.flush()
    remember_name(db, organization_id, cp.id, old, user)
    db.add(CounterpartyMerge(organization_id=organization_id, target_id=cp.id, target_name=new_name, source_name=old,
                             action="rename", user_id=user.id if user else None))
    db.flush()
    return f"переименован: «{old}» → «{new_name}»"


# --- файл сопоставления из шага 29.5 ---


@dataclass
class MatchRow:
    row: int
    source_id: int | None
    source_name: str
    amount: Decimal | None
    wanted: str  # что написано в жёлтой колонке
    action: str = "same"  # merge / rename / same / error
    target_id: int | None = None
    target_name: str = ""
    message: str = ""


@dataclass
class MatchPlan:
    rows: list[MatchRow] = field(default_factory=list)


def _int(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def read_match(db: Session, organization_id: int, raw: bytes) -> MatchPlan:
    if not raw.startswith(b"PK"):
        raise ExcelError("Это не файл Excel (.xlsx)")
    try:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as exc:
        raise ExcelError(f"Не удалось прочитать файл Excel: {exc}") from None
    names = {ws.title for ws in wb.worksheets}
    if "Сопоставление" not in names:
        raise ExcelError("В файле нет листа «Сопоставление» — нужен файл «Сопоставление поставщиков (Excel)»")
    pay_ids: dict[str, int] = {}
    if "Из оплат и реестра" in names:
        for values in wb["Из оплат и реестра"].iter_rows(min_row=2, values_only=True):
            if values and _int(values[0]) and values[1]:
                pay_ids.setdefault(str(values[1]).strip(), _int(values[0]))
    raw_rows = []
    for number, values in enumerate(wb["Сопоставление"].iter_rows(min_row=2, values_only=True), start=2):
        if not values or _int(values[0]) is None:
            continue
        wanted = " ".join(str(values[7] or "").split()) if len(values) > 7 else ""
        amount = values[4] if len(values) > 4 and isinstance(values[4], (int, float, Decimal)) else None
        raw_rows.append((number, _int(values[0]), str(values[1] or "").strip(), amount, wanted))
    wb.close()
    plan = MatchPlan()
    for number, source_id, source_name, amount, wanted in raw_rows:
        r = MatchRow(number, source_id, source_name, Decimal(str(amount)) if amount is not None else None, wanted)
        plan.rows.append(r)
        source = db.get(Counterparty, source_id)
        if source is None or source.organization_id != organization_id:
            moved = find_by_name(db, organization_id, source_name)
            r.action, r.message = "same", ("уже объединён с «" + moved[0].name + "»" if len(moved) == 1
                                            else "контрагента уже нет в справочнике")
            r.source_id = None
            continue
        r.source_name = source.name
        if not wanted:
            r.message = "не заполнено"
            continue
        target = None
        pay_id = pay_ids.get(wanted)
        if pay_id is not None:
            target = db.get(Counterparty, pay_id)
            if target is not None and (target.organization_id != organization_id or target.name != wanted):
                target = None
        if target is None and _norm_name(wanted) in {_norm_name(source.name), _norm_name(source.full_name)}:
            if wanted != source.name:
                r.action, r.target_name, r.message = "rename", wanted, "то же название, уточнено написание"
            continue
        if target is None:
            found = find_by_name(db, organization_id, wanted, exclude=source.id)
            if len(found) > 1:
                r.action, r.message = "error", f"контрагентов «{wanted}» несколько — выберите в справочнике и объедините вручную"
                continue
            target = found[0] if found else None
        if target is None:
            r.action, r.target_name, r.message = "rename", wanted, "такого контрагента нет — поставщик будет переименован"
        elif target.id == source.id:
            r.message = "выбран он же"
        else:
            r.action, r.target_id, r.target_name = "merge", target.id, target.name
            r.message = f"ИНН {target.inn}" if target.inn else ""
    # несколько поставщиков в одну цель — это нормально; одна строка-источник дважды — нет
    seen = Counter(r.source_id for r in plan.rows if r.source_id)
    for r in plan.rows:
        if r.source_id and seen[r.source_id] > 1:
            r.action, r.message = "error", "поставщик встречается в файле несколько раз"
    return plan


@dataclass
class ApplyResult:
    merged: int = 0
    renamed: int = 0
    errors: list[str] = field(default_factory=list)
    done: list[str] = field(default_factory=list)


def apply_match(db: Session, organization_id: int, user: User, rows: list[dict]) -> ApplyResult:
    """rows: [{source_id, action: merge|rename, target_id, target_name}] — что выбрано в окне."""
    result = ApplyResult()
    for item in rows:
        source_id, action = item.get("source_id"), item.get("action")
        label = f"«{item.get('source_name') or source_id}»"
        try:
            with db.begin_nested():
                if db.get(Counterparty, source_id) is None:
                    raise MergeError("контрагента уже нет в справочнике")
                if action == "merge":
                    target_id = item.get("target_id")
                    if db.get(Counterparty, target_id) is None:  # цель сама была объединена раньше в этом списке
                        found = find_by_name(db, organization_id, item.get("target_name") or "")
                        if len(found) != 1:
                            raise MergeError(f"контрагент «{item.get('target_name')}» не найден")
                        target_id = found[0].id
                    if target_id == source_id:
                        continue
                    details = merge(db, organization_id, source_id, target_id, user)
                    result.merged += 1
                    result.done.append(f"{label} → «{db.get(Counterparty, target_id).name}»: {details}")
                elif action == "rename":
                    text = rename(db, organization_id, source_id, item.get("target_name") or "", user)
                    if text.startswith("переименован"):
                        result.renamed += 1
                    else:
                        result.merged += 1
                    result.done.append(f"{label}: {text}")
                else:
                    raise MergeError(f"неизвестное действие «{action}»")
        except MergeError as exc:
            result.errors.append(f"{label}: {exc}")
    return result

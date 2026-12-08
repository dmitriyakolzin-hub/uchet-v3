"""Отметка залога по списку номеров (docs/TZ.md, раздел 40, «Детали 34.2»).

Файл — текст (UTF-8 или cp1251, например уведомление из реестра залогов) или Excel. Номера вида «БП-001412»,
«ИН-000015», «БП-001303_1» ищутся среди инвентарных номеров карточки: номер бухгалтерии, внутренний, номер 1С.
"""

import io
import re
import zipfile
from dataclasses import dataclass, field

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import AssetItem

NUMBER_RE = re.compile(r"(?<![\w-])([A-Za-zА-Яа-яЁё]{1,6}-\d+(?:[_/.]\d+)?)(?![\w-])")
# латинские буквы, похожие на русские (номер могли набрать в другой раскладке)
LOOKALIKE = str.maketrans("ABCEHKMOPTXY", "АВСЕНКМОРТХУ")


def norm(value: str) -> str:
    return re.sub(r"\s+", "", value or "").upper().replace("Ё", "Е").translate(LOOKALIKE)


def _text(raw: bytes) -> str:
    if raw[:2] == b"PK" and zipfile.is_zipfile(io.BytesIO(raw)):
        from openpyxl import load_workbook  # noqa: PLC0415

        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        return "\n".join(str(v) for ws in wb.worksheets for row in ws.iter_rows(values_only=True)
                         for v in row if v is not None)
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def numbers(raw: bytes) -> list[str]:
    """Номера из файла в порядке появления, без повторов."""
    seen: dict[str, str] = {}
    for m in NUMBER_RE.finditer(_text(raw)):
        seen.setdefault(norm(m.group(1)), m.group(1))
    return list(seen.values())


@dataclass
class Match:
    numbers: list[str]  # номера из файла
    found: dict[str, list[AssetItem]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)


def match(db: Session, organization_id: int, raw: bytes) -> Match:
    result = Match(numbers(raw))
    if not result.numbers:
        return result
    keys = {norm(n): n for n in result.numbers}
    cols = (AssetItem.accounting_number, AssetItem.number, AssetItem.onec_number)
    items = db.scalars(select(AssetItem).where(
        AssetItem.organization_id == organization_id,
        or_(*[func.translate(func.upper(func.replace(c, " ", "")), "ABCEHKMOPTXYЁ", "АВСЕНКМОРТХУЕ").in_(list(keys))
              for c in cols]),
    ).order_by(AssetItem.number))
    by_key: dict[str, list[AssetItem]] = {}
    for item in items:
        for value in {norm(item.accounting_number), norm(item.number), norm(item.onec_number)}:
            if value in keys:
                by_key.setdefault(value, []).append(item)
    for key, original in keys.items():
        if key in by_key:
            result.found[original] = by_key[key]
        else:
            result.missing.append(original)
    return result

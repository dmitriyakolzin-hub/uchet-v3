"""Статьи ДДС и ОПиУ организации деревом (docs/TZ.md, раздел 8 и раздел 19, «Детали 9.1»).
Смотрят все с доступом к организации, правят финансовый директор и администратор (право «справочники»)."""

import datetime as dt
import re
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.access import get_organization_any, get_organization_for
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import Account, Article, ReportFormRow, User
from app.schemas.article import ArticleIn, ArticleOut
from app.services import articles as tree
from app.services import plan_norms
from app.services.management_report import FormulaError, parse_formula

router = APIRouter(prefix="/api", tags=["Статьи"])


class ArticleTreeOut(ArticleOut):
    has_children: bool
    level: int  # 1 — верхний уровень
    effective_plan_method: str  # свой метод или метод ближайшей вышестоящей статьи (23.1)


def _check_template_account(db: Session, account_id: int | None, side: str) -> None:
    if account_id is None:
        return
    account = db.get(Account, account_id)
    if account is None or not account.is_active:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Счёт {side}: не найден или в архиве")
    if db.scalar(select(Account.id).where(Account.parent_id == account.id).limit(1)):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Счёт {side} {account.code} имеет субсчета — выберите субсчёт",
        )


def _out(db: Session, organization_id: int, only: Article | None = None) -> list[ArticleTreeOut]:
    items = list(db.scalars(select(Article).where(Article.organization_id == organization_id)))
    groups = {a.parent_id for a in items if a.parent_id is not None}
    by_id = {a.id: a for a in items}

    def level(a: Article) -> int:
        depth = 1
        while a.parent_id is not None and a.parent_id in by_id and depth < 50:
            a, depth = by_id[a.parent_id], depth + 1
        return depth

    methods = plan_norms.effective_methods(items)
    chosen = [only] if only is not None else items
    return [ArticleTreeOut(**ArticleOut.model_validate(a).model_dump(), has_children=a.id in groups, level=level(a),
                           effective_plan_method=methods[a.id])
            for a in chosen]


def _save(db: Session, article: Article, body: ArticleIn, creating: bool) -> ArticleTreeOut:
    _check_template_account(db, body.debit_account_id, "дебета")
    _check_template_account(db, body.credit_account_id, "кредита")
    data = body.model_dump()
    if "plan_method" not in body.model_fields_set:  # прежние формы не передают метод — он не меняется
        data.pop("plan_method"), data.pop("plan_avg_months")
    if article.system_key == "transfer":
        data["is_transfer"] = True  # системная статья перевода остаётся переводом
    for name, value in data.items():
        setattr(article, name, value)
    db.add(article)
    try:
        with db.no_autoflush:
            tree.check_tree(db, article, creating)
        db.commit()
    except tree.ArticleError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT,
                            detail="Статья с таким кодом или таким названием в этой группе уже есть") from None
    db.refresh(article)
    return _out(db, article.organization_id, article)[0]


def _article(db: Session, user: User, article_id: int, perm: Perm) -> Article:
    article = db.get(Article, article_id)
    if article is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Статья не найдена")
    try:
        get_organization_for(db, user, article.organization_id, perm)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Статья не найдена") from None
        raise
    return article


@router.get("/organizations/{organization_id}/articles", response_model=list[ArticleTreeOut])
def list_articles(organization_id: int, user: CurrentUser, db: DbSession):
    get_organization_any(db, user, organization_id, Perm.VIEW, Perm.REQUEST, Perm.ASSETS)  # названия статей для форм
    rows = _out(db, organization_id)
    return sorted(rows, key=lambda a: (a.sort_order, a.name.lower()))


@router.post("/organizations/{organization_id}/articles", response_model=ArticleTreeOut, status_code=201)
def create_article(organization_id: int, body: ArticleIn, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.EDIT_REFERENCE)
    if not body.sort_order:  # по умолчанию — в конец своей группы
        last = db.scalar(select(func.max(Article.sort_order)).where(Article.organization_id == organization_id,
                                                                    Article.parent_id.is_(body.parent_id)
                                                                    if body.parent_id is None
                                                                    else Article.parent_id == body.parent_id))
        body.sort_order = (last or 0) + 1
    return _save(db, Article(organization_id=organization_id), body, creating=True)


@router.put("/articles/{article_id}", response_model=ArticleTreeOut)
def update_article(article_id: int, body: ArticleIn, user: CurrentUser, db: DbSession):
    article = _article(db, user, article_id, Perm.EDIT_REFERENCE)
    return _save(db, article, body, creating=False)


class PlanMethodIn(BaseModel):
    plan_method: Literal["norm", "avg", "fact", "calc", "cfo", "executor", "top"] | None = None
    plan_avg_months: Literal[1, 3, 6, 12] | None = None


@router.put("/articles/{article_id}/plan-method", response_model=ArticleTreeOut)
def set_plan_method(article_id: int, body: PlanMethodIn, user: CurrentUser, db: DbSession):
    """Метод планирования статьи (docs/TZ.md, раздел 31, «Детали 23.1»): пусто — как у вышестоящей статьи;
    «Средний» — с периодом 1, 3, 6 или 12 месяцев (по умолчанию 6). Меняют финансовый директор и администратор."""
    article = _article(db, user, article_id, Perm.VIEW)
    get_organization_any(db, user, article.organization_id, Perm.EDIT_REFERENCE, Perm.SUPERVISE)
    article.plan_method = body.plan_method
    article.plan_avg_months = (body.plan_avg_months or 6) if body.plan_method == "avg" else None
    db.commit()
    db.refresh(article)
    return _out(db, article.organization_id, article)[0]


# --- Форма управленческого отчёта: формула и знак строки (docs/TZ.md, раздел 19, «Детали 9.4») ---


FORM_CODE = re.compile(r"^\d+(?:\.\d+)*$")


class FormRowIn(BaseModel):
    """Правка строки формы; поля, которых нет в запросе, не меняются (вид числа, накопление — 27.1)."""
    formula: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""
    invert: bool = False
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)] | None = None
    code: Annotated[str, StringConstraints(strip_whitespace=True, max_length=30)] | None = None
    value_format: Literal["money", "percent"] | None = None
    cumulative: bool | None = None
    opening: Decimal | None = None
    opening_from: dt.date | None = None


class FormRowNew(FormRowIn):
    """Своя строка (27.1): показатель или статья (article_id, 27.2 — например, новая подстатья ФОТ);
    встаёт после строки after_id (пусто — в начало формы)."""
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)] | None = None
    after_id: int | None = None
    article_id: int | None = None


class FormRowOut(BaseModel):
    id: int
    code: str | None
    name: str
    kind: str
    formula: str
    invert: bool
    value_format: str = "money"
    cumulative: bool = False
    opening: Decimal = Decimal("0")
    opening_from: dt.date | None = None
    added: bool = False
    article_id: int | None = None


def _form_out(r: ReportFormRow) -> FormRowOut:
    return FormRowOut(id=r.id, code=r.code, name=r.name, kind=r.kind, formula=r.formula, invert=r.invert,
                      value_format=r.value_format, cumulative=r.cumulative, opening=r.opening,
                      opening_from=r.opening_from, added=r.added, article_id=r.article_id)


def _form_row(db: Session, user: User, row_id: int) -> ReportFormRow:
    row = db.get(ReportFormRow, row_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Строка формы не найдена")
    try:
        get_organization_for(db, user, row.organization_id, Perm.EDIT_REFERENCE)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Строка формы не найдена") from None
        raise
    return row


def _apply_form(db: Session, row: ReportFormRow, body: FormRowIn) -> None:
    fields = body.model_fields_set
    unprocessable = status.HTTP_422_UNPROCESSABLE_CONTENT
    if body.formula:
        if row.kind != "indicator":
            raise HTTPException(unprocessable, detail="Формула бывает только у показателя")
        try:
            parse_formula(body.formula)
        except FormulaError as exc:
            raise HTTPException(unprocessable, detail=f"Формула: {exc}") from None
    row.formula, row.invert = body.formula, body.invert
    if row.added and row.kind == "indicator":  # название и код — только у своих показателей (у статей — из справочника)
        if "name" in fields and body.name:
            row.name = body.name
        if "code" in fields:
            code = (body.code or "").rstrip(".") or None
            if code and not FORM_CODE.match(code):
                raise HTTPException(unprocessable, detail="Код — цифры через точку, например 7.1")
            if code and db.scalar(select(ReportFormRow.id).where(
                    ReportFormRow.organization_id == row.organization_id, ReportFormRow.code == code,
                    ReportFormRow.id != row.id)):
                raise HTTPException(unprocessable, detail=f"Код {code} уже есть в форме")
            row.code = code
    for name in ("value_format", "cumulative"):
        if name in fields and getattr(body, name) is not None:
            if row.kind != "indicator" and getattr(body, name) not in ("money", False):
                raise HTTPException(unprocessable, detail="Проценты и накопительный итог бывают только у показателя")
            setattr(row, name, getattr(body, name))
    if "opening" in fields:
        row.opening = (body.opening or Decimal("0")).quantize(Decimal("0.01"))
    if "opening_from" in fields:
        row.opening_from = body.opening_from.replace(day=1) if body.opening_from else None
    if row.cumulative and row.value_format == "percent":
        raise HTTPException(unprocessable, detail="Накопительный итог считается только для сумм, не для процентов")


@router.get("/organizations/{organization_id}/report-form-rows", response_model=list[FormRowOut])
def list_form_rows(organization_id: int, user: CurrentUser, db: DbSession):
    """Строки управленческой формы — для выбора базового показателя норматива (23.1)."""
    get_organization_for(db, user, organization_id, Perm.VIEW)
    rows = db.scalars(select(ReportFormRow).where(ReportFormRow.organization_id == organization_id)
                      .order_by(ReportFormRow.position))
    return [_form_out(r) for r in rows]


@router.put("/report-form-rows/{row_id}", response_model=FormRowOut)
def update_form_row(row_id: int, body: FormRowIn, user: CurrentUser, db: DbSession):
    row = _form_row(db, user, row_id)
    _apply_form(db, row, body)
    db.commit()
    return _form_out(row)


@router.post("/organizations/{organization_id}/report-form-rows", response_model=FormRowOut,
             status_code=status.HTTP_201_CREATED)
def add_form_row(organization_id: int, body: FormRowNew, user: CurrentUser, db: DbSession):
    """Свой показатель в форме (27.1): доля к выручке, накопительный фонд и т. п. Повторная загрузка
    справочника его не удаляет."""
    get_organization_for(db, user, organization_id, Perm.EDIT_REFERENCE)
    rows = list(db.scalars(select(ReportFormRow).where(ReportFormRow.organization_id == organization_id)
                           .order_by(ReportFormRow.position).with_for_update()))
    if not rows:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="Форма отчёта не загружена: сначала загрузите справочник статей")
    after = None
    if body.after_id is not None:
        after = next((r for r in rows if r.id == body.after_id), None)
        if after is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Строка формы не найдена")
    unprocessable = status.HTTP_422_UNPROCESSABLE_CONTENT
    article = None
    if body.article_id is not None:
        article = db.get(Article, body.article_id)
        if article is None or article.organization_id != organization_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Статья не найдена")
        if any(r.kind == "article" and r.article_id == article.id for r in rows):
            raise HTTPException(unprocessable, detail=f"Статья «{article.name}» уже есть в форме")
        if body.formula:
            raise HTTPException(unprocessable, detail="Формула бывает только у показателя")
    elif not body.name:
        raise HTTPException(unprocessable, detail="Укажите название показателя")
    position = after.position + 1 if after else 1
    for r in rows:
        if r.position >= position:
            r.position += 1
    code = (article.code or "").rstrip(".") or None if article else None
    if code and any(r.code == code for r in rows):
        code = None  # код статьи уже занят другой строкой формы — строка без кода
    row = ReportFormRow(organization_id=organization_id, position=position, name=body.name or article.name,
                        kind="article" if article else "indicator", article_id=article.id if article else None,
                        code=code, added=True, after_code=after.code if after else None)
    db.add(row)
    db.flush()
    if article:  # у строки-статьи — только знак; код и название — из справочника
        row.invert = body.invert
    else:
        _apply_form(db, row, body)
    if after is not None and after.code is None:  # строка без кода (заголовок) — при перезагрузке ищем выше
        up = next((r for r in reversed(rows) if r.position < after.position and r.code), None)
        row.after_code = up.code if up else None
    db.commit()
    return _form_out(row)


class FormRowMove(BaseModel):
    after_id: int | None = None  # после какой строки поставить (None — в начало формы)
    change_sum: bool = False  # у строки-статьи: поменять, в сумму какой статьи она входит
    into_id: int | None = None  # строка-статья, в сумму которой входит (None — ни в какую, верхний уровень)


@router.post("/report-form-rows/{row_id}/move", response_model=FormRowOut)
def move_form_row(row_id: int, body: FormRowMove, user: CurrentUser, db: DbSession):
    """Перенос строки формы (docs/TZ.md, раздел 36, «Детали 28.5»): строка встаёт после выбранной; у строки-статьи можно
    поменять родительскую статью — тогда она входит в сумму новой статьи (в справочнике статья переносится туда же).
    Перенос запоминается кодом строки, после которой она стоит, и сохраняется при повторной загрузке справочника."""
    row = _form_row(db, user, row_id)
    rows = list(db.scalars(select(ReportFormRow).where(ReportFormRow.organization_id == row.organization_id)
                           .order_by(ReportFormRow.position).with_for_update()))
    unprocessable = status.HTTP_422_UNPROCESSABLE_CONTENT
    after = None
    if body.after_id is not None:
        after = next((r for r in rows if r.id == body.after_id), None)
        if after is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Строка формы не найдена")
        if after.id == row.id:
            raise HTTPException(unprocessable, detail="Строку нельзя поставить после неё самой")
    if body.change_sum:
        if row.kind != "article" or row.article_id is None:
            raise HTTPException(unprocessable, detail="Входить в сумму другой статьи может только строка-статья")
        target = None
        if body.into_id is not None:
            target = next((r for r in rows if r.id == body.into_id), None)
            if target is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Строка формы не найдена")
            if target.kind != "article" or target.article_id is None:
                raise HTTPException(unprocessable, detail="Сумма считается только у строки-статьи — выберите статью")
        article = db.get(Article, row.article_id)
        article.parent_id = target.article_id if target else None
        try:
            with db.no_autoflush:
                tree.check_tree(db, article, False)
        except tree.ArticleError as exc:
            raise HTTPException(unprocessable, detail=str(exc)) from None
    rest = [r for r in rows if r.id != row.id]
    index = rest.index(after) + 1 if after else 0
    rest.insert(index, row)
    for position, r in enumerate(rest, start=1):
        r.position = position
    above = next((r for r in reversed(rest[:index]) if r.code), None)  # заголовок без кода — ищем строку выше
    row.after_code = above.code if above else None
    db.commit()
    return _form_out(row)


@router.delete("/report-form-rows/{row_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_form_row(row_id: int, user: CurrentUser, db: DbSession):
    row = _form_row(db, user, row_id)
    if not row.added:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="Удалить можно только свой показатель; строки справочника меняются загрузкой файла")
    db.delete(row)
    db.commit()

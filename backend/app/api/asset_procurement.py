"""Действия канбана имущества и файлы коммерческих предложений / договоров."""
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select

from app.api.asset_requests import DecisionIn, FILE_TYPES, MAX_FILE_BYTES, _request, _run, _save
from app.api.deps import CurrentUser, DbSession
from app.models import User
from app.models.asset import AssetRequestDocument, AssetRequestOffer
from app.services import asset_procurement as flow, asset_requests as assets

router = APIRouter(prefix="/api", tags=["Имущество"])
Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class CeoIn(BaseModel):
    decision: Literal["selection", "waiting", "trash", "rejected", "resume"]
    employee_id: int | None = None
    comment: Reason = ""


class OfferIn(BaseModel):
    supplier_name: Name
    counterparty_id: int | None = None
    model_name: Name
    unit_price: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]
    payment_terms: Text = ""
    delivery_terms: Text = ""
    comment: Text = ""


class ReviewIn(BaseModel):
    decision: Literal["approve", "selection", "waiting", "rejected", "trash"]
    offer_id: int | None = None
    comment: Reason = ""


class FinanceIn(DecisionIn):
    funding_source: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class HoldIn(BaseModel):
    decision: Literal["waiting", "rejected", "financing"]
    comment: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class CommentIn(BaseModel):
    comment: Text = ""


def locked(db, user, request_id):
    req, scope = _request(db, user, request_id)
    db.refresh(req, with_for_update=True)
    if not req.workflow_stage:
        raise HTTPException(422, detail="Заявка относится к прежнему маршруту")
    if not scope.visible(req):
        raise HTTPException(404, detail="Заявка не найдена")
    return req, scope


@router.get("/asset-requests/{request_id}/workflow")
def detail(request_id: int, user: CurrentUser, db: DbSession):
    req, scope = _request(db, user, request_id)
    offers = list(db.scalars(select(AssetRequestOffer).where(AssetRequestOffer.request_id == req.id)
                             .order_by(AssetRequestOffer.id)))
    files = list(db.scalars(select(AssetRequestDocument).where(AssetRequestDocument.request_id == req.id)
                            .order_by(AssetRequestDocument.id)))
    def person(user_id):
        u = db.get(User, user_id) if user_id else None
        return (u.full_name or u.login) if u else ""
    return {"stage": req.workflow_stage, "stages": flow.STAGES, "resume_stage": req.resume_stage,
        "permissions": flow.permissions(scope, req), "funding_source": req.funding_source,
        "legal_by": person(req.legal_approved_by), "legal_at": req.legal_approved_at,
        "legal_comment": req.legal_comment, "financing_by": person(req.financing_by),
        "financing_at": req.financing_at, "offer_approved_by": person(req.offer_approved_by),
        "offer_approved_at": req.offer_approved_at, "selected_offer_id": req.selected_offer_id,
        "offers": [{"id": o.id, "supplier_name": o.supplier_name, "counterparty_id": o.counterparty_id,
             "model_name": o.model_name, "unit_price": str(o.unit_price), "total": str(o.unit_price * req.quantity),
             "payment_terms": o.payment_terms, "delivery_terms": o.delivery_terms, "comment": o.comment,
             "rejected": o.rejected, "selected": o.id == req.selected_offer_id} for o in offers],
        "files": [{"id": f.id, "offer_id": f.offer_id, "kind": f.kind, "filename": f.filename,
                   "size": f.size} for f in files]}


@router.post("/asset-requests/{request_id}/workflow/ceo")
def ceo(request_id: int, body: CeoIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.ceo_decision(db, req, scope, body.decision, body.employee_id, body.comment))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/offers", status_code=201)
def add_offer(request_id: int, body: OfferIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    item = _run(db, lambda: flow.add_offer(db, req, scope, body.model_dump()))
    offer_id = item.id
    _save(db, req, scope)
    return {"id": offer_id}


@router.post("/asset-requests/{request_id}/workflow/submit-offers")
def submit_offers(request_id: int, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.submit_offers(db, req, scope))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/review-offer")
def review(request_id: int, body: ReviewIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.review_offer(db, req, scope, body.decision, body.offer_id, body.comment))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/finance")
def finance(request_id: int, body: FinanceIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.finance(db, req, scope, body.model_dump()))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/hold")
def hold(request_id: int, body: HoldIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    if req.workflow_stage == "financing" and body.decision == "financing":
        raise HTTPException(422, detail="Выберите ожидание или отказ")
    _run(db, lambda: flow.hold(db, req, scope, body.decision, body.comment))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/legal-approve")
def legal_approve(request_id: int, body: CommentIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.legal_approve(db, req, scope, body.comment))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/files", status_code=201)
async def upload(request_id: int, filename: Annotated[str, Query(min_length=1, max_length=255)],
                 kind: Literal["offer", "contract", "other"], request: Request, user: CurrentUser, db: DbSession,
                 offer_id: int | None = None):
    req, scope = locked(db, user, request_id)
    if not flow.document_right(scope, req, kind):
        raise HTTPException(403, detail="Нет права прикладывать файлы на этом этапе")
    if kind == "offer":
        item = _run(db, lambda: flow.offer(db, req, offer_id))
        if item.rejected:
            raise HTTPException(422, detail="Нельзя дополнять отклонённый вариант")
    elif offer_id is not None:
        raise HTTPException(422, detail="Файл договора прикрепляется к заявке, без варианта КП")
    filename = PurePosixPath(filename.replace("\\", "/")).name
    content_type = FILE_TYPES.get(PurePosixPath(filename).suffix.lower())
    if not content_type:
        raise HTTPException(422, detail="Разрешены PDF, Word, Excel и изображения")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_FILE_BYTES:
            raise HTTPException(413, detail="Файл больше 10 МБ")
        chunks.append(chunk)
    if not size:
        raise HTTPException(422, detail="Файл пуст")
    file = AssetRequestDocument(request_id=req.id, offer_id=offer_id, kind=kind, filename=filename,
          content_type=content_type, data=b"".join(chunks), size=size, uploaded_by=user.id)
    db.add(file)
    db.flush()
    assets.event(db, req, user, "file", f"{filename}" + (f"; вариант № {offer_id}" if offer_id else "; договор"))
    file_id = file.id
    db.commit()
    return {"id": file_id, "filename": filename}


@router.get("/asset-request-documents/{file_id}")
def download(file_id: int, user: CurrentUser, db: DbSession):
    file = db.get(AssetRequestDocument, file_id)
    if file is None:
        raise HTTPException(404, detail="Файл не найден")
    _request(db, user, file.request_id)
    return Response(file.data, media_type=file.content_type,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(file.filename)}"})

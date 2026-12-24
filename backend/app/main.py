import sys
from pathlib import Path

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import (
    allocations,
    debts,
    rent,
    accounts,
    articles,
    asset_disposal,
    asset_inventory,
    asset_list_import,
    asset_merge,
    counterparty_merge,
    debt_summary,
    asset_pledges,
    internal_turnover,
    prices,
    volumes,
    asset_operation,
    asset_requests,
    asset_procurement,
    leasing,
    assets,
    auth,
    budgets,
    calendar,
    closing,
    currencies,
    fixed_assets,
    health,
    imports,
    journal,
    money,
    notes,
    organizations,
    payment_requests,
    payroll,
    periodic,
    plan_itog,
    staff,
    dashboard,
    plan_norms,
    purchases,
    references,
    registry,
    reports,
    suppliers,
    users,
)
from app.core.config import SettingsError, get_settings
from app.services.period import PeriodClosedError

# В контейнере фронтенд лежит в /app/frontend, в репозитории — рядом с backend/.
_FRONTEND_CANDIDATES = [
    Path(__file__).resolve().parents[1] / "frontend",
    Path(__file__).resolve().parents[2] / "frontend",
]


def create_app() -> FastAPI:
    # Проверяем настройки до запуска: без JWT_SECRET и пароля базы приложение не стартует.
    get_settings()

    app = FastAPI(
        title="Учёт v3",
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(organizations.router)
    app.include_router(users.router)
    app.include_router(currencies.router)
    app.include_router(accounts.router)
    app.include_router(articles.router)
    app.include_router(references.router)
    app.include_router(journal.router)
    app.include_router(money.router)
    app.include_router(imports.router)
    app.include_router(reports.router)
    app.include_router(budgets.router)
    app.include_router(payroll.router)
    app.include_router(fixed_assets.router)
    app.include_router(closing.router)
    app.include_router(allocations.router)
    app.include_router(debts.router)
    app.include_router(rent.router)
    app.include_router(payment_requests.router)
    app.include_router(calendar.router)
    app.include_router(notes.router)
    app.include_router(periodic.router)
    app.include_router(registry.router)
    app.include_router(suppliers.router)
    app.include_router(purchases.router)
    app.include_router(assets.router)
    app.include_router(asset_requests.router)
    app.include_router(asset_procurement.router)
    app.include_router(leasing.router)
    app.include_router(asset_operation.router)
    app.include_router(asset_disposal.router)
    app.include_router(asset_inventory.router)
    app.include_router(asset_list_import.router)
    app.include_router(asset_merge.router)
    app.include_router(counterparty_merge.router)
    app.include_router(debt_summary.router)
    app.include_router(asset_pledges.router)
    app.include_router(internal_turnover.router)
    app.include_router(prices.router)
    app.include_router(volumes.router)
    app.include_router(plan_norms.router)
    app.include_router(plan_itog.router)
    app.include_router(staff.router)
    app.include_router(dashboard.router)

    # Запрет изменений в закрытом периоде срабатывает при записи в базу (app/services/period.py) —
    # из любого раздела; ответ — понятная ошибка, а не «внутренняя ошибка сервера»
    @app.exception_handler(PeriodClosedError)
    def period_closed(_request: Request, exc: PeriodClosedError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)

    frontend = next((p for p in _FRONTEND_CANDIDATES if p.is_dir()), None)
    if frontend is not None:
        app.mount("/", StaticFiles(directory=frontend, html=True), name="frontend")
    return app


try:
    app = create_app()
except SettingsError as exc:
    print(exc, file=sys.stderr)
    sys.exit(1)

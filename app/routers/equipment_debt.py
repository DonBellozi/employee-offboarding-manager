from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.models import AuditLog
from app.models_equipment_debt import EquipmentDebtSettings
from app.security import get_current_user, get_or_create_csrf, require_admin, require_operator, validate_csrf
from app.services.equipment_debt import EquipmentDebtService
from app.time_utils import register_datetime_filters

router = APIRouter()
templates = register_datetime_filters(Jinja2Templates(directory="app/templates"))


def context(request, settings, db):
    user = get_current_user(request)
    service = EquipmentDebtService(settings, db)
    return dict(user=user, csrf=get_or_create_csrf(request), cases=service.cases(),
        equipment_debt=service.summary(), config=db.get(EquipmentDebtSettings, 1))


@router.get("/equipment-debtors")
def debtors_page(request: Request, settings: Settings = Depends(get_settings), db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "equipment_debt.html", dict(
        context(request, settings, db), message=request.query_params.get("message", "")))


@router.get("/equipment-debtors/status")
def debtors_status(request: Request, settings: Settings = Depends(get_settings), db: Session = Depends(get_db)):
    get_current_user(request)
    return EquipmentDebtService(settings, db).summary()


@router.get("/equipment-debtors/fragment")
def debtors_fragment(request: Request, settings: Settings = Depends(get_settings), db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "equipment_debt_list.html", context(request, settings, db))


def schedule(request, settings, db, csrf, case_id=None):
    user = require_operator(request)
    validate_csrf(request, csrf)
    config = db.get(EquipmentDebtSettings, 1)
    if not config or not config.enabled:
        message = "Фоновая проверка приостановлена. Её может включить администратор."
    else:
        count = EquipmentDebtService(settings, db).request_check(case_id)
        if case_id is not None and not count:
            raise HTTPException(404, "Открытая запись не найдена")
        db.add(AuditLog(actor=user.username, action="equipment_debt_refresh_requested",
            target=str(case_id) if case_id else "all", result="queued"))
        db.commit()
        message = "Проверка запланирована в фоне. Результаты обновятся автоматически."
    return RedirectResponse("/equipment-debtors?message=" + quote_plus(message), status_code=303)


@router.post("/equipment-debtors/check")
def check_all(request: Request, csrf: str = Form(...), settings: Settings = Depends(get_settings), db: Session = Depends(get_db)):
    return schedule(request, settings, db, csrf)


@router.post("/equipment-debtors/{case_id}/check")
def check_one(case_id: int, request: Request, csrf: str = Form(...), settings: Settings = Depends(get_settings), db: Session = Depends(get_db)):
    return schedule(request, settings, db, csrf, case_id)


@router.post("/equipment-debtors/settings")
def save_settings(request: Request, csrf: str = Form(...), interval_minutes: int = Form(...), enabled: str = Form(""),
                  settings: Settings = Depends(get_settings), db: Session = Depends(get_db)):
    user = require_admin(request)
    validate_csrf(request, csrf)
    if not 5 <= interval_minutes <= 1440:
        raise HTTPException(400, "Интервал должен быть от 5 до 1440 минут")
    config = db.get(EquipmentDebtSettings, 1)
    if config is None:
        raise HTTPException(409, "Перезапустите приложение для включения учёта новых событий")
    config.interval_minutes, config.enabled, config.updated_by = interval_minutes, enabled in {"on", "true", "1"}, user.username
    # Keep the original cutoff permanently, including after pause/restart.
    db.add(AuditLog(actor=user.username, action="equipment_debt_settings", target="ITInvent", result="saved",
        details=f"enabled={config.enabled}; interval_minutes={interval_minutes}"))
    db.commit()
    if config.enabled:
        EquipmentDebtService(settings, db).request_check()
    return RedirectResponse("/equipment-debtors?message=" + quote_plus("Настройки сохранены"), status_code=303)

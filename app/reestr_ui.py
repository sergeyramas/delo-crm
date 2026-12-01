"""JSON, Excel и формы реестра.

Страница GET /reestr и шаблоны — отдельная задача (S3-5), в этом модуле их нет.
POST правки, удаления и настроек проверяют CSRF и роль. Успех — редирект 303
на адрес страницы, ошибка прав и CSRF — 403, неверное значение — 422.
Новых маршрутов шлюза /s/* здесь нет.
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.reestr import (
    case_detail,
    now_msk,
    prepare_reestr,
    select_reestr,
    set_settings,
    soft_delete,
    upsert_reestr,
)
from app.reestr_xlsx import XLSX_MIME, export_filename, xlsx_bytes
from app.ui import ERRS, _redirect, actor_name, check_csrf, require_admin, require_writer
from app.logic import ApiError

router = APIRouter()

_MANUAL_KEYS = (
    "f01_order_no",
    "f02_order_date",
    "f03_customer",
    "f04_customer_inn",
    "f05_customer_addr",
    "f06_route",
    "f07_driver",
    "f08_vehicle",
    "f09_amount_rub",
    "f10_payment",
    "f11_postal_addr",
    "f12_ext_id",
    "f13_carrier",
    "f14_carrier_inn",
    "f15_our_order_no",
    "f15_our_order_date",
    "f16_requests",
    "f17_tn_sent",
)


def _fail(exc: ApiError) -> JSONResponse:
    text = ERRS.get(exc.message, exc.message)
    return JSONResponse({"error": text}, status_code=exc.status)


def _query(request: Request) -> dict:
    return {key: request.query_params.get(key, "") for key in request.query_params.keys()}


@router.get("/api/reestr")
def api_reestr(request: Request):
    with request.app.state.db.tx() as conn:
        return select_reestr(conn, _query(request))


@router.get("/api/reestr/{number}")
def api_reestr_one(request: Request, number: str):
    with request.app.state.db.tx() as conn:
        return case_detail(conn, number)


@router.get("/reestr/export.xlsx")
def export_reestr(request: Request):
    moment = now_msk()
    with request.app.state.db.tx() as conn:
        payload = select_reestr(conn, _query(request), now=moment, paginate=False)
    blob = xlsx_bytes(
        payload["items"],
        payload["settings"],
        now=moment,
        date_from=payload["filters"]["date_from"],
        date_to=payload["filters"]["date_to"],
    )
    filename = export_filename(moment)
    return Response(
        content=blob,
        media_type=XLSX_MIME,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/reestr/{number}/edit")
async def edit_reestr(request: Request, number: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        raw = {}
        for key in _MANUAL_KEYS:
            if key in form:
                raw[key] = form.get(key)
        fields, _ignored = prepare_reestr(raw)
        actor = _login(request)
        with request.app.state.db.tx() as conn:
            saved = upsert_reestr(conn, number, fields, actor=actor, via="manual")
    except ApiError as exc:
        return _fail(exc)
    target = "/reestr/" + quote(saved["number"], safe="")
    return _redirect(target, note="saved")


@router.post("/reestr/{number}/delete")
async def delete_reestr(request: Request, number: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_admin(request)
        actor = _login(request)
        with request.app.state.db.tx() as conn:
            soft_delete(conn, number, actor=actor)
    except ApiError as exc:
        return _fail(exc)
    return _redirect("/reestr", note="saved")


@router.post("/reestr/settings")
async def save_settings(request: Request):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_admin(request)
        updates = {}
        for key in ("close_hour", "id_source", "pair_mode_customer", "pair_mode_ours", "default_period"):
            if key in form and form.get(key) not in (None, ""):
                updates[key] = str(form.get(key))
        with request.app.state.db.tx() as conn:
            set_settings(conn, updates)
    except ApiError as exc:
        return _fail(exc)
    return _redirect("/reestr", note="saved")


def _login(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if user and user.get("login"):
        return str(user["login"])
    name = actor_name(request)
    return name or "manual"

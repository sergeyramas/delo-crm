"""Экраны раздела «Перевозчики», связка в заявке, переговоры и трекер."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response

from app.carriers import (
    add_negotiation,
    assemble_package,
    assign_package,
    build_for,
    carrier_detail,
    create_carrier,
    create_driver,
    create_vehicle,
    list_clients,
    list_drivers,
    list_vehicles,
    save_client_file,
    delete_carrier,
    delete_driver,
    delete_vehicle,
    fleet_file_carrier_id,
    fleet_file_from_row,
    list_carriers,
    list_negotiations,
    load_expeditor,
    open_package,
    save_expeditor,
    save_fleet_file,
    unlink_stored,
    update_carrier,
    update_driver,
    update_vehicle,
)
from app.checklist import (
    MSG_PASSPORT_READ_CLOSED,
    MSG_PASSPORT_UPLOAD_NO_CONSENT,
    can_access_carrier,
    can_access_client,
    passport_file_read_allowed,  # noqa: F401
    require_carrier_access,
    require_client_access,
    require_pd_file_readable,
)
from app.domain import fmt_dt, now_iso
from app.logic import ApiError
from app.ui import (
    _form_last,
    _one,
    _proxy_without_user,
    _read_upload,
    _redirect,
    actor_name,
    base_ctx,
    check_carrier_acl,
    check_csrf,
    check_package_acl,
    require_admin,
    require_writer,
    templates,
)

router = APIRouter()


def _fail(exc: ApiError, path: str, fallback: str):
    if exc.message == "csrf":
        return _redirect(path, "csrf")
    if exc.status in (401, 403) or exc.message == "role":
        return _redirect(path, "role")
    text = exc.message or ""
    if exc.status == 413 or "PDF" in text or "файл" in text.lower() or "Файл" in text:
        return _redirect(path, "scan")
    return _redirect(path, fallback)


def _user(request: Request):
    return getattr(request.state, "user", None)


def _role(user) -> str:
    return str((user or {}).get("role_code") or "").strip().lower()


def _need_identity(request: Request) -> None:
    """AUTH_MODE=proxy не передаёт личность и роль: запись без Basic-логина запрещена (401)."""
    if _proxy_without_user(request):
        raise ApiError(401, "Нужен вход под своей учётной записью.")


def _carrier_denied(request: Request, carrier_id: int, *, need_pd: bool) -> Response | None:
    """Отказ, если нельзя в эту карточку.

    user is None: AUTH_MODE=off — локальный режим, не мешаем; AUTH_MODE=proxy — личности нет,
    на ПДн-маршрутах (need_pd=True) отказываем (401).
    """
    user = _user(request)
    if user is None:
        if need_pd and _proxy_without_user(request):
            return PlainTextResponse("Нужен вход под своей учётной записью.", status_code=401)
        return None
    with request.app.state.db.tx() as conn:
        allowed = can_access_carrier(conn, user, carrier_id, need_pd=need_pd)
    if allowed:
        return None
    return PlainTextResponse("Нет доступа к карточке перевозчика.", status_code=403)


def safe_next(value: str) -> str:
    raw = (value or "").strip()
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw or "://" in raw:
        return ""
    path = raw.split("?", 1)[0].split("#", 1)[0]
    if path in {"/carriers", "/vehicles", "/drivers", "/clients"}:
        return path
    for prefix in ("/packages/", "/carriers/"):
        if path.startswith(prefix) and path.removeprefix(prefix).isdigit():
            return path
    return ""


async def _maybe_file(form, name: str) -> tuple[str, bytes]:
    upload = form.get(name)
    if upload is None or not getattr(upload, "filename", ""):
        return "", b""
    return getattr(upload, "filename", "") or "file", await _read_upload(upload)


def _locked_carrier(carriers: list[dict], raw: str) -> dict | None:
    if not str(raw).isdigit():
        return None
    wanted = int(raw)
    for item in carriers:
        if item["id"] == wanted:
            return item
    return None


def _same_carrier(form, carrier_id: int) -> None:
    raw = _form_last(form, "carrier_id").strip()
    if not raw:
        return
    posted = _opt(form, "carrier_id")
    if posted != carrier_id:
        raise ApiError(422, "Запись добавляется к этому перевозчику.")


def _store_driver_scans(conn, data_dir, carrier_id: int, driver_id: int, passport_name: str, passport: bytes, license_name: str, license_blob: bytes, moment: str) -> None:
    if passport:
        save_fleet_file(
            conn, data_dir, carrier_id, "passport", passport_name, passport, moment, driver_id=driver_id,
        )
    if license_blob:
        save_fleet_file(
            conn, data_dir, carrier_id, "license", license_name, license_blob, moment, driver_id=driver_id,
        )


def _store_vehicle_scan(conn, data_dir, carrier_id: int, vehicle_id: int, filename: str, blob: bytes, moment: str) -> None:
    if blob:
        save_fleet_file(
            conn, data_dir, carrier_id, "sts", filename, blob, moment, vehicle_id=vehicle_id,
        )


def _after(conn, form, kind: str, new_id: int, carrier_id: int | None, moment: str, request: Request | None = None) -> str:
    from app.carriers import attach_newcomer

    nxt = safe_next(_form_last(form, "next"))
    if nxt.startswith("/packages/"):
        package = open_package(conn, nxt.rsplit("/", 1)[-1])
        if request is not None:
            check_package_acl(request, conn, int(package["id"]))
        attach_newcomer(conn, package, kind, new_id, moment)
        return nxt + "?note=saved#haul"
    if kind == "carrier":
        return f"/carriers/{new_id}?note=saved"
    if kind == "vehicle" and carrier_id:
        return f"/carriers/{carrier_id}/vehicles/{new_id}?note=saved"
    if kind == "driver" and carrier_id:
        return f"/carriers/{carrier_id}/drivers/{new_id}?note=saved"
    return "/clients?note=saved"


def _opt(form, name: str):
    raw = _form_last(form, name).strip()
    if not raw:
        return None
    if not raw.isdigit():
        raise ApiError(422, "Некорректный идентификатор.")
    return int(raw)


@router.get("/carriers")
def page_carriers(request: Request):
    query = request.query_params.get("q", "")
    with request.app.state.db.tx() as conn:
        rows = list_carriers(conn, query, limit=50)
        user = _user(request)
        if user is not None and _role(user) == "dispatcher":
            rows = [row for row in rows if can_access_carrier(conn, user, row["id"], need_pd=False)]
        expeditor = load_expeditor(conn)
    ctx = base_ctx(request, "carriers")
    ctx.update({"rows": rows, "q": query, "expeditor": expeditor})
    return templates.TemplateResponse(request, "carriers.html", ctx)


@router.get("/carriers/new")
def page_carrier_new(request: Request):
    ctx = base_ctx(request, "carriers")
    ctx.update({"carrier": None, "next": safe_next(request.query_params.get("next", ""))})
    return templates.TemplateResponse(request, "carrier_form.html", ctx)


@router.post("/carriers")
async def page_carrier_create(request: Request):
    form = await request.form()
    back = "/carriers/new"
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        _need_identity(request)
        filename, blob = await _maybe_file(form, "doc")
        moment = now_iso()
        with request.app.state.db.tx() as conn:
            saved = create_carrier(conn, _carrier_payload(form), moment, owner_login=_owner_for(request))
            if blob:
                save_fleet_file(
                    conn, request.app.state.db.data_dir, saved["id"], "doc", filename, blob, moment,
                )
            target = _after(conn, form, "carrier", saved["id"], saved["id"], moment, request)
    except ApiError as exc:
        return _fail(exc, back, "carrier")
    return _redirect(target)


@router.get("/vehicles")
def page_vehicles(request: Request):
    query = request.query_params.get("q", "")
    with request.app.state.db.tx() as conn:
        rows = list_vehicles(conn, query)
        user = _user(request)
        if user is not None and _role(user) == "dispatcher":
            rows = [
                row for row in rows
                if row.get("carrier_id") is None or can_access_carrier(conn, user, int(row["carrier_id"]), need_pd=False)
            ]
    ctx = base_ctx(request, "carriers")
    ctx.update({"rows": rows, "q": query, "title": "Машины", "add_href": "/vehicles/new", "add_label": "+ Добавить машину"})
    return templates.TemplateResponse(request, "fleet_list.html", ctx)


@router.get("/vehicles/new")
def page_vehicle_new(request: Request):
    raw = request.query_params.get("carrier_id", "")
    with request.app.state.db.tx() as conn:
        carriers = list_carriers(conn, "", limit=100)
    locked = _locked_carrier(carriers, raw)
    ctx = base_ctx(request, "carriers")
    ctx.update({
        "carriers": carriers,
        "carrier_id": locked["id"] if locked else None,
        "locked_carrier": locked,
        "next": safe_next(request.query_params.get("next", "")),
    })
    return templates.TemplateResponse(request, "vehicle_new.html", ctx)


@router.post("/vehicles")
async def page_vehicle_new_save(request: Request):
    form = await request.form()
    back = "/vehicles/new"
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        carrier_id = _opt(form, "carrier_id")
        if carrier_id:
            back = f"/vehicles/new?carrier_id={carrier_id}"
        if not carrier_id:
            raise ApiError(422, "Выберите перевозчика.")
        filename, blob = await _maybe_file(form, "sts")
        moment = now_iso()
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=False)
            saved = create_vehicle(conn, carrier_id, _vehicle_payload(form), moment)
            _store_vehicle_scan(conn, request.app.state.db.data_dir, carrier_id, saved["id"], filename, blob, moment)
            target = _after(conn, form, "vehicle", saved["id"], carrier_id, moment, request)
    except ApiError as exc:
        return _fail(exc, back, "fields")
    return _redirect(target)


@router.get("/drivers")
def page_drivers(request: Request):
    query = request.query_params.get("q", "")
    user = _user(request)
    if user is None and _proxy_without_user(request):
        return PlainTextResponse("Нужен вход под своей учётной записью.", status_code=401)
    if user is not None and _role(user) not in {"admin", "dispatcher"}:
        return PlainTextResponse("Нет доступа к персональным данным водителей.", status_code=403)
    with request.app.state.db.tx() as conn:
        rows = list_drivers(conn, query)
        if user is not None and _role(user) == "dispatcher":
            rows = [
                row for row in rows
                if row.get("carrier_id") is not None
                and can_access_carrier(conn, user, int(row["carrier_id"]), need_pd=True)
            ]
    ctx = base_ctx(request, "carriers")
    ctx.update({"rows": rows, "q": query, "title": "Водители", "add_href": "/drivers/new", "add_label": "+ Добавить водителя"})
    return templates.TemplateResponse(request, "fleet_list.html", ctx)


@router.get("/drivers/new")
def page_driver_new(request: Request):
    raw = request.query_params.get("carrier_id", "")
    with request.app.state.db.tx() as conn:
        carriers = list_carriers(conn, "", limit=100)
    locked = _locked_carrier(carriers, raw)
    ctx = base_ctx(request, "carriers")
    ctx.update({
        "carriers": carriers,
        "carrier_id": locked["id"] if locked else None,
        "locked_carrier": locked,
        "next": safe_next(request.query_params.get("next", "")),
    })
    return templates.TemplateResponse(request, "driver_new.html", ctx)


@router.post("/drivers")
async def page_driver_new_save(request: Request):
    form = await request.form()
    back = "/drivers/new"
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        carrier_id = _opt(form, "carrier_id")
        if carrier_id:
            back = f"/drivers/new?carrier_id={carrier_id}"
        if not carrier_id:
            raise ApiError(422, "Выберите перевозчика.")
        passport_name, passport = await _maybe_file(form, "passport")
        license_name, license_blob = await _maybe_file(form, "license")
        moment = now_iso()
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=True)
            saved = create_driver(conn, carrier_id, _driver_payload(form), moment)
            _store_driver_scans(
                conn, request.app.state.db.data_dir, carrier_id, saved["id"],
                passport_name, passport, license_name, license_blob, moment,
            )
            target = _after(conn, form, "driver", saved["id"], carrier_id, moment, request)
    except ApiError as exc:
        return _fail(exc, back, "fields")
    return _redirect(target)


@router.get("/clients")
def page_clients(request: Request):
    query = request.query_params.get("q", "")
    with request.app.state.db.tx() as conn:
        rows = list_clients(conn, query)
    ctx = base_ctx(request, "carriers")
    ctx.update({"rows": rows, "q": query})
    return templates.TemplateResponse(request, "clients.html", ctx)


@router.get("/clients/new")
def page_client_new(request: Request):
    ctx = base_ctx(request, "carriers")
    ctx.update({"next": safe_next(request.query_params.get("next", ""))})
    return templates.TemplateResponse(request, "client_form.html", ctx)


@router.post("/clients")
async def page_client_create(request: Request):
    from app.parties import upsert_party

    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        name = _form_last(form, "name").strip()
        if not name:
            raise ApiError(422, "Нужно наименование заказчика.")
        filename, blob = await _maybe_file(form, "doc")
        moment = now_iso()
        with request.app.state.db.tx() as conn:
            party_id = upsert_party(
                conn,
                request.app.state.settings,
                "client",
                {
                    "name": name,
                    "contact_name": _form_last(form, "contact_name"),
                    "company": _form_last(form, "company") or name,
                    "phone": _form_last(form, "phone"),
                    "email": _form_last(form, "email"),
                    "inn": _form_last(form, "inn"),
                    "note": _form_last(form, "note"),
                },
                moment,
            )
            if not party_id:
                raise ApiError(422, "Не удалось записать заказчика.")
            if blob:
                save_client_file(conn, request.app.state.db.data_dir, party_id, filename, blob, moment)
            target = _after(conn, form, "client", party_id, None, moment, request)
    except ApiError as exc:
        return _fail(exc, "/clients/new", "fields")
    return _redirect(target)


@router.post("/packages/{key}/client")
async def page_client_pick(request: Request, key: str):
    from app.carriers import attach_newcomer

    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        client_id = _opt(form, "client_id")
        if not client_id:
            raise ApiError(422, "Выберите заказчика.")
        package = _one(request.app.state.db, key)
        with request.app.state.db.tx() as conn:
            raw = open_package(conn, str(package["id"]))
            check_package_acl(request, conn, int(package["id"]))
            # Заказчик, у которого только чужие заявки, диспетчеру не привязывается (та же проверка, что у /fleet-files).
            require_client_access(conn, _user(request), int(client_id))
            attach_newcomer(conn, raw, "client", client_id, now_iso())
    except ApiError as exc:
        return _fail(exc, f"/packages/{key}", "haul")
    return _redirect(f"/packages/{package['id']}?note=assigned#haul")


@router.get("/carriers/expeditor")
def page_expeditor(request: Request):
    with request.app.state.db.tx() as conn:
        expeditor = load_expeditor(conn)
    ctx = base_ctx(request, "carriers")
    ctx.update({"expeditor": expeditor})
    return templates.TemplateResponse(request, "expeditor.html", ctx)


@router.post("/carriers/expeditor")
async def page_expeditor_save(request: Request):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_admin(request)
        payload = {key: _form_last(form, key) for key in (
            "name", "inn", "ogrnip", "address", "bank", "account", "bik", "corr_account",
            "phone", "email", "dispatcher_name", "dispatcher_phone", "ati_code", "edo_id",
        )}
        with request.app.state.db.tx() as conn:
            save_expeditor(conn, payload, now_iso())
    except ApiError as exc:
        return _fail(exc, "/carriers/expeditor", "fields")
    return _redirect("/carriers/expeditor?note=saved")


def _load_carrier_page(request: Request, carrier_id: int):
    try:
        with request.app.state.db.tx() as conn:
            return carrier_detail(conn, carrier_id)
    except ApiError:
        return None


@router.get("/carriers/{carrier_id}")
def page_carrier(request: Request, carrier_id: int):
    denied = _carrier_denied(request, carrier_id, need_pd=False)
    if denied is not None:
        return denied
    carrier = _load_carrier_page(request, carrier_id)
    if carrier is None:
        ctx = base_ctx(request, "carriers")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    user = _user(request)
    hide_pd = False
    if user is not None:
        with request.app.state.db.tx() as conn:
            hide_pd = not can_access_carrier(conn, user, carrier_id, need_pd=True)
    elif request.app.state.settings.auth_mode == "proxy":
        hide_pd = True
    if hide_pd:
        # Оператор и неавторизованный proxy-режим не видят водителей и их сканы (ПДн).
        carrier["drivers"] = []
        files = carrier.get("files")
        if isinstance(files, list):
            carrier["files"] = [
                item for item in files
                if isinstance(item, dict)
                and item.get("kind") not in {"passport", "license"}
                and not item.get("driver_id")
            ]
    add = request.query_params.get("add", "")
    if add not in {"driver", "vehicle"}:
        add = ""
    ctx = base_ctx(request, "carriers")
    ctx.update({"carrier": carrier, "add": add})
    return templates.TemplateResponse(request, "carrier.html", ctx)


@router.get("/carriers/{carrier_id}/vehicles/{vehicle_id}")
def page_vehicle_card(request: Request, carrier_id: int, vehicle_id: int):
    denied = _carrier_denied(request, carrier_id, need_pd=False)
    if denied is not None:
        return denied
    carrier = _load_carrier_page(request, carrier_id)
    vehicle = next((item for item in (carrier or {}).get("vehicles", []) if item["id"] == vehicle_id), None)
    if carrier is None or vehicle is None:
        ctx = base_ctx(request, "carriers")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    ctx = base_ctx(request, "carriers")
    ctx.update({"carrier": carrier, "vehicle": vehicle})
    return templates.TemplateResponse(request, "vehicle_card.html", ctx)


@router.get("/carriers/{carrier_id}/drivers/{driver_id}")
def page_driver_card(request: Request, carrier_id: int, driver_id: int):
    denied = _carrier_denied(request, carrier_id, need_pd=True)
    if denied is not None:
        return denied
    carrier = _load_carrier_page(request, carrier_id)
    driver = next((item for item in (carrier or {}).get("drivers", []) if item["id"] == driver_id), None)
    if carrier is None or driver is None:
        ctx = base_ctx(request, "carriers")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    from app.gps import panel_driver

    user = getattr(request.state, "user", None)
    driver["gps"] = panel_driver(request.app.state.db, user, driver, carrier_id)
    ctx = base_ctx(request, "carriers")
    ctx.update({"carrier": carrier, "driver": driver})
    return templates.TemplateResponse(request, "driver_card.html", ctx)


@router.post("/carriers/{carrier_id}")
async def page_carrier_save(request: Request, carrier_id: int):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=False)
            update_carrier(conn, carrier_id, _carrier_payload(form), now_iso())
    except ApiError as exc:
        return _fail(exc, f"/carriers/{carrier_id}", "carrier")
    return _redirect(f"/carriers/{carrier_id}?note=saved")


@router.post("/carriers/{carrier_id}/delete")
async def page_carrier_delete(request: Request, carrier_id: int):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=True)
            names = delete_carrier(conn, request.app.state.db.data_dir, carrier_id)
        unlink_stored(request.app.state.db.data_dir, names)
    except ApiError as exc:
        return _fail(exc, f"/carriers/{carrier_id}", "carrier")
    return _redirect("/carriers?note=saved")


@router.post("/carriers/{carrier_id}/vehicles")
async def page_vehicle_create(request: Request, carrier_id: int):
    form = await request.form()
    back = f"/carriers/{carrier_id}?add=vehicle"
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        _same_carrier(form, carrier_id)
        filename, blob = await _maybe_file(form, "sts")
        moment = now_iso()
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=False)
            saved = create_vehicle(conn, carrier_id, _vehicle_payload(form), moment)
            _store_vehicle_scan(conn, request.app.state.db.data_dir, carrier_id, saved["id"], filename, blob, moment)
    except ApiError as exc:
        return _fail(exc, back, "fields")
    return _redirect(f"/carriers/{carrier_id}/vehicles/{saved['id']}?note=saved")


@router.post("/carriers/{carrier_id}/vehicles/{vehicle_id}")
async def page_vehicle_save(request: Request, carrier_id: int, vehicle_id: int):
    form = await request.form()
    back = f"/carriers/{carrier_id}/vehicles/{vehicle_id}"
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=False)
            update_vehicle(conn, carrier_id, vehicle_id, _vehicle_payload(form), now_iso())
    except ApiError as exc:
        return _fail(exc, back, "fields")
    return _redirect(back + "?note=saved")


@router.post("/carriers/{carrier_id}/vehicles/{vehicle_id}/delete")
async def page_vehicle_delete(request: Request, carrier_id: int, vehicle_id: int):
    form = await request.form()
    back = f"/carriers/{carrier_id}/vehicles/{vehicle_id}"
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=False)
            names = delete_vehicle(conn, request.app.state.db.data_dir, carrier_id, vehicle_id)
        unlink_stored(request.app.state.db.data_dir, names)
    except ApiError as exc:
        return _fail(exc, back, "fields")
    return _redirect(f"/carriers/{carrier_id}?note=saved#vehicles")


@router.post("/carriers/{carrier_id}/drivers")
async def page_driver_create(request: Request, carrier_id: int):
    form = await request.form()
    back = f"/carriers/{carrier_id}?add=driver"
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        _same_carrier(form, carrier_id)
        passport_name, passport = await _maybe_file(form, "passport")
        license_name, license_blob = await _maybe_file(form, "license")
        moment = now_iso()
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=True)
            saved = create_driver(conn, carrier_id, _driver_payload(form), moment)
            _store_driver_scans(
                conn, request.app.state.db.data_dir, carrier_id, saved["id"],
                passport_name, passport, license_name, license_blob, moment,
            )
    except ApiError as exc:
        return _fail(exc, back, "fields")
    return _redirect(f"/carriers/{carrier_id}/drivers/{saved['id']}?note=saved")


@router.post("/carriers/{carrier_id}/drivers/{driver_id}")
async def page_driver_save(request: Request, carrier_id: int, driver_id: int):
    form = await request.form()
    back = f"/carriers/{carrier_id}/drivers/{driver_id}"
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=True)
            update_driver(conn, carrier_id, driver_id, _driver_payload(form), now_iso())
    except ApiError as exc:
        return _fail(exc, back, "fields")
    return _redirect(back + "?note=saved")


@router.post("/carriers/{carrier_id}/drivers/{driver_id}/delete")
async def page_driver_delete(request: Request, carrier_id: int, driver_id: int):
    form = await request.form()
    back = f"/carriers/{carrier_id}/drivers/{driver_id}"
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=True)
            names = delete_driver(conn, request.app.state.db.data_dir, carrier_id, driver_id)
        unlink_stored(request.app.state.db.data_dir, names)
    except ApiError as exc:
        return _fail(exc, back, "fields")
    return _redirect(f"/carriers/{carrier_id}?note=saved#drivers")


@router.post("/carriers/{carrier_id}/files")
async def page_fleet_upload(request: Request, carrier_id: int):
    form = await request.form()
    kind = _form_last(form, "kind") or "doc"
    back = f"/carriers/{carrier_id}"
    upload = form.get("file")
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        vehicle_id = _opt(form, "vehicle_id")
        driver_id = _opt(form, "driver_id")
        if kind == "sts" and vehicle_id:
            back = f"/carriers/{carrier_id}/vehicles/{vehicle_id}"
        elif kind in {"passport", "license"} and driver_id:
            back = f"/carriers/{carrier_id}/drivers/{driver_id}"
        blob = await _read_upload(upload)
        with request.app.state.db.tx() as conn:
            check_carrier_acl(request, conn, carrier_id, need_pd=True)
            save_fleet_file(
                conn,
                request.app.state.db.data_dir,
                carrier_id,
                kind,
                getattr(upload, "filename", "") or "",
                blob,
                now_iso(),
                vehicle_id=vehicle_id,
                driver_id=driver_id,
            )
    except ApiError as exc:
        if exc.status == 403 and exc.message == MSG_PASSPORT_UPLOAD_NO_CONSENT:
            # Паспорт без личного согласия водителя: файл не сохранён, явный HTTP 403.
            return PlainTextResponse(exc.message, status_code=403)
        return _fail(exc, back, "scan")
    anchor = "" if "/vehicles/" in back or "/drivers/" in back else "#docs"
    return _redirect(back + "?note=saved" + anchor)


@router.get("/carriers/{carrier_id}/kartochka.pdf")
def page_kartochka(request: Request, carrier_id: int, vehicle_id: int = 0, driver_id: int = 0):
    denied = _carrier_denied(request, carrier_id, need_pd=True)
    if denied is not None:
        return denied
    try:
        with request.app.state.db.tx() as conn:
            detail = carrier_detail(conn, carrier_id)
            vid = vehicle_id or (detail["vehicles"][0]["id"] if len(detail["vehicles"]) == 1 else 0)
            did = driver_id or (detail["drivers"][0]["id"] if len(detail["drivers"]) == 1 else 0)
            if not vid or not did:
                raise ApiError(422, "Выберите ТС и водителя.")
            blob = build_for(conn, carrier_id, vid, did, _user(request))
    except ApiError:
        return _redirect(f"/carriers/{carrier_id}", "gap")
    return Response(
        content=blob,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="kartochka-perevozchika.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/fleet-files/{file_id}")
def page_fleet_file(request: Request, file_id: int):
    from app.api import require_human_user

    db = request.app.state.db
    try:
        user = require_human_user(request)  # все режимы: off, proxy, basic
    except ApiError as exc:
        status = exc.status if exc.status in (401, 403) else 401
        return PlainTextResponse(exc.message or "Нужен вход.", status_code=status)
    forbidden = PlainTextResponse("Нет доступа к файлу.", status_code=403)
    role = _role(user)
    asked = request.query_params.get("carrier_id")
    missing = False
    path = name = media = None
    # Одна транзакция: чтение строки, ACL и путь строятся из одной и той же строки (без TOCTOU).
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM fleet_files WHERE id = ?", (file_id,)).fetchone()
        if row is None:
            missing = True
        else:
            file_row = dict(row)
            if file_row.get("owner_kind") == "client":
                if asked is not None:
                    return forbidden
                if not can_access_client(conn, user, int(file_row["owner_id"])):
                    return forbidden
            else:
                owner_carrier = fleet_file_carrier_id(conn, file_row)
                if asked is not None and (not asked.strip().isdigit() or owner_carrier is None or int(asked) != owner_carrier):
                    return forbidden
                if owner_carrier is None:
                    if role != "admin":
                        return forbidden
                else:
                    try:
                        require_carrier_access(conn, user, owner_carrier, need_pd=True)
                    except ApiError:
                        return forbidden
                try:
                    # Паспорт — только при действующем личном согласии владельца; ВУ (license / v-license) —
                    # закрыт при needs_reconfirm / revoked и без владельца. Не отдаём никому, включая admin.
                    require_pd_file_readable(conn, file_row)
                except ApiError as exc:
                    return PlainTextResponse(exc.message or MSG_PASSPORT_READ_CLOSED, status_code=403)
            try:
                path, name, media = fleet_file_from_row(db.data_dir, file_row)
            except ApiError:
                missing = True
    if missing:
        ctx = base_ctx(request, "carriers")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    from fastapi.responses import FileResponse

    return FileResponse(
        path,
        media_type=media,
        filename=name,
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store"},
    )


@router.post("/packages/{key}/assign")
async def page_assign(request: Request, key: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        package = _one(request.app.state.db, key)
        carrier_id = _opt(form, "carrier_id")
        vehicle_id = _opt(form, "vehicle_id")
        driver_id = _opt(form, "driver_id")
        with request.app.state.db.tx() as conn:
            raw = open_package(conn, str(package["id"]))
            # Заявка своя (dispatcher_login) и каждый целевой перевозчик доступен пользователю.
            check_package_acl(request, conn, int(package["id"]))
            targets: set[int] = set()
            if carrier_id:
                targets.add(carrier_id)
            if vehicle_id:
                owner = conn.execute("SELECT carrier_id FROM vehicles WHERE id = ?", (vehicle_id,)).fetchone()
                if owner is not None:
                    targets.add(int(owner["carrier_id"]))
            if driver_id:
                owner = conn.execute("SELECT carrier_id FROM drivers WHERE id = ?", (driver_id,)).fetchone()
                if owner is not None:
                    targets.add(int(owner["carrier_id"]))
            for target_id in sorted(targets):
                check_carrier_acl(request, conn, target_id, need_pd=True)
            assign_package(conn, raw, carrier_id, vehicle_id, driver_id, now_iso())
    except ApiError as exc:
        target = f"/packages/{key}"
        return _fail(exc, target, "haul")
    haul = _form_last(form, "haul")
    suffix = f"?haul={haul}&note=assigned" if haul else "?note=assigned"
    return _redirect(f"/packages/{package['id']}{suffix}#haul")


@router.post("/packages/{key}/assemble")
async def page_assemble(request: Request, key: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        package = _one(request.app.state.db, key)
        with request.app.state.db.tx() as conn:
            raw = open_package(conn, str(package["id"]))
            check_package_acl(request, conn, int(package["id"]))
            linked = conn.execute("SELECT carrier_id FROM packages WHERE id = ?", (int(package["id"]),)).fetchone()
            if linked is not None and linked["carrier_id"]:
                check_carrier_acl(request, conn, int(linked["carrier_id"]), need_pd=True)
            assemble_package(conn, request.app.state.db.data_dir, raw, _user(request), now_iso(), actor_name(request))
    except ApiError as exc:
        code = "gap" if exc.status == 422 else "haul"
        return _fail(exc, f"/packages/{key}", code)
    return _redirect(f"/packages/{package['id']}?note=assembled#haul")


@router.post("/packages/{key}/tracks")
async def page_track(request: Request, key: str):
    from app.tracks import set_track

    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        package = _one(request.app.state.db, key)
        with request.app.state.db.tx() as conn:
            raw = open_package(conn, str(package["id"]))
            check_package_acl(request, conn, int(package["id"]))
            set_track(conn, raw, _form_last(form, "recipient"), _form_last(form, "status"), _form_last(form, "channel"), now_iso())
    except ApiError as exc:
        return _fail(exc, f"/packages/{key}", "fields")
    return _redirect(f"/packages/{package['id']}?note=saved#doc-tracks")


@router.get("/packages/{key}/negotiations")
def page_negotiations(request: Request, key: str):
    try:
        package = _one(request.app.state.db, key)
    except ApiError:
        ctx = base_ctx(request, "card")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    with request.app.state.db.tx() as conn:
        notes = list_negotiations(conn, package["id"])
    for note in notes:
        note["when"] = fmt_dt(note["created_at"])
    ctx = base_ctx(request, "card", current_id=package["id"])
    ctx.update({"p": package, "notes": notes})
    return templates.TemplateResponse(request, "negotiations.html", ctx)


@router.post("/packages/{key}/negotiations")
async def page_negotiations_add(request: Request, key: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        package = _one(request.app.state.db, key)
        with request.app.state.db.tx() as conn:
            raw = open_package(conn, str(package["id"]))
            check_package_acl(request, conn, int(package["id"]))
            add_negotiation(conn, raw["id"], _form_last(form, "text"), actor_name(request), now_iso())
    except ApiError as exc:
        return _fail(exc, f"/packages/{key}/negotiations", "empty")
    return _redirect(f"/packages/{package['id']}/negotiations?note=nego")


def _owner_for(request: Request) -> str:
    """Диспетчер, создавший карточку из экрана, становится её владельцем."""
    user = _user(request)
    if user and (user.get("role_code") or "").strip().lower() == "dispatcher":
        return str(user.get("login") or "").strip().lower()
    return ""


def _carrier_payload(form) -> dict:
    return {
        "name": _form_last(form, "name"),
        "kind": _form_last(form, "kind"),
        "inn": _form_last(form, "inn"),
        "ogrn": _form_last(form, "ogrn"),
        "phone": _form_last(form, "phone"),
        "email": _form_last(form, "email"),
        "max_contact": _form_last(form, "max_contact"),
        "tg_contact": _form_last(form, "tg_contact"),
        "wa_contact": _form_last(form, "wa_contact"),
        "note": _form_last(form, "note"),
    }


def _vehicle_payload(form) -> dict:
    return {
        "make_model": _form_last(form, "make_model"),
        "body": _form_last(form, "body"),
        "volume": _form_last(form, "volume"),
        "loading": _form_last(form, "loading"),
        "plate": _form_last(form, "plate"),
        "trailer_plate": _form_last(form, "trailer_plate"),
        "vin": _form_last(form, "vin"),
        "sts_series": _form_last(form, "sts_series"),
        "sts_number": _form_last(form, "sts_number"),
    }


def _driver_payload(form) -> dict:
    return {
        "name": _form_last(form, "name"),
        "birth_date": _form_last(form, "birth_date"),
        "phone": _form_last(form, "phone"),
        "passport_series": _form_last(form, "passport_series"),
        "passport_number": _form_last(form, "passport_number"),
        "passport_issued_by": _form_last(form, "passport_issued_by"),
        "passport_issued_at": _form_last(form, "passport_issued_at"),
        "passport_dept_code": _form_last(form, "passport_dept_code"),
        "license_series": _form_last(form, "license_series"),
        "license_number": _form_last(form, "license_number"),
        "license_issued_at": _form_last(form, "license_issued_at"),
        "license_issued_by": _form_last(form, "license_issued_by"),
        "license_valid_until": _form_last(form, "license_valid_until"),
        "license_categories": _form_last(form, "license_categories"),
        "consent": _form_last(form, "consent"),
        "user_is_carrier": _form_last(form, "user_is_carrier"),
    }

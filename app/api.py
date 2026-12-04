"""Шлюз /s/*. Секрет как inbox_site_secret у AlpStream, только для этого входа."""

from __future__ import annotations

import hmac
import json
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from app.logic import ApiError, apply_patch, create_inbound, detail, list_packages
from app.bridge import router as bridge_router

router = APIRouter()
MIN_SECRET = 16
MAX_BODY = 12 * 1024 * 1024


def _eq(left: str, right: str) -> bool:
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def inbound_ok(request: Request) -> bool:
    """Секрет шлюза только из заголовка. В query и в теле GET его нет."""
    settings = request.app.state.settings
    secret = settings.inbound_secret
    if len(secret) < MIN_SECRET:
        return False
    header = request.headers.get("x-inbound-secret", "")
    if not header or len(header) != len(secret):
        return False
    return _eq(header, secret)


def require_secret(request: Request, payload: dict | None = None) -> None:
    settings = request.app.state.settings
    if len(settings.inbound_secret) < MIN_SECRET:
        raise ApiError(503, "Шлюз не настроен.")
    header = request.headers.get("x-inbound-secret", "")
    field = ""
    if payload is not None and isinstance(payload.get("secret"), str):
        field = payload["secret"]
    got = header or field
    if not _eq(got, settings.inbound_secret):
        raise ApiError(401, "Неверный секрет.")
    if payload is not None:
        payload.pop("secret", None)


@router.post("/s/inbound/doc")
async def inbound(request: Request):
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise ApiError(413, "Слишком большой запрос.")
    if raw:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(422, "Не JSON.") from exc
    else:
        payload = {}
    if not isinstance(payload, dict):
        raise ApiError(422, "Нужен объект JSON.")
    require_secret(request, payload)
    return create_inbound(request.app.state.db, request.app.state.settings, payload)


@router.get("/s/packages")
def packages(
    request: Request,
    status: str | None = None,
    stage: str | None = None,
    limit: int = 50,
    offset: int = 0,
):
    require_secret(request)
    return list_packages(
        request.app.state.db,
        status=status or None,
        stage=stage or None,
        limit=limit,
        offset=offset,
    )


@router.get("/s/packages/{key}")
def package_one(request: Request, key: str):
    require_secret(request)
    with request.app.state.db.tx() as conn:
        return detail(conn, key)


@router.patch("/s/packages/{key}")
async def package_patch(request: Request, key: str):
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise ApiError(413, "Слишком большой запрос.")
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(422, "Не JSON.") from exc
    if not isinstance(payload, dict):
        raise ApiError(422, "Нужен объект JSON.")
    require_secret(request, payload)
    return apply_patch(request.app.state.db, request.app.state.settings, key, payload)


@router.post("/s/packages/{key}/events")
async def package_event(request: Request, key: str):
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise ApiError(413, "Слишком большой запрос.")
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(422, "Не JSON.") from exc
    if not isinstance(payload, dict):
        raise ApiError(422, "Нужен объект JSON.")
    require_secret(request, payload)
    from app.logic import add_note, save_upload
    import base64

    event_type = payload.get("type") or "note"
    attachments = payload.get("attachments") or []
    if attachments:
        # Файл из base64 кладём на диск и пишем событие file, если тип file.
        # Остальные типы сохраняют только имя и url, без скачивания ссылок.
        if event_type == "file" and len(attachments) == 1 and isinstance(attachments[0], dict) and (
            attachments[0].get("content_base64") or attachments[0].get("base64")
        ):
            item = attachments[0]
            raw_b64 = item.get("content_base64") or item.get("base64")
            try:
                blob = base64.b64decode(raw_b64, validate=True)
            except Exception as exc:
                raise ApiError(422, "Не удалось разобрать content_base64.") from exc
            saved = save_upload(
                request.app.state.db,
                key,
                item.get("name") or "file",
                blob,
                item.get("name") or "Файл",
                payload.get("text") or "",
                payload.get("actor") or "",
            )
            return saved
    return add_note(
        request.app.state.db,
        key,
        event_type,
        payload.get("text") or "",
        payload.get("actor") or "",
        payload.get("title") or "",
        {"group": payload.get("group")} if payload.get("group") else None,
        [a for a in attachments if isinstance(a, dict) and not a.get("content_base64") and not a.get("base64")],
    )


def _json_object(raw: bytes) -> dict:
    if len(raw) > MAX_BODY:
        raise ApiError(413, "Слишком большой запрос.")
    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(422, "Не JSON.") from exc
    if not isinstance(payload, dict):
        raise ApiError(422, "Нужен объект JSON.")
    return payload


_HOOK_BODY = 256 * 1024


@router.post("/s/hooks/{channel}")
async def hook_message(request: Request, channel: str):
    from app.messages import accept_inbound

    raw = await request.body()
    if len(raw) > _HOOK_BODY:
        raise ApiError(413, "Слишком большой запрос.")
    payload = _json_object(raw)
    require_secret(request, payload)
    return accept_inbound(request.app.state.db, channel, payload)


@router.get("/s/messages")
def messages_list(
    request: Request,
    channel: str | None = None,
    direction: str | None = None,
    package: str | None = None,
    unbound: int = 0,
    limit: int = 50,
    offset: int = 0,
):
    from app.messages import list_messages

    require_secret(request)
    if unbound not in (0, 1):
        raise ApiError(422, "unbound — 0 или 1.")
    return list_messages(
        request.app.state.db,
        channel=channel or "",
        direction=direction or "",
        package=package or "",
        unbound=bool(unbound),
        limit=limit,
        offset=offset,
    )


@router.get("/s/messages/{message_id}")
def message_one(request: Request, message_id: int):
    from app.messages import get_message

    require_secret(request)
    return get_message(request.app.state.db, message_id)


@router.post("/s/messages/{message_id}/bind")
async def message_bind(request: Request, message_id: int):
    from app.messages import bind_message

    payload = _json_object(await request.body())
    require_secret(request, payload)
    package = payload.get("package")
    if package in (None, ""):
        package = payload.get("number")
    if package in (None, ""):
        package = payload.get("package_id")
    if isinstance(package, bool) or not isinstance(package, (str, int)):
        package = ""
    actor = payload.get("actor") or ""
    if not isinstance(actor, str):
        actor = ""
    return bind_message(request.app.state.db, message_id, str(package), actor)


@router.get("/api/packages/{key}/client-attachments")
def client_attachments_list(request: Request, key: str):
    from app.scans import client_attachments

    return client_attachments(request.app.state.db, key)


@router.get("/api/packages/{key}/client-attachments/{kind}")
def client_attachments_file(request: Request, key: str, kind: str):
    from app.scans import open_client_attachment

    path, name, media = open_client_attachment(request.app.state.db, key, kind)
    return FileResponse(
        path,
        media_type=media,
        filename=name,
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store"},
    )


async def _json(request: Request) -> dict:
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise ApiError(413, "Слишком большой запрос.")
    if raw:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(422, "Не JSON.") from exc
    else:
        payload = {}
    if not isinstance(payload, dict):
        raise ApiError(422, "Нужен объект JSON.")
    require_secret(request, payload)
    return payload


def _pdf_response(blob: bytes):
    from fastapi.responses import Response

    return Response(
        content=blob,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="kartochka-perevozchika.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/s/carriers")
def carriers_list(request: Request, q: str = "", limit: int = 50):
    from app.carriers import list_carriers

    require_secret(request)
    with request.app.state.db.tx() as conn:
        return {"carriers": list_carriers(conn, q, limit)}


@router.post("/s/carriers")
async def carriers_create(request: Request):
    from app.carriers import create_carrier
    from app.domain import now_iso

    payload = await _json(request)
    with request.app.state.db.tx() as conn:
        return create_carrier(conn, payload, now_iso())


@router.get("/s/carriers/{carrier_id}")
def carriers_one(request: Request, carrier_id: int):
    from app.carriers import carrier_detail

    require_secret(request)
    with request.app.state.db.tx() as conn:
        return carrier_detail(conn, carrier_id)


@router.patch("/s/carriers/{carrier_id}")
async def carriers_patch(request: Request, carrier_id: int):
    from app.carriers import update_carrier
    from app.domain import now_iso

    payload = await _json(request)
    with request.app.state.db.tx() as conn:
        return update_carrier(conn, carrier_id, payload, now_iso())


@router.get("/s/carriers/{carrier_id}/vehicles")
def vehicles_list(request: Request, carrier_id: int):
    from app.carriers import carrier_detail

    require_secret(request)
    with request.app.state.db.tx() as conn:
        detail = carrier_detail(conn, carrier_id)
    return {"vehicles": detail["vehicles"]}


@router.post("/s/carriers/{carrier_id}/vehicles")
async def vehicles_create(request: Request, carrier_id: int):
    from app.carriers import create_vehicle
    from app.domain import now_iso

    payload = await _json(request)
    with request.app.state.db.tx() as conn:
        return create_vehicle(conn, carrier_id, payload, now_iso())


@router.patch("/s/carriers/{carrier_id}/vehicles/{vehicle_id}")
async def vehicles_patch(request: Request, carrier_id: int, vehicle_id: int):
    from app.carriers import update_vehicle
    from app.domain import now_iso

    payload = await _json(request)
    with request.app.state.db.tx() as conn:
        return update_vehicle(conn, carrier_id, vehicle_id, payload, now_iso())


@router.get("/s/carriers/{carrier_id}/drivers")
def drivers_list(request: Request, carrier_id: int):
    from app.carriers import carrier_detail

    require_secret(request)
    with request.app.state.db.tx() as conn:
        detail = carrier_detail(conn, carrier_id)
    return {"drivers": detail["drivers"]}


@router.post("/s/carriers/{carrier_id}/drivers")
async def drivers_create(request: Request, carrier_id: int):
    from app.carriers import create_driver
    from app.domain import now_iso

    payload = await _json(request)
    with request.app.state.db.tx() as conn:
        return create_driver(conn, carrier_id, payload, now_iso())


@router.patch("/s/carriers/{carrier_id}/drivers/{driver_id}")
async def drivers_patch(request: Request, carrier_id: int, driver_id: int):
    from app.carriers import update_driver
    from app.domain import now_iso

    payload = await _json(request)
    with request.app.state.db.tx() as conn:
        return update_driver(conn, carrier_id, driver_id, payload, now_iso())


@router.post("/s/carriers/{carrier_id}/files")
async def carriers_file(
    request: Request,
    carrier_id: int,
    kind: str = "doc",
    vehicle_id: int | None = None,
    driver_id: int | None = None,
):
    from app.carriers import save_fleet_file
    from app.domain import now_iso
    from app.scans import MAX_SCAN

    require_secret(request)
    form = await request.form()
    upload = form.get("file")
    if upload is None or not getattr(upload, "filename", ""):
        raise ApiError(422, "Пустой файл.")
    blob = await upload.read()
    if len(blob) > MAX_SCAN:
        raise ApiError(413, "Файл больше 12 МБ.")
    file_kind = str(form.get("kind") or kind or "doc")
    vehicle = form.get("vehicle_id") or vehicle_id
    driver = form.get("driver_id") or driver_id
    with request.app.state.db.tx() as conn:
        return save_fleet_file(
            conn,
            request.app.state.db.data_dir,
            carrier_id,
            file_kind,
            getattr(upload, "filename", "") or "",
            blob,
            now_iso(),
            vehicle_id=int(vehicle) if vehicle else None,
            driver_id=int(driver) if driver else None,
        )


@router.post("/s/packages/{key}/assign")
async def package_assign(request: Request, key: str):
    from app.carriers import assign_package, open_package
    from app.domain import now_iso

    payload = await _json(request)

    def opt(name):
        if name not in payload:
            return None
        value = payload.get(name)
        if value in (None, ""):
            return None
        if isinstance(value, bool) or not str(value).strip().isdigit():
            raise ApiError(422, "Некорректный идентификатор.")
        return int(value)

    with request.app.state.db.tx() as conn:
        package = open_package(conn, key)
        return assign_package(conn, package, opt("carrier_id"), opt("vehicle_id"), opt("driver_id"), now_iso())


@router.post("/s/packages/{key}/kartochka.pdf")
async def package_kartochka(request: Request, key: str):
    from app.carriers import assemble_package, open_package
    from app.domain import now_iso

    raw = await request.body()
    payload = {}
    if raw:
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(422, "Не JSON.") from exc
        if not isinstance(payload, dict):
            raise ApiError(422, "Нужен объект JSON.")
    require_secret(request, payload if raw else None)
    if not raw:
        require_secret(request)
    actor = ""
    if isinstance(payload, dict):
        actor = str(payload.get("actor") or "")
    with request.app.state.db.tx() as conn:
        package = open_package(conn, key)
        saved = assemble_package(
            conn,
            request.app.state.db.data_dir,
            package,
            None,
            now_iso(),
            actor or "CRM",
        )
    return _pdf_response(saved["pdf"])


@router.get("/s/packages/{key}/negotiations")
def negotiations_list(request: Request, key: str):
    from app.carriers import list_negotiations, open_package

    require_secret(request)
    with request.app.state.db.tx() as conn:
        package = open_package(conn, key)
        return {"package_id": package["id"], "number": package["number"], "negotiations": list_negotiations(conn, package["id"])}


@router.post("/s/packages/{key}/negotiations")
async def negotiations_add(request: Request, key: str):
    from app.carriers import add_negotiation, open_package
    from app.domain import now_iso

    payload = await _json(request)
    with request.app.state.db.tx() as conn:
        package = open_package(conn, key)
        item = add_negotiation(conn, package["id"], payload.get("text") or "", payload.get("author") or "", now_iso())
    return item

@router.post("/s/checklists/c1-training")
async def checklist_c1_training(request: Request):
    from app.checklist import c1_training_enabled, seed_c1_training
    from app.domain import now_iso

    payload = await _json(request)
    if not c1_training_enabled():
        raise ApiError(404, "Учебный сид выключен.")
    with request.app.state.db.tx() as conn:
        ids = seed_c1_training(conn, now_iso())
    return {"ok": True, "ids": ids}


@router.get("/s/carriers/{carrier_id}/checklist")
def checklist_get(request: Request, carrier_id: int, vehicle_id: int | None = None, driver_id: int | None = None):
    from app.checklist import card_view, check_fleet_ids

    require_secret(request)
    with request.app.state.db.tx() as conn:
        check_fleet_ids(conn, carrier_id, vehicle_id, driver_id)
        return card_view(conn, carrier_id, vehicle_id=vehicle_id, driver_id=driver_id)


@router.post("/s/carriers/{carrier_id}/checklist/consent")
async def checklist_consent(request: Request, carrier_id: int):
    from app.checklist import set_pd_consent
    from app.domain import now_iso

    payload = await _json(request)
    with request.app.state.db.tx() as conn:
        return set_pd_consent(conn, carrier_id, payload, now_iso())


@router.post("/s/carriers/{carrier_id}/checklist/ati-absent")
async def checklist_ati_absent(request: Request, carrier_id: int):
    # Сервисный шлюз никогда не ставит «кода ATI нет», actor в JSON не решает.
    # Секрет проверяет _json(): без него 401, с секретом 403.
    await _json(request)
    raise ApiError(403, "Отметка «кода ATI нет» ставится только человеком через авторизованный маршрут.")


@router.post("/s/carriers/{carrier_id}/checklist/items/{code}/file")
async def checklist_upload(request: Request, carrier_id: int, code: str, vehicle_id: int | None = None, driver_id: int | None = None):
    from app.checklist import upload_item_file
    from app.domain import now_iso
    from app.scans import MAX_SCAN

    require_secret(request)
    form = await request.form()
    upload = form.get("file")
    if upload is None or not getattr(upload, "filename", ""):
        raise ApiError(422, "Пустой файл.")
    blob = await upload.read()
    if len(blob) > MAX_SCAN:
        raise ApiError(413, "Файл больше 12 МБ.")
    vehicle = form.get("vehicle_id") or vehicle_id
    driver = form.get("driver_id") or driver_id
    with request.app.state.db.tx() as conn:
        return upload_item_file(
            conn,
            request.app.state.db.data_dir,
            carrier_id,
            code,
            getattr(upload, "filename", "") or "",
            blob,
            vehicle_id=int(vehicle) if vehicle else None,
            driver_id=int(driver) if driver else None,
            moment=now_iso(),
        )


@router.patch("/s/carriers/{carrier_id}/checklist/items/{item_id}")
async def checklist_patch(request: Request, carrier_id: int, item_id: int):
    from app.checklist import service_patch_item
    from app.domain import now_iso

    # Шлюз только received/review. green/rejected — всегда 403 (ручные статусы только в /api/...).
    payload = await _json(request)
    with request.app.state.db.tx() as conn:
        return service_patch_item(conn, carrier_id, item_id, payload, moment=now_iso())


_MANUAL_DENIED = "Ручные действия доступны только диспетчеру и админу."


def _origin_of(value: str) -> str:
    """scheme://host[:port] из Origin/Referer. Пусто, если разобрать нельзя (в том числе Origin: null)."""
    try:
        parts = urlsplit((value or "").strip())
    except ValueError:
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}".lower()


def _require_json_csrf(request: Request) -> None:
    """Защита человеческих мутирующих /api/carriers/* от межсайтовых запросов.

    Basic-логин браузер подставляет сам, поэтому нужен признак, что запрос
    сделан скриптом нашего же сайта, а не чужой HTML-формой:
    1) Content-Type: application/json (простая форма такого не шлёт);
    2) Origin (или Referer, если Origin нет) должен совпадать с хостом запроса;
    3) Sec-Fetch-Site: cross-site запрещён;
    4) если есть cookie delo_csrf и заголовок X-CSRF-Token — они должны совпадать.
    API-клиент без Origin с Basic и JSON проходит без лишних заголовков.
    """
    media_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise ApiError(415, "Нужен Content-Type: application/json.")
    if request.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
        raise ApiError(403, "Запрос с другого сайта запрещён.")
    origin_raw = request.headers.get("origin")
    if origin_raw is None:
        referer = request.headers.get("referer")
        origin_raw = referer if referer else None
    if origin_raw is not None:
        origin = _origin_of(origin_raw)
        # Только схема самого запроса и его Host. X-Forwarded-Proto от клиента не доверяем:
        # его может прислать кто угодно и подогнать схему Origin под нужную.
        host = (request.headers.get("host") or request.url.netloc or "").strip().lower()
        expected = f"{request.url.scheme.lower()}://{host}" if host else ""
        if not origin or not expected or origin != expected:
            raise ApiError(403, "Недопустимый Origin.")
    cookie = request.cookies.get("delo_csrf")
    header_token = request.headers.get("x-csrf-token")
    if cookie and header_token is not None and not _eq(header_token, cookie):
        raise ApiError(403, "Недопустимый CSRF-токен.")


def require_human_user(request: Request, *, manual: bool = False) -> dict:
    """Человеческий вход через app/auth.py (Basic). Секрет шлюза его не заменяет.

    Нет пользователя и нет секрета — 401. Есть валидный X-Inbound-Secret, но нет
    человека — 403. manual=True: только admin или dispatcher.
    """
    from app.auth import authenticate
    from app.checklist import HUMAN_ROLES

    user = getattr(request.state, "user", None)
    if not user:
        header = request.headers.get("authorization", "")
        if header:
            user = authenticate(request.app.state.db, request.app.state.settings, header)
    if not user:
        if inbound_ok(request):
            raise ApiError(403, "Секрет шлюза не заменяет вход человека.")
        raise ApiError(401, "Нужен вход.")
    if manual and (user.get("role_code") or "").strip().lower() not in HUMAN_ROLES:
        raise ApiError(403, _MANUAL_DENIED)
    return user


@router.get("/api/carriers/{carrier_id}/checklist")
def human_checklist_get(request: Request, carrier_id: int, vehicle_id: int | None = None, driver_id: int | None = None):
    from app.checklist import card_view, check_fleet_ids, require_carrier_access

    user = require_human_user(request)
    with request.app.state.db.tx() as conn:
        require_carrier_access(conn, user, carrier_id, need_pd=True)
        check_fleet_ids(conn, carrier_id, vehicle_id, driver_id)
        return card_view(conn, carrier_id, vehicle_id=vehicle_id, driver_id=driver_id)


@router.patch("/api/carriers/{carrier_id}/checklist/items/{item_id}")
async def human_checklist_patch(request: Request, carrier_id: int, item_id: int):
    from app.checklist import patch_item, require_carrier_access
    from app.domain import now_iso

    user = require_human_user(request, manual=True)
    _require_json_csrf(request)
    payload = _json_object(await request.body())
    with request.app.state.db.tx() as conn:
        require_carrier_access(conn, user, carrier_id, need_pd=True)
        # actor из JSON игнорируется: актор строится из user.
        return patch_item(conn, carrier_id, item_id, payload, request_user=user, moment=now_iso())


@router.post("/api/carriers/{carrier_id}/checklist/ati-absent")
async def human_checklist_ati_absent(request: Request, carrier_id: int):
    from app.checklist import require_carrier_access, set_ati_absent
    from app.domain import now_iso

    user = require_human_user(request, manual=True)
    _require_json_csrf(request)
    payload = _json_object(await request.body())
    with request.app.state.db.tx() as conn:
        require_carrier_access(conn, user, carrier_id, need_pd=True)
        return set_ati_absent(conn, carrier_id, payload, request_user=user, moment=now_iso())


@router.get("/api/carriers/{carrier_id}/checklist/files/{file_id}")
def human_checklist_file(request: Request, carrier_id: int, file_id: int):
    from app.carriers import fleet_file_carrier_id, fleet_file_from_row
    from app.checklist import require_carrier_access, require_passport_file_readable

    user = require_human_user(request)
    db = request.app.state.db
    with db.tx() as conn:
        require_carrier_access(conn, user, carrier_id, need_pd=True)
        row = conn.execute("SELECT * FROM fleet_files WHERE id = ?", (file_id,)).fetchone()
        if row is None:
            raise ApiError(404, "Файл не найден.")
        file_row = dict(row)
        owner = fleet_file_carrier_id(conn, file_row)
        if owner is None or owner != carrier_id:
            raise ApiError(403, "Файл принадлежит другому перевозчику.")
        # Паспорт без действующего индивидуального согласия владельца файла (ADR-E §2.4) — 403.
        require_passport_file_readable(conn, file_row)
        # Путь строим из той же строки, которую проверили: без повторного SELECT по file_id.
        path, name, media = fleet_file_from_row(db.data_dir, file_row)
    return FileResponse(
        path,
        media_type=media,
        filename=name,
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store"},
    )


# --- /s/driver/* — контракт driver-api-v1 (N2-2, W2) -------------------------
# Заглушки за фиче-флагами. Реальная запись в карточки — W3 (N3-2).
# Порядок проверок: X-Inbound-Secret → DRIVER_API_V1_ENABLED → JSON/поля →
# live gate → бизнес-гейты (BLOCKER 1 → apply_to_driver → Idempotency-Key).
# Ручные статусы C1 сервису недоступны всегда.

_DRIVER_CONTRACT = "driver-api-v1"
_DRIVER_KEY_MIN = 8
_DRIVER_KEY_MAX = 128
_LIVE_USER_THRESHOLD = 900000000000
_DRIVER_MANUAL_STATUSES = {"green", "rejected"}
# Строго ASCII-цифры: \d пропускает Unicode-цифры (٣, ١), поэтому только [0-9].
_DRIVER_USER_ID_RE = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)
_DRIVER_USER_ID_MAX = 9999999999999999999


def _driver_error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, "message": message}, status_code=status)


def _driver_unauthorized() -> JSONResponse:
    return _driver_error(401, "unauthorized", "Требуется действующий сервисный секрет.")


def _require_driver_secret(request: Request) -> JSONResponse | None:
    """Строгий сервисный секрет только для /s/driver/*.

    Пустой или короткий INBOUND_SECRET на сервере — тоже 401, а не 503:
    состояние конфигурации и имя флага не раскрываются до аутентификации.
    Старые /s/* сохраняют прежнее поведение (503 «Шлюз не настроен»).
    """
    settings = request.app.state.settings
    secret = settings.inbound_secret.encode("utf-8")
    header = request.headers.get("x-inbound-secret", "")
    if len(secret) < MIN_SECRET or not header:
        return _driver_unauthorized()
    if not hmac.compare_digest(header.encode("utf-8"), secret):
        return _driver_unauthorized()
    return None


def _driver_disabled(request: Request) -> JSONResponse | None:
    if request.app.state.settings.driver_api_v1_enabled:
        return None
    return _driver_error(
        503,
        "driver_api_disabled",
        "Контракт /s/driver/* выключен (DRIVER_API_V1_ENABLED=0).",
    )


def _driver_user_id_from_query(raw: str | None) -> int | None:
    """max_user_id из query: строго 1–19 ASCII-цифр, без знака и пробелов."""
    if not isinstance(raw, str):
        return None
    if _DRIVER_USER_ID_RE.fullmatch(raw) is None:
        return None
    return int(raw)


def _driver_user_id_from_body(value) -> int | None:
    """max_user_id из JSON: строго int (не bool/str/float), > 0, до 19 цифр."""
    if type(value) is not int:
        return None
    if value <= 0 or value > _DRIVER_USER_ID_MAX:
        return None
    return value


async def _driver_json(request: Request) -> dict | JSONResponse:
    """Тело POST /s/driver/*: только JSON-объект, иначе 422 invalid_json."""
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return _driver_error(413, "payload_too_large", "Тело запроса больше 12 МБ.")
    if not raw:
        return _driver_error(422, "invalid_json", "Тело запроса пустое: нужен JSON-объект.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    # ValueError покрывает и json.JSONDecodeError, и лимит int (число > 4300 цифр);
    # такой запрос — невалидный JSON, а не 500.
    except (ValueError, UnicodeDecodeError):
        return _driver_error(422, "invalid_json", "Тело запроса — битый JSON или число вне допустимого диапазона.")
    if not isinstance(payload, dict):
        return _driver_error(422, "invalid_json", "Тело запроса должно быть JSON-объектом.")
    return payload


def _driver_live_blocked(request: Request, user_id: int) -> JSONResponse | None:
    """Живой пользователь MAX (< 900000000000) без двух включённых флагов — 403.

    Нужны оба рубильника: контрактный DRIVER_API_LIVE_USERS_ENABLED и глобальный
    LIVE_MAX_USERS_ENABLED (если он задан). Любое иное значение глобального
    рубильника блокирует живых пользователей даже при DRIVER_API_LIVE_USERS_ENABLED=1.
    """
    settings = request.app.state.settings
    if user_id >= _LIVE_USER_THRESHOLD:
        return None
    if settings.driver_api_live_users_enabled and settings.live_max_users_enabled:
        return None
    return _driver_error(
        403,
        "live_user_blocked",
        "Живые max_user_id (< 900000000000) запрещены "
        "(нужны DRIVER_API_LIVE_USERS_ENABLED=1 и LIVE_MAX_USERS_ENABLED=1).",
    )


def _driver_idempotency_error(request: Request) -> JSONResponse | None:
    """Idempotency-Key: 8–128 печатных ASCII без пробелов."""
    key = request.headers.get("idempotency-key", "")
    if _DRIVER_KEY_MIN <= len(key) <= _DRIVER_KEY_MAX and all(33 <= ord(ch) <= 126 for ch in key):
        return None
    return _driver_error(
        422,
        "invalid_idempotency_key",
        "Нужен заголовок Idempotency-Key: 8–128 печатных ASCII-символов.",
    )


def _driver_idempotency_conflict(request: Request, route: str, payload: dict) -> JSONResponse | None:
    """409, если ключ уже использован с другим телом или для другого маршрута.

    Проверка идёт до валидации полей нового тела: иначе изменённый запрос с уже
    использованным ключом отвечал бы 422 вместо 409. Авторитетная проверка
    повторяется внутри транзакции в ``app/driver_api.py``.
    """
    from app.driver_api import idempotency_conflict

    key = request.headers.get("idempotency-key", "")
    row = request.app.state.db.one(
        "SELECT route, request_hash FROM driver_idempotency WHERE key = ?", (key,)
    )
    if idempotency_conflict(row, route, payload):
        return _driver_error(
            409,
            "idempotency_conflict",
            "Idempotency-Key уже использован с другим запросом.",
        )
    return None


def _driver_manual_status_error(payload: dict) -> JSONResponse | None:
    """BLOCKER 1: сервис никогда не ставит green/rejected/«кода ATI нет»."""
    if isinstance(payload.get("status"), str) and payload["status"] in _DRIVER_MANUAL_STATUSES:
        return _driver_error(
            403,
            "manual_status_forbidden",
            "Статусы green/rejected ставит только человек в /api/*, не сервис.",
        )
    if "ati_absent" in payload:
        return _driver_error(
            403,
            "ati_absent_forbidden",
            "Отметку «кода ATI нет» ставит только человек в /api/*, не сервис.",
        )
    return None


def _driver_apply_to_driver_error(payload: dict) -> JSONResponse | None:
    """Тиражирование согласия/допуска с одного субъекта ПДн на другого запрещено."""
    if "apply_to_driver" in payload:
        return _driver_error(
            422,
            "apply_to_driver_forbidden",
            "apply_to_driver запрещён на всех POST /s/driver/*: согласие даёт только сам субъект ПДн.",
        )
    return None


def _driver_run(request: Request, route: str, handler, payload: dict, **context) -> JSONResponse:
    """Выполнить бизнес-логику под BEGIN IMMEDIATE и вернуть единый JSON."""
    from app.domain import now_iso
    from app.driver_api import DriverApiError

    key = request.headers.get("idempotency-key", "")
    try:
        with request.app.state.db.tx() as conn:
            body = handler(conn, payload, key, now_iso(), **context)
    except DriverApiError as exc:
        return _driver_error(exc.status, exc.code, exc.message)
    return JSONResponse(body, status_code=200)


@router.get("/s/driver/health")
def driver_health(request: Request):
    unauthorized = _require_driver_secret(request)
    if unauthorized is not None:
        return unauthorized
    disabled = _driver_disabled(request)
    if disabled is not None:
        return disabled
    from app.checklist import pd_consent_blank_approved

    settings = request.app.state.settings
    return {
        "ok": True,
        "contract": _DRIVER_CONTRACT,
        "enabled": True,
        "live_users_enabled": (
            settings.driver_api_live_users_enabled and settings.live_max_users_enabled
        ),
        "pd_consent_blank_approved": pd_consent_blank_approved(),
        "stub": False,
    }


@router.get("/s/driver/status")
def driver_status(request: Request, max_user_id: str | None = None):
    unauthorized = _require_driver_secret(request)
    if unauthorized is not None:
        return unauthorized
    disabled = _driver_disabled(request)
    if disabled is not None:
        return disabled
    user_id = _driver_user_id_from_query(max_user_id)
    if user_id is None:
        return _driver_error(
            422,
            "invalid_max_user_id",
            "max_user_id — целое число из 1–19 десятичных цифр, больше нуля.",
        )
    blocked = _driver_live_blocked(request, user_id)
    if blocked is not None:
        return blocked
    from app.domain import now_iso
    from app.driver_api import DriverApiError, status as driver_status_view

    try:
        with request.app.state.db.tx() as conn:
            body = driver_status_view(conn, user_id, now_iso())
    except DriverApiError as exc:
        return _driver_error(exc.status, exc.code, exc.message)
    return JSONResponse(body, status_code=200)


async def _driver_post_check(request: Request, route: str) -> tuple[dict, JSONResponse | None]:
    """Единый порядок проверок POST /s/driver/*.

    Секрет → флаг → JSON → BLOCKER 1 (manual_status/ati_absent) → live gate (если
    max_user_id валиден) → 409 idempotency_conflict → 422 валидация
    (max_user_id, apply_to_driver, формат Idempotency-Key). Использованный ключ
    с другим телом важнее ошибок полей нового тела. Любая ошибка — JSONResponse.
    """
    unauthorized = _require_driver_secret(request)
    if unauthorized is not None:
        return {}, unauthorized
    disabled = _driver_disabled(request)
    if disabled is not None:
        return {}, disabled
    payload = await _driver_json(request)
    if isinstance(payload, JSONResponse):
        return {}, payload
    # BLOCKER 1 — до live-гейта и валидации: сервис не ставит ручные статусы.
    denied = _driver_manual_status_error(payload)
    if denied is not None:
        return {}, denied
    user_id = _driver_user_id_from_body(payload.get("max_user_id"))
    if user_id is not None:
        blocked = _driver_live_blocked(request, user_id)
        if blocked is not None:
            return {}, blocked
    key_error = _driver_idempotency_error(request)
    if key_error is None:
        conflict = _driver_idempotency_conflict(request, route, payload)
        if conflict is not None:
            return {}, conflict
    if user_id is None:
        return {}, _driver_error(
            422,
            "invalid_max_user_id",
            "max_user_id — целое число больше нуля (str/bool/float и мусор не принимаются).",
        )
    forbidden = _driver_apply_to_driver_error(payload)
    if forbidden is not None:
        return {}, forbidden
    if key_error is not None:
        return {}, key_error
    return payload, None


@router.post("/s/driver/bind")
async def driver_bind(request: Request):
    payload, error = await _driver_post_check(request, "/s/driver/bind")
    if error is not None:
        return error
    from app.driver_api import bind

    return _driver_run(
        request,
        "/s/driver/bind",
        bind,
        payload,
        invite_proof=request.headers.get("x-invite-proof", ""),
        invite_signing_secret=request.app.state.settings.driver_invite_signing_secret,
    )


@router.post("/s/driver/consent")
async def driver_consent(request: Request):
    payload, error = await _driver_post_check(request, "/s/driver/consent")
    if error is not None:
        return error
    # Согласие только личное. Растиражировать его с перевозчика запрещено (ADR-E §2.4).
    from app.driver_api import consent

    return _driver_run(request, "/s/driver/consent", consent, payload)


@router.post("/s/driver/documents")
async def driver_documents(request: Request):
    payload, error = await _driver_post_check(request, "/s/driver/documents")
    if error is not None:
        return error
    from app.driver_api import documents

    return _driver_run(request, "/s/driver/documents", documents, payload)


# --- /api/bridge/v1/* — тонкий мост ramos ↔ delo-crm (ADR-E §2.2, N3-5) -------
# Собственная аутентификация: подписанный контекст человеческой сессии диспетчера.
# Сервисный секрет /s/* и поле actor здесь не действуют.
router.include_router(bridge_router)

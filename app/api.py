"""Шлюз /s/*. Секрет как inbox_site_secret у AlpStream, только для этого входа."""

from __future__ import annotations

import hmac
import json
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

from app.logic import ApiError, apply_patch, create_inbound, detail, list_packages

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

"""Экраны списка, воронки, карточки и ленты. Почту наружу не шлёт."""

from __future__ import annotations

import hmac
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app.domain import (
    BUCKETS,
    DOC_CLASS,
    FEED_CAP,
    FEED_FILTERS,
    KANBAN,
    KANBAN_CAP,
    LIST_PAGE_SIZE,
    STAGES,
    STATUSES,
    TASK_CAP,
    fmt_dt,
    now_iso,
)
from app.auth import role_label
from app.checklist import (  # noqa: F401  (HUMAN_ROLES: реэкспорт для старых импортов)
    HUMAN_ROLES,
    can_access_carrier,
    require_carrier_access,
    require_package_access,
)
from app.logic import (
    ApiError,
    add_note,
    add_task,
    apply_patch,
    file_path,
    move_task,
    package_stats,
    save_upload,
    view_event,
    view_package_row,
)
from app.messengers import mode_note
from app.parties import (
    KIND_LABEL,
    MS_LABEL,
    TG_ACTOR,
    load_party,
    party_deals,
    party_messages,
    public_party,
    recheck_party,
    record_outbound,
    telegram_signature,
    whatsapp_href,
)
from app.scans import MAX_SCAN, driver_scan_view, org_card_brief, resolve_under_files, save_party_scan, scan_file

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))


def stage_href(stage: str, status: str, page: int = 1) -> str:
    params = {}
    if stage:
        params["stage"] = stage
    if status:
        params["status"] = status
    if page > 1:
        params["page"] = str(page)
    return "/?" + urlencode(params) if params else "/"


def _page_num(raw: str) -> int:
    if not raw or not str(raw).isdigit():
        return 1
    page = int(raw)
    if page < 1:
        return 1
    if page > 10000:
        return 10000
    return page


templates.env.globals["stage_href"] = stage_href

ERRS = {
    "csrf": "Сессия формы устарела. Обновите страницу и повторите.",
    "otkaz": "Для отказа нужен комментарий.",
    "status": "Неизвестный статус.",
    "stage": "Неизвестная стадия.",
    "file": "Не удалось принять файл.",
    "empty": "Пустая заметка.",
    "task": "Не удалось записать задачу.",
    "fields": "Проверьте поля формы.",
    "confirm": "Отправка только после подтверждения. Сообщение не ушло.",
    "write": "Не удалось записать сообщение.",
    "party": "Карточка не найдена.",
    "scan": "Не удалось принять скан. Нужен PDF, JPG или PNG до 12 МБ, и только на карточке водителя.",
    "role": "Этой роли действие недоступно.",
    "carrier": "Проверьте карточку перевозчика.",
    "haul": "Не удалось записать связку. Проверьте перевозчика, ТС и водителя.",
    "gap": "Сначала выберите перевозчика, ТС и водителя.",
    "package": "Заявка не найдена. Укажите номер, например Д-2026-0001.",
    "message": "Сообщение не найдено.",
    "gps": "Не удалось записать GPS.",
    "gps_channel": "Канал инструкции: MAX, Telegram или почта водителя.",
    "gps_email": "В карточке водителя нет почты. Черновик на почту не записан.",
    "gps_driver": "На сделке нет водителя. Инструкцию отправить некуда.",
}

WROTE = {
    "local": "Текст записан в CRM от имени «Ассистент Андрея». В Telegram он не уходил: это заглушка.",
    "not_sent": "Наружу ничего не ушло. Черновик лежит в этой карточке.",
    "checked": "Отметки мессенджеров обновлены.",
    "scan": "Скан записан на диск CRM. В заявку он сам не подставляется.",
    "assigned": "Связка записана. Наружу ничего не ушло.",
    "assembled": "Карточка перевозчика собрана в пакете. Письмо и MAX не отправлялись.",
    "saved": "Сохранено.",
    "nego": "Заметка переговоров записана.",
    "bound": "Сообщение привязано к заявке. Наружу ничего не ушло.",
    "gps_invited": "Инструкция записана черновиком. В MAX, Telegram и на почту ничего не ушло. Статус GPS: приглашён.",
    "gps_track": "Заглушка ATI: users_activity и map_route не вызывались. Последней точки нет.",
}


def _eq(left: str, right: str) -> bool:
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def check_csrf(request: Request, got) -> None:
    expected = getattr(request.state, "csrf", "")
    if not got or not expected or not _eq(str(got), expected):
        raise ApiError(403, "csrf")


def latest_id(db) -> int | None:
    row = db.one("SELECT id FROM packages ORDER BY updated_at DESC, id DESC LIMIT 1")
    return int(row["id"]) if row else None


def actor_name(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if user:
        return user["display_name"]
    return request.app.state.settings.display_name


def grants(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if user is None:
        # AUTH_MODE=off — локальный режим. proxy без личности не передаёт роль: прав на запись нет.
        if request.app.state.settings.auth_mode == "proxy":
            return {"can_write": False, "can_admin": False}
        return {"can_write": True, "can_admin": True}
    role = user.get("role_code") or ""
    return {"can_write": role in {"admin", "dispatcher"}, "can_admin": role == "admin"}


def require_writer(request: Request) -> None:
    if not grants(request)["can_write"]:
        raise ApiError(403, "role")


def require_admin(request: Request) -> None:
    if not grants(request)["can_admin"]:
        raise ApiError(403, "role")


def _proxy_without_user(request: Request) -> bool:
    """AUTH_MODE=proxy не передаёт личность и роль: без Basic-логина ACL не проверить."""
    return (
        getattr(request.state, "user", None) is None
        and request.app.state.settings.auth_mode == "proxy"
    )


def check_carrier_acl(request: Request, conn, carrier_id: int, *, need_pd: bool = True) -> None:
    """ACL перевозчика внутри транзакции записи. Без пользователя: off — локальный режим, proxy — 401."""
    if _proxy_without_user(request):
        raise ApiError(401, "Нужен вход под своей учётной записью.")
    require_carrier_access(conn, getattr(request.state, "user", None), int(carrier_id), need_pd=need_pd)


def check_package_acl(request: Request, conn, package_id: int) -> None:
    """Диспетчер меняет только свою заявку (dispatcher_login). proxy без личности — 401."""
    if _proxy_without_user(request):
        raise ApiError(401, "Нужен вход под своей учётной записью.")
    require_package_access(conn, getattr(request.state, "user", None), int(package_id))


def base_ctx(request: Request, active: str, current_id: int | None = None) -> dict:
    db = request.app.state.db
    if current_id is None:
        current_id = latest_id(db)
    user = getattr(request.state, "user", None)
    if user:
        who = f"{user['display_name']} · {role_label(user['role_code'])}"
    else:
        who = request.app.state.settings.display_name
    access = grants(request)
    return {
        "request": request,
        "active": active,
        "who": who,
        "csrf": request.state.csrf,
        "current_id": current_id,
        "can_write": access["can_write"],
        "can_admin": access["can_admin"],
        "err": ERRS.get(request.query_params.get("err", ""), ""),
        "note": WROTE.get(request.query_params.get("note", ""), ""),
        "stages": STAGES,
        "statuses": STATUSES,
    }


PACKAGE_FROM = """
    FROM packages p
    LEFT JOIN parties c ON c.id = p.client_id AND c.kind = 'client'
    LEFT JOIN clients cl ON cl.id = p.client_id
    LEFT JOIN parties ca ON ca.id = p.carrier_party_id
    LEFT JOIN parties dr ON dr.id = p.driver_party_id
"""

PACKAGE_SELECT = f"""
    SELECT p.*,
           COALESCE(c.name, cl.name, '') AS client_name,
           COALESCE(c.contact_name, cl.contact_name, '') AS client_contact,
           COALESCE(c.email, cl.email, '') AS client_email,
           COALESCE(c.phone, cl.phone, '') AS client_phone,
           COALESCE(c.note, cl.note, '') AS client_note,
           COALESCE(c.inn, '') AS client_inn,
           COALESCE(c.company, '') AS client_company,
           c.id AS client_party_id,
           ca.phone AS carrier_phone,
           ca.inn AS carrier_inn,
           ca.company AS carrier_company,
           dr.phone AS driver_phone,
           dr.email AS driver_email,
           COALESCE(dr.license_no, '') AS license_no,
           COALESCE(dr.passport_no, '') AS passport_no
    {PACKAGE_FROM}
"""


def _rows(db, stage: str = "", status: str = "", limit: int = LIST_PAGE_SIZE, offset: int = 0) -> tuple[list[dict], int]:
    where = []
    args: list = []
    if stage:
        where.append("p.stage = ?")
        args.append(stage)
    if status:
        where.append("p.status = ?")
        args.append(status)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total = db.one(f"SELECT COUNT(*) AS n FROM packages p{clause}", tuple(args))["n"]
    raw = db.q(
        PACKAGE_SELECT + clause + " ORDER BY p.updated_at DESC, p.id DESC LIMIT ? OFFSET ?",
        tuple(args) + (int(limit), int(offset)),
    )
    return [view_package_row(row) for row in raw], int(total)


def _one(db, key: str) -> dict:
    rows = db.q(
        PACKAGE_SELECT + " WHERE p.id = ? OR p.number = ?",
        (int(key) if str(key).isdigit() else -1, str(key)),
    )
    if not rows:
        raise ApiError(404, "Пакет не найден.")
    return view_package_row(rows[0])


def _events(db, package_id: int, limit: int = FEED_CAP) -> tuple[list[dict], int]:
    total = db.one("SELECT COUNT(*) AS n FROM events WHERE package_id = ?", (package_id,))["n"]
    rows = db.q(
        """
        SELECT * FROM (
            SELECT * FROM events WHERE package_id = ? ORDER BY id DESC LIMIT ?
        ) ORDER BY created_at, id
        """,
        (package_id, limit),
    )
    return [view_event(row) for row in rows], int(total)


def _docs(db, package_id: int) -> list[dict]:
    rows = db.q("SELECT * FROM documents WHERE package_id = ? ORDER BY id", (package_id,))
    for row in rows:
        row["css"] = DOC_CLASS.get(row["state_label"], "st-podtverzhden")
    return rows


def _tasks(db) -> list[dict]:
    rows = db.q(
        """
        SELECT t.*, p.number, p.stage
        FROM tasks t
        JOIN packages p ON p.id = t.package_id
        ORDER BY t.id DESC
        LIMIT ?
        """,
        (TASK_CAP,),
    )
    rows.sort(key=lambda row: row["id"])
    for row in rows:
        row["stage_class"] = f"st-{row['stage']}"
        row["when"] = row["due_label"]
    return rows


def _redirect(path: str, err: str | None = None, note: str | None = None) -> RedirectResponse:
    extra = []
    if err:
        extra.append(f"err={err}")
    if note:
        extra.append(f"note={note}")
    base, mark, frag = path.partition("#")
    if extra:
        join = "&" if "?" in base else "?"
        base = f"{base}{join}" + "&".join(extra)
    if mark:
        base = f"{base}#{frag}"
    return RedirectResponse(base, status_code=303)


def _safe_back(raw: str, fallback: str) -> str:
    if not raw or not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return fallback
    if not (raw.startswith("/messages") or raw.startswith("/packages/")):
        return fallback
    return raw


def messages_href(channel: str = "", direction: str = "", package: str = "", unbound: bool = False) -> str:
    params = {}
    if channel:
        params["channel"] = channel
    if direction:
        params["direction"] = direction
    if package and not unbound:
        params["package"] = package
    if unbound:
        params["unbound"] = "1"
    return "/messages?" + urlencode(params) if params else "/messages"


@router.get("/")
def page_list(request: Request):
    db = request.app.state.db
    stage = request.query_params.get("stage", "")
    status = request.query_params.get("status", "")
    page = _page_num(request.query_params.get("page", ""))
    offset = (page - 1) * LIST_PAGE_SIZE
    rows, total = _rows(db, stage=stage, status=status, limit=LIST_PAGE_SIZE, offset=offset)
    pages = max(1, (total + LIST_PAGE_SIZE - 1) // LIST_PAGE_SIZE)
    if page > pages:
        page = pages
        offset = (page - 1) * LIST_PAGE_SIZE
        rows, total = _rows(db, stage=stage, status=status, limit=LIST_PAGE_SIZE, offset=offset)
    stats = package_stats(db)
    ctx = base_ctx(request, "list")
    ctx.update({
        "rows": rows,
        "all_count": stats["all_count"],
        "counts": stats["counts"],
        "kpis": stats["kpis"],
        "stage": stage,
        "status": status,
        "today": fmt_dt(now_iso())[:5],
        "pager": {
            "page": page,
            "pages": pages,
            "start": offset + 1 if rows else 0,
            "stop": offset + len(rows),
            "total": total,
            "prev": stage_href(stage, status, page - 1) if page > 1 else "",
            "next": stage_href(stage, status, page + 1) if page < pages else "",
        },
    })
    return templates.TemplateResponse(request, "list.html", ctx)


@router.get("/kanban")
def page_kanban(request: Request):
    db = request.app.state.db
    rows, board_total = _rows(db, limit=KANBAN_CAP, offset=0)
    columns = []
    for column in KANBAN:
        cards = [row for row in rows if row["stage"] in column["stages"]]
        cards.sort(key=lambda row: (row["kanban_pos"], row["id"]))
        columns.append({**column, "cards": cards, "count": len(cards)})
    refused = [row for row in rows if row["stage"] == "otkaz" or row["status"] == "otkaz"]
    tasks = _tasks(db)
    buckets = []
    for bucket in BUCKETS:
        items = [task for task in tasks if task["bucket"] == bucket["code"]]
        buckets.append({**bucket, "tasks": items, "count": len(items)})
    ctx = base_ctx(request, "kanban")
    ctx.update({
        "columns": columns,
        "refused": refused,
        "buckets": buckets,
        "bucket_defs": BUCKETS,
        "packages": rows,
        "today": fmt_dt(now_iso())[:5],
        "board_truncated": board_total > len(rows),
        "board_total": board_total,
        "board_cap": KANBAN_CAP,
    })
    return templates.TemplateResponse(request, "kanban.html", ctx)


@router.get("/packages")
def page_empty(request: Request):
    ctx = base_ctx(request, "card", current_id=None)
    return templates.TemplateResponse(request, "missing.html", ctx)


def _driver_pd_allowed(request: Request, conn, package: dict) -> bool:
    """Можно ли показывать на экране сделки водителей и их персональные данные.

    Без пользователя: off — да (локальный режим), proxy — нет. admin — да. Диспетчер — если ему
    доступен перевозчик заявки (с ПД). Оператор и прочие роли — нет.
    """
    user = getattr(request.state, "user", None)
    if user is None:
        return not _proxy_without_user(request)
    role = (user.get("role_code") or "").strip().lower()
    if role == "admin":
        return True
    if role != "dispatcher":
        return False
    if not package.get("carrier_id"):
        return True
    return can_access_carrier(conn, user, int(package["carrier_id"]), need_pd=True)


_DRIVER_PD_FIELDS = ("driver_name", "driver_phone", "driver_email", "driver_channel", "license_no", "passport_no")


@router.get("/packages/{key}")
def page_card(request: Request, key: str):
    db = request.app.state.db
    try:
        package = _one(db, key)
    except ApiError:
        ctx = base_ctx(request, "card")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    user = getattr(request.state, "user", None)
    with db.tx() as conn:
        if user is not None:
            try:
                require_package_access(conn, user, int(package["id"]))
            except ApiError:
                return PlainTextResponse("Нет доступа к заявке другого диспетчера.", status_code=403)
        pd_ok = _driver_pd_allowed(request, conn, package)
    events, event_count = _events(db, package["id"])
    ctx = base_ctx(request, "card", current_id=package["id"])
    haul = _haul(request, package)
    linked = _linked(request, package)
    shown = package
    scans = driver_scan_view(db, package.get("driver_party_id"))
    if not pd_ok:
        # Оператор, proxy без личности и диспетчер без доступа к перевозчику: водителей, ссылку и сканы не видно.
        shown = {**package, **{field: "" for field in _DRIVER_PD_FIELDS}, "driver_party_id": None}
        haul = {**haul, "drivers": [], "driver": None, "same_person": False}
        if isinstance(haul.get("carrier"), dict):
            haul["carrier"] = {**haul["carrier"], "drivers": []}
        linked = [item for item in linked if item.get("label") not in {"Паспорт", "ВУ"}]
        scans = []
    ctx.update({
        "p": shown,
        "events": events[-8:],
        "event_count": event_count,
        "docs": _docs(db, package["id"]),
        "driver_scans": scans,
        "org_card": org_card_brief(db, package["id"]),
        "haul": haul,
        "tracks": _tracks(request, package),
        "linked": linked,
        "deal_tab": "card",
        "message_count": _message_count(db, package["id"]),
        "gps": _gps_package(request, package),
    })
    return templates.TemplateResponse(request, "card.html", ctx)


def _gps_package(request: Request, package: dict) -> dict:
    from app.gps import panel_package

    user = getattr(request.state, "user", None)
    return panel_package(request.app.state.db, user, package)


def _haul(request: Request, package: dict) -> dict:
    from app.carriers import haul_view

    return haul_view(
        request.app.state.db,
        package,
        request.query_params.get("haul", ""),
        request.query_params.get("client", ""),
    )


def _linked(request: Request, package: dict) -> list:
    from app.carriers import package_linked_files

    with request.app.state.db.tx() as conn:
        return package_linked_files(conn, package)


def _tracks(request: Request, package: dict) -> dict:
    from app.tracks import track_view

    return track_view(request.app.state.db, package)


@router.get("/packages/{key}/feed")
def page_feed(request: Request, key: str):
    db = request.app.state.db
    try:
        package = _one(db, key)
    except ApiError:
        ctx = base_ctx(request, "feed")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    kind = request.query_params.get("kind", "all") or "all"
    events, event_total = _events(db, package["id"])
    counts = Counter(event["group"] for event in events)
    if kind == "agent":
        visible = [event for event in events if event["group"] in {"agent", "yes"}]
    elif kind == "all":
        visible = events
    else:
        visible = [event for event in events if event["group"] == kind]
    filters = []
    for item in FEED_FILTERS:
        code = item["code"]
        if code == "file" and counts.get("file", 0) == 0 and kind != "file":
            continue
        if code == "all":
            count = len(events)
        elif code == "agent":
            count = counts.get("agent", 0) + counts.get("yes", 0)
        else:
            count = counts.get(code, 0)
        filters.append({**item, "count": count, "on": kind == code})
    ctx = base_ctx(request, "feed", current_id=package["id"])
    ctx.update({
        "p": package,
        "events": visible,
        "filters": filters,
        "kind": kind,
        "feed_truncated": event_total > len(events),
        "feed_cap": FEED_CAP,
    })
    return templates.TemplateResponse(request, "feed.html", ctx)


def _message_count(db, package_id: int) -> int:
    from app.messages import count_for_package

    return count_for_package(db, package_id)


def _chip(code: str, label: str, css: str, count: int, on: bool, href: str) -> dict:
    return {"code": code, "label": label, "class": css, "count": count, "on": on, "href": href}


@router.get("/messages")
def page_messages(request: Request):
    from app.domain import MESSAGE_CHANNELS, MESSAGE_DIRECTIONS
    from app.messages import feed_state

    db = request.app.state.db
    channel = request.query_params.get("channel", "")
    direction = request.query_params.get("direction", "")
    package = request.query_params.get("package", "")
    unbound = request.query_params.get("unbound", "") == "1"
    state = feed_state(db, channel, direction, package, unbound)
    channel_filters = [
        _chip(
            "",
            "Все каналы",
            "f-all",
            state["channel_counts"]["all"],
            state["channel"] == "",
            messages_href("", state["direction"], state["package_query"], state["unbound"]),
        )
    ]
    for item in MESSAGE_CHANNELS:
        code = item["code"]
        channel_filters.append(_chip(
            code,
            item["label"],
            item["class"],
            state["channel_counts"][code],
            state["channel"] == code,
            messages_href(code, state["direction"], state["package_query"], state["unbound"]),
        ))
    direction_filters = [
        _chip(
            "",
            "Все",
            "f-all",
            state["direction_counts"]["all"],
            state["direction"] == "",
            messages_href(state["channel"], "", state["package_query"], state["unbound"]),
        )
    ]
    for item in MESSAGE_DIRECTIONS:
        code = item["code"]
        direction_filters.append(_chip(
            code,
            item["label"],
            item["class"],
            state["direction_counts"][code],
            state["direction"] == code,
            messages_href(state["channel"], code, state["package_query"], state["unbound"]),
        ))
    loose_on = state["unbound"]
    ctx = base_ctx(request, "messages")
    ctx.update({
        "messages": state["messages"],
        "total": state["total"],
        "truncated": state["truncated"],
        "cap": state["cap"],
        "channel_filters": channel_filters,
        "direction_filters": direction_filters,
        "package_query": state["package_query"],
        "channel": state["channel"],
        "direction": state["direction"],
        "unbound": loose_on,
        "loose_href": messages_href(state["channel"], state["direction"], "", True),
        "loose_count": state["unbound_count"],
        "all_href": messages_href(state["channel"], state["direction"], "", False),
        "filter_notes": state["notes"],
        "unknown_package": state["unknown_package"],
        "back": messages_href(state["channel"], state["direction"], state["package_query"], loose_on),
    })
    return templates.TemplateResponse(request, "messages.html", ctx)


@router.get("/packages/{key}/messages")
def page_package_messages(request: Request, key: str):
    from app.messages import messages_of_package

    db = request.app.state.db
    try:
        package = _one(db, key)
    except ApiError:
        ctx = base_ctx(request, "card")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    from app.domain import MESSAGE_CAP

    messages, total = messages_of_package(db, package["id"])
    ctx = base_ctx(request, "card", current_id=package["id"])
    ctx.update({
        "p": package,
        "messages": messages,
        "message_count": total,
        "deal_tab": "messages",
        "truncated": total > len(messages),
        "cap": MESSAGE_CAP,
    })
    return templates.TemplateResponse(request, "package_messages.html", ctx)


@router.post("/messages/{message_id}/bind")
async def message_bind_form(request: Request, message_id: int):
    from app.messages import bind_message

    form = await request.form()
    back = _safe_back(_form_last(form, "back"), "/messages?unbound=1")
    try:
        check_csrf(request, form.get("csrf"))
        saved = bind_message(
            request.app.state.db,
            message_id,
            _form_last(form, "package"),
            actor_name(request),
        )
    except ApiError as exc:
        if exc.message == "csrf":
            code = "csrf"
        elif exc.message == "Пакет не найден.":
            code = "package"
        else:
            code = "message"
        return _redirect(back, code)
    return _redirect(f"/packages/{saved['package_id']}/messages", note="bound")


def _form_last(form, name: str) -> str:
    values = form.getlist(name) if hasattr(form, "getlist") else [form.get(name)]
    values = [v for v in values if v is not None]
    return str(values[-1]) if values else ""


@router.post("/packages/{key}/advance")
async def advance(request: Request, key: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        package = _one(request.app.state.db, key)
    except ApiError as exc:
        return _redirect(f"/packages/{key}", "csrf" if exc.message == "csrf" else "stage")
    from app.domain import next_stage

    nxt = next_stage(package["stage"])
    if not nxt:
        return _redirect(f"/packages/{package['id']}")
    try:
        apply_patch(
            request.app.state.db,
            request.app.state.settings,
            str(package["id"]),
            {"stage": nxt, "actor": actor_name(request)},
        )
    except ApiError:
        return _redirect(f"/packages/{package['id']}", "stage")
    return _redirect(f"/packages/{package['id']}")


@router.post("/packages/{key}/update")
async def update_form(request: Request, key: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        package = _one(request.app.state.db, key)
    except ApiError as exc:
        return _redirect(f"/packages/{key}", "csrf" if exc.message == "csrf" else "fields")
    payload = {
        "route_from": _form_last(form, "route_from"),
        "route_to": _form_last(form, "route_to"),
        "cargo": _form_last(form, "cargo"),
        "weight": _form_last(form, "weight"),
        "pallets": _form_last(form, "pallets"),
        "cargo_volume": _form_last(form, "cargo_volume"),
        "load_window": _form_last(form, "load_window"),
        "payment_terms": _form_last(form, "payment_terms"),
        "shipper_contact": _form_last(form, "shipper_contact"),
        "load_date": _form_last(form, "load_date"),
        "rate_rub": _form_last(form, "rate_rub"),
        "carrier_rate_rub": _form_last(form, "carrier_rate_rub"),
        "carrier_name": _form_last(form, "carrier_name"),
        "carrier_email": _form_last(form, "carrier_email"),
        "carrier_contract": _form_last(form, "carrier_contract"),
        "driver_name": _form_last(form, "driver_name"),
        "driver_channel": _form_last(form, "driver_channel"),
        "plate": _form_last(form, "plate"),
        "vehicle": _form_last(form, "vehicle"),
        "gate": _form_last(form, "gate"),
        "flags": _form_last(form, "flags"),
        "decision": _form_last(form, "decision"),
        "list_note": _form_last(form, "list_note"),
        "source_detail": _form_last(form, "source_detail"),
        "hint": _form_last(form, "hint"),
        "client_name": _form_last(form, "client_name"),
        "client_contact": _form_last(form, "client_contact"),
        "client_email": _form_last(form, "client_email"),
        "client_phone": _form_last(form, "client_phone"),
        "client_inn": _form_last(form, "client_inn"),
        "client_company": _form_last(form, "client_company"),
        "client_note": _form_last(form, "client_note"),
        "carrier_phone": _form_last(form, "carrier_phone"),
        "carrier_inn": _form_last(form, "carrier_inn"),
        "driver_phone": _form_last(form, "driver_phone"),
        "driver_email": _form_last(form, "driver_email"),
        "license_no": _form_last(form, "license_no"),
        "passport_no": _form_last(form, "passport_no"),
        "signed_client": _form_last(form, "signed_client"),
        "signed_carrier": _form_last(form, "signed_carrier"),
        "actor": actor_name(request),
    }
    stage = _form_last(form, "stage")
    status = _form_last(form, "status")
    if stage and stage != package["stage"]:
        payload["stage"] = stage
    if status and status != package["status"]:
        payload["status"] = status
    comment = _form_last(form, "refusal_comment")
    if comment:
        payload["refusal_comment"] = comment
        payload["comment"] = comment
    try:
        apply_patch(request.app.state.db, request.app.state.settings, str(package["id"]), payload)
    except ApiError as exc:
        code = "otkaz" if "отказ" in exc.message.lower() else "fields"
        return _redirect(f"/packages/{package['id']}", code)
    return _redirect(f"/packages/{package['id']}")


@router.post("/packages/{key}/note")
async def note_form(request: Request, key: str):
    form = await request.form()
    back = _form_last(form, "back") or f"/packages/{key}"
    try:
        check_csrf(request, form.get("csrf"))
        package = _one(request.app.state.db, key)
        add_note(
            request.app.state.db,
            str(package["id"]),
            "note",
            _form_last(form, "text"),
            actor_name(request),
            _form_last(form, "title") or "Заметка",
            {"group": "agent"},
        )
    except ApiError as exc:
        code = "csrf" if exc.message == "csrf" else "empty"
        return _redirect(back if back.startswith("/packages/") else f"/packages/{key}", code)
    if not back.startswith("/packages/"):
        back = f"/packages/{package['id']}"
    return _redirect(back)


@router.post("/packages/{key}/file")
async def file_form(request: Request, key: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        package = _one(request.app.state.db, key)
        upload = form.get("file")
        blob = await upload.read() if upload is not None and getattr(upload, "filename", "") else b""
        if not blob:
            raise ApiError(422, "file")
        save_upload(
            request.app.state.db,
            str(package["id"]),
            getattr(upload, "filename", "") or "file",
            blob,
            _form_last(form, "title"),
            _form_last(form, "note"),
            actor_name(request),
        )
    except ApiError as exc:
        code = "csrf" if exc.message == "csrf" else "file"
        return _redirect(f"/packages/{key}", code)
    return _redirect(f"/packages/{package['id']}")


@router.post("/tasks")
async def task_form(request: Request):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        add_task(
            request.app.state.db,
            _form_last(form, "package_id"),
            _form_last(form, "title"),
            _form_last(form, "bucket") or "today",
            _form_last(form, "due_label"),
            _form_last(form, "assignee"),
        )
    except ApiError as exc:
        code = "csrf" if exc.message == "csrf" else "task"
        return _redirect("/kanban", code)
    return _redirect("/kanban")


@router.post("/tasks/{task_id}/bucket")
async def task_bucket(request: Request, task_id: int):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        move_task(request.app.state.db, task_id, _form_last(form, "bucket"))
    except ApiError as exc:
        code = "csrf" if exc.message == "csrf" else "task"
        return _redirect("/kanban", code)
    return _redirect("/kanban")


def _party_or_404(request: Request, party_id: int):
    try:
        with request.app.state.db.tx() as conn:
            row = load_party(conn, party_id)
            deals, deal_total = party_deals(conn, row)
            messages = party_messages(conn, party_id)
            signature = telegram_signature(conn, party_id) if row else ""
    except ApiError:
        return None
    return row, deals, deal_total, messages, signature


def _driver_party_denied(request: Request, conn, row: dict) -> Response | None:
    """Доступ к карточке водителя (party) и его сканам: только при праве на ПДн."""
    if row.get("kind") != "driver":
        return None
    if _proxy_without_user(request):
        return PlainTextResponse("Нужен вход под своей учётной записью.", status_code=401)
    user = getattr(request.state, "user", None)
    if user is None:
        return None
    role = (user.get("role_code") or "").strip().lower()
    if role == "admin":
        return None
    forbidden = PlainTextResponse("Нет доступа к данным водителя.", status_code=403)
    if role != "dispatcher":
        return forbidden
    pkgs = conn.execute(
        "SELECT id, carrier_id, dispatcher_login FROM packages WHERE driver_party_id = ?",
        (int(row["id"]),),
    ).fetchall()
    if not pkgs:
        return None
    for pkg in pkgs:
        pkg_dict = dict(pkg)
        try:
            require_package_access(conn, user, int(pkg_dict["id"]))
        except ApiError:
            continue
        if _driver_pd_allowed(request, conn, pkg_dict):
            return None
    return forbidden


@router.get("/parties/{party_id}")
def page_party(request: Request, party_id: int):
    loaded = _party_or_404(request, party_id)
    if loaded is None:
        ctx = base_ctx(request, "card")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    row, deals, deal_total, messages, _signature = loaded
    with request.app.state.db.tx() as conn:
        denied = _driver_party_denied(request, conn, row)
    if denied is not None:
        return denied
    party = public_party(row)
    back = request.query_params.get("from", "")
    back_id = int(back) if back.isdigit() else None
    ctx = base_ctx(request, "card", current_id=back_id)
    ctx.update({
        "party": party,
        "kind_label": KIND_LABEL.get(party["kind"], "Карточка"),
        "deals": deals,
        "deal_total": deal_total,
        "messages": messages,
        "ms": MS_LABEL,
        "wa_href": whatsapp_href(row["phone_key"]),
        "messenger_note": mode_note(request.app.state.settings),
        "back_id": back_id,
        "tg_actor": TG_ACTOR,
        "scans": driver_scan_view(request.app.state.db, party["id"]) if party["kind"] == "driver" else [],
        "gps": _gps_party(request, row, back) if party["kind"] == "driver" else None,
    })
    return templates.TemplateResponse(request, "party.html", ctx)


def _gps_party(request: Request, party: dict, back: str) -> dict:
    from app.gps import panel_party

    user = getattr(request.state, "user", None)
    return panel_party(request.app.state.db, user, party, back)


@router.post("/parties/{party_id}/messengers")
async def party_recheck(request: Request, party_id: int):
    form = await request.form()
    back = _form_last(form, "from")
    suffix = f"?from={back}" if back.isdigit() else ""
    try:
        check_csrf(request, form.get("csrf"))
        recheck_party(request.app.state.db, request.app.state.settings, party_id)
    except ApiError as exc:
        code = "csrf" if exc.message == "csrf" else "party"
        return _redirect(f"/parties/{party_id}{suffix}", code)
    join = "&" if suffix else "?"
    return _redirect(f"/parties/{party_id}{suffix}{join}note=checked")


@router.get("/parties/{party_id}/write")
def page_write(request: Request, party_id: int):
    channel = request.query_params.get("channel", "tg")
    if channel not in {"tg", "max"}:
        return _redirect(f"/parties/{party_id}", "write")
    loaded = _party_or_404(request, party_id)
    if loaded is None:
        ctx = base_ctx(request, "card")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    row, _deals, _deal_total, _messages, signature = loaded
    back = request.query_params.get("from", "")
    back_id = int(back) if back.isdigit() else None
    ctx = base_ctx(request, "card", current_id=back_id)
    ctx.update({
        "party": public_party(row),
        "channel": channel,
        "signature": signature if channel == "tg" else "",
        "tg_actor": TG_ACTOR,
        "back_id": back_id,
        "messenger_note": mode_note(request.app.state.settings),
    })
    return templates.TemplateResponse(request, "write.html", ctx)


@router.post("/parties/{party_id}/write")
async def party_write(request: Request, party_id: int):
    form = await request.form()
    channel = _form_last(form, "channel") or "tg"
    back = _form_last(form, "from")
    suffix = f"?from={back}" if back.isdigit() else ""
    try:
        check_csrf(request, form.get("csrf"))
        saved = record_outbound(
            request.app.state.db,
            request.app.state.settings,
            party_id,
            channel,
            _form_last(form, "text"),
            actor_name(request),
            _form_last(form, "confirm") == "yes",
        )
    except ApiError as exc:
        if exc.message == "csrf":
            code = "csrf"
        elif exc.message == "confirm":
            code = "confirm"
        else:
            code = "write"
        target = f"/parties/{party_id}/write?channel={channel}"
        if back.isdigit():
            target += f"&from={back}"
        return _redirect(target, code)
    join = "&" if suffix else "?"
    note = "local" if saved["status"] == "local" else "not_sent"
    return _redirect(f"/parties/{party_id}{suffix}{join}note={note}")


async def _read_upload(upload) -> bytes:
    if upload is None or not getattr(upload, "filename", ""):
        raise ApiError(422, "Пустой файл.")
    chunks = []
    total = 0
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_SCAN:
            chunks.clear()
            raise ApiError(413, "Файл больше 12 МБ.")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/parties/{party_id}/scans")
async def party_scan_upload(request: Request, party_id: int):
    form = await request.form()
    back = _form_last(form, "from")
    suffix = f"?from={back}" if str(back).isdigit() else ""
    upload = form.get("file")
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
        with request.app.state.db.tx() as conn:
            party_row = load_party(conn, party_id)
            denied = _driver_party_denied(request, conn, party_row)
            if denied is not None:
                return denied
        blob = await _read_upload(upload)
        save_party_scan(
            request.app.state.db,
            party_id,
            _form_last(form, "kind"),
            getattr(upload, "filename", "") or "",
            blob,
        )
    except ApiError as exc:
        if exc.status == 403 and exc.message not in {"csrf", "role"}:
            return PlainTextResponse(exc.message, status_code=403)
        code = "csrf" if exc.message == "csrf" else ("role" if exc.message == "role" else "scan")
        return _redirect(f"/parties/{party_id}{suffix}", code)
    finally:
        close = getattr(upload, "close", None)
        if close is not None:
            result = close()
            if hasattr(result, "__await__"):
                await result
    join = "&" if suffix else "?"
    return _redirect(f"/parties/{party_id}{suffix}{join}note=scan")


@router.get("/parties/{party_id}/scans/{kind}")
def party_scan_download(request: Request, party_id: int, kind: str, download: int = 0):
    with request.app.state.db.tx() as conn:
        try:
            party_row = load_party(conn, party_id)
        except ApiError:
            ctx = base_ctx(request, "card")
            return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
        denied = _driver_party_denied(request, conn, party_row)
        if denied is not None:
            return denied
    try:
        path, name, media = scan_file(request.app.state.db, party_id, kind)
    except ApiError as exc:
        if exc.status == 403:
            return PlainTextResponse(exc.message, status_code=403)
        ctx = base_ctx(request, "card")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    return FileResponse(
        path,
        media_type=media,
        filename=name,
        content_disposition_type="attachment" if download else "inline",
        headers={"Cache-Control": "private, no-store"},
    )


KARTOCHKA_NAME = "kartochka-perevozchika.pdf"
KARTOCHKA_PREFIX = "kartochka-perevozchika"


def _is_kartochka_file(row: dict) -> bool:
    """Любая версия PDF карточки перевозчика: kartochka-perevozchika[-<uuid>].pdf или файл с владельцем.

    Каждая сборка пишет новый файл с уникальным суффиксом, поэтому ищем по префиксу, а не по точному имени.
    """
    basename = str(row.get("stored_name") or "").rsplit("/", 1)[-1]
    if basename.startswith(KARTOCHKA_PREFIX) and basename.endswith(".pdf"):
        return True
    return row.get("carrier_id") is not None or row.get("driver_id") is not None


def _kartochka_denied(request: Request, conn, row: dict) -> Response | None:
    """Собранная карточка перевозчика содержит ПД водителя: доступ как к ПД перевозчика и заявки.

    Владелец — files.carrier_id и files.driver_id (перевозчик и водитель на момент сборки), а не текущие
    у заявки: после смены перевозчика старый PDF не наследует права нового. Если driver_id не записан
    (унаследованный PDF без подтверждённого водителя), водитель или перевозчик удалён, либо согласие
    водителя не действует (none / needs_reconfirm / revoked) — 403 всем, даже admin. Проверка согласия
    работает и без личного входа (AUTH_MODE=off, user is None).
    """
    from app.checklist import driver_has_pd_consent

    if _proxy_without_user(request):
        return PlainTextResponse("Нужен вход под своей учётной записью.", status_code=401)
    user = getattr(request.state, "user", None)
    forbidden = PlainTextResponse("Нет доступа к файлу.", status_code=403)
    if not row.get("driver_id"):
        return forbidden
    driver_row = conn.execute("SELECT * FROM drivers WHERE id = ?", (int(row["driver_id"]),)).fetchone()
    carrier_row = (
        conn.execute("SELECT * FROM carriers WHERE id = ?", (int(row["carrier_id"]),)).fetchone()
        if row.get("carrier_id")
        else None
    )
    driver = dict(driver_row) if driver_row is not None else None
    carrier = dict(carrier_row) if carrier_row is not None else None
    if driver is None or carrier is None or not driver_has_pd_consent(conn, carrier, driver):
        return forbidden
    if user is None:
        return None
    package = conn.execute(
        "SELECT id, carrier_id FROM packages WHERE id = ?",
        (row["package_id"],),
    ).fetchone()
    if package is None:
        return forbidden
    role = (user.get("role_code") or "").strip().lower()
    owner = row.get("carrier_id")
    try:
        require_package_access(conn, user, int(package["id"]))
        if not owner:
            return None if role == "admin" else forbidden
        exists = conn.execute("SELECT 1 FROM carriers WHERE id = ?", (int(owner),)).fetchone()
        if exists is None:
            return None if role == "admin" else forbidden
        require_carrier_access(conn, user, int(owner), need_pd=True)
    except ApiError:
        return forbidden
    return None


@router.get("/files/{file_id}")
def download(request: Request, file_id: int):
    db = request.app.state.db
    missing = None
    path = name = None
    with db.tx() as conn:
        found = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        if found is None:
            missing = True
        else:
            row = dict(found)
            if _is_kartochka_file(row):
                denied = _kartochka_denied(request, conn, row)
                if denied is not None:
                    return denied
            try:
                path = resolve_under_files(db.data_dir, row["stored_name"])
                name = row["original_name"]
            except ApiError:
                missing = True
    if missing:
        ctx = base_ctx(request, "card")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    return FileResponse(path, filename=name, content_disposition_type="attachment")


def _safe_next(raw: str, fallback: str) -> str:
    text = (raw or "").strip()
    if text.startswith("/") and not text.startswith("//") and "://" not in text and len(text) < 300:
        return text
    return fallback


def _gps_err(exc: ApiError) -> str:
    if exc.message in {"csrf", "gps", "gps_channel", "gps_email", "gps_driver"}:
        return exc.message
    if exc.status == 404:
        return "party"
    return "gps"


@router.post("/packages/{key}/gps/track")
async def package_gps_track(request: Request, key: str):
    from app.gps import track

    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        package = _one(request.app.state.db, key)
        track(request.app.state.db, actor=actor_name(request), package_id=package["id"])
    except ApiError as exc:
        target = f"/packages/{key}"
        return _redirect(target, "csrf" if exc.message == "csrf" else _gps_err(exc))
    return _redirect(_safe_next(_form_last(form, "next"), f"/packages/{package['id']}#gps"), note="gps_track")


@router.post("/packages/{key}/gps/instruction")
async def package_gps_instruction(request: Request, key: str):
    from app.gps import send_instruction

    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        package = _one(request.app.state.db, key)
        send_instruction(
            request.app.state.db,
            channel=_form_last(form, "channel"),
            actor=actor_name(request),
            package_id=package["id"],
        )
    except ApiError as exc:
        return _redirect(f"/packages/{key}", "csrf" if exc.message == "csrf" else _gps_err(exc))
    return _redirect(_safe_next(_form_last(form, "next"), f"/packages/{package['id']}#gps"), note="gps_invited")


@router.post("/parties/{party_id}/gps/track")
async def party_gps_track(request: Request, party_id: int):
    from app.gps import track

    form = await request.form()
    fallback = f"/parties/{party_id}#gps"
    try:
        check_csrf(request, form.get("csrf"))
        track(request.app.state.db, actor=actor_name(request), party_id=party_id)
    except ApiError as exc:
        return _redirect(fallback, "csrf" if exc.message == "csrf" else _gps_err(exc))
    return _redirect(_safe_next(_form_last(form, "next"), fallback), note="gps_track")


@router.post("/parties/{party_id}/gps/instruction")
async def party_gps_instruction(request: Request, party_id: int):
    from app.gps import send_instruction

    form = await request.form()
    fallback = f"/parties/{party_id}#gps"
    raw_deal = _form_last(form, "package_id")
    package_id = int(raw_deal) if raw_deal.isdigit() else None
    if package_id:
        row = request.app.state.db.one("SELECT driver_party_id FROM packages WHERE id = ?", (package_id,))
        if not row or row.get("driver_party_id") != party_id:
            package_id = None
    try:
        check_csrf(request, form.get("csrf"))
        send_instruction(
            request.app.state.db,
            channel=_form_last(form, "channel"),
            actor=actor_name(request),
            party_id=party_id,
            package_id=package_id,
        )
    except ApiError as exc:
        return _redirect(fallback, "csrf" if exc.message == "csrf" else _gps_err(exc))
    return _redirect(_safe_next(_form_last(form, "next"), fallback), note="gps_invited")


@router.post("/drivers/{driver_id}/gps/track")
async def driver_gps_track(request: Request, driver_id: int):
    from app.gps import track

    form = await request.form()
    fallback = "/drivers"
    try:
        check_csrf(request, form.get("csrf"))
        track(request.app.state.db, actor=actor_name(request), driver_id=driver_id)
    except ApiError as exc:
        return _redirect(fallback, "csrf" if exc.message == "csrf" else _gps_err(exc))
    return _redirect(_safe_next(_form_last(form, "next"), fallback), note="gps_track")


@router.post("/drivers/{driver_id}/gps/instruction")
async def driver_gps_instruction(request: Request, driver_id: int):
    from app.gps import send_instruction

    form = await request.form()
    fallback = "/drivers"
    try:
        check_csrf(request, form.get("csrf"))
        send_instruction(
            request.app.state.db,
            channel=_form_last(form, "channel"),
            actor=actor_name(request),
            driver_id=driver_id,
        )
    except ApiError as exc:
        return _redirect(fallback, "csrf" if exc.message == "csrf" else _gps_err(exc))
    return _redirect(_safe_next(_form_last(form, "next"), fallback), note="gps_invited")


def list_query(stage: str, status: str, **extra) -> str:
    params = {}
    if stage:
        params["stage"] = stage
    if status:
        params["status"] = status
    params.update(extra)
    return "/?" + urlencode(params) if params else "/"

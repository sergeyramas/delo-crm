"""N1-2: шлюз /s/* не ставит ручные статусы, /api/* требует живого человека,
карточка перевозчика и файлы закрыты по владельцу/назначению (ACL + IDOR).

Данные вымышленные: учебные ИП, телефоны и сканы-заглушки. Реальных ПДн нет.
"""

from __future__ import annotations

import base64
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password
from app.carriers import create_carrier, create_driver, create_vehicle, delete_carrier
from app.checklist import TRAINING_PNG
from app.config import Settings
from app.db import SCHEMA, Database

from tests.conftest import SECRET

HEADERS = {"X-Inbound-Secret": SECRET}
MOMENT = "2026-12-02T12:00:00"
PASSWORD = "test-disp-password-1"
ADMIN = "sergey"
ADMIN_PASSWORD = "test-admin-password-1"
FAKE_ADMIN_ACTOR = {"kind": "human", "id": "admin", "role": "admin"}
GATE = "test-ui-gate-secret-value"
GATE_HEADERS = {"X-Delo-Gate": GATE}
SAME_ORIGIN = "http://testserver"
EVIL_ORIGIN = "https://evil.example"

# Учебные значения: людей с такими данными нет.
DRIVER_NAME = "Тестов Альфа Секрет"
DRIVER_PHONE = "+7 900 000-99-77"



@pytest.fixture()
def client(env, monkeypatch):
    # conftest.env выключает вход. Здесь нужен AUTH_MODE=basic, чтобы middleware
    # наполнял request.state.user для экранов /carriers/* и /fleet-files/*.
    monkeypatch.setenv("AUTH_MODE", "basic")
    monkeypatch.setenv("DELO_USER_SERGEY_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setenv("DELO_USER_SERGEY_ROLE", "admin")
    monkeypatch.setenv("C1_TRAINING_ENABLED", "1")
    from app.main import create_app

    return TestClient(create_app())


def _seed(client) -> dict:
    created = client.post("/s/checklists/c1-training", headers=HEADERS, json={})
    assert created.status_code == 200, created.text
    return created.json()["ids"]


def _service_view(client, carrier_id: int, **params) -> dict:
    reply = client.get(f"/s/carriers/{carrier_id}/checklist", headers=HEADERS, params=params)
    assert reply.status_code == 200, reply.text
    return reply.json()


def _item(view: dict, code: str) -> dict:
    for item in view["items"]:
        if item["code"] == code:
            return item
    raise AssertionError(f"нет пункта {code}")


def _user_id(client, login: str) -> str:
    row = client.app.state.db.one("SELECT id FROM users WHERE login = ?", (login,))
    assert row, login
    return str(row["id"])


def _add_user(client, login: str, role: str, password: str = PASSWORD) -> None:
    digest = hash_password(password)
    with client.app.state.db.tx() as conn:
        conn.execute(
            """INSERT INTO users (login, display_name, role_code, password_hash, active, created_at)
               VALUES (?, ?, ?, ?, 1, ?)""",
            (login, login, role, digest, MOMENT),
        )


def _new_carrier(client, name: str, inn: str, ogrn: str, owner: str = "") -> int:
    with client.app.state.db.tx() as conn:
        detail = create_carrier(
            conn,
            {
                "name": name,
                "kind": "ip",
                "inn": inn,
                "ogrn": ogrn,
                "phone": "+7 900 000-00-02",
                "email": "",
            },
            MOMENT,
            owner_login=owner,
        )
    return int(detail["id"])


def _add_vehicle(client, carrier_id: int, plate: str, vin: str) -> int:
    with client.app.state.db.tx() as conn:
        saved = create_vehicle(
            conn,
            carrier_id,
            {
                "make_model": "УЧЕБНЫЙ ФУРГОН",
                "body": "тент",
                "volume": "10 м³",
                "loading": "задняя",
                "plate": plate,
                "trailer_plate": "",
                "vin": vin,
                "sts_series": "00 00",
                "sts_number": "000001",
            },
            MOMENT,
        )
    return int(saved["id"])


def _add_driver(client, carrier_id: int, name: str, phone: str) -> int:
    with client.app.state.db.tx() as conn:
        saved = create_driver(
            conn,
            carrier_id,
            {
                "name": name,
                "birth_date": "1990-01-01",
                "phone": phone,
                "passport_series": "00 00",
                "passport_number": "000000",
                "passport_issued_by": "УЧЕБНЫЙ ОВД",
                "passport_issued_at": "2010-01-01",
                "passport_dept_code": "000-000",
                "license_series": "00 00",
                "license_number": "000000",
                "license_issued_at": "2020-01-01",
                "license_issued_by": "УЧЕБНОЕ ГИБДД",
                "license_valid_until": "2030-01-01",
                "license_categories": "B, C",
                "consent": "1",
                "user_is_carrier": "0",
            },
            MOMENT,
        )
    return int(saved["id"])


def _upload_item(client, carrier_id: int, code: str, vehicle_id: int | None = None) -> dict:
    data = {}
    if vehicle_id is not None:
        data["vehicle_id"] = str(vehicle_id)
    reply = client.post(
        f"/s/carriers/{carrier_id}/checklist/items/{code}/file",
        headers=HEADERS,
        data=data,
        files={"file": ("УЧЕБНОЕ.png", TRAINING_PNG, "image/png")},
    )
    assert reply.status_code == 200, reply.text
    return _item(reply.json(), code)


def test_service_gateway_rejects_manual_statuses(client):
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    driver_id = ids["ip"]["driver_id"]
    view = _service_view(client, carrier_id, driver_id=driver_id)
    item = _item(view, "M-STS")

    # Поддельный человек в actor не помогает: green/rejected по /s/* всегда 403.
    for status in ("green", "rejected"):
        payload = {"status": status, "actor": {"kind": "human", "id": "sergey", "role": "admin"}}
        if status == "rejected":
            payload["note"] = "нечитаемо"
        reply = client.patch(
            f"/s/carriers/{carrier_id}/checklist/items/{item['id']}",
            headers=HEADERS,
            json=payload,
        )
        assert reply.status_code == 403, (status, reply.text)

    # «Кода ATI нет» шлюз тоже не ставит.
    ati = client.post(
        f"/s/carriers/{carrier_id}/checklist/ati-absent",
        headers=HEADERS,
        json={"ati_absent": True, "actor": {"kind": "human", "id": "sergey", "role": "admin"}},
    )
    assert ati.status_code == 403, ati.text

    unchanged = _service_view(client, carrier_id, driver_id=driver_id)
    assert _item(unchanged, "M-STS")["status"] == "empty"
    assert _item(unchanged, "M-STS")["reviewed_by"] == ""
    assert unchanged["ati_absent"] is False

    # Системные статусы received/review по /s/* разрешены.
    for status in ("received", "review"):
        reply = client.patch(
            f"/s/carriers/{carrier_id}/checklist/items/{item['id']}",
            headers=HEADERS,
            json={"status": status, "source": "service"},
        )
        assert reply.status_code == 200, (status, reply.text)
        assert _item(reply.json(), "M-STS")["status"] == status


def test_human_routes_require_real_user(client):
    _add_user(client, "disp1", "dispatcher")
    _add_user(client, "oper", "operator")
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    view = _service_view(client, carrier_id)
    item = _item(view, "M-STS")

    patch_url = f"/api/carriers/{carrier_id}/checklist/items/{item['id']}"
    ati_url = f"/api/carriers/{carrier_id}/checklist/ati-absent"

    # Нет ни человека, ни секрета — 401.
    assert client.patch(patch_url, json={"status": "green"}).status_code == 401
    assert client.post(ati_url, json={"ati_absent": True}).status_code == 401

    # Секрет шлюза не заменяет вход человека — 403.
    assert client.patch(patch_url, headers=HEADERS, json={"status": "green"}).status_code == 403
    assert client.post(ati_url, headers=HEADERS, json={"ati_absent": True}).status_code == 403

    # Неверный пароль — 401.
    assert client.patch(patch_url, auth=("disp1", "wrong-password"), json={"status": "green"}).status_code == 401
    assert client.post(ati_url, auth=("disp1", "wrong-password"), json={"ati_absent": True}).status_code == 401

    # Оператор не ставит ручные статусы — 403.
    assert client.patch(patch_url, auth=("oper", PASSWORD), json={"status": "green"}).status_code == 403
    assert client.post(ati_url, auth=("oper", PASSWORD), json={"ati_absent": True}).status_code == 403

    # Диспетчер с поддельным actor в JSON: ставится, reviewed_by — users.id из Basic.
    greened = client.patch(
        patch_url,
        auth=("disp1", PASSWORD),
        json={"status": "green", "actor": FAKE_ADMIN_ACTOR},
    )
    assert greened.status_code == 200, greened.text
    assert _item(greened.json(), "M-STS")["status"] == "green"
    assert _item(greened.json(), "M-STS")["reviewed_by"] == _user_id(client, "disp1")

    marked = client.post(
        ati_url,
        auth=("disp1", PASSWORD),
        json={"ati_absent": True, "actor": FAKE_ADMIN_ACTOR},
    )
    assert marked.status_code == 200, marked.text
    assert marked.json()["ati_absent"] is True
    ati = _item(marked.json(), "C-ATI")
    assert ati["status"] == "green"
    assert ati["note"] == "кода ATI нет"
    assert ati["reviewed_by"] == _user_id(client, "disp1")


def test_carrier_and_file_acl(client):
    _add_user(client, "disp_a", "dispatcher")
    _add_user(client, "disp_b", "dispatcher")
    _add_user(client, "oper", "operator")

    a = _new_carrier(client, "ИП Альфа Тест", "000000000011", "000000000000011", owner="disp_a")
    b = _new_carrier(client, "ИП Бета Тест", "000000000012", "000000000000012", owner="disp_b")
    c = _new_carrier(client, "ИП Гамма Тест", "000000000013", "000000000000013")

    va = _add_vehicle(client, a, "УЧЕБ 101", "TESTVIN00000000001")
    vb = _add_vehicle(client, b, "УЧЕБ 102", "TESTVIN00000000002")
    vc = _add_vehicle(client, c, "УЧЕБ 103", "TESTVIN00000000003")
    da = _add_driver(client, a, "Тестов Альфа", "+7 900 000-01-01")
    db = _add_driver(client, b, "Тестов Бета", "+7 900 000-01-02")
    dc = _add_driver(client, c, "Тестов Гамма", "+7 900 000-01-03")

    item_a = _upload_item(client, a, "M-STS", vehicle_id=va)
    _upload_item(client, b, "M-STS", vehicle_id=vb)
    _upload_item(client, c, "M-STS", vehicle_id=vc)
    file_a = item_a["file_id"]
    assert file_a

    # Карточка c без owner_login, но с заявкой на disp_a — «своя» для disp_a.
    package = client.post(
        "/s/inbound/doc",
        headers=HEADERS,
        json={"source": "manual", "text": "учебная заявка"},
    ).json()
    with client.app.state.db.tx() as conn:
        conn.execute(
            "UPDATE packages SET carrier_id = ?, vehicle_id = ?, driver_id = ?, dispatcher_login = 'disp_a' WHERE id = ?",
            (c, vc, dc, package["id"]),
        )

    disp_a = ("disp_a", PASSWORD)
    disp_b = ("disp_b", PASSWORD)
    oper = ("oper", PASSWORD)
    admin = (ADMIN, ADMIN_PASSWORD)

    checklist_url = f"/api/carriers/{a}/checklist"
    item_url = f"/api/carriers/{a}/checklist/items/{item_a['id']}"
    file_api = f"/api/carriers/{a}/checklist/files/{file_a}"
    fleet_a = f"/fleet-files/{file_a}"
    card_a = f"/carriers/{a}"
    driver_a = f"/carriers/{a}/drivers/{da}"
    pdf_a = f"/carriers/{a}/kartochka.pdf?vehicle_id={va}&driver_id={da}"

    # Владелец карточки и админ — полный доступ.
    for cred in (disp_a, admin):
        assert client.get(checklist_url, auth=cred).status_code == 200, cred
        assert client.patch(item_url, auth=cred, json={"status": "green"}).status_code == 200, cred
        assert client.get(file_api, auth=cred).status_code == 200, cred
        assert client.get(fleet_a, auth=cred).status_code == 200, cred
        assert client.get(card_a, auth=cred).status_code == 200, cred
        assert client.get(driver_a, auth=cred).status_code == 200, cred
        pdf = client.get(pdf_a, auth=cred)
        assert pdf.status_code == 200, cred
        assert pdf.headers["content-type"].startswith("application/pdf")

    # Чужой диспетчер — 403 на карточку, чек-лист, файл и экраны.
    assert client.get(checklist_url, auth=disp_b).status_code == 403
    assert client.patch(item_url, auth=disp_b, json={"status": "rejected", "note": "чужой"}).status_code == 403
    assert client.get(file_api, auth=disp_b).status_code == 403
    assert client.get(fleet_a, auth=disp_b).status_code == 403
    assert client.get(card_a, auth=disp_b).status_code == 403
    assert client.get(driver_a, auth=disp_b).status_code == 403

    # Оператор — 403 на чек-лист, файл, водителя и PDF (там ПДн/ручные действия).
    assert client.get(checklist_url, auth=oper).status_code == 403
    assert client.patch(item_url, auth=oper, json={"status": "green"}).status_code == 403
    assert client.get(fleet_a, auth=oper).status_code == 403
    assert client.get(driver_a, auth=oper).status_code == 403
    assert client.get(pdf_a, auth=oper).status_code == 403

    # Карточка, назначенная пакетом: disp_a — да, disp_b — нет.
    assert client.get(f"/api/carriers/{c}/checklist", auth=disp_a).status_code == 200
    assert client.get(f"/api/carriers/{c}/checklist", auth=disp_b).status_code == 403


def test_cross_carrier_idor_is_denied(client):
    _add_user(client, "disp_a", "dispatcher")
    _add_user(client, "disp_b", "dispatcher")

    a = _new_carrier(client, "ИП Альфа Тест", "000000000021", "000000000000021", owner="disp_a")
    b = _new_carrier(client, "ИП Бета Тест", "000000000022", "000000000000022", owner="disp_b")
    va = _add_vehicle(client, a, "УЧЕБ 201", "TESTVIN00000000011")
    vb = _add_vehicle(client, b, "УЧЕБ 202", "TESTVIN00000000012")
    _add_driver(client, a, "Тестов Альфа", "+7 900 000-02-01")
    driver_b = _add_driver(client, b, "Тестов Бета", "+7 900 000-02-02")

    _upload_item(client, a, "M-STS", vehicle_id=va)
    item_b = _upload_item(client, b, "M-STS", vehicle_id=vb)
    file_b = item_b["file_id"]
    assert file_b

    admin = (ADMIN, ADMIN_PASSWORD)

    # Чужой файл по чужому carrier_id не отдаётся даже админу.
    assert client.get(f"/api/carriers/{a}/checklist/files/{file_b}", auth=admin).status_code == 403
    assert client.get(f"/fleet-files/{file_b}?carrier_id={a}", auth=admin).status_code == 403

    # Чужой водитель/ТС в query шлюза — 403.
    assert client.get(f"/s/carriers/{a}/checklist?driver_id={driver_b}", headers=HEADERS).status_code == 403
    assert client.get(f"/s/carriers/{a}/checklist?vehicle_id={vb}", headers=HEADERS).status_code == 403

    # Чужой пункт чек-листа по своему carrier_id — 403.
    foreign = client.patch(
        f"/api/carriers/{a}/checklist/items/{item_b['id']}",
        auth=admin,
        json={"status": "green"},
    )
    assert foreign.status_code == 403, foreign.text


# ---------------------------------------------------------------------------
# Режимы AUTH_MODE=off / proxy: ПДн и файлы только живому человеку (Basic).
# ---------------------------------------------------------------------------


@pytest.fixture()
def off_client(env):
    """AUTH_MODE=off (как conftest.env): личности нет, но файлы всё равно не отдаём."""
    from app.main import create_app

    return TestClient(create_app())


@pytest.fixture()
def proxy_client(env, monkeypatch):
    """AUTH_MODE=proxy: валидный X-Delo-Gate, но без Basic личности нет."""
    monkeypatch.setenv("AUTH_MODE", "proxy")
    monkeypatch.setenv("UI_GATE_SECRET", GATE)
    from app.main import create_app

    return TestClient(create_app())


def _carrier_with_upload(client) -> tuple[int, int, int, int]:
    """Перевозчик, ТС, водитель и один загруженный файл. Возвращает id-шники."""
    carrier_id = _new_carrier(client, "ИП Оффлайн Тест", "000000000041", "000000000000041")
    driver_id = _add_driver(client, carrier_id, DRIVER_NAME, DRIVER_PHONE)
    vehicle_id = _add_vehicle(client, carrier_id, "УЧЕБ 401", "TESTVIN00000000041")
    item = _upload_item(client, carrier_id, "M-STS", vehicle_id=vehicle_id)
    file_id = item["file_id"]
    assert file_id
    return carrier_id, vehicle_id, driver_id, int(file_id)


def _refused_html(reply) -> bool:
    """HTML-маршруты отвечают 403 напрямую либо редиректом err=role (на экран)."""
    if reply.status_code in (401, 403):
        return True
    return reply.status_code == 303 and "err=role" in (reply.headers.get("location") or "")


def _cookie_token(client) -> str:
    client.get("/health")
    return client.cookies["delo_csrf"]


def test_off_mode_fleet_file_requires_human(off_client):
    _, _, _, file_id = _carrier_with_upload(off_client)
    url = f"/fleet-files/{file_id}"

    # AUTH_MODE=off: личности нет — нужен вход.
    assert off_client.get(url).status_code == 401
    # Секрет шлюза не заменяет человека.
    assert off_client.get(url, headers=HEADERS).status_code == 403


def test_proxy_mode_without_basic_denies_pdn_and_writes(proxy_client):
    carrier_id, vehicle_id, driver_id, file_id = _carrier_with_upload(proxy_client)

    # Файлы: без Basic — 401, секрет шлюза — 403.
    assert proxy_client.get(f"/fleet-files/{file_id}", headers=GATE_HEADERS).status_code == 401
    assert proxy_client.get(f"/fleet-files/{file_id}", headers={**GATE_HEADERS, **HEADERS}).status_code == 403

    # Водители (ПДн) и карточка водителя без личности не отдаются.
    assert proxy_client.get("/drivers", headers=GATE_HEADERS).status_code == 401
    assert proxy_client.get(
        f"/carriers/{carrier_id}/drivers/{driver_id}", headers=GATE_HEADERS
    ).status_code == 401

    # PDF карточки перевозчика содержит ПДн водителя — без личности 401.
    assert proxy_client.get(
        f"/carriers/{carrier_id}/kartochka.pdf?vehicle_id={vehicle_id}&driver_id={driver_id}",
        headers=GATE_HEADERS,
    ).status_code == 401

    # Экран карточки открывается, но список водителей и их телефоны скрыты.
    page = proxy_client.get(f"/carriers/{carrier_id}", headers=GATE_HEADERS)
    assert page.status_code == 200, page.text
    assert DRIVER_NAME not in page.text
    assert DRIVER_PHONE not in page.text

    # Записи без личности: экспадрес и новая карточка — отказ, а не «тихо сохранили».
    token = _cookie_token(proxy_client)
    expeditor = proxy_client.post(
        "/carriers/expeditor",
        headers=GATE_HEADERS,
        data={"csrf": token, "name": "Чужое имя"},
        follow_redirects=False,
    )
    assert _refused_html(expeditor), expeditor.text
    created = proxy_client.post(
        "/carriers",
        headers=GATE_HEADERS,
        data={
            "csrf": token,
            "name": "ИП Без Входа",
            "kind": "ip",
            "inn": "000000000042",
            "ogrn": "000000000000042",
            "phone": "+7 900 000-00-42",
        },
        follow_redirects=False,
    )
    assert _refused_html(created), created.text
    db = proxy_client.app.state.db
    assert db.one("SELECT COUNT(*) AS n FROM carriers WHERE name = 'ИП Без Входа'")["n"] == 0
    assert db.one("SELECT name FROM expeditor WHERE id = 1")["name"] == ""


# ---------------------------------------------------------------------------
# CSRF на человеческих мутирующих /api/*: Content-Type, Origin, Sec-Fetch-Site.
# ---------------------------------------------------------------------------


def test_human_api_requires_json_and_same_origin(client):
    _add_user(client, "disp_a", "dispatcher")
    carrier_id = _new_carrier(client, "ИП Цсрф Тест", "000000000043", "000000000000043", owner="disp_a")
    vehicle_id = _add_vehicle(client, carrier_id, "УЧЕБ 403", "TESTVIN00000000043")
    item = _item(_service_view(client, carrier_id, vehicle_id=vehicle_id), "M-STS")

    auth = ("disp_a", PASSWORD)
    requests = (
        ("patch", f"/api/carriers/{carrier_id}/checklist/items/{item['id']}", {"status": "green"}),
        ("post", f"/api/carriers/{carrier_id}/checklist/ati-absent", {"ati_absent": True}),
    )
    for method, url, body in requests:
        send = client.patch if method == "patch" else client.post

        # Простая форма и «почти JSON» не проходят.
        for media in ("text/plain", "application/json-patch+json"):
            bad = send(url, auth=auth, content=b"{}", headers={"Content-Type": media})
            assert bad.status_code == 415, (media, bad.text)

        # Чужой Origin — 403.
        evil = send(url, auth=auth, json=body, headers={"Origin": EVIL_ORIGIN})
        assert evil.status_code == 403, evil.text

        # Межсайтовый запрос — 403 даже без Origin.
        cross = send(url, auth=auth, json=body, headers={"Sec-Fetch-Site": "cross-site"})
        assert cross.status_code == 403, cross.text

        # Свой Origin и application/json — единственный проход.
        good = send(url, auth=auth, json=body, headers={"Origin": SAME_ORIGIN})
        assert good.status_code == 200, good.text

    final = _service_view(client, carrier_id, vehicle_id=vehicle_id)
    assert _item(final, "M-STS")["status"] == "green"
    assert final["ati_absent"] is True


# ---------------------------------------------------------------------------
# POST ACL экранов carrier_pages.py: чужой перевозчик и чужая заявка.
# ---------------------------------------------------------------------------


def _package_with_login(client, login: str) -> dict:
    package = client.post(
        "/s/inbound/doc",
        headers=HEADERS,
        json={"source": "manual", "text": f"учебная заявка {login}"},
    ).json()
    with client.app.state.db.tx() as conn:
        conn.execute("UPDATE packages SET dispatcher_login = ? WHERE id = ?", (login, package["id"]))
    return package


def _vehicle_payload(plate: str, vin: str) -> dict:
    return {
        "make_model": "УЧЕБНЫЙ ФУРГОН",
        "body": "тент",
        "volume": "10 м³",
        "loading": "задняя",
        "plate": plate,
        "trailer_plate": "",
        "vin": vin,
        "sts_series": "00 00",
        "sts_number": "000404",
    }


def _driver_form_payload() -> dict:
    return {
        "name": DRIVER_NAME,
        "birth_date": "1990-01-01",
        "phone": DRIVER_PHONE,
        "passport_series": "00 00",
        "passport_number": "000404",
        "consent": "1",
    }


def test_foreign_dispatcher_cannot_post_to_other_carrier_or_package(client):
    _add_user(client, "disp_a", "dispatcher")
    _add_user(client, "disp_b", "dispatcher")

    a = _new_carrier(client, "ИП Альфа Пост", "000000000044", "000000000000044", owner="disp_a")
    b = _new_carrier(client, "ИП Бета Пост", "000000000045", "000000000000045", owner="disp_b")
    va = _add_vehicle(client, a, "УЧЕБ 404", "TESTVIN00000000044")
    vb = _add_vehicle(client, b, "УЧЕБ 405", "TESTVIN00000000045")
    da = _add_driver(client, a, DRIVER_NAME, DRIVER_PHONE)
    db_id = _add_driver(client, b, "Тестов Бета", "+7 900 000-99-78")

    own_package = _package_with_login(client, "disp_b")
    foreign_package = _package_with_login(client, "disp_a")

    db = client.app.state.db
    token = _cookie_token(client)
    auth_b = ("disp_b", PASSWORD)

    vehicles_before = db.one("SELECT COUNT(*) AS n FROM vehicles WHERE carrier_id = ?", (a,))["n"]
    drivers_before = db.one("SELECT COUNT(*) AS n FROM drivers WHERE carrier_id = ?", (a,))["n"]
    files_before = db.one("SELECT COUNT(*) AS n FROM fleet_files WHERE owner_kind = 'carrier' AND owner_id = ?", (a,))["n"]
    tracks_before = db.one("SELECT COUNT(*) AS n FROM package_doc_tracks WHERE package_id = ?", (foreign_package["id"],))["n"]
    notes_before = db.one("SELECT COUNT(*) AS n FROM negotiations WHERE package_id = ?", (foreign_package["id"],))["n"]

    # Редактирование и удаление чужой карточки.
    edit = client.post(
        f"/carriers/{a}",
        auth=auth_b,
        data={"csrf": token, "name": "ВЗЛОМ"},
        follow_redirects=False,
    )
    assert _refused_html(edit), edit.text
    assert db.one("SELECT name FROM carriers WHERE id = ?", (a,))["name"] == "ИП Альфа Пост"

    deleted = client.post(
        f"/carriers/{a}/delete",
        auth=auth_b,
        data={"csrf": token},
        follow_redirects=False,
    )
    assert _refused_html(deleted), deleted.text
    assert db.one("SELECT id FROM carriers WHERE id = ?", (a,)) is not None

    # Добавление ТС: и через карточку, и через общий экран.
    add_vehicle = client.post(
        f"/carriers/{a}/vehicles",
        auth=auth_b,
        data={"csrf": token, "carrier_id": str(a), **_vehicle_payload("УЧЕБ 406", "TESTVIN00000000046")},
        follow_redirects=False,
    )
    assert _refused_html(add_vehicle), add_vehicle.text
    global_vehicle = client.post(
        "/vehicles",
        auth=auth_b,
        data={"csrf": token, "carrier_id": str(a), **_vehicle_payload("УЧЕБ 407", "TESTVIN00000000047")},
        follow_redirects=False,
    )
    assert _refused_html(global_vehicle), global_vehicle.text
    assert db.one("SELECT COUNT(*) AS n FROM vehicles WHERE carrier_id = ?", (a,))["n"] == vehicles_before

    # Добавление водителя в чужую карточку.
    add_driver = client.post(
        "/drivers",
        auth=auth_b,
        data={"csrf": token, "carrier_id": str(a), **_driver_form_payload()},
        follow_redirects=False,
    )
    assert _refused_html(add_driver), add_driver.text
    assert db.one("SELECT COUNT(*) AS n FROM drivers WHERE carrier_id = ?", (a,))["n"] == drivers_before

    # Загрузка скана в чужую карточку.
    upload = client.post(
        f"/carriers/{a}/files",
        auth=auth_b,
        data={"csrf": token, "kind": "doc"},
        files={"file": ("УЧЕБНОЕ.png", TRAINING_PNG, "image/png")},
        follow_redirects=False,
    )
    assert _refused_html(upload), upload.text
    assert db.one("SELECT COUNT(*) AS n FROM fleet_files WHERE owner_kind = 'carrier' AND owner_id = ?", (a,))["n"] == files_before

    # Чужого перевозчика к своей заявке не привязать.
    assign = client.post(
        f"/packages/{own_package['id']}/assign",
        auth=auth_b,
        data={
            "csrf": token,
            "carrier_id": str(a),
            "vehicle_id": str(va),
            "driver_id": str(da),
        },
        follow_redirects=False,
    )
    assert _refused_html(assign), assign.text
    fresh = db.one("SELECT carrier_id, vehicle_id, driver_id FROM packages WHERE id = ?", (own_package["id"],))
    assert fresh["carrier_id"] is None and fresh["vehicle_id"] is None and fresh["driver_id"] is None

    # В чужую заявку: трекер и переговоры.
    track = client.post(
        f"/packages/{foreign_package['id']}/tracks",
        auth=auth_b,
        data={"csrf": token, "recipient": "driver", "status": "received", "channel": "max"},
        follow_redirects=False,
    )
    assert _refused_html(track), track.text
    assert db.one("SELECT COUNT(*) AS n FROM package_doc_tracks WHERE package_id = ?", (foreign_package["id"],))["n"] == tracks_before

    note = client.post(
        f"/packages/{foreign_package['id']}/negotiations",
        auth=auth_b,
        data={"csrf": token, "text": "чужая заметка"},
        follow_redirects=False,
    )
    assert _refused_html(note), note.text
    assert db.one("SELECT COUNT(*) AS n FROM negotiations WHERE package_id = ?", (foreign_package["id"],))["n"] == notes_before

    # Свои данные остаются нетронутыми (контроль, что deny не «съел» лишнее).
    assert db.one("SELECT carrier_id FROM vehicles WHERE id = ?", (vb,))["carrier_id"] == b
    assert db.one("SELECT carrier_id FROM drivers WHERE id = ?", (db_id,))["carrier_id"] == b


# ---------------------------------------------------------------------------
# Собранный PDF закреплён за перевозчиком на момент сборки.
# ---------------------------------------------------------------------------


def test_kartochka_pdf_stays_with_carrier_at_build_time(client):
    _add_user(client, "disp_a", "dispatcher")
    _add_user(client, "disp_b", "dispatcher")

    a = _new_carrier(client, "ИП Альфа ПДФ", "000000000046", "000000000000046", owner="disp_a")
    b = _new_carrier(client, "ИП Бета ПДФ", "000000000047", "000000000000047", owner="disp_b")
    va = _add_vehicle(client, a, "УЧЕБ 408", "TESTVIN00000000048")
    vb = _add_vehicle(client, b, "УЧЕБ 409", "TESTVIN00000000049")
    da = _add_driver(client, a, DRIVER_NAME, DRIVER_PHONE)
    db_id = _add_driver(client, b, "Тестов Бета", "+7 900 000-99-79")

    package = client.post(
        "/s/inbound/doc", headers=HEADERS, json={"source": "manual", "text": "учебная заявка на PDF"}
    ).json()

    assigned = client.post(
        f"/s/packages/{package['id']}/assign",
        headers=HEADERS,
        json={"carrier_id": a, "vehicle_id": va, "driver_id": da},
    )
    assert assigned.status_code == 200, assigned.text

    pdf = client.post(f"/s/packages/{package['id']}/kartochka.pdf", headers=HEADERS, json={"actor": "тест"})
    assert pdf.status_code == 200, pdf.text
    assert pdf.headers["content-type"].startswith("application/pdf")

    db = client.app.state.db
    row = db.one(
        "SELECT id, carrier_id FROM files WHERE package_id = ? AND stored_name LIKE ?",
        (package["id"], "%kartochka-perevozchika%"),
    )
    assert row is not None
    assert row["carrier_id"] == a
    file_id = int(row["id"])

    # Меняем перевозчика заявки на b под админом.
    admin = (ADMIN, ADMIN_PASSWORD)
    token = _cookie_token(client)
    moved = client.post(
        f"/packages/{package['id']}/assign",
        auth=admin,
        data={"csrf": token, "carrier_id": str(b), "vehicle_id": str(vb), "driver_id": str(db_id)},
        follow_redirects=False,
    )
    assert moved.status_code == 303, moved.text
    assert db.one("SELECT carrier_id FROM packages WHERE id = ?", (package["id"],))["carrier_id"] == b
    # Владелец старого PDF не переписан.
    assert db.one("SELECT carrier_id FROM files WHERE id = ?", (file_id,))["carrier_id"] == a

    # Старый PDF по-прежнему принадлежит a: b — 403, a и админ — 200.
    assert client.get(f"/files/{file_id}", auth=("disp_b", PASSWORD)).status_code == 403
    assert client.get(f"/files/{file_id}", auth=("disp_a", PASSWORD)).status_code == 200
    assert client.get(f"/files/{file_id}", auth=admin).status_code == 200


# ---------------------------------------------------------------------------
# Миграция старой БД без AUTOINCREMENT: id не переиспользуются, сироты удалены.
# ---------------------------------------------------------------------------


def test_old_database_without_autoincrement_migrates(env, tmp_path):
    settings = Settings.from_env()
    path = settings.sqlite_path
    old_schema = SCHEMA.replace("AUTOINCREMENT", "")

    raw = sqlite3.connect(path)
    try:
        raw.executescript(old_schema)
        raw.execute(
            "INSERT INTO carriers (id, name, kind, inn, ogrn, phone, email, created_at, updated_at)"
            " VALUES (1, 'ИП Старый', 'ip', '000000000051', '000000000000051', '+7 900 000-00-51', '', ?, ?)",
            (MOMENT, MOMENT),
        )
        raw.execute(
            "INSERT INTO carriers (id, name, kind, inn, ogrn, phone, email, created_at, updated_at)"
            " VALUES (2, 'ИП Удаляемый', 'ip', '000000000052', '000000000000052', '+7 900 000-00-52', '', ?, ?)",
            (MOMENT, MOMENT),
        )
        raw.execute(
            "INSERT INTO vehicles (id, carrier_id, make_model, body, volume, loading, plate, vin,"
            " sts_series, sts_number, created_at, updated_at)"
            " VALUES (10, 1, 'УЧЕБНЫЙ ФУРГОН', 'тент', '10 м³', 'задняя', 'УЧЕБ 501',"
            " 'TESTVIN00000000051', '00 00', '000501', ?, ?)",
            (MOMENT, MOMENT),
        )
        raw.execute(
            "INSERT INTO drivers (id, carrier_id, name, phone, created_at, updated_at)"
            " VALUES (20, 1, 'Тестов Старый', '+7 900 000-51-01', ?, ?)",
            (MOMENT, MOMENT),
        )
        raw.execute(
            "INSERT INTO fleet_files (id, owner_kind, owner_id, file_kind, stored_name,"
            " original_name, content_type, size, created_at)"
            " VALUES (30, 'carrier', 1, 'doc', 'fleet/carrier/1/doc_old.pdf',"
            " 'old.pdf', 'application/pdf', 3, ?)",
            (MOMENT,),
        )
        # Живой пункт чек-листа и осиротевший (владельца уже нет).
        raw.execute(
            "INSERT INTO checklist_items (id, owner_type, owner_id, code, required, status,"
            " created_at, updated_at) VALUES (1, 'carrier', 1, 'C-ATI', 'yes', 'green', ?, ?)",
            (MOMENT, MOMENT),
        )
        raw.execute(
            "INSERT INTO checklist_items (id, owner_type, owner_id, code, required, status,"
            " created_at, updated_at) VALUES (2, 'driver', 999999, 'V-LICENSE', 'yes', 'green', ?, ?)",
            (MOMENT, MOMENT),
        )
        raw.commit()
    finally:
        raw.close()

    db = Database(settings)
    db.init()

    # Все четыре таблицы пересобраны с AUTOINCREMENT.
    for table in ("carriers", "vehicles", "drivers", "fleet_files"):
        row = db.one("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,))
        assert row is not None, table
        assert "AUTOINCREMENT" in row["sql"].upper(), (table, row["sql"])

    # Существующие id и данные сохранены.
    assert db.one("SELECT name FROM carriers WHERE id = 1")["name"] == "ИП Старый"
    assert db.one("SELECT plate FROM vehicles WHERE id = 10")["plate"] == "УЧЕБ 501"
    assert db.one("SELECT name FROM drivers WHERE id = 20")["name"] == "Тестов Старый"
    assert db.one("SELECT original_name FROM fleet_files WHERE id = 30")["original_name"] == "old.pdf"
    assert db.one("SELECT status FROM checklist_items WHERE id = 1")["status"] == "green"

    # Осиротевший пункт удалён, живой остался.
    assert db.one("SELECT id FROM checklist_items WHERE owner_type = 'driver' AND owner_id = 999999") is None
    assert db.one("SELECT id FROM checklist_items WHERE id = 1") is not None

    # После удаления самого большого id новый получает id > старого (не переиспользуется).
    with db.tx() as conn:
        delete_carrier(conn, db.data_dir, 2)
        made = create_carrier(
            conn,
            {
                "name": "ИП Новый",
                "kind": "ip",
                "inn": "000000000053",
                "ogrn": "000000000000053",
                "phone": "+7 900 000-00-53",
                "email": "",
            },
            MOMENT,
        )
    assert int(made["id"]) > 2
    assert db.one("SELECT name FROM carriers WHERE id = 1")["name"] == "ИП Старый"
    assert db.one("SELECT id FROM fleet_files WHERE id = 30") is not None


# ---------------------------------------------------------------------------
# Ручные green/rejected не снимаются сервисным PATCH /s/* без нового файла.
# ---------------------------------------------------------------------------


def test_service_patch_keeps_manual_green_and_rejected(client):
    _add_user(client, "disp_a", "dispatcher")
    carrier_id = _new_carrier(client, "ИП Ручной Тест", "000000000054", "000000000000054", owner="disp_a")
    vehicle_id = _add_vehicle(client, carrier_id, "УЧЕБ 410", "TESTVIN00000000050")
    item_id = _item(_service_view(client, carrier_id, vehicle_id=vehicle_id), "M-STS")["id"]

    auth = ("disp_a", PASSWORD)
    human_url = f"/api/carriers/{carrier_id}/checklist/items/{item_id}"
    service_url = f"/s/carriers/{carrier_id}/checklist/items/{item_id}"

    green = client.patch(human_url, auth=auth, json={"status": "green"})
    assert green.status_code == 200, green.text
    assert _item(green.json(), "M-STS")["reviewed_by"] == _user_id(client, "disp_a")

    blocked = client.patch(service_url, headers=HEADERS, json={"status": "review"})
    assert blocked.status_code == 409, blocked.text
    view = _service_view(client, carrier_id, vehicle_id=vehicle_id)
    assert _item(view, "M-STS")["status"] == "green"
    assert _item(view, "M-STS")["reviewed_by"] == _user_id(client, "disp_a")

    rejected = client.patch(human_url, auth=auth, json={"status": "rejected", "note": "нечитаемо"})
    assert rejected.status_code == 200, rejected.text
    assert _item(rejected.json(), "M-STS")["reviewed_by"] == _user_id(client, "disp_a")

    blocked = client.patch(service_url, headers=HEADERS, json={"status": "received"})
    assert blocked.status_code == 409, blocked.text
    view = _service_view(client, carrier_id, vehicle_id=vehicle_id)
    kept = _item(view, "M-STS")
    assert kept["status"] == "rejected"
    assert kept["reviewed_by"] == _user_id(client, "disp_a")
    assert kept["note"] == "нечитаемо"


# ---------------------------------------------------------------------------
# Экран сделки: оператор и чужой диспетчер не видят ФИО/телефон водителя.
# ---------------------------------------------------------------------------


def test_deal_screen_hides_driver_pd_from_operator_and_foreign_dispatcher(client):
    _add_user(client, "disp_a", "dispatcher")
    _add_user(client, "disp_b", "dispatcher")
    _add_user(client, "oper", "operator")

    a = _new_carrier(client, "ИП Экран Тест", "000000000055", "000000000000055", owner="disp_a")
    va = _add_vehicle(client, a, "УЧЕБ 411", "TESTVIN00000000052")
    da = _add_driver(client, a, DRIVER_NAME, DRIVER_PHONE)

    package = _package_with_login(client, "disp_a")
    assigned = client.post(
        f"/s/packages/{package['id']}/assign",
        headers=HEADERS,
        json={"carrier_id": a, "vehicle_id": va, "driver_id": da},
    )
    assert assigned.status_code == 200, assigned.text

    # Телефон на экране берётся из карточки-стороны водителя, а ФИО — из заявки.
    with client.app.state.db.tx() as conn:
        party_id = conn.execute(
            """INSERT INTO parties (kind, name, phone, phone_key, created_at, updated_at)
               VALUES ('driver', ?, ?, '79000009977', ?, ?)""",
            (DRIVER_NAME, DRIVER_PHONE, MOMENT, MOMENT),
        ).lastrowid
        conn.execute(
            "UPDATE packages SET driver_party_id = ? WHERE id = ?",
            (int(party_id), package["id"]),
        )

    # Свой диспетчер видит водителя (контроль, что данные вообще есть на экране).
    own = client.get(f"/packages/{package['id']}", auth=("disp_a", PASSWORD))
    assert own.status_code == 200, own.text
    assert DRIVER_NAME in own.text
    assert DRIVER_PHONE in own.text

    # Чужой диспетчер — 403 на чужую заявку.
    assert client.get(f"/packages/{package['id']}", auth=("disp_b", PASSWORD)).status_code == 403

    # Оператор заявку видит, но без ФИО, телефона, ссылки на карточку водителя и статусов сканов.
    shown = client.get(f"/packages/{package['id']}", auth=("oper", PASSWORD))
    assert shown.status_code == 200, shown.text
    assert DRIVER_NAME not in shown.text
    assert DRIVER_PHONE not in shown.text
    assert f"/parties/{party_id}" not in shown.text
    assert "badge missing" not in shown.text

    # Прямой переход на карточку водителя-партии и его сканы для оператора и чужого диспетчера — 403.
    assert client.get(f"/parties/{party_id}", auth=("oper", PASSWORD)).status_code == 403
    assert client.get(f"/parties/{party_id}", auth=("disp_b", PASSWORD)).status_code == 403
    assert client.get(f"/parties/{party_id}/scans/passport", auth=("oper", PASSWORD)).status_code == 403
    assert client.get(f"/parties/{party_id}/scans/passport", auth=("disp_b", PASSWORD)).status_code == 403
    assert client.get(f"/parties/{party_id}", auth=("disp_a", PASSWORD)).status_code == 200


def test_legacy_kartochka_pdf_without_carrier_id_admin_only(client):
    _add_user(client, "disp_a", "dispatcher")
    _add_user(client, "disp_b", "dispatcher")
    _add_user(client, "oper", "operator")
    a = _new_carrier(client, "ИП Альфа Легаси", "000000000051", "000000000000051", owner="disp_a")
    b = _new_carrier(client, "ИП Бета Легаси", "000000000052", "000000000000052", owner="disp_b")
    va = _add_vehicle(client, a, "УЧЕБ 501", "TESTVIN00000000051")
    vb = _add_vehicle(client, b, "УЧЕБ 502", "TESTVIN00000000052")
    da = _add_driver(client, a, DRIVER_NAME, DRIVER_PHONE)
    db_id = _add_driver(client, b, "Тестов Бета Легаси", "+7 900 000-99-52")
    package = _package_with_login(client, "disp_a")
    assert client.post(
        f"/s/packages/{package['id']}/assign",
        headers=HEADERS,
        json={"carrier_id": a, "vehicle_id": va, "driver_id": da},
    ).status_code == 200
    assert client.post(
        f"/s/packages/{package['id']}/kartochka.pdf",
        headers=HEADERS,
        json={"actor": "test"},
    ).status_code == 200
    # Симулируем унаследованный PDF из базы до миграции: без подтверждённого водителя и перевозчика.
    with client.app.state.db.tx() as conn:
        row = conn.execute(
            "SELECT id FROM files WHERE package_id = ? AND stored_name LIKE '%kartochka-perevozchika%'",
            (package["id"],),
        ).fetchone()
        assert row is not None
        file_id = int(row["id"])
        conn.execute("UPDATE files SET carrier_id = NULL, driver_id = NULL WHERE id = ?", (file_id,))
    # Смена перевозчика НЕ должна присваивать старому PDF неподтверждённого владельца.
    assert client.post(
        f"/s/packages/{package['id']}/assign",
        headers=HEADERS,
        json={"carrier_id": b, "vehicle_id": vb, "driver_id": db_id},
    ).status_code == 200
    assert client.app.state.db.one("SELECT carrier_id FROM files WHERE id = ?", (file_id,))["carrier_id"] is None
    # N1-3 r3: старый PDF без driver_id / carrier_id закрыт для ВСЕХ, включая admin, до пересборки.
    assert client.get(f"/files/{file_id}", auth=("disp_a", PASSWORD)).status_code == 403
    assert client.get(f"/files/{file_id}", auth=("disp_b", PASSWORD)).status_code == 403
    assert client.get(f"/files/{file_id}", auth=("oper", PASSWORD)).status_code == 403
    assert client.get(f"/files/{file_id}", auth=(ADMIN, ADMIN_PASSWORD)).status_code == 403

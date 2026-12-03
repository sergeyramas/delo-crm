"""C1: водитель без документов. Только учебные данные."""

from __future__ import annotations

from app.checklist import TRAINING_PNG
from tests.conftest import SECRET

HEADERS = {"X-Inbound-Secret": SECRET}

NAME = "Тестов Тест Тестович"
SELF_NAME = "Учебный Водитель Тестов"
PHONE = "+7 900 000-00-00"


def _carrier(client, inn="000000000501"):
    reply = client.post(
        "/s/carriers",
        headers=HEADERS,
        json={
            "name": "ИП Учебный Перевозчик",
            "kind": "ip",
            "inn": inn,
            "ogrn": "000000000000001",
            "phone": PHONE,
            "email": "",
        },
    )
    assert reply.status_code == 200, reply.text
    return reply.json()["id"]


def _driver(client, carrier_id, **data):
    return client.post(
        f"/s/carriers/{carrier_id}/drivers",
        headers=HEADERS,
        json=data,
    )


def _get(client, carrier_id, driver_id):
    reply = client.get(
        f"/s/carriers/{carrier_id}/checklist",
        headers=HEADERS,
        params={"driver_id": driver_id},
    )
    assert reply.status_code == 200, reply.text
    return reply.json()


def _upload(client, carrier_id, code, driver_id):
    return client.post(
        f"/s/carriers/{carrier_id}/checklist/items/{code}/file",
        headers=HEADERS,
        data={"driver_id": str(driver_id)},
        files={"file": ("УЧЕБНОЕ.png", TRAINING_PNG, "image/png")},
    )


def _patch(client, carrier_id, item_id, status, actor=None, auth=None):
    payload = {"status": status}
    if actor is not None:
        payload["actor"] = actor
    kwargs = {"headers": HEADERS, "json": payload}
    if auth:
        kwargs["auth"] = auth
    return client.patch(
        f"/s/carriers/{carrier_id}/checklist/items/{item_id}",
        **kwargs,
    )


def _item(view, code):
    for item in view["items"]:
        if item["code"] == code:
            return item
    raise AssertionError(f"нет пункта {code}")


def _driver_count(client, carrier_id):
    return client.app.state.db.one(
        "SELECT COUNT(*) AS n FROM drivers WHERE carrier_id = ?",
        (carrier_id,),
    )["n"]


def test_create_driver_without_documents(client):
    carrier_id = _carrier(client)
    reply = _driver(client, carrier_id, name=NAME)
    assert reply.status_code == 201, reply.text
    body = reply.json()
    assert body["id"]
    assert body["name"] == NAME
    assert body["consent"] is False
    assert body["user_is_carrier"] is False
    for key in (
        "birth_date",
        "phone",
        "passport_series",
        "passport_number",
        "passport_issued_by",
        "passport_issued_at",
        "passport_dept_code",
        "license_series",
        "license_number",
        "license_issued_at",
        "license_issued_by",
        "license_valid_until",
        "license_categories",
    ):
        assert body[key] == "", key

    view = _get(client, carrier_id, body["id"])
    assert view["items"]
    assert all(item["status"] == "empty" for item in view["items"])
    assert view["counter"]["x"] == 0
    assert view["counter"]["n"] > 0
    assert view["counter"]["label"] == f"0 из {view['counter']['n']}"


def test_upload_license_reaches_review(client):
    carrier_id = _carrier(client)
    driver_id = _driver(client, carrier_id, name=NAME).json()["id"]

    reply = _upload(client, carrier_id, "V-LICENSE", driver_id)
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert _item(body, "V-LICENSE")["status"] == "review"
    assert body["counter"]["x"] == 0


def test_passport_upload_requires_consent(client):
    carrier_id = _carrier(client)
    driver_id = _driver(client, carrier_id, name=NAME).json()["id"]

    reply = _upload(client, carrier_id, "V-PASSPORT", driver_id)
    assert reply.status_code == 409, reply.text
    assert "соглас" in reply.json()["error"].lower()

    view = _get(client, carrier_id, driver_id)
    assert _item(view, "V-PASSPORT")["status"] == "empty"
    files = client.app.state.db.one(
        "SELECT COUNT(*) AS n FROM fleet_files WHERE owner_kind = 'driver' AND owner_id = ?",
        (driver_id,),
    )
    assert files["n"] == 0


def test_gateway_bot_cannot_set_green(client):
    carrier_id = _carrier(client)
    driver_id = _driver(client, carrier_id, name=NAME).json()["id"]
    uploaded = _upload(client, carrier_id, "V-LICENSE", driver_id).json()
    item = _item(uploaded, "V-LICENSE")
    fake = {"kind": "human", "id": "test-dispatcher", "role": "dispatcher"}

    on_api = client.patch(
        f"/api/carriers/{carrier_id}/checklist/items/{item['id']}",
        headers=HEADERS,
        json={"status": "green", "actor": fake},
    )
    assert on_api.status_code == 403, on_api.text

    on_service = client.patch(
        f"/s/carriers/{carrier_id}/checklist/items/{item['id']}",
        headers=HEADERS,
        json={"status": "green"},
    )
    assert on_service.status_code == 403, on_service.text

    view = _get(client, carrier_id, driver_id)
    assert _item(view, "V-LICENSE")["status"] == "review"
    assert _item(view, "V-LICENSE")["reviewed_by"] == ""
    assert view["counter"]["x"] == uploaded["counter"]["x"]


def test_dedup_by_name_and_self_driven(client):
    carrier_id = _carrier(client)
    first = _driver(client, carrier_id, name=NAME)
    assert first.status_code == 201, first.text
    again = _driver(client, carrier_id, name="  ТЕСТОВ\u00a0 ТЕСТ\t ТЕСТОВИЧ  ")
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["name"] == NAME
    assert _driver_count(client, carrier_id) == 1

    other_id = _carrier(client, inn="000000000502")
    self_first = _driver(client, other_id, name=SELF_NAME, user_is_carrier=1)
    assert self_first.status_code == 201, self_first.text
    self_again = _driver(client, other_id, name="Другой Водитель Тестов", user_is_carrier=1)
    assert self_again.status_code == 200, self_again.text
    assert self_again.json()["id"] == self_first.json()["id"]
    assert _driver_count(client, other_id) == 1

    hired = _driver(client, other_id, name=SELF_NAME)
    assert hired.status_code == 200, hired.text
    assert hired.json()["id"] == self_first.json()["id"]
    assert _driver_count(client, other_id) == 1


def test_dedup_hired_then_self_driven(client):
    carrier_id = _carrier(client)
    hired = _driver(client, carrier_id, name=NAME)
    assert hired.status_code == 201, hired.text

    same = _driver(client, carrier_id, name="  тестов   ТЕСТ тестович ", user_is_carrier=1)
    assert same.status_code == 200, same.text
    assert same.json()["id"] == hired.json()["id"]
    assert same.json()["user_is_carrier"] is True
    first, promoted = hired.json(), same.json()
    for key, value in first.items():
        if key == "user_is_carrier":
            continue
        assert promoted[key] == value, key
    assert _driver_count(client, carrier_id) == 1


def test_dedup_treats_yo_as_ye(client):
    carrier_id = _carrier(client)
    first = _driver(client, carrier_id, name="Тёстов Тест Тестович")
    assert first.status_code == 201, first.text

    same = _driver(client, carrier_id, name="Тестов Тест Тестович")
    assert same.status_code == 200, same.text
    assert same.json()["id"] == first.json()["id"]
    assert _driver_count(client, carrier_id) == 1

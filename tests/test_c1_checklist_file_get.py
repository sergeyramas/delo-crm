"""C1: GET файла пункта чек-листа. Только учебные данные."""

from __future__ import annotations

import logging

from app.checklist import TRAINING_PNG
from tests.conftest import SECRET

HEADERS = {"X-Inbound-Secret": SECRET}
NAME = "Тестов Тест Тестович"
PHONE = "+7 900 000-00-00"


def _carrier(client, inn="000000000701"):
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


def _driver(client, carrier_id):
    reply = client.post(
        f"/s/carriers/{carrier_id}/drivers",
        headers=HEADERS,
        json={"name": NAME},
    )
    assert reply.status_code == 201, reply.text
    return reply.json()["id"]


def _upload(client, carrier_id, code, driver_id):
    return client.post(
        f"/s/carriers/{carrier_id}/checklist/items/{code}/file",
        headers=HEADERS,
        data={"driver_id": str(driver_id)},
        files={"file": ("УЧЕБНОЕ.png", TRAINING_PNG, "image/png")},
    )


def _view(client, carrier_id, driver_id):
    reply = client.get(
        f"/s/carriers/{carrier_id}/checklist",
        headers=HEADERS,
        params={"driver_id": driver_id},
    )
    assert reply.status_code == 200, reply.text
    return reply.json()


def _item(view, code):
    for item in view["items"]:
        if item["code"] == code:
            return item
    raise AssertionError(f"нет пункта {code}")


def _file_url(carrier_id, item_id):
    return f"/s/carriers/{carrier_id}/checklist/items/{item_id}/file"


def _stored_name(client, item):
    row = client.app.state.db.one(
        "SELECT stored_name FROM fleet_files WHERE id = ?",
        (item["file_id"],),
    )
    assert row is not None
    return row["stored_name"]


def test_file_get_requires_secret(client):
    carrier_id = _carrier(client)
    driver_id = _driver(client, carrier_id)
    item = _item(_view(client, carrier_id, driver_id), "V-LICENSE")

    assert client.get(_file_url(carrier_id, item["id"])).status_code == 401
    bad = client.get(_file_url(carrier_id, item["id"]), headers={"X-Inbound-Secret": "wrong-secret-value"})
    assert bad.status_code == 401


def test_foreign_item_is_neutral_404(client):
    carrier_a = _carrier(client, inn="000000000702")
    driver_a = _driver(client, carrier_a)
    uploaded = _upload(client, carrier_a, "V-LICENSE", driver_a)
    assert uploaded.status_code == 200, uploaded.text
    item_a = _item(uploaded.json(), "V-LICENSE")

    carrier_b = _carrier(client, inn="000000000703")
    reply = client.get(_file_url(carrier_b, item_a["id"]), headers=HEADERS)
    assert reply.status_code == 404
    assert reply.content != TRAINING_PNG
    assert reply.json()["error"] == "Файл не найден."


def test_item_without_file_is_404(client):
    carrier_id = _carrier(client)
    driver_id = _driver(client, carrier_id)
    item = _item(_view(client, carrier_id, driver_id), "V-LICENSE")
    assert item["file_id"] is None

    reply = client.get(_file_url(carrier_id, item["id"]), headers=HEADERS)
    assert reply.status_code == 404
    assert reply.json()["error"] == "Файл не найден."


def test_traversal_and_symlink_outside_storage_are_404(client):
    carrier_id = _carrier(client)
    driver_id = _driver(client, carrier_id)
    uploaded = _upload(client, carrier_id, "V-LICENSE", driver_id)
    assert uploaded.status_code == 200, uploaded.text
    item = _item(uploaded.json(), "V-LICENSE")

    with client.app.state.db.tx() as conn:
        conn.execute(
            "UPDATE fleet_files SET stored_name = ? WHERE id = ?",
            ("../../etc/passwd", item["file_id"]),
        )
    traversal = client.get(_file_url(carrier_id, item["id"]), headers=HEADERS)
    assert traversal.status_code == 404
    assert traversal.content != TRAINING_PNG

    data_dir = client.app.state.db.data_dir
    outside = data_dir / "outside.png"
    outside.write_bytes(TRAINING_PNG)
    link = data_dir / "files" / "evil-link.png"
    link.symlink_to(outside)
    with client.app.state.db.tx() as conn:
        conn.execute(
            "UPDATE fleet_files SET stored_name = ? WHERE id = ?",
            ("evil-link.png", item["file_id"]),
        )
    symlink = client.get(_file_url(carrier_id, item["id"]), headers=HEADERS)
    assert symlink.status_code == 404
    assert symlink.content != TRAINING_PNG


def test_successful_file_get_keeps_status_and_headers(client):
    carrier_id = _carrier(client)
    driver_id = _driver(client, carrier_id)
    uploaded = _upload(client, carrier_id, "V-LICENSE", driver_id)
    assert uploaded.status_code == 200, uploaded.text
    body = uploaded.json()
    item = _item(body, "V-LICENSE")
    assert item["status"] == "review"

    reply = client.get(_file_url(carrier_id, item["id"]), headers=HEADERS)
    assert reply.status_code == 200, reply.text
    assert reply.content == TRAINING_PNG
    disposition = reply.headers["content-disposition"]
    assert "inline" in disposition.lower()
    assert "V-LICENSE.png" in disposition
    assert "УЧЕБНОЕ.png" not in disposition
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in reply.headers["cache-control"]

    after = _view(client, carrier_id, driver_id)
    assert _item(after, "V-LICENSE")["status"] == "review"
    assert after["counter"] == body["counter"]


def test_logs_have_no_paths_names_or_secret(client, caplog):
    caplog.set_level(logging.DEBUG)
    carrier_id = _carrier(client)
    driver_id = _driver(client, carrier_id)
    uploaded = _upload(client, carrier_id, "V-LICENSE", driver_id)
    item = _item(uploaded.json(), "V-LICENSE")
    stored = _stored_name(client, item)

    ok = client.get(_file_url(carrier_id, item["id"]), headers=HEADERS)
    assert ok.status_code == 200

    with client.app.state.db.tx() as conn:
        conn.execute(
            "UPDATE fleet_files SET stored_name = ? WHERE id = ?",
            ("../outside.png", item["file_id"]),
        )
    denied = client.get(_file_url(carrier_id, item["id"]), headers=HEADERS)
    assert denied.status_code == 404

    text = caplog.text
    assert SECRET not in text
    assert stored not in text
    assert "УЧЕБНОЕ.png" not in text
    assert str(client.app.state.db.data_dir / "files") not in text

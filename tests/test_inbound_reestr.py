"""Объект reestr в уже существующих POST /s/inbound/doc и PATCH /s/packages."""


def _post(client, body):
    return client.post(
        "/s/inbound/doc",
        json=body,
        headers={"X-Inbound-Secret": client.app.state.settings.inbound_secret},
    )


def _patch(client, number, body):
    return client.patch(
        f"/s/packages/{number}",
        json=body,
        headers={"X-Inbound-Secret": client.app.state.settings.inbound_secret},
    )


def _body(number="Д-2026-0901", reestr=None):
    payload = {
        "source": "manual",
        "number": number,
        "client_name": "ООО Тестовый заказчик",
        "route_from": "Город А",
        "route_to": "Город Б",
        "rate_rub": 100000,
        "text": "заявка",
        "idempotent": True,
    }
    if reestr is not None:
        payload["reestr"] = reestr
    return payload


def test_inbound_creates_case_and_repeat_does_not(client):
    reestr = {"f01_order_no": "T-17", "f09_amount_rub": 100000, "unknown_field": "x"}
    first = _post(client, _body(reestr=reestr))
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["created"] is True
    assert body["number"] == "Д-2026-0901"
    assert body["status"] == "polucheno"
    assert body["reestr"]["created"] is True
    assert body["reestr"]["stage"] == "prinyata"
    assert body["ignored"] == ["unknown_field"]
    second = _post(client, _body(reestr=reestr))
    assert second.status_code == 200, second.text
    again = second.json()
    assert again["created"] is False
    assert again["reestr"]["created"] is False
    assert again["reestr"]["changed"] == []
    db = client.app.state.db
    assert db.one("SELECT COUNT(*) AS n FROM packages")["n"] == 1
    assert db.one("SELECT COUNT(*) AS n FROM reestr_cases")["n"] == 1
    row = db.one("SELECT f01_order_no, f09_amount_rub, last_change_at FROM reestr_cases")
    assert row["f01_order_no"] == "T-17"
    assert row["f09_amount_rub"] == 100000
    stamp = row["last_change_at"]
    third = _post(client, _body(reestr=reestr))
    assert third.json()["reestr"]["changed"] == []
    assert db.one("SELECT last_change_at FROM reestr_cases")["last_change_at"] == stamp


def test_patch_mirror_sets_zerkalo(client):
    created = _post(client, _body(reestr={"f03_customer": "ООО Тестовый заказчик"}))
    assert created.status_code == 200, created.text
    patched = _patch(
        client,
        "Д-2026-0901",
        {"reestr": {"mirror_sent_at": "2026-12-01T12:00:00+03:00"}},
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["reestr"]["stage"] == "zerkalo"
    assert "mirror_sent_at" in body["reestr"]["changed"]
    row = client.app.state.db.one("SELECT reestr_stage, mirror_sent_at FROM reestr_cases")
    assert row["reestr_stage"] == "zerkalo"
    assert row["mirror_sent_at"] == "2026-12-01T12:00:00+03:00"
    assert body["package"]["stage"] == "nahodka"


def test_without_reestr_keeps_old_contract(client):
    response = _post(client, _body())
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"id", "number", "status", "created"}
    assert body["created"] is True
    assert body["status"] == "polucheno"
    assert client.app.state.db.one("SELECT COUNT(*) AS n FROM reestr_cases")["n"] == 0


def test_bad_reestr_does_not_create_package(client):
    too_long = "А" * 501
    response = _post(client, _body(reestr={"f03_customer": too_long}))
    assert response.status_code == 422
    assert "500" in response.json()["error"]
    assert client.app.state.db.one("SELECT COUNT(*) AS n FROM packages")["n"] == 0
    negative = _post(client, _body(number="Д-2026-0902", reestr={"f09_amount_rub": -1}))
    assert negative.status_code == 422
    missing = _patch(client, "Д-2026-0999", {"reestr": {"f03_customer": "ООО Тестовый заказчик"}})
    assert missing.status_code == 404
    assert client.app.state.db.one("SELECT COUNT(*) AS n FROM reestr_cases")["n"] == 0

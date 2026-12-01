"""Фильтры, итоги и JSON реестра."""

from app.reestr import STAGE_CODES, upsert_reestr


def _inbound(client, number):
    response = client.post(
        "/s/inbound/doc",
        json={
            "source": "manual",
            "number": number,
            "client_name": "ООО Тестовый заказчик",
            "text": "заявка",
            "idempotent": True,
        },
        headers={"X-Inbound-Secret": client.app.state.settings.inbound_secret},
    )
    assert response.status_code == 200, response.text


def _seed(client):
    db = client.app.state.db
    rows = [
        ("Д-2026-0101", "2026-11-30T10:00:00+03:00", {
            "f02_order_date": "2026-11-01",
            "f03_customer": "ООО Тестовый заказчик",
            "f06_route": "Город А -> Город Б",
            "f07_driver": "Иванов Тест",
            "f08_vehicle": "А000АА21",
            "f09_amount_rub": 100000,
            "f13_carrier": "ИП Образцов",
        }, "nahodka"),
        ("Д-2026-0102", "2026-12-01T11:00:00+03:00", {
            "f02_order_date": "2026-12-01",
            "f03_customer": "ООО Тестовый заказчик",
            "f07_driver": "Петров Тест",
            "f09_amount_rub": 200000,
            "f13_carrier": "Перевозчик Тест",
            "f17_tn_sent": 1,
        }, "v_puti"),
        ("Д-2026-0103", "2026-12-01T12:00:00+03:00", {
            "f02_order_date": "2026-11-20",
            "f03_customer": "ИП Образцов",
            "f07_driver": "Иванов Тест",
            "f13_carrier": "ИП Образцов",
        }, "otkaz"),
    ]
    for number, moment, fields, stage in rows:
        _inbound(client, number)
        with db.tx() as conn:
            upsert_reestr(conn, number, fields, actor="robot", via="robot", crm_stage=stage, now=moment)
    return db


def _get(client, **params):
    response = client.get("/api/reestr", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_filters_and_totals_match_manual_count(client):
    _seed(client)
    wide = {"date_from": "2026-11-01", "date_to": "2026-12-31"}

    today = _get(client, date_from="2026-12-01", date_to="2026-12-01", date_by="received")
    assert today["total"] == 2
    assert {item["number"] for item in today["items"]} == {"Д-2026-0102", "Д-2026-0103"}
    assert today["totals"]["total"] == 2
    assert today["totals"]["taken"] == 1
    assert today["totals"]["amount_sum"] == 200000
    assert today["totals"]["amount_missing"] == 1
    assert today["totals"]["by_stage"]["tn_otpravleny"] == 1
    assert today["totals"]["by_stage"]["otkaz"] == 1
    assert set(today["totals"]["by_stage"]) == set(STAGE_CODES)

    by_customer = _get(client, customer="образцов", **wide)
    assert [item["number"] for item in by_customer["items"]] == ["Д-2026-0103"]
    assert by_customer["totals"]["taken"] == 0
    assert by_customer["totals"]["amount_sum"] == 0
    assert by_customer["totals"]["amount_missing"] == 1

    by_driver = _get(client, driver="иванов", **wide)
    assert {item["number"] for item in by_driver["items"]} == {"Д-2026-0101", "Д-2026-0103"}
    assert by_driver["totals"]["total"] == 2
    assert by_driver["totals"]["taken"] == 0
    assert by_driver["totals"]["amount_sum"] == 100000
    assert by_driver["totals"]["amount_missing"] == 1

    by_carrier = _get(client, carrier="перевозчик тест", **wide)
    assert [item["number"] for item in by_carrier["items"]] == ["Д-2026-0102"]

    by_stage = _get(client, stage="otkaz", **wide)
    assert [item["number"] for item in by_stage["items"]] == ["Д-2026-0103"]

    by_tn = _get(client, tn="yes", **wide)
    assert [item["number"] for item in by_tn["items"]] == ["Д-2026-0102"]
    assert _get(client, tn="no", **wide)["total"] == 2

    by_order = _get(client, date_from="2026-11-20", date_to="2026-11-20", date_by="order")
    assert [item["number"] for item in by_order["items"]] == ["Д-2026-0103"]
    by_received = _get(client, date_from="2026-11-20", date_to="2026-11-20", date_by="received")
    assert by_received["total"] == 0


def test_pagination_and_hidden_deleted(client):
    db = _seed(client)
    page = _get(client, date_from="2026-11-01", date_to="2026-12-31", limit=1, page=2)
    assert page["total"] == 3
    assert page["pages"] == 3
    assert page["page"] == 2
    assert len(page["items"]) == 1
    assert page["totals"]["total"] == 3

    from app.reestr import soft_delete
    with db.tx() as conn:
        soft_delete(conn, "Д-2026-0102", actor="andrey", now="2026-12-01T18:00:00+03:00")
    left = _get(client, date_from="2026-11-01", date_to="2026-12-31")
    assert left["total"] == 2
    assert "Д-2026-0102" not in {item["number"] for item in left["items"]}
    one = client.get("/api/reestr/Д-2026-0102")
    assert one.status_code == 404
    kept = client.get("/api/reestr/Д-2026-0101")
    assert kept.status_code == 200
    assert kept.json()["log"]
    assert any(entry["field"] == "_create" for entry in kept.json()["log"])


def test_bad_filter_is_422(client):
    _seed(client)
    bad_date = client.get("/api/reestr", params={"date_from": "01.12.2026"})
    assert bad_date.status_code == 422
    assert "ГГГГ-ММ-ДД" in bad_date.json()["error"]
    bad_stage = client.get("/api/reestr", params={"stage": "нет такой"})
    assert bad_stage.status_code == 422
    assert "стадия" in bad_stage.json()["error"]
    bad_order = client.get("/api/reestr", params={"date_from": "2026-12-02", "date_to": "2026-12-01"})
    assert bad_order.status_code == 422

"""N1-4 (MAJOR 1): переход карточки на self_driven скрывает и блокирует дубли
V-PASSPORT и V-PHONE, сохраняя историю и ID в БД для обратного перехода.

Данные строго вымышленные (учебные ИП, телефоны +7 900 000-00-00, TRAINING_PNG).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.carriers import create_carrier, create_driver, create_vehicle, update_driver
from app.checklist import (
    TRAINING_PNG,
    _write_status,
    actor_from_user,
    apply_human_status,
    apply_system_status,
    card_view,
)
from app.logic import ApiError
from tests.conftest import SECRET

HEADERS = {"X-Inbound-Secret": SECRET}
MOMENT = "2026-12-02T14:00:00"
ADMIN = "sergey"
ADMIN_PASSWORD = "test-admin-password-1"
ADMIN_HEADERS = {"Origin": "http://testserver", "Content-Type": "application/json"}


@pytest.fixture()
def client(env, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "basic")
    monkeypatch.setenv("DELO_USER_SERGEY_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setenv("DELO_USER_SERGEY_ROLE", "admin")
    monkeypatch.delenv("PD_CONSENT_BLANK_APPROVED", raising=False)
    from app.main import create_app

    return TestClient(create_app())


def _db(client):
    return client.app.state.db


def _user_id(client, login: str) -> str:
    row = _db(client).one("SELECT id FROM users WHERE login = ?", (login,))
    assert row, login
    return str(row["id"])


def _new_training_carrier(client, *, name: str = "ИП Тестов Тест Тестович", inn: str = "000000000401") -> int:
    with _db(client).tx() as conn:
        detail = create_carrier(
            conn,
            {
                "name": name,
                "kind": "ip",
                "inn": inn,
                "ogrn": "000000000000401",
                "phone": "+7 900 000-00-00",
                "email": "",
                "note": "",
            },
            MOMENT,
        )
        conn.execute("UPDATE carriers SET is_training = 1 WHERE id = ?", (detail["id"],))
    return int(detail["id"])


def _add_vehicle(client, carrier_id: int, plate: str = "А001АА00") -> int:
    with _db(client).tx() as conn:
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
                "vin": "TESTVIN0000000401",
                "sts_series": "00 00",
                "sts_number": "000401",
            },
            MOMENT,
        )
    return int(saved["id"])


def _add_driver(client, carrier_id: int, *, self_driven: bool = False, phone: str = "+7 900 000-00-00") -> int:
    with _db(client).tx() as conn:
        saved = create_driver(
            conn,
            carrier_id,
            {
                "name": "Тестов Тест Тестович",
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
                "user_is_carrier": "1" if self_driven else "0",
            },
            MOMENT,
        )
    return int(saved["id"])


def _set_self_driven(client, carrier_id: int, driver_id: int, enabled: bool) -> None:
    with _db(client).tx() as conn:
        row = conn.execute("SELECT * FROM drivers WHERE id = ?", (driver_id,)).fetchone()
        assert row is not None
        payload = {k: row[k] for k in row.keys()}
        payload["user_is_carrier"] = "1" if enabled else "0"
        payload["consent"] = "1" if row["consent"] else "0"
        update_driver(conn, carrier_id, driver_id, payload, MOMENT)


def _upload_item(client, carrier_id: int, code: str, *, driver_id: int):
    return client.post(
        f"/s/carriers/{carrier_id}/checklist/items/{code}/file",
        headers=HEADERS,
        data={"driver_id": str(driver_id)},
        files={"file": ("УЧЕБНОЕ.png", TRAINING_PNG, "image/png")},
    )


def _human_patch(client, carrier_id: int, item_id: int, *, status: str, note: str = ""):
    return client.patch(
        f"/api/carriers/{carrier_id}/checklist/items/{item_id}",
        auth=(ADMIN, ADMIN_PASSWORD),
        headers=ADMIN_HEADERS,
        json={"status": status, "note": note},
    )


def _item_by_code(view: dict, code: str) -> dict:
    for item in view["items"]:
        if item["code"] == code:
            return item
    raise AssertionError(f"Пункт {code} не найден в card_view")


def _db_item(client, item_id: int) -> dict:
    row = _db(client).one("SELECT * FROM checklist_items WHERE id = ?", (item_id,))
    assert row is not None
    return dict(row)


def test_filled_card_switch_to_self_driven_hides_and_blocks_duplicates_with_history(client):
    cid = _new_training_carrier(client, inn="000000000401")
    _add_vehicle(client, cid, plate="А401АА00")
    did = _add_driver(client, cid, self_driven=False)

    # Подтверждаем индивидуальное согласие водителя на ПДн.
    consent = client.post(
        f"/s/carriers/{cid}/checklist/consent",
        headers=HEADERS,
        json={"driver_id": did, "pd_consent": True, "source": "max_bot"},
    )
    assert consent.status_code == 200

    # Загружаем синтетический V-PASSPORT и переводим V-PASSPORT и V-PHONE в green.
    up = _upload_item(client, cid, "V-PASSPORT", driver_id=did)
    assert up.status_code == 200
    before = client.get(f"/api/carriers/{cid}/checklist", auth=(ADMIN, ADMIN_PASSWORD)).json()
    vp = _item_by_code(before, "V-PASSPORT")
    vph = _item_by_code(before, "V-PHONE")

    assert _human_patch(client, cid, vp["id"], status="green", note="паспорт ок").status_code == 200
    assert _human_patch(client, cid, vph["id"], status="green", note="телефон ок").status_code == 200

    vp_before = _db_item(client, vp["id"])
    vph_before = _db_item(client, vph["id"])
    assert vp_before["status"] == "green"
    assert vp_before["reviewed_by"] == _user_id(client, ADMIN)
    assert vp_before["file_id"] is not None
    assert vph_before["status"] == "green"

    before_counter = client.get(f"/api/carriers/{cid}/checklist", auth=(ADMIN, ADMIN_PASSWORD)).json()["counter"]
    assert before_counter["x"] >= 2

    # Переключаем водителя на «сам за рулём».
    _set_self_driven(client, cid, did, True)

    for url, kwargs in (
        (f"/s/carriers/{cid}/checklist", {"headers": HEADERS}),
        (f"/api/carriers/{cid}/checklist", {"auth": (ADMIN, ADMIN_PASSWORD)}),
    ):
        resp = client.get(url, **kwargs)
        assert resp.status_code == 200
        view = resp.json()
        assert view["self_driven"] is True
        assert "hidden_items" not in view
        codes = {it["code"] for it in view["items"]}
        assert "V-PASSPORT" not in codes
        assert "V-PHONE" not in codes
        assert _item_by_code(view, "V-RIGHT")["required"] is False
        # Снимаются 3 обязательных пункта: скрытые V-PASSPORT/V-PHONE и необязательный V-RIGHT.
        assert view["counter"]["n"] == before_counter["n"] - 3
        assert view["counter"]["x"] == before_counter["x"] - 2

    # В БД строки сохранены с required='no' и нетронутой историей.
    vp_hidden = _db_item(client, vp["id"])
    vph_hidden = _db_item(client, vph["id"])
    assert vp_hidden["required"] == "no"
    assert vph_hidden["required"] == "no"
    for field in ("status", "file_id", "reviewed_by", "reviewed_at", "note"):
        assert vp_hidden[field] == vp_before[field]
        assert vph_hidden[field] == vph_before[field]

    # Все пути записи в дубли при self_driven=True возвращают 409.
    assert _upload_item(client, cid, "V-PASSPORT", driver_id=did).status_code == 409
    assert _upload_item(client, cid, "V-PHONE", driver_id=did).status_code == 409

    assert client.patch(
        f"/s/carriers/{cid}/checklist/items/{vp['id']}",
        headers=HEADERS,
        json={"status": "review"},
    ).status_code == 409
    assert client.patch(
        f"/s/carriers/{cid}/checklist/items/{vph['id']}",
        headers=HEADERS,
        json={"status": "received"},
    ).status_code == 409
    assert _human_patch(client, cid, vp["id"], status="rejected", note="проверка").status_code == 409
    assert _human_patch(client, cid, vph["id"], status="green", note="проверка").status_code == 409

    with _db(client).tx() as conn:
        with pytest.raises(ApiError) as e_sys:
            apply_system_status(conn, vp["id"], "review")
        assert e_sys.value.status == 409

        with pytest.raises(ApiError) as e_hum:
            apply_human_status(conn, vp["id"], "green", actor_from_user(_db(client).one("SELECT * FROM users WHERE login = ?", (ADMIN,))))
        assert e_hum.value.status == 409

    # После всех попыток записи история в БД осталась неизменной.
    for orig, row_id in ((vp_before, vp["id"]), (vph_before, vph["id"])):
        now = _db_item(client, row_id)
        for field in ("status", "file_id", "reviewed_by", "reviewed_at", "note"):
            assert now[field] == orig[field]

    # Обратный переход user_is_carrier = 0: те же ID и полная история возвращаются.
    _set_self_driven(client, cid, did, False)
    restored = client.get(f"/api/carriers/{cid}/checklist", auth=(ADMIN, ADMIN_PASSWORD)).json()
    assert restored["self_driven"] is False
    assert "hidden_items" not in restored
    vp_back = _item_by_code(restored, "V-PASSPORT")
    vph_back = _item_by_code(restored, "V-PHONE")
    assert vp_back["id"] == vp["id"]
    assert vph_back["id"] == vph["id"]
    assert vp_back["required"] is True
    assert vph_back["required"] is True
    assert vp_back["status"] == "green"
    assert vp_back["file_id"] == vp_before["file_id"]
    assert vp_back["reviewed_by"] == _user_id(client, ADMIN)
    assert vp_back["note"] == "паспорт ок"
    assert vph_back["status"] == "green"
    assert vph_back["note"] == "телефон ок"
    assert restored["counter"] == before_counter


def test_empty_duplicate_preserves_id_and_returns_409_across_toggle(client):
    """Пустой V-PHONE у существующего водителя не удаляется при 0 -> 1: старый ID даёт 409 и возвращается тем же при 1 -> 0."""
    cid = _new_training_carrier(client, inn="000000000402")
    _add_vehicle(client, cid, plate="А402АА00")
    did = _add_driver(client, cid, self_driven=False)

    before = client.get(f"/s/carriers/{cid}/checklist", headers=HEADERS).json()
    vph = _item_by_code(before, "V-PHONE")
    assert vph["status"] == "empty"
    vph_id = vph["id"]

    _set_self_driven(client, cid, did, True)

    hidden_view = client.get(f"/s/carriers/{cid}/checklist", headers=HEADERS).json()
    assert "V-PHONE" not in {it["code"] for it in hidden_view["items"]}
    assert "hidden_items" not in hidden_view

    # PATCH по прежнему item_id возвращает 409 (не 404).
    assert client.patch(
        f"/s/carriers/{cid}/checklist/items/{vph_id}",
        headers=HEADERS,
        json={"status": "review"},
    ).status_code == 409
    assert _human_patch(client, cid, vph_id, status="green", note="ок").status_code == 409

    # Обратный переход возвращает ровно тот же ID.
    _set_self_driven(client, cid, did, False)
    after = client.get(f"/s/carriers/{cid}/checklist", headers=HEADERS).json()
    vph_back = _item_by_code(after, "V-PHONE")
    assert vph_back["id"] == vph_id
    assert vph_back["required"] is True


def test_fresh_self_driven_driver_upload_returns_409_not_404(client):
    """У нового self_driven водителя строк V-PASSPORT/V-PHONE нет в БД, но загрузка по коду даёт 409."""
    cid = _new_training_carrier(client, inn="000000000403")
    _add_vehicle(client, cid, plate="А403АА00")
    did = _add_driver(client, cid, self_driven=True)

    view = client.get(f"/s/carriers/{cid}/checklist", headers=HEADERS).json()
    assert view["self_driven"] is True
    assert "hidden_items" not in view

    with _db(client).tx() as conn:
        rows = conn.execute(
            "SELECT code FROM checklist_items WHERE owner_type = 'driver' AND owner_id = ? AND code IN ('V-PASSPORT', 'V-PHONE')",
            (did,),
        ).fetchall()
    assert rows == []

    assert _upload_item(client, cid, "V-PASSPORT", driver_id=did).status_code == 409
    assert _upload_item(client, cid, "V-PHONE", driver_id=did).status_code == 409


def test_security_403_precedes_self_driven_409(client):
    """Запрет прав (403) всегда срабатывает раньше конфликта self_driven (409)."""
    cid = _new_training_carrier(client, inn="000000000404")
    other_cid = _new_training_carrier(client, name="ИП Другой Тестов", inn="000000000405")
    _add_vehicle(client, cid, plate="А404АА00")
    did = _add_driver(client, cid, self_driven=False)

    before = client.get(f"/s/carriers/{cid}/checklist", headers=HEADERS).json()
    vp_id = _item_by_code(before, "V-PASSPORT")["id"]

    _set_self_driven(client, cid, did, True)

    # 1. /s/* с ручным статусом green -> 403 (не 409).
    r_srv = client.patch(
        f"/s/carriers/{cid}/checklist/items/{vp_id}",
        headers=HEADERS,
        json={"status": "green", "actor": {"type": "user", "id": "admin"}},
    )
    assert r_srv.status_code == 403

    # 2. /api/* от чужого перевозчика -> 403 (не 409).
    r_other = _human_patch(client, other_cid, vp_id, status="green", note="чужой")
    assert r_other.status_code == 403

    # 3. Прямой вызов apply_human_status и _write_status без человеческого актора -> 403 (не 409).
    with _db(client).tx() as conn:
        with pytest.raises(ApiError) as e_hum:
            apply_human_status(conn, vp_id, "green", actor=None)
        assert e_hum.value.status == 403

        item = dict(conn.execute("SELECT * FROM checklist_items WHERE id = ?", (vp_id,)).fetchone())
        with pytest.raises(ApiError) as e_write:
            _write_status(conn, item, "green", actor=None, moment=MOMENT, allow_green=False)
        assert e_write.value.status == 403

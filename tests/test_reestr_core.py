"""Таблицы реестра, идемпотентная запись, журнал и миграция."""

from app.domain import now_iso
from app.logic import ApiError
from app.reestr import derive_reestr_stage, now_msk_iso, upsert_reestr


def _package(client, number="Д-2026-0001"):
    response = client.post(
        "/s/inbound/doc",
        json={
            "source": "manual",
            "number": number,
            "client_name": "ООО Тестовый заказчик",
            "route_from": "Город А",
            "route_to": "Город Б",
            "text": "заявка",
            "idempotent": True,
        },
        headers={"X-Inbound-Secret": client.app.state.settings.inbound_secret},
    )
    assert response.status_code == 200, response.text
    return client.app.state.db


def _case(db, number="Д-2026-0001"):
    return db.one("SELECT * FROM reestr_cases WHERE number = ?", (number,))


def test_stage_order():
    assert derive_reestr_stage("otkaz", "2026-12-01T10:00:00+03:00", 1) == "otkaz"
    assert derive_reestr_stage("originaly", "", 1) == "arhiv"
    assert derive_reestr_stage("v_puti", "", 1) == "tn_otpravleny"
    assert derive_reestr_stage("dostavlen", "", 0) == "vygruzhen"
    assert derive_reestr_stage("v_puti", "2026-12-01T10:00:00+03:00", 0) == "v_puti"
    assert derive_reestr_stage("nahodka", "2026-12-01T10:00:00+03:00", 0) == "zerkalo"
    assert derive_reestr_stage("docs_sent", "", 0) == "otpravlena"
    assert derive_reestr_stage("podpisany", "", 0) == "podpisana"
    assert derive_reestr_stage("zayavka", "", 0) == "prinyata"
    assert derive_reestr_stage("na_odobrenii", "", 0) == "prinyata"


def test_registry_clock_is_msk_and_legacy_clock_stays():
    # now_iso() без зоны. Его не меняем: отметка 19:00 считает now_msk_iso().
    plain = now_iso()
    assert "+" not in plain
    assert plain[-1].isdigit()
    assert now_msk_iso().endswith("+03:00")


def test_create_repeat_does_not_duplicate_or_move_stamp(client):
    db = _package(client)
    fields = {
        "f01_order_no": "T-17",
        "f03_customer": "ООО Тестовый заказчик",
        "f06_route": "Город А -> Город Б",
        "f09_amount_rub": 150000,
    }
    first_at = "2026-12-01T18:40:00+03:00"
    second_at = "2026-12-01T21:05:00+03:00"
    with db.tx() as conn:
        created = upsert_reestr(conn, "Д-2026-0001", fields, actor="robot", via="robot", now=first_at)
    assert created["created"] is True
    assert created["stage"] == "prinyata"
    assert "f03_customer" in created["changed"]
    with db.tx() as conn:
        again = upsert_reestr(conn, "Д-2026-0001", fields, actor="robot", via="robot", now=second_at)
    assert again["created"] is False
    assert again["changed"] == []
    assert db.one("SELECT COUNT(*) AS n FROM reestr_cases")["n"] == 1
    row = _case(db)
    assert row["f01_order_no"] == "T-17"
    assert row["f09_amount_rub"] == 150000
    assert row["f15_our_order_no"] == "Д-2026-0001"
    assert row["last_change_at"] == first_at
    assert row["received_at"] == first_at
    assert db.one(
        "SELECT COUNT(*) AS n FROM reestr_log WHERE number = ? AND field = '_create'",
        ("Д-2026-0001",),
    )["n"] == 1


def test_robot_does_not_overwrite_manual_or_filled(client):
    db = _package(client)
    first_at = "2026-12-01T18:40:00+03:00"
    later = "2026-12-01T21:05:00+03:00"
    with db.tx() as conn:
        upsert_reestr(
            conn, "Д-2026-0001",
            {"f03_customer": "Черновик", "f06_route": "Город А -> Город Б"},
            actor="robot", via="robot", now=first_at,
        )
        upsert_reestr(
            conn, "Д-2026-0001",
            {"f03_customer": "ООО Тестовый заказчик"},
            actor="andrey", via="manual", now=first_at,
        )
    with db.tx() as conn:
        upsert_reestr(
            conn, "Д-2026-0001",
            {"f03_customer": "Чужое имя", "f06_route": "Город Б -> Город А", "f07_driver": ""},
            actor="robot", via="robot", now=later,
        )
    row = _case(db)
    assert row["f03_customer"] == "ООО Тестовый заказчик"
    assert row["f06_route"] == "Город Б -> Город А"
    assert row["last_change_at"] == later
    ignored = db.one(
        "SELECT new_value FROM reestr_log WHERE number = ? AND field = 'f03_customer' AND via = 'robot'",
        ("Д-2026-0001",),
    )
    assert ignored["new_value"] == "ignored_manual"
    with db.tx() as conn:
        upsert_reestr(
            conn, "Д-2026-0001",
            {"f06_route": ""},
            actor="robot", via="robot", now="2026-12-01T22:00:00+03:00",
        )
    assert _case(db)["f06_route"] == "Город Б -> Город А"
    assert _case(db)["last_change_at"] == later


def test_stage_change_writes_times(client):
    db = _package(client)
    started = "2026-12-01T10:00:00+03:00"
    moved = "2026-12-01T16:30:00+03:00"
    with db.tx() as conn:
        upsert_reestr(
            conn, "Д-2026-0001",
            {"f03_customer": "ООО Тестовый заказчик"},
            actor="robot", via="robot", now=started,
        )
    with db.tx() as conn:
        saved = upsert_reestr(
            conn, "Д-2026-0001", {},
            actor="robot", via="robot", crm_stage="v_puti", now=moved,
        )
    assert saved["stage"] == "v_puti"
    row = _case(db)
    import json
    times = json.loads(row["stage_times_json"])
    assert times["prinyata"] == started
    assert times["v_puti"] == moved
    stage_log = db.one(
        "SELECT old_value, new_value FROM reestr_log WHERE number = ? AND field = '_stage' ORDER BY id DESC LIMIT 1",
        ("Д-2026-0001",),
    )
    assert stage_log["old_value"] == "prinyata"
    assert stage_log["new_value"] == "v_puti"


def test_invalid_number_and_missing_package(client):
    db = _package(client)
    with db.tx() as conn:
        try:
            upsert_reestr(conn, "Д-2026-1", {}, actor="robot", via="robot")
        except ApiError as exc:
            assert exc.status == 422
        else:
            raise AssertionError("короткий номер должен быть 422")
    db = client.app.state.db
    try:
        with db.tx() as conn:
            upsert_reestr(conn, "Д-2026-0099", {"f03_customer": "ООО Тестовый заказчик"}, actor="robot", via="robot")
    except ApiError as exc:
        assert exc.status == 404
    else:
        raise AssertionError("нет дела — 404")
    assert db.one("SELECT COUNT(*) AS n FROM reestr_cases")["n"] == 0


def test_migration_twice_keeps_settings(client):
    db = client.app.state.db
    db.conn.execute("DROP TABLE IF EXISTS reestr_cases")
    db.conn.execute("DROP TABLE IF EXISTS reestr_log")
    db.conn.execute("DROP TABLE IF EXISTS reestr_settings")
    db._migrate()
    db._migrate()
    keys = {row["key"]: row["value"] for row in db.q("SELECT key, value FROM reestr_settings")}
    assert keys == {
        "close_hour": "19:00",
        "id_source": "case_number",
        "pair_mode_customer": "split",
        "pair_mode_ours": "joined",
        "default_period": "today",
    }
    indexes = {row["name"] for row in db.q("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "ix_reestr_received" in indexes
    assert "ix_reestr_log_number" in indexes
    with db.tx() as conn:
        conn.execute("UPDATE reestr_settings SET value = '18:30' WHERE key = 'close_hour'")
    db._migrate()
    assert db.one("SELECT value FROM reestr_settings WHERE key = 'close_hour'")["value"] == "18:30"
    assert db.one("SELECT COUNT(*) AS n FROM reestr_settings")["n"] == 5

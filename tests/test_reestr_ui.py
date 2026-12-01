import re

from fastapi.testclient import TestClient

from tests.conftest import SECRET


def _assert_no_js_or_inline_style(html: str) -> None:
    lowered = html.lower()
    assert "<script" not in lowered
    assert "javascript:" not in lowered
    assert not re.search(r"\son[a-z]+\s*=", lowered)
    assert not re.search(r"\sstyle\s*=", lowered)


def _basic_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "delo.db"))
    monkeypatch.setenv("INBOUND_SECRET", SECRET)
    monkeypatch.setenv("AUTH_MODE", "basic")
    monkeypatch.setenv("NOTIFY_TG", "0")
    monkeypatch.setenv("MESSENGER_CHECK", "off")
    monkeypatch.setenv("DELO_USER_SERGEY_PASSWORD", "admin-pass")
    monkeypatch.setenv("DELO_USER_ANDREY_PASSWORD", "andrey-pass")

    from app.auth import hash_password
    from app.main import create_app

    local = TestClient(create_app())
    with local.app.state.db.tx() as conn:
        conn.execute(
            """INSERT INTO users (login, display_name, role_code, password_hash, active, created_at)
               VALUES ('disp', 'Диспетчер Тест', 'dispatcher', ?, 1, '2026-12-01T10:00:00')""",
            (hash_password("disp-pass"),),
        )
        conn.execute(
            """INSERT INTO users (login, display_name, role_code, password_hash, active, created_at)
               VALUES ('oper', 'Оператор Тест', 'operator', ?, 1, '2026-12-01T10:00:00')""",
            (hash_password("oper-pass"),),
        )
    return local


def test_reestr_page_renders_stub_and_no_js(client):
    home = client.get("/")
    assert home.status_code == 200
    assert 'href="/reestr"' in home.text
    assert "Реестр заявок" in home.text

    resp = client.get("/reestr")
    assert resp.status_code == 200
    assert "script-src 'none'" in resp.headers["content-security-policy"]
    _assert_no_js_or_inline_style(resp.text)

    assert "Д-2026-0901" in resp.text
    assert "ООО Тестовый заказчик" in resp.text
    assert "Иванов Тест" in resp.text
    assert "А000АА21" in resp.text
    assert "120 000 ₽" in resp.text
    assert "не разобрано" in resp.text
    assert "/reestr/export.xlsx" in resp.text
    assert "Пришло" in resp.text
    assert "В работе" in resp.text


def test_reestr_filters_empty_and_validation(client):
    filtered = client.get("/reestr", params={"customer": "Образцов", "tn": "yes"})
    assert filtered.status_code == 200
    assert "Д-2026-0902" in filtered.text
    assert "Д-2026-0901" not in filtered.text
    assert "/reestr/export.xlsx" in filtered.text
    assert "customer=" in filtered.text

    empty = client.get("/reestr", params={"customer": "НесуществующийЗаказчик"})
    assert empty.status_code == 200
    assert "Заявок за выбранный период нет." in empty.text

    bad_date = client.get("/reestr", params={"date_from": "2026-99-99", "customer": "Тест"})
    assert bad_date.status_code == 422
    assert 'role="alert"' in bad_date.text
    assert 'value="Тест"' in bad_date.text

    bad_range = client.get("/reestr", params={"date_from": "2026-12-10", "date_to": "2026-12-01"})
    assert bad_range.status_code == 422

    bad_stage = client.get("/reestr", params={"stage": "unknown_stage"})
    assert bad_range.status_code == 422
    assert bad_stage.status_code == 422

    bad_tn = client.get("/reestr", params={"tn": "maybe"})
    assert bad_tn.status_code == 422


def test_reestr_card_edit_writes_log_and_updates_table(client):
    card = client.get("/reestr/Д-2026-0901")
    assert card.status_code == 200
    _assert_no_js_or_inline_style(card.text)
    assert "1. Номер заявки заказчика" in card.text
    assert "17. ТН отправлены" in card.text
    assert "Журнал изменений" in card.text

    token = client.cookies["delo_csrf"]
    bad_amt = client.post(
        "/reestr/Д-2026-0901/edit",
        data={
            "csrf": token,
            "f01_order_no": "Т-101",
            "f02_order_date": "2026-12-01",
            "f03_customer": "ООО Тестовый заказчик",
            "f04_customer_inn": "0000000000",
            "f09_amount_rub": "нечисло",
        },
    )
    assert bad_amt.status_code == 422
    assert 'role="alert"' in bad_amt.text

    saved = client.post(
        "/reestr/Д-2026-0901/edit",
        data={
            "csrf": token,
            "f01_order_no": "Т-101-ПРАВКА",
            "f02_order_date": "2026-12-01",
            "f03_customer": "ООО Тестовый заказчик",
            "f04_customer_inn": "0000000000",
            "f05_customer_addr": "г. Город А, ул. Новая, д. 2",
            "f06_route": "Город А -> Город Б",
            "f07_driver": "Иванов Тест",
            "f08_vehicle": "А000АА21",
            "f09_amount_rub": "155000",
            "f10_payment": "10 б/д по оригиналам",
            "f11_postal_addr": "г. Город А, а/я 1",
            "f12_ext_id": "ATI-9001",
            "f13_carrier": "ООО Тест-Перевозчик",
            "f14_carrier_inn": "0000000000",
            "f15_our_order_no": "Д-2026-0901",
            "f15_our_order_date": "2026-12-01",
            "f16_requests": "Тент, боковая погрузка",
            "f17_tn_sent": "1",
        },
        follow_redirects=True,
    )
    assert saved.status_code == 200
    assert "Т-101-ПРАВКА" in saved.text
    assert "155000" in saved.text
    assert "ТН отправлены" in saved.text
    assert "вручную" in saved.text

    missing = client.get("/reestr/Д-2026-9999")
    assert missing.status_code == 404


def test_reestr_roles_csrf_delete_and_settings(tmp_path, monkeypatch):
    local = _basic_client(tmp_path, monkeypatch)

    # Operator: read-only, no edit/delete/settings controls, 403 on POST
    oper_page = local.get("/reestr", auth=("oper", "oper-pass"))
    assert oper_page.status_code == 200
    assert "/reestr/settings" not in oper_page.text
    oper_card = local.get("/reestr/Д-2026-0901", auth=("oper", "oper-pass"))
    assert oper_card.status_code == 200
    assert "/reestr/Д-2026-0901/edit" not in oper_card.text
    assert "/reestr/Д-2026-0901/delete" not in oper_card.text

    oper_csrf = local.cookies["delo_csrf"]
    assert local.post(
        "/reestr/Д-2026-0901/edit",
        data={"csrf": oper_csrf, "f01_order_no": "X"},
        auth=("oper", "oper-pass"),
    ).status_code == 403
    assert local.post(
        "/reestr/Д-2026-0901/delete",
        data={"csrf": oper_csrf},
        auth=("oper", "oper-pass"),
    ).status_code == 403
    assert local.post(
        "/reestr/settings",
        data={"csrf": oper_csrf, "close_hour": "18:00"},
        auth=("oper", "oper-pass"),
    ).status_code == 403

    # Dispatcher: can edit, cannot delete (403) or change settings (403)
    disp_page = local.get("/reestr", auth=("disp", "disp-pass"))
    assert disp_page.status_code == 200
    assert "/reestr/settings" not in disp_page.text
    disp_card = local.get("/reestr/Д-2026-0901", auth=("disp", "disp-pass"))
    assert "/reestr/Д-2026-0901/edit" in disp_card.text
    assert "/reestr/Д-2026-0901/delete" not in disp_card.text

    disp_csrf = local.cookies["delo_csrf"]
    assert local.post(
        "/reestr/Д-2026-0901/delete",
        data={"csrf": disp_csrf},
        auth=("disp", "disp-pass"),
    ).status_code == 403
    assert local.post(
        "/reestr/settings",
        data={"csrf": disp_csrf, "close_hour": "18:00"},
        auth=("disp", "disp-pass"),
    ).status_code == 403

    # Missing/bad CSRF -> 403 even for admin
    admin_page = local.get("/reestr", auth=("sergey", "admin-pass"))
    assert admin_page.status_code == 200
    assert "/reestr/settings" in admin_page.text
    admin_csrf = local.cookies["delo_csrf"]

    assert local.post(
        "/reestr/Д-2026-0901/edit",
        data={"csrf": "bad", "f01_order_no": "X"},
        auth=("sergey", "admin-pass"),
    ).status_code == 403
    assert local.post(
        "/reestr/Д-2026-0901/delete",
        data={"csrf": "bad"},
        auth=("sergey", "admin-pass"),
    ).status_code == 403

    # Settings validation (422) and valid save
    bad_settings = local.post(
        "/reestr/settings",
        data={
            "csrf": admin_csrf,
            "close_hour": "25:99",
            "id_source": "case_number",
            "pair_mode_customer": "split",
            "pair_mode_ours": "joined",
            "default_period": "today",
        },
        auth=("sergey", "admin-pass"),
    )
    assert bad_settings.status_code == 422

    ok_settings = local.post(
        "/reestr/settings",
        data={
            "csrf": admin_csrf,
            "close_hour": "19:30",
            "id_source": "ext_id",
            "pair_mode_customer": "joined",
            "pair_mode_ours": "split",
            "default_period": "all",
        },
        auth=("sergey", "admin-pass"),
        follow_redirects=True,
    )
    assert ok_settings.status_code == 200
    assert "1–2. Заявка заказчика" in ok_settings.text
    assert "15а. № нашей заявки" in ok_settings.text
    assert "Д-2026-0905" in ok_settings.text  # yesterday's row appears under default_period=all

    # Admin confirmation page + soft delete
    confirm = local.get("/reestr/Д-2026-0904/delete", auth=("sergey", "admin-pass"))
    assert confirm.status_code == 200
    assert "Подтвердить удаление" in confirm.text

    deleted = local.post(
        "/reestr/Д-2026-0904/delete",
        data={"csrf": admin_csrf, "confirm": "yes"},
        auth=("sergey", "admin-pass"),
        follow_redirects=True,
    )
    assert deleted.status_code == 200
    assert "Д-2026-0904" not in deleted.text
    assert local.get("/reestr/Д-2026-0904", auth=("sergey", "admin-pass")).status_code == 404

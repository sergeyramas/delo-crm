import re
import sys
import types

from fastapi.testclient import TestClient

from tests.conftest import SECRET


def _assert_no_js_or_inline_style(html: str) -> None:
    lowered = html.lower()
    assert "<script" not in lowered
    assert "javascript:" not in lowered
    assert not re.search(r"\son[a-z]+\s*=", lowered)
    assert not re.search(r"\sstyle\s*=", lowered)


def _extract_edit_token(html: str, *, expected_count: int = 1) -> str:
    assert 'name="version"' not in html
    assert 'name="updated_at"' not in html
    assert 'name="expected_version"' not in html
    m = re.search(r'<input type="hidden" name="edit_token" value="([^"]*)"', html)
    assert m, "hidden input edit_token not found in form"
    token = m.group(1)
    if token:
        assert re.fullmatch(r"[0-9a-f]{64}", token), f"unexpected token format: {token!r}"
        assert html.count(token) == expected_count
    return token


def _assert_no_conflict_resubmit_form(html: str, *forbidden_tokens: str) -> None:
    assert 'name="edit_token"' not in html
    assert 'name="version"' not in html
    assert 'name="updated_at"' not in html
    assert 'name="expected_version"' not in html
    assert "/edit" not in html
    assert ">Сохранить<" not in html
    assert ">Подтвердить удаление<" not in html
    for tok in forbidden_tokens:
        if tok:
            assert tok not in html


def _basic_client(tmp_path, monkeypatch, *, demo: bool = True) -> TestClient:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "delo.db"))
    monkeypatch.setenv("INBOUND_SECRET", SECRET)
    monkeypatch.setenv("AUTH_MODE", "basic")
    monkeypatch.setenv("NOTIFY_TG", "0")
    monkeypatch.setenv("MESSENGER_CHECK", "off")
    monkeypatch.setenv("DELO_USER_SERGEY_PASSWORD", "admin-pass")
    monkeypatch.setenv("DELO_USER_ANDREY_PASSWORD", "andrey-pass")
    if demo:
        monkeypatch.setenv("REESTR_DEMO", "1")
    else:
        monkeypatch.delenv("REESTR_DEMO", raising=False)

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


def test_reestr_no_silent_stub_without_flag(client):
    # С подключённым app.reestr страница работает на реальной таблице: без ?demo=1
    # никаких выдуманных строк и никакой тихой подмены.
    resp = client.get("/reestr")
    assert resp.status_code == 200
    assert "Д-2026-0901" not in resp.text
    assert "ООО Тестовый заказчик" not in resp.text
    assert "Бэкенд реестра не подключён" not in resp.text
    assert "Демо-режим" not in resp.text

    card = client.get("/reestr/Д-2026-0901")
    assert card.status_code == 404
    assert "ООО Тестовый заказчик" not in card.text

    token = client.cookies["delo_csrf"]
    edit = client.post(
        "/reestr/Д-2026-0901/edit",
        data={"csrf": token, "f01_order_no": "Хак"},
    )
    assert edit.status_code in (404, 409)

    # Явный ?demo=1 включает демо-режим без REESTR_DEMO=1
    demo_resp = client.get("/reestr?demo=1")
    assert demo_resp.status_code == 200
    assert "Демо-режим" in demo_resp.text
    assert "Д-2026-0901" in demo_resp.text
    assert "/reestr/Д-2026-0901?demo=1" in demo_resp.text

    demo_card = client.get("/reestr/Д-2026-0901?demo=1")
    assert demo_card.status_code == 200
    assert "1. Номер заявки заказчика" in demo_card.text
    assert "Хак" not in demo_card.text


def test_reestr_page_renders_stub_and_no_js(client, monkeypatch):
    monkeypatch.setenv("REESTR_DEMO", "1")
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


def test_reestr_demo_links_never_404_and_link_real_package_when_present(client, monkeypatch):
    monkeypatch.setenv("REESTR_DEMO", "1")
    all_rows = client.get("/reestr", params={"date_from": "", "date_to": ""})
    assert all_rows.status_code == 200

    # Все ссылки на дела и карточки из таблицы должны открываться (200), без битых 404
    hrefs = re.findall(r'<tbody>.*?</tbody>', all_rows.text, flags=re.S)
    assert hrefs
    row_links = re.findall(r'href="([^"]+)"', hrefs[0])
    assert len(row_links) >= 10
    for href in row_links:
        assert not href.startswith("/packages/"), f"unlinked stub pointed to {href}"
        r = client.get(href)
        assert r.status_code == 200, f"broken link {href} -> {r.status_code}"

    # Если связанный пакет реально есть в packages, номер дела ведёт на /packages/{id} и открывается
    with client.app.state.db.tx() as conn:
        conn.execute(
            """INSERT INTO packages
               (number, year, seq, status, stage, source, created_at, updated_at)
               VALUES ('Д-2026-0901', 2026, 901, 'podpisano', 'v_puti', 'robot',
                       '2026-12-01T09:10:00', '2026-12-01T11:25:00')"""
        )
        pkg_id = conn.execute("SELECT id FROM packages WHERE number = 'Д-2026-0901'").fetchone()["id"]

    with_pkg = client.get("/reestr")
    assert with_pkg.status_code == 200
    assert f'href="/packages/{pkg_id}"' in with_pkg.text
    assert client.get(f"/packages/{pkg_id}").status_code == 200

    card_with_pkg = client.get("/reestr/Д-2026-0901")
    assert card_with_pkg.status_code == 200
    assert f'href="/packages/{pkg_id}"' in card_with_pkg.text


def test_reestr_filters_empty_and_validation(client, monkeypatch):
    monkeypatch.setenv("REESTR_DEMO", "1")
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
    assert bad_stage.status_code == 422

    bad_tn = client.get("/reestr", params={"tn": "maybe"})
    assert bad_tn.status_code == 422


def test_reestr_card_edit_writes_log_and_updates_table(client, monkeypatch):
    monkeypatch.setenv("REESTR_DEMO", "1")
    card = client.get("/reestr/Д-2026-0901")
    assert card.status_code == 200
    _assert_no_js_or_inline_style(card.text)
    assert "1. Номер заявки заказчика" in card.text
    assert "17. ТН отправлены" in card.text
    assert "Журнал изменений" in card.text
    edit_token = _extract_edit_token(card.text)

    token = client.cookies["delo_csrf"]
    bad_amt = client.post(
        "/reestr/Д-2026-0901/edit",
        data={
            "csrf": token,
            "edit_token": edit_token,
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
            "edit_token": edit_token,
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


def test_reestr_optimistic_lock_two_cards_demo(client, monkeypatch):
    monkeypatch.setenv("REESTR_DEMO", "1")
    # Открыты две карточки одного дела одновременно
    card1 = client.get("/reestr/Д-2026-0901")
    card2 = client.get("/reestr/Д-2026-0901")
    assert card1.status_code == 200 and card2.status_code == 200
    t1 = _extract_edit_token(card1.text)
    t2 = _extract_edit_token(card2.text)
    assert t1 == t2

    # Токен привязан к конкретному делу (id, version, updated_at)
    other_card = client.get("/reestr/Д-2026-0902")
    assert other_card.status_code == 200
    t_other = _extract_edit_token(other_card.text)
    assert t_other != t1

    token = client.cookies["delo_csrf"]
    base_fields = {
        "csrf": token,
        "f01_order_no": "Т-101",
        "f02_order_date": "2026-12-01",
        "f03_customer": "ООО Тестовый заказчик",
        "f04_customer_inn": "",
        "f05_customer_addr": "",
        "f06_route": "Город А -> Город Б",
        "f07_driver": "Иванов Тест",
        "f08_vehicle": "А000АА21",
        "f09_amount_rub": "120000",
        "f10_payment": "10 б/д по оригиналам",
        "f11_postal_addr": "",
        "f12_ext_id": "ATI-9001",
        "f13_carrier": "ООО Тест-Перевозчик",
        "f14_carrier_inn": "0000000000",
        "f15_our_order_no": "Д-2026-0901",
        "f15_our_order_date": "2026-12-01",
        "f16_requests": "Тент, боковая погрузка",
    }

    # Первая карточка сохраняет новую сумму 250000
    save1 = client.post(
        "/reestr/Д-2026-0901/edit",
        data={**base_fields, "edit_token": t1, "f09_amount_rub": "250000"},
        follow_redirects=True,
    )
    assert save1.status_code == 200
    assert 'value="250000"' in save1.text
    t_fresh = _extract_edit_token(save1.text)
    assert t_fresh != t1

    # Вторая (устаревшая) форма меняет только номер заявки и несёт старую сумму 120000 и старый токен t2
    save2 = client.post(
        "/reestr/Д-2026-0901/edit",
        data={**base_fields, "edit_token": t2, "f01_order_no": "Т-101-СТАРАЯ-ФОРМА"},
    )
    assert save2.status_code == 409
    _assert_no_js_or_inline_style(save2.text)
    assert "дело изменено, обновите страницу" in save2.text.lower()
    assert "конфликт версий" in save2.text.lower()
    _assert_no_conflict_resubmit_form(save2.text, t2, t_fresh)
    assert "250 000" in save2.text or "250\u00a0000" in save2.text
    assert "Т-101-СТАРАЯ-ФОРМА" in save2.text  # показано только в таблице сравнения как несохранённое

    # Подстановка угаданных version/updated_at/expected_version без токена или со старым/чужим токеном -> 409
    demo_row = next(r for r in client.app.state.reestr_stub.rows if r["number"] == "Д-2026-0901")
    guessed = {
        "version": str(demo_row["version"]),
        "expected_version": str(demo_row["version"]),
        "updated_at": demo_row["updated_at"],
    }
    for extra in (
        guessed,
        {**guessed, "edit_token": t2},
        {**guessed, "edit_token": t_other},
        {**guessed, "edit_token": "0" * 64},
        {"edit_token": ""},
    ):
        attempt = client.post(
            "/reestr/Д-2026-0901/edit",
            data={**base_fields, **extra, "f01_order_no": "Т-101-УГАДАНО", "f09_amount_rub": "999999"},
        )
        assert attempt.status_code == 409
        _assert_no_conflict_resubmit_form(attempt.text, t2, t_fresh)

    # Отсутствующий или устаревший токен даже при ошибке валидации поля -> 409 (не 422), данные не меняются
    for bad_tok_extra in (
        {"edit_token": ""},
        {},
        {"edit_token": t2},
        {**guessed, "edit_token": t2},
    ):
        bad_tok_invalid_field = client.post(
            "/reestr/Д-2026-0901/edit",
            data={
                **base_fields,
                **bad_tok_extra,
                "f01_order_no": "Т-101-СЛОМАНО",
                "f09_amount_rub": "нечисло",
            },
        )
        assert bad_tok_invalid_field.status_code == 409
        _assert_no_conflict_resubmit_form(bad_tok_invalid_field.text, t2, t_fresh)

    # Не-ASCII / битый формат токена -> 409 (не 500 TypeError)
    for broken_tok in ("я" * 64, "0" * 63 + "я", "битый-токен", "A" * 64):
        bad_fmt = client.post(
            "/reestr/Д-2026-0901/edit",
            data={**base_fields, "edit_token": broken_tok, "f01_order_no": "Т-101-БИТЫЙ"},
        )
        assert bad_fmt.status_code == 409
        _assert_no_conflict_resubmit_form(bad_fmt.text, t_fresh)

    # С валидным токеном ошибка валидации даёт 422 и сохраняет токен для исправления
    bad_valid_tok = client.post(
        "/reestr/Д-2026-0901/edit",
        data={**base_fields, "edit_token": t_fresh, "f09_amount_rub": "нечисло"},
    )
    assert bad_valid_tok.status_code == 422
    assert _extract_edit_token(bad_valid_tok.text) == t_fresh

    # Запись не затёрлась
    fresh = client.get("/reestr/Д-2026-0901")
    assert fresh.status_code == 200
    fresh_tok = _extract_edit_token(fresh.text)
    assert fresh_tok == t_fresh
    assert 'value="250000"' in fresh.text
    assert 'value="Т-101"' in fresh.text
    assert "Т-101-СТАРАЯ-ФОРМА" not in fresh.text
    assert "Т-101-УГАДАНО" not in fresh.text

    # С актуальным токеном правка проходит (303 -> редирект)
    ok = client.post(
        "/reestr/Д-2026-0901/edit",
        data={**base_fields, "edit_token": fresh_tok, "f09_amount_rub": "250000", "f01_order_no": "Т-101-АКТУАЛ"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    after = client.get("/reestr/Д-2026-0901")
    assert 'value="Т-101-АКТУАЛ"' in after.text


def _setup_sqlite_reestr(client, monkeypatch) -> None:
    with client.app.state.db.lock:
        client.app.state.db.conn.executescript("""
            CREATE TABLE IF NOT EXISTS reestr_cases (
                id INTEGER PRIMARY KEY,
                package_id INTEGER,
                number TEXT NOT NULL UNIQUE,
                version INTEGER NOT NULL DEFAULT 1,
                f01_order_no TEXT NOT NULL DEFAULT '',
                f02_order_date TEXT NOT NULL DEFAULT '',
                f03_customer TEXT NOT NULL DEFAULT '',
                f04_customer_inn TEXT NOT NULL DEFAULT '',
                f05_customer_addr TEXT NOT NULL DEFAULT '',
                f06_route TEXT NOT NULL DEFAULT '',
                f07_driver TEXT NOT NULL DEFAULT '',
                f08_vehicle TEXT NOT NULL DEFAULT '',
                f09_amount_rub INTEGER,
                f10_payment TEXT NOT NULL DEFAULT '',
                f11_postal_addr TEXT NOT NULL DEFAULT '',
                f12_ext_id TEXT NOT NULL DEFAULT '',
                f13_carrier TEXT NOT NULL DEFAULT '',
                f14_carrier_inn TEXT NOT NULL DEFAULT '',
                f15_our_order_no TEXT NOT NULL DEFAULT '',
                f15_our_order_date TEXT NOT NULL DEFAULT '',
                f16_requests TEXT NOT NULL DEFAULT '',
                f17_tn_sent INTEGER NOT NULL DEFAULT 0,
                tn_sent_at TEXT NOT NULL DEFAULT '',
                crm_stage TEXT NOT NULL DEFAULT 'v_puti',
                reestr_stage TEXT NOT NULL DEFAULT 'v_puti',
                mirror_sent_at TEXT NOT NULL DEFAULT '',
                unparsed_json TEXT NOT NULL DEFAULT '[]',
                manual_json TEXT NOT NULL DEFAULT '[]',
                owner TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'robot',
                received_at TEXT NOT NULL DEFAULT '',
                last_change_at TEXT NOT NULL DEFAULT '',
                deleted_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS reestr_log (
                id INTEGER PRIMARY KEY,
                number TEXT NOT NULL,
                at TEXT NOT NULL,
                actor TEXT NOT NULL,
                via TEXT NOT NULL,
                field TEXT NOT NULL,
                old_value TEXT NOT NULL,
                new_value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reestr_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            INSERT OR IGNORE INTO packages (number, year, seq, status, stage, source)
            VALUES ('Д-2026-0777', 2026, 777, 'active', 'v_puti', 'manual');
            INSERT OR REPLACE INTO reestr_cases (
                package_id, number, version, f01_order_no, f02_order_date, f03_customer, f09_amount_rub,
                reestr_stage, received_at, last_change_at, created_at, updated_at
            ) VALUES (
                (SELECT id FROM packages WHERE number='Д-2026-0777'),
                'Д-2026-0777', 1, 'Т-777', '2026-12-01', 'ООО Реальный БД', 100000,
                'v_puti', '2026-12-01T10:00:00+03:00', '2026-12-01T10:00:00+03:00',
                '2026-12-01T10:00:00+03:00', '2026-12-01T10:00:00+03:00'
            );
        """)

    fake_reestr = types.ModuleType("app.reestr")

    def select_reestr(db, filters):
        rows = db.q("SELECT * FROM reestr_cases WHERE deleted_at = '' ORDER BY id DESC")
        return {"items": rows, "page": 1, "pages": 1, "total": len(rows)}

    def upsert_reestr(conn, number, fields, *, actor="", via="manual", now=""):
        assert conn.in_transaction
        sets = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [now, now, number]
        conn.execute(
            f"UPDATE reestr_cases SET {sets}, last_change_at = ?, updated_at = ? WHERE number = ?",
            vals,
        )
        for k, v in fields.items():
            conn.execute(
                "INSERT INTO reestr_log (number, at, actor, via, field, old_value, new_value) "
                "VALUES (?, ?, ?, ?, ?, '', ?)",
                (number, now, actor, via, k, "" if v is None else str(v)),
            )

    fake_reestr.select_reestr = select_reestr
    fake_reestr.upsert_reestr = upsert_reestr
    monkeypatch.setitem(sys.modules, "app.reestr", fake_reestr)


def test_reestr_optimistic_lock_two_cards_sqlite_tx(client, monkeypatch):
    # Проверяем ту же блокировку в реальной SQLite-транзакции поверх app.reestr + reestr_cases
    _setup_sqlite_reestr(client, monkeypatch)

    card1 = client.get("/reestr/Д-2026-0777")
    card2 = client.get("/reestr/Д-2026-0777")
    assert card1.status_code == 200 and card2.status_code == 200
    t1 = _extract_edit_token(card1.text)
    t2 = _extract_edit_token(card2.text)
    assert t1 == t2

    token = client.cookies["delo_csrf"]
    base_fields = {
        "csrf": token,
        "f01_order_no": "Т-777",
        "f02_order_date": "2026-12-01",
        "f03_customer": "ООО Реальный БД",
        "f04_customer_inn": "",
        "f05_customer_addr": "",
        "f06_route": "",
        "f07_driver": "",
        "f08_vehicle": "",
        "f09_amount_rub": "100000",
        "f10_payment": "",
        "f11_postal_addr": "",
        "f12_ext_id": "",
        "f13_carrier": "",
        "f14_carrier_inn": "",
        "f15_our_order_no": "",
        "f15_our_order_date": "",
        "f16_requests": "",
    }

    r1 = client.post(
        "/reestr/Д-2026-0777/edit",
        data={**base_fields, "edit_token": t1, "f09_amount_rub": "333000"},
        follow_redirects=True,
    )
    assert r1.status_code == 200
    assert 'value="333000"' in r1.text
    t_v2 = _extract_edit_token(r1.text)
    assert t_v2 != t1

    r2 = client.post(
        "/reestr/Д-2026-0777/edit",
        data={**base_fields, "edit_token": t2, "f01_order_no": "Т-777-ЗАТИРКА"},
    )
    assert r2.status_code == 409
    assert "дело изменено, обновите страницу" in r2.text.lower()
    _assert_no_conflict_resubmit_form(r2.text, t2, t_v2)

    # После 409 подставляем угаданные version/updated_at/expected_version (и старый токен) -> 409, данные не изменились
    row_now = client.app.state.db.one(
        "SELECT version, updated_at FROM reestr_cases WHERE number = 'Д-2026-0777'"
    )
    for extra in (
        {"edit_token": t2},
        {},
        {
            "version": str(row_now["version"]),
            "expected_version": str(row_now["version"]),
            "updated_at": row_now["updated_at"],
        },
        {
            "version": str(row_now["version"]),
            "expected_version": str(row_now["version"]),
            "updated_at": row_now["updated_at"],
            "edit_token": t2,
        },
    ):
        r_guess = client.post(
            "/reestr/Д-2026-0777/edit",
            data={**base_fields, **extra, "f01_order_no": "Т-777-ЗАТИРКА", "f09_amount_rub": "999999"},
        )
        assert r_guess.status_code == 409
        _assert_no_conflict_resubmit_form(r_guess.text, t2, t_v2)

    row = client.app.state.db.one("SELECT version, f01_order_no, f09_amount_rub FROM reestr_cases WHERE number = 'Д-2026-0777'")
    assert row["version"] == 2
    assert row["f09_amount_rub"] == 333000
    assert row["f01_order_no"] == "Т-777"

    # С актуальным токеном -> 303 и запись проходит
    ok = client.post(
        "/reestr/Д-2026-0777/edit",
        data={**base_fields, "edit_token": t_v2, "f09_amount_rub": "333000", "f01_order_no": "Т-777-ОК"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    row_after = client.app.state.db.one("SELECT version, f01_order_no, f09_amount_rub FROM reestr_cases WHERE number = 'Д-2026-0777'")
    assert row_after["version"] == 3
    assert row_after["f09_amount_rub"] == 333000
    assert row_after["f01_order_no"] == "Т-777-ОК"


def test_reestr_two_edits_same_second_185959_no_timestamp_shift(client, monkeypatch):
    from datetime import datetime
    import app.reestr_ui as reestr_ui

    fixed_dt = datetime(2026, 12, 1, 18, 59, 59, tzinfo=reestr_ui.MSK)
    expected_iso = "2026-12-01T18:59:59+03:00"
    monkeypatch.setattr(reestr_ui, "now_msk", lambda: fixed_dt)

    # 1. Демо-режим: две правки подряд в 18:59:59
    monkeypatch.setenv("REESTR_DEMO", "1")
    card = client.get("/reestr/Д-2026-0901")
    assert card.status_code == 200
    t1 = _extract_edit_token(card.text)

    token = client.cookies["delo_csrf"]
    demo_base = {
        "csrf": token,
        "f01_order_no": "Т-101",
        "f02_order_date": "2026-12-01",
        "f03_customer": "ООО Тестовый заказчик",
        "f04_customer_inn": "",
        "f05_customer_addr": "",
        "f06_route": "Город А -> Город Б",
        "f07_driver": "Иванов Тест",
        "f08_vehicle": "А000АА21",
        "f09_amount_rub": "120000",
        "f10_payment": "10 б/д по оригиналам",
        "f11_postal_addr": "",
        "f12_ext_id": "ATI-9001",
        "f13_carrier": "ООО Тест-Перевозчик",
        "f14_carrier_inn": "0000000000",
        "f15_our_order_no": "Д-2026-0901",
        "f15_our_order_date": "2026-12-01",
        "f16_requests": "Тент, боковая погрузка",
    }

    e1 = client.post(
        "/reestr/Д-2026-0901/edit",
        data={**demo_base, "edit_token": t1, "f09_amount_rub": "210000"},
        follow_redirects=True,
    )
    assert e1.status_code == 200
    t2 = _extract_edit_token(e1.text)
    assert t2 != t1

    e2 = client.post(
        "/reestr/Д-2026-0901/edit",
        data={**demo_base, "edit_token": t2, "f09_amount_rub": "210000", "f01_order_no": "Т-185959"},
        follow_redirects=True,
    )
    assert e2.status_code == 200
    t3 = _extract_edit_token(e2.text)
    assert t3 != t2

    store = client.app.state.reestr_stub
    demo_row = next(r for r in store.rows if r["number"] == "Д-2026-0901")
    assert demo_row["version"] == 3
    assert demo_row["last_change_at"] == expected_iso
    assert demo_row["updated_at"] == expected_iso
    demo_manual_logs = [l for l in store.logs if l["number"] == "Д-2026-0901" and l["via"] == "manual"]
    assert len(demo_manual_logs) == 2
    assert all(l["at"] == expected_iso for l in demo_manual_logs)

    # 2. SQLite-режим: две правки подряд в 18:59:59
    monkeypatch.delenv("REESTR_DEMO", raising=False)
    _setup_sqlite_reestr(client, monkeypatch)
    db_card = client.get("/reestr/Д-2026-0777")
    assert db_card.status_code == 200
    dt1 = _extract_edit_token(db_card.text)

    db_base = {
        "csrf": token,
        "f01_order_no": "Т-777",
        "f02_order_date": "2026-12-01",
        "f03_customer": "ООО Реальный БД",
        "f04_customer_inn": "",
        "f05_customer_addr": "",
        "f06_route": "",
        "f07_driver": "",
        "f08_vehicle": "",
        "f09_amount_rub": "100000",
        "f10_payment": "",
        "f11_postal_addr": "",
        "f12_ext_id": "",
        "f13_carrier": "",
        "f14_carrier_inn": "",
        "f15_our_order_no": "",
        "f15_our_order_date": "",
        "f16_requests": "",
    }

    de1 = client.post(
        "/reestr/Д-2026-0777/edit",
        data={**db_base, "edit_token": dt1, "f09_amount_rub": "222000"},
        follow_redirects=True,
    )
    assert de1.status_code == 200
    dt2 = _extract_edit_token(de1.text)
    assert dt2 != dt1

    de2 = client.post(
        "/reestr/Д-2026-0777/edit",
        data={**db_base, "edit_token": dt2, "f09_amount_rub": "222000", "f01_order_no": "Т-777-185959"},
        follow_redirects=True,
    )
    assert de2.status_code == 200
    dt3 = _extract_edit_token(de2.text)
    assert dt3 != dt2

    db_row = client.app.state.db.one(
        "SELECT version, last_change_at, updated_at FROM reestr_cases WHERE number = 'Д-2026-0777'"
    )
    assert db_row["version"] == 3
    assert db_row["last_change_at"] == expected_iso
    assert db_row["updated_at"] == expected_iso
    db_logs = client.app.state.db.q("SELECT at FROM reestr_log WHERE number = 'Д-2026-0777'")
    assert len(db_logs) == 2
    assert all(entry["at"] == expected_iso for entry in db_logs)


def test_reestr_roles_csrf_delete_and_settings(tmp_path, monkeypatch):
    local = _basic_client(tmp_path, monkeypatch, demo=True)

    # Operator: read-only, no edit/delete/settings controls, 403 on POST (no token leaked)
    oper_page = local.get("/reestr", auth=("oper", "oper-pass"))
    assert oper_page.status_code == 200
    assert "/reestr/settings" not in oper_page.text
    oper_card = local.get("/reestr/Д-2026-0901", auth=("oper", "oper-pass"))
    assert oper_card.status_code == 200
    assert 'name="edit_token"' not in oper_card.text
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

    # Admin confirmation page + soft delete (требует актуальный edit_token)
    confirm = local.get("/reestr/Д-2026-0904/delete", auth=("sergey", "admin-pass"))
    assert confirm.status_code == 200
    assert "Подтвердить удаление" in confirm.text
    del_token = _extract_edit_token(confirm.text, expected_count=2)

    # Удаление без токена или с угаданными version/updated_at -> 409 и запись остаётся
    del_no_tok = local.post(
        "/reestr/Д-2026-0904/delete",
        data={"csrf": admin_csrf, "confirm": "yes", "version": "1", "expected_version": "1"},
        auth=("sergey", "admin-pass"),
    )
    assert del_no_tok.status_code == 409
    _assert_no_conflict_resubmit_form(del_no_tok.text, del_token)
    assert local.get("/reestr/Д-2026-0904", auth=("sergey", "admin-pass")).status_code == 200

    # Чужой токен (или после правки дела) для delete -> 409
    other_card = local.get("/reestr/Д-2026-0901", auth=("sergey", "admin-pass"))
    other_tok = _extract_edit_token(other_card.text)
    del_wrong_tok = local.post(
        "/reestr/Д-2026-0904/delete",
        data={"csrf": admin_csrf, "confirm": "yes", "edit_token": other_tok},
        auth=("sergey", "admin-pass"),
    )
    assert del_wrong_tok.status_code == 409
    _assert_no_conflict_resubmit_form(del_wrong_tok.text, del_token, other_tok)

    deleted = local.post(
        "/reestr/Д-2026-0904/delete",
        data={"csrf": admin_csrf, "confirm": "yes", "edit_token": del_token},
        auth=("sergey", "admin-pass"),
        follow_redirects=True,
    )
    assert deleted.status_code == 200
    assert "Д-2026-0904" not in deleted.text
    assert local.get("/reestr/Д-2026-0904", auth=("sergey", "admin-pass")).status_code == 404


def test_reestr_edit_token_invalidated_after_process_restart(tmp_path, monkeypatch):
    import importlib
    import app.main as app_main
    import app.reestr_ui as reestr_ui

    # Процесс 1: получаем токен на карточке
    client1 = _basic_client(tmp_path, monkeypatch, demo=False)
    _setup_sqlite_reestr(client1, monkeypatch)

    card_before = client1.get("/reestr/Д-2026-0777", auth=("sergey", "admin-pass"))
    assert card_before.status_code == 200
    old_token = _extract_edit_token(card_before.text)
    del_before = client1.get("/reestr/Д-2026-0777/delete", auth=("sergey", "admin-pass"))
    assert del_before.status_code == 200
    old_del_token = _extract_edit_token(del_before.text, expected_count=2)
    assert old_del_token == old_token

    # Имитируем перезапуск процесса: перезагрузка модулей генерирует новый случайный секрет процесса
    reloaded_reestr_ui = importlib.reload(reestr_ui)
    importlib.reload(app_main)
    client2 = TestClient(app_main.create_app())
    assert reloaded_reestr_ui._EDIT_TOKEN_SECRET != b""

    auth = ("sergey", "admin-pass")
    client2.get("/reestr/Д-2026-0777", auth=auth)
    csrf2 = client2.cookies["delo_csrf"]

    # Старый токен после перезапуска даёт 409 при правке и удалении, данные в БД не меняются
    stale_edit = client2.post(
        "/reestr/Д-2026-0777/edit",
        data={
            "csrf": csrf2,
            "edit_token": old_token,
            "version": "1",
            "expected_version": "1",
            "updated_at": "2026-12-01T10:00:00+03:00",
            "f01_order_no": "Т-777-ПОСЛЕ-РЕСТАРТА",
            "f02_order_date": "2026-12-01",
            "f03_customer": "ООО Реальный БД",
            "f09_amount_rub": "999000",
        },
        auth=auth,
    )
    assert stale_edit.status_code == 409
    _assert_no_conflict_resubmit_form(stale_edit.text, old_token)

    stale_delete = client2.post(
        "/reestr/Д-2026-0777/delete",
        data={
            "csrf": csrf2,
            "confirm": "yes",
            "edit_token": old_del_token,
            "version": "1",
            "expected_version": "1",
            "updated_at": "2026-12-01T10:00:00+03:00",
        },
        auth=auth,
    )
    assert stale_delete.status_code == 409
    _assert_no_conflict_resubmit_form(stale_delete.text, old_del_token)

    row = client2.app.state.db.one(
        "SELECT version, f01_order_no, f09_amount_rub, deleted_at FROM reestr_cases WHERE number = 'Д-2026-0777'"
    )
    assert row["version"] == 1
    assert row["f01_order_no"] == "Т-777"
    assert row["f09_amount_rub"] == 100000
    assert row["deleted_at"] == ""

    # Новый токен нового процесса работает штатно (303)
    card_after = client2.get("/reestr/Д-2026-0777", auth=auth)
    assert card_after.status_code == 200
    new_token = _extract_edit_token(card_after.text)
    assert new_token != old_token

    ok_edit = client2.post(
        "/reestr/Д-2026-0777/edit",
        data={
            "csrf": csrf2,
            "edit_token": new_token,
            "f01_order_no": "Т-777-НОВЫЙ-ПРОЦЕСС",
            "f02_order_date": "2026-12-01",
            "f03_customer": "ООО Реальный БД",
            "f09_amount_rub": "111000",
        },
        auth=auth,
        follow_redirects=False,
    )
    assert ok_edit.status_code == 303
    row_after = client2.app.state.db.one(
        "SELECT version, f01_order_no, f09_amount_rub FROM reestr_cases WHERE number = 'Д-2026-0777'"
    )
    assert row_after["version"] == 2
    assert row_after["f01_order_no"] == "Т-777-НОВЫЙ-ПРОЦЕСС"
    assert row_after["f09_amount_rub"] == 111000


def test_reestr_missing_or_stale_token_with_invalid_field_returns_409(client, monkeypatch):
    _setup_sqlite_reestr(client, monkeypatch)

    card1 = client.get("/reestr/Д-2026-0777")
    assert card1.status_code == 200
    t1 = _extract_edit_token(card1.text)
    token = client.cookies["delo_csrf"]

    base = {
        "csrf": token,
        "f01_order_no": "Т-777",
        "f02_order_date": "2026-12-01",
        "f03_customer": "ООО Реальный БД",
        "f09_amount_rub": "100000",
    }

    # Сохраняем первую правку, чтобы t1 стал устаревшим
    save1 = client.post(
        "/reestr/Д-2026-0777/edit",
        data={**base, "edit_token": t1, "f09_amount_rub": "200000"},
        follow_redirects=True,
    )
    assert save1.status_code == 200
    t2 = _extract_edit_token(save1.text)
    assert t2 != t1

    # 1. Отсутствующий токен + невалидное поле -> 409, данные не меняются
    for missing_extra in ({}, {"edit_token": ""}):
        r_missing = client.post(
            "/reestr/Д-2026-0777/edit",
            data={
                **base,
                **missing_extra,
                "f01_order_no": "Т-777-НЕ-ДОЛЖНО-СОХРАНИТЬСЯ",
                "f02_order_date": "2026-99-99",
                "f09_amount_rub": "нечисло",
            },
        )
        assert r_missing.status_code == 409
        _assert_no_conflict_resubmit_form(r_missing.text, t1, t2)

    # 2. Устаревший токен + невалидное поле -> 409, данные не меняются
    r_stale = client.post(
        "/reestr/Д-2026-0777/edit",
        data={
            **base,
            "edit_token": t1,
            "f01_order_no": "Т-777-УСТАРЕВШИЙ-ТОКЕН",
            "f09_amount_rub": "9" * 5000,
        },
    )
    assert r_stale.status_code == 409
    _assert_no_conflict_resubmit_form(r_stale.text, t1, t2)

    row = client.app.state.db.one(
        "SELECT version, f01_order_no, f02_order_date, f09_amount_rub FROM reestr_cases WHERE number = 'Д-2026-0777'"
    )
    assert row["version"] == 2
    assert row["f01_order_no"] == "Т-777"
    assert row["f02_order_date"] == "2026-12-01"
    assert row["f09_amount_rub"] == 200000


def test_reestr_non_ascii_or_malformed_token_returns_409(client, monkeypatch):
    _setup_sqlite_reestr(client, monkeypatch)

    card = client.get("/reestr/Д-2026-0777")
    assert card.status_code == 200
    valid_token = _extract_edit_token(card.text)
    token = client.cookies["delo_csrf"]

    base = {
        "csrf": token,
        "f01_order_no": "Т-777-ПОДМЕНА",
        "f02_order_date": "2026-12-01",
        "f03_customer": "ООО Реальный БД",
        "f09_amount_rub": "555000",
    }

    for bad_token in (
        "я" * 64,
        "0" * 63 + "я",
        "токен-с-кириллицей",
        "deadbeef",
        "G" * 64,
        "0" * 64 + "a",
    ):
        r_edit = client.post(
            "/reestr/Д-2026-0777/edit",
            data={**base, "edit_token": bad_token},
        )
        assert r_edit.status_code == 409
        _assert_no_conflict_resubmit_form(r_edit.text, valid_token)

        r_del = client.post(
            "/reestr/Д-2026-0777/delete",
            data={"csrf": token, "confirm": "yes", "edit_token": bad_token},
        )
        assert r_del.status_code == 409
        _assert_no_conflict_resubmit_form(r_del.text, valid_token)

    row = client.app.state.db.one(
        "SELECT version, f01_order_no, f09_amount_rub, deleted_at FROM reestr_cases WHERE number = 'Д-2026-0777'"
    )
    assert row["version"] == 1
    assert row["f01_order_no"] == "Т-777"
    assert row["f09_amount_rub"] == 100000
    assert row["deleted_at"] == ""


def test_reestr_token_checked_before_amount_parse_and_without_strip(client, monkeypatch):
    _setup_sqlite_reestr(client, monkeypatch)

    card1 = client.get("/reestr/Д-2026-0777")
    assert card1.status_code == 200
    t1 = _extract_edit_token(card1.text)
    token = client.cookies["delo_csrf"]

    base = {
        "csrf": token,
        "f01_order_no": "Т-777",
        "f02_order_date": "2026-12-01",
        "f03_customer": "ООО Реальный БД",
        "f09_amount_rub": "100000",
    }

    # Делаем одну правку, чтобы t1 стал устаревшим, а t2 — актуальным
    save1 = client.post(
        "/reestr/Д-2026-0777/edit",
        data={**base, "edit_token": t1, "f09_amount_rub": "150000"},
        follow_redirects=True,
    )
    assert save1.status_code == 200
    t2 = _extract_edit_token(save1.text)
    assert t2 != t1

    zeroes_5000 = "0" * 5000

    # 1. 5000 нулей в сумме + нет токена -> 409 (не 500 ValueError)
    for missing_extra in ({}, {"edit_token": ""}):
        r_no_tok = client.post(
            "/reestr/Д-2026-0777/edit",
            data={**base, **missing_extra, "f09_amount_rub": zeroes_5000},
        )
        assert r_no_tok.status_code == 409
        _assert_no_conflict_resubmit_form(r_no_tok.text, t1, t2)

    # 2. 5000 нулей в сумме + устаревший токен -> 409 (не 500 ValueError)
    r_stale_zeroes = client.post(
        "/reestr/Д-2026-0777/edit",
        data={**base, "edit_token": t1, "f09_amount_rub": zeroes_5000},
    )
    assert r_stale_zeroes.status_code == 409
    _assert_no_conflict_resubmit_form(r_stale_zeroes.text, t1, t2)

    # 3. Актуальный токен с неразрывным пробелом / пробелами -> 409 (без strip) для edit и delete
    for padded_tok in (
        f"{t2}\u00a0",
        f"\u00a0{t2}",
        f"{t2} ",
        f" {t2}",
        f"{t2}\n",
        f"{t2}\t",
    ):
        r_pad_edit = client.post(
            "/reestr/Д-2026-0777/edit",
            data={**base, "edit_token": padded_tok, "f09_amount_rub": "777000"},
        )
        assert r_pad_edit.status_code == 409
        _assert_no_conflict_resubmit_form(r_pad_edit.text, t2)

        r_pad_del = client.post(
            "/reestr/Д-2026-0777/delete",
            data={"csrf": token, "confirm": "yes", "edit_token": padded_tok},
        )
        assert r_pad_del.status_code == 409
        _assert_no_conflict_resubmit_form(r_pad_del.text, t2)

    # 4. Валидный токен + реально плохое поле -> 422 (как раньше), включая 5000 нулей без 500
    for bad_fields in (
        {"f09_amount_rub": "нечисло"},
        {"f02_order_date": "2026-99-99"},
        {"f09_amount_rub": zeroes_5000},
    ):
        r_bad_field = client.post(
            "/reestr/Д-2026-0777/edit",
            data={**base, "edit_token": t2, **bad_fields},
        )
        assert r_bad_field.status_code == 422
        assert _extract_edit_token(r_bad_field.text) == t2

    # 5. Актуальный токен без мусора -> 303 и данные сохраняются
    r_ok = client.post(
        "/reestr/Д-2026-0777/edit",
        data={**base, "edit_token": t2, "f01_order_no": "Т-777-ЧИСТЫЙ", "f09_amount_rub": "175000"},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303

    row_after = client.app.state.db.one(
        "SELECT version, f01_order_no, f09_amount_rub, deleted_at FROM reestr_cases WHERE number = 'Д-2026-0777'"
    )
    assert row_after["version"] == 3
    assert row_after["f01_order_no"] == "Т-777-ЧИСТЫЙ"
    assert row_after["f09_amount_rub"] == 175000
    assert row_after["deleted_at"] == ""

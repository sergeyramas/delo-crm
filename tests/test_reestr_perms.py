"""Права реестра: operator, dispatcher, admin, CSRF, без script на ответе."""

import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import hash_password
from app.domain import now_iso


def _app(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "delo.db"))
    monkeypatch.setenv("INBOUND_SECRET", "test-inbound-secret-value")
    monkeypatch.setenv("AUTH_MODE", "basic")
    monkeypatch.setenv("NOTIFY_TG", "0")
    monkeypatch.setenv("MESSENGER_CHECK", "off")
    monkeypatch.setenv("DELO_USER_SERGEY_PASSWORD", "operator-test-pass")
    monkeypatch.setenv("DELO_USER_SERGEY_ROLE", "operator")
    monkeypatch.setenv("DELO_USER_ANDREY_PASSWORD", "admin-test-pass")
    monkeypatch.setenv("DELO_USER_ANDREY_ROLE", "admin")
    from app.main import create_app

    app = create_app()
    with app.state.db.tx() as conn:
        conn.execute(
            """INSERT INTO users (login, display_name, role_code, password_hash, active, created_at)
               VALUES ('dispatcher', 'Диспетчер Тест', 'dispatcher', ?, 1, ?)""",
            (hash_password("dispatcher-test-pass"), now_iso()),
        )
    return app


def _clients(app):
    operator = TestClient(app)
    operator.auth = ("sergey", "operator-test-pass")
    dispatcher = TestClient(app)
    dispatcher.auth = ("dispatcher", "dispatcher-test-pass")
    admin = TestClient(app)
    admin.auth = ("andrey", "admin-test-pass")
    return operator, dispatcher, admin


def _token(client):
    response = client.get("/api/reestr")
    assert response.status_code == 200, response.text
    return client.cookies.get("delo_csrf")


def _seed(client):
    response = client.post(
        "/s/inbound/doc",
        json={
            "source": "manual",
            "number": "Д-2026-0301",
            "client_name": "ООО Тестовый заказчик",
            "text": "заявка",
            "idempotent": True,
            "reestr": {"f03_customer": "ООО Тестовый заказчик", "f09_amount_rub": 50000},
        },
        headers={"X-Inbound-Secret": "test-inbound-secret-value"},
    )
    assert response.status_code == 200, response.text


def _clean(html: str) -> None:
    lowered = html.lower()
    assert "<script" not in lowered
    assert "javascript:" not in lowered
    for attr in ("onclick", "onload", "onerror", "onmouseover", "onfocus", "onchange"):
        assert not re.search(rf"[\s\"']{attr}\s*=", lowered)


def test_roles_csrf_and_no_script(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    operator, dispatcher, admin = _clients(app)
    _seed(admin)

    denied = operator.post(
        "/reestr/Д-2026-0301/edit",
        data={"csrf": _token(operator), "f03_customer": "Чужое имя"},
        follow_redirects=False,
    )
    assert denied.status_code == 403
    assert "недоступно" in denied.json()["error"]
    assert app.state.db.one("SELECT f03_customer FROM reestr_cases")["f03_customer"] == "ООО Тестовый заказчик"

    no_csrf = admin.post(
        "/reestr/Д-2026-0301/edit",
        data={"f03_customer": "Чужое имя"},
        follow_redirects=False,
    )
    assert no_csrf.status_code == 403
    assert app.state.db.one("SELECT f03_customer FROM reestr_cases")["f03_customer"] == "ООО Тестовый заказчик"

    card = dispatcher.get("/reestr/Д-2026-0301")
    token_match = re.search(r'name="edit_token" value="([^"]+)"', card.text)
    assert token_match, "форма правки должна нести edit_token"
    edited = dispatcher.post(
        "/reestr/Д-2026-0301/edit",
        data={
            "csrf": _token(dispatcher),
            "edit_token": token_match.group(1),
            "f16_requests": "просьба тестовая",
        },
        follow_redirects=False,
    )
    assert edited.status_code == 303, edited.text
    assert "note=saved" in edited.headers["location"]
    assert app.state.db.one("SELECT f16_requests FROM reestr_cases")["f16_requests"] == "просьба тестовая"
    journal = app.state.db.one(
        "SELECT actor, via, new_value FROM reestr_log WHERE field = 'f16_requests' ORDER BY id DESC LIMIT 1"
    )
    assert journal["actor"] == "dispatcher"
    assert journal["via"] == "manual"
    assert journal["new_value"] == "просьба тестовая"

    blocked_delete = dispatcher.post(
        "/reestr/Д-2026-0301/delete",
        data={"csrf": _token(dispatcher)},
        follow_redirects=False,
    )
    assert blocked_delete.status_code == 403
    assert app.state.db.one("SELECT deleted_at FROM reestr_cases")["deleted_at"] == ""

    bad_setting = dispatcher.post(
        "/reestr/settings",
        data={"csrf": _token(dispatcher), "close_hour": "18:00"},
        follow_redirects=False,
    )
    assert bad_setting.status_code == 403
    assert app.state.db.one("SELECT value FROM reestr_settings WHERE key = 'close_hour'")["value"] == "19:00"

    invalid = admin.post(
        "/reestr/settings",
        data={"csrf": _token(admin), "close_hour": "25:99"},
        follow_redirects=False,
    )
    assert invalid.status_code == 422
    assert app.state.db.one("SELECT value FROM reestr_settings WHERE key = 'close_hour'")["value"] == "19:00"

    saved = admin.post(
        "/reestr/settings",
        data={"csrf": _token(admin), "close_hour": "18:30", "id_source": "manual"},
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text
    assert app.state.db.one("SELECT value FROM reestr_settings WHERE key = 'close_hour'")["value"] == "18:30"
    following = admin.get("/api/reestr", params={"date_from": "2020-01-01", "date_to": "2099-12-31"})
    assert following.json()["settings"]["close_hour"] == "18:30"
    assert following.json()["settings"]["id_source"] == "manual"

    delete_page = admin.get("/reestr/Д-2026-0301/delete")
    delete_token = re.search(r'name="edit_token" value="([^"]+)"', delete_page.text)
    assert delete_token, "подтверждение удаления должно нести edit_token"
    removed = admin.post(
        "/reestr/Д-2026-0301/delete",
        data={"csrf": _token(admin), "edit_token": delete_token.group(1)},
        follow_redirects=False,
    )
    assert removed.status_code == 303
    hidden = admin.get("/api/reestr", params={"date_from": "2020-01-01", "date_to": "2099-12-31"})
    assert hidden.json()["total"] == 0
    assert app.state.db.one("SELECT deleted_at FROM reestr_cases")["deleted_at"] != ""

    readable = operator.get("/api/reestr")
    assert readable.status_code == 200
    assert "script-src 'none'" in readable.headers["content-security-policy"]
    _clean(readable.text)
    page = operator.get("/reestr")
    if page.status_code == 200 and "html" in page.headers.get("content-type", ""):
        _clean(page.text)
        assert "Реестр заявок" in page.text
    for path in Path("app/templates").glob("reestr*.html"):
        _clean(path.read_text(encoding="utf-8"))

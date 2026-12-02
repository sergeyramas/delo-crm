"""Имя в шапке при AUTH_MODE=proxy: заголовок прокси, экранирование, запасное «Пользователь»."""

from fastapi.testclient import TestClient

from app.auth import PROXY_ANON_NAME, proxy_who, sanitize_proxy_name
from tests.conftest import SECRET


def _client(tmp_path, monkeypatch, *, gate: str = "", display: str | None = "Андрей (логист)"):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "delo.db"))
    monkeypatch.setenv("INBOUND_SECRET", SECRET)
    monkeypatch.setenv("AUTH_MODE", "proxy")
    monkeypatch.setenv("NOTIFY_TG", "0")
    monkeypatch.setenv("MESSENGER_CHECK", "off")
    if gate:
        monkeypatch.setenv("UI_GATE_SECRET", gate)
    else:
        monkeypatch.delenv("UI_GATE_SECRET", raising=False)
    if display is None:
        monkeypatch.delenv("UI_DISPLAY_NAME", raising=False)
    else:
        monkeypatch.setenv("UI_DISPLAY_NAME", display)
    from app.main import create_app

    return TestClient(create_app())


def _who(html_text: str) -> str:
    start = html_text.find('<span class="who">')
    assert start != -1, html_text[:500]
    start += len('<span class="who">')
    end = html_text.find("</span>", start)
    return html_text[start:end]


def test_sanitize_strips_controls_and_caps_length():
    assert sanitize_proxy_name("  Сергей\r\nАдмин  ") == "СергейАдмин"
    assert sanitize_proxy_name("A" * 200) == "A" * 80
    assert sanitize_proxy_name(" \t ") == ""
    assert sanitize_proxy_name(None) == ""
    assert sanitize_proxy_name("Имя\x00\x1b<script>") == "Имя<script>"


def test_proxy_without_header_shows_neutral_not_andrey(tmp_path, monkeypatch):
    local = _client(tmp_path, monkeypatch)
    text = local.get("/").text
    who = _who(text)
    assert who == PROXY_ANON_NAME
    assert "Андрей (логист)" not in text
    # даже если в env явно стоит старое имя по умолчанию
    assert local.get("/reestr?date_from=&date_to=").text.count(PROXY_ANON_NAME) >= 1


def test_proxy_header_known_login_shows_account_name(tmp_path, monkeypatch):
    local = _client(tmp_path, monkeypatch)
    sergey = local.get("/", headers={"X-Remote-User": "sergey"}).text
    assert _who(sergey) == "Сергей · Админ"
    andrey = local.get("/", headers={"X-Remote-User": "ANDREY"}).text  # регистр не важен
    assert _who(andrey) == "Андрей (логист) · Админ"


def test_proxy_header_unknown_shows_sanitized_value(tmp_path, monkeypatch):
    local = _client(tmp_path, monkeypatch)
    # HTTP-заголовок в тестах — ASCII; кириллицу проверяем в unit-тесте ниже.
    text = local.get("/", headers={"X-Remote-User": "  Lidia  "}).text
    assert _who(text) == "Lidia"
    fallback = local.get("/", headers={"Remote-User": "cabinet"}).text
    assert _who(fallback) == "cabinet"
    both = local.get("/", headers={"X-Remote-User": "first", "Remote-User": "second"}).text
    assert _who(both) == "first"


def test_proxy_header_is_escaped_in_html(tmp_path, monkeypatch):
    local = _client(tmp_path, monkeypatch)
    payload = '<script>alert(1)</script>" onclick="evil'
    text = local.get("/", headers={"X-Remote-User": payload}).text
    who = _who(text)
    assert "<script>" not in text
    assert 'onclick="evil' not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in who
    assert "&quot;" in who or "&#34;" in who


def test_proxy_actor_name_uses_header(tmp_path, monkeypatch):
    local = _client(tmp_path, monkeypatch)
    from starlette.requests import Request

    from app.ui import actor_name

    async def receive():
        return {"type": "http.request", "body": b""}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [(b"x-remote-user", "sergey".encode())],
        "client": ("127.0.0.1", 123),
        "server": ("test", 80),
        "app": local.app,
    }
    request = Request(scope, receive)
    request.state.user = None
    assert actor_name(request) == "Сергей"
    scope2 = dict(scope)
    scope2["headers"] = []
    request2 = Request(scope2, receive)
    request2.state.user = None
    assert actor_name(request2) == PROXY_ANON_NAME


def test_proxy_with_gate_still_reads_name(tmp_path, monkeypatch):
    local = _client(tmp_path, monkeypatch, gate="gate-secret-value")
    denied = local.get("/", headers={"X-Remote-User": "sergey"})
    assert denied.status_code == 401
    ok = local.get("/", headers={"X-Delo-Gate": "gate-secret-value", "X-Remote-User": "sergey"})
    assert ok.status_code == 200
    assert _who(ok.text) == "Сергей · Админ"
    anon = local.get("/", headers={"X-Delo-Gate": "gate-secret-value"})
    assert _who(anon.text) == PROXY_ANON_NAME


def test_off_mode_keeps_default_display_name(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "delo.db"))
    monkeypatch.setenv("INBOUND_SECRET", SECRET)
    monkeypatch.setenv("AUTH_MODE", "off")
    monkeypatch.setenv("NOTIFY_TG", "0")
    monkeypatch.setenv("MESSENGER_CHECK", "off")
    monkeypatch.delenv("UI_DISPLAY_NAME", raising=False)
    from app.main import create_app

    text = TestClient(create_app()).get("/").text
    assert _who(text) == "Андрей (логист)"
    # заголовок прокси в режиме off не подменяет подпись
    spoof = TestClient(create_app()).get("/", headers={"X-Remote-User": "hacker"}).text
    assert _who(spoof) == "Андрей (логист)"


def test_proxy_who_unit_does_not_use_unsanitized_value():
    class Headers(dict):
        def get(self, key, default=""):
            return super().get(key, default)

    class FakeDb:
        def one(self, *args, **kwargs):
            return None

        def q(self, *args, **kwargs):
            return []

    assert proxy_who(FakeDb(), Headers({"x-remote-user": "  a\x00b  "})) == "ab"
    assert proxy_who(FakeDb(), Headers({"x-remote-user": "  Лидия  "})) == "Лидия"
    assert proxy_who(FakeDb(), Headers()) == "Пользователь"

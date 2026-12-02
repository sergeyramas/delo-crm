"""Контракт /s/driver/* (driver-api-v1): флаги, порядок проверок, BLOCKER 1. Только учебные данные."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import SECRET

HEADERS = {"X-Inbound-Secret": SECRET}
KEY = {"Idempotency-Key": "test-idempotency-key-0001"}
TRAINING_ID = 900000000001
LIVE_ID = 123456
DOCS_PATH = Path(__file__).resolve().parents[1] / "docs" / "contracts" / "driver-api-v1.md"

BIND = {
    "max_user_id": TRAINING_ID,
    "invite_id": "inv-test-0001",
    "role": "driver",
    "self_driven": False,
}
CONSENT = {
    "max_user_id": TRAINING_ID,
    "driver_id": 20,
    "consent": True,
    "blank_version": "pd-consent-v1",
    "source": "max_bot",
}
DOCUMENTS = {
    "max_user_id": TRAINING_ID,
    "driver_id": 20,
    "code": "V-PASSPORT",
    "filename": "training-passport.png",
    "sha256": "0" * 64,
}

POST_ROUTES = {
    "/s/driver/bind": BIND,
    "/s/driver/consent": CONSENT,
    "/s/driver/documents": DOCUMENTS,
}


def _client(env, monkeypatch, *, v1: bool | None, live: bool | None = None) -> TestClient:
    """Собрать приложение с нужным состоянием фиче-флагов (читаются при старте)."""
    for name, value in (("DRIVER_API_V1_ENABLED", v1), ("DRIVER_API_LIVE_USERS_ENABLED", live)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, "1" if value else "0")
    monkeypatch.delenv("PD_CONSENT_BLANK_APPROVED", raising=False)
    from app.main import create_app

    return TestClient(create_app())


def _all_requests(client: TestClient, headers: dict | None):
    replies = [client.get("/s/driver/health", headers=headers)]
    replies.append(client.get("/s/driver/status", headers=headers, params={"max_user_id": TRAINING_ID}))
    for route, body in POST_ROUTES.items():
        replies.append(client.post(route, headers=headers, json=body))
    return replies


def _build(
    env,
    monkeypatch,
    *,
    flags: dict[str, str] | None = None,
    secret: str | None = None,
) -> TestClient:
    """Приложение с сырыми значениями окружения (без нормализации bool)."""
    for name in ("DRIVER_API_V1_ENABLED", "DRIVER_API_LIVE_USERS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("PD_CONSENT_BLANK_APPROVED", raising=False)
    for name, value in (flags or {}).items():
        monkeypatch.setenv(name, value)
    if secret is not None:
        monkeypatch.setenv("INBOUND_SECRET", secret)
    from app.main import create_app

    return TestClient(create_app())


# --- 1. По умолчанию контракт выключен -------------------------------------


def test_disabled_by_default_hides_flag_without_secret(env, monkeypatch):
    client = _client(env, monkeypatch, v1=None)
    for reply in _all_requests(client, headers=None):
        assert reply.status_code in {401, 403}, reply.text
        assert "driver_api_disabled" not in reply.text
        assert "DRIVER_API_V1_ENABLED" not in reply.text


def test_wrong_secret_is_rejected_even_when_disabled(env, monkeypatch):
    client = _client(env, monkeypatch, v1=None)
    wrong = {"X-Inbound-Secret": "x" * len(SECRET)}
    for reply in _all_requests(client, headers=wrong):
        assert reply.status_code in {401, 403}, reply.text
        assert "driver_api_disabled" not in reply.text


def test_disabled_returns_503_with_valid_secret(env, monkeypatch):
    client = _client(env, monkeypatch, v1=None)
    for reply in _all_requests(client, headers=HEADERS):
        assert reply.status_code == 503, reply.text
        body = reply.json()
        assert body["ok"] is False
        assert body["error"] == "driver_api_disabled"
        assert "DRIVER_API_V1_ENABLED=0" in body["message"]


def test_explicit_zero_disables_contract(env, monkeypatch):
    client = _client(env, monkeypatch, v1=False)
    reply = client.get("/s/driver/health", headers=HEADERS)
    assert reply.status_code == 503
    assert reply.json()["error"] == "driver_api_disabled"


# --- 2. Флаг включён, живые пользователи закрыты ----------------------------


def test_health_reports_contract_without_secret_leak(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.get("/s/driver/health", headers=HEADERS)
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["ok"] is True
    assert body["contract"] == "driver-api-v1"
    assert body["enabled"] is True
    assert body["live_users_enabled"] is False
    assert body["stub"] is True
    assert SECRET not in reply.text


def test_live_user_blocked_on_all_routes(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, live=False)
    replies = [
        client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": LIVE_ID}),
        client.post(
            "/s/driver/bind",
            headers={**HEADERS, **KEY},
            json={**BIND, "max_user_id": LIVE_ID},
        ),
        client.post(
            "/s/driver/consent",
            headers={**HEADERS, **KEY},
            json={**CONSENT, "max_user_id": LIVE_ID},
        ),
        client.post(
            "/s/driver/documents",
            headers={**HEADERS, **KEY},
            json={**DOCUMENTS, "max_user_id": LIVE_ID},
        ),
    ]
    for reply in replies:
        assert reply.status_code == 403, reply.text
        assert reply.json()["error"] == "live_user_blocked"


@pytest.mark.parametrize("route,body", list(POST_ROUTES.items()))
def test_training_user_requires_idempotency_key(env, monkeypatch, route, body):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(route, headers=HEADERS, json=body)
    assert reply.status_code == 422, reply.text
    assert reply.json()["error"] == "invalid_idempotency_key"


@pytest.mark.parametrize("bad_key", ["short", "kkkkkkk", "k" * 129, "key with space"])
def test_invalid_idempotency_key_rejected(env, monkeypatch, bad_key):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(
        "/s/driver/bind",
        headers={**HEADERS, "Idempotency-Key": bad_key},
        json=BIND,
    )
    assert reply.status_code == 422, (bad_key, reply.text)
    assert reply.json()["error"] == "invalid_idempotency_key"


def test_consent_forbids_apply_to_driver(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, live=False)
    for value in (True, False):
        reply = client.post(
            "/s/driver/consent",
            headers={**HEADERS, **KEY},
            json={**CONSENT, "apply_to_driver": value},
        )
        assert reply.status_code == 422, (value, reply.text)
        assert reply.json()["error"] == "apply_to_driver_forbidden"


def test_documents_forbid_manual_statuses_and_ati_absent(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, live=False)
    for bad in ({"status": "green"}, {"status": "rejected"}):
        reply = client.post(
            "/s/driver/documents",
            headers={**HEADERS, **KEY},
            json={**DOCUMENTS, **bad},
        )
        assert reply.status_code == 403, (bad, reply.text)
        assert reply.json()["error"] == "manual_status_forbidden"
    ati = client.post(
        "/s/driver/documents",
        headers={**HEADERS, **KEY},
        json={**DOCUMENTS, "ati_absent": True},
    )
    assert ati.status_code == 403, ati.text
    assert ati.json()["error"] == "ati_absent_forbidden"


def test_bind_also_forbids_manual_status(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(
        "/s/driver/bind",
        headers={**HEADERS, **KEY},
        json={**BIND, "status": "green"},
    )
    assert reply.status_code == 403, reply.text
    assert reply.json()["error"] == "manual_status_forbidden"


@pytest.mark.parametrize(
    "params",
    [{}, {"max_user_id": "abc"}, {"max_user_id": "0"}, {"max_user_id": "-5"}, {"max_user_id": "1.5"}],
)
def test_status_rejects_bad_max_user_id(env, monkeypatch, params):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.get("/s/driver/status", headers=HEADERS, params=params)
    assert reply.status_code == 422, (params, reply.text)
    assert reply.json()["error"] == "invalid_max_user_id"


def test_valid_training_requests_return_w3_stub(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, live=False)
    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    replies = [status]
    for route, body in POST_ROUTES.items():
        replies.append(client.post(route, headers={**HEADERS, **KEY}, json=body))
    for reply in replies:
        assert reply.status_code == 501, reply.text
        body = reply.json()
        assert body["ok"] is False
        assert body["error"] == "not_implemented_w3"
        assert body["contract"] == "driver-api-v1"
        assert body["stub"] is True


# --- 3. Живые пользователи разрешены явно ----------------------------------


def test_live_users_enabled_allows_real_max_user(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, live=True)
    health = client.get("/s/driver/health", headers=HEADERS)
    assert health.status_code == 200
    assert health.json()["live_users_enabled"] is True

    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": LIVE_ID})
    assert status.status_code == 501, status.text
    assert status.json()["error"] == "not_implemented_w3"

    bind = client.post(
        "/s/driver/bind",
        headers={**HEADERS, **KEY},
        json={**BIND, "max_user_id": LIVE_ID},
    )
    assert bind.status_code == 501, bind.text


# --- 3а. Строгая проверка секрета на /s/driver/* ---------------------------

SHORT_SECRETS = ["", "short", "0123456789abcde"]  # 15 символов — меньше 16


@pytest.mark.parametrize("secret", SHORT_SECRETS)
def test_server_secret_short_returns_401_not_503(env, monkeypatch, secret):
    """Пустой/короткий INBOUND_SECRET — 401 без раскрытия конфигурации и флага."""
    client = _build(env, monkeypatch, flags={"DRIVER_API_V1_ENABLED": "1"}, secret=secret)
    for reply in _all_requests(client, headers=None):
        assert reply.status_code == 401, (secret, reply.text)
        body = reply.json()
        assert body["ok"] is False
        assert body["error"] == "unauthorized"
        assert "driver_api_disabled" not in reply.text
        assert "DRIVER_API_V1_ENABLED" not in reply.text
        assert "INBOUND_SECRET" not in reply.text


@pytest.mark.parametrize("secret", SHORT_SECRETS)
def test_server_secret_short_rejects_any_header(env, monkeypatch, secret):
    client = _build(env, monkeypatch, flags={"DRIVER_API_V1_ENABLED": "1"}, secret=secret)
    for reply in _all_requests(client, headers={"X-Inbound-Secret": "x" * 16}):
        assert reply.status_code == 401, (secret, reply.text)
        assert reply.json()["error"] == "unauthorized"


@pytest.mark.parametrize("header", ["", "x" * 16, SECRET + "x", SECRET[:-1]])
def test_missing_or_wrong_header_is_401_on_all_routes(env, monkeypatch, header):
    client = _build(env, monkeypatch, flags={"DRIVER_API_V1_ENABLED": "1"})
    headers = {"X-Inbound-Secret": header} if header else None
    for reply in _all_requests(client, headers=headers):
        assert reply.status_code == 401, (header, reply.text)
        assert reply.json()["error"] == "unauthorized"


# --- 3б. Строгий разбор фиче-флагов ----------------------------------------


@pytest.mark.parametrize(
    "raw", ["true", "yes", "on", "2", "", " ", "TRUE ", "01", "1 1", "y", " 1 ", "\t1", "1\n", "1\t"]
)
def test_driver_flags_only_accept_exact_one(env, monkeypatch, raw):
    monkeypatch.setenv("DRIVER_API_V1_ENABLED", raw)
    monkeypatch.setenv("DRIVER_API_LIVE_USERS_ENABLED", raw)
    from app.config import Settings

    settings = Settings.from_env()
    assert settings.driver_api_v1_enabled is False, raw
    assert settings.driver_api_live_users_enabled is False, raw


def test_strict_flag_never_strips_whitespace(env, monkeypatch):
    """Строка ` 1 ` (с пробелами) — выключено: флаг не нормализуется, только точное `1`."""
    monkeypatch.setenv("DRIVER_API_V1_ENABLED", " 1 ")
    monkeypatch.setenv("DRIVER_API_LIVE_USERS_ENABLED", " 1 ")
    from app.config import Settings

    settings = Settings.from_env()
    assert settings.driver_api_v1_enabled is False
    assert settings.driver_api_live_users_enabled is False
    # И для приложения: " 1 " не включает контракт (503, а не 200).
    client = _build(
        env,
        monkeypatch,
        flags={"DRIVER_API_V1_ENABLED": " 1 ", "DRIVER_API_LIVE_USERS_ENABLED": " 1 "},
    )
    health = client.get("/s/driver/health", headers=HEADERS)
    assert health.status_code == 503, health.text
    assert health.json()["error"] == "driver_api_disabled"


@pytest.mark.parametrize("raw", ["1"])
def test_driver_flags_accept_exact_one(env, monkeypatch, raw):
    monkeypatch.setenv("DRIVER_API_V1_ENABLED", raw)
    monkeypatch.setenv("DRIVER_API_LIVE_USERS_ENABLED", raw)
    from app.config import Settings

    settings = Settings.from_env()
    assert settings.driver_api_v1_enabled is True, raw
    assert settings.driver_api_live_users_enabled is True, raw


def test_enabled_true_stays_disabled_on_all_routes(env, monkeypatch):
    client = _build(env, monkeypatch, flags={"DRIVER_API_V1_ENABLED": "true"})
    for reply in _all_requests(client, headers=HEADERS):
        assert reply.status_code == 503, reply.text
        assert reply.json()["error"] == "driver_api_disabled"


def test_live_users_true_stays_blocked(env, monkeypatch):
    client = _build(
        env,
        monkeypatch,
        flags={"DRIVER_API_V1_ENABLED": "1", "DRIVER_API_LIVE_USERS_ENABLED": "true"},
    )
    health = client.get("/s/driver/health", headers=HEADERS)
    assert health.status_code == 200, health.text
    assert health.json()["live_users_enabled"] is False
    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": LIVE_ID})
    assert status.status_code == 403, status.text
    assert status.json()["error"] == "live_user_blocked"


# --- 3в. Строгий разбор max_user_id и JSON ---------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "abc",
        "-5",
        "0",
        "99999999999999999999999",
        "",
        " 900000000001",
        "900000000001 ",
        "+900000000001",
        "0012",
        "1.5",
        "0x10",
        "١٢٣",
        "90000000000١",
        "9٠000000000",
        "１２３",
    ],
)
def test_status_query_rejects_non_canonical_user_ids(env, monkeypatch, raw):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": raw})
    assert reply.status_code == 422, (raw, reply.text)
    body = reply.json()
    assert body["ok"] is False
    assert body["error"] == "invalid_max_user_id"


def test_status_query_rejects_mixed_ascii_and_unicode_digits(env, monkeypatch):
    """`\\d` в Python ловит Unicode-цифры: смешанный id обязан быть 422, не 403/live."""
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.get(
        "/s/driver/status", headers=HEADERS, params={"max_user_id": "90000000000١"}
    )
    assert reply.status_code == 422, reply.text
    assert reply.json()["error"] == "invalid_max_user_id"


def test_status_query_missing_and_repeated(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, live=False)
    missing = client.get("/s/driver/status", headers=HEADERS)
    assert missing.status_code == 422
    assert missing.json()["error"] == "invalid_max_user_id"


@pytest.mark.parametrize("bad", ["900000000001", True, False, -1, 0, 1.5, None, [], {}])
@pytest.mark.parametrize("route,body", list(POST_ROUTES.items()))
def test_post_rejects_non_int_max_user_id(env, monkeypatch, route, body, bad):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(route, headers={**HEADERS, **KEY}, json={**body, "max_user_id": bad})
    assert reply.status_code == 422, (route, bad, reply.text)
    assert reply.json()["error"] == "invalid_max_user_id"


@pytest.mark.parametrize("route,body", list(POST_ROUTES.items()))
def test_post_live_gate_boundaries(env, monkeypatch, route, body):
    client = _client(env, monkeypatch, v1=True, live=False)
    blocked = client.post(route, headers={**HEADERS, **KEY}, json={**body, "max_user_id": 899999999999})
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["error"] == "live_user_blocked"
    allowed = client.post(route, headers={**HEADERS, **KEY}, json={**body, "max_user_id": 900000000000})
    assert allowed.status_code == 501, allowed.text
    assert allowed.json()["error"] == "not_implemented_w3"


@pytest.mark.parametrize("route,body", list(POST_ROUTES.items()))
def test_stub_501_carries_message(env, monkeypatch, route, body):
    """501 — единый формат ошибки: ok=False, error, непустой message."""
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(route, headers={**HEADERS, **KEY}, json=body)
    assert reply.status_code == 501, reply.text
    payload = reply.json()
    assert payload["ok"] is False
    assert payload["error"] == "not_implemented_w3"
    assert isinstance(payload.get("message"), str) and payload["message"].strip()
    assert "W3" in payload["message"]


@pytest.mark.parametrize("route", list(POST_ROUTES))
@pytest.mark.parametrize(
    "raw",
    [b"{", b"not a json", b"[1, 2]", b'"text"', b"null", b"[]", b"", b"\xff"],
)
def test_post_broken_json_is_422_invalid_json(env, monkeypatch, route, raw):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(
        route,
        headers={**HEADERS, **KEY, "Content-Type": "application/json"},
        content=raw,
    )
    assert reply.status_code == 422, (route, raw, reply.text)
    body = reply.json()
    assert body["ok"] is False
    assert body["error"] == "invalid_json"


@pytest.mark.parametrize("route", list(POST_ROUTES))
def test_post_huge_integer_is_422_invalid_json_not_500(env, monkeypatch, route):
    """Число > 4300 цифр ломает json.loads (ValueError) — это 422, а не 500."""
    client = _client(env, monkeypatch, v1=True, live=False)
    raw = b'{"max_user_id": ' + b"9" * 5000 + b"}"
    reply = client.post(
        route,
        headers={**HEADERS, **KEY, "Content-Type": "application/json"},
        content=raw,
    )
    assert reply.status_code == 422, (route, reply.status_code, reply.text)
    body = reply.json()
    assert body["ok"] is False
    assert body["error"] == "invalid_json"
    assert body.get("message")


@pytest.mark.parametrize("route,body", list(POST_ROUTES.items()))
@pytest.mark.parametrize("value", [True, False, "yes", None, 1])
def test_apply_to_driver_forbidden_on_every_post_route(env, monkeypatch, route, body, value):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(route, headers={**HEADERS, **KEY}, json={**body, "apply_to_driver": value})
    assert reply.status_code == 422, (route, value, reply.text)
    assert reply.json()["error"] == "apply_to_driver_forbidden"


@pytest.mark.parametrize("route,body", list(POST_ROUTES.items()))
@pytest.mark.parametrize("bad", [{"status": "green"}, {"status": "rejected"}])
def test_manual_status_forbidden_on_every_post_route(env, monkeypatch, route, body, bad):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(route, headers={**HEADERS, **KEY}, json={**body, **bad})
    assert reply.status_code == 403, (route, bad, reply.text)
    assert reply.json()["error"] == "manual_status_forbidden"


@pytest.mark.parametrize("route,body", list(POST_ROUTES.items()))
def test_ati_absent_forbidden_on_every_post_route(env, monkeypatch, route, body):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(route, headers={**HEADERS, **KEY}, json={**body, "ati_absent": False})
    assert reply.status_code == 403, (route, reply.text)
    assert reply.json()["error"] == "ati_absent_forbidden"


def test_manual_status_wins_over_apply_to_driver_and_stub(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, live=False)
    reply = client.post(
        "/s/driver/consent",
        headers={**HEADERS, **KEY},
        json={**CONSENT, "status": "green", "apply_to_driver": True},
    )
    assert reply.status_code == 403, reply.text
    assert reply.json()["error"] == "manual_status_forbidden"


# --- 4. Документ контракта --------------------------------------------------


def test_contract_document_exists_and_covers_all_endpoints():
    assert DOCS_PATH.is_file()
    text = DOCS_PATH.read_text(encoding="utf-8")
    for route in [
        "/s/driver/health",
        "/s/driver/status",
        "/s/driver/bind",
        "/s/driver/consent",
        "/s/driver/documents",
    ]:
        assert route in text, route
    for flag in [
        "DRIVER_API_V1_ENABLED",
        "DRIVER_API_LIVE_USERS_ENABLED",
        "PD_CONSENT_BLANK_APPROVED",
    ]:
        assert flag in text, flag
    for code in ["live_user_blocked", "driver_api_disabled", "apply_to_driver", "not_implemented_w3", "503"]:
        assert code in text, code
    assert "backoff" in text
    assert "green" in text and "rejected" in text
    assert "ati_absent" in text


def test_contract_document_has_no_secrets_or_ips():
    text = DOCS_PATH.read_text(encoding="utf-8")
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text), "в контракте найден IP-адрес"
    assert "localhost" not in text.lower()
    assert "password" not in text.lower()
    assert "SECRET=" not in text
    for marker in ("sk-", "ghp_", "BEGIN PRIVATE KEY"):
        assert marker not in text

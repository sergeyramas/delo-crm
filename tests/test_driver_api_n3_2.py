"""N3-2: рабочие маршруты /s/driver/* (driver-api-v1) в SQLite.

Проверяются инварианты W2/N3-2 и реальная логика W3:
1. Все 5 маршрутов: секрет → флаг → валидация → live-барьер → BLOCKER 1.
2. bind: регистрация/привязка max_user_id, self_driven, конфликты приглашения.
3. consent: только личное согласие, обязательные consent_version + document_sha256.
4. documents: строго после B03; без утверждённого бланка — только учебная карточка
   is_training=1 и точный TRAINING_PNG, иначе 403.
5. Идемпотентность: тот же ключ + то же тело → 200 replay, другое тело → 409.
6. Состояние, которое отдаёт status, не содержит ПДн и файлов.

Данные вымышленные: учебные ИП/ООО, TRAINING_PNG, без реальных паспортов.
"""

from __future__ import annotations

import hashlib
import hmac

import pytest
from fastapi.testclient import TestClient

from app.checklist import TRAINING_PNG, seed_c1_training, sync_carrier_items
from tests.conftest import SECRET

HEADERS = {"X-Inbound-Secret": SECRET}
TRAINING_ID = 900000000001
SECOND_TRAINING_ID = 900000000002
LIVE_ID = 123456
TRAINING_SHA256 = hashlib.sha256(TRAINING_PNG).hexdigest()
REAL_SHA256 = "a" * 64
MOMENT = "2026-12-03T12:00:00"


# --- Помощники -------------------------------------------------------------


def _client(
    env,
    monkeypatch,
    *,
    v1: bool = True,
    live: bool = False,
    live_switch: str | None = None,
    pd_blank_approved: bool = False,
    secret: str | None = None,
    invite_secret: str | None = None,
) -> TestClient:
    monkeypatch.setenv("DRIVER_API_V1_ENABLED", "1" if v1 else "0")
    monkeypatch.setenv("DRIVER_API_LIVE_USERS_ENABLED", "1" if live else "0")
    if live_switch is None:
        if live:
            monkeypatch.setenv("LIVE_MAX_USERS_ENABLED", "1")
        else:
            monkeypatch.delenv("LIVE_MAX_USERS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("LIVE_MAX_USERS_ENABLED", live_switch)
    monkeypatch.setenv("PD_CONSENT_BLANK_APPROVED", "1" if pd_blank_approved else "0")
    if secret is not None:
        monkeypatch.setenv("INBOUND_SECRET", secret)
    if invite_secret is None:
        monkeypatch.delenv("DRIVER_INVITE_SIGNING_SECRET", raising=False)
    else:
        monkeypatch.setenv("DRIVER_INVITE_SIGNING_SECRET", invite_secret)
    from app.main import create_app

    return TestClient(create_app())


def _db(client: TestClient):
    return client.app.state.db


def _seed(client: TestClient) -> dict:
    with _db(client).tx() as conn:
        return seed_c1_training(conn, MOMENT)


def _nontraining_card(client: TestClient) -> tuple[int, int]:
    """Неучебная карточка (is_training=0) с водителем. Никаких реальных ПДн."""
    with _db(client).tx() as conn:
        cur = conn.execute(
            """INSERT INTO carriers (
                   name, kind, inn, ogrn, phone, email, note, created_at, updated_at
               ) VALUES ('ООО Неучебное', 'ooo', '', '', '', '', '', ?, ?)""",
            (MOMENT, MOMENT),
        )
        carrier_id = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO drivers (carrier_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (carrier_id, "Водитель Неучебный", MOMENT, MOMENT),
        )
        driver_id = int(cur.lastrowid)
        sync_carrier_items(conn, carrier_id, MOMENT)
    return carrier_id, driver_id


def _second_training_driver(client: TestClient, carrier_id: int) -> int:
    with _db(client).tx() as conn:
        cur = conn.execute(
            "INSERT INTO drivers (carrier_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (carrier_id, "Учебный Водитель Второй", MOMENT, MOMENT),
        )
        driver_id = int(cur.lastrowid)
        sync_carrier_items(conn, carrier_id, MOMENT)
    return driver_id


def _bind_body(carrier_id: int, driver_id: int | None, *, max_user_id: int = TRAINING_ID) -> dict:
    return {
        "max_user_id": max_user_id,
        "invite_id": f"inv-{carrier_id}-{driver_id or 0}-{max_user_id}",
        "role": "driver" if driver_id else "carrier",
        "carrier_id": carrier_id,
        "driver_id": driver_id,
        "self_driven": False,
    }


def _consent_body(driver_id: int, *, max_user_id: int = TRAINING_ID, **extra) -> dict:
    return {
        "max_user_id": max_user_id,
        "driver_id": driver_id,
        "consent": True,
        "consent_version": "pd-consent-v1",
        "document_sha256": "0" * 64,
        "source": "max_bot",
        **extra,
    }


def _documents_body(
    driver_id: int, *, sha256: str = TRAINING_SHA256, max_user_id: int = TRAINING_ID, **extra
) -> dict:
    return {
        "max_user_id": max_user_id,
        "driver_id": driver_id,
        "code": "V-PASSPORT",
        "filename": "training-passport.png",
        "sha256": sha256,
        **extra,
    }


def _invite_proof(
    secret: str,
    *,
    invite_id,
    max_user_id,
    carrier_id=None,
    driver_id=None,
) -> str:
    """HMAC-SHA256 по канонической строке invite_id|max_user_id|carrier_id|driver_id."""
    parts = ["" if value is None else str(value) for value in (invite_id, max_user_id, carrier_id, driver_id)]
    return hmac.new(secret.encode("utf-8"), "|".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


def _post(client: TestClient, route: str, body: dict, key: str, headers: dict | None = None):
    return client.post(route, headers={**HEADERS, "Idempotency-Key": key, **(headers or {})}, json=body)


def _bind_to_driver(client: TestClient, driver_id: int, *, max_user_id: int = TRAINING_ID) -> None:
    """Привязать MAX-пользователя к водителю: consent/documents требуют живой привязки."""
    carrier_id = _db(client).one(
        "SELECT carrier_id FROM drivers WHERE id = ?", (driver_id,)
    )["carrier_id"]
    reply = _post(
        client,
        "/s/driver/bind",
        {
            "max_user_id": max_user_id,
            "invite_id": f"inv-auto-{driver_id}-{max_user_id}",
            "role": "driver",
            "carrier_id": int(carrier_id),
            "driver_id": driver_id,
            "self_driven": False,
        },
        f"n32-autobind-{driver_id}-{max_user_id}",
    )
    assert reply.status_code == 200, reply.text


def _give_consent(
    client: TestClient, driver_id: int, key: str, *, max_user_id: int = TRAINING_ID
) -> None:
    _bind_to_driver(client, driver_id, max_user_id=max_user_id)
    reply = _post(
        client,
        "/s/driver/consent",
        _consent_body(driver_id, max_user_id=max_user_id),
        key,
    )
    assert reply.status_code == 200, reply.text


# --- 1. Все пять маршрутов и сводка ----------------------------------------


def test_all_five_routes_work_end_to_end(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    carrier_id = ids["ip"]["carrier_id"]

    health = client.get("/s/driver/health", headers=HEADERS)
    assert health.status_code == 200, health.text
    assert health.json()["stub"] is False
    assert health.json()["enabled"] is True

    unbound = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    assert unbound.status_code == 200, unbound.text
    assert unbound.json()["bound"] is False

    bind = _post(client, "/s/driver/bind", _bind_body(carrier_id, driver_id), "n32-bind-0001")
    assert bind.status_code == 200, bind.text
    assert bind.json()["binding"] == {
        "max_user_id": TRAINING_ID,
        "carrier_id": carrier_id,
        "driver_id": driver_id,
        "self_driven": False,
    }

    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["bound"] is True
    assert body["carrier_id"] == carrier_id
    assert body["driver_id"] == driver_id
    assert body["consent_status"] == "absent"
    assert body["checklist"]["total"] > 0
    assert body["checklist"]["green"] == 0
    assert body["documents"] == []

    consent = _post(client, "/s/driver/consent", _consent_body(driver_id), "n32-consent-0001")
    assert consent.status_code == 200, consent.text
    assert consent.json()["consent_status"] == "active"
    assert consent.json()["consent_version"] == "pd-consent-v1"
    assert consent.json()["document_sha256"] == "0" * 64

    document = _post(
        client,
        "/s/driver/documents",
        _documents_body(driver_id),
        "n32-document-0001",
    )
    assert document.status_code == 200, document.text
    assert document.json()["item_status"] == "review"
    assert document.json()["file_id"] >= 1

    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    assert status.json()["consent_status"] == "active"
    assert status.json()["documents"] == ["V-PASSPORT"]


def test_bind_supports_19_digit_max_user_id(env, monkeypatch):
    """Контракт допускает 19 цифр; SQLite INTEGER 64-бит этого не вмещает — храним TEXT."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    huge = 9999999999999999999
    bind = _post(
        client,
        "/s/driver/bind",
        _bind_body(ids["ip"]["carrier_id"], ids["ip"]["driver_id"], max_user_id=huge),
        "n32-huge-bind-0001",
    )
    assert bind.status_code == 200, bind.text
    assert bind.json()["binding"]["max_user_id"] == huge

    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": str(huge)})
    assert status.status_code == 200, status.text
    assert status.json()["bound"] is True
    assert status.json()["max_user_id"] == huge

    consent = _post(
        client,
        "/s/driver/consent",
        _consent_body(ids["ip"]["driver_id"], max_user_id=huge),
        "n32-huge-consent-0001",
    )
    assert consent.status_code == 200, consent.text
    document = _post(
        client,
        "/s/driver/documents",
        {**_documents_body(ids["ip"]["driver_id"]), "max_user_id": huge},
        "n32-huge-doc-0001",
    )
    assert document.status_code == 200, document.text


def test_status_contains_no_pd_fields(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    _post(
        client,
        "/s/driver/bind",
        _bind_body(ids["ip"]["carrier_id"], driver_id),
        "n32-pd-bind-0001",
    )
    _give_consent(client, driver_id, "n32-pd-consent-0001")
    _post(client, "/s/driver/documents", _documents_body(driver_id), "n32-pd-doc-0001")
    reply = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert "Тестов" not in reply.text
    assert "passport" not in body
    assert "phone" not in body
    assert "files" not in body
    assert set(body["documents"]) == {"V-PASSPORT"}


# --- 2. Consent: обязательные поля и личность ------------------------------


@pytest.mark.parametrize(
    "patch,error",
    [
        ({"consent_version": None}, "invalid_consent_version"),
        ({"consent_version": ""}, "invalid_consent_version"),
        ({"consent_version": "x" * 65}, "invalid_consent_version"),
        ({"document_sha256": None}, "invalid_document_sha256"),
        ({"document_sha256": "0" * 63}, "invalid_document_sha256"),
        ({"document_sha256": "Z" * 64}, "invalid_document_sha256"),
        ({"consent": False}, "consent_required"),
        ({"consent": "true"}, "consent_required"),
        ({"source": "email"}, "invalid_source"),
        ({"driver_id": 0}, "invalid_driver_id"),
        ({"driver_id": True}, "invalid_driver_id"),
    ],
)
def test_consent_requires_fields(env, monkeypatch, patch, error):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    body = _consent_body(driver_id)
    body.update(patch)
    reply = _post(client, "/s/driver/consent", body, "n32-consent-bad-0001")
    assert reply.status_code == 422, (patch, reply.text)
    assert reply.json()["error"] == error
    row = _db(client).one("SELECT consent, consent_status FROM drivers WHERE id = ?", (driver_id,))
    assert row["consent"] == 0
    assert row["consent_status"] == "none"


def test_consent_is_personal_per_driver(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    first = ids["ip"]["driver_id"]
    second = _second_training_driver(client, carrier_id)
    # Второй водитель привязан к своему MAX-пользователю, но согласия у него ещё нет.
    _bind_to_driver(client, second, max_user_id=SECOND_TRAINING_ID)

    _give_consent(client, first, "n32-personal-0001")
    # Согласие первого не открывает документы второго.
    blocked = _post(
        client,
        "/s/driver/documents",
        _documents_body(second, max_user_id=SECOND_TRAINING_ID),
        "n32-personal-doc-0001",
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"] == "b03_consent_required"

    _give_consent(client, second, "n32-personal-0002", max_user_id=SECOND_TRAINING_ID)
    allowed = _post(
        client,
        "/s/driver/documents",
        _documents_body(second, max_user_id=SECOND_TRAINING_ID),
        "n32-personal-doc-0002",
    )
    assert allowed.status_code == 200, allowed.text


def test_consent_rejects_apply_to_driver_and_manual_status(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]

    apply = _post(
        client,
        "/s/driver/consent",
        _consent_body(driver_id, apply_to_driver=False),
        "n32-consent-apply-0001",
    )
    assert apply.status_code == 422, apply.text
    assert apply.json()["error"] == "apply_to_driver_forbidden"

    manual = _post(
        client,
        "/s/driver/consent",
        _consent_body(driver_id, status="green"),
        "n32-consent-green-0001",
    )
    assert manual.status_code == 403, manual.text
    assert manual.json()["error"] == "manual_status_forbidden"

    ati = _post(
        client,
        "/s/driver/consent",
        _consent_body(driver_id, ati_absent=False),
        "n32-consent-ati-0001",
    )
    assert ati.status_code == 403, ati.text
    assert ati.json()["error"] == "ati_absent_forbidden"


# --- 3. Documents: B03 и бланк согласия ------------------------------------


def test_documents_require_b03_consent(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    _bind_to_driver(client, driver_id)
    reply = _post(client, "/s/driver/documents", _documents_body(driver_id), "n32-doc-b03-0001")
    assert reply.status_code == 409, reply.text
    assert reply.json()["error"] == "b03_consent_required"
    meta = _db(client).one("SELECT COUNT(*) AS n FROM driver_document_meta")
    assert meta["n"] == 0
    item = _db(client).one(
        "SELECT status FROM checklist_items WHERE owner_type = 'driver' AND owner_id = ? AND code = ?",
        (driver_id, "V-PASSPORT"),
    )
    assert item["status"] == "empty"


def test_passport_without_approved_blank_requires_training_png(env, monkeypatch):
    client = _client(env, monkeypatch, pd_blank_approved=False)
    ids = _seed(client)
    training_driver = ids["ip"]["driver_id"]
    _give_consent(client, training_driver, "n32-blank-consent-0001")

    # Учебная карточка + точный TRAINING_PNG — принимается.
    ok = _post(
        client, "/s/driver/documents", _documents_body(training_driver), "n32-blank-doc-0001"
    )
    assert ok.status_code == 200, ok.text

    # Учебная карточка + реальный скан — 403.
    real_on_training = _post(
        client,
        "/s/driver/documents",
        _documents_body(training_driver, sha256=REAL_SHA256),
        "n32-blank-doc-0002",
    )
    assert real_on_training.status_code == 403, real_on_training.text
    assert real_on_training.json()["error"] == "pd_blank_not_approved"

    # Неучебная карточка + даже TRAINING_PNG — 403: нужен именно серверный признак is_training=1.
    carrier_id, driver_id = _nontraining_card(client)
    _give_consent(client, driver_id, "n32-blank-consent-0002", max_user_id=SECOND_TRAINING_ID)
    real_card = _post(
        client,
        "/s/driver/documents",
        _documents_body(driver_id, max_user_id=SECOND_TRAINING_ID),
        "n32-blank-doc-0003",
    )
    assert real_card.status_code == 403, real_card.text
    assert real_card.json()["error"] == "pd_blank_not_approved"


def test_approved_blank_allows_real_passport(env, monkeypatch):
    client = _client(env, monkeypatch, pd_blank_approved=True)
    carrier_id, driver_id = _nontraining_card(client)
    _give_consent(client, driver_id, "n32-approved-consent-0001")
    reply = _post(
        client,
        "/s/driver/documents",
        _documents_body(driver_id, sha256=REAL_SHA256),
        "n32-approved-doc-0001",
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["item_status"] == "review"


def test_license_also_requires_training_png(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    _give_consent(client, driver_id, "n32-license-consent-0001")
    reply = _post(
        client,
        "/s/driver/documents",
        {**_documents_body(driver_id, sha256=REAL_SHA256), "code": "V-LICENSE"},
        "n32-license-doc-0001",
    )
    assert reply.status_code == 403, reply.text
    assert reply.json()["error"] == "pd_blank_not_approved"


@pytest.mark.parametrize(
    "patch,error",
    [
        ({"code": "UNKNOWN"}, "invalid_code"),
        ({"code": "v-passport"}, "invalid_code"),
        ({"filename": "dir/training.png"}, "invalid_filename"),
        ({"filename": "dir\\training.png"}, "invalid_filename"),
        ({"filename": ""}, "invalid_filename"),
        ({"sha256": "0" * 63}, "invalid_sha256"),
        ({"sha256": "G" * 64}, "invalid_sha256"),
        ({"driver_id": 0}, "invalid_driver_id"),
        ({"driver_id": "1"}, "invalid_driver_id"),
    ],
)
def test_documents_validate_fields(env, monkeypatch, patch, error):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    body = _documents_body(driver_id)
    body.update(patch)
    reply = _post(client, "/s/driver/documents", body, "n32-doc-bad-0001")
    assert reply.status_code == 422, (patch, reply.text)
    assert reply.json()["error"] == error


def test_documents_never_set_green_or_rejected(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    _give_consent(client, driver_id, "n32-status-consent-0001")
    _post(client, "/s/driver/documents", _documents_body(driver_id), "n32-status-doc-0001")
    item = _db(client).one(
        "SELECT status FROM checklist_items WHERE owner_type = 'driver' AND owner_id = ? AND code = ?",
        (driver_id, "V-PASSPORT"),
    )
    assert item["status"] == "review"
    for status in ("green", "rejected"):
        reply = _post(
            client,
            "/s/driver/documents",
            {**_documents_body(driver_id), "status": status},
            f"n32-status-{status}-0001",
        )
        assert reply.status_code == 403, reply.text
        assert reply.json()["error"] == "manual_status_forbidden"


# --- 4. BLOCKER 1 на всех POST-маршрутах -----------------------------------


@pytest.mark.parametrize("route", ["/s/driver/bind", "/s/driver/consent", "/s/driver/documents"])
@pytest.mark.parametrize("status", ["green", "rejected"])
def test_blocker1_manual_status_all_post_routes(env, monkeypatch, route, status):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    carrier_id = ids["ip"]["carrier_id"]
    body = {
        "/s/driver/bind": _bind_body(carrier_id, driver_id),
        "/s/driver/consent": _consent_body(driver_id),
        "/s/driver/documents": _documents_body(driver_id),
    }[route]
    reply = _post(client, route, {**body, "status": status}, "n32-blocker1-0001")
    assert reply.status_code == 403, reply.text
    assert reply.json()["error"] == "manual_status_forbidden"


@pytest.mark.parametrize("route", ["/s/driver/bind", "/s/driver/consent", "/s/driver/documents"])
def test_blocker1_ati_absent_all_post_routes(env, monkeypatch, route):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    carrier_id = ids["ip"]["carrier_id"]
    body = {
        "/s/driver/bind": _bind_body(carrier_id, driver_id),
        "/s/driver/consent": _consent_body(driver_id),
        "/s/driver/documents": _documents_body(driver_id),
    }[route]
    reply = _post(client, route, {**body, "ati_absent": True}, "n32-blocker-ati-0001")
    assert reply.status_code == 403, reply.text
    assert reply.json()["error"] == "ati_absent_forbidden"


# --- 5. Live-барьер --------------------------------------------------------


def test_live_barrier_blocks_short_max_user_id(env, monkeypatch):
    client = _client(env, monkeypatch, live=False)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    carrier_id = ids["ip"]["carrier_id"]

    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": LIVE_ID})
    assert status.status_code == 403, status.text
    assert status.json()["error"] == "live_user_blocked"

    bodies = {
        "/s/driver/bind": {**_bind_body(carrier_id, driver_id), "max_user_id": LIVE_ID},
        "/s/driver/consent": {**_consent_body(driver_id), "max_user_id": LIVE_ID},
        "/s/driver/documents": {**_documents_body(driver_id), "max_user_id": LIVE_ID},
    }
    for route, body in bodies.items():
        reply = _post(client, route, body, f"n32-live-{route.rsplit('/', 1)[-1]}-0001")
        assert reply.status_code == 403, (route, reply.text)
        assert reply.json()["error"] == "live_user_blocked"


def test_live_barrier_boundary_and_explicit_live_flag(env, monkeypatch):
    client = _client(env, monkeypatch, live=False)
    allowed = client.get(
        "/s/driver/status", headers=HEADERS, params={"max_user_id": 900000000000}
    )
    assert allowed.status_code == 200, allowed.text

    live_client = _client(env, monkeypatch, live=True)
    real = live_client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": LIVE_ID})
    assert real.status_code == 200, real.text
    assert real.json()["bound"] is False


# --- 6. Идемпотентность ----------------------------------------------------


def test_idempotency_bind_replay_and_conflict(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    carrier_id = ids["ip"]["carrier_id"]
    body = _bind_body(carrier_id, driver_id)
    key = "n32-idem-bind-0001"

    first = _post(client, "/s/driver/bind", body, key)
    assert first.status_code == 200, first.text
    assert first.json()["idempotent_replay"] is False

    replay = _post(client, "/s/driver/bind", body, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["binding"] == first.json()["binding"]

    conflict = _post(client, "/s/driver/bind", {**body, "invite_id": "inv-other"}, key)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"] == "idempotency_conflict"

    count = _db(client).one("SELECT COUNT(*) AS n FROM driver_max_links")
    assert count["n"] == 1


def test_idempotency_consent_replay_and_conflict(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    _bind_to_driver(client, driver_id)
    body = _consent_body(driver_id)
    key = "n32-idem-consent-0001"

    first = _post(client, "/s/driver/consent", body, key)
    assert first.status_code == 200, first.text
    assert first.json()["idempotent_replay"] is False

    replay = _post(client, "/s/driver/consent", body, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True

    conflict = _post(client, "/s/driver/consent", {**body, "consent_version": "v2"}, key)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"] == "idempotency_conflict"


def test_idempotency_documents_replay_and_conflict(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    _give_consent(client, driver_id, "n32-idem-doc-consent-0001")
    body = _documents_body(driver_id)
    key = "n32-idem-doc-0001"

    first = _post(client, "/s/driver/documents", body, key)
    assert first.status_code == 200, first.text
    assert first.json()["idempotent_replay"] is False

    replay = _post(client, "/s/driver/documents", body, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True

    conflict = _post(client, "/s/driver/documents", {**body, "sha256": REAL_SHA256}, key)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"] == "idempotency_conflict"

    meta = _db(client).one("SELECT COUNT(*) AS n FROM driver_document_meta")
    assert meta["n"] == 1


def test_idempotency_key_is_scoped_to_route(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["ip"]["driver_id"]
    key = "n32-idem-cross-0001"
    bind = _post(
        client,
        "/s/driver/bind",
        _bind_body(ids["ip"]["carrier_id"], driver_id),
        key,
    )
    assert bind.status_code == 200, bind.text
    cross = _post(client, "/s/driver/consent", _consent_body(driver_id), key)
    assert cross.status_code == 409, cross.text
    assert cross.json()["error"] == "idempotency_conflict"


# --- 7. Bind: приглашение, self_driven, конфликты ---------------------------


@pytest.mark.parametrize(
    "patch,error",
    [
        ({"invite_id": ""}, "invalid_invite_id"),
        ({"invite_id": "x" * 129}, "invalid_invite_id"),
        ({"invite_id": 123}, "invalid_invite_id"),
        ({"role": "admin"}, "invalid_role"),
        ({"carrier_id": 0}, "invalid_carrier_id"),
        ({"driver_id": -1}, "invalid_driver_id"),
        ({"self_driven": "yes"}, "invalid_self_driven"),
    ],
)
def test_bind_validation(env, monkeypatch, patch, error):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    body = _bind_body(ids["ip"]["carrier_id"], ids["ip"]["driver_id"])
    body.update(patch)
    reply = _post(client, "/s/driver/bind", body, "n32-bind-bad-0001")
    assert reply.status_code == 422, (patch, reply.text)
    assert reply.json()["error"] == error


def test_bind_rejects_driver_from_other_carrier(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    body = _bind_body(ids["ooo"]["carrier_id"], ids["ip"]["driver_id"])
    reply = _post(client, "/s/driver/bind", body, "n32-bind-other-0001")
    assert reply.status_code == 422, reply.text
    assert reply.json()["error"] == "invalid_carrier_id"


def test_bind_invite_already_used_and_binding_conflict(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    driver_id = ids["ip"]["driver_id"]
    body = _bind_body(carrier_id, driver_id)
    first = _post(client, "/s/driver/bind", body, "n32-bind-invite-0001")
    assert first.status_code == 200, first.text

    reused = _post(
        client,
        "/s/driver/bind",
        {**body, "max_user_id": SECOND_TRAINING_ID},
        "n32-bind-invite-0002",
    )
    assert reused.status_code == 409, reused.text
    assert reused.json()["error"] == "invite_already_used"

    conflict = _post(
        client,
        "/s/driver/bind",
        {**body, "invite_id": "inv-new", "driver_id": None, "role": "carrier"},
        "n32-bind-conflict-0001",
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"] == "binding_conflict"


def test_bind_forbids_same_driver_for_second_max_user(env, monkeypatch):
    """Один driver_id — одна привязка: второй MAX-пользователь получает 409."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    driver_id = ids["ip"]["driver_id"]
    first = _post(
        client, "/s/driver/bind", _bind_body(carrier_id, driver_id), "n32-bind-dup-driver-0001"
    )
    assert first.status_code == 200, first.text

    second = _post(
        client,
        "/s/driver/bind",
        _bind_body(carrier_id, driver_id, max_user_id=SECOND_TRAINING_ID),
        "n32-bind-dup-driver-0002",
    )
    assert second.status_code == 409, second.text
    assert second.json()["error"] == "binding_conflict"
    links = _db(client).one("SELECT COUNT(*) AS n FROM driver_max_links")
    assert links["n"] == 1


INVITE_SECRET = "test-invite-signing-secret-0123456789abcdef"


def test_bind_accepts_valid_invite_proof(env, monkeypatch):
    """Задан DRIVER_INVITE_SIGNING_SECRET — подпись в заголовке открывает /bind."""
    client = _client(env, monkeypatch, invite_secret=INVITE_SECRET)
    ids = _seed(client)
    body = _bind_body(ids["ip"]["carrier_id"], ids["ip"]["driver_id"])
    proof = _invite_proof(
        INVITE_SECRET,
        invite_id=body["invite_id"],
        max_user_id=body["max_user_id"],
        carrier_id=body["carrier_id"],
        driver_id=body["driver_id"],
    )
    reply = _post(
        client, "/s/driver/bind", body, "n32-bind-proof-ok-0001", headers={"X-Invite-Proof": proof}
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["binding"]["driver_id"] == body["driver_id"]


def test_bind_accepts_invite_proof_from_body(env, monkeypatch):
    """Подпись можно передать полем invite_proof, не только заголовком."""
    client = _client(env, monkeypatch, invite_secret=INVITE_SECRET)
    ids = _seed(client)
    body = _bind_body(ids["ooo"]["carrier_id"], None)
    body["invite_proof"] = _invite_proof(
        INVITE_SECRET,
        invite_id=body["invite_id"],
        max_user_id=body["max_user_id"],
        carrier_id=body["carrier_id"],
        driver_id=None,
    )
    reply = _post(client, "/s/driver/bind", body, "n32-bind-proof-body-0001")
    assert reply.status_code == 200, reply.text


@pytest.mark.parametrize("mode", ["missing", "wrong", "foreign"])
def test_bind_rejects_bad_invite_proof(env, monkeypatch, mode):
    """Нет/чужая/неверная подпись — 403 invite_proof_invalid, привязки нет."""
    client = _client(env, monkeypatch, invite_secret=INVITE_SECRET)
    ids = _seed(client)
    body = _bind_body(ids["ip"]["carrier_id"], ids["ip"]["driver_id"])
    headers: dict = {}
    if mode == "wrong":
        headers["X-Invite-Proof"] = "0" * 64
    elif mode == "foreign":
        headers["X-Invite-Proof"] = _invite_proof(
            "another-service-secret-0123456789",
            invite_id=body["invite_id"],
            max_user_id=body["max_user_id"],
            carrier_id=body["carrier_id"],
            driver_id=body["driver_id"],
        )
    reply = _post(client, "/s/driver/bind", body, f"n32-bind-proof-bad-{mode}", headers=headers)
    assert reply.status_code == 403, reply.text
    assert reply.json()["error"] == "invite_proof_invalid"
    links = _db(client).one("SELECT COUNT(*) AS n FROM driver_max_links")
    assert links["n"] == 0


def test_bind_self_driven_reuses_existing_driver(env, monkeypatch):
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["self_driven"]["carrier_id"]
    driver_id = ids["self_driven"]["driver_id"]
    body = {
        "max_user_id": TRAINING_ID,
        "invite_id": "inv-self-0001",
        "role": "carrier_driver",
        "carrier_id": carrier_id,
        "self_driven": True,
    }
    reply = _post(client, "/s/driver/bind", body, "n32-bind-self-0001")
    assert reply.status_code == 200, reply.text
    assert reply.json()["binding"]["driver_id"] == driver_id
    assert reply.json()["binding"]["self_driven"] is True

    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    assert status.status_code == 200, status.text
    assert status.json()["self_driven"] is True

    explicit = _post(
        client,
        "/s/driver/bind",
        {
            **body,
            "invite_id": "inv-self-0002",
            "driver_id": driver_id,
        },
        "n32-bind-self-0002",
    )
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["binding"]["driver_id"] == driver_id


# --- 8. Флаг, секрет и порядок проверок ------------------------------------


def test_disabled_contract_returns_503_on_all_routes(env, monkeypatch):
    client = _client(env, monkeypatch, v1=False)
    replies = [
        client.get("/s/driver/health", headers=HEADERS),
        client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID}),
        _post(client, "/s/driver/bind", {}, "n32-off-bind-0001"),
        _post(client, "/s/driver/consent", {}, "n32-off-consent-0001"),
        _post(client, "/s/driver/documents", {}, "n32-off-doc-0001"),
    ]
    for reply in replies:
        assert reply.status_code == 503, reply.text
        assert reply.json()["error"] == "driver_api_disabled"


def test_secret_is_checked_before_flag(env, monkeypatch):
    client = _client(env, monkeypatch, v1=False)
    reply = client.get("/s/driver/health")
    assert reply.status_code == 401, reply.text
    assert reply.json()["error"] == "unauthorized"
    assert "driver_api_disabled" not in reply.text


def test_short_server_secret_is_401_not_503(env, monkeypatch):
    client = _client(env, monkeypatch, v1=True, secret="short")
    for reply in (
        client.get("/s/driver/health", headers={"X-Inbound-Secret": "x" * 16}),
        client.get("/s/driver/status", headers={"X-Inbound-Secret": "x" * 16}),
    ):
        assert reply.status_code == 401, reply.text
        assert reply.json()["error"] == "unauthorized"
        assert "DRIVER_API_V1_ENABLED" not in reply.text


# --- 9. Круг 2: привязка, источник self_driven, версия согласия, рубильник ---


def test_consent_requires_binding_to_this_driver(env, monkeypatch):
    """max_user_id, привязанный к другому водителю, не может дать согласие за этого."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    first = ids["ip"]["driver_id"]
    second = _second_training_driver(client, carrier_id)
    _bind_to_driver(client, first)

    foreign = _post(client, "/s/driver/consent", _consent_body(second), "n32-bind-foreign-0001")
    assert foreign.status_code == 403, foreign.text
    assert foreign.json()["error"] == "binding_mismatch"
    row = _db(client).one(
        "SELECT consent, consent_status FROM drivers WHERE id = ?", (second,)
    )
    assert row["consent"] == 0
    assert row["consent_status"] == "none"


def test_documents_require_binding_to_this_driver(env, monkeypatch):
    """Чужой связкой нельзя положить документы на карточку другого водителя."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    first = ids["ip"]["driver_id"]
    second = _second_training_driver(client, carrier_id)
    _bind_to_driver(client, first)

    foreign = _post(
        client,
        "/s/driver/documents",
        _documents_body(second),
        "n32-bind-foreign-doc-0001",
    )
    assert foreign.status_code == 403, foreign.text
    assert foreign.json()["error"] == "binding_mismatch"
    meta = _db(client).one("SELECT COUNT(*) AS n FROM driver_document_meta")
    assert meta["n"] == 0


def test_documents_reject_unbound_max_user(env, monkeypatch):
    """Без привязки вообще документы не принимаются, даже при согласии в карточке."""
    client = _client(env, monkeypatch)
    driver_id = _seed(client)["ip"]["driver_id"]
    reply = _post(client, "/s/driver/documents", _documents_body(driver_id), "n32-unbound-doc-0001")
    assert reply.status_code == 403, reply.text
    assert reply.json()["error"] == "binding_mismatch"


def test_bind_does_not_trust_self_driven_from_request(env, monkeypatch):
    """self_driven=true в JSON не делает наёмного водителя «самим за рулём»."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    driver_id = ids["ip"]["driver_id"]

    reply = _post(
        client,
        "/s/driver/bind",
        {
            "max_user_id": TRAINING_ID,
            "invite_id": "inv-not-self-driven-0001",
            "role": "carrier_driver",
            "carrier_id": carrier_id,
            "driver_id": driver_id,
            "self_driven": True,
        },
        "n32-bind-not-self-0001",
    )
    assert reply.status_code == 409, reply.text
    assert reply.json()["error"] == "self_driven_conflict"
    assert _db(client).one("SELECT COUNT(*) AS n FROM driver_max_links")["n"] == 0
    driver = _db(client).one("SELECT user_is_carrier FROM drivers WHERE id = ?", (driver_id,))
    assert driver["user_is_carrier"] == 0

    # Обычная привязка и согласие водителя не распространяются на карточку перевозчика.
    _give_consent(client, driver_id, "n32-not-self-consent-0001")
    carrier = _db(client).one(
        "SELECT pd_consent, pd_consent_status FROM carriers WHERE id = ?", (carrier_id,)
    )
    assert carrier["pd_consent"] == 0
    assert carrier["pd_consent_status"] == "none"

    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    assert status.json()["self_driven"] is False
    assert status.json()["consent_status"] == "active"


def test_bind_takes_self_driven_from_carrier_card(env, monkeypatch):
    """Обратное тоже верно: false в JSON не отменяет признак «сам за рулём» из БД."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["self_driven"]["carrier_id"]
    driver_id = ids["self_driven"]["driver_id"]

    reply = _post(
        client,
        "/s/driver/bind",
        {
            "max_user_id": TRAINING_ID,
            "invite_id": "inv-db-self-driven-0001",
            "role": "carrier",
            "carrier_id": carrier_id,
            "self_driven": False,
        },
        "n32-bind-db-self-0001",
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["binding"]["self_driven"] is True
    assert reply.json()["binding"]["driver_id"] == driver_id


def test_documents_require_consent_version_and_hash(env, monkeypatch):
    """Старый consent=1 без версии бланка и sha256 закрывается честным /consent."""
    client = _client(env, monkeypatch)
    driver_id = _seed(client)["ip"]["driver_id"]
    _bind_to_driver(client, driver_id)
    with _db(client).tx() as conn:
        # Такую строку оставили данные до появления версии бланка: consent=1 без полей.
        conn.execute(
            """UPDATE drivers
               SET consent = 1, consent_status = 'confirmed', consent_at = ?,
                   consent_version = '', consent_document_sha256 = ''
               WHERE id = ?""",
            (MOMENT, driver_id),
        )

    blocked = _post(
        client,
        "/s/driver/documents",
        _documents_body(driver_id),
        "n32-legacy-consent-0001",
    )
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["error"] == "needs_reconfirm"

    # Legacy-согласие не считается already_active: /consent дописывает версию и хеш.
    reconfirm = _post(
        client,
        "/s/driver/consent",
        _consent_body(driver_id),
        "n32-legacy-consent-0002",
    )
    assert reconfirm.status_code == 200, reconfirm.text
    assert reconfirm.json()["consent_status"] == "active"

    row = _db(client).one(
        "SELECT consent_version, consent_document_sha256 FROM drivers WHERE id = ?",
        (driver_id,),
    )
    assert row["consent_version"] == "pd-consent-v1"
    assert row["consent_document_sha256"] == "0" * 64

    allowed = _post(
        client,
        "/s/driver/documents",
        _documents_body(driver_id),
        "n32-legacy-consent-0003",
    )
    assert allowed.status_code == 200, allowed.text

    # Действующее согласие с версией и хешем по-прежнему требует подтверждения субъекта.
    again = _post(
        client,
        "/s/driver/consent",
        _consent_body(driver_id),
        "n32-legacy-consent-0004",
    )
    assert again.status_code == 409, again.text
    assert again.json()["error"] == "b03_already_active"


def test_license_also_needs_reconfirm_without_version(env, monkeypatch):
    """ВУ подчиняется тому же правилу, не только паспорт."""
    client = _client(env, monkeypatch, pd_blank_approved=True)
    driver_id = _seed(client)["ip"]["driver_id"]
    _bind_to_driver(client, driver_id)
    with _db(client).tx() as conn:
        conn.execute(
            """UPDATE drivers
               SET consent = 1, consent_status = 'confirmed', consent_at = ?,
                   consent_version = '', consent_document_sha256 = ''
               WHERE id = ?""",
            (MOMENT, driver_id),
        )
    blocked = _post(
        client,
        "/s/driver/documents",
        {**_documents_body(driver_id, sha256=REAL_SHA256), "code": "V-LICENSE"},
        "n32-legacy-license-0001",
    )
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["error"] == "needs_reconfirm"


def test_global_live_switch_blocks_even_with_driver_flag(env, monkeypatch):
    """LIVE_MAX_USERS_ENABLED != "1" — живой max_user_id блокируется при любом driver-флаге."""
    blocked = _client(env, monkeypatch, live=True, live_switch="0")
    reply = blocked.get("/s/driver/status", headers=HEADERS, params={"max_user_id": LIVE_ID})
    assert reply.status_code == 403, reply.text
    assert reply.json()["error"] == "live_user_blocked"

    weird = _client(env, monkeypatch, live=True, live_switch="true")
    reply = weird.get("/s/driver/status", headers=HEADERS, params={"max_user_id": LIVE_ID})
    assert reply.status_code == 403, reply.text
    assert reply.json()["error"] == "live_user_blocked"

    allowed = _client(env, monkeypatch, live=True, live_switch="1")
    reply = allowed.get("/s/driver/status", headers=HEADERS, params={"max_user_id": LIVE_ID})
    assert reply.status_code == 200, reply.text


def test_carrier_only_binding_not_blocked_by_global_switch(env, monkeypatch):
    """Рубильник бьёт только по живым max_user_id, синтетические привязки работают."""
    client = _client(env, monkeypatch, live=True, live_switch="0")
    reply = client.get(
        "/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID}
    )
    assert reply.status_code == 200, reply.text


def test_idempotency_conflict_precedes_business_validation_documents(env, monkeypatch):
    """Использованный ключ с изменённым невалидным телом — 409, а не 422."""
    client = _client(env, monkeypatch)
    driver_id = _seed(client)["ip"]["driver_id"]
    _give_consent(client, driver_id, "n32-order-doc-consent-0001")
    key = "n32-order-doc-0001"
    first = _post(client, "/s/driver/documents", _documents_body(driver_id), key)
    assert first.status_code == 200, first.text

    invalid = _post(
        client,
        "/s/driver/documents",
        {**_documents_body(driver_id), "code": "UNKNOWN"},
        key,
    )
    assert invalid.status_code == 409, invalid.text
    assert invalid.json()["error"] == "idempotency_conflict"

    meta = _db(client).one("SELECT COUNT(*) AS n FROM driver_document_meta")
    assert meta["n"] == 1


def test_idempotency_conflict_precedes_business_validation_consent(env, monkeypatch):
    """То же для consent: старый ключ важнее пустой версии бланка в новом теле."""
    client = _client(env, monkeypatch)
    driver_id = _seed(client)["ip"]["driver_id"]
    _bind_to_driver(client, driver_id)
    key = "n32-order-consent-0001"
    first = _post(client, "/s/driver/consent", _consent_body(driver_id), key)
    assert first.status_code == 200, first.text

    invalid = _post(
        client,
        "/s/driver/consent",
        _consent_body(driver_id, consent_version=""),
        key,
    )
    assert invalid.status_code == 409, invalid.text
    assert invalid.json()["error"] == "idempotency_conflict"


def test_idempotency_conflict_precedes_business_validation_bind(env, monkeypatch):
    """И bind: тот же ключ с теперь невалидным телом — 409, а не 422."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    body = _bind_body(ids["ip"]["carrier_id"], ids["ip"]["driver_id"])
    key = "n32-order-bind-0001"
    first = _post(client, "/s/driver/bind", body, key)
    assert first.status_code == 200, first.text

    invalid = _post(client, "/s/driver/bind", {**body, "invite_id": ""}, key)
    assert invalid.status_code == 409, invalid.text
    assert invalid.json()["error"] == "idempotency_conflict"


def test_idempotent_replay_rechecks_blank_approval(env, monkeypatch):
    """Replay не отдаёт старый 200, если PD_CONSENT_BLANK_APPROVED выключили."""
    client = _client(env, monkeypatch, pd_blank_approved=True)
    driver_id = _seed(client)["ip"]["driver_id"]
    _give_consent(client, driver_id, "n32-replay-blank-consent-0001")
    body = _documents_body(driver_id, sha256=REAL_SHA256)
    key = "n32-replay-blank-doc-0001"

    first = _post(client, "/s/driver/documents", body, key)
    assert first.status_code == 200, first.text

    monkeypatch.setenv("PD_CONSENT_BLANK_APPROVED", "0")
    replay = _post(client, "/s/driver/documents", body, key)
    assert replay.status_code == 403, replay.text
    assert replay.json()["error"] == "pd_blank_not_approved"
    meta = _db(client).one("SELECT COUNT(*) AS n FROM driver_document_meta")
    assert meta["n"] == 1


def test_idempotent_replay_rejects_revoked_consent(env, monkeypatch):
    """Повтор документа не проходит, если согласие на ПДн отозвали."""
    client = _client(env, monkeypatch)
    driver_id = _seed(client)["ip"]["driver_id"]
    _give_consent(client, driver_id, "n32-replay-revoke-consent-0001")
    body = _documents_body(driver_id)
    key = "n32-replay-revoke-doc-0001"
    first = _post(client, "/s/driver/documents", body, key)
    assert first.status_code == 200, first.text

    with _db(client).tx() as conn:
        conn.execute(
            "UPDATE drivers SET consent = 0, consent_status = 'revoked' WHERE id = ?",
            (driver_id,),
        )

    replay = _post(client, "/s/driver/documents", body, key)
    assert replay.status_code == 403, replay.text
    assert replay.json()["error"] == "needs_reconfirm"
    meta = _db(client).one("SELECT COUNT(*) AS n FROM driver_document_meta")
    assert meta["n"] == 1


def test_idempotent_replay_rechecks_binding(env, monkeypatch):
    """Replay согласия не проходит, если привязку MAX-пользователя сняли."""
    client = _client(env, monkeypatch)
    driver_id = _seed(client)["ip"]["driver_id"]
    _bind_to_driver(client, driver_id)
    body = _consent_body(driver_id)
    key = "n32-replay-binding-consent-0001"
    first = _post(client, "/s/driver/consent", body, key)
    assert first.status_code == 200, first.text

    with _db(client).tx() as conn:
        conn.execute("DELETE FROM driver_max_links")

    replay = _post(client, "/s/driver/consent", body, key)
    assert replay.status_code == 403, replay.text
    assert replay.json()["error"] == "binding_mismatch"


def test_idempotency_conflict_precedes_invalid_fields(env, monkeypatch):
    """409 по использованному ключу важнее 422 на max_user_id и apply_to_driver."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    body = _bind_body(ids["ip"]["carrier_id"], ids["ip"]["driver_id"])
    key = "n32-order-409-before-422-0001"
    first = _post(client, "/s/driver/bind", body, key)
    assert first.status_code == 200, first.text

    bad_id = _post(client, "/s/driver/bind", {**body, "max_user_id": str(TRAINING_ID)}, key)
    assert bad_id.status_code == 409, bad_id.text
    assert bad_id.json()["error"] == "idempotency_conflict"

    bad_apply = _post(client, "/s/driver/bind", {**body, "apply_to_driver": True}, key)
    assert bad_apply.status_code == 409, bad_apply.text
    assert bad_apply.json()["error"] == "idempotency_conflict"

    # BLOCKER 1 остаётся выше 409: ручной статус сервису запрещён всегда.
    manual = _post(client, "/s/driver/bind", {**body, "status": "green"}, key)
    assert manual.status_code == 403, manual.text
    assert manual.json()["error"] == "manual_status_forbidden"

    # Свежий ключ с тем же невалидным телом по-прежнему 422, а не 409.
    fresh = _post(
        client,
        "/s/driver/bind",
        {**body, "max_user_id": str(TRAINING_ID)},
        "n32-order-409-before-422-0002",
    )
    assert fresh.status_code == 422, fresh.text
    assert fresh.json()["error"] == "invalid_max_user_id"


def test_status_for_hired_driver_ignores_carrier_consent(env, monkeypatch):
    """Наёмному водителю не показываем активное согласие перевозчика."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    driver_id = ids["ip"]["driver_id"]
    _bind_to_driver(client, driver_id)
    with _db(client).tx() as conn:
        conn.execute(
            """UPDATE carriers
               SET pd_consent = 1, pd_consent_status = 'confirmed', pd_consent_at = ?,
                   pd_consent_version = 'pd-consent-v1', pd_consent_document_sha256 = ?
               WHERE id = ?""",
            (MOMENT, "0" * 64, carrier_id),
        )

    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    assert status.status_code == 200, status.text
    assert status.json()["self_driven"] is False
    assert status.json()["consent_status"] == "absent"

    # Своё согласие водителя показывается, даже если у перевозчика его нет.
    with _db(client).tx() as conn:
        conn.execute(
            """UPDATE drivers
               SET consent = 1, consent_status = 'confirmed', consent_at = ?
               WHERE id = ?""",
            (MOMENT, driver_id),
        )
    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    assert status.json()["consent_status"] == "active"


def test_status_self_driven_uses_single_subject_consent(env, monkeypatch):
    """Для «сам за рулём» согласие на карточке перевозчика — это согласие того же человека."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    carrier_id = ids["self_driven"]["carrier_id"]
    _bind_to_driver(client, ids["self_driven"]["driver_id"])
    with _db(client).tx() as conn:
        conn.execute(
            """UPDATE carriers
               SET pd_consent = 1, pd_consent_status = 'confirmed', pd_consent_at = ?
               WHERE id = ?""",
            (MOMENT, carrier_id),
        )
    status = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": TRAINING_ID})
    assert status.status_code == 200, status.text
    assert status.json()["self_driven"] is True
    assert status.json()["consent_status"] == "active"


def test_live_max_users_missing_env_is_fail_closed(env, monkeypatch):
    """Если LIVE_MAX_USERS_ENABLED не задан — живые ID заблокированы даже при DRIVER_API_LIVE_USERS_ENABLED=1."""
    monkeypatch.setenv("DRIVER_API_V1_ENABLED", "1")
    monkeypatch.setenv("DRIVER_API_LIVE_USERS_ENABLED", "1")
    monkeypatch.delenv("LIVE_MAX_USERS_ENABLED", raising=False)
    from app.main import create_app

    client = TestClient(create_app())
    r = client.get("/s/driver/status", headers=HEADERS, params={"max_user_id": LIVE_ID})
    assert r.status_code == 403
    assert r.json()["error"] == "live_user_blocked"


def test_consent_whitespace_version_and_large_driver_id_return_422(env, monkeypatch):
    """Пробельная версия бланка и driver_id > 2^63-1 отклоняются с 422, не 200 и не 500."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["self_driven"]["driver_id"]
    _bind_to_driver(client, driver_id)

    r_ws = client.post(
        "/s/driver/consent",
        headers={**HEADERS, "Idempotency-Key": "consent-ws-1"},
        json=_consent_body(driver_id, consent_version="   "),
    )
    assert r_ws.status_code == 422
    assert r_ws.json()["error"] == "invalid_consent_version"

    r_big = client.post(
        "/s/driver/consent",
        headers={**HEADERS, "Idempotency-Key": "consent-big-1"},
        json=_consent_body(1 << 63),
    )
    assert r_big.status_code == 422
    assert r_big.json()["error"] == "invalid_driver_id"


def test_consent_idempotent_replay_blocked_after_revoke(env, monkeypatch):
    """После отзыва согласия повтор /consent с тем же Idempotency-Key возвращает 403, а не старый 200."""
    client = _client(env, monkeypatch)
    ids = _seed(client)
    driver_id = ids["self_driven"]["driver_id"]
    _bind_to_driver(client, driver_id)
    body = _consent_body(driver_id)
    first = client.post(
        "/s/driver/consent",
        headers={**HEADERS, "Idempotency-Key": "consent-replay-revoke"},
        json=body,
    )
    assert first.status_code == 200
    with _db(client).tx() as conn:
        conn.execute(
            "UPDATE drivers SET consent = 0, consent_status = 'revoked' WHERE id = ?",
            (driver_id,),
        )
    replay = client.post(
        "/s/driver/consent",
        headers={**HEADERS, "Idempotency-Key": "consent-replay-revoke"},
        json=body,
    )
    assert replay.status_code == 403
    assert replay.json()["error"] == "needs_reconfirm"

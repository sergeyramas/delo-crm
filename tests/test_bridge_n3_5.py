"""N3-5: тонкий мост ramos ↔ delo-crm (ADR-E §2.2).

Проверяем подпись сессии/запроса, TTL и skew, роли, Content-Encoding, фиче-флаг,
короткий ключ, отсутствие ПДн в read-сводке, allowlist команды черновика,
self_driven без дубля водителя и идемпотентность 200/409.

Только синтетические данные: телефоны/ИНН/имена — учебные.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.checklist import after_fleet_change
from app.domain import now_iso

KEY = b"n3-5-bridge-test-signing-key-0123456789abcdef"
KEY_TEXT = KEY.decode("ascii")
OTHER_KEY = b"n3-5-bridge-wrong-signing-key-0123456789abcdef"
SUB = "test-dispatcher-01"
JTI = "jti-n3-5-test-0000001"
BASE = "/api/bridge/v1/carriers"
SUMMARY_FIELDS = {"carrier_id", "display_name", "role", "self_driven", "has_max_link", "c1", "drivers"}
C1_FIELDS = {"ready", "total", "traffic_light"}
DRIVER_FIELDS = {"driver_id", "display_name", "has_max_link", "consent_ok"}
FORBIDDEN_KEYS = {
    "phone",
    "email",
    "inn",
    "ogrn",
    "passport",
    "passport_series",
    "passport_number",
    "passport_issued_by",
    "passport_issued_at",
    "passport_dept_code",
    "license",
    "license_series",
    "license_number",
    "license_issued_by",
    "sts",
    "sts_series",
    "sts_number",
    "vin",
    "birth_date",
    "address",
    "file",
    "files",
    "file_id",
    "stored_name",
    "url",
    "link",
    "path",
    "actor",
    "status",
    "consent",
}
TRAINING_PHONE = "+7 900 000-00-00"
TRAINING_INN = "123456789012"
TRAINING_EMAIL = "carrier@example.test"


# --- подпись -----------------------------------------------------------------


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _session(
    *,
    role: str = "dispatcher",
    sub: str = SUB,
    iat: int | None = None,
    exp: int | None = None,
    jti: str = JTI,
    key: bytes = KEY,
    payload: dict | None = None,
) -> str:
    moment = int(time.time())
    if payload is None:
        payload = {
            "sub": sub,
            "role": role,
            "iat": moment - 5 if iat is None else iat,
            "exp": moment + 120 if exp is None else exp,
            "jti": jti,
        }
    payload_b64 = _b64(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(key, b"delo-bridge-session-v1\n" + payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"v1.{payload_b64}.{_b64(signature)}"


def _request_headers(
    method: str,
    path_with_query: str,
    body: bytes = b"",
    *,
    token: str,
    timestamp: int | None = None,
    idempotency_key: str = "",
    key: bytes = KEY,
) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else timestamp
    message = (
        f"delo-bridge-req-v1\n{ts}\n{method}\n{path_with_query}\n"
        f"{idempotency_key}\n{token}\n{hashlib.sha256(body).hexdigest()}"
    )
    signature = hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "X-Bridge-Session": token,
        "X-Bridge-Timestamp": str(ts),
        "X-Bridge-Signature-256": f"sha256={signature}",
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _get(client: TestClient, path: str, **overrides):
    token = overrides.pop("token", _session())
    headers = _request_headers("GET", path, token=token, **overrides)
    return client.get(path, headers=headers)


def _post_draft(client: TestClient, payload: dict, *, key: str, token: str | None = None, **overrides):
    path = f"{BASE}/draft"
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = _request_headers(
        "POST",
        path,
        body,
        token=token or _session(),
        idempotency_key=key,
        **overrides,
    )
    headers["Content-Type"] = "application/json"
    return client.post(path, content=body, headers=headers)


def _parallel_draft(clients: list[TestClient], payloads: list[dict], *, key: str):
    """Одновременные запросы из разных потоков; у каждого клиента своё SQLite-соединение.

    Потоки синхронизируются барьером непосредственно перед входом в запрос/транзакцию,
    чтобы конкуренция за `BEGIN IMMEDIATE` была настоящей, а не последовательной.
    """
    barrier = threading.Barrier(len(clients))

    def call(pair: tuple[TestClient, dict]):
        client, payload = pair
        barrier.wait()
        return _post_draft(client, payload, key=key)

    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        return list(pool.map(call, zip(clients, payloads)))


# --- приложение и данные -----------------------------------------------------


def _build(env, monkeypatch, *, enabled: str | None = "1", key: str | None = KEY_TEXT) -> TestClient:
    for name in ("DELO_BRIDGE_ENABLED", "DELO_BRIDGE_SIGNING_KEY"):
        monkeypatch.delenv(name, raising=False)
    if enabled is not None:
        monkeypatch.setenv("DELO_BRIDGE_ENABLED", enabled)
    if key is not None:
        monkeypatch.setenv("DELO_BRIDGE_SIGNING_KEY", key)
    from app.main import create_app

    return TestClient(create_app())


def _seed_carrier(
    client: TestClient,
    *,
    name: str = "ООО Учебный Перевозчик",
    max_contact: str = "",
    driver_name: str | None = "Тестов Тест Тестович",
    phone: str = "",
    consent: bool = False,
    self_driven: bool = False,
    green: int = 0,
    rejected: int = 0,
) -> tuple[int, int | None]:
    db = client.app.state.db
    moment = now_iso()
    with db.tx() as conn:
        cur = conn.execute(
            """INSERT INTO carriers (
                   name, kind, inn, phone, email, max_contact, is_training, created_at, updated_at
               ) VALUES (?, 'self_employed', ?, ?, ?, ?, 1, ?, ?)""",
            (name, TRAINING_INN, TRAINING_PHONE, TRAINING_EMAIL, max_contact, moment, moment),
        )
        carrier_id = int(cur.lastrowid)
        driver_id = None
        if driver_name is not None:
            cur = conn.execute(
                """INSERT INTO drivers (
                       carrier_id, name, phone, consent, consent_at, consent_status,
                       user_is_carrier, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    carrier_id,
                    driver_name,
                    phone,
                    1 if consent else 0,
                    moment if consent else "",
                    "confirmed" if consent else "none",
                    1 if self_driven else 0,
                    moment,
                    moment,
                ),
            )
            driver_id = int(cur.lastrowid)
        after_fleet_change(conn, carrier_id, moment)
        required = [
            int(row["id"])
            for row in conn.execute(
                "SELECT id FROM checklist_items WHERE required = 'yes' ORDER BY id"
            ).fetchall()
        ]
        for item_id in required[:green]:
            conn.execute("UPDATE checklist_items SET status = 'green' WHERE id = ?", (item_id,))
        start = green
        for item_id in required[start : start + rejected]:
            conn.execute("UPDATE checklist_items SET status = 'rejected' WHERE id = ?", (item_id,))
    return carrier_id, driver_id


def _counters(client: TestClient) -> tuple[int, int]:
    db = client.app.state.db
    carriers = db.one("SELECT COUNT(*) AS n FROM carriers")["n"]
    drivers = db.one("SELECT COUNT(*) AS n FROM drivers")["n"]
    return int(carriers), int(drivers)


def _assert_no_pdn(summary: dict) -> None:
    assert set(summary) == SUMMARY_FIELDS
    assert set(summary["c1"]) == C1_FIELDS
    assert summary["c1"]["traffic_light"] in {"green", "yellow", "red", "none"}
    assert isinstance(summary["self_driven"], bool)
    assert isinstance(summary["has_max_link"], bool)
    for driver in summary["drivers"]:
        assert set(driver) == DRIVER_FIELDS
        assert isinstance(driver["has_max_link"], bool)
        assert isinstance(driver["consent_ok"], bool)
    text = json.dumps(summary, ensure_ascii=False)
    for forbidden in FORBIDDEN_KEYS:
        assert f'"{forbidden}"' not in text
    for secret in (TRAINING_PHONE, TRAINING_INN, TRAINING_EMAIL, "900 000", "@"):
        assert secret not in text


# --- 1. Флаг и ключ: fail-closed --------------------------------------------


def test_bridge_disabled_by_default(env, monkeypatch):
    client = _build(env, monkeypatch, enabled=None, key=None)
    reply = _get(client, f"{BASE}/1/summary")
    assert reply.status_code == 503
    assert reply.json()["error"] == "bridge_disabled"


@pytest.mark.parametrize("raw", ["0", "", "true", "yes", "on", " 1 ", "1 ", "01", "2"])
def test_bridge_flag_only_exact_one(env, monkeypatch, raw):
    client = _build(env, monkeypatch, enabled=raw)
    reply = _get(client, f"{BASE}/1/summary")
    assert reply.status_code == 503
    assert reply.json()["error"] == "bridge_disabled"


@pytest.mark.parametrize("key", [None, "", "x" * 31])
def test_bridge_requires_32_byte_key(env, monkeypatch, key):
    client = _build(env, monkeypatch, key=key)
    reply = _get(client, f"{BASE}/1/summary")
    assert reply.status_code == 503
    assert reply.json()["error"] == "bridge_key_unavailable"


def test_bridge_accepts_32_byte_key(env, monkeypatch):
    client = _build(env, monkeypatch, key="k" * 32)
    carrier_id, _ = _seed_carrier(client)
    reply = _get(client, f"{BASE}/{carrier_id}/summary", token=_session(key=b"k" * 32), key=b"k" * 32)
    assert reply.status_code == 200


# --- 2. Сессия и подпись запроса --------------------------------------------


def test_missing_session_is_401(env, monkeypatch):
    client = _build(env, monkeypatch)
    reply = client.get(f"{BASE}/1/summary")
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_session_required"


def test_inbound_secret_does_not_replace_bridge_session(env, monkeypatch):
    client = _build(env, monkeypatch)
    from tests.conftest import SECRET

    reply = client.get(f"{BASE}/1/summary", headers={"X-Inbound-Secret": SECRET})
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_session_required"


@pytest.mark.parametrize(
    "token",
    [
        "v1.only-two-parts",
        "v2.abc.def",
        "v1..sig",
        "v1.cGF5bG9hZA.",  # пустая подпись
        "v1.***.sig",
        "x" * 9000,
    ],
)
def test_malformed_session_is_401(env, monkeypatch, token):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/1/summary", token=token)
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_session_invalid"


def test_session_signed_with_other_key_is_401(env, monkeypatch):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/1/summary", token=_session(key=OTHER_KEY))
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_session_invalid"


@pytest.mark.parametrize("token", ["v1.тест.тест", "v1.abc.тест", "v1.a.b", "v1....."])
def test_session_non_base64_parts_fail_closed(token):
    """Юникод/мусор в сегментах не должен ронять обработчик в 500."""
    from app.bridge import _session_claims

    claims, error = _session_claims(KEY, token)
    assert claims is None
    assert error is not None and error.status_code == 401
    assert json.loads(error.body)["error"] == "bridge_session_invalid"


def test_tampered_session_payload_is_401(env, monkeypatch):
    client = _build(env, monkeypatch)
    good = _session(role="dispatcher")
    prefix, payload_b64, sig = good.split(".")
    payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
    payload["role"] = "admin"
    forged_payload = _b64(json.dumps(payload, separators=(",", ":")).encode())
    reply = _get(client, f"{BASE}/1/summary", token=f"{prefix}.{forged_payload}.{sig}")
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_session_invalid"


@pytest.mark.parametrize(
    "payload",
    [
        {"sub": SUB, "role": "admin", "iat": int(time.time()) - 400, "exp": int(time.time()) - 60, "jti": JTI},
        {"sub": SUB, "role": "admin", "iat": int(time.time()) - 10, "exp": int(time.time()) + 400, "jti": JTI},
        {"sub": SUB, "role": "admin", "iat": int(time.time()) + 120, "exp": int(time.time()) + 200, "jti": JTI},
        {"sub": SUB, "role": "admin", "iat": int(time.time()) - 70, "exp": int(time.time()) - 40, "jti": JTI},
        {"sub": SUB, "role": "admin", "iat": int(time.time()), "exp": int(time.time()) + 60, "jti": "short"},
        {"sub": "", "role": "admin", "iat": int(time.time()), "exp": int(time.time()) + 60, "jti": JTI},
        {"sub": SUB, "role": "admin", "iat": "now", "exp": int(time.time()) + 60, "jti": JTI},
        {"sub": SUB, "iat": int(time.time()), "exp": int(time.time()) + 60, "jti": JTI},
        ["not", "an", "object"],
    ],
)
def test_bad_session_claims_are_401(env, monkeypatch, payload):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/1/summary", token=_session(payload=payload))
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_session_invalid"


@pytest.mark.parametrize("role", ["operator", "Admin", "root"])
def test_role_outside_admin_dispatcher_is_403(env, monkeypatch, role):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/1/summary", token=_session(role=role))
    assert reply.status_code == 403
    assert reply.json()["error"] == "bridge_role_forbidden"


def test_empty_role_is_malformed_401(env, monkeypatch):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/1/summary", token=_session(role=""))
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_session_invalid"


@pytest.mark.parametrize("role", ["admin", "dispatcher"])
def test_human_roles_allowed(env, monkeypatch, role):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client)
    reply = _get(client, f"{BASE}/{carrier_id}/summary", token=_session(role=role))
    assert reply.status_code == 200


@pytest.mark.parametrize("timestamp", [None, "abc", "", "1e9"])
def test_bad_timestamp_is_401(env, monkeypatch, timestamp):
    client = _build(env, monkeypatch)
    token = _session()
    headers = _request_headers("GET", f"{BASE}/1/summary", token=token)
    if timestamp is None:
        headers.pop("X-Bridge-Timestamp")
    else:
        headers["X-Bridge-Timestamp"] = timestamp
    reply = client.get(f"{BASE}/1/summary", headers=headers)
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_timestamp_invalid"


@pytest.mark.parametrize("delta", [-60, -31, 31, 60])
def test_timestamp_outside_window_is_401(env, monkeypatch, delta):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/1/summary", timestamp=int(time.time()) + delta)
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_timestamp_invalid"


@pytest.mark.parametrize("delta", [-20, 20])
def test_timestamp_within_30_seconds_is_accepted(env, monkeypatch, delta):
    """Окно X-Bridge-Timestamp синхронно со skew сессии — ±30 с, а не ±300."""
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client)
    reply = _get(client, f"{BASE}/{carrier_id}/summary", timestamp=int(time.time()) + delta)
    assert reply.status_code == 200


def test_wrong_request_signature_is_401(env, monkeypatch):
    client = _build(env, monkeypatch)
    token = _session()
    reply = _get(client, f"{BASE}/1/summary", token=token, key=OTHER_KEY)
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_signature_invalid"


def test_missing_or_bad_signature_header_is_401(env, monkeypatch):
    client = _build(env, monkeypatch)
    token = _session()
    # Без timestamp и подписи запрос не проходит; секрет /s/* тут ни при чём.
    reply = client.get(f"{BASE}/1/summary", headers={"X-Bridge-Session": token})
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_timestamp_invalid"
    headers = _request_headers("GET", f"{BASE}/1/summary", token=token)
    headers["X-Bridge-Signature-256"] = "md5=deadbeef"
    assert client.get(f"{BASE}/1/summary", headers=headers).json()["error"] == "bridge_signature_invalid"


def test_signature_is_bound_to_method_path_and_query(env, monkeypatch):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client)
    token = _session()
    good_path = f"{BASE}/{carrier_id}/summary"
    headers = _request_headers("GET", good_path, token=token)
    assert client.get(good_path, headers=headers).status_code == 200
    # Подпись от другого пути не подходит.
    other_path = f"{BASE}/{carrier_id + 999}/summary"
    assert client.get(other_path, headers=headers).status_code == 401
    # Подпись GET не подходит для POST.
    assert client.post(f"{BASE}/draft", headers=headers, content=b"{}").status_code == 401


def test_query_string_is_part_of_signature(env, monkeypatch):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client)
    path = f"{BASE}/summaries?ids={carrier_id}"
    assert _get(client, path).status_code == 200
    token = _session()
    headers = _request_headers("GET", path, token=token)
    # Тот же сет запроса в другом порядке/виде — уже другая подпись.
    tampered = f"{BASE}/summaries?ids=999999,{carrier_id}"
    assert client.get(tampered, headers=headers).status_code == 401


def test_content_encoding_is_415(env, monkeypatch):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client)
    path = f"{BASE}/{carrier_id}/summary"
    token = _session()
    headers = _request_headers("GET", path, token=token)
    headers["Content-Encoding"] = "gzip"
    reply = client.get(path, headers=headers)
    assert reply.status_code == 415
    assert reply.json()["error"] == "bridge_encoding_unsupported"


# --- 3. Read-проекция --------------------------------------------------------


def test_summary_shape_and_no_pdn(env, monkeypatch):
    client = _build(env, monkeypatch)
    carrier_id, driver_id = _seed_carrier(
        client,
        name="ООО Учебный Перевозчик",
        max_contact="max-test-user",
        phone=TRAINING_PHONE,
        consent=True,
        green=2,
    )
    reply = _get(client, f"{BASE}/{carrier_id}/summary")
    assert reply.status_code == 200
    summary = reply.json()
    _assert_no_pdn(summary)
    assert summary["carrier_id"] == carrier_id
    assert summary["display_name"] == "ООО Учебный Перевозчик"
    assert summary["role"] == "carrier"
    assert summary["self_driven"] is False
    assert summary["has_max_link"] is True
    assert summary["c1"]["ready"] == 2
    assert summary["c1"]["total"] > 2
    assert [driver["driver_id"] for driver in summary["drivers"]] == [driver_id]
    assert summary["drivers"][0]["consent_ok"] is True
    assert summary["drivers"][0]["has_max_link"] is True


def test_summary_self_driven_role(env, monkeypatch):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client, self_driven=True)
    summary = _get(client, f"{BASE}/{carrier_id}/summary").json()
    assert summary["self_driven"] is True
    assert summary["role"] == "carrier_driver"


@pytest.mark.parametrize(
    "carrier_name",
    [
        "Иванов Иван Иванович",
        "И.И. Иванов",
        "Иванов Иван",
        "Анна Ким",
        "ИП Анна Ким",
        "ИП Учебный Черновик",
        "ООО Ромашка +7 900 000-00-00",
        "ООО Ромашка, ИНН 123456789012",
        "ООО Ромашка 4510 123456",
        "carrier@example.test",
        "https://example.test/carrier",
    ],
)
def test_summary_pseudonymizes_pdn_carrier_name(env, monkeypatch, carrier_name):
    """Сырое ФИО/ПДн физлица в названии перевозчика наружу не отдаётся."""
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client, name=carrier_name, driver_name=None)
    summary = _get(client, f"{BASE}/{carrier_id}/summary").json()
    assert summary["display_name"] == f"Перевозчик #{carrier_id}"
    assert carrier_name not in json.dumps(summary, ensure_ascii=False)


@pytest.mark.parametrize(
    "driver_name",
    [
        "Петров Пётр Петрович",
        "Пётр П.П.",
        "Петров Пётр",
        "+7 900 000-00-00",
        "77АВ123456",
    ],
)
def test_summary_pseudonymizes_pdn_driver_name(env, monkeypatch, driver_name):
    """ФИО водителя — ПДн физлица: наружу только «Водитель #<id>»."""
    client = _build(env, monkeypatch)
    carrier_id, driver_id = _seed_carrier(client, driver_name=driver_name)
    summary = _get(client, f"{BASE}/{carrier_id}/summary").json()
    assert summary["drivers"][0]["display_name"] == f"Водитель #{driver_id}"
    assert driver_name not in json.dumps(summary, ensure_ascii=False)


@pytest.mark.parametrize(
    "company_name",
    ["ООО Транс", "Учебный перевозчик", "ООО Учебный Перевозчик", "ТК Учебный", "АО Учебный"],
)
def test_summary_keeps_company_names_without_pdn(env, monkeypatch, company_name):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client, name=company_name, driver_name=None)
    summary = _get(client, f"{BASE}/{carrier_id}/summary").json()
    assert summary["display_name"] == company_name


def test_list_and_summaries_pseudonymize_pdn_names(env, monkeypatch):
    client = _build(env, monkeypatch)
    carrier_id, driver_id = _seed_carrier(client, name="Иванов Иван Иванович")
    listed = _get(client, f"{BASE}/list").json()["carriers"][0]
    batch = _get(client, f"{BASE}/summaries?ids={carrier_id}").json()["summaries"][0]
    for item in (listed, batch):
        assert item["display_name"] == f"Перевозчик #{carrier_id}"
        assert item["drivers"][0]["display_name"] == f"Водитель #{driver_id}"


def test_summary_unknown_carrier_is_404(env, monkeypatch):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/999999/summary")
    assert reply.status_code == 404
    assert reply.json()["error"] == "carrier_not_found"


def test_summaries_by_ids(env, monkeypatch):
    client = _build(env, monkeypatch)
    first, _ = _seed_carrier(client, name="Первый Учебный")
    second, _ = _seed_carrier(client, name="Второй Учебный")
    reply = _get(client, f"{BASE}/summaries?ids={first},{second}")
    assert reply.status_code == 200
    summaries = reply.json()["summaries"]
    assert [item["carrier_id"] for item in summaries] == [first, second]
    for item in summaries:
        _assert_no_pdn(item)


def test_summaries_limit_50_unknown_skipped(env, monkeypatch):
    client = _build(env, monkeypatch)
    first, _ = _seed_carrier(client)
    ids = ",".join([str(first)] + [str(900000 + n) for n in range(49)])
    reply = _get(client, f"{BASE}/summaries?ids={ids}")
    assert reply.status_code == 200
    assert [item["carrier_id"] for item in reply.json()["summaries"]] == [first]


@pytest.mark.parametrize(
    "query",
    [
        "ids=",
        "ids=abc",
        "ids=0",
        "ids=-1",
        "ids=1.5",
        "ids=1,",
        "ids=" + ",".join(str(n) for n in range(1, 52)),
    ],
)
def test_summaries_bad_ids_are_422(env, monkeypatch, query):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/summaries?{query}")
    assert reply.status_code == 422
    assert reply.json()["error"] == "invalid_ids"


def test_summaries_missing_ids_is_422(env, monkeypatch):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/summaries")
    assert reply.status_code == 422
    assert reply.json()["error"] == "invalid_ids"


def test_list_pagination_and_shape(env, monkeypatch):
    client = _build(env, monkeypatch)
    _seed_carrier(client, name="Первый")
    _seed_carrier(client, name="Второй")
    reply = _get(client, f"{BASE}/list?limit=1&offset=0")
    assert reply.status_code == 200
    body = reply.json()
    assert body["limit"] == 1 and body["offset"] == 0 and body["total"] == 2
    assert len(body["carriers"]) == 1
    _assert_no_pdn(body["carriers"][0])
    second_page = _get(client, f"{BASE}/list?limit=1&offset=1").json()
    assert second_page["carriers"][0]["carrier_id"] != body["carriers"][0]["carrier_id"]


@pytest.mark.parametrize("query", ["limit=0", "limit=51", "limit=abc", "offset=-1", "offset=x"])
def test_list_bad_pagination_is_422(env, monkeypatch, query):
    client = _build(env, monkeypatch)
    reply = _get(client, f"{BASE}/list?{query}")
    assert reply.status_code == 422
    assert reply.json()["error"] == "invalid_pagination"


@pytest.mark.parametrize(
    ("green", "rejected", "expected"),
    [(0, 0, "yellow"), (1, 0, "yellow"), (0, 1, "red")],
)
def test_traffic_light(env, monkeypatch, green, rejected, expected):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client, green=green, rejected=rejected)
    c1 = _get(client, f"{BASE}/{carrier_id}/summary").json()["c1"]
    assert c1["traffic_light"] == expected
    assert c1["ready"] == green


def test_traffic_light_green_when_all_ready(env, monkeypatch):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client)
    total = client.app.state.db.one(
        "SELECT COUNT(*) AS n FROM checklist_items WHERE required = 'yes'"
    )["n"]
    with client.app.state.db.tx() as conn:
        conn.execute("UPDATE checklist_items SET status = 'green' WHERE required = 'yes'")
    c1 = _get(client, f"{BASE}/{carrier_id}/summary").json()["c1"]
    assert c1 == {"ready": total, "total": total, "traffic_light": "green"}


# --- 4. Команда черновика ----------------------------------------------------


def _draft_body(**overrides):
    body = {
        "display_name": "ООО Учебный Черновик",
        "role": "carrier_driver",
        "self_driven": True,
        "is_training": True,
    }
    body.update(overrides)
    return body


def test_draft_creates_only_draft(env, monkeypatch):
    client = _build(env, monkeypatch)
    reply = _post_draft(client, _draft_body(), key="draft-key-00000001")
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["ok"] is True
    assert body["idempotent_replay"] is False
    assert body["draft"]["status"] == "draft"
    assert body["draft"]["role"] == "carrier_driver"
    assert body["draft"]["self_driven"] is True
    assert body["draft"]["is_training"] is True
    assert body["draft"]["driver_id"] is not None
    _assert_no_pdn(body["summary"])
    carriers, drivers = _counters(client)
    assert (carriers, drivers) == (1, 1)
    db = client.app.state.db
    carrier = db.one("SELECT * FROM carriers WHERE id = ?", (body["draft"]["carrier_id"],))
    assert carrier["ati_absent"] == 0
    statuses = {
        row["status"]
        for row in db.q("SELECT status FROM checklist_items")
    }
    assert statuses <= {"empty"}
    driver = db.one("SELECT * FROM drivers WHERE id = ?", (body["draft"]["driver_id"],))
    assert driver["user_is_carrier"] == 1
    assert driver["consent"] == 0
    assert driver["consent_status"] == "none"


def test_draft_employee_driver_under_existing_carrier(env, monkeypatch):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client, driver_name=None)
    reply = _post_draft(
        client,
        {
            "display_name": "ООО Учебный Перевозчик",
            "role": "driver",
            "carrier_id": carrier_id,
            "driver_display_name": "Водитель Второй Учебный",
            "is_training": True,
        },
        key="employee-key-0001",
    )
    assert reply.status_code == 200, reply.text
    draft = reply.json()["draft"]
    assert draft["carrier_id"] == carrier_id
    assert draft["driver_id"] is not None
    assert _counters(client) == (1, 1)
    driver = client.app.state.db.one("SELECT * FROM drivers WHERE id = ?", (draft["driver_id"],))
    assert driver["user_is_carrier"] == 0
    assert driver["name"] == "Водитель Второй Учебный"


def test_draft_carrier_only(env, monkeypatch):
    client = _build(env, monkeypatch)
    reply = _post_draft(
        client,
        {"display_name": "ООО Только Перевозчик", "role": "carrier", "is_training": True},
        key="carrier-only-key-01",
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["draft"]["driver_id"] is None
    assert _counters(client) == (1, 0)


def test_draft_self_driven_does_not_duplicate_driver(env, monkeypatch):
    client = _build(env, monkeypatch)
    first = _post_draft(client, _draft_body(), key="self-driven-key-01")
    assert first.status_code == 200
    carrier_id = first.json()["draft"]["carrier_id"]
    # Повторная привязка к тому же перевозчику с новым ключом: водитель не дублируется.
    second = _post_draft(
        client,
        _draft_body(role="driver", carrier_id=carrier_id),
        key="self-driven-key-02",
    )
    assert second.status_code == 200
    assert second.json()["draft"]["carrier_id"] == carrier_id
    assert second.json()["draft"]["driver_id"] == first.json()["draft"]["driver_id"]
    assert _counters(client) == (1, 1)


def test_draft_self_driven_reuses_existing_owner_driver(env, monkeypatch):
    client = _build(env, monkeypatch)
    carrier_id, driver_id = _seed_carrier(client, self_driven=True)
    reply = _post_draft(
        client,
        {
            "display_name": "Учебный перевозчик #2",
            "role": "driver",
            "carrier_id": carrier_id,
            "self_driven": True,
            "is_training": True,
        },
        key="reuse-owner-key-01",
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["draft"]["driver_id"] == driver_id
    assert _counters(client) == (1, 1)


@pytest.mark.parametrize(
    "field",
    ["passport", "phone", "inn", "email", "status", "actor", "passport_series", "license_number", "sts", "ati_absent"],
)
def test_draft_rejects_pdn_and_status_fields(env, monkeypatch, field):
    client = _build(env, monkeypatch)
    reply = _post_draft(client, _draft_body(**{field: "training"}), key=f"bad-field-key-{field}"[:40])
    assert reply.status_code == 422
    assert reply.json()["error"] == "field_not_allowed"
    assert _counters(client) == (0, 0)


@pytest.mark.parametrize("status", ["green", "rejected", "draft", "received"])
def test_draft_rejects_manual_status_values(env, monkeypatch, status):
    client = _build(env, monkeypatch)
    reply = _post_draft(client, _draft_body(status=status), key=f"status-key-{status}")
    assert reply.status_code == 422
    assert reply.json()["error"] == "field_not_allowed"
    assert _counters(client) == (0, 0)


@pytest.mark.parametrize(
    "display_name",
    [
        "Иванов Иван Иванович",
        "И.И. Иванов",
        "Иванов Иван",
        "Анна Ким",
        "ИП Анна Ким",
        "ИП Учебный Черновик",
        "ООО Ромашка +7 900 000-00-00",
        "ООО Ромашка, ИНН 123456789012",
        "ООО Ромашка 4510 123456",
        "carrier@example.test",
        "https://example.test/carrier",
        "77АВ123456",
    ],
)
def test_draft_rejects_pdn_in_display_name(env, monkeypatch, display_name):
    """На записи ПДн/небезопасное имя в display_name отклоняются 422 pdn_forbidden."""
    client = _build(env, monkeypatch)
    reply = _post_draft(
        client, {"display_name": display_name, "role": "carrier"}, key="pdn-name-key-01"
    )
    assert reply.status_code == 422
    assert reply.json()["error"] == "pdn_forbidden"
    assert _counters(client) == (0, 0)


@pytest.mark.parametrize(
    "driver_name",
    [
        "Петров Пётр Петрович",
        "Пётр П.П.",
        "Петров Пётр",
        "Анна Ким",
        "+7 900 000-00-00",
        "77АВ123456",
    ],
)
def test_draft_rejects_pdn_in_driver_display_name(env, monkeypatch, driver_name):
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client, driver_name=None)
    reply = _post_draft(
        client,
        {
            "display_name": "ООО Учебный Перевозчик",
            "role": "driver",
            "carrier_id": carrier_id,
            "driver_display_name": driver_name,
        },
        key="pdn-driver-key-1",
    )
    assert reply.status_code == 422
    assert reply.json()["error"] == "pdn_forbidden"
    assert _counters(client) == (1, 0)


@pytest.mark.parametrize(
    "company_name",
    ["ООО Транс", "Учебный перевозчик", "ООО Учебный Перевозчик", "ТК Учебный"],
)
def test_draft_accepts_company_names_without_pdn(env, monkeypatch, company_name):
    client = _build(env, monkeypatch)
    reply = _post_draft(
        client, {"display_name": company_name, "role": "carrier"}, key="company-ok-key-1"
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["summary"]["display_name"] == company_name


@pytest.mark.parametrize("role", ["driver", "carrier_driver"])
def test_draft_hired_driver_without_name_is_422_not_500(env, monkeypatch, role):
    """Наёмный водитель без driver_display_name — 422, а не падение NOT NULL."""
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client, driver_name=None)
    reply = _post_draft(
        client,
        {
            "display_name": "ООО Учебный Перевозчик",
            "role": role,
            "carrier_id": carrier_id,
            "self_driven": False,
        },
        key="hired-no-name-1",
    )
    assert reply.status_code == 422, reply.text
    assert reply.json()["error"] == "driver_display_name_required"
    assert _counters(client) == (1, 0)


@pytest.mark.parametrize(
    "payload",
    [
        {"display_name": "", "role": "carrier"},
        {"display_name": "x" * 301, "role": "carrier"},
        {"display_name": "Плохое\nИмя", "role": "carrier"},
        {"role": "carrier"},
        {"display_name": "ООО Тест", "role": "admin"},
        {"display_name": "ООО Тест", "role": "driver"},
        {"display_name": "ООО Тест", "role": "carrier", "self_driven": True},
        {"display_name": "ООО Тест", "role": "carrier", "self_driven": "true"},
        {"display_name": "ООО Тест", "role": "carrier", "is_training": "0"},
        {"display_name": "ООО Тест", "role": "carrier", "carrier_id": 0},
        {"display_name": "ООО Тест", "role": "carrier_driver", "self_driven": False},
        {"display_name": "ООО Тест", "role": "carrier_driver", "self_driven": False, "driver_display_name": ""},
        {"display_name": "ООО Тест", "role": "driver", "carrier_id": 1, "driver_display_name": "Вред\nВред"},
    ],
)
def test_draft_invalid_payload_is_422(env, monkeypatch, payload):
    client = _build(env, monkeypatch)
    reply = _post_draft(client, payload, key="invalid-body-key-1")
    assert reply.status_code == 422
    assert _counters(client) == (0, 0)


def test_draft_unknown_carrier_is_404(env, monkeypatch):
    client = _build(env, monkeypatch)
    reply = _post_draft(
        client,
        {
            "display_name": "ООО Тест",
            "role": "driver",
            "carrier_id": 999999,
            "driver_display_name": "Водитель #99",
        },
        key="missing-carrier-key",
    )
    assert reply.status_code == 404
    assert reply.json()["error"] == "carrier_not_found"


@pytest.mark.parametrize("key", ["", "short", "with space 0001", "x" * 129])
def test_draft_invalid_idempotency_key_is_422(env, monkeypatch, key):
    client = _build(env, monkeypatch)
    reply = _post_draft(client, _draft_body(), key=key)
    assert reply.status_code == 422
    assert reply.json()["error"] == "invalid_idempotency_key"
    assert _counters(client) == (0, 0)


def test_draft_idempotent_replay_returns_saved_response(env, monkeypatch):
    client = _build(env, monkeypatch)
    body = _draft_body()
    first = _post_draft(client, body, key="replay-key-000001")
    second = _post_draft(client, body, key="replay-key-000001")
    assert first.status_code == second.status_code == 200
    assert first.json()["draft"] == second.json()["draft"]
    assert second.json()["idempotent_replay"] is True
    assert _counters(client) == (1, 1)


def test_draft_idempotency_conflict_is_409(env, monkeypatch):
    client = _build(env, monkeypatch)
    key = "conflict-key-0001"
    assert _post_draft(client, _draft_body(), key=key).status_code == 200
    reply = _post_draft(client, _draft_body(display_name="ООО Другое Имя"), key=key)
    assert reply.status_code == 409
    assert reply.json()["error"] == "idempotency_conflict"
    assert _counters(client) == (1, 1)


def test_draft_parallel_replay_across_two_connections(env, monkeypatch):
    """2 потока / 2 SQLite-соединения к файловой БД: один и тот же ключ + тело → 200 replay."""
    first = _build(env, monkeypatch)
    second = _build(env, monkeypatch)
    assert first.app.state.db.conn is not second.app.state.db.conn
    assert first.app.state.db.path == second.app.state.db.path
    body = _draft_body()
    replies = _parallel_draft([first, second], [body, body], key="parallel-replay-1")
    assert sorted(reply.status_code for reply in replies) == [200, 200]
    assert replies[0].json()["draft"] == replies[1].json()["draft"]
    assert sorted(reply.json()["idempotent_replay"] for reply in replies) == [False, True]
    assert _counters(first) == (1, 1)


def test_draft_parallel_conflict_across_two_connections(env, monkeypatch):
    """2 потока / 2 SQLite-соединения: тот же ключ + другое тело → ровно один 409."""
    first = _build(env, monkeypatch)
    second = _build(env, monkeypatch)
    assert first.app.state.db.conn is not second.app.state.db.conn
    replies = _parallel_draft(
        [first, second],
        [_draft_body(), _draft_body(display_name="ООО Другое Имя")],
        key="parallel-conflict-1",
    )
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    conflict = next(reply for reply in replies if reply.status_code == 409)
    assert conflict.json()["error"] == "idempotency_conflict"
    assert _counters(first) == (1, 1)


def test_draft_idempotency_is_scoped_to_verified_sub(env, monkeypatch):
    client = _build(env, monkeypatch)
    key = "cross-sub-key-0001"
    body = _draft_body()
    assert _post_draft(client, body, key=key).status_code == 200
    # Тот же ключ и тело, но другой проверенный сотрудник — не получает чужой ответ.
    reply = _post_draft(client, body, key=key, token=_session(sub="other-dispatcher"))
    assert reply.status_code == 409
    assert reply.json()["error"] == "idempotency_conflict"
    assert _counters(client) == (1, 1)


def test_draft_audit_uses_verified_sub_not_actor(env, monkeypatch):
    client = _build(env, monkeypatch)
    key = "audit-key-0000001"
    reply = _post_draft(client, _draft_body(), key=key)
    assert reply.status_code == 200
    db = client.app.state.db
    row = db.one("SELECT * FROM bridge_audit WHERE idempotency_key = ?", (key,))
    assert row is not None
    assert row["sub"] == SUB
    assert row["role"] == "dispatcher"
    assert row["action"] == "carriers/draft"
    assert row["replay"] == 0
    assert row["carrier_id"] == reply.json()["draft"]["carrier_id"]
    stored = db.one("SELECT * FROM bridge_idempotency WHERE key = ?", (key,))
    assert stored["sub"] == SUB
    # actor в теле запрещён, поэтому подменить audit невозможно.
    forged = _post_draft(client, _draft_body(actor="mallory"), key="audit-key-0000002")
    assert forged.status_code == 422


def test_draft_replay_audit_marks_replay_and_keeps_sub(env, monkeypatch):
    client = _build(env, monkeypatch)
    key = "audit-replay-key-1"
    body = _draft_body()
    assert _post_draft(client, body, key=key).status_code == 200
    assert _post_draft(client, body, key=key).status_code == 200
    db = client.app.state.db
    rows = db.q("SELECT * FROM bridge_audit WHERE idempotency_key = ? ORDER BY id", (key,))
    assert len(rows) == 2
    assert {row["sub"] for row in rows} == {SUB}
    assert [row["replay"] for row in rows] == [0, 1]


def test_bridge_bypasses_ui_basic_gate_only_for_its_prefix(env, monkeypatch):
    """Мост аутентифицируется сам; Basic-гейт UI не ослаблен для остальных /api/*."""
    monkeypatch.setenv("AUTH_MODE", "basic")
    monkeypatch.setenv("UI_USER", "ui-test")
    monkeypatch.setenv("UI_PASSWORD", "ui-test-password")
    client = _build(env, monkeypatch)
    carrier_id, _ = _seed_carrier(client)
    assert _get(client, f"{BASE}/{carrier_id}/summary").status_code == 200
    # Соседний человеческий /api/* без Basic по-прежнему закрыт.
    assert client.get(f"/api/carriers/{carrier_id}/checklist").status_code == 401


# --- 5. Сервисный контур /s/* не становится мостом ---------------------------


def test_driver_contract_does_not_expose_bridge(env, monkeypatch):
    """Мост не открывает /s/driver/* и наоборот: разные контуры и разные флаги."""
    client = _build(env, monkeypatch, enabled=None, key=None)
    reply = client.get("/s/driver/health", headers={"X-Inbound-Secret": "test-inbound-secret-value"})
    # DRIVER_API_V1_ENABLED по умолчанию 0 → 503, но не 200 и не мост.
    assert reply.status_code == 503
    assert reply.json()["error"] == "driver_api_disabled"

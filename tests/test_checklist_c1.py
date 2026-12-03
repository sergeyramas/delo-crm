"""C1: учебный чек-лист документов водителя и перевозчика. Только учебные данные."""

from __future__ import annotations

import json
from pathlib import Path

from app.auth import hash_password
from app.checklist import (
    TRAINING_PNG,
    apply_system_status,
    card_json,
    seed_c1_training,
)
import pytest
from fastapi.testclient import TestClient

from app.logic import ApiError
from tests.conftest import SECRET

HEADERS = {"X-Inbound-Secret": SECRET}
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
ZERO_FIXTURE = FIXTURE_DIR / "c1-card-0-of-n.json"
THREE_FIXTURE = FIXTURE_DIR / "c1-card-3-of-n.json"

DISP_LOGIN = "testdisp"
DISP_PASSWORD = "test-dispatcher-password"
DISP_AUTH = (DISP_LOGIN, DISP_PASSWORD)


@pytest.fixture(autouse=True)
def _enable_c1_training(env, monkeypatch, client):
    # После conftest.env, который снимает флаг: сид в этих тестах включён.
    monkeypatch.setenv("C1_TRAINING_ENABLED", "1")
    moment = "2026-12-03T07:00:00"
    digest = hash_password(DISP_PASSWORD)
    with client.app.state.db.tx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO roles (code, label) VALUES ('admin', 'Админ'), ('dispatcher', 'Диспетчер'), ('operator', 'Оператор')"
        )
        row = conn.execute("SELECT id FROM users WHERE login = ?", (DISP_LOGIN,)).fetchone()
        if row:
            conn.execute(
                "UPDATE users SET role_code = 'dispatcher', password_hash = ?, active = 1 WHERE login = ?",
                (digest, DISP_LOGIN),
            )
        else:
            conn.execute(
                """INSERT INTO users (login, display_name, role_code, password_hash, active, created_at)
                   VALUES (?, 'Учебный диспетчер', 'dispatcher', ?, 1, ?)""",
                (DISP_LOGIN, digest, moment),
            )


def _codes(view, required_only=False):
    items = view["items"]
    if required_only:
        items = [item for item in items if item["required"]]
    return [item["code"] for item in items]


def _item(view, code):
    for item in view["items"]:
        if item["code"] == code:
            return item
    raise AssertionError(f"нет пункта {code}")


def _user_id(client, login=DISP_LOGIN) -> int:
    row = client.app.state.db.one("SELECT id FROM users WHERE login = ?", (login,))
    assert row, login
    return int(row["id"])


def _seed(client):
    created = client.post("/s/checklists/c1-training", headers=HEADERS, json={})
    assert created.status_code == 200, created.text
    return created.json()["ids"]


def _get(client, carrier_id, **params):
    reply = client.get(f"/s/carriers/{carrier_id}/checklist", headers=HEADERS, params=params)
    assert reply.status_code == 200, reply.text
    return reply.json()


def _upload(client, carrier_id, code, filename="УЧЕБНОЕ.png", driver_id=None, vehicle_id=None):
    data = {}
    if driver_id:
        data["driver_id"] = str(driver_id)
    if vehicle_id:
        data["vehicle_id"] = str(vehicle_id)
    return client.post(
        f"/s/carriers/{carrier_id}/checklist/items/{code}/file",
        headers=HEADERS,
        data=data,
        files={"file": (filename, TRAINING_PNG, "image/png")},
    )


def _patch(client, carrier_id, item_id, status, actor=None, note="", auth=DISP_AUTH):
    """auth задан — человек: /api/* и Basic, без секрета шлюза. auth=None — бот: /s/* с секретом."""
    payload = {"status": status}
    if actor is not None:
        payload["actor"] = actor
    if note:
        payload["note"] = note
    if auth:
        return client.patch(f"/api/carriers/{carrier_id}/checklist/items/{item_id}", auth=auth, json=payload)
    return client.patch(f"/s/carriers/{carrier_id}/checklist/items/{item_id}", headers=HEADERS, json=payload)


def _ati_absent(client, carrier_id, flag, actor=None, auth=DISP_AUTH):
    payload = {"ati_absent": flag}
    if actor is not None:
        payload["actor"] = actor
    if auth:
        return client.post(f"/api/carriers/{carrier_id}/checklist/ati-absent", auth=auth, json=payload)
    return client.post(f"/s/carriers/{carrier_id}/checklist/ati-absent", headers=HEADERS, json=payload)


def _add_user(client, login: str, role: str, password: str) -> None:
    with client.app.state.db.tx() as conn:
        conn.execute(
            """INSERT INTO users (login, display_name, role_code, password_hash, active, created_at)
               VALUES (?, ?, ?, ?, 1, ?)""",
            (login, login, role, hash_password(password), "2026-12-03T07:00:00"),
        )


def _write_fixture(path: Path, view: dict) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = card_json(view)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def test_c1_composition_for_all_forms(client):
    ids = _seed(client)
    ip = _get(client, ids["ip"]["carrier_id"], driver_id=ids["ip"]["driver_id"])
    ooo = _get(client, ids["ooo"]["carrier_id"])
    npd = _get(client, ids["self_employed"]["carrier_id"])
    self_driven = _get(client, ids["self_driven"]["carrier_id"], driver_id=ids["self_driven"]["driver_id"])

    ip_all = _codes(ip)
    assert "C-IP-ID" in ip_all
    assert "C-IP-TAX" in ip_all
    assert "C-IP-BANK" in ip_all
    assert "C-LLC-CARD" not in ip_all
    assert "C-NP-ID" not in ip_all
    assert "C-CONTACT" in ip_all and "C-ATI" in ip_all
    assert "M-STS" in ip_all and "M-OSAGO" in ip_all
    assert _item(ip, "M-USE")["required"] is False
    for code in ("V-PASSPORT", "V-LICENSE", "V-PHONE", "V-CONSENT", "V-RIGHT"):
        assert _item(ip, code)["required"] is True

    ooo_all = _codes(ooo)
    assert "C-LLC-CARD" in ooo_all
    assert "C-LLC-DIR" in ooo_all
    assert "C-LLC-TAX" in ooo_all
    assert "C-IP-ID" not in ooo_all
    assert "C-NP-ID" not in ooo_all
    assert _item(ooo, "C-LLC-POA")["required"] is False

    npd_all = _codes(npd)
    assert "C-NP-ID" in npd_all
    assert "C-NP-CERT" in npd_all
    assert "C-NP-BANK" in npd_all
    assert "C-NP-RECEIPT" in npd_all
    assert "C-IP-ID" not in npd_all
    assert "C-LLC-CARD" not in npd_all

    assert self_driven["self_driven"] is True
    self_req = _codes(self_driven, required_only=True)
    assert "V-RIGHT" not in self_req
    assert "V-PASSPORT" not in self_req
    assert "V-PHONE" not in self_req
    assert "C-IP-ID" in self_req
    assert "C-CONTACT" in self_req
    assert "V-LICENSE" in self_req
    assert "V-CONSENT" in self_req
    assert _item(self_driven, "V-RIGHT")["required"] is False
    assert "V-PASSPORT" not in _codes(self_driven)
    assert "V-PHONE" not in _codes(self_driven)


def test_c1_scenario_upload_consent_green_and_fixtures(client):
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    driver_id = ids["ip"]["driver_id"]
    start = _get(client, carrier_id, driver_id=driver_id)
    n = start["counter"]["n"]
    assert n > 0
    assert start["counter"]["x"] == 0
    assert start["counter"]["label"] == f"0 из {n}"
    assert start["pd_consent"] is False

    uploaded = _upload(client, carrier_id, "M-STS", filename="УЧЕБНОЕ-sts.png")
    assert uploaded.status_code == 200, uploaded.text
    body = uploaded.json()
    assert _item(body, "M-STS")["status"] == "review"
    assert body["counter"]["x"] == 0
    assert body["counter"]["label"] == f"0 из {n}"
    zero = _write_fixture(ZERO_FIXTURE, body)
    assert zero["counter"]["x"] == 0
    assert _item({"items": zero["items"]}, "M-STS")["status"] == "review"

    greened = _patch(client, carrier_id, _item(body, "M-STS")["id"], "green")
    assert greened.status_code == 200, greened.text
    after_sts = greened.json()
    assert _item(after_sts, "M-STS")["status"] == "green"
    assert after_sts["counter"]["x"] == 1
    assert after_sts["counter"]["label"] == f"1 из {n}"
    assert _item(after_sts, "M-STS")["reviewed_by"] == str(_user_id(client))

    denied = _upload(client, carrier_id, "V-PASSPORT", filename="УЧЕБНОЕ-passport.png", driver_id=driver_id)
    assert denied.status_code == 409, denied.text
    assert "соглас" in denied.json()["error"].lower()
    still = _get(client, carrier_id, driver_id=driver_id)
    assert _item(still, "V-PASSPORT")["status"] == "empty"
    assert still["counter"]["x"] == 1

    consent = client.post(
        f"/s/carriers/{carrier_id}/checklist/consent",
        headers=HEADERS,
        json={"pd_consent": True, "driver_id": driver_id},
    )
    assert consent.status_code == 200, consent.text
    assert consent.json()["pd_consent"] is True

    passport = _upload(client, carrier_id, "V-PASSPORT", filename="УЧЕБНОЕ-passport.png", driver_id=driver_id)
    assert passport.status_code == 200, passport.text
    assert _item(passport.json(), "V-PASSPORT")["status"] == "review"
    assert passport.json()["counter"]["x"] == 1

    passport_green = _patch(
        client,
        carrier_id,
        _item(passport.json(), "V-PASSPORT")["id"],
        "green",
    )
    assert passport_green.status_code == 200, passport_green.text
    assert passport_green.json()["counter"]["x"] == 2

    license_up = _upload(client, carrier_id, "V-LICENSE", filename="УЧЕБНОЕ-license.png", driver_id=driver_id)
    assert license_up.status_code == 200, license_up.text
    license_green = _patch(
        client,
        carrier_id,
        _item(license_up.json(), "V-LICENSE")["id"],
        "green",
    )
    assert license_green.status_code == 200, license_green.text
    three = license_green.json()
    assert three["counter"]["x"] == 3
    assert three["counter"]["label"] == f"3 из {n}"
    snapshot = _write_fixture(THREE_FIXTURE, three)
    assert snapshot["counter"]["label"] == f"3 из {n}"
    assert snapshot["counter"]["x"] == 3


def test_c1_self_driven_and_idempotent_seed(client):
    first = _seed(client)
    second = _seed(client)
    assert first["ip"]["carrier_id"] == second["ip"]["carrier_id"]
    assert first["self_driven"]["carrier_id"] == second["self_driven"]["carrier_id"]

    view = _get(client, first["self_driven"]["carrier_id"], driver_id=first["self_driven"]["driver_id"])
    required = _codes(view, required_only=True)
    assert "V-RIGHT" not in required
    assert "V-PASSPORT" not in required
    assert required.count("C-IP-ID") == 1

    # Повтор загрузки и повторный sync не плодят пункты.
    before = len(view["items"])
    again = _upload(client, first["self_driven"]["carrier_id"], "M-STS", filename="УЧЕБНОЕ-sts.png")
    assert again.status_code == 200, again.text
    again2 = _upload(client, first["self_driven"]["carrier_id"], "M-STS", filename="УЧЕБНОЕ-sts.png")
    assert again2.status_code == 200, again2.text
    after = _get(client, first["self_driven"]["carrier_id"], driver_id=first["self_driven"]["driver_id"])
    assert len(after["items"]) == before
    assert len([item for item in after["items"] if item["code"] == "M-STS"]) == 1
    assert _item(after, "M-STS")["status"] == "review"


def test_c1_only_human_sets_green_rejected_not_counted(client):
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    view = _upload(client, carrier_id, "M-OSAGO", filename="УЧЕБНОЕ-osago.png").json()
    item = _item(view, "M-OSAGO")
    assert item["status"] == "review"
    x_before = view["counter"]["x"]

    bot = _patch(client, carrier_id, item["id"], "green", {"kind": "bot", "id": "flash", "role": "agent"}, auth=None)
    assert bot.status_code == 403, bot.text
    leftover = _get(client, carrier_id)
    assert _item(leftover, "M-OSAGO")["status"] == "review"
    assert leftover["counter"]["x"] == x_before

    system = _patch(client, carrier_id, item["id"], "green", {"kind": "system", "id": "script", "role": "admin"}, auth=None)
    assert system.status_code == 403, system.text

    no_actor = _patch(client, carrier_id, item["id"], "green", auth=None)
    assert no_actor.status_code == 403, no_actor.text

    with client.app.state.db.tx() as conn:
        try:
            apply_system_status(conn, item["id"], "green")
            raise AssertionError("скрипт не должен ставить green")
        except ApiError as exc:
            assert exc.status == 403

    rejected = _patch(
        client,
        carrier_id,
        item["id"],
        "rejected",
        note="нечитаемо, переснимите",
    )
    assert rejected.status_code == 200, rejected.text
    assert _item(rejected.json(), "M-OSAGO")["status"] == "rejected"
    assert rejected.json()["counter"]["x"] == x_before


def test_c1_seed_helper_matches_api(client):
    with client.app.state.db.tx() as conn:
        ids = seed_c1_training(conn, "2026-12-02T12:00:00")
    assert ids["ip"]["carrier_id"]
    assert ids["ooo"]["carrier_id"]
    assert ids["self_employed"]["carrier_id"]
    assert ids["self_driven"]["driver_id"]
    view = _get(client, ids["ip"]["carrier_id"])
    assert "Тестов" in view["name"]
    assert view["kind"] == "ip"


def test_c1_training_seed_requires_flag(client, monkeypatch):
    # Выключен по умолчанию и при любом значении кроме точного «1».
    for value in (None, "", "0", "true", "yes", "on"):
        if value is None:
            monkeypatch.delenv("C1_TRAINING_ENABLED", raising=False)
        else:
            monkeypatch.setenv("C1_TRAINING_ENABLED", value)
        reply = client.post("/s/checklists/c1-training", headers=HEADERS, json={})
        assert reply.status_code == 404, (value, reply.text)
        assert "выключен" in reply.json()["error"].lower()

    monkeypatch.setenv("C1_TRAINING_ENABLED", "1")
    ok = client.post("/s/checklists/c1-training", headers=HEADERS, json={})
    assert ok.status_code == 200, ok.text
    assert ok.json()["ok"] is True
    assert ok.json()["ids"]["ip"]["carrier_id"]


def test_c1_ati_absent_mark_and_unset(client):
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    start = _get(client, carrier_id)
    x_before = start["counter"]["x"]
    n = start["counter"]["n"]
    assert start["ati_absent"] is False
    assert _item(start, "C-ATI")["status"] == "empty"
    assert _item(start, "C-ATI")["required"] is True

    bot = _ati_absent(client, carrier_id, True, actor={"kind": "bot", "id": "flash", "role": "agent"}, auth=None)
    assert bot.status_code == 403, bot.text
    leftover = _get(client, carrier_id)
    assert leftover["ati_absent"] is False
    assert _item(leftover, "C-ATI")["status"] == "empty"
    assert leftover["counter"]["x"] == x_before

    marked = _ati_absent(client, carrier_id, True)
    assert marked.status_code == 200, marked.text
    body = marked.json()
    assert body["ati_absent"] is True
    ati = _item(body, "C-ATI")
    assert ati["status"] == "green"
    assert ati["note"] == "кода ATI нет"
    assert ati["reviewed_by"] == str(_user_id(client))
    assert body["counter"]["x"] == x_before + 1
    assert body["counter"]["n"] == n
    assert body["counter"]["label"] == f"{x_before + 1} из {n}"

    cleared = _ati_absent(client, carrier_id, False)
    assert cleared.status_code == 200, cleared.text
    after = cleared.json()
    assert after["ati_absent"] is False
    assert _item(after, "C-ATI")["status"] == "empty"
    assert after["counter"]["x"] == x_before


def test_c1_bot_secret_cannot_pose_as_human(client):
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    body = _upload(client, carrier_id, "M-OSAGO", filename="УЧЕБНОЕ-osago.png").json()
    item = _item(body, "M-OSAGO")
    reply = _patch(
        client,
        carrier_id,
        item["id"],
        "green",
        actor={"kind": "human", "id": "test-dispatcher", "role": "dispatcher"},
        auth=None,
    )
    assert reply.status_code == 403, reply.text
    leftover = _get(client, carrier_id)
    assert _item(leftover, "M-OSAGO")["status"] == "review"
    assert _item(leftover, "M-OSAGO")["reviewed_by"] == ""


def test_c1_authenticated_human_sets_green_with_user_id(client):
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    body = _upload(client, carrier_id, "M-STS", filename="УЧЕБНОЕ-sts.png").json()
    uid = str(_user_id(client))
    greened = _patch(client, carrier_id, _item(body, "M-STS")["id"], "green")
    assert greened.status_code == 200, greened.text
    item = _item(greened.json(), "M-STS")
    assert item["status"] == "green"
    assert item["reviewed_by"] == uid


def test_c1_ati_absent_bot_forbidden(client):
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    reply = _ati_absent(
        client,
        carrier_id,
        True,
        actor={"kind": "human", "id": "test-dispatcher", "role": "dispatcher"},
        auth=None,
    )
    assert reply.status_code == 403, reply.text
    view = _get(client, carrier_id)
    assert view["ati_absent"] is False
    assert _item(view, "C-ATI")["status"] == "empty"


def test_c1_api_requires_real_human_user(client):
    """Нет входа — 401; секрет шлюза на /api — 403; неверный пароль — 401; operator — 403."""
    _add_user(client, "testoper", "operator", "test-operator-password")
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    item = _item(_get(client, carrier_id), "M-STS")
    patch_url = f"/api/carriers/{carrier_id}/checklist/items/{item['id']}"
    ati_url = f"/api/carriers/{carrier_id}/checklist/ati-absent"

    # Ни человека, ни секрета.
    assert client.patch(patch_url, json={"status": "green"}).status_code == 401
    assert client.post(ati_url, json={"ati_absent": True}).status_code == 401

    # Секрет шлюза на /api не заменяет вход человека, даже с kind=human в теле.
    fake = {"kind": "human", "id": "test-dispatcher", "role": "dispatcher"}
    assert client.patch(patch_url, headers=HEADERS, json={"status": "green", "actor": fake}).status_code == 403
    assert client.post(ati_url, headers=HEADERS, json={"ati_absent": True, "actor": fake}).status_code == 403

    # Неверный пароль.
    assert client.patch(patch_url, auth=(DISP_LOGIN, "wrong-password"), json={"status": "green"}).status_code == 401
    assert client.post(ati_url, auth=(DISP_LOGIN, "wrong-password"), json={"ati_absent": True}).status_code == 401

    # Роль operator.
    oper = ("testoper", "test-operator-password")
    assert client.patch(patch_url, auth=oper, json={"status": "green"}).status_code == 403
    assert client.post(ati_url, auth=oper, json={"ati_absent": True}).status_code == 403

    unchanged = _get(client, carrier_id)
    assert _item(unchanged, "M-STS")["status"] == "empty"
    assert unchanged["ati_absent"] is False


def test_c1_service_gateway_rejects_manual_statuses(client):
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    item = _item(_get(client, carrier_id), "M-STS")
    fake = {"kind": "human", "id": "test-dispatcher", "role": "dispatcher"}
    for status in ("green", "rejected"):
        reply = client.patch(
            f"/s/carriers/{carrier_id}/checklist/items/{item['id']}",
            headers=HEADERS,
            json={"status": status, "actor": fake, "note": "нечитаемо"},
            auth=DISP_AUTH,
        )
        # Даже с верным Basic человека маршрут /s/* ручные статусы не принимает.
        assert reply.status_code == 403, (status, reply.text)
    ati = client.post(
        f"/s/carriers/{carrier_id}/checklist/ati-absent",
        headers=HEADERS,
        json={"ati_absent": True, "actor": fake},
        auth=DISP_AUTH,
    )
    assert ati.status_code == 403, ati.text
    unchanged = _get(client, carrier_id)
    assert _item(unchanged, "M-STS")["status"] == "empty"
    assert _item(unchanged, "M-STS")["reviewed_by"] == ""
    assert unchanged["ati_absent"] is False

    for status in ("received", "review"):
        reply = client.patch(
            f"/s/carriers/{carrier_id}/checklist/items/{item['id']}",
            headers=HEADERS,
            json={"status": status, "source": "service"},
        )
        assert reply.status_code == 200, (status, reply.text)
        assert _item(reply.json(), "M-STS")["status"] == status


def test_c1_human_api_requires_json_and_same_origin(client):
    ids = _seed(client)
    carrier_id = ids["ip"]["carrier_id"]
    item = _item(_get(client, carrier_id), "M-STS")
    requests = (
        ("patch", f"/api/carriers/{carrier_id}/checklist/items/{item['id']}", {"status": "green"}),
        ("post", f"/api/carriers/{carrier_id}/checklist/ati-absent", {"ati_absent": True}),
    )
    for method, url, body in requests:
        send = client.patch if method == "patch" else client.post
        for media in ("text/plain", "application/json-patch+json"):
            bad = send(url, auth=DISP_AUTH, content=b"{}", headers={"Content-Type": media})
            assert bad.status_code == 415, (media, bad.text)
        evil = send(url, auth=DISP_AUTH, json=body, headers={"Origin": "https://evil.example"})
        assert evil.status_code == 403, evil.text
        cross = send(url, auth=DISP_AUTH, json=body, headers={"Sec-Fetch-Site": "cross-site"})
        assert cross.status_code == 403, cross.text
        bad_token = send(
            url, auth=DISP_AUTH, json=body, cookies={"delo_csrf": "a"}, headers={"X-CSRF-Token": "b"}
        )
        assert bad_token.status_code == 403, bad_token.text
        good = send(url, auth=DISP_AUTH, json=body, headers={"Origin": "http://testserver"})
        assert good.status_code == 200, good.text
    final = _get(client, carrier_id)
    assert _item(final, "M-STS")["status"] == "green"
    assert final["ati_absent"] is True


def test_c1_actor_ignores_request_body(client):
    """parse_actor/actor_from_user: kind/role/id из тела не читаются."""
    from app.checklist import actor_from_user, parse_actor

    user = {"id": 7, "login": "testdisp", "role_code": "dispatcher"}
    forged = {"actor": {"kind": "human", "id": "admin", "role": "admin"}}
    assert parse_actor(forged, user) == actor_from_user(user)
    assert parse_actor(forged, user)["id"] == "7"
    assert parse_actor(forged, user)["role"] == "dispatcher"
    assert parse_actor(forged, None) is None
    assert actor_from_user({"login": "x", "role_code": "admin"}) is None


def test_c1_basic_mode_dispatcher_sets_green_and_rejects_bad_origin(env, monkeypatch):
    """AUTH_MODE=basic: диспетчер с Basic, своим Origin и JSON ставит green; чужой Origin — 403."""
    monkeypatch.setenv("AUTH_MODE", "basic")
    monkeypatch.setenv("DELO_USER_SERGEY_PASSWORD", "test-admin-password-1")
    monkeypatch.setenv("C1_TRAINING_ENABLED", "1")
    from app.main import create_app

    basic = TestClient(create_app())
    moment = "2026-12-03T07:00:00"
    digest = hash_password(DISP_PASSWORD)
    with basic.app.state.db.tx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO roles (code, label) VALUES ('admin', 'Админ'), ('dispatcher', 'Диспетчер'), ('operator', 'Оператор')"
        )
        row = conn.execute("SELECT id FROM users WHERE login = ?", (DISP_LOGIN,)).fetchone()
        if row:
            conn.execute(
                "UPDATE users SET role_code = 'dispatcher', password_hash = ?, active = 1 WHERE login = ?",
                (digest, DISP_LOGIN),
            )
        else:
            conn.execute(
                """INSERT INTO users (login, display_name, role_code, password_hash, active, created_at)
                   VALUES (?, 'Учебный диспетчер', 'dispatcher', ?, 1, ?)""",
                (DISP_LOGIN, digest, moment),
            )
    ids = _seed(basic)
    carrier_id = ids["ip"]["carrier_id"]
    body = _upload(basic, carrier_id, "M-STS", filename="УЧЕБНОЕ-sts.png").json()
    item = _item(body, "M-STS")
    assert item["status"] == "review"
    uid = str(_user_id(basic, DISP_LOGIN))
    url = f"/api/carriers/{carrier_id}/checklist/items/{item['id']}"

    denied = basic.patch(
        url,
        auth=DISP_AUTH,
        json={"status": "green"},
        headers={"Origin": "https://evil.example"},
    )
    assert denied.status_code == 403, denied.text
    leftover = _get(basic, carrier_id)
    assert _item(leftover, "M-STS")["status"] == "review"
    assert _item(leftover, "M-STS")["reviewed_by"] == ""

    greened = basic.patch(
        url,
        auth=DISP_AUTH,
        json={"status": "green"},
        headers={"Origin": "http://testserver"},
    )
    assert greened.status_code == 200, greened.text
    saved = _item(greened.json(), "M-STS")
    assert saved["status"] == "green"
    assert saved["reviewed_by"] == uid
    assert saved["reviewed_by"] != DISP_LOGIN

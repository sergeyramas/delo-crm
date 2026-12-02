"""N1-3: индивидуальное согласие на ПДн, старый маршрут паспорта и обратимая миграция.

Проверяются критерии BLOCKER 2 + A3 + ADR-E §2.4:
1. Согласие водителя открывает только его паспорт; согласие перевозчика — только его
   собственный паспорт (наёмных водителей не открывает). apply_to_driver запрещён.
2. «Сам за рулём» (user_is_carrier=1): согласие физлица открывает его паспорт
   (C-IP-ID), но не паспорт другого наёмного водителя.
3. Старый маршрут загрузки паспорта (/s/.../files, POST /carriers/{id}/files):
   без действующего согласия — 403 и ни файла на диске, ни строки fleet_files;
   после needs_reconfirm / revoked — и загрузка, и скачивание закрыты даже админу.
4. Миграция унаследованных согласий (training_only): наёмные → needs_reconfirm,
   self_driven сохраняется, боевые не трогаются; без PD_CONSENT_BLANK_APPROVED=1
   боевой прогон — ApiError(403); повтор идемпотентен; rollback возвращает прежние
   consent / consent_status / consent_at и чистит снимок batch_id.

Данные вымышленные: учебные ИП, телефоны и PNG-заглушки. Реальных ПДн нет.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.carriers import (
    create_carrier,
    create_driver,
    create_vehicle,
    update_carrier,
    update_driver,
)
from app.checklist import (
    MSG_PASSPORT_BLANK_NOT_APPROVED,
    TRAINING_PNG,
    migrate_legacy_consents_to_reconfirm,
    rollback_legacy_consents_migration,
    seed_c1_training,
)
from app.config import Settings
from app.db import Database
from app.logic import ApiError

from tests.conftest import SECRET

ROOT = Path(__file__).resolve().parent.parent

HEADERS = {"X-Inbound-Secret": SECRET}
MOMENT = "2026-12-02T12:00:00"
MIGRATED_AT = "2026-12-02T13:00:00"
ADMIN = "sergey"
ADMIN_PASSWORD = "test-admin-password-1"
CARRIER_PHONE = "+7 900 000-11-00"


@pytest.fixture()
def client(env, monkeypatch):
    # Нужен живой человек (Basic) для человеческих /api/* и экранов, и секрет для /s/*.
    monkeypatch.setenv("AUTH_MODE", "basic")
    monkeypatch.setenv("DELO_USER_SERGEY_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setenv("DELO_USER_SERGEY_ROLE", "admin")
    # Боевой прогон миграции по умолчанию запрещён.
    monkeypatch.delenv("PD_CONSENT_BLANK_APPROVED", raising=False)
    from app.main import create_app

    return TestClient(create_app())


# ---------------------------------------------------------------------------
# Помощники. Никаких реальных ПДн: телефоны и ФИО вымышленные.
# ---------------------------------------------------------------------------


def _db(client):
    return client.app.state.db


def _new_carrier(
    client,
    *,
    name: str,
    inn: str,
    ogrn: str,
    phone: str = CARRIER_PHONE,
    note: str = "",
    kind: str = "ip",
) -> int:
    with _db(client).tx() as conn:
        detail = create_carrier(
            conn,
            {
                "name": name,
                "kind": kind,
                "inn": inn,
                "ogrn": ogrn,
                "phone": phone,
                "email": "",
                "note": note,
            },
            MOMENT,
        )
        # Учебные карточки (ИНН 000000…) помечаются серверным признаком is_training отдельно:
        # create_carrier его не принимает, флаг ставит только сид. В тестах синтетические сканы
        # принимаются лишь на такой карточке — выставляем флаг напрямую в БД.
        if inn.startswith("000000"):
            conn.execute("UPDATE carriers SET is_training = 1 WHERE id = ?", (detail["id"],))
    return int(detail["id"])


def _add_vehicle(client, carrier_id: int, plate: str, vin: str) -> int:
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
                "vin": vin,
                "sts_series": "00 00",
                "sts_number": "000001",
            },
            MOMENT,
        )
    return int(saved["id"])


def _add_driver(client, carrier_id: int, name: str, phone: str, *, self_driven: bool = False) -> int:
    with _db(client).tx() as conn:
        saved = create_driver(
            conn,
            carrier_id,
            {
                "name": name,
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


def _set_driver_consent(client, driver_id: int, *, consent: int, status: str, at: str = "") -> None:
    """Прямая запись состояния согласия (унаследованное / отозванное / needs_reconfirm)."""
    with _db(client).tx() as conn:
        conn.execute(
            "UPDATE drivers SET consent = ?, consent_status = ?, consent_at = ?, updated_at = ? WHERE id = ?",
            (consent, status, at, MOMENT, driver_id),
        )


def _driver_row(client, driver_id: int) -> dict:
    return _db(client).one("SELECT * FROM drivers WHERE id = ?", (driver_id,))


def _carrier_row(client, carrier_id: int) -> dict:
    return _db(client).one("SELECT * FROM carriers WHERE id = ?", (carrier_id,))


def _consent(client, carrier_id: int, **payload):
    return client.post(
        f"/s/carriers/{carrier_id}/checklist/consent",
        headers=HEADERS,
        json=payload,
    )


def _upload_item(client, carrier_id: int, code: str, *, driver_id: int | None = None, vehicle_id: int | None = None):
    data: dict[str, str] = {}
    if driver_id is not None:
        data["driver_id"] = str(driver_id)
    if vehicle_id is not None:
        data["vehicle_id"] = str(vehicle_id)
    return client.post(
        f"/s/carriers/{carrier_id}/checklist/items/{code}/file",
        headers=HEADERS,
        data=data,
        files={"file": ("УЧЕБНОЕ.png", TRAINING_PNG, "image/png")},
    )


def _legacy_service_upload(client, carrier_id: int, kind: str, *, driver_id: int | None = None):
    data: dict[str, str] = {"kind": kind}
    if driver_id is not None:
        data["driver_id"] = str(driver_id)
    return client.post(
        f"/s/carriers/{carrier_id}/files",
        headers=HEADERS,
        data=data,
        files={"file": ("УЧЕБНОЕ.png", TRAINING_PNG, "image/png")},
    )


def _csrf(client) -> str:
    client.get("/health")
    return client.cookies.get("delo_csrf")


def _human_upload(client, carrier_id: int, kind: str, *, driver_id: int | None = None):
    data: dict[str, str] = {"csrf": _csrf(client), "kind": kind}
    if driver_id is not None:
        data["driver_id"] = str(driver_id)
    return client.post(
        f"/carriers/{carrier_id}/files",
        auth=(ADMIN, ADMIN_PASSWORD),
        data=data,
        files={"file": ("УЧЕБНОЕ.png", TRAINING_PNG, "image/png")},
        follow_redirects=False,
    )


def _files_on_disk(client) -> list:
    files_dir = _db(client).data_dir / "files"
    return sorted(path for path in files_dir.rglob("*") if path.is_file())


def _fleet_file_rows(client, owner_kind: str, owner_id: int) -> list[dict]:
    return _db(client).q(
        "SELECT * FROM fleet_files WHERE owner_kind = ? AND owner_id = ? ORDER BY id",
        (owner_kind, owner_id),
    )


def _admin_get(client, url: str):
    return client.get(url, auth=(ADMIN, ADMIN_PASSWORD))


def _set_carrier_consent(client, carrier_id: int, *, consent: int, status: str, at: str = "") -> None:
    with _db(client).tx() as conn:
        conn.execute(
            """UPDATE carriers
               SET pd_consent = ?, pd_consent_status = ?, pd_consent_at = ?, updated_at = ?
               WHERE id = ?""",
            (consent, status, at, MOMENT, carrier_id),
        )


def _party_scan_upload(client, party_id: int, kind: str):
    token = _csrf(client)
    return client.post(
        f"/parties/{party_id}/scans",
        auth=(ADMIN, ADMIN_PASSWORD),
        data={"csrf": token, "kind": kind},
        files={"file": ("УЧЕБНОЕ.png", TRAINING_PNG, "image/png")},
        follow_redirects=False,
    )


def _inbound_package(client, text: str = "учебная заявка N1-3") -> dict:
    reply = client.post(
        "/s/inbound/doc",
        headers=HEADERS,
        json={
            "source": "manual",
            "text": text,
            "driver_name": "Тестов Партия Водитель",
            "plate": "У 001 УУ 77",
            "vehicle": "тент",
        },
    )
    assert reply.status_code == 200, reply.text
    return reply.json()


def _assign(client, package_id: int, carrier_id: int, vehicle_id: int, driver_id: int):
    reply = client.post(
        f"/s/packages/{package_id}/assign",
        headers=HEADERS,
        json={"carrier_id": carrier_id, "vehicle_id": vehicle_id, "driver_id": driver_id},
    )
    assert reply.status_code == 200, reply.text
    return reply


def _driver_party_id(client) -> int:
    row = _db(client).one("SELECT id FROM parties WHERE kind = 'driver' ORDER BY id DESC LIMIT 1")
    assert row is not None
    return int(row["id"])


def _run_cli(*args: str, approved: bool = False) -> tuple[subprocess.CompletedProcess, dict]:
    env = os.environ.copy()
    if approved:
        env["PD_CONSENT_BLANK_APPROVED"] = "1"
    else:
        env.pop("PD_CONSENT_BLANK_APPROVED", None)
    result = subprocess.run(
        [sys.executable, "tools/migrate_legacy_consents.py", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(result.stdout) if result.stdout.strip() else {}
    return result, payload


# ---------------------------------------------------------------------------
# 1. Изоляция индивидуального согласия
# ---------------------------------------------------------------------------


def test_driver_consent_opens_only_its_own_passport(client):
    carrier_id = _new_carrier(
        client, name="ИП Согласие Тест", inn="000000000101", ogrn="000000000000101"
    )
    driver_a = _add_driver(client, carrier_id, "Тестов Водитель Альфа", "+7 900 000-21-01")
    driver_b = _add_driver(client, carrier_id, "Тестов Водитель Бета", "+7 900 000-21-02")
    _set_driver_consent(client, driver_a, consent=0, status="none")
    _set_driver_consent(client, driver_b, consent=0, status="none")

    # До согласия закрыты и паспорт водителя, и паспорт перевозчика.
    assert _upload_item(client, carrier_id, "V-PASSPORT", driver_id=driver_a).status_code == 409
    assert _upload_item(client, carrier_id, "C-IP-ID").status_code == 409

    granted = _consent(client, carrier_id, pd_consent=True, driver_id=driver_a)
    assert granted.status_code == 200, granted.text
    assert _driver_row(client, driver_a)["consent"] == 1
    assert _driver_row(client, driver_a)["consent_status"] == "confirmed"
    # Согласие A не задело ни B, ни перевозчика.
    assert _driver_row(client, driver_b)["consent"] == 0
    assert _carrier_row(client, carrier_id)["pd_consent"] == 0

    accepted = _upload_item(client, carrier_id, "V-PASSPORT", driver_id=driver_a)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["item"]["file_id"]

    # Наёмный водитель Б того же перевозчика — 409.
    denied_b = _upload_item(client, carrier_id, "V-PASSPORT", driver_id=driver_b)
    assert denied_b.status_code == 409, denied_b.text
    # Паспорт самого перевозчика согласием наёмного водителя не открывается — 409.
    denied_carrier = _upload_item(client, carrier_id, "C-IP-ID")
    assert denied_carrier.status_code == 409, denied_carrier.text

    # Старый маршрут: A — можно, B — 403, файл B не появился.
    allowed = _legacy_service_upload(client, carrier_id, "passport", driver_id=driver_a)
    assert allowed.status_code == 200, allowed.text
    disk_after_a = _files_on_disk(client)
    rows_b = _fleet_file_rows(client, "driver", driver_b)

    denied = _legacy_service_upload(client, carrier_id, "passport", driver_id=driver_b)
    assert denied.status_code == 403, denied.text
    human_denied = _human_upload(client, carrier_id, "passport", driver_id=driver_b)
    assert human_denied.status_code == 403, human_denied.text

    assert _fleet_file_rows(client, "driver", driver_b) == rows_b
    assert _files_on_disk(client) == disk_after_a


def test_hired_driver_consent_does_not_open_carrier_npd_passport(client):
    """C-NP-ID самозанятого так же закрыт согласием наёмного водителя, как и C-IP-ID."""
    carrier_id = _new_carrier(
        client,
        name="Самозанятый Согласие Тест",
        inn="000000000107",
        ogrn="",
        kind="self_employed",
    )
    hired = _add_driver(client, carrier_id, "Тестов Наёмный У НПД", "+7 900 000-21-05")
    _set_driver_consent(client, hired, consent=0, status="none")

    assert _upload_item(client, carrier_id, "C-NP-ID").status_code == 409
    assert _consent(client, carrier_id, pd_consent=True, driver_id=hired).status_code == 200
    # Согласие наёмного водителя не открывает паспорт самозанятого-перевозчика.
    assert _upload_item(client, carrier_id, "C-NP-ID").status_code == 409


def test_carrier_consent_does_not_open_hired_driver_passport(client):
    carrier_id = _new_carrier(
        client, name="ИП Перевозчик Тест", inn="000000000102", ogrn="000000000000102"
    )
    hired = _add_driver(client, carrier_id, "Тестов Наёмный", "+7 900 000-21-11")
    _set_driver_consent(client, hired, consent=0, status="none")

    granted = _consent(client, carrier_id, pd_consent=True)
    assert granted.status_code == 200, granted.text
    carrier = _carrier_row(client, carrier_id)
    assert carrier["pd_consent"] == 1
    assert carrier["pd_consent_status"] == "confirmed"
    # Наёмного водителя согласие перевозчика не трогает.
    assert _driver_row(client, hired)["consent"] == 0
    assert _driver_row(client, hired)["consent_status"] == "none"

    assert _upload_item(client, carrier_id, "C-IP-ID").status_code == 200
    denied = _upload_item(client, carrier_id, "V-PASSPORT", driver_id=hired)
    assert denied.status_code == 409, denied.text

    disk_before = _files_on_disk(client)
    rows_before = _fleet_file_rows(client, "driver", hired)
    assert _legacy_service_upload(client, carrier_id, "passport", driver_id=hired).status_code == 403
    assert _human_upload(client, carrier_id, "passport", driver_id=hired).status_code == 403
    assert _fleet_file_rows(client, "driver", hired) == rows_before
    assert _files_on_disk(client) == disk_before


def test_apply_to_driver_is_forbidden_and_changes_nothing(client):
    carrier_id = _new_carrier(
        client, name="ИП Массовое Тест", inn="000000000103", ogrn="000000000000103"
    )
    hired = _add_driver(client, carrier_id, "Тестов Массовый", "+7 900 000-21-21")
    _set_driver_consent(client, hired, consent=0, status="none")

    payloads = (
        {"pd_consent": True, "apply_to_driver": True},
        {"pd_consent": True, "apply_to_driver": True, "driver_id": hired},
        # Ключ запрещён даже со значением False: массовое распространение не включаем.
        {"pd_consent": True, "apply_to_driver": False},
    )
    for payload in payloads:
        reply = _consent(client, carrier_id, **payload)
        assert reply.status_code == 422, (payload, reply.text)

    carrier = _carrier_row(client, carrier_id)
    assert carrier["pd_consent"] == 0
    assert carrier["pd_consent_status"] == "none"
    driver = _driver_row(client, hired)
    assert driver["consent"] == 0
    assert driver["consent_status"] == "none"


# ---------------------------------------------------------------------------
# 2. «Сам за рулём»
# ---------------------------------------------------------------------------


def test_self_driven_consent_opens_own_passport_not_hired_driver(client):
    carrier_id = _new_carrier(
        client, name="ИП Сам За Рулём", inn="000000000104", ogrn="000000000000104"
    )
    self_driver = _add_driver(
        client, carrier_id, "Тестов Сам За Рулём", "+7 900 000-21-31", self_driven=True
    )
    hired = _add_driver(client, carrier_id, "Тестов Наёмный Рядом", "+7 900 000-21-32")
    _set_driver_consent(client, self_driver, consent=0, status="none")
    _set_driver_consent(client, hired, consent=0, status="none")

    # До согласия паспорт физлица закрыт.
    assert _upload_item(client, carrier_id, "C-IP-ID").status_code == 409

    granted = _consent(client, carrier_id, pd_consent=True, driver_id=self_driver)
    assert granted.status_code == 200, granted.text
    # Водитель и перевозчик — одно физлицо: выставляются оба флага.
    assert _driver_row(client, self_driver)["consent"] == 1
    assert _carrier_row(client, carrier_id)["pd_consent"] == 1

    # Свой паспорт (паспорт перевозчика) открыт.
    assert _upload_item(client, carrier_id, "C-IP-ID").status_code == 200
    # Паспорт другого наёмного водителя — закрыт.
    denied = _upload_item(client, carrier_id, "V-PASSPORT", driver_id=hired)
    assert denied.status_code == 409, denied.text
    assert _legacy_service_upload(client, carrier_id, "passport", driver_id=hired).status_code == 403
    assert _human_upload(client, carrier_id, "passport", driver_id=hired).status_code == 403


# ---------------------------------------------------------------------------
# 3. Старый маршрут загрузки паспорта
# ---------------------------------------------------------------------------


def test_legacy_passport_upload_requires_consent_and_saves_after(client):
    carrier_id = _new_carrier(
        client, name="ИП Старый Маршрут", inn="000000000105", ogrn="000000000000105"
    )
    driver_id = _add_driver(client, carrier_id, "Тестов Старый Путь", "+7 900 000-21-41")
    _set_driver_consent(client, driver_id, consent=0, status="none")

    disk_before = _files_on_disk(client)
    rows_before = _fleet_file_rows(client, "driver", driver_id)

    # Без согласия: сервисный и человеческий маршрут — 403, файла нет нигде.
    assert _legacy_service_upload(client, carrier_id, "passport", driver_id=driver_id).status_code == 403
    assert _human_upload(client, carrier_id, "passport", driver_id=driver_id).status_code == 403
    assert _fleet_file_rows(client, "driver", driver_id) == rows_before
    assert _files_on_disk(client) == disk_before

    # После согласия именно этого водителя — загрузка проходит.
    assert _consent(client, carrier_id, pd_consent=True, driver_id=driver_id).status_code == 200

    saved = _legacy_service_upload(client, carrier_id, "passport", driver_id=driver_id)
    assert saved.status_code == 200, saved.text
    assert saved.json()["file_kind"] == "passport"
    rows = _fleet_file_rows(client, "driver", driver_id)
    assert len(rows) == 1
    assert rows[0]["file_kind"] == "passport"
    on_disk = _files_on_disk(client)
    assert len(on_disk) == len(disk_before) + 1

    # Человеческий маршрут после согласия: redirect note=saved, файл заменяется.
    human = _human_upload(client, carrier_id, "passport", driver_id=driver_id)
    assert human.status_code == 303, human.text
    assert "note=saved" in (human.headers.get("location") or "")
    rows_after = _fleet_file_rows(client, "driver", driver_id)
    assert len(rows_after) == 1
    assert rows_after[0]["file_kind"] == "passport"


def test_passport_upload_and_download_closed_when_consent_inactive(client):
    carrier_id = _new_carrier(
        client, name="ИП Отзыв Тест", inn="000000000106", ogrn="000000000000106"
    )
    driver_id = _add_driver(client, carrier_id, "Тестов Отзыв", "+7 900 000-21-51")
    _set_driver_consent(client, driver_id, consent=0, status="none")

    assert _consent(client, carrier_id, pd_consent=True, driver_id=driver_id).status_code == 200
    uploaded = _upload_item(client, carrier_id, "V-PASSPORT", driver_id=driver_id)
    assert uploaded.status_code == 200, uploaded.text
    file_id = uploaded.json()["item"]["file_id"]
    assert file_id

    fleet_url = f"/fleet-files/{file_id}"
    api_url = f"/api/carriers/{carrier_id}/checklist/files/{file_id}"

    # Действующее согласие — скачивание открыто (контроль).
    assert _admin_get(client, fleet_url).status_code == 200
    assert _admin_get(client, api_url).status_code == 200

    for status in ("needs_reconfirm", "revoked"):
        # У migrated/revoked согласия флаг снят, статус неактивен.
        _set_driver_consent(client, driver_id, consent=0, status=status)
        assert _upload_item(client, carrier_id, "V-PASSPORT", driver_id=driver_id).status_code == 409
        assert _legacy_service_upload(client, carrier_id, "passport", driver_id=driver_id).status_code == 403
        assert _human_upload(client, carrier_id, "passport", driver_id=driver_id).status_code == 403
        # Скачивание ранее загруженного паспорта закрыто даже под admin.
        assert _admin_get(client, fleet_url).status_code == 403, status
        assert _admin_get(client, api_url).status_code == 403, status

    # Повторное подтверждение возвращает доступ (состояние обратимо).
    assert _consent(client, carrier_id, pd_consent=True, driver_id=driver_id).status_code == 200
    assert _admin_get(client, fleet_url).status_code == 200
    assert _admin_get(client, api_url).status_code == 200


# ---------------------------------------------------------------------------
# 4. Обратимая миграция унаследованных согласий (A3)
# ---------------------------------------------------------------------------


def _legacy_driver(client, carrier_id: int, name: str, phone: str, *, self_driven: bool = False) -> int:
    """Водитель с унаследованным личным согласием: consent=1, consent_status='none'."""
    driver_id = _add_driver(client, carrier_id, name, phone, self_driven=self_driven)
    _set_driver_consent(client, driver_id, consent=1, status="none", at=MOMENT)
    return driver_id


def test_migration_training_only_migrates_hired_and_preserves_self_driven(client):
    db = _db(client)
    training_carrier = _new_carrier(
        client, name="ИП Учебный Наёмный", inn="000000000201", ogrn="000000000000201"
    )
    hired = _legacy_driver(client, training_carrier, "Учебный Наёмный", "+7 900 000-31-01")
    self_driver = _legacy_driver(
        client, training_carrier, "Учебный Сам За Рулём", "+7 900 000-31-02", self_driven=True
    )

    combat_carrier = _new_carrier(
        client,
        name="ИП Боевой Данные",
        inn="7701234567",
        ogrn="770123456789012",
        phone="+7 900 000-31-03",
    )
    combat_driver = _legacy_driver(client, combat_carrier, "Боевой Наёмный", "+7 900 000-31-04")

    # Паспорт наёмного учебного водителя загружен до миграции (согласие ещё действует).
    uploaded = _upload_item(client, training_carrier, "V-PASSPORT", driver_id=hired)
    assert uploaded.status_code == 200, uploaded.text
    file_id = uploaded.json()["item"]["file_id"]
    assert _admin_get(client, f"/fleet-files/{file_id}").status_code == 200

    with db.tx() as conn:
        result = migrate_legacy_consents_to_reconfirm(conn, moment=MIGRATED_AT)

    assert result["migrated_drivers"] == [hired]
    assert result["preserved_self_driven"] == [self_driver]
    assert result["batch_id"]

    migrated_row = _driver_row(client, hired)
    assert migrated_row["consent"] == 0
    assert migrated_row["consent_status"] == "needs_reconfirm"

    # self_driven не сброшен: его личное согласие остаётся активным.
    self_row = _driver_row(client, self_driver)
    assert self_row["consent"] == 1
    assert self_row["consent_status"] == "none"

    # Боевой (неучебный) перевозчик при training_only=True не тронут.
    combat_row = _driver_row(client, combat_driver)
    assert combat_row["consent"] == 1
    assert combat_row["consent_status"] == "none"

    # Чтение паспорта наёмного учебного водителя теперь закрыто даже админу.
    assert _admin_get(client, f"/fleet-files/{file_id}").status_code == 403
    assert _admin_get(
        client, f"/api/carriers/{training_carrier}/checklist/files/{file_id}"
    ).status_code == 403

    # Собственный паспорт self_driven остаётся доступен: C-IP-ID принимается.
    assert _upload_item(client, training_carrier, "C-IP-ID").status_code == 200


def test_migration_combat_run_blocked_without_env_approval(client, monkeypatch):
    db = _db(client)
    with pytest.raises(ApiError) as info:
        with db.tx() as conn:
            migrate_legacy_consents_to_reconfirm(conn, training_only=False)
    assert info.value.status == 403

    # С явным утверждением бланка боевой прогон разрешён и обрабатывает наёмного.
    carrier_id = _new_carrier(
        client,
        name="ИП Боевой Прогон",
        inn="7707654321",
        ogrn="770765432109876",
        phone="+7 900 000-31-05",
    )
    hired = _legacy_driver(client, carrier_id, "Боевой Прогон Наёмный", "+7 900 000-31-06")
    monkeypatch.setenv("PD_CONSENT_BLANK_APPROVED", "1")
    with db.tx() as conn:
        result = migrate_legacy_consents_to_reconfirm(conn, training_only=False, moment=MIGRATED_AT)
    assert hired in result["migrated_drivers"]


def test_migration_is_idempotent(client):
    db = _db(client)
    carrier_id = _new_carrier(
        client, name="ИП Идемпотент", inn="000000000202", ogrn="000000000000202"
    )
    hired = _legacy_driver(client, carrier_id, "Идемпотент Наёмный", "+7 900 000-31-11")
    self_driver = _legacy_driver(
        client, carrier_id, "Идемпотент Сам", "+7 900 000-31-12", self_driven=True
    )

    with db.tx() as conn:
        first = migrate_legacy_consents_to_reconfirm(conn, batch_id="idem-batch", moment=MIGRATED_AT)
    assert first["migrated_drivers"] == [hired]
    assert first["preserved_self_driven"] == [self_driver]

    with db.tx() as conn:
        second = migrate_legacy_consents_to_reconfirm(conn, moment=MIGRATED_AT)
    assert second["migrated_drivers"] == []
    assert second["preserved_self_driven"] == [self_driver]
    assert second["batch_id"] != "idem-batch"

    # Снимок первой партии не задвоился.
    count = db.one(
        "SELECT COUNT(*) AS n FROM consent_migration_backup WHERE batch_id = ?",
        ("idem-batch",),
    )["n"]
    assert count == 1


def test_migration_rollback_restores_and_clears_backup(client):
    db = _db(client)
    carrier_id = _new_carrier(
        client, name="ИП Откат Тест", inn="000000000203", ogrn="000000000000203"
    )
    hired = _legacy_driver(client, carrier_id, "Откат Наёмный", "+7 900 000-31-21")

    before = _driver_row(client, hired)
    assert before["consent"] == 1
    assert before["consent_status"] == "none"
    assert before["consent_at"] == MOMENT

    with db.tx() as conn:
        migrated = migrate_legacy_consents_to_reconfirm(conn, batch_id="rollback-batch", moment=MIGRATED_AT)
    assert migrated["migrated_drivers"] == [hired]
    changed = _driver_row(client, hired)
    assert changed["consent"] == 0
    assert changed["consent_status"] == "needs_reconfirm"
    assert db.one(
        "SELECT COUNT(*) AS n FROM consent_migration_backup WHERE batch_id = ?",
        ("rollback-batch",),
    )["n"] == 1

    with db.tx() as conn:
        restored = rollback_legacy_consents_migration(conn, "rollback-batch", moment=MIGRATED_AT)
    assert restored["batch_id"] == "rollback-batch"
    assert restored["restored_drivers"] == [hired]
    assert restored["restored_carriers"] == []
    assert restored["skipped"] == []

    after = _driver_row(client, hired)
    assert after["consent"] == 1
    assert after["consent_status"] == "none"
    assert after["consent_at"] == MOMENT

    # Снимок этого batch_id удалён полностью.
    assert db.one(
        "SELECT COUNT(*) AS n FROM consent_migration_backup WHERE batch_id = ?",
        ("rollback-batch",),
    )["n"] == 0


def test_migration_rollback_skips_reconfirmed_consent(client):
    """Если после миграции человек подтвердил согласие заново, откат его не затирает."""
    db = _db(client)
    carrier_id = _new_carrier(
        client, name="ИП Откат Новый", inn="000000000204", ogrn="000000000000204"
    )
    hired = _legacy_driver(client, carrier_id, "Откат Новый Наёмный", "+7 900 000-31-31")

    with db.tx() as conn:
        migrate_legacy_consents_to_reconfirm(conn, batch_id="skip-batch", moment=MIGRATED_AT)
    # Человек заново подтвердил согласие.
    assert _consent(client, carrier_id, pd_consent=True, driver_id=hired).status_code == 200
    assert _driver_row(client, hired)["consent_status"] == "confirmed"

    with db.tx() as conn:
        result = rollback_legacy_consents_migration(conn, "skip-batch", moment=MIGRATED_AT)
    assert result["restored_drivers"] == []
    assert result["skipped"] == [{"entity_type": "driver", "entity_id": hired}]
    # Новое согласие не затёрто, снимок batch всё равно очищен.
    fresh = _driver_row(client, hired)
    assert fresh["consent"] == 1
    assert fresh["consent_status"] == "confirmed"
    assert db.one(
        "SELECT COUNT(*) AS n FROM consent_migration_backup WHERE batch_id = ?",
        ("skip-batch",),
    )["n"] == 0


# ---------------------------------------------------------------------------
# Схема: колонки отзыва согласия присутствуют.
# ---------------------------------------------------------------------------


def test_consent_revoked_columns_exist(client):
    db = _db(client)
    driver_cols = {row["name"] for row in db.q("PRAGMA table_info(drivers)")}
    carrier_cols = {row["name"] for row in db.q("PRAGMA table_info(carriers)")}
    assert "consent_revoked_at" in driver_cols
    assert "pd_consent_revoked_at" in carrier_cols


# ---------------------------------------------------------------------------
# N1-3 r3: жёсткие инварианты по 8 замечаниям Codex r2.
# ---------------------------------------------------------------------------


def test_party_scan_follows_driver_not_reassigned_package(client):
    """party_scans.driver_id фиксируется при загрузке; переназначение заявки не открывает чужой паспорт."""
    carrier_id = _new_carrier(
        client, name="ИП Скан Привязка", inn="000000000301", ogrn="000000000000301"
    )
    driver_a = _add_driver(client, carrier_id, "Тестов Скан Альфа", "+7 900 000-41-01")
    driver_b = _add_driver(client, carrier_id, "Тестов Скан Бета", "+7 900 000-41-02")
    vehicle_id = _add_vehicle(client, carrier_id, "У 301 УУ 77", "TESTVIN00000000301")
    package = _inbound_package(client, "заявка на паспорт партии")
    party_id = _driver_party_id(client)

    # Заявка ещё не связана с drivers.id — паспорт через party_scans закрыт (403).
    assert _party_scan_upload(client, party_id, "passport").status_code == 403

    _assign(client, package["id"], carrier_id, vehicle_id, driver_a)
    uploaded = _party_scan_upload(client, party_id, "passport")
    assert uploaded.status_code == 303, uploaded.text
    scan = _db(client).one(
        "SELECT driver_id FROM party_scans WHERE party_id = ? AND kind = 'passport'", (party_id,)
    )
    assert scan["driver_id"] == driver_a

    # A переведён в needs_reconfirm; заявку переназначили на B с действующим согласием.
    # Чтение проверяет сохранённый party_scans.driver_id (A), поэтому паспорт закрыт — B не помогает.
    _set_driver_consent(client, driver_a, consent=0, status="needs_reconfirm")
    _assign(client, package["id"], carrier_id, vehicle_id, driver_b)
    assert _admin_get(client, f"/parties/{party_id}/scans/passport").status_code == 403

    # Унаследованный скан без driver_id закрыт даже при действующем согласии B.
    with _db(client).tx() as conn:
        conn.execute(
            "UPDATE party_scans SET driver_id = NULL WHERE party_id = ? AND kind = 'passport'",
            (party_id,),
        )
    assert _admin_get(client, f"/parties/{party_id}/scans/passport").status_code == 403


def test_kartochka_pdf_unique_versions_and_consent_gate(client, monkeypatch):
    """Пересборка PDF — новый уникальный путь; needs_reconfirm и старый файл без driver_id закрыты всем."""
    monkeypatch.delenv("PD_CONSENT_BLANK_APPROVED", raising=False)
    carrier_id = _new_carrier(
        client, name="ИП Карточка Версии", inn="000000000302", ogrn="000000000000302"
    )
    driver_id = _add_driver(client, carrier_id, "Тестов Карточка Водитель", "+7 900 000-42-01")
    vehicle_id = _add_vehicle(client, carrier_id, "У 302 УУ 77", "TESTVIN00000000302")
    package = _inbound_package(client, "заявка на версии карточки")
    _assign(client, package["id"], carrier_id, vehicle_id, driver_id)

    first = client.post(f"/s/packages/{package['id']}/kartochka.pdf", headers=HEADERS, json={"actor": "тест"})
    assert first.status_code == 200, first.text
    second = client.post(f"/s/packages/{package['id']}/kartochka.pdf", headers=HEADERS, json={"actor": "тест"})
    assert second.status_code == 200, second.text

    rows = _db(client).q(
        """SELECT id, stored_name, driver_id FROM files
           WHERE package_id = ? AND stored_name LIKE '%kartochka-perevozchika%'
           ORDER BY id""",
        (package["id"],),
    )
    assert len(rows) == 2
    assert rows[0]["stored_name"] != rows[1]["stored_name"]
    for row in rows:
        assert row["stored_name"].startswith(
            f"packages/{package['number']}/kartochka-perevozchika-"
        )
        assert row["stored_name"].endswith(".pdf")
        assert row["driver_id"] == driver_id
        assert (_db(client).data_dir / "files" / row["stored_name"]).is_file()
    doc = _db(client).one(
        "SELECT file_id FROM documents WHERE package_id = ? AND title = 'Карточка перевозчика'",
        (package["id"],),
    )
    assert int(doc["file_id"]) == int(rows[-1]["id"])

    # needs_reconfirm: сборка и скачивание PDF закрыты даже admin.
    _set_driver_consent(client, driver_id, consent=0, status="needs_reconfirm")
    denied = client.post(f"/s/packages/{package['id']}/kartochka.pdf", headers=HEADERS, json={"actor": "тест"})
    assert denied.status_code == 403, denied.text
    assert _admin_get(client, f"/files/{rows[-1]['id']}").status_code == 403

    # Старый PDF без driver_id закрыт всем, включая admin, до пересборки — даже при действующем согласии.
    _set_driver_consent(client, driver_id, consent=1, status="confirmed")
    with _db(client).tx() as conn:
        conn.execute("UPDATE files SET driver_id = NULL WHERE id = ?", (rows[0]["id"],))
    assert _admin_get(client, f"/files/{rows[0]['id']}").status_code == 403


def test_license_closed_on_reconfirm_everywhere(client):
    """ВУ (license / v-license) при needs_reconfirm закрыто во всех маршрутах и попадает в blocked."""
    carrier_id = _new_carrier(
        client, name="ИП ВУ Закрытие", inn="000000000303", ogrn="000000000000303"
    )
    driver_id = _add_driver(client, carrier_id, "Тестов ВУ Водитель", "+7 900 000-43-01")
    vehicle_id = _add_vehicle(client, carrier_id, "У 303 УУ 77", "TESTVIN00000000303")
    package = _inbound_package(client, "заявка на ВУ")
    party_id = _driver_party_id(client)
    _assign(client, package["id"], carrier_id, vehicle_id, driver_id)

    uploaded = _party_scan_upload(client, party_id, "license")
    assert uploaded.status_code == 303, uploaded.text
    item = _upload_item(client, carrier_id, "V-LICENSE", driver_id=driver_id).json()["item"]
    file_id = int(item["file_id"])
    assert file_id

    fleet_url = f"/fleet-files/{file_id}"
    api_url = f"/api/carriers/{carrier_id}/checklist/files/{file_id}"
    party_url = f"/parties/{party_id}/scans/license"
    attachments_url = f"/api/packages/{package['number']}/client-attachments"

    # Контроль: при действующем согласии всё открыто, ВУ есть во вложениях.
    assert _admin_get(client, fleet_url).status_code == 200
    assert _admin_get(client, api_url).status_code == 200
    assert _admin_get(client, party_url).status_code == 200
    listing = client.get(attachments_url, headers=HEADERS)
    assert listing.status_code == 200, listing.text
    assert "license" not in listing.json()["blocked"]
    assert "license" in [attachment["type"] for attachment in listing.json()["attachments"]]

    _set_driver_consent(client, driver_id, consent=0, status="needs_reconfirm")

    assert _admin_get(client, fleet_url).status_code == 403
    assert _admin_get(client, api_url).status_code == 403
    assert _admin_get(client, party_url).status_code == 403
    blocked = client.get(attachments_url, headers=HEADERS)
    assert blocked.status_code == 200, blocked.text
    payload = blocked.json()
    assert "license" in payload["blocked"]
    assert "license" not in payload["missing"]
    assert "license" not in [attachment["type"] for attachment in payload["attachments"]]


def test_migration_migrates_legacy_carrier_consent_and_rolls_back(client):
    """Унаследованный carriers.pd_consent без подтверждённого self_driven → needs_reconfirm, откат возвращает."""
    db = _db(client)
    carrier_id = _new_carrier(
        client, name="ИП Согласие Перевозчика", inn="000000000304", ogrn="000000000000304"
    )
    self_driver = _legacy_driver(
        client, carrier_id, "Тестов Сам Перевозчик", "+7 900 000-44-01", self_driven=True
    )
    _set_carrier_consent(client, carrier_id, consent=1, status="none", at=MOMENT)

    with db.tx() as conn:
        result = migrate_legacy_consents_to_reconfirm(conn, batch_id="carrier-batch", moment=MIGRATED_AT)
    assert carrier_id in result["migrated_carriers"]
    assert self_driver in result["preserved_self_driven"]
    carrier = _carrier_row(client, carrier_id)
    assert carrier["pd_consent"] == 0
    assert carrier["pd_consent_status"] == "needs_reconfirm"
    # Унаследованное личное согласие self_driven не сброшено.
    assert _driver_row(client, self_driver)["consent"] == 1

    with db.tx() as conn:
        restored = rollback_legacy_consents_migration(conn, "carrier-batch", moment=MIGRATED_AT)
    assert restored["restored_carriers"] == [carrier_id]
    carrier = _carrier_row(client, carrier_id)
    assert carrier["pd_consent"] == 1
    assert carrier["pd_consent_status"] == "none"
    assert carrier["pd_consent_at"] == MOMENT


def test_is_training_is_server_only_and_blank_gate(client):
    """is_training из create/update игнорируется; без флага и утверждённого бланка паспорт — 403."""
    with _db(client).tx() as conn:
        made = create_carrier(
            conn,
            {
                "name": "ИП Флаг Тренинг",
                "kind": "ip",
                "inn": "000000000305",
                "ogrn": "000000000000305",
                "phone": CARRIER_PHONE,
                "email": "",
                "is_training": 1,
            },
            MOMENT,
        )
    carrier_id = int(made["id"])
    assert _carrier_row(client, carrier_id)["is_training"] == 0

    with _db(client).tx() as conn:
        update_carrier(conn, carrier_id, {"is_training": 1, "note": "попытка"}, MOMENT)
    assert _carrier_row(client, carrier_id)["is_training"] == 0

    driver_id = _add_driver(client, carrier_id, "Тестов Флаг Водитель", "+7 900 000-45-01")
    # Неучебная карточка без PD_CONSENT_BLANK_APPROVED: паспорт закрыт.
    denied = _upload_item(client, carrier_id, "V-PASSPORT", driver_id=driver_id)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"] == MSG_PASSPORT_BLANK_NOT_APPROVED

    # Серверный флаг + синтетический учебный файл открывают приём учебного паспорта.
    with _db(client).tx() as conn:
        conn.execute("UPDATE carriers SET is_training = 1 WHERE id = ?", (carrier_id,))
    accepted = _upload_item(client, carrier_id, "V-PASSPORT", driver_id=driver_id)
    assert accepted.status_code == 200, accepted.text


def test_cli_migration_up_and_down(client, monkeypatch):
    """CLI up/down --batch-id работают; up --all не сбрасывает уже подтверждённого наёмного водителя."""
    carrier_id = _new_carrier(
        client, name="ИП CLI Миграция", inn="000000000306", ogrn="000000000000306"
    )
    legacy = _legacy_driver(client, carrier_id, "Тестов CLI Наёмный", "+7 900 000-46-01")
    confirmed = _add_driver(client, carrier_id, "Тестов CLI Подтверждён", "+7 900 000-46-02")
    assert _driver_row(client, confirmed)["consent_status"] == "confirmed"

    up, up_payload = _run_cli("up")
    assert up.returncode == 0, up.stderr
    assert up_payload["ok"] is True
    assert up_payload["migrated_drivers_count"] == 1
    batch_id = up_payload["batch_id"]
    assert batch_id
    assert _driver_row(client, legacy)["consent_status"] == "needs_reconfirm"
    assert _driver_row(client, confirmed)["consent_status"] == "confirmed"

    down, down_payload = _run_cli("down", "--batch-id", batch_id)
    assert down.returncode == 0, down.stderr
    assert down_payload["ok"] is True
    assert down_payload["restored_drivers_count"] == 1
    restored = _driver_row(client, legacy)
    assert restored["consent"] == 1
    assert restored["consent_status"] == "none"

    # up --all с утверждённым бланком не трогает consent_status='confirmed'.
    monkeypatch.setenv("PD_CONSENT_BLANK_APPROVED", "1")
    up_all, up_all_payload = _run_cli("up", "--all", approved=True)
    assert up_all.returncode == 0, up_all.stderr
    assert up_all_payload["ok"] is True
    assert _driver_row(client, legacy)["consent_status"] == "needs_reconfirm"
    kept = _driver_row(client, confirmed)
    assert kept["consent"] == 1
    assert kept["consent_status"] == "confirmed"


def test_update_driver_partial_edit_keeps_needs_reconfirm_on_training_seed(client):
    """Частичная правка имени/телефона при needs_reconfirm не даёт 422 и не сбрасывает статус."""
    db = _db(client)
    with db.tx() as conn:
        ids = seed_c1_training(conn, MOMENT)
    carrier_id = ids["ip"]["carrier_id"]
    driver_id = ids["ip"]["driver_id"]
    _set_driver_consent(client, driver_id, consent=0, status="needs_reconfirm")
    before = _driver_row(client, driver_id)
    assert not before["passport_series"] and not before["license_number"]

    with db.tx() as conn:
        update_driver(
            conn,
            carrier_id,
            driver_id,
            {"name": "Тестов Правка Имени", "phone": "+7 900 000-47-01"},
            MOMENT,
        )

    row = _driver_row(client, driver_id)
    assert row["name"] == "Тестов Правка Имени"
    assert row["phone"] == "+7 900 000-47-01"
    assert row["consent"] == 0
    assert row["consent_status"] == "needs_reconfirm"


def test_revoked_at_nullable_and_sequence_preserved(env, tmp_path):
    """Пересборка старой БД: consent_revoked_at NULL, sqlite_sequence = max(prev_seq, max_id)."""
    settings = Settings.from_env()
    path = settings.sqlite_path
    raw = sqlite3.connect(path)
    try:
        raw.executescript(
            """
            CREATE TABLE carriers (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT '',
                inn TEXT NOT NULL DEFAULT '',
                ogrn TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                pd_consent INTEGER NOT NULL DEFAULT 0,
                pd_consent_at TEXT NOT NULL DEFAULT '',
                pd_consent_status TEXT NOT NULL DEFAULT 'none',
                pd_consent_revoked_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE drivers (
                id INTEGER PRIMARY KEY,
                carrier_id INTEGER NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                consent INTEGER NOT NULL DEFAULT 0,
                consent_at TEXT NOT NULL DEFAULT '',
                consent_status TEXT NOT NULL DEFAULT 'none',
                consent_revoked_at TEXT NOT NULL DEFAULT '',
                user_is_carrier INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE scratch (id INTEGER PRIMARY KEY AUTOINCREMENT);
            INSERT INTO scratch DEFAULT VALUES;
            DELETE FROM scratch;
            DROP TABLE scratch;
            """
        )
        raw.execute(
            "INSERT INTO carriers (id, name, created_at, updated_at) VALUES (1, 'ИП Старый', ?, ?)",
            (MOMENT, MOMENT),
        )
        raw.execute(
            "INSERT INTO carriers (id, name, created_at, updated_at) VALUES (9, 'ИП Старый Максимум', ?, ?)",
            (MOMENT, MOMENT),
        )
        raw.execute(
            "INSERT INTO drivers (id, carrier_id, name, created_at, updated_at) VALUES (5, 1, 'Тестов Старый', ?, ?)",
            (MOMENT, MOMENT),
        )
        # Счётчик выше максимума id: id удалённых записей не должны выдаваться снова.
        raw.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('carriers', 50)")
        raw.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('drivers', 70)")
        raw.commit()
    finally:
        raw.close()

    db = Database(settings)
    db.init()

    driver_cols = {row["name"]: row for row in db.q("PRAGMA table_info(drivers)")}
    carrier_cols = {row["name"]: row for row in db.q("PRAGMA table_info(carriers)")}
    assert driver_cols["consent_revoked_at"]["notnull"] == 0
    assert carrier_cols["pd_consent_revoked_at"]["notnull"] == 0
    assert db.one("SELECT consent_revoked_at FROM drivers WHERE id = 5")["consent_revoked_at"] is None
    assert db.one("SELECT pd_consent_revoked_at FROM carriers WHERE id = 1")["pd_consent_revoked_at"] is None

    seqs = {row["name"]: row["seq"] for row in db.q("SELECT name, seq FROM sqlite_sequence")}
    assert seqs["carriers"] == 50
    assert seqs["drivers"] == 70

    # Новый id продолжает прежний счётчик, а не max(id).
    with db.tx() as conn:
        cur = conn.execute(
            "INSERT INTO carriers (name, created_at, updated_at) VALUES ('ИП Новый', ?, ?)",
            (MOMENT, MOMENT),
        )
    assert int(cur.lastrowid) == 51

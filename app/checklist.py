"""Учебный чек-лист документов водителя и перевозчика (канон 14.11, DOC-CHECKLIST §1/§3).

Зелёную галочку ставит только человек (диспетчер / Андрей). Скрипт и загрузка файла
могут перевести пункт в received или review, но не в green. Реальных ПДн нет.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from app.domain import now_iso
from app.logic import ApiError, clean
from app.scans import display_name, sniff

STATUSES = ("empty", "received", "review", "green", "rejected")
SYSTEM_STATUSES = frozenset({"received", "review"})
HUMAN_STATUSES = frozenset({"green", "rejected"})
HUMAN_ROLES = frozenset({"admin", "dispatcher"})
BOT_KINDS = frozenset({"bot", "flash", "system", "script", "agent", "opencode", "machine"})
OWNER_TYPES = ("carrier", "driver", "vehicle")
REQUIRED_YES, REQUIRED_NO, REQUIRED_COND = "yes", "no", "conditional"

# Паспортные пункты: без согласия нельзя даже received.
PASSPORT_CODES = frozenset({"V-PASSPORT", "C-IP-ID", "C-NP-ID"})

# При «сам за рулём» эти пункты водителя не заводятся вторым экземпляром:
# паспорт закрывает C-IP-ID / C-NP-ID, телефон — C-CONTACT.
MERGED_DRIVER_CODES = frozenset({"V-PASSPORT", "V-PHONE"})

# Учебные значения. Это не реальные люди и не реальные идентификаторы.
TRAINING_PHONE = "+7 900 000-00-00"
TRAINING_EMAIL = "testov@example.test"
TRAINING_NAME = "Тестов Тест Тестович"

ITEM_DEFS: dict[str, dict[str, str]] = {
    "V-PASSPORT": {"title": "Паспорт водителя (разворот с фото и прописка), обе стороны", "owner": "driver"},
    "V-LICENSE": {"title": "Водительское удостоверение, обе стороны", "owner": "driver"},
    "V-PHONE": {"title": "Телефон водителя", "owner": "driver"},
    "V-CONSENT": {"title": "Подписанное согласие на обработку персональных данных", "owner": "driver"},
    "V-RIGHT": {"title": "Основание управления ТС (трудовой, ГПХ или доверенность)", "owner": "driver"},
    "C-IP-ID": {"title": "Паспорт (разворот с фото и прописка), ИНН, ОГРНИП", "owner": "carrier"},
    "C-IP-TAX": {"title": "Система налогообложения (УСН, ОСНО)", "owner": "carrier"},
    "C-IP-BANK": {"title": "Банковские реквизиты: расчётный счёт, БИК, банк", "owner": "carrier"},
    "C-LLC-CARD": {"title": "Карточка организации: наименование, ИНН, КПП, ОГРН, адрес, реквизиты", "owner": "carrier"},
    "C-LLC-DIR": {"title": "Решение или приказ о назначении директора, паспортные данные подписанта", "owner": "carrier"},
    "C-LLC-POA": {"title": "Доверенность, если договор подписывает не директор", "owner": "carrier"},
    "C-LLC-TAX": {"title": "Система налогообложения и признак плательщика НДС", "owner": "carrier"},
    "C-NP-ID": {"title": "Паспорт (разворот с фото и прописка), ИНН (без ОГРНИП)", "owner": "carrier"},
    "C-NP-CERT": {"title": "Справка НПД (КНД 1122035) или скрин статуса из «Мой налог»", "owner": "carrier"},
    "C-NP-BANK": {"title": "Банковские реквизиты для перевода: ФИО, счёт, банк, БИК", "owner": "carrier"},
    "C-NP-RECEIPT": {"title": "Подтверждение выдавать чек «Мой налог» на каждую оплату", "owner": "carrier"},
    "C-CONTACT": {"title": "Телефон и e-mail", "owner": "carrier"},
    "C-ATI": {"title": "Код в ATI.SU (или отметка, что кода нет)", "owner": "carrier"},
    "M-STS": {"title": "СТС, обе стороны; ПТС при необходимости", "owner": "vehicle"},
    "M-OSAGO": {"title": "Полис ОСАГО", "owner": "vehicle"},
    "M-USE": {"title": "Договор аренды, ссуды или доверенность, если собственник авто не перевозчик", "owner": "vehicle"},
}

IP_CODES = ("C-IP-ID", "C-IP-TAX", "C-IP-BANK")
LLC_CODES = ("C-LLC-CARD", "C-LLC-DIR", "C-LLC-POA", "C-LLC-TAX")
NP_CODES = ("C-NP-ID", "C-NP-CERT", "C-NP-BANK", "C-NP-RECEIPT")
COMMON_CARRIER_CODES = ("C-CONTACT", "C-ATI")
VEHICLE_CODES = ("M-STS", "M-OSAGO", "M-USE")
DRIVER_CODES = ("V-PASSPORT", "V-LICENSE", "V-PHONE", "V-CONSENT", "V-RIGHT")

KIND_FORM_CODES = {
    "ip": IP_CODES,
    "ooo": LLC_CODES,
    "self_employed": NP_CODES,
}

# Минимальный учебный PNG 1×1. В имени файла — пометка «УЧЕБНОЕ».
TRAINING_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc00000000300010005fed4ef0000000049454e44ae426082"
)

TEST_DISPATCHER = {"kind": "human", "id": "test-dispatcher", "role": "dispatcher"}
TEST_ANDREY = {"kind": "human", "id": "test-andrey", "role": "admin"}
ATI_ABSENT_NOTE = "кода ATI нет"


def c1_training_enabled() -> bool:
    """Учебный сид включается только точным значением «1». true/yes/on не считаются."""
    return os.environ.get("C1_TRAINING_ENABLED", "") == "1"



def is_human_actor(actor: dict | None) -> bool:
    """Зелёное и отклонение принимает только человек с ролью диспетчера или админа."""
    if not isinstance(actor, dict):
        return False
    kind = clean(actor.get("kind"), 40).lower()
    if kind in BOT_KINDS or kind != "human":
        return False
    role = clean(actor.get("role"), 40).lower()
    if role not in HUMAN_ROLES:
        return False
    if not clean(actor.get("id"), 80):
        return False
    return True


def actor_from_user(request_user: dict | None) -> dict | None:
    """Актор строится только из проверенного пользователя (app/auth.py: login, role_code).

    JSON-тело запроса сюда не попадает и права повысить не может.
    """
    if not isinstance(request_user, dict):
        return None
    login = clean(request_user.get("login"), 80)
    role = clean(request_user.get("role_code"), 40).lower()
    if not login or not role:
        return None
    return {"kind": "human", "id": login, "role": role}


def parse_actor(raw, request_user: dict | None = None) -> dict | None:
    """Оставлена ради импортов. `raw` из JSON игнорируется, берётся только request_user."""
    return actor_from_user(request_user)


def _norm_login(value) -> str:
    return str(value or "").strip().lower()


def can_access_carrier(conn, user: dict | None, carrier_id: int, *, need_pd: bool = False) -> bool:
    """Доступ пользователя к карточке перевозчика.

    user is None — экран без личного входа (AUTH_MODE=off/proxy, старые UI-тесты).
    Новые маршруты /api/carriers/*/checklist* сами требуют пользователя (require_human_user).
    admin — всё. Остальные не-диспетчеры — только карточка без ПДн (need_pd=False).
    Диспетчер — свои карточки: owner_login либо dispatcher_login в заявках перевозчика;
    карточка без владельца и без назначений общая.
    """
    if user is None:
        return True
    role = _norm_login(user.get("role_code"))
    login = _norm_login(user.get("login"))
    if role == "admin":
        return True
    if role != "dispatcher":
        return not need_pd
    carrier = _row(conn, "SELECT * FROM carriers WHERE id = ?", (carrier_id,))
    if carrier is None:
        # Несуществующую карточку отдаёт как 404 вызывающий код.
        return True
    owner = _norm_login(carrier.get("owner_login"))
    rows = conn.execute(
        "SELECT DISTINCT dispatcher_login FROM packages WHERE carrier_id = ? AND dispatcher_login != ''",
        (carrier_id,),
    ).fetchall()
    assigned = {_norm_login(row["dispatcher_login"]) for row in rows}
    assigned.discard("")
    if owner:
        return bool(login) and (owner == login or login in assigned)
    if assigned:
        return bool(login) and login in assigned
    return True


def require_carrier_access(conn, user: dict | None, carrier_id: int, *, need_pd: bool = False) -> None:
    if not can_access_carrier(conn, user, carrier_id, need_pd=need_pd):
        raise ApiError(403, "Нет доступа к карточке перевозчика.")


def can_access_package(conn, user: dict | None, package_id: int) -> bool:
    """Диспетчер работает со своей заявкой: если dispatcher_login задан, чужой диспетчер не допущен.

    user is None — экран без личного входа (обрабатывает вызывающий код). admin и не-диспетчеры
    здесь не ограничиваются: запись для оператора закрыта require_writer.
    """
    if user is None:
        return True
    if _norm_login(user.get("role_code")) != "dispatcher":
        return True
    row = _row(conn, "SELECT dispatcher_login FROM packages WHERE id = ?", (package_id,))
    if row is None:
        return True
    owner = _norm_login(row.get("dispatcher_login"))
    if not owner:
        return True
    return owner == _norm_login(user.get("login"))


def require_package_access(conn, user: dict | None, package_id: int) -> None:
    if not can_access_package(conn, user, package_id):
        raise ApiError(403, "Нет доступа к заявке другого диспетчера.")


def can_access_client(conn, user: dict | None, client_id: int) -> bool:
    """Доступ к заказчику (parties kind=client) и его файлам.

    user is None — экран без личного входа (off; proxy закрывает вызывающий код).
    admin — всё. Диспетчер — если у заказчика нет заявок с dispatcher_login или среди них есть его.
    Остальные роли — нет.
    """
    if user is None:
        return True
    role = _norm_login(user.get("role_code"))
    if role == "admin":
        return True
    if role != "dispatcher":
        return False
    login = _norm_login(user.get("login"))
    rows = conn.execute(
        "SELECT DISTINCT dispatcher_login FROM packages WHERE client_id = ? AND dispatcher_login != ''",
        (client_id,),
    ).fetchall()
    assigned = {_norm_login(row["dispatcher_login"]) for row in rows}
    assigned.discard("")
    return not assigned or (bool(login) and login in assigned)


def require_client_access(conn, user: dict | None, client_id: int) -> None:
    if not can_access_client(conn, user, client_id):
        raise ApiError(403, "Нет доступа к заказчику другого диспетчера.")


def check_fleet_ids(conn, carrier_id: int, vehicle_id: int | None, driver_id: int | None) -> None:
    """vehicle_id/driver_id из запроса: нет такого — 404, чужого перевозчика — 403."""
    _load_carrier(conn, carrier_id)
    if vehicle_id is not None:
        row = _row(conn, "SELECT carrier_id FROM vehicles WHERE id = ?", (vehicle_id,))
        if row is None:
            raise ApiError(404, "ТС не найдено.")
        if int(row["carrier_id"]) != carrier_id:
            raise ApiError(403, "ТС принадлежит другому перевозчику.")
    if driver_id is not None:
        row = _row(conn, "SELECT carrier_id FROM drivers WHERE id = ?", (driver_id,))
        if row is None:
            raise ApiError(404, "Водитель не найден.")
        if int(row["carrier_id"]) != carrier_id:
            raise ApiError(403, "Водитель принадлежит другому перевозчику.")


def _row(conn, sql: str, args: tuple = ()):
    row = conn.execute(sql, args).fetchone()
    return dict(row) if row is not None else None


def _load_carrier(conn, carrier_id: int) -> dict:
    row = _row(conn, "SELECT * FROM carriers WHERE id = ?", (carrier_id,))
    if row is None:
        raise ApiError(404, "Перевозчик не найден.")
    return row


def _own_vehicle(conn, carrier_id: int, vehicle_id: int) -> dict:
    row = _row(
        conn,
        "SELECT * FROM vehicles WHERE id = ? AND carrier_id = ?",
        (vehicle_id, carrier_id),
    )
    if row is None:
        raise ApiError(404, "ТС не найдено у этого перевозчика.")
    return row


def _own_driver(conn, carrier_id: int, driver_id: int) -> dict:
    row = _row(
        conn,
        "SELECT * FROM drivers WHERE id = ? AND carrier_id = ?",
        (driver_id, carrier_id),
    )
    if row is None:
        raise ApiError(404, "Водитель не найден у этого перевозчика.")
    return row


def _col(row: dict, name: str, default=0):
    if name in row:
        return row[name]
    return default


def _flag(row: dict, name: str) -> bool:
    return bool(_col(row, name, 0))


def _form_codes(kind: str) -> tuple[str, ...]:
    codes = KIND_FORM_CODES.get(kind or "")
    if not codes:
        return ()
    return codes


def _desired_carrier_codes(carrier: dict) -> list[tuple[str, str]]:
    kind = carrier.get("kind") or ""
    out: list[tuple[str, str]] = []
    for code in _form_codes(kind):
        if code == "C-LLC-POA":
            # По умолчанию договор подписывает директор, пункт не обязателен.
            required = REQUIRED_NO if _col(carrier, "signer_is_director", 1) else REQUIRED_YES
            out.append((code, required))
        else:
            out.append((code, REQUIRED_YES))
    for code in COMMON_CARRIER_CODES:
        out.append((code, REQUIRED_YES))
    return out


def _desired_vehicle_codes(vehicle: dict) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = [("M-STS", REQUIRED_YES), ("M-OSAGO", REQUIRED_YES)]
    if _col(vehicle, "owner_is_carrier", 1):
        out.append(("M-USE", REQUIRED_NO))
    else:
        out.append(("M-USE", REQUIRED_YES))
    return out


def _desired_driver_codes(self_driven: bool) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for code in DRIVER_CODES:
        if self_driven and code in MERGED_DRIVER_CODES:
            continue
        if code == "V-RIGHT":
            out.append((code, REQUIRED_NO if self_driven else REQUIRED_YES))
            continue
        out.append((code, REQUIRED_YES))
    return out


def _insert_item(conn, owner_type: str, owner_id: int, code: str, required: str, moment: str) -> None:
    conn.execute(
        """INSERT INTO checklist_items (
            owner_type, owner_id, code, required, status,
            received_at, reviewed_at, reviewed_by, source, file_id, note, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'empty', '', '', '', '', NULL, '', ?, ?)
        ON CONFLICT(owner_type, owner_id, code) DO UPDATE SET
            required = excluded.required,
            updated_at = excluded.updated_at
        WHERE checklist_items.required != excluded.required
        """,
        (owner_type, owner_id, code, required, moment, moment),
    )
    # ON CONFLICT DO UPDATE with WHERE may skip bumping updated_at when required is same — это ок.
    # Если запись уже есть, всё равно выровнять required:
    conn.execute(
        """UPDATE checklist_items SET required = ?, updated_at = ?
           WHERE owner_type = ? AND owner_id = ? AND code = ? AND required != ?""",
        (required, moment, owner_type, owner_id, code, required),
    )


def _drop_empty(conn, owner_type: str, owner_id: int, keep: set[str]) -> None:
    rows = conn.execute(
        "SELECT id, code, status FROM checklist_items WHERE owner_type = ? AND owner_id = ?",
        (owner_type, owner_id),
    ).fetchall()
    for row in rows:
        if row["code"] in keep:
            continue
        if row["status"] == "empty":
            conn.execute("DELETE FROM checklist_items WHERE id = ?", (row["id"],))
        else:
            conn.execute(
                "UPDATE checklist_items SET required = ?, updated_at = updated_at WHERE id = ?",
                (REQUIRED_NO, row["id"]),
            )


def sync_carrier_items(conn, carrier_id: int, moment: str | None = None) -> None:
    """Создаёт пункты по форме и ролям. Повторный вызов не плодит дубли."""
    moment = moment or now_iso()
    carrier = _load_carrier(conn, carrier_id)
    desired = _desired_carrier_codes(carrier)
    for code, required in desired:
        _insert_item(conn, "carrier", carrier_id, code, required, moment)
    _drop_empty(conn, "carrier", carrier_id, {code for code, _ in desired})

    vehicles = conn.execute(
        "SELECT * FROM vehicles WHERE carrier_id = ? ORDER BY id",
        (carrier_id,),
    ).fetchall()
    for vehicle in vehicles:
        vehicle = dict(vehicle)
        wanted = _desired_vehicle_codes(vehicle)
        for code, required in wanted:
            _insert_item(conn, "vehicle", vehicle["id"], code, required, moment)
        _drop_empty(conn, "vehicle", vehicle["id"], {code for code, _ in wanted})

    drivers = conn.execute(
        "SELECT * FROM drivers WHERE carrier_id = ? ORDER BY id",
        (carrier_id,),
    ).fetchall()
    for driver in drivers:
        driver = dict(driver)
        self_driven = bool(driver.get("user_is_carrier"))
        wanted = _desired_driver_codes(self_driven)
        for code, required in wanted:
            _insert_item(conn, "driver", driver["id"], code, required, moment)
        _drop_empty(conn, "driver", driver["id"], {code for code, _ in wanted})


def after_fleet_change(conn, carrier_id: int, moment: str | None = None) -> None:
    try:
        _load_carrier(conn, carrier_id)
    except ApiError:
        return
    sync_carrier_items(conn, carrier_id, moment)


def _item_row(conn, item_id: int) -> dict:
    row = _row(conn, "SELECT * FROM checklist_items WHERE id = ?", (item_id,))
    if row is None:
        raise ApiError(404, "Пункт чек-листа не найден.")
    return row


def find_item(conn, owner_type: str, owner_id: int, code: str) -> dict:
    row = _row(
        conn,
        "SELECT * FROM checklist_items WHERE owner_type = ? AND owner_id = ? AND code = ?",
        (owner_type, owner_id, code),
    )
    if row is None:
        raise ApiError(404, f"Пункт {code} не найден.")
    return row


def has_pd_consent(conn, carrier: dict, item: dict, driver: dict | None = None) -> bool:
    if item["code"] not in PASSPORT_CODES:
        return True
    if item["owner_type"] == "driver":
        if driver is None:
            driver = _row(conn, "SELECT * FROM drivers WHERE id = ?", (item["owner_id"],))
        if driver and driver.get("consent"):
            return True
        if driver and driver.get("user_is_carrier") and _flag(carrier, "pd_consent"):
            return True
        return False
    if _flag(carrier, "pd_consent"):
        return True
    # Совмещение ролей: согласие на карточке водителя закрывает паспорт перевозчика.
    if driver is None:
        driver = _row(
            conn,
            "SELECT * FROM drivers WHERE carrier_id = ? AND user_is_carrier = 1 ORDER BY id LIMIT 1",
            (carrier["id"],),
        )
    return bool(driver and driver.get("consent"))


def set_pd_consent(conn, carrier_id: int, payload: dict, moment: str | None = None) -> dict:
    moment = moment or now_iso()
    carrier = _load_carrier(conn, carrier_id)
    value = payload.get("pd_consent")
    if value in (None, ""):
        raise ApiError(422, "Нужно поле pd_consent.")
    flag = 1 if str(value).strip().lower() in {"1", "true", "yes", "on"} or value is True else 0
    driver_id = payload.get("driver_id")
    conn.execute(
        "UPDATE carriers SET pd_consent = ?, pd_consent_at = CASE WHEN ? = 1 THEN ? ELSE pd_consent_at END, updated_at = ? WHERE id = ?",
        (flag, flag, moment, moment, carrier_id),
    )
    if driver_id:
        _own_driver(conn, carrier_id, int(driver_id))
        conn.execute(
            "UPDATE drivers SET consent = ?, consent_at = CASE WHEN ? = 1 THEN ? ELSE consent_at END, updated_at = ? WHERE id = ?",
            (flag, flag, moment, moment, int(driver_id)),
        )
    elif payload.get("apply_to_driver"):
        conn.execute(
            """UPDATE drivers SET consent = ?, consent_at = CASE WHEN ? = 1 THEN ? ELSE consent_at END, updated_at = ?
               WHERE carrier_id = ?""",
            (flag, flag, moment, moment, carrier_id),
        )
    return card_view(conn, carrier_id, driver_id=int(driver_id) if driver_id else None, moment=moment)


def _as_flag(value) -> int:
    if value is True:
        return 1
    if value is False:
        return 0
    return 1 if str(value).strip().lower() in {"1", "true", "yes", "on"} else 0


def set_ati_absent(conn, carrier_id: int, payload: dict, request_user: dict | None = None, moment: str | None = None) -> dict:
    """Человек отмечает, что кода ATI.SU нет. Пункт C-ATI становится green с заметкой «кода ATI нет»."""
    moment = moment or now_iso()
    _load_carrier(conn, carrier_id)
    # actor из JSON не читаем: только проверенный пользователь.
    actor = actor_from_user(request_user)
    if not is_human_actor(actor):
        raise ApiError(403, "Отметку «кода ATI нет» ставит только человек.")
    if "ati_absent" not in payload or payload.get("ati_absent") in (None, ""):
        raise ApiError(422, "Нужно поле ati_absent.")
    flag = _as_flag(payload.get("ati_absent"))
    conn.execute(
        "UPDATE carriers SET ati_absent = ?, updated_at = ? WHERE id = ?",
        (flag, moment, carrier_id),
    )
    sync_carrier_items(conn, carrier_id, moment)
    item = find_item(conn, "carrier", carrier_id, "C-ATI")
    if flag:
        if item["status"] != "green" or item.get("note") == ATI_ABSENT_NOTE:
            apply_human_status(
                conn,
                item["id"],
                "green",
                actor,
                moment=moment,
                note=ATI_ABSENT_NOTE,
                source="manual",
            )
    else:
        fresh = _item_row(conn, item["id"])
        if fresh["status"] == "green" and fresh.get("note") == ATI_ABSENT_NOTE:
            _write_status(conn, fresh, "empty", actor=actor, moment=moment, note="", allow_green=False)
    return card_view(conn, carrier_id, moment=moment)


def _write_status(
    conn,
    item: dict,
    status: str,
    *,
    actor: dict | None,
    moment: str,
    source: str = "",
    note: str = "",
    file_id: int | None = None,
    allow_green: bool = False,
) -> dict:
    if status not in STATUSES:
        raise ApiError(422, "Неизвестный статус пункта.")
    if status in HUMAN_STATUSES:
        if not allow_green or not is_human_actor(actor):
            raise ApiError(403, "Зелёную галочку и отклонение ставит только человек.")
        if status == "rejected" and not clean(note, 300):
            raise ApiError(422, "Для отклонения нужна короткая причина.")
        reviewed_by = clean(actor.get("id"), 80) if actor else ""
        conn.execute(
            """UPDATE checklist_items
               SET status = ?, reviewed_at = ?, reviewed_by = ?, note = ?, updated_at = ?,
                   source = CASE WHEN ? != '' THEN ? ELSE source END,
                   file_id = COALESCE(?, file_id)
               WHERE id = ?""",
            (status, moment, reviewed_by, clean(note, 300), moment, source, source, file_id, item["id"]),
        )
    elif status in SYSTEM_STATUSES:
        if item["code"] in PASSPORT_CODES:
            carrier_id = _carrier_id_for_item(conn, item)
            carrier = _load_carrier(conn, carrier_id)
            if not has_pd_consent(conn, carrier, item):
                raise ApiError(409, "Паспорт без согласия на обработку персональных данных не принимаем.")
        received_at = item["received_at"] or moment
        conn.execute(
            """UPDATE checklist_items
               SET status = ?, received_at = ?, source = CASE WHEN ? != '' THEN ? ELSE source END,
                   file_id = COALESCE(?, file_id), note = ?, updated_at = ?,
                   reviewed_at = '', reviewed_by = ''
               WHERE id = ?""",
            (status, received_at, source, source, file_id, clean(note, 300), moment, item["id"]),
        )
    else:
        # empty — только сброс, не из загрузки
        conn.execute(
            """UPDATE checklist_items
               SET status = 'empty', received_at = '', reviewed_at = '', reviewed_by = '',
                   source = '', file_id = NULL, note = ?, updated_at = ?
               WHERE id = ?""",
            (clean(note, 300), moment, item["id"]),
        )
    return _item_row(conn, item["id"])


def apply_system_status(conn, item_id: int, status: str, moment: str | None = None, source: str = "upload", file_id: int | None = None, note: str = "") -> dict:
    """Путь скрипта / загрузки: только received или review. green отсюда недоступен."""
    if status not in SYSTEM_STATUSES:
        raise ApiError(403, "Скрипт не ставит зелёную галочку и не отклоняет пункт.")
    item = _item_row(conn, item_id)
    if file_id is None and item["status"] in HUMAN_STATUSES:
        # Ручную проверку может снять только новый файл (upload_item_file), не простой PATCH.
        raise ApiError(409, "Нельзя сбросить ручную проверку без загрузки нового файла.")
    return _write_status(
        conn,
        item,
        status,
        actor=None,
        moment=moment or now_iso(),
        source=source,
        note=note,
        file_id=file_id,
        allow_green=False,
    )


def apply_human_status(conn, item_id: int, status: str, actor: dict | None, moment: str | None = None, note: str = "", source: str = "") -> dict:
    item = _item_row(conn, item_id)
    if status in HUMAN_STATUSES and item["code"] in PASSPORT_CODES and status == "green":
        carrier = _load_carrier(conn, _carrier_id_for_item(conn, item))
        if not has_pd_consent(conn, carrier, item):
            raise ApiError(409, "Паспорт без согласия на обработку персональных данных не принимаем.")
    return _write_status(
        conn,
        item,
        status,
        actor=actor,
        moment=moment or now_iso(),
        note=note,
        source=source,
        allow_green=True,
    )


def _carrier_id_for_item(conn, item: dict) -> int:
    if item["owner_type"] == "carrier":
        return int(item["owner_id"])
    if item["owner_type"] == "vehicle":
        row = _row(conn, "SELECT carrier_id FROM vehicles WHERE id = ?", (item["owner_id"],))
    else:
        row = _row(conn, "SELECT carrier_id FROM drivers WHERE id = ?", (item["owner_id"],))
    if row is None:
        raise ApiError(404, "Владелец пункта не найден.")
    return int(row["carrier_id"])


def _public_item(row: dict) -> dict:
    required_now = row["required"] == REQUIRED_YES
    return {
        "id": row["id"],
        "owner_type": row["owner_type"],
        "owner_id": row["owner_id"],
        "code": row["code"],
        "title": ITEM_DEFS.get(row["code"], {}).get("title", row["code"]),
        "required": required_now,
        "required_mode": row["required"],
        "status": row["status"],
        "received_at": row["received_at"] or "",
        "reviewed_at": row["reviewed_at"] or "",
        "reviewed_by": row["reviewed_by"] or "",
        "source": row["source"] or "",
        "file_id": row["file_id"],
        "note": row["note"] or "",
    }


def _items_for(conn, owner_type: str, owner_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM checklist_items
           WHERE owner_type = ? AND owner_id = ?
           ORDER BY id""",
        (owner_type, owner_id),
    ).fetchall()
    return [_public_item(dict(row)) for row in rows]


def _counter(items: list[dict]) -> dict:
    required = [item for item in items if item["required"]]
    n = len(required)
    x = sum(1 for item in required if item["status"] == "green")
    return {"x": x, "n": n, "label": f"{x} из {n}"}


def _default_ids(conn, carrier_id: int, vehicle_id: int | None, driver_id: int | None) -> tuple[int | None, int | None]:
    if vehicle_id is None:
        row = _row(conn, "SELECT id FROM vehicles WHERE carrier_id = ? ORDER BY id LIMIT 1", (carrier_id,))
        vehicle_id = int(row["id"]) if row else None
    if driver_id is None:
        row = _row(conn, "SELECT id FROM drivers WHERE carrier_id = ? ORDER BY id LIMIT 1", (carrier_id,))
        driver_id = int(row["id"]) if row else None
    return vehicle_id, driver_id


def card_view(
    conn,
    carrier_id: int,
    vehicle_id: int | None = None,
    driver_id: int | None = None,
    moment: str | None = None,
) -> dict:
    carrier = _load_carrier(conn, carrier_id)
    sync_carrier_items(conn, carrier_id, moment)
    vehicle_id, driver_id = _default_ids(conn, carrier_id, vehicle_id, driver_id)
    vehicle = _own_vehicle(conn, carrier_id, vehicle_id) if vehicle_id else None
    driver = _own_driver(conn, carrier_id, driver_id) if driver_id else None
    self_driven = bool(driver and driver.get("user_is_carrier"))
    items = _items_for(conn, "carrier", carrier_id)
    if vehicle_id:
        items.extend(_items_for(conn, "vehicle", vehicle_id))
    if driver_id:
        items.extend(_items_for(conn, "driver", driver_id))
    return {
        "carrier_id": carrier_id,
        "vehicle_id": vehicle_id,
        "driver_id": driver_id,
        "name": carrier.get("name") or "",
        "kind": carrier.get("kind") or "",
        "kind_label": {"ip": "ИП", "ooo": "ООО", "self_employed": "Самозанятый"}.get(carrier.get("kind") or "", ""),
        "self_driven": self_driven,
        "pd_consent": bool(_flag(carrier, "pd_consent") or (driver and driver.get("consent"))),
        "ati_absent": bool(_flag(carrier, "ati_absent")),
        "counter": _counter(items),
        "items": items,
    }


def resolve_item_owner(conn, carrier_id: int, code: str, vehicle_id: int | None, driver_id: int | None) -> dict:
    meta = ITEM_DEFS.get(code)
    if not meta:
        raise ApiError(422, "Неизвестный код пункта.")
    owner_type = meta["owner"]
    vehicle_id, driver_id = _default_ids(conn, carrier_id, vehicle_id, driver_id)
    if owner_type == "carrier":
        owner_id = carrier_id
    elif owner_type == "vehicle":
        if not vehicle_id:
            raise ApiError(422, "Для пункта автомобиля нужно ТС.")
        _own_vehicle(conn, carrier_id, vehicle_id)
        owner_id = vehicle_id
    else:
        if not driver_id:
            raise ApiError(422, "Для пункта водителя нужен водитель.")
        _own_driver(conn, carrier_id, driver_id)
        owner_id = driver_id
    sync_carrier_items(conn, carrier_id)
    return find_item(conn, owner_type, owner_id, code)


def upload_item_file(
    conn,
    data_dir: Path,
    carrier_id: int,
    code: str,
    filename: str,
    blob: bytes,
    vehicle_id: int | None = None,
    driver_id: int | None = None,
    moment: str | None = None,
) -> dict:
    moment = moment or now_iso()
    item = resolve_item_owner(conn, carrier_id, code, vehicle_id, driver_id)
    if item["code"] in PASSPORT_CODES:
        carrier = _load_carrier(conn, carrier_id)
        if not has_pd_consent(conn, carrier, item):
            raise ApiError(409, "Паспорт без согласия на обработку персональных данных не принимаем.")
    ext, content_type = sniff(filename, blob)
    original = display_name(filename, ext)
    stored = f"fleet/checklist/{item['owner_type']}/{item['owner_id']}/{item['code']}_{uuid.uuid4().hex}.{ext}"
    path = data_dir / "files" / stored
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    cur = conn.execute(
        """INSERT INTO fleet_files (
            owner_kind, owner_id, file_kind, stored_name, original_name, content_type, size, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (item["owner_type"], item["owner_id"], item["code"].lower(), stored, original, content_type, len(blob), moment),
    )
    file_id = int(cur.lastrowid)
    prior_note = ""
    if item["status"] in HUMAN_STATUSES:
        # Новый файл снимает green/rejected до review, но след ручной проверки остаётся в note
        # (логин и время, без персональных данных водителя).
        who = clean(item.get("reviewed_by"), 80) or "—"
        when = clean(item.get("reviewed_at"), 40) or "—"
        prior_note = clean(f"Заменён файл; ранее проверил {who} ({when}); было: {item['status']}", 300)
    updated = apply_system_status(conn, item["id"], "received", moment=moment, source="upload", file_id=file_id, note=prior_note)
    updated = apply_system_status(conn, updated["id"], "review", moment=moment, source="upload", file_id=file_id, note=prior_note)
    carrier_view = card_view(conn, carrier_id, vehicle_id=vehicle_id, driver_id=driver_id, moment=moment)
    carrier_view["item"] = _public_item(updated)
    return carrier_view


def patch_item(
    conn,
    carrier_id: int,
    item_id: int,
    payload: dict,
    request_user: dict | None = None,
    moment: str | None = None,
) -> dict:
    """Человеческий путь: green / rejected. Актор только из request_user, payload['actor'] игнорируется."""
    moment = moment or now_iso()
    item = _item_row(conn, item_id)
    if _carrier_id_for_item(conn, item) != carrier_id:
        raise ApiError(403, "Пункт чек-листа принадлежит другому перевозчику.")
    status = clean(payload.get("status"), 20).lower()
    if status not in HUMAN_STATUSES:
        raise ApiError(422, "Человек ставит только green или rejected.")
    actor = actor_from_user(request_user)
    if not is_human_actor(actor):
        raise ApiError(403, "Зелёную галочку и отклонение ставит только человек.")
    updated = apply_human_status(conn, item_id, status, actor, moment=moment, note=payload.get("note") or "")
    return _item_view(conn, carrier_id, item, updated, payload, moment)


def _item_view(conn, carrier_id: int, item: dict, updated: dict, payload: dict, moment: str) -> dict:
    vehicle_id = item["owner_id"] if item["owner_type"] == "vehicle" else payload.get("vehicle_id")
    driver_id = item["owner_id"] if item["owner_type"] == "driver" else payload.get("driver_id")
    view = card_view(
        conn,
        carrier_id,
        vehicle_id=int(vehicle_id) if vehicle_id else None,
        driver_id=int(driver_id) if driver_id else None,
        moment=moment,
    )
    view["item"] = _public_item(updated)
    return view


def service_patch_item(conn, carrier_id: int, item_id: int, payload: dict, moment: str | None = None) -> dict:
    """Сервисный шлюз /s/*: только received / review. green и rejected — всегда 403,
    что бы ни лежало в payload['actor']."""
    status = clean(payload.get("status"), 20).lower()
    if status in HUMAN_STATUSES:
        raise ApiError(
            403,
            "Ручные статусы green и rejected ставятся только человеком через авторизованный маршрут /api/...",
        )
    if status not in SYSTEM_STATUSES:
        raise ApiError(422, "Сервис ставит только received или review.")
    moment = moment or now_iso()
    item = _item_row(conn, item_id)
    if _carrier_id_for_item(conn, item) != carrier_id:
        raise ApiError(403, "Пункт чек-листа принадлежит другому перевозчику.")
    updated = apply_system_status(
        conn,
        item_id,
        status,
        moment=moment,
        source=clean(payload.get("source"), 40) or "service",
        note=payload.get("note") or "",
    )
    return _item_view(conn, carrier_id, item, updated, payload, moment)


def _insert_training_carrier(conn, values: dict, moment: str) -> int:
    cur = conn.execute(
        """INSERT INTO carriers (
            name, kind, inn, ogrn, phone, email, note, pd_consent, pd_consent_at,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)""",
        (
            values["name"], values["kind"], values["inn"], values["ogrn"],
            values["phone"], values["email"], values.get("note") or "учебная карточка",
            moment, moment,
        ),
    )
    return int(cur.lastrowid)


def _insert_training_vehicle(conn, carrier_id: int, title: str, moment: str, owner_is_carrier: int = 1) -> int:
    cur = conn.execute(
        """INSERT INTO vehicles (
            carrier_id, make_model, body, volume, loading, plate, trailer_plate, vin,
            sts_series, sts_number, owner_is_carrier, created_at, updated_at
        ) VALUES (?, ?, 'тент', '', '', 'УЧЕБ 000', '', '', '', '', ?, ?, ?)""",
        (carrier_id, title, owner_is_carrier, moment, moment),
    )
    return int(cur.lastrowid)


def _insert_training_driver(conn, carrier_id: int, name: str, moment: str, *, consent: int, self_driven: int) -> int:
    cur = conn.execute(
        """INSERT INTO drivers (
            carrier_id, name, birth_date, phone, passport_series, passport_number,
            passport_issued_by, passport_issued_at, passport_dept_code,
            license_series, license_number, license_issued_at, license_issued_by,
            license_valid_until, license_categories, consent, consent_at, user_is_carrier,
            created_at, updated_at
        ) VALUES (?, ?, '', ?, '', '', '', '', '', '', '', '', '', '', '', ?, ?, ?, ?, ?)""",
        (
            carrier_id, name, TRAINING_PHONE,
            consent, "" if not consent else moment, self_driven, moment, moment,
        ),
    )
    return int(cur.lastrowid)


def seed_c1_training(conn, moment: str | None = None) -> dict:
    """Пять учебных карточек: ИП, ООО, самозанятый, отдельный водитель, «сам за рулём»."""
    moment = moment or now_iso()
    existing = _row(conn, "SELECT id FROM carriers WHERE note = 'c1-training-ip' LIMIT 1")
    if existing:
        # Повторный сид не плодит дубли — возвращаем уже созданное.
        ip_id = int(existing["id"])
        ooo = _row(conn, "SELECT id FROM carriers WHERE note = 'c1-training-ooo' LIMIT 1")
        npd = _row(conn, "SELECT id FROM carriers WHERE note = 'c1-training-npd' LIMIT 1")
        selfd = _row(conn, "SELECT id FROM carriers WHERE note = 'c1-training-self-driven' LIMIT 1")
        driver = _row(conn, "SELECT id FROM drivers WHERE carrier_id = ? ORDER BY id LIMIT 1", (ip_id,))
        self_driver = _row(conn, "SELECT id FROM drivers WHERE carrier_id = ? ORDER BY id LIMIT 1", (int(selfd["id"]),)) if selfd else None
        for cid in (ip_id, int(ooo["id"]) if ooo else None, int(npd["id"]) if npd else None, int(selfd["id"]) if selfd else None):
            if cid:
                sync_carrier_items(conn, cid, moment)
        return {
            "ip": {"carrier_id": ip_id, "driver_id": int(driver["id"]) if driver else None},
            "ooo": {"carrier_id": int(ooo["id"])} if ooo else {},
            "self_employed": {"carrier_id": int(npd["id"])} if npd else {},
            "self_driven": {
                "carrier_id": int(selfd["id"]) if selfd else None,
                "driver_id": int(self_driver["id"]) if self_driver else None,
            },
        }

    ip_id = _insert_training_carrier(
        conn,
        {
            "name": "ИП " + TRAINING_NAME,
            "kind": "ip",
            "inn": "000000000000",
            "ogrn": "000000000000000",
            "phone": TRAINING_PHONE,
            "email": TRAINING_EMAIL,
            "note": "c1-training-ip",
        },
        moment,
    )
    ip_vehicle = _insert_training_vehicle(conn, ip_id, "УЧЕБНОЕ ТС ИП", moment)
    ip_driver = _insert_training_driver(conn, ip_id, "Учебный Водитель Тестов", moment, consent=0, self_driven=0)

    ooo_id = _insert_training_carrier(
        conn,
        {
            "name": "ООО Учебное",
            "kind": "ooo",
            "inn": "0000000000",
            "ogrn": "0000000000000",
            "phone": TRAINING_PHONE,
            "email": TRAINING_EMAIL,
            "note": "c1-training-ooo",
        },
        moment,
    )
    _insert_training_vehicle(conn, ooo_id, "УЧЕБНОЕ ТС ООО", moment)

    npd_id = _insert_training_carrier(
        conn,
        {
            "name": "Самозанятый " + TRAINING_NAME,
            "kind": "self_employed",
            "inn": "000000000001",
            "ogrn": "",
            "phone": TRAINING_PHONE,
            "email": TRAINING_EMAIL,
            "note": "c1-training-npd",
        },
        moment,
    )
    _insert_training_vehicle(conn, npd_id, "УЧЕБНОЕ ТС НПД", moment)

    self_id = _insert_training_carrier(
        conn,
        {
            "name": "ИП Тестов за рулём",
            "kind": "ip",
            "inn": "000000000002",
            "ogrn": "000000000000001",
            "phone": TRAINING_PHONE,
            "email": TRAINING_EMAIL,
            "note": "c1-training-self-driven",
        },
        moment,
    )
    _insert_training_vehicle(conn, self_id, "УЧЕБНОЕ ТС сам за рулём", moment)
    self_driver = _insert_training_driver(conn, self_id, TRAINING_NAME, moment, consent=0, self_driven=1)

    for cid in (ip_id, ooo_id, npd_id, self_id):
        sync_carrier_items(conn, cid, moment)

    return {
        "ip": {"carrier_id": ip_id, "vehicle_id": ip_vehicle, "driver_id": ip_driver},
        "ooo": {"carrier_id": ooo_id},
        "self_employed": {"carrier_id": npd_id},
        "self_driven": {"carrier_id": self_id, "driver_id": self_driver},
    }


def card_json(view: dict) -> dict:
    """Стабильный снимок карточки для отчёта: без внутренних путей."""
    return {
        "name": view.get("name"),
        "kind": view.get("kind"),
        "self_driven": view.get("self_driven"),
        "pd_consent": view.get("pd_consent"),
        "ati_absent": view.get("ati_absent"),
        "counter": view.get("counter"),
        "items": [
            {
                "code": item["code"],
                "title": item["title"],
                "owner_type": item["owner_type"],
                "required": item["required"],
                "status": item["status"],
                "source": item["source"],
                "reviewed_by": item["reviewed_by"],
                "note": item["note"],
            }
            for item in view.get("items") or []
        ],
    }

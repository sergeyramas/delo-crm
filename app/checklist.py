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
# file_kind сохранённых файлов с паспортом (старый маршрут: passport; чек-лист: код пункта в нижнем регистре).
PASSPORT_FILE_KINDS = frozenset({"passport", "v-passport", "c-ip-id", "c-np-id"})

# Согласие на ПДн по каждому человеку отдельно (N1-3, ADR-E §2.4).
CONSENT_STATUSES = ("none", "confirmed", "needs_reconfirm", "revoked")
INACTIVE_CONSENT_STATUSES = frozenset({"needs_reconfirm", "revoked"})
MSG_APPLY_TO_DRIVER_FORBIDDEN = (
    "Массовое распространение согласия apply_to_driver запрещено: "
    "согласие даётся строго по каждому человеку отдельно."
)
MSG_PASSPORT_UPLOAD_NO_CONSENT = "Паспорт без согласия водителя на обработку персональных данных не принимаем."
MSG_PASSPORT_READ_CLOSED = "Доступ к паспорту закрыт до подтверждения индивидуального согласия на ПДн."
MSG_LICENSE_READ_CLOSED = "Доступ к ВУ закрыт до повторного подтверждения согласия на ПДн."
MSG_PASSPORT_BLANK_NOT_APPROVED = (
    "Сбор реальных паспортов заблокирован до утверждения бланка согласия ПДн (PD_CONSENT_BLANK_APPROVED=1)."
)
MSG_MERGED_DUPLICATE_CLOSED = (
    "При «сам за рулём» пункты V-PASSPORT и V-PHONE закрыты: "
    "используются пункты перевозчика (C-IP-ID / C-NP-ID и C-CONTACT)."
)
MSG_KARTOCHKA_NO_CONSENT = (
    "Нельзя собрать карточку с паспортными данными без действующего согласия водителя на ПДн."
)
# file_kind сохранённых файлов с ВУ (старый маршрут: license; чек-лист: код пункта в нижнем регистре).
LICENSE_FILE_KINDS = frozenset({"license", "v-license"})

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


def pd_consent_blank_approved() -> bool:
    """Бланк согласия на ПДн утверждён: только точное значение «1». true/yes/on не считаются."""
    return os.environ.get("PD_CONSENT_BLANK_APPROVED", "") == "1"


def is_training_carrier(carrier: dict | None) -> bool:
    """Учебная карточка — только по серверному признаку carriers.is_training (ставит seed_c1_training).

    note / inn / phone редактируются через API и формы, поэтому признаком не служат.
    """
    if not carrier:
        return False
    return bool(carrier.get("is_training"))


def is_synthetic_training_file(filename: str, blob: bytes | None) -> bool:
    """Синтетический учебный файл: допускаются ТОЛЬКО точные байты серверного TRAINING_PNG."""
    del filename
    return blob is not None and blob == TRAINING_PNG


def require_passport_blank_approved(
    carrier: dict | None, filename: str = "", blob: bytes | None = None
) -> None:
    """Приём паспорта закрыт, пока не утверждён бланк согласия (PD_CONSENT_BLANK_APPROVED=1).

    Без флага: неучебная карточка (is_training = 0) — всегда 403; учебная (is_training = 1) — только
    синтетический учебный файл (байты TRAINING_PNG или учебное имя и размер до 64 КБ). Реальный скан
    на учебную карточку тоже не принимается. Если файл не передан, проверить нечем — 403.
    """
    if pd_consent_blank_approved():
        return
    if is_training_carrier(carrier) and is_synthetic_training_file(filename, blob):
        return
    raise ApiError(403, MSG_PASSPORT_BLANK_NOT_APPROVED)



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
    """Актор строится только из проверенного пользователя (app/auth.py).

    id — это users.id из аутентификации, не логин и не поле из JSON.
    JSON-тело запроса сюда не попадает и права повысить не может.
    """
    if not isinstance(request_user, dict):
        return None
    user_id = request_user.get("id")
    login = clean(request_user.get("login"), 80)
    role = clean(request_user.get("role_code"), 40).lower()
    if user_id in (None, "") or not login or not role:
        return None
    return {"kind": "human", "id": str(user_id), "role": role, "login": login}


def parse_actor(raw, request_user: dict | None = None) -> dict | None:
    """Оставлена ради импортов. `raw` из JSON полностью игнорируется (kind/role/id тела не читаются).

    Берётся только request_user из серверной аутентификации.
    """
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
        # Дубли водителя (V-PASSPORT/V-PHONE при self_driven) не удаляем даже пустыми:
        # id и история сохраняются, старый item_id даёт 409 (не 404), при возврате id тот же.
        is_merged_driver = owner_type == "driver" and row["code"] in MERGED_DRIVER_CODES
        if row["status"] == "empty" and not is_merged_driver:
            conn.execute("DELETE FROM checklist_items WHERE id = ?", (row["id"],))
        else:
            # Заполненный пункт не удаляем: история (status, received_at, reviewed_*, source,
            # file_id, note) остаётся нетронутой, меняется только required. Вернётся в YES
            # через _insert_item, когда пункт снова попадёт в желаемые.
            conn.execute(
                "UPDATE checklist_items SET required = ? WHERE id = ? AND required != ?",
                (REQUIRED_NO, row["id"], REQUIRED_NO),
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


def _assert_not_merged_duplicate(conn, item: dict) -> None:
    """409 при записи в V-PASSPORT / V-PHONE водителя «сам за рулём» (user_is_carrier = 1).

    Строки с историей остаются в БД, но для записи закрыты: работают пункты перевозчика.
    """
    if item.get("owner_type") != "driver" or item.get("code") not in MERGED_DRIVER_CODES:
        return
    driver = _row(conn, "SELECT user_is_carrier FROM drivers WHERE id = ?", (item["owner_id"],))
    if driver is not None and driver.get("user_is_carrier"):
        raise ApiError(409, MSG_MERGED_DUPLICATE_CLOSED)


def find_item(conn, owner_type: str, owner_id: int, code: str) -> dict:
    row = _row(
        conn,
        "SELECT * FROM checklist_items WHERE owner_type = ? AND owner_id = ? AND code = ?",
        (owner_type, owner_id, code),
    )
    if row is None:
        raise ApiError(404, f"Пункт {code} не найден.")
    return row


def _consent_active(flag, status) -> bool:
    """Согласие одного человека действует: флаг 1 и статус не needs_reconfirm / revoked.

    Свежие строки без явного статуса ('none' / '') с флагом 1 считаются действующими
    (совместимость с данными до миграции и с прямой записью consent=1).
    """
    if not flag:
        return False
    return (status or "").strip().lower() not in INACTIVE_CONSENT_STATUSES


def _carrier_own_consent(carrier: dict | None) -> bool:
    """Личное согласие перевозчика (ИП / самозанятого), без чужих водителей."""
    if not carrier:
        return False
    return _consent_active(_col(carrier, "pd_consent", 0), _col(carrier, "pd_consent_status", ""))


def _driver_own_consent(driver: dict | None) -> bool:
    """Личное согласие именно этого водителя."""
    if not driver:
        return False
    return _consent_active(_col(driver, "consent", 0), _col(driver, "consent_status", ""))


def driver_has_pd_consent(conn, carrier: dict | None, driver: dict | None) -> bool:
    """Согласие на ПДн конкретного водителя (N1-3: по каждому человеку отдельно).

    Своё согласие водителя открывает только его паспорт. Согласие другого водителя и согласие
    перевозчика наёмного водителя (user_is_carrier = 0) не открывают. Если водитель — сам
    перевозчик (user_is_carrier = 1), это одно физическое лицо: допускается и его личное
    согласие на карточке перевозчика.
    """
    if not driver:
        return False
    if _driver_own_consent(driver):
        return True
    if driver.get("user_is_carrier") and carrier:
        same_carrier = driver.get("carrier_id") is None or int(driver["carrier_id"]) == int(carrier["id"])
        return same_carrier and _carrier_own_consent(carrier)
    return False


def carrier_has_pd_consent(conn, carrier: dict | None) -> bool:
    """Согласие перевозчика на ПДн (паспорт ИП / самозанятого).

    Своё согласие перевозчика либо согласие его самого за рулём (user_is_carrier = 1).
    Согласие наёмных водителей паспорт перевозчика не открывает.
    """
    if not carrier:
        return False
    if _carrier_own_consent(carrier):
        return True
    rows = conn.execute(
        "SELECT * FROM drivers WHERE carrier_id = ? AND user_is_carrier = 1 ORDER BY id",
        (carrier["id"],),
    ).fetchall()
    return any(_driver_own_consent(dict(row)) for row in rows)


def has_pd_consent(conn, carrier: dict, item: dict, driver: dict | None = None) -> bool:
    if item["code"] not in PASSPORT_CODES:
        return True
    if item["owner_type"] == "driver":
        # Только согласие владельца пункта. Чужой `driver` из аргумента не подходит.
        if driver is None or int(driver.get("id", -1)) != int(item["owner_id"]):
            driver = _row(conn, "SELECT * FROM drivers WHERE id = ?", (item["owner_id"],))
        return driver_has_pd_consent(conn, carrier, driver)
    if item["owner_type"] == "carrier":
        return carrier_has_pd_consent(conn, carrier)
    return False


def passport_file_read_allowed(conn, file_row: dict) -> bool:
    """Можно ли отдать сохранённый файл. Паспортные файлы — только при действующем согласии владельца."""
    kind = clean(file_row.get("file_kind"), 40).lower()
    if kind not in PASSPORT_FILE_KINDS:
        return True
    owner_kind = file_row.get("owner_kind")
    owner_id = file_row.get("owner_id")
    if owner_id is None:
        return False
    if owner_kind == "driver":
        driver = _row(conn, "SELECT * FROM drivers WHERE id = ?", (owner_id,))
        if driver is None:
            return False
        carrier = _row(conn, "SELECT * FROM carriers WHERE id = ?", (driver["carrier_id"],))
        return driver_has_pd_consent(conn, carrier, driver)
    if owner_kind == "carrier":
        carrier = _row(conn, "SELECT * FROM carriers WHERE id = ?", (owner_id,))
        return carrier_has_pd_consent(conn, carrier)
    return False


def license_file_read_allowed(conn, file_row: dict) -> bool:
    """ВУ отдаём, пока согласие владельца-водителя не в needs_reconfirm / revoked (ADR-E §2.4).

    Владелец не найден (не водитель, нет строки) — закрыто.
    """
    kind = clean(file_row.get("file_kind"), 40).lower()
    if kind not in LICENSE_FILE_KINDS:
        return True
    if file_row.get("owner_kind") != "driver" or file_row.get("owner_id") is None:
        return False
    driver = _row(conn, "SELECT consent_status FROM drivers WHERE id = ?", (file_row["owner_id"],))
    if driver is None:
        return False
    return (driver.get("consent_status") or "").strip().lower() not in INACTIVE_CONSENT_STATUSES


def pd_file_read_allowed(conn, file_row: dict) -> bool:
    """Паспорт — при действующем согласии владельца, ВУ — пока согласие не needs_reconfirm / revoked."""
    return passport_file_read_allowed(conn, file_row) and license_file_read_allowed(conn, file_row)


def require_pd_file_readable(conn, file_row: dict) -> None:
    """403, если файл с ПДн (паспорт или ВУ) нельзя отдать при текущем статусе согласия владельца."""
    if not passport_file_read_allowed(conn, file_row):
        raise ApiError(403, MSG_PASSPORT_READ_CLOSED)
    if not license_file_read_allowed(conn, file_row):
        raise ApiError(403, MSG_LICENSE_READ_CLOSED)


# Алиас для старых импортов.
require_passport_file_readable = require_pd_file_readable


def driver_id_has_pd_consent(conn, driver_id) -> bool:
    """Действующее индивидуальное согласие водителя по его id (нет водителя или перевозчика — False)."""
    if driver_id is None or driver_id == "":
        return False
    driver = _row(conn, "SELECT * FROM drivers WHERE id = ?", (int(driver_id),))
    if driver is None:
        return False
    carrier = _row(conn, "SELECT * FROM carriers WHERE id = ?", (driver["carrier_id"],))
    return driver_has_pd_consent(conn, carrier, driver)


def require_kartochka_consent(conn, driver_id) -> None:
    """Карточка перевозчика включает паспортные реквизиты водителя: собирать только при согласии."""
    if not driver_id_has_pd_consent(conn, driver_id):
        raise ApiError(403, MSG_KARTOCHKA_NO_CONSENT)


def require_driver_passport_upload(conn, carrier_id: int, driver_id: int) -> None:
    """Старый маршрут загрузки паспорта: без действующего согласия этого водителя — 403."""
    carrier = _load_carrier(conn, carrier_id)
    driver = _own_driver(conn, carrier_id, driver_id)
    if not driver_has_pd_consent(conn, carrier, driver):
        raise ApiError(403, MSG_PASSPORT_UPLOAD_NO_CONSENT)


def _opt_driver_id(raw) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or isinstance(raw, float) or not str(raw).strip().isdigit() or int(str(raw).strip()) < 1:
        raise ApiError(422, "Некорректный идентификатор водителя.")
    return int(str(raw).strip())


def set_pd_consent(conn, carrier_id: int, payload: dict, moment: str | None = None) -> dict:
    """Согласие даёт каждый человек отдельно.

    С driver_id — только этот водитель (и перевозчик, если водитель сам за рулём: одно лицо).
    Без driver_id — только сам перевозчик, водители не трогаются. apply_to_driver запрещён.
    """
    moment = moment or now_iso()
    if "apply_to_driver" in payload:
        raise ApiError(422, MSG_APPLY_TO_DRIVER_FORBIDDEN)
    _load_carrier(conn, carrier_id)
    value = payload.get("pd_consent")
    if value in (None, ""):
        raise ApiError(422, "Нужно поле pd_consent.")
    flag = 1 if str(value).strip().lower() in {"1", "true", "yes", "on"} or value is True else 0
    status = "confirmed" if flag else "none"
    driver_id = _opt_driver_id(payload.get("driver_id"))
    if driver_id is not None:
        driver = _own_driver(conn, carrier_id, driver_id)
        conn.execute(
            """UPDATE drivers
               SET consent = ?, consent_status = ?,
                   consent_at = CASE WHEN ? = 1 THEN ? ELSE consent_at END,
                   consent_revoked_at = CASE WHEN ? = 1 THEN NULL ELSE consent_revoked_at END,
                   updated_at = ?
               WHERE id = ?""",
            (flag, status, flag, moment, flag, moment, driver_id),
        )
        if driver.get("user_is_carrier"):
            # Сам за рулём: водитель и перевозчик — одно физическое лицо. Наёмных не трогаем.
            conn.execute(
                """UPDATE carriers
                   SET pd_consent = ?, pd_consent_status = ?,
                       pd_consent_at = CASE WHEN ? = 1 THEN ? ELSE pd_consent_at END,
                       pd_consent_revoked_at = CASE WHEN ? = 1 THEN NULL ELSE pd_consent_revoked_at END,
                       updated_at = ?
                   WHERE id = ?""",
                (flag, status, flag, moment, flag, moment, carrier_id),
            )
    else:
        # Явное согласие перевозчика — confirmed (переводит из none / needs_reconfirm / revoked).
        conn.execute(
            """UPDATE carriers
               SET pd_consent = ?, pd_consent_status = ?,
                   pd_consent_at = CASE WHEN ? = 1 THEN ? ELSE pd_consent_at END,
                   pd_consent_revoked_at = CASE WHEN ? = 1 THEN NULL ELSE pd_consent_revoked_at END,
                   updated_at = ?
               WHERE id = ?""",
            (flag, status, flag, moment, flag, moment, carrier_id),
        )
    return card_view(conn, carrier_id, driver_id=driver_id, moment=moment)


def _training_condition() -> tuple[str, tuple]:
    return (
        "(c.note LIKE 'c1-training-%' OR c.inn LIKE '000000%' OR c.phone = ?)",
        (TRAINING_PHONE,),
    )


def migrate_legacy_consents_to_reconfirm(
    conn,
    *,
    batch_id: str | None = None,
    training_only: bool = True,
    moment: str | None = None,
    include_all_hired: bool = False,
) -> dict:
    """Унаследованные согласия наёмных водителей и перевозчиков (carriers.pd_consent) → needs_reconfirm.

    Обратимо: прежние значения пишутся в consent_migration_backup под batch_id (entity_type = 'driver' | 'carrier';
    откат — rollback_legacy_consents_migration). Идемпотентно: повтор ничего не находит.
    Поправка A3: по умолчанию только учебные данные; боевые — после PD_CONSENT_BLANK_APPROVED=1.
    Водителей «сам за рулём» (user_is_carrier = 1) не трогаем: их согласие личное. Перевозчика не трогаем,
    только если у него есть такой водитель с лично подтверждённым согласием (consent = 1 и 'confirmed').
    Явно подтверждённые (consent_status / pd_consent_status = 'confirmed') пропускаем; у водителей —
    если не include_all_hired.
    """
    if not training_only and not pd_consent_blank_approved():
        raise ApiError(403, "Прогон миграции согласий на боевых данных заблокирован до утверждения бланка ПДн.")
    moment = moment or now_iso()
    batch = clean(batch_id, 80) if batch_id else ""
    batch = batch or f"consent-reconfirm-{uuid.uuid4().hex[:12]}"
    scope_sql, scope_args = ("", ())
    if training_only:
        cond, scope_args = _training_condition()
        scope_sql = f" AND {cond}"
    hired_filter = "" if include_all_hired else " AND d.consent_status != 'confirmed'"
    rows = conn.execute(
        f"""SELECT d.* FROM drivers d JOIN carriers c ON c.id = d.carrier_id
            WHERE d.user_is_carrier = 0 AND d.consent = 1
              AND d.consent_status != 'needs_reconfirm'{hired_filter}{scope_sql}
            ORDER BY d.id""",
        scope_args,
    ).fetchall()
    migrated: list[int] = []
    for row in rows:
        driver = dict(row)
        conn.execute(
            """INSERT INTO consent_migration_backup (
                batch_id, entity_type, entity_id, prev_consent, prev_consent_status, prev_consent_at, migrated_at
            ) VALUES (?, 'driver', ?, ?, ?, ?, ?)""",
            (
                batch, driver["id"], int(driver["consent"] or 0),
                driver.get("consent_status") or "none", driver.get("consent_at") or "", moment,
            ),
        )
        conn.execute(
            "UPDATE drivers SET consent = 0, consent_status = 'needs_reconfirm', updated_at = ? WHERE id = ?",
            (moment, driver["id"]),
        )
        migrated.append(int(driver["id"]))
    preserved_rows = conn.execute(
        f"""SELECT d.id FROM drivers d JOIN carriers c ON c.id = d.carrier_id
            WHERE d.user_is_carrier = 1 AND d.consent = 1{scope_sql}
            ORDER BY d.id""",
        scope_args,
    ).fetchall()
    # Перевозчики (ИП / самозанятые) с унаследованным carriers.pd_consent = 1 без явного подтверждения.
    # Если у перевозчика есть водитель user_is_carrier = 1 с лично подтверждённым согласием
    # (consent = 1 AND consent_status = 'confirmed'), согласие личное и carriers.pd_consent не трогается.
    # Без такого подтверждения унаследованное pd_consent = 1 переводится в 0 / needs_reconfirm с бэкапом.
    carrier_rows = conn.execute(
        f"""SELECT c.* FROM carriers c
            WHERE c.pd_consent = 1
              AND c.pd_consent_status NOT IN ('confirmed', 'needs_reconfirm', 'revoked')
              AND NOT EXISTS (
                  SELECT 1 FROM drivers sd
                  WHERE sd.carrier_id = c.id AND sd.user_is_carrier = 1
                    AND sd.consent = 1 AND sd.consent_status = 'confirmed'
              ){scope_sql}
            ORDER BY c.id""",
        scope_args,
    ).fetchall()
    migrated_carriers: list[int] = []
    for row in carrier_rows:
        carrier = dict(row)
        conn.execute(
            """INSERT INTO consent_migration_backup (
                batch_id, entity_type, entity_id, prev_consent, prev_consent_status, prev_consent_at, migrated_at
            ) VALUES (?, 'carrier', ?, ?, ?, ?, ?)""",
            (
                batch, carrier["id"], int(carrier["pd_consent"] or 0),
                carrier.get("pd_consent_status") or "none", carrier.get("pd_consent_at") or "", moment,
            ),
        )
        conn.execute(
            "UPDATE carriers SET pd_consent = 0, pd_consent_status = 'needs_reconfirm', updated_at = ? WHERE id = ?",
            (moment, carrier["id"]),
        )
        migrated_carriers.append(int(carrier["id"]))
    return {
        "batch_id": batch,
        "migrated_drivers": migrated,
        "migrated_carriers": migrated_carriers,
        "preserved_self_driven": [int(row["id"]) for row in preserved_rows],
    }


def rollback_legacy_consents_migration(conn, batch_id: str, moment: str | None = None) -> dict:
    """Откат миграции по batch_id: возвращает consent / consent_status / consent_at и чистит снимок.

    Если человек уже заново подтвердил согласие после миграции (статус уже не needs_reconfirm),
    его новое согласие не затираем: запись попадает в skipped. Строки снимка batch удаляются.
    """
    moment = moment or now_iso()
    batch = clean(batch_id, 80)
    if not batch:
        raise ApiError(422, "Нужен batch_id.")
    rows = conn.execute(
        "SELECT * FROM consent_migration_backup WHERE batch_id = ? ORDER BY id",
        (batch,),
    ).fetchall()
    restored_drivers: list[int] = []
    restored_carriers: list[int] = []
    skipped: list[dict] = []
    for row in rows:
        saved = dict(row)
        entity_id = int(saved["entity_id"])
        if saved["entity_type"] == "driver":
            current = _row(conn, "SELECT consent_status FROM drivers WHERE id = ?", (entity_id,))
            if current is None or current["consent_status"] != "needs_reconfirm":
                skipped.append({"entity_type": "driver", "entity_id": entity_id})
                continue
            conn.execute(
                "UPDATE drivers SET consent = ?, consent_status = ?, consent_at = ?, updated_at = ? WHERE id = ?",
                (saved["prev_consent"], saved["prev_consent_status"], saved["prev_consent_at"], moment, entity_id),
            )
            restored_drivers.append(entity_id)
        elif saved["entity_type"] == "carrier":
            current = _row(conn, "SELECT pd_consent_status FROM carriers WHERE id = ?", (entity_id,))
            if current is None or current["pd_consent_status"] != "needs_reconfirm":
                skipped.append({"entity_type": "carrier", "entity_id": entity_id})
                continue
            conn.execute(
                "UPDATE carriers SET pd_consent = ?, pd_consent_status = ?, pd_consent_at = ?, updated_at = ? WHERE id = ?",
                (saved["prev_consent"], saved["prev_consent_status"], saved["prev_consent_at"], moment, entity_id),
            )
            restored_carriers.append(entity_id)
    conn.execute("DELETE FROM consent_migration_backup WHERE batch_id = ?", (batch,))
    return {
        "batch_id": batch,
        "restored_drivers": restored_drivers,
        "restored_carriers": restored_carriers,
        "skipped": skipped,
    }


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
    if status in HUMAN_STATUSES and (not allow_green or not is_human_actor(actor)):
        raise ApiError(403, "Зелёную галочку и отклонение ставит только человек.")
    _assert_not_merged_duplicate(conn, item)
    if status in HUMAN_STATUSES:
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
    _assert_not_merged_duplicate(conn, item)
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
    if status not in STATUSES:
        raise ApiError(422, "Неизвестный статус пункта.")
    if status in HUMAN_STATUSES and not is_human_actor(actor):
        raise ApiError(403, "Зелёную галочку и отклонение ставит только человек.")
    item = _item_row(conn, item_id)
    _assert_not_merged_duplicate(conn, item)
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
    explicit_driver = driver_id is not None
    vehicle_id, driver_id = _default_ids(conn, carrier_id, vehicle_id, driver_id)
    vehicle = _own_vehicle(conn, carrier_id, vehicle_id) if vehicle_id else None
    driver = _own_driver(conn, carrier_id, driver_id) if driver_id else None
    self_driven = bool(driver and driver.get("user_is_carrier"))
    carrier_pd = carrier_has_pd_consent(conn, carrier)
    driver_pd = bool(driver and driver_has_pd_consent(conn, carrier, driver))
    items = _items_for(conn, "carrier", carrier_id)
    if vehicle_id:
        items.extend(_items_for(conn, "vehicle", vehicle_id))
    if driver_id:
        driver_items = _items_for(conn, "driver", driver_id)
        if self_driven:
            # Дубли V-PASSPORT / V-PHONE скрыты из items и counter; строки в БД не трогаем (required='no').
            driver_items = [item for item in driver_items if item["code"] not in MERGED_DRIVER_CODES]
        items.extend(driver_items)
    return {
        "carrier_id": carrier_id,
        "vehicle_id": vehicle_id,
        "driver_id": driver_id,
        "name": carrier.get("name") or "",
        "kind": carrier.get("kind") or "",
        "kind_label": {"ip": "ИП", "ooo": "ООО", "self_employed": "Самозанятый"}.get(carrier.get("kind") or "", ""),
        "self_driven": self_driven,
        # Контекст явно выбранного водителя — его согласие; иначе — согласие перевозчика.
        # Чужие водители в эту сводку не подмешиваются.
        "pd_consent": driver_pd if explicit_driver else carrier_pd,
        "carrier_pd_consent": carrier_pd,
        "driver_pd_consent": driver_pd,
        "driver_consent_status": (driver.get("consent_status") or "none") if driver else "",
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
        # До sync/find_item: для self_driven дубль всегда 409, а не 404.
        _assert_not_merged_duplicate(conn, {"owner_type": "driver", "owner_id": owner_id, "code": code})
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
        # Боевые паспорта — только после утверждения бланка; на учебной карточке — только синтетический файл.
        require_passport_blank_approved(carrier, filename, blob)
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
    _assert_not_merged_duplicate(conn, item)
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
    _assert_not_merged_duplicate(conn, item)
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
            name, kind, inn, ogrn, phone, email, note, pd_consent, pd_consent_at, is_training,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', 1, ?, ?)""",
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

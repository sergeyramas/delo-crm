"""Бизнес-логика контракта ``/s/driver/*`` (driver-api-v1, N3-2 / W3).

Модуль работает только с уже проверенным запросом: сервисный секрет, фиче-флаги,
JSON, ``max_user_id``, live-барьер и BLOCKER 1 проверяются в ``app/api.py`` до вызова.
Здесь — валидация полей, бизнес-гейты и запись в SQLite.

Инварианты, которые держатся на всех маршрутах:
* сервис никогда не ставит ``green`` / ``rejected`` и не трогает ``ati_absent``;
* согласие только личное: ``apply_to_driver`` запрещён;
* паспорт/ВУ без действующего личного согласия (B03) не принимаются;
* пока ``PD_CONSENT_BLANK_APPROVED != "1"``, у учебной карточки принимается только
  точный ``TRAINING_PNG`` (по sha256), реальные сканы и неучебные карточки — 403;
* идемпотентность: одинаковый ключ + одинаковое тело → replay, другое тело → 409.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re

from app.checklist import (
    INACTIVE_CONSENT_STATUSES,
    ITEM_DEFS,
    MSG_MERGED_DUPLICATE_CLOSED,
    PASSPORT_CODES,
    TRAINING_PNG,
    apply_system_status,
    driver_has_pd_consent,
    require_passport_blank_approved,
    resolve_item_owner,
    sync_carrier_items,
)
from app.logic import ApiError

CONTRACT = "driver-api-v1"
MAX_USER_ID = 9999999999999999999
SQLITE_MAX_INT = (1 << 63) - 1
ROLES = frozenset({"driver", "carrier", "carrier_driver"})
SOURCES = frozenset({"max_bot", "web", "manual"})
PD_SCAN_CODES = PASSPORT_CODES | {"V-LICENSE"}
MANUAL_STATUSES = frozenset({"green", "rejected"})
TRAINING_SHA256 = hashlib.sha256(TRAINING_PNG).hexdigest()

_SHA256_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_CODE_RE = re.compile(r"[A-Z0-9-]{1,32}", re.ASCII)


class DriverApiError(Exception):
    """Ошибка контракта: код и текст отдаются в едином формате ``ok=false``."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _error(status: int, code: str, message: str) -> DriverApiError:
    return DriverApiError(status, code, message)


def _forbidden(payload: dict) -> None:
    """BLOCKER 1 + apply_to_driver: защита на уровне бизнес-модуля.

    В ``app/api.py`` те же проверки выполняются раньше (до бизнес-гейтов), здесь —
    defence in depth, чтобы прямой вызов обработчика не мог обойти инвариант.
    """
    if isinstance(payload.get("status"), str) and payload["status"] in MANUAL_STATUSES:
        raise _error(
            403,
            "manual_status_forbidden",
            "Статусы green/rejected ставит только человек в /api/*, не сервис.",
        )
    if "ati_absent" in payload:
        raise _error(
            403,
            "ati_absent_forbidden",
            "Отметку «кода ATI нет» ставит только человек в /api/*, не сервис.",
        )
    if "apply_to_driver" in payload:
        raise _error(
            422,
            "apply_to_driver_forbidden",
            "apply_to_driver запрещён: согласие даёт только сам субъект ПДн.",
        )


# --- Валидация полей -------------------------------------------------------


def _require_str(payload: dict, name: str, code: str, *, minimum: int = 1, maximum: int = 255) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        raise _error(422, code, f"{name} — строка длиной {minimum}..{maximum}.")
    return value


def _optional_positive_int(payload: dict, name: str, code: str) -> int | None:
    if name not in payload or payload.get(name) is None:
        return None
    value = payload.get(name)
    if type(value) is not int or value <= 0 or value > SQLITE_MAX_INT:
        raise _error(422, code, f"{name} — целое число больше нуля.")
    return value


def _require_sha256(payload: dict, name: str, code: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise _error(422, code, f"{name} — 64 hex-символа в нижнем регистре.")
    return value


def _require_bool(payload: dict, name: str, code: str, *, default: bool | None = None) -> bool:
    if name not in payload:
        if default is None:
            raise _error(422, code, f"{name} — обязательное булево значение.")
        return default
    value = payload.get(name)
    if type(value) is not bool:
        raise _error(422, code, f"{name} — только true/false.")
    return value


# --- Идемпотентность -------------------------------------------------------


def _request_hash(route: str, payload: dict) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    material = f"{CONTRACT}\n{route}\n{canonical}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def idempotency_conflict(row: dict | None, route: str, payload: dict) -> bool:
    """Строка ``driver_idempotency`` относится к другому маршруту или другому телу.

    Нужна до валидации тела: использованный ключ с изменившимся запросом — это
    ``409 idempotency_conflict``, а не ``422`` по полям нового тела.
    """
    if row is None:
        return False
    return not (
        row["route"] == route
        and hmac.compare_digest(row["request_hash"], _request_hash(route, payload))
    )


def _run_idempotent(conn, route: str, key: str, payload: dict, moment: str, action, recheck=None):
    """Выполнить действие под BEGIN IMMEDIATE с сохранением ответа по ключу.

    ``recheck`` вызывается при повторе с тем же телом: сохранённый ответ нельзя
    отдавать в обход текущих гейтов безопасности (привязка, согласие, бланк).
    """
    request_hash = _request_hash(route, payload)
    previous = conn.execute(
        "SELECT route, request_hash, response_json FROM driver_idempotency WHERE key = ?",
        (key,),
    ).fetchone()
    if previous is not None:
        same = previous["route"] == route and hmac.compare_digest(
            previous["request_hash"], request_hash
        )
        if not same:
            raise _error(
                409,
                "idempotency_conflict",
                "Idempotency-Key уже использован с другим запросом.",
            )
        if recheck is not None:
            recheck()
        saved = json.loads(previous["response_json"])
        saved["idempotent_replay"] = True
        return saved
    response = action()
    response.setdefault("idempotent_replay", False)
    conn.execute(
        """INSERT INTO driver_idempotency (
               key, route, request_hash, response_json, status_code, created_at
           ) VALUES (?, ?, ?, ?, 200, ?)""",
        (key, route, request_hash, json.dumps(response, ensure_ascii=False), moment),
    )
    return response


# --- Загрузка карточек -----------------------------------------------------


def _driver(conn, driver_id: int) -> dict:
    row = conn.execute("SELECT * FROM drivers WHERE id = ?", (driver_id,)).fetchone()
    if row is None:
        raise _error(422, "invalid_driver_id", "Водитель не найден.")
    return dict(row)


def _carrier(conn, carrier_id: int) -> dict:
    row = conn.execute("SELECT * FROM carriers WHERE id = ?", (carrier_id,)).fetchone()
    if row is None:
        raise _error(422, "invalid_carrier_id", "Перевозчик не найден.")
    return dict(row)


def _consent_status(driver: dict | None, carrier: dict | None) -> str:
    for row, flag_name, status_name in (
        (driver, "consent", "consent_status"),
        (carrier, "pd_consent", "pd_consent_status"),
    ):
        if not row:
            continue
        status = (row.get(status_name) or "").strip().lower()
        if bool(row.get(flag_name)) and status not in INACTIVE_CONSENT_STATUSES:
            return "active"
    for row, status_name in ((driver, "consent_status"), (carrier, "pd_consent_status")):
        if row and (row.get(status_name) or "").strip().lower() == "needs_reconfirm":
            return "needs_reconfirm"
    return "absent"


def _active_consent_document(driver: dict, carrier: dict | None) -> tuple[str, str] | None:
    """Версия бланка и sha256 того согласия, которое реально действует.

    Приоритет — личное согласие водителя; для «сам за рулём» допускается согласие
    на карточке перевозчика (то же физическое лицо). Чужое согласие сюда не попадает.
    """
    status = (driver.get("consent_status") or "").strip().lower()
    if bool(driver.get("consent")) and status not in INACTIVE_CONSENT_STATUSES:
        return (
            (driver.get("consent_version") or "").strip(),
            (driver.get("consent_document_sha256") or "").strip(),
        )
    if driver.get("user_is_carrier") and carrier is not None:
        carrier_status = (carrier.get("pd_consent_status") or "").strip().lower()
        if bool(carrier.get("pd_consent")) and carrier_status not in INACTIVE_CONSENT_STATUSES:
            return (
                (carrier.get("pd_consent_version") or "").strip(),
                (carrier.get("pd_consent_document_sha256") or "").strip(),
            )
    return None


def _binding(conn, max_user_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM driver_max_links WHERE max_user_id = ?", (str(max_user_id),)
    ).fetchone()
    return dict(row) if row is not None else None


def _digest_equal(left: str, right: str) -> bool:
    """Сравнение хешей без падения на не-ASCII мусоре из старых строк БД."""
    return hmac.compare_digest(
        left.encode("utf-8", "ignore"), right.encode("utf-8", "ignore")
    )


def _require_driver_binding(conn, max_user_id: int, driver: dict) -> None:
    """max_user_id должен быть привязан именно к этому водителю и его перевозчику.

    Иначе чужой MAX-пользователь мог бы записать согласие или документы на чужую
    карточку, зная только ``driver_id``. Привязка — единственное доказательство,
    что действие совершает сам субъект ПДн.
    """
    link = _binding(conn, max_user_id)
    if (
        link is None
        or link.get("driver_id") is None
        or int(link["driver_id"]) != int(driver["id"])
        or link.get("carrier_id") is None
        or int(link["carrier_id"]) != int(driver["carrier_id"])
    ):
        raise _error(
            403,
            "binding_mismatch",
            "max_user_id не привязан к этому водителю и перевозчику.",
        )


def _checklist_rows(conn, carrier_id: int, driver_id: int | None) -> list[dict]:
    parts = [
        "(owner_type = 'carrier' AND owner_id = ?)",
        "(owner_type = 'vehicle' AND owner_id IN (SELECT id FROM vehicles WHERE carrier_id = ?))",
    ]
    args: list[int] = [carrier_id, carrier_id]
    if driver_id is not None:
        parts.append("(owner_type = 'driver' AND owner_id = ?)")
        args.append(driver_id)
    rows = conn.execute(
        f"SELECT code, status, required FROM checklist_items WHERE {' OR '.join(parts)} ORDER BY id",
        tuple(args),
    ).fetchall()
    return [dict(row) for row in rows]


# --- GET /s/driver/status --------------------------------------------------


def status(conn, max_user_id: int, moment: str) -> dict:
    """Сводка допуска по привязке MAX-пользователя. Никаких ПДн и файлов."""
    link = conn.execute(
        "SELECT * FROM driver_max_links WHERE max_user_id = ?", (str(max_user_id),)
    ).fetchone()
    if link is None:
        return {
            "ok": True,
            "contract": CONTRACT,
            "max_user_id": max_user_id,
            "carrier_id": None,
            "driver_id": None,
            "self_driven": False,
            "checklist": {"green": 0, "total": 0},
            "consent_status": "absent",
            "documents": [],
            "ati_absent": False,
            "bound": False,
        }

    carrier_id = link["carrier_id"]
    driver_id = link["driver_id"]
    carrier = _carrier(conn, int(carrier_id)) if carrier_id else None
    driver = _driver(conn, int(driver_id)) if driver_id else None
    if carrier is None:
        return {
            "ok": True,
            "contract": CONTRACT,
            "max_user_id": max_user_id,
            "carrier_id": None,
            "driver_id": driver_id,
            "self_driven": bool(link["self_driven"]),
            "checklist": {"green": 0, "total": 0},
            "consent_status": _consent_status(driver, None),
            "documents": [],
            "ati_absent": False,
            "bound": True,
        }

    sync_carrier_items(conn, int(carrier_id), moment)
    if driver_id:
        # Та же сводка, что видит диспетчер в карточке: один водитель и первое ТС.
        from app.checklist import card_view

        view = card_view(conn, int(carrier_id), driver_id=int(driver_id), moment=moment)
        counter = view["counter"]
        items = view["items"]
        self_driven = bool(view["self_driven"])
    else:
        rows = _checklist_rows(conn, int(carrier_id), None)
        required = [row for row in rows if row["required"] == "yes"]
        counter = {"x": sum(1 for row in required if row["status"] == "green"), "n": len(required)}
        items = rows
        self_driven = bool(link["self_driven"])
    documents = list(
        dict.fromkeys(item["code"] for item in items if item["status"] not in {"", "empty"})
    )
    effective_self_driven = self_driven or bool(driver and driver.get("user_is_carrier"))
    if driver is None:
        # Привязка самого перевозчика: субъект ПДн — перевозчик.
        consent_status = _consent_status(None, carrier)
    elif effective_self_driven:
        # «Сам за рулём» — одно физическое лицо, согласие на карточке перевозчика допустимо.
        consent_status = _consent_status(driver, carrier)
    else:
        # Наёмный водитель: только его личное согласие, согласие перевозчика не считается.
        consent_status = _consent_status(driver, None)
    return {
        "ok": True,
        "contract": CONTRACT,
        "max_user_id": max_user_id,
        "carrier_id": int(carrier_id),
        "driver_id": int(driver_id) if driver_id else None,
        "self_driven": effective_self_driven,
        "checklist": {"green": counter["x"], "total": counter["n"]},
        "consent_status": consent_status,
        "documents": documents,
        "ati_absent": bool(carrier.get("ati_absent")),
        "bound": True,
    }


# --- Подпись приглашения ---------------------------------------------------


def _invite_proof_material(payload: dict) -> bytes:
    """Каноническая строка ``invite_id|max_user_id|carrier_id|driver_id``.

    Отсутствующая часть (ключа нет или ``None``) — пустая. Подпись — HMAC-SHA256
    в hex по этой строке ключом ``DRIVER_INVITE_SIGNING_SECRET``.
    """
    parts = []
    for name in ("invite_id", "max_user_id", "carrier_id", "driver_id"):
        value = payload.get(name)
        parts.append("" if value is None else str(value))
    return "|".join(parts).encode("utf-8")


def _verify_invite_proof(payload: dict, secret: str, header_proof: str) -> None:
    """Подпись приглашения обязательна, когда на сервере задан ключ (fail-closed)."""
    if not secret:
        return
    body_proof = payload.get("invite_proof")
    proof = header_proof or (body_proof if isinstance(body_proof, str) else "")
    candidate = proof.strip().lower().encode("utf-8", "ignore") if isinstance(proof, str) else b""
    expected = hmac.new(
        secret.encode("utf-8"), _invite_proof_material(payload), hashlib.sha256
    ).hexdigest()
    if not candidate or not hmac.compare_digest(candidate, expected.encode("ascii")):
        raise _error(
            403,
            "invite_proof_invalid",
            "Приглашение без действующей подписи (X-Invite-Proof / invite_proof).",
        )


# --- POST /s/driver/bind ---------------------------------------------------


def bind(
    conn,
    payload: dict,
    key: str,
    moment: str,
    *,
    invite_proof: str = "",
    invite_signing_secret: str = "",
) -> dict:
    _forbidden(payload)
    # Проверка подписи — до идемпотентности: replay не должен обходить trust boundary.
    _verify_invite_proof(payload, invite_signing_secret, invite_proof)

    def action() -> dict:
        role = payload.get("role")
        if not isinstance(role, str) or role not in ROLES:
            raise _error(422, "invalid_role", "role — driver, carrier или carrier_driver.")
        invite_id = _require_str(payload, "invite_id", "invalid_invite_id", maximum=128)
        if any(ord(ch) < 32 for ch in invite_id):
            raise _error(422, "invalid_invite_id", "invite_id содержит управляющие символы.")
        carrier_id = _optional_positive_int(payload, "carrier_id", "invalid_carrier_id")
        driver_id = _optional_positive_int(payload, "driver_id", "invalid_driver_id")
        # Значение из JSON только валидируется по типу и НЕ используется: заявленное
        # self_driven=true не может объявить наёмного водителя «самим за рулём» и через
        # это распространить его согласие на карточку перевозчика.
        requested_self_driven = _require_bool(
            payload, "self_driven", "invalid_self_driven", default=False
        )
        max_user_id = payload["max_user_id"]
        # SQLite INTEGER — знаковый 64-бит, а контракт допускает 19 цифр (до 9999999999999999999).
        # Поэтому ключ привязки хранится TEXT, а в ответе остаётся числом.
        user_key = str(max_user_id)

        driver = _driver(conn, driver_id) if driver_id is not None else None
        if driver is not None:
            own_carrier = int(driver["carrier_id"])
            if carrier_id is None:
                carrier_id_value = own_carrier
            elif carrier_id != own_carrier:
                raise _error(422, "invalid_carrier_id", "Водитель принадлежит другому перевозчику.")
            else:
                carrier_id_value = carrier_id
        else:
            carrier_id_value = carrier_id
        carrier = _carrier(conn, carrier_id_value) if carrier_id_value is not None else None

        used = conn.execute(
            "SELECT max_user_id FROM driver_max_links WHERE invite_id = ? AND max_user_id != ?",
            (invite_id, user_key),
        ).fetchone()
        if used is not None:
            raise _error(409, "invite_already_used", "Приглашение уже использовано другой привязкой.")

        # self_driven берём строго из БД карточки: признак «сам за рулём» — это
        # drivers.user_is_carrier, который выставляет человек в /api/*, а не тело запроса.
        if driver is not None:
            self_driven = bool(driver.get("user_is_carrier"))
            driver_id_value: int | None = int(driver["id"])
        else:
            existing = None
            if carrier is not None:
                existing = conn.execute(
                    "SELECT id FROM drivers WHERE carrier_id = ? AND user_is_carrier = 1 ORDER BY id LIMIT 1",
                    (int(carrier["id"]),),
                ).fetchone()
            self_driven = existing is not None
            driver_id_value = int(existing["id"]) if existing is not None else None

        if requested_self_driven and not self_driven:
            # Запрос не может сам назначить «сам за рулём»: признак выставляет человек
            # в карточке (/api/*), иначе согласие водителя утекло бы на перевозчика.
            raise _error(
                409,
                "self_driven_conflict",
                "Признак «сам за рулём» берётся только из карточки и запросом не задаётся.",
            )

        previous = conn.execute(
            "SELECT * FROM driver_max_links WHERE max_user_id = ?", (user_key,)
        ).fetchone()
        binding_carrier = int(carrier["id"]) if carrier is not None else None
        if driver_id_value is not None:
            # Один водитель — одна привязка: иначе второй MAX-пользователь получил бы
            # право писать согласие и документы на чужую карточку.
            taken = conn.execute(
                "SELECT max_user_id FROM driver_max_links WHERE driver_id = ? AND max_user_id != ?",
                (driver_id_value, user_key),
            ).fetchone()
            if taken is not None:
                raise _error(
                    409,
                    "binding_conflict",
                    "Водитель уже привязан к другому MAX-пользователю.",
                )
        if previous is not None:
            same = (
                previous["carrier_id"] == binding_carrier
                and previous["driver_id"] == driver_id_value
                and int(previous["self_driven"]) == int(self_driven)
            )
            if not same:
                raise _error(
                    409,
                    "binding_conflict",
                    "MAX-пользователь уже привязан к другой карточке.",
                )
            conn.execute(
                "UPDATE driver_max_links SET role = ?, invite_id = ?, updated_at = ? WHERE max_user_id = ?",
                (role, invite_id, moment, user_key),
            )
        else:
            conn.execute(
                """INSERT INTO driver_max_links (
                       max_user_id, carrier_id, driver_id, role, self_driven, invite_id,
                       created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    user_key,
                    binding_carrier,
                    driver_id_value,
                    role,
                    1 if self_driven else 0,
                    invite_id,
                    moment,
                    moment,
                ),
            )
        return {
            "ok": True,
            "contract": CONTRACT,
            "binding": {
                "max_user_id": max_user_id,
                "carrier_id": binding_carrier,
                "driver_id": driver_id_value,
                "self_driven": self_driven,
            },
        }

    return _run_idempotent(conn, "/s/driver/bind", key, payload, moment, action)


# --- POST /s/driver/consent ------------------------------------------------


def consent(conn, payload: dict, key: str, moment: str) -> dict:
    _forbidden(payload)

    def action() -> dict:
        driver_id = payload.get("driver_id")
        if type(driver_id) is not int or driver_id <= 0 or driver_id > SQLITE_MAX_INT:
            raise _error(422, "invalid_driver_id", "driver_id — целое число больше нуля.")
        if not _require_bool(payload, "consent", "consent_required"):
            raise _error(422, "consent_required", "Согласие фиксируется только при consent=true.")
        version = _require_str(payload, "consent_version", "invalid_consent_version", maximum=64).strip()
        if not version or any(ord(ch) < 32 for ch in version):
            raise _error(422, "invalid_consent_version", "consent_version — непустая строка без управляющих символов.")
        document_sha256 = _require_sha256(payload, "document_sha256", "invalid_document_sha256")
        source = payload.get("source")
        if not isinstance(source, str) or source not in SOURCES:
            raise _error(422, "invalid_source", "source — max_bot, web или manual.")

        driver = _driver(conn, driver_id)
        # Согласие даёт только сам субъект: MAX-пользователь должен быть привязан
        # именно к этому водителю и перевозчику.
        _require_driver_binding(conn, payload["max_user_id"], driver)
        status = (driver.get("consent_status") or "").strip().lower()
        already = bool(driver.get("consent")) and status not in INACTIVE_CONSENT_STATUSES
        stored_version = (driver.get("consent_version") or "").strip()
        stored_sha = (driver.get("consent_document_sha256") or "").strip()
        # Старое consent=1 без версии бланка и хеша НЕ считается действующим: иначе
        # needs_reconfirm было бы нечем закрыть. /consent дописывает оба поля.
        if already and stored_version and stored_sha:
            same_document = stored_version == version and _digest_equal(stored_sha, document_sha256)
            if same_document:
                raise _error(
                    409,
                    "b03_already_active",
                    "Личное согласие уже действует с этой версией бланка.",
                )
            raise _error(
                409,
                "b03_already_active",
                "Личное согласие уже действует; для новой версии нужно подтверждение субъекта.",
            )
        conn.execute(
            """UPDATE drivers
               SET consent = 1, consent_status = 'confirmed', consent_at = ?,
                   consent_revoked_at = NULL, consent_version = ?,
                   consent_document_sha256 = ?, updated_at = ?
               WHERE id = ?""",
            (moment, version, document_sha256, moment, driver_id),
        )
        if driver.get("user_is_carrier"):
            # «Сам за рулём» — одно физическое лицо: личное согласие открывает и его паспорт
            # на карточке перевозчика. Наёмных водителей это не касается.
            conn.execute(
                """UPDATE carriers
                   SET pd_consent = 1, pd_consent_status = 'confirmed', pd_consent_at = ?,
                       pd_consent_revoked_at = NULL, pd_consent_version = ?,
                       pd_consent_document_sha256 = ?, updated_at = ?
                   WHERE id = ?""",
                (moment, version, document_sha256, moment, int(driver["carrier_id"])),
            )
        return {
            "ok": True,
            "contract": CONTRACT,
            "driver_id": driver_id,
            "consent_status": "active",
            "consent_version": version,
            "document_sha256": document_sha256,
            "recorded_at": moment,
        }

    def recheck() -> None:
        # Повтор с тем же ключом не отдаёт старый 200, если привязку сняли или согласие отозвали.
        drv = _driver(conn, payload["driver_id"])
        _require_driver_binding(conn, payload["max_user_id"], drv)
        st = (drv.get("consent_status") or "").strip().lower()
        if not bool(drv.get("consent")) or st in INACTIVE_CONSENT_STATUSES:
            raise _error(
                403,
                "needs_reconfirm",
                "Согласие отозвано или неактивно; требуется новое подтверждение субъекта.",
            )

    return _run_idempotent(
        conn, "/s/driver/consent", key, payload, moment, action, recheck
    )


# --- POST /s/driver/documents ---------------------------------------------


def _document_gates(
    conn,
    payload: dict,
    driver_id: int,
    code: str,
    filename: str,
    document_sha256: str,
    *,
    replay: bool = False,
) -> tuple[dict, dict]:
    """Текущие гейты приёма документа: привязка, B03, бланк паспорта/ВУ.

    Вызывается и при первом приёме, и при идемпотентном повторе: сохранённый 200
    не должен обходить отзыв согласия, снятую привязку или выключенный флаг
    PD_CONSENT_BLANK_APPROVED. При повторе отозванное согласие — это ``403``
    (нужно повторное подтверждение), а не ``409``: старый ответ уже недействителен.
    """
    driver = _driver(conn, driver_id)
    carrier = _carrier(conn, int(driver["carrier_id"]))
    # Документы принимаются только от самого субъекта: MAX-пользователь должен быть
    # привязан именно к этому водителю и перевозчику.
    _require_driver_binding(conn, payload["max_user_id"], driver)
    if not driver_has_pd_consent(conn, carrier, driver):
        if replay:
            raise _error(
                403,
                "needs_reconfirm",
                "Согласие на ПДн отозвано — нужно повторное подтверждение субъекта.",
            )
        raise _error(
            409,
            "b03_consent_required",
            "Документы принимаются только после личного согласия на ПДн (B03).",
        )
    if code in PD_SCAN_CODES:
        # Старого consent=1 недостаточно: нужно согласие с версией бланка и хешем
        # подписанного документа, иначе принимается только учебный шаблон.
        consent_document = _active_consent_document(driver, carrier)
        if consent_document is None or not consent_document[0] or not consent_document[1]:
            raise _error(
                403,
                "needs_reconfirm",
                "Паспорт/ВУ принимаются только при согласии с версией бланка и "
                "хешем подписанного документа (нужно повторное подтверждение).",
            )
        # Содержимое не передаётся: учебный шаблон проверяем по точному sha256.
        blob = TRAINING_PNG if hmac.compare_digest(document_sha256, TRAINING_SHA256) else None
        try:
            require_passport_blank_approved(carrier, filename, blob)
        except ApiError as exc:
            raise _error(403, "pd_blank_not_approved", exc.message) from exc
    return driver, carrier


def documents(conn, payload: dict, key: str, moment: str) -> dict:
    _forbidden(payload)

    def action() -> dict:
        driver_id = payload.get("driver_id")
        if type(driver_id) is not int or driver_id <= 0 or driver_id > MAX_USER_ID:
            raise _error(422, "invalid_driver_id", "driver_id — целое число больше нуля.")
        code = payload.get("code")
        if not isinstance(code, str) or code not in ITEM_DEFS or _CODE_RE.fullmatch(code) is None:
            raise _error(422, "invalid_code", "code — известный код пункта C1.")
        filename = _require_str(payload, "filename", "invalid_filename", maximum=255)
        if "/" in filename or "\\" in filename or any(ord(ch) < 32 for ch in filename):
            raise _error(422, "invalid_filename", "filename не должен содержать путь.")
        document_sha256 = _require_sha256(payload, "sha256", "invalid_sha256")

        driver, carrier = _document_gates(
            conn, payload, driver_id, code, filename, document_sha256
        )

        cur = conn.execute(
            """INSERT INTO driver_document_meta (
                   max_user_id, driver_id, code, filename, sha256, item_status, created_at
               ) VALUES (?, ?, ?, ?, ?, 'review', ?)""",
            (str(payload["max_user_id"]), driver_id, code, filename, document_sha256, moment),
        )
        file_id = int(cur.lastrowid)
        try:
            item = resolve_item_owner(conn, int(carrier["id"]), code, None, driver_id)
            updated = apply_system_status(
                conn,
                item["id"],
                "review",
                moment=moment,
                source="driver_api",
                file_id=None,
            )
        except ApiError as exc:
            if exc.message == MSG_MERGED_DUPLICATE_CLOSED:
                raise _error(409, "self_driven_conflict", exc.message) from exc
            if exc.status == 409 and "соглас" in exc.message.lower():
                raise _error(409, "b03_consent_required", exc.message) from exc
            if exc.status == 404:
                raise _error(422, "invalid_code", exc.message) from exc
            if exc.status == 409:
                raise _error(409, "document_locked", exc.message) from exc
            raise _error(exc.status, "invalid_code", exc.message) from exc
        return {
            "ok": True,
            "contract": CONTRACT,
            "file_id": file_id,
            "code": code,
            "item_status": updated["status"],
            "sha256": document_sha256,
        }

    def recheck() -> None:
        # Повтор с тем же ключом проходит текущие гейты: отозванное согласие,
        # снятая привязка или выключенный бланк дают 403, а не старый 200.
        code = payload["code"]
        _document_gates(
            conn,
            payload,
            payload["driver_id"],
            code,
            payload["filename"],
            payload["sha256"],
            replay=True,
        )

    return _run_idempotent(
        conn, "/s/driver/documents", key, payload, moment, action, recheck
    )

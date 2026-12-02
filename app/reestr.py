"""Реестр заявок: 17 полей, стадии, журнал, выборка.

Время полей реестра — Москва (+03:00). `now_iso()` в `app/domain.py`
даёт локальные часы без зоны и здесь не меняется: для реестра своя
`now_msk_iso()`. Запись идёт в уже открытом соединении, без вложенного `tx()`.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone

from app.domain import LIST_PAGE_MAX, LIST_PAGE_SIZE
from app.logic import ApiError, canonical_number
from app.reestr_view import QUERY_MAX, case_query_matches, check_sort, sort_rows

MSK = timezone(timedelta(hours=3))

# 17 полей Андрея. Служебные mirror_sent_at / tn_sent_at в Excel не идут.
FIELDS = (
    "f01_order_no",
    "f02_order_date",
    "f03_customer",
    "f04_customer_inn",
    "f05_customer_addr",
    "f06_route",
    "f07_driver",
    "f08_vehicle",
    "f09_amount_rub",
    "f10_payment",
    "f11_postal_addr",
    "f12_ext_id",
    "f13_carrier",
    "f14_carrier_inn",
    "f15_our_order_no",
    "f15_our_order_date",
    "f16_requests",
    "f17_tn_sent",
)

TEXT_FIELDS = (
    "f01_order_no",
    "f02_order_date",
    "f03_customer",
    "f04_customer_inn",
    "f05_customer_addr",
    "f06_route",
    "f07_driver",
    "f08_vehicle",
    "f10_payment",
    "f11_postal_addr",
    "f12_ext_id",
    "f13_carrier",
    "f14_carrier_inn",
    "f15_our_order_no",
    "f15_our_order_date",
    "f16_requests",
    "tn_sent_at",
    "mirror_sent_at",
)

DATE_FIELDS = {"f02_order_date", "f15_our_order_date"}
UNPARSED_FIELDS = set(TEXT_FIELDS) | {"f09_amount_rub"}
UNPARSED_FIELDS -= {"tn_sent_at", "mirror_sent_at"}

# Шлюз может прислать признаки зеркала и ТН. Стадию реестра снаружи не задают.
GATE_FIELDS = set(FIELDS) | {"tn_sent_at", "mirror_sent_at"}
MANUAL_FIELDS = set(FIELDS)

TEXT_LIMIT = 500

STAGES_REESTR = (
    {"code": "otkaz", "label": "Отказ"},
    {"code": "arhiv", "label": "Архив"},
    {"code": "tn_otpravleny", "label": "ТН отправлены"},
    {"code": "vygruzhen", "label": "Выгружен"},
    {"code": "v_puti", "label": "В пути"},
    {"code": "zerkalo", "label": "Зеркало перевозчику"},
    {"code": "otpravlena", "label": "Отправлена заказчику"},
    {"code": "podpisana", "label": "Подписана"},
    {"code": "prinyata", "label": "Принята"},
)
STAGE_CODES = tuple(item["code"] for item in STAGES_REESTR)
STAGE_LABELS = {item["code"]: item["label"] for item in STAGES_REESTR}

SETTING_DEFAULTS = {
    "close_hour": "19:00",
    "id_source": "case_number",
    "pair_mode_customer": "split",
    "pair_mode_ours": "joined",
    "default_period": "today",
}
SETTING_CHOICES = {
    "id_source": {"case_number", "ext_id", "manual"},
    "pair_mode_customer": {"split", "joined"},
    "pair_mode_ours": {"split", "joined"},
    "default_period": {"today", "all"},
}
CLOSE_HOUR_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

TAKEN_SKIP = {"prinyata", "otkaz"}


def now_msk(now=None) -> datetime:
    if now is None:
        return datetime.now(MSK).replace(microsecond=0)
    if isinstance(now, datetime):
        current = now.replace(microsecond=0)
        if current.tzinfo is None:
            return current.replace(tzinfo=MSK)
        return current.astimezone(MSK).replace(microsecond=0)
    if isinstance(now, str):
        text = now.strip()
        if not text:
            return datetime.now(MSK).replace(microsecond=0)
        current = datetime.fromisoformat(text)
        if current.tzinfo is None:
            current = current.replace(tzinfo=MSK)
        return current.astimezone(MSK).replace(microsecond=0)
    raise ApiError(422, "Время реестра должно быть датой.")


def now_msk_iso(now=None) -> str:
    return now_msk(now).isoformat(timespec="seconds")


def derive_reestr_stage(crm_stage: str, mirror_sent_at: str, tn_sent) -> str:
    """Первое совпадение сверху вниз. Зеркало и ТН — признаки, не стадии CRM."""
    if crm_stage == "otkaz":
        return "otkaz"
    if crm_stage == "originaly":
        return "arhiv"
    if int(tn_sent or 0) == 1:
        return "tn_otpravleny"
    if crm_stage == "dostavlen":
        return "vygruzhen"
    if crm_stage == "v_puti":
        return "v_puti"
    if (mirror_sent_at or "").strip():
        return "zerkalo"
    if crm_stage == "docs_sent":
        return "otpravlena"
    if crm_stage == "podpisany":
        return "podpisana"
    return "prinyata"


def _loads(raw: str, fallback):
    try:
        value = json.loads(raw or "")
    except (TypeError, json.JSONDecodeError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def log_change(conn, number: str, *, at: str, actor: str, via: str, field: str, old_value, new_value) -> None:
    conn.execute(
        """INSERT INTO reestr_log (number, at, actor, via, field, old_value, new_value)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (number, at, actor or "", via or "", field, _as_text(old_value), _as_text(new_value)),
    )


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def _valid_date(text: str) -> bool:
    if not DATE_RE.fullmatch(text):
        return False
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def _coerce_text(key: str, value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool) or isinstance(value, float):
        raise ApiError(422, f"Поле {key} должно быть текстом.")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        raise ApiError(422, f"Поле {key} должно быть текстом.")
    text = value.replace("\x00", "").strip()
    if len(text) > TEXT_LIMIT:
        raise ApiError(422, f"Поле {key} длиннее {TEXT_LIMIT} символов.")
    if text and key in DATE_FIELDS and not _valid_date(text):
        raise ApiError(422, f"Поле {key} в формате ГГГГ-ММ-ДД.")
    return text


def _coerce_amount(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool) or isinstance(value, float):
        raise ApiError(422, "Поле f09_amount_rub должно быть целым числом не меньше нуля.")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        raw = value.strip().replace(" ", "").replace("\u00a0", "").replace("₽", "")
        if raw == "":
            return None
        if not re.fullmatch(r"\d+", raw):
            raise ApiError(422, "Поле f09_amount_rub должно быть целым числом не меньше нуля.")
        number = int(raw)
    else:
        raise ApiError(422, "Поле f09_amount_rub должно быть целым числом не меньше нуля.")
    if number < 0:
        raise ApiError(422, "Поле f09_amount_rub должно быть целым числом не меньше нуля.")
    return number


def _coerce_flag(value) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and not isinstance(value, bool):
        if value in {0, 1}:
            return value
        raise ApiError(422, "Поле f17_tn_sent должно быть 0 или 1.")
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in {"1", "true", "yes", "on", "да"}:
            return 1
        if raw in {"0", "false", "no", "off", "нет", ""}:
            return 0
    raise ApiError(422, "Поле f17_tn_sent должно быть 0 или 1.")


def prepare_reestr(raw) -> tuple[dict, list[str]]:
    """Разобрать объект `reestr`. Неизвестные ключи не пишутся, а возвращаются как ignored."""
    if not isinstance(raw, dict):
        raise ApiError(422, "reestr должен быть объектом.")
    ignored: list[str] = []
    fields: dict = {}
    for key, value in raw.items():
        if key not in GATE_FIELDS:
            ignored.append(str(key))
            continue
        if key == "f09_amount_rub":
            fields[key] = _coerce_amount(value)
        elif key == "f17_tn_sent":
            fields[key] = _coerce_flag(value)
        else:
            fields[key] = _coerce_text(key, value)
    return fields, ignored


def _blank(key: str, value) -> bool:
    if key == "f09_amount_rub":
        return value is None
    if key == "f17_tn_sent":
        return False
    return value is None or value == ""


def _same(key: str, old, new) -> bool:
    if key == "f09_amount_rub":
        if old is None and new is None:
            return True
        return old == new
    if key == "f17_tn_sent":
        return int(old or 0) == int(new or 0)
    return (old or "") == (new or "")


def _package_row(conn, number: str) -> dict:
    row = conn.execute(
        "SELECT id, number, stage, created_at FROM packages WHERE number = ?",
        (number,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "Дело не найдено.")
    return dict(row)


def _apply_tn_side(fields: dict, moment: str) -> None:
    if "f17_tn_sent" not in fields:
        return
    flag = 1 if fields["f17_tn_sent"] else 0
    fields["f17_tn_sent"] = flag
    if flag == 1 and not (fields.get("tn_sent_at") or "").strip():
        fields["tn_sent_at"] = moment
    elif flag == 0 and "tn_sent_at" not in fields:
        fields["tn_sent_at"] = ""


def upsert_reestr(
    conn,
    number: str,
    fields: dict,
    *,
    actor: str,
    via: str,
    crm_stage: str | None = None,
    now=None,
) -> dict:
    """Идемпотентная запись строки реестра по номеру дела. Вызывать внутри уже открытого tx()."""
    _year, _seq, number = canonical_number(str(number))
    package = _package_row(conn, number)
    moment = now_msk_iso(now)
    stage_crm = crm_stage if crm_stage else package["stage"]
    incoming = dict(fields or {})
    for key, value in list(incoming.items()):
        if key == "f09_amount_rub":
            incoming[key] = _coerce_amount(value)
        elif key == "f17_tn_sent":
            incoming[key] = _coerce_flag(value)
        elif key in TEXT_FIELDS:
            incoming[key] = _coerce_text(key, value)
        else:
            raise ApiError(422, f"Неизвестное поле реестра: {key}.")

    current = conn.execute("SELECT * FROM reestr_cases WHERE number = ?", (number,)).fetchone()
    if current is None:
        _apply_tn_side(incoming, moment)
        return _insert_case(conn, package, number, incoming, actor=actor, via=via, crm_stage=stage_crm, moment=moment)
    return _update_case(
        conn,
        dict(current),
        package,
        incoming,
        actor=actor,
        via=via,
        crm_stage=stage_crm,
        moment=moment,
    )


def _derive_our_order(package: dict, number: str, incoming: dict) -> None:
    if "f15_our_order_no" in incoming or "f15_our_order_date" in incoming:
        return
    incoming["f15_our_order_no"] = number
    created = (package.get("created_at") or "")[:10]
    incoming["f15_our_order_date"] = created if _valid_date(created) else ""


def _insert_case(conn, package, number, incoming, *, actor, via, crm_stage, moment) -> dict:
    _derive_our_order(package, number, incoming)
    mirror = incoming.get("mirror_sent_at", "")
    tn = incoming.get("f17_tn_sent", 0)
    stage = derive_reestr_stage(crm_stage, mirror, tn)
    unparsed = []
    values = {key: "" for key in TEXT_FIELDS}
    values["f09_amount_rub"] = None
    values["f17_tn_sent"] = 0
    for key, value in incoming.items():
        values[key] = value
    for key in sorted(UNPARSED_FIELDS):
        if _blank(key, values.get(key)):
            unparsed.append(key)
    source = via if via in {"robot", "import", "manual"} else "robot"
    owner = actor if via == "manual" else ""
    manual = sorted(incoming.keys() & MANUAL_FIELDS) if via == "manual" else []
    times = {stage: moment}
    conn.execute(
        """INSERT INTO reestr_cases (
            package_id, number,
            f01_order_no, f02_order_date, f03_customer, f04_customer_inn, f05_customer_addr,
            f06_route, f07_driver, f08_vehicle, f09_amount_rub, f10_payment, f11_postal_addr,
            f12_ext_id, f13_carrier, f14_carrier_inn, f15_our_order_no, f15_our_order_date,
            f16_requests, f17_tn_sent, tn_sent_at, reestr_stage, mirror_sent_at,
            unparsed_json, manual_json, stage_times_json, owner, source,
            received_at, last_change_at, deleted_at, created_at, updated_at
        ) VALUES (
            ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, '', ?, ?
        )""",
        (
            package["id"], number,
            values["f01_order_no"], values["f02_order_date"], values["f03_customer"],
            values["f04_customer_inn"], values["f05_customer_addr"],
            values["f06_route"], values["f07_driver"], values["f08_vehicle"],
            values["f09_amount_rub"], values["f10_payment"], values["f11_postal_addr"],
            values["f12_ext_id"], values["f13_carrier"], values["f14_carrier_inn"],
            values["f15_our_order_no"], values["f15_our_order_date"],
            values["f16_requests"], int(values["f17_tn_sent"] or 0), values["tn_sent_at"],
            stage, values["mirror_sent_at"],
            _dump(unparsed), _dump(manual), _dump(times), owner, source,
            moment, moment, moment, moment,
        ),
    )
    log_change(conn, number, at=moment, actor=actor or "robot", via=via, field="_create", old_value="", new_value=number)
    changed = []
    for key, value in values.items():
        if key == "f17_tn_sent":
            if int(value or 0) == 1:
                changed.append(key)
            continue
        if not _blank(key, value):
            changed.append(key)
    if stage:
        changed.append("reestr_stage")
    log_change(conn, number, at=moment, actor=actor or "robot", via=via, field="_stage", old_value="", new_value=stage)
    return {"number": number, "created": True, "changed": changed, "stage": stage}


def _update_case(conn, row, package, incoming, *, actor, via, crm_stage, moment) -> dict:
    manual = set(_loads(row["manual_json"], []))
    unparsed = set(_loads(row["unparsed_json"], []))
    changed: list[str] = []
    updates: dict = {}
    protect = via in {"robot", "import"}

    for key, value in incoming.items():
        if protect and key in manual:
            if not _same(key, row.get(key), value):
                log_change(
                    conn, row["number"], at=moment, actor=actor or "robot", via=via,
                    field=key, old_value=row.get(key), new_value="ignored_manual",
                )
            continue
        if protect and _blank(key, value) and not _blank(key, row.get(key)):
            continue
        value_changed = not _same(key, row.get(key), value)
        if value_changed:
            updates[key] = value
            changed.append(key)
            log_change(
                conn, row["number"], at=moment, actor=actor or "robot", via=via,
                field=key, old_value=row.get(key), new_value="" if value is None else value,
            )
            if key in UNPARSED_FIELDS:
                if _blank(key, value):
                    unparsed.add(key)
                else:
                    unparsed.discard(key)
        elif key in UNPARSED_FIELDS and _blank(key, value):
            unparsed.add(key)
        if via == "manual" and key in MANUAL_FIELDS:
            manual.add(key)

    if "f17_tn_sent" in updates:
        if int(updates["f17_tn_sent"]) == 1:
            current_at = updates.get("tn_sent_at", row.get("tn_sent_at") or "")
            if not str(current_at or "").strip():
                updates["tn_sent_at"] = moment
                if "tn_sent_at" not in changed:
                    changed.append("tn_sent_at")
                    log_change(
                        conn, row["number"], at=moment, actor=actor or "robot", via=via,
                        field="tn_sent_at", old_value=row.get("tn_sent_at"), new_value=moment,
                    )
        elif "tn_sent_at" not in incoming and (row.get("tn_sent_at") or ""):
            updates["tn_sent_at"] = ""
            if "tn_sent_at" not in changed:
                changed.append("tn_sent_at")
                log_change(
                    conn, row["number"], at=moment, actor=actor or "robot", via=via,
                    field="tn_sent_at", old_value=row.get("tn_sent_at"), new_value="",
                )

    merged_mirror = updates.get("mirror_sent_at", row["mirror_sent_at"])
    merged_tn = updates.get("f17_tn_sent", row["f17_tn_sent"])
    stage = derive_reestr_stage(crm_stage, merged_mirror, merged_tn)
    if stage != row["reestr_stage"]:
        times = _loads(row["stage_times_json"], {})
        times[stage] = moment
        updates["reestr_stage"] = stage
        updates["stage_times_json"] = _dump(times)
        changed.append("reestr_stage")
        log_change(
            conn, row["number"], at=moment, actor=actor or "robot", via=via,
            field="_stage", old_value=row["reestr_stage"], new_value=stage,
        )

    new_manual = _dump(sorted(manual))
    new_unparsed = _dump(sorted(unparsed))
    if new_manual != (row["manual_json"] or "[]"):
        updates["manual_json"] = new_manual
    if new_unparsed != (row["unparsed_json"] or "[]"):
        updates["unparsed_json"] = new_unparsed

    if updates:
        updates["last_change_at"] = moment
        updates["updated_at"] = moment
        if via == "manual" and not (row.get("owner") or ""):
            updates["owner"] = actor or ""
        sets = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(
            f"UPDATE reestr_cases SET {sets} WHERE id = ?",
            (*updates.values(), row["id"]),
        )
    return {"number": row["number"], "created": False, "changed": changed, "stage": stage}


def soft_delete(conn, number: str, *, actor: str, now=None) -> dict:
    _year, _seq, number = canonical_number(str(number))
    row = conn.execute(
        "SELECT * FROM reestr_cases WHERE number = ? AND deleted_at = ''",
        (number,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "Строка реестра не найдена.")
    moment = now_msk_iso(now)
    conn.execute(
        "UPDATE reestr_cases SET deleted_at = ?, updated_at = ?, last_change_at = ? WHERE id = ?",
        (moment, moment, moment, row["id"]),
    )
    log_change(
        conn, number, at=moment, actor=actor or "manual", via="manual",
        field="_delete", old_value="", new_value=moment,
    )
    return {"number": number, "deleted_at": moment}


def get_settings(conn) -> dict:
    found = {
        row["key"]: row["value"]
        for row in conn.execute("SELECT key, value FROM reestr_settings")
    }
    settings = dict(SETTING_DEFAULTS)
    for key, value in found.items():
        if key in settings and isinstance(value, str) and value != "":
            settings[key] = value
    return settings


def _check_setting(key: str, value) -> str:
    if not isinstance(value, str):
        raise ApiError(422, f"Недопустимое значение настройки {key}.")
    text = value.strip()
    if key == "close_hour":
        if not CLOSE_HOUR_RE.fullmatch(text):
            raise ApiError(422, "Час закрытия в формате ЧЧ:ММ, например 19:00.")
        return text
    allowed = SETTING_CHOICES.get(key)
    if allowed is None or text not in allowed:
        raise ApiError(422, f"Недопустимое значение настройки {key}.")
    return text


def set_settings(conn, updates: dict) -> dict:
    if not isinstance(updates, dict) or not updates:
        raise ApiError(422, "Нужны настройки.")
    cleaned = {}
    for key, value in updates.items():
        if key not in SETTING_DEFAULTS:
            raise ApiError(422, f"Неизвестная настройка: {key}.")
        cleaned[key] = _check_setting(key, value)
    for key, value in cleaned.items():
        conn.execute(
            """INSERT INTO reestr_settings (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, value),
        )
    current = get_settings(conn)
    current.update(cleaned)
    return current


def _parse_date_param(raw: str, name: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if not _valid_date(text):
        raise ApiError(422, f"{name} в формате ГГГГ-ММ-ДД.")
    return text


def parse_filters(raw: dict | None, settings: dict, today: date) -> dict:
    src = raw or {}

    def pick(key: str) -> str:
        value = src.get(key, "")
        if value is None:
            return ""
        return str(value).strip()

    date_from = _parse_date_param(pick("date_from"), "date_from")
    date_to = _parse_date_param(pick("date_to"), "date_to")
    if not date_from and not date_to and settings.get("default_period") == "today":
        date_from = date_to = today.isoformat()
    if date_from and date_to and date_from > date_to:
        raise ApiError(422, "Дата начала позже даты конца.")

    date_by = pick("date_by") or "received"
    if date_by not in {"order", "received"}:
        raise ApiError(422, "date_by: order или received.")

    stage = pick("stage")
    if stage and stage not in STAGE_CODES:
        raise ApiError(422, "Неизвестная стадия реестра.")

    tn = pick("tn")
    if tn and tn not in {"yes", "no"}:
        raise ApiError(422, "tn: yes, no или пусто.")

    page_raw = pick("page") or "1"
    if not re.fullmatch(r"\d+", page_raw):
        raise ApiError(422, "Номер страницы должен быть целым числом.")
    page = int(page_raw)
    if page < 1 or page > 10000:
        raise ApiError(422, "Номер страницы вне диапазона.")

    limit_raw = pick("limit")
    if limit_raw:
        if not re.fullmatch(r"\d+", limit_raw):
            raise ApiError(422, f"limit от 1 до {LIST_PAGE_MAX}.")
        limit = int(limit_raw)
        if limit < 1 or limit > LIST_PAGE_MAX:
            raise ApiError(422, f"limit от 1 до {LIST_PAGE_MAX}.")
    else:
        limit = LIST_PAGE_SIZE

    sort, sort_dir = check_sort(pick("sort"), pick("dir"))

    return {
        "date_from": date_from,
        "date_to": date_to,
        "date_by": date_by,
        "stage": stage,
        "q": pick("q")[:QUERY_MAX],
        "sort": sort,
        "dir": sort_dir,
        "customer": pick("customer"),
        "carrier": pick("carrier"),
        "driver": pick("driver"),
        "tn": tn,
        "page": page,
        "limit": limit,
    }


def _contains(hay: str, needle: str) -> bool:
    if not needle:
        return True
    return needle.casefold() in (hay or "").casefold()


def _row_public(row: dict) -> dict:
    unparsed = _loads(row.get("unparsed_json") or "[]", [])
    manual = _loads(row.get("manual_json") or "[]", [])
    times = _loads(row.get("stage_times_json") or "{}", {})
    stage = row["reestr_stage"]
    return {
        "id": row["id"],
        "package_id": row["package_id"],
        "number": row["number"],
        "version": row.get("version", 1),
        "updated_at": row.get("updated_at", ""),
        "f01_order_no": row["f01_order_no"],
        "f02_order_date": row["f02_order_date"],
        "f03_customer": row["f03_customer"],
        "f04_customer_inn": row["f04_customer_inn"],
        "f05_customer_addr": row["f05_customer_addr"],
        "f06_route": row["f06_route"],
        "f07_driver": row["f07_driver"],
        "f08_vehicle": row["f08_vehicle"],
        "f09_amount_rub": row["f09_amount_rub"],
        "f10_payment": row["f10_payment"],
        "f11_postal_addr": row["f11_postal_addr"],
        "f12_ext_id": row["f12_ext_id"],
        "f13_carrier": row["f13_carrier"],
        "f14_carrier_inn": row["f14_carrier_inn"],
        "f15_our_order_no": row["f15_our_order_no"],
        "f15_our_order_date": row["f15_our_order_date"],
        "f16_requests": row["f16_requests"],
        "f17_tn_sent": int(row["f17_tn_sent"] or 0),
        "tn_sent_at": row["tn_sent_at"],
        "reestr_stage": stage,
        "stage_label": STAGE_LABELS.get(stage, stage),
        "mirror_sent_at": row["mirror_sent_at"],
        "unparsed": unparsed,
        "manual": manual,
        "stage_times": times,
        "owner": row["owner"],
        "source": row["source"],
        "received_at": row["received_at"],
        "last_change_at": row["last_change_at"],
        "updated_at": row["updated_at"],
    }


def totals(rows: list[dict]) -> dict:
    by_stage = {code: 0 for code in STAGE_CODES}
    amount_sum = 0
    amount_missing = 0
    taken = 0
    for row in rows:
        stage = row["reestr_stage"]
        if stage not in by_stage:
            by_stage[stage] = 0
        by_stage[stage] += 1
        if stage not in TAKEN_SKIP:
            taken += 1
        if row["f09_amount_rub"] is None:
            amount_missing += 1
        else:
            amount_sum += int(row["f09_amount_rub"])
    return {
        "total": len(rows),
        "taken": taken,
        "by_stage": by_stage,
        "amount_sum": amount_sum,
        "amount_missing": amount_missing,
    }


def _load_matching(conn, filters: dict) -> list[dict]:
    where = ["deleted_at = ''"]
    args: list = []
    column = "f02_order_date" if filters["date_by"] == "order" else "received_at"
    if filters["date_from"]:
        where.append(f"substr({column}, 1, 10) >= ?")
        args.append(filters["date_from"])
    if filters["date_to"]:
        where.append(f"substr({column}, 1, 10) <= ?")
        args.append(filters["date_to"])
    if filters["stage"]:
        where.append("reestr_stage = ?")
        args.append(filters["stage"])
    if filters["tn"] == "yes":
        where.append("f17_tn_sent = 1")
    elif filters["tn"] == "no":
        where.append("f17_tn_sent = 0")
    sql = (
        "SELECT * FROM reestr_cases WHERE "
        + " AND ".join(where)
        + " ORDER BY received_at DESC, id DESC"
    )
    rows = [dict(item) for item in conn.execute(sql, args).fetchall()]
    return [
        row for row in rows
        if case_query_matches(row["number"], filters.get("q", ""))
        and _contains(row["f03_customer"], filters["customer"])
        and _contains(row["f13_carrier"], filters["carrier"])
        and _contains(row["f07_driver"], filters["driver"])
    ]


def select_reestr(conn, raw: dict | None = None, *, now=None, paginate: bool = True) -> dict:
    moment = now_msk(now)
    settings = get_settings(conn)
    filters = parse_filters(raw, settings, moment.date())
    matched = _load_matching(conn, filters)
    summary = totals(matched)
    # Сортировка до разбивки на страницы: иначе порядок действует только внутри одной страницы.
    matched = sort_rows(matched, filters["sort"], filters["dir"], id_source=settings.get("id_source", ""))
    total = summary["total"]
    limit = filters["limit"]
    pages = max(1, (total + limit - 1) // limit) if total else 1
    page = filters["page"]
    if paginate:
        start = (page - 1) * limit
        window = matched[start:start + limit]
    else:
        window = matched
        page = 1
        pages = 1
    return {
        "items": [_row_public(row) for row in window],
        "totals": summary,
        "page": page,
        "pages": pages,
        "total": total,
        "filters": filters,
        "settings": settings,
    }


def list_reestr(conn, raw: dict | None = None, *, now=None) -> list[dict]:
    return select_reestr(conn, raw, now=now, paginate=True)["items"]


def case_detail(conn, number: str) -> dict:
    _year, _seq, number = canonical_number(str(number))
    row = conn.execute(
        "SELECT * FROM reestr_cases WHERE number = ? AND deleted_at = ''",
        (number,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "Строка реестра не найдена.")
    public = _row_public(dict(row))
    journal = [
        {
            "at": item["at"],
            "actor": item["actor"],
            "via": item["via"],
            "field": item["field"],
            "old_value": item["old_value"],
            "new_value": item["new_value"],
        }
        for item in conn.execute(
            "SELECT at, actor, via, field, old_value, new_value FROM reestr_log WHERE number = ? ORDER BY id",
            (number,),
        )
    ]
    public["log"] = journal
    return public

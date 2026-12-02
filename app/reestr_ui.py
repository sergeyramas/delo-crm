"""Экран «Реестр заявок» и карточка правки строки (S3-5).

Без JavaScript (CSP script-src 'none'). Работает поверх app.reestr, когда
бэкенд-модуль и таблицы S3-2/S3-4/S3-7 готовы. Демо-заглушка включается
только явно (REESTR_DEMO=1 или ?demo=1), без тихой подмены.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import inspect
import json
import os
import re
import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.domain import LIST_PAGE_SIZE, money
from app.logic import ApiError, canonical_number
from app.reestr_view import (
    QUERY_MAX,
    SORT_COLUMNS,
    case_query_matches,
    check_sort,
    sort_rows,
)
from app.ui import (
    ERRS,
    _form_last,
    _page_num,
    actor_name,
    base_ctx,
    check_csrf,
    require_admin,
    require_writer,
    templates,
)

router = APIRouter()


def _json_fail(exc: ApiError) -> JSONResponse:
    return JSONResponse({"error": ERRS.get(exc.message, exc.message)}, status_code=exc.status)


def _actor_login(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if user and user.get("login"):
        return str(user["login"])
    return actor_name(request)

MSK = timezone(timedelta(hours=3))
# Секрет уровня процесса: после перезапуска старые токены редактирования/удаления недействительны (409).
_EDIT_TOKEN_SECRET: bytes = secrets.token_bytes(32)

REESTR_STAGES: list[dict[str, str]] = [
    {"code": "prinyata", "label": "Принята"},
    {"code": "podpisana", "label": "Подписана"},
    {"code": "otpravlena", "label": "Отправлена заказчику"},
    {"code": "zerkalo", "label": "Зеркало перевозчику"},
    {"code": "v_puti", "label": "В пути"},
    {"code": "vygruzhen", "label": "Выгружен"},
    {"code": "tn_otpravleny", "label": "ТН отправлены"},
    {"code": "arhiv", "label": "Архив"},
    {"code": "otkaz", "label": "Отказ"},
]
STAGE_LABEL = {item["code"]: item["label"] for item in REESTR_STAGES}

SORT_LABELS = {
    "number": "№ дела",
    "f01": "№ заявки заказчика",
    "f02": "Дата заявки",
    "f03": "Заказчик",
    "f04": "ИНН заказчика",
    "f05": "Юр. адрес заказчика",
    "f06": "Маршрут",
    "f07": "Водитель",
    "f08": "Авто",
    "f09": "Сумма",
    "f10": "Оплата",
    "f11": "Почтовый адрес",
    "f12": "id",
    "f13": "Перевозчик",
    "f14": "ИНН перевозчика",
    "f15": "Наша заявка",
    "f15d": "Дата нашей заявки",
    "f16": "Просьбы заказчика",
    "f17": "ТН отправлены",
    "stage": "Стадия",
    "updated": "Обновлено",
}
SORT_OPTIONS: list[tuple[str, str]] = [(code, SORT_LABELS[code]) for code in SORT_COLUMNS]

DEFAULT_SETTINGS: dict[str, str] = {
    "close_hour": "19:00",
    "id_source": "case_number",
    "pair_mode_customer": "split",
    "pair_mode_ours": "joined",
    "default_period": "today",
}

TEXT_FIELDS = (
    "f01_order_no",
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
    "f16_requests",
)

ALL_EDIT_FIELDS = (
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

FIELD_LABELS: dict[str, str] = {
    "f01_order_no": "1. Номер заявки заказчика",
    "f02_order_date": "2. Дата заявки заказчика",
    "f03_customer": "3. Организация (заказчик)",
    "f04_customer_inn": "4. ИНН заказчика",
    "f05_customer_addr": "5. Юридический адрес",
    "f06_route": "6. Маршрут",
    "f07_driver": "7. Водитель",
    "f08_vehicle": "8. Авто",
    "f09_amount_rub": "9. Сумма",
    "f10_payment": "10. Сроки / форма оплаты",
    "f11_postal_addr": "11. Почтовый адрес",
    "f12_ext_id": "12. id",
    "f13_carrier": "13. Перевозчик",
    "f14_carrier_inn": "14. ИНН перевозчика",
    "f15_our_order_no": "15. Номер нашей заявки",
    "f15_our_order_date": "15. Дата нашей заявки",
    "f16_requests": "16. Просьбы заказчика",
    "f17_tn_sent": "17. ТН отправлены",
    "_create": "Создание записи",
    "_stage": "Стадия реестра",
    "_delete": "Удаление из реестра",
}

SETTINGS_LABELS = {
    "id_source": (
        ("case_number", "Номер дела (Д-ГГГГ-NNNN)"),
        ("ext_id", "Внешний id (поле 12)"),
        ("manual", "Значение поля 12 как есть"),
    ),
    "pair_mode_customer": (
        ("split", "Раздельно (колонки 1 и 2)"),
        ("joined", "Одна колонка «№ от дата»"),
    ),
    "pair_mode_ours": (
        ("joined", "Одна колонка «№ от дата»"),
        ("split", "Раздельно (две колонки)"),
    ),
    "default_period": (
        ("today", "Текущий день (МСК)"),
        ("all", "Все даты"),
    ),
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HOUR_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_EDIT_TOKEN_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)

REESTR_NOTES = {
    "saved": "Сохранено.",
    "deleted": "Запись скрыта из реестра (мягкое удаление).",
    "settings": "Настройки реестра сохранены.",
}


def now_msk() -> datetime:
    return datetime.now(MSK).replace(microsecond=0)


def now_msk_iso() -> str:
    return now_msk().isoformat(timespec="seconds")


def today_msk() -> str:
    return now_msk().date().isoformat()


def _parse_json_list(raw) -> list[str]:
    if isinstance(raw, (list, tuple, set)):
        return [str(x) for x in raw]
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


def _fmt_msk_dt(raw: str) -> str:
    if not raw:
        return "—"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(MSK)
        return dt.strftime("%d.%m %H:%M")
    except ValueError:
        return raw


def _fmt_date_ru(ymd: str) -> str:
    if not ymd or not _DATE_RE.fullmatch(ymd):
        return ymd or ""
    y, m, d = ymd.split("-")
    return f"{d}.{m}.{y}"


def _derive_stage(crm_stage: str, mirror_sent_at: str, tn_sent: int) -> str:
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
    if mirror_sent_at:
        return "zerkalo"
    if crm_stage == "docs_sent":
        return "otpravlena"
    if crm_stage == "podpisany":
        return "podpisana"
    return "prinyata"


def _stub_rows() -> list[dict]:
    today = now_msk().date()
    d0 = today.isoformat()
    d1 = (today - timedelta(days=1)).isoformat()
    return [
        {
            "id": 1,
            "version": 1,
            "package_id": None,
            "number": "Д-2026-0901",
            "f01_order_no": "Т-101",
            "f02_order_date": d0,
            "f03_customer": "ООО Тестовый заказчик",
            "f04_customer_inn": "",
            "f05_customer_addr": "",
            "f06_route": "Город А -> Город Б",
            "f07_driver": "Иванов Тест",
            "f08_vehicle": "А000АА21",
            "f09_amount_rub": 120000,
            "f10_payment": "10 б/д по оригиналам",
            "f11_postal_addr": "",
            "f12_ext_id": "ATI-9001",
            "f13_carrier": "ООО Тест-Перевозчик",
            "f14_carrier_inn": "0000000000",
            "f15_our_order_no": "Д-2026-0901",
            "f15_our_order_date": d0,
            "f16_requests": "Тент, боковая погрузка",
            "f17_tn_sent": 0,
            "tn_sent_at": "",
            "crm_stage": "v_puti",
            "reestr_stage": "v_puti",
            "mirror_sent_at": f"{d0}T10:15:00+03:00",
            "unparsed_json": json.dumps(["f04_customer_inn", "f05_customer_addr", "f11_postal_addr"]),
            "manual_json": "[]",
            "owner": "Андрей (логист)",
            "source": "robot",
            "received_at": f"{d0}T09:10:00+03:00",
            "last_change_at": f"{d0}T11:25:00+03:00",
            "deleted_at": "",
            "created_at": f"{d0}T09:10:00+03:00",
            "updated_at": f"{d0}T11:25:00+03:00",
        },
        {
            "id": 2,
            "version": 1,
            "package_id": None,
            "number": "Д-2026-0902",
            "f01_order_no": "Т-102",
            "f02_order_date": d0,
            "f03_customer": "ИП Образцов",
            "f04_customer_inn": "000000000000",
            "f05_customer_addr": "г. Город А, ул. Тестовая, д. 1",
            "f06_route": "Город Б -> Город В",
            "f07_driver": "Петров Пример",
            "f08_vehicle": "В000ВВ21",
            "f09_amount_rub": 185000,
            "f10_payment": "5 б/д б/н с НДС",
            "f11_postal_addr": "г. Город А, а/я 10",
            "f12_ext_id": "",
            "f13_carrier": "ИП Пример",
            "f14_carrier_inn": "000000000000",
            "f15_our_order_no": "Д-2026-0902",
            "f15_our_order_date": d0,
            "f16_requests": "Позвонить за 2 часа до выгрузки",
            "f17_tn_sent": 1,
            "tn_sent_at": f"{d0}T14:20:00+03:00",
            "crm_stage": "dostavlen",
            "reestr_stage": "tn_otpravleny",
            "mirror_sent_at": f"{d0}T12:00:00+03:00",
            "unparsed_json": "[]",
            "manual_json": json.dumps(["f04_customer_inn", "f05_customer_addr"]),
            "owner": "Сергей",
            "source": "robot",
            "received_at": f"{d0}T10:05:00+03:00",
            "last_change_at": f"{d0}T14:20:00+03:00",
            "deleted_at": "",
            "created_at": f"{d0}T10:05:00+03:00",
            "updated_at": f"{d0}T14:20:00+03:00",
        },
        {
            "id": 3,
            "version": 1,
            "package_id": None,
            "number": "Д-2026-0903",
            "f01_order_no": "Т-103",
            "f02_order_date": d0,
            "f03_customer": "ООО Тестовый заказчик",
            "f04_customer_inn": "",
            "f05_customer_addr": "",
            "f06_route": "Город А -> Город Б",
            "f07_driver": "",
            "f08_vehicle": "",
            "f09_amount_rub": None,
            "f10_payment": "",
            "f11_postal_addr": "",
            "f12_ext_id": "",
            "f13_carrier": "ООО Учебный Транспорт",
            "f14_carrier_inn": "",
            "f15_our_order_no": "Д-2026-0903",
            "f15_our_order_date": d0,
            "f16_requests": "",
            "f17_tn_sent": 0,
            "tn_sent_at": "",
            "crm_stage": "nahodka",
            "reestr_stage": "prinyata",
            "mirror_sent_at": "",
            "unparsed_json": json.dumps([
                "f04_customer_inn",
                "f05_customer_addr",
                "f07_driver",
                "f08_vehicle",
                "f09_amount_rub",
                "f10_payment",
                "f11_postal_addr",
                "f14_carrier_inn",
            ]),
            "manual_json": "[]",
            "owner": "",
            "source": "robot",
            "received_at": f"{d0}T12:40:00+03:00",
            "last_change_at": f"{d0}T12:40:00+03:00",
            "deleted_at": "",
            "created_at": f"{d0}T12:40:00+03:00",
            "updated_at": f"{d0}T12:40:00+03:00",
        },
        {
            "id": 4,
            "version": 1,
            "package_id": None,
            "number": "Д-2026-0904",
            "f01_order_no": "Т-104",
            "f02_order_date": d0,
            "f03_customer": "ИП Образцов",
            "f04_customer_inn": "000000000000",
            "f05_customer_addr": "г. Город В, ул. Примерная, д. 5",
            "f06_route": "Город В -> Город А",
            "f07_driver": "Иванов Тест",
            "f08_vehicle": "А000АА21",
            "f09_amount_rub": 240000,
            "f10_payment": "Предоплата 50%, остаток по ТН",
            "f11_postal_addr": "",
            "f12_ext_id": "ATI-9004",
            "f13_carrier": "ООО Тест-Перевозчик",
            "f14_carrier_inn": "0000000000",
            "f15_our_order_no": "Д-2026-0904",
            "f15_our_order_date": d0,
            "f16_requests": "Задняя погрузка, пломба",
            "f17_tn_sent": 0,
            "tn_sent_at": "",
            "crm_stage": "zayavka",
            "reestr_stage": "zerkalo",
            "mirror_sent_at": f"{d0}T15:00:00+03:00",
            "unparsed_json": json.dumps(["f11_postal_addr"]),
            "manual_json": "[]",
            "owner": "Андрей (логист)",
            "source": "robot",
            "received_at": f"{d0}T13:30:00+03:00",
            "last_change_at": f"{d0}T15:00:00+03:00",
            "deleted_at": "",
            "created_at": f"{d0}T13:30:00+03:00",
            "updated_at": f"{d0}T15:00:00+03:00",
        },
        {
            "id": 5,
            "version": 1,
            "package_id": None,
            "number": "Д-2026-0905",
            "f01_order_no": "Т-099",
            "f02_order_date": d1,
            "f03_customer": "ООО Учебная логистика",
            "f04_customer_inn": "0000000000",
            "f05_customer_addr": "г. Город Б, пр. Учебный, д. 2",
            "f06_route": "Город А -> Город Б",
            "f07_driver": "Сидоров Тест",
            "f08_vehicle": "Е000ЕЕ21",
            "f09_amount_rub": 75000,
            "f10_payment": "7 б/д по сканам",
            "f11_postal_addr": "г. Город Б, а/я 5",
            "f12_ext_id": "",
            "f13_carrier": "ИП Пример",
            "f14_carrier_inn": "000000000000",
            "f15_our_order_no": "Д-2026-0905",
            "f15_our_order_date": d1,
            "f16_requests": "Без опозданий",
            "f17_tn_sent": 1,
            "tn_sent_at": f"{d1}T18:10:00+03:00",
            "crm_stage": "originaly",
            "reestr_stage": "arhiv",
            "mirror_sent_at": f"{d1}T12:30:00+03:00",
            "unparsed_json": "[]",
            "manual_json": "[]",
            "owner": "Сергей",
            "source": "import",
            "received_at": f"{d1}T11:00:00+03:00",
            "last_change_at": f"{d1}T18:10:00+03:00",
            "deleted_at": "",
            "created_at": f"{d1}T11:00:00+03:00",
            "updated_at": f"{d1}T18:10:00+03:00",
        },
    ]


def _stub_logs() -> list[dict]:
    d0 = today_msk()
    return [
        {
            "id": 1,
            "number": "Д-2026-0901",
            "at": f"{d0}T09:10:00+03:00",
            "actor": "robot",
            "via": "robot",
            "field": "_create",
            "old_value": "",
            "new_value": "prinyata",
        },
        {
            "id": 2,
            "number": "Д-2026-0901",
            "at": f"{d0}T10:15:00+03:00",
            "actor": "robot",
            "via": "robot",
            "field": "_stage",
            "old_value": "prinyata",
            "new_value": "zerkalo",
        },
        {
            "id": 3,
            "number": "Д-2026-0901",
            "at": f"{d0}T11:25:00+03:00",
            "actor": "robot",
            "via": "robot",
            "field": "_stage",
            "old_value": "zerkalo",
            "new_value": "v_puti",
        },
    ]


class _StubStore:
    """Временное хранилище на тестовых данных для явного демо-режима."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.rows: list[dict] = _stub_rows()
        self.logs: list[dict] = _stub_logs()
        self.settings: dict[str, str] = dict(DEFAULT_SETTINGS)

    def get_settings(self) -> dict[str, str]:
        with self._lock:
            return dict(self.settings)

    def set_settings(self, values: dict[str, str]) -> dict[str, str]:
        with self._lock:
            self.settings.update(values)
            return dict(self.settings)

    def select(self, filters: dict) -> dict:
        with self._lock:
            date_by = filters.get("date_by") or "received"
            date_from = filters.get("date_from") or ""
            date_to = filters.get("date_to") or ""
            stage = filters.get("stage") or ""
            customer = (filters.get("customer") or "").strip().lower()
            carrier = (filters.get("carrier") or "").strip().lower()
            driver = (filters.get("driver") or "").strip().lower()
            tn = filters.get("tn") or ""
            page = int(filters.get("page") or 1)
            case_q = filters.get("q") or ""

            matched = []
            for row in self.rows:
                if row.get("deleted_at"):
                    continue
                dt_val = (row.get("f02_order_date") if date_by == "order" else row.get("received_at", "")[:10]) or ""
                if date_from and (not dt_val or dt_val < date_from):
                    continue
                if date_to and (not dt_val or dt_val > date_to):
                    continue
                if stage and row.get("reestr_stage") != stage:
                    continue
                if not case_query_matches(row.get("number") or "", case_q):
                    continue
                if customer and customer not in (row.get("f03_customer") or "").lower():
                    continue
                if carrier and carrier not in (row.get("f13_carrier") or "").lower():
                    continue
                if driver and driver not in (row.get("f07_driver") or "").lower():
                    continue
                if tn == "yes" and int(row.get("f17_tn_sent") or 0) != 1:
                    continue
                if tn == "no" and int(row.get("f17_tn_sent") or 0) != 0:
                    continue
                matched.append(dict(row))

            matched.sort(key=lambda r: (r.get("received_at", ""), r.get("id", 0)), reverse=True)
            totals = _compute_totals(matched)
            matched = sort_rows(matched, filters.get("sort") or "", filters.get("dir") or "asc")
            total = len(matched)
            pages = max(1, (total + LIST_PAGE_SIZE - 1) // LIST_PAGE_SIZE)
            page = min(max(1, page), pages)
            offset = (page - 1) * LIST_PAGE_SIZE
            return {
                "items": matched[offset : offset + LIST_PAGE_SIZE],
                "totals": totals,
                "page": page,
                "pages": pages,
                "total": total,
            }

    def get_case(self, number: str) -> tuple[dict, list[dict]]:
        with self._lock:
            for row in self.rows:
                if row["number"] == number and not row.get("deleted_at"):
                    logs = [dict(l) for l in self.logs if l["number"] == number]
                    logs.sort(key=lambda l: l["id"], reverse=True)
                    return dict(row), logs
            raise ApiError(404, "Запись реестра не найдена.")

    def update_case(
        self,
        number: str,
        parsed_fields: dict,
        actor: str,
        *,
        edit_token: str,
    ) -> dict:
        with self._lock:
            target = None
            for row in self.rows:
                if row["number"] == number and not row.get("deleted_at"):
                    target = row
                    break
            if target is None:
                raise ApiError(404, "Запись реестра не найдена.")

            if not _verify_edit_token(target, edit_token):
                raise ApiError(409, "Дело изменено, обновите страницу.")
            current_ver = _row_version_int(target)

            changed_fields = {
                key: new_val for key, new_val in parsed_fields.items()
                if _field_changed(target.get(key), new_val, key)
            }
            if not changed_fields:
                return dict(target)

            moment = now_msk_iso()
            unparsed = set(_parse_json_list(target.get("unparsed_json")))
            manual = set(_parse_json_list(target.get("manual_json")))

            for key, new_val in changed_fields.items():
                old_val = target.get(key)
                target[key] = new_val
                manual.add(key)
                self.logs.append({
                    "id": len(self.logs) + 1,
                    "number": number,
                    "at": moment,
                    "actor": actor,
                    "via": "manual",
                    "field": key,
                    "old_value": "" if old_val is None else str(old_val),
                    "new_value": "" if new_val is None else str(new_val),
                })
                if key == "f09_amount_rub":
                    if new_val is None:
                        unparsed.add(key)
                    else:
                        unparsed.discard(key)
                elif key != "f17_tn_sent":
                    if new_val:
                        unparsed.discard(key)

            if "f17_tn_sent" in changed_fields:
                target["tn_sent_at"] = moment if int(target["f17_tn_sent"] or 0) == 1 else ""

            new_stage = _derive_stage(
                target.get("crm_stage", ""),
                target.get("mirror_sent_at", ""),
                int(target.get("f17_tn_sent") or 0),
            )
            if new_stage != target.get("reestr_stage"):
                old_stage = target.get("reestr_stage", "")
                target["reestr_stage"] = new_stage
                self.logs.append({
                    "id": len(self.logs) + 1,
                    "number": number,
                    "at": moment,
                    "actor": actor,
                    "via": "manual",
                    "field": "_stage",
                    "old_value": old_stage,
                    "new_value": new_stage,
                })

            target["unparsed_json"] = json.dumps(sorted(unparsed), ensure_ascii=False)
            target["manual_json"] = json.dumps(sorted(manual), ensure_ascii=False)
            target["version"] = current_ver + 1
            target["last_change_at"] = moment
            target["updated_at"] = moment
            return dict(target)

    def soft_delete(self, number: str, actor: str, *, edit_token: str) -> None:
        with self._lock:
            for row in self.rows:
                if row["number"] == number and not row.get("deleted_at"):
                    if not _verify_edit_token(row, edit_token):
                        raise ApiError(409, "Дело изменено, обновите страницу.")
                    moment = now_msk_iso()
                    row["version"] = _row_version_int(row) + 1
                    row["deleted_at"] = moment
                    row["last_change_at"] = moment
                    row["updated_at"] = moment
                    self.logs.append({
                        "id": len(self.logs) + 1,
                        "number": number,
                        "at": moment,
                        "actor": actor,
                        "via": "manual",
                        "field": "_delete",
                        "old_value": "",
                        "new_value": moment,
                    })
                    return
            raise ApiError(404, "Запись реестра не найдена.")


def _truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _demo_query_enabled(request: Request, form=None) -> bool:
    if _truthy(request.query_params.get("demo")):
        return True
    if form is not None and _truthy(_form_last(form, "demo")):
        return True
    return False


def _demo_env_enabled() -> bool:
    return _truthy(os.environ.get("REESTR_DEMO"))


def _demo_enabled(request: Request, form=None) -> bool:
    return _demo_env_enabled() or _demo_query_enabled(request, form)


def _row_version_int(row: dict) -> int:
    ver = row.get("version")
    if ver is None or ver == "":
        return 1
    try:
        return int(ver)
    except (TypeError, ValueError):
        return 1


def _row_version(row: dict) -> str:
    return str(_row_version_int(row))


def _edit_token_payload(row: dict) -> bytes:
    case_id = "" if row.get("id") is None else str(row.get("id"))
    case_num = str(row.get("number") or "")
    ver = _row_version(row)
    updated_at = str(row.get("updated_at") or "")
    return json.dumps(
        [case_id, case_num, ver, updated_at],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _make_edit_token(row: dict) -> str:
    return hmac.new(_EDIT_TOKEN_SECRET, _edit_token_payload(row), hashlib.sha256).hexdigest()


def _verify_edit_token(row: dict, token: str) -> bool:
    if not isinstance(token, str) or not token.isascii() or _EDIT_TOKEN_RE.fullmatch(token) is None:
        return False
    expected = _make_edit_token(row)
    return hmac.compare_digest(expected, token)


def _ensure_reestr_version_col(conn) -> None:
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(reestr_cases)").fetchall()}
    if "version" not in cols:
        conn.execute("ALTER TABLE reestr_cases ADD COLUMN version INTEGER NOT NULL DEFAULT 1")


def _field_changed(current_val, new_val, key: str) -> bool:
    if key == "f09_amount_rub":
        cur_norm = None if current_val in (None, "") else int(current_val)
        return cur_norm != new_val
    if key == "f17_tn_sent":
        return int(current_val or 0) != int(new_val or 0)
    return ("" if current_val is None else str(current_val)) != ("" if new_val is None else str(new_val))


def _stub_store(request: Request) -> _StubStore:
    store = getattr(request.app.state, "reestr_stub", None)
    if store is None:
        store = _StubStore()
        request.app.state.reestr_stub = store
    return store


def _compute_totals(rows: list[dict]) -> dict:
    by_stage = {st["code"]: 0 for st in REESTR_STAGES}
    taken = 0
    amount_sum = 0
    amount_missing = 0
    for row in rows:
        st = row.get("reestr_stage") or "prinyata"
        by_stage[st] = by_stage.get(st, 0) + 1
        if st not in {"prinyata", "otkaz"}:
            taken += 1
        amt = row.get("f09_amount_rub")
        if amt is None or amt == "":
            amount_missing += 1
        else:
            amount_sum += int(amt)
    return {
        "total": len(rows),
        "taken": taken,
        "by_stage": by_stage,
        "amount_sum": amount_sum,
        "amount_missing": amount_missing,
    }


def _reestr_backend(db):
    """Вернуть модуль app.reestr, если он уже добавлен и таблицы в БД созданы."""
    try:
        mod = importlib.import_module("app.reestr")
    except ImportError:
        return None
    row = db.one("SELECT name FROM sqlite_master WHERE type='table' AND name='reestr_cases'")
    if row is None:
        return None
    return mod


def _backend_mode(request: Request, form=None) -> tuple[str, object | None]:
    if _demo_enabled(request, form):
        return "demo", None
    mod = _reestr_backend(request.app.state.db)
    if mod is not None:
        return "db", mod
    return "unavailable", None


def _call_with_db(fn, db, *args, **kwargs):
    params = list(inspect.signature(fn).parameters.values())
    if params and params[0].name in {"db", "database"}:
        return fn(db, *args, **kwargs)
    if params and params[0].name == "conn":
        with db.tx() as conn:
            return fn(conn, *args, **kwargs)
    return fn(*args, **kwargs)


def _get_settings(request: Request, *, mode: str, mod) -> dict[str, str]:
    if mode == "demo":
        return _stub_store(request).get_settings()
    if mode != "db":
        return dict(DEFAULT_SETTINGS)
    db = request.app.state.db
    fn = getattr(mod, "get_settings", None)
    if callable(fn):
        raw = _call_with_db(fn, db)
        merged = dict(DEFAULT_SETTINGS)
        merged.update({k: str(v) for k, v in (raw or {}).items()})
        return merged
    rows = db.q("SELECT key, value FROM reestr_settings")
    merged = dict(DEFAULT_SETTINGS)
    for row in rows:
        merged[row["key"]] = row["value"]
    return merged


def _save_settings(request: Request, values: dict[str, str], *, mode: str, mod) -> dict[str, str]:
    if mode == "demo":
        return _stub_store(request).set_settings(values)
    if mode != "db":
        raise ApiError(503, "Бэкенд реестра не подключён.")
    db = request.app.state.db
    fn = getattr(mod, "set_settings", None)
    if callable(fn):
        return _call_with_db(fn, db, values)
    with db.tx() as conn:
        for k, v in values.items():
            conn.execute(
                "INSERT INTO reestr_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )
    return _get_settings(request, mode=mode, mod=mod)


def _select_reestr(request: Request, filters: dict, *, mode: str, mod) -> dict:
    if mode == "demo":
        return _stub_store(request).select(filters)
    if mode != "db":
        raise ApiError(503, "Бэкенд реестра не подключён.")
    db = request.app.state.db
    fn = getattr(mod, "select_reestr", None) or getattr(mod, "list_reestr", None)
    if callable(fn):
        params = list(inspect.signature(fn).parameters.values())
        if params and params[0].name in {"db", "database"}:
            return fn(db, filters)
        if params and params[0].name == "conn":
            with db.tx() as conn:
                return fn(conn, filters)
        return fn(filters, db=db) if "db" in inspect.signature(fn).parameters else fn(filters)
    raise ApiError(500, "Функция выборки реестра не найдена.")


def _get_case(request: Request, number: str, *, mode: str, mod) -> tuple[dict, list[dict]]:
    if mode == "demo":
        return _stub_store(request).get_case(number)
    if mode != "db":
        raise ApiError(503, "Бэкенд реестра не подключён.")
    db = request.app.state.db
    fn = getattr(mod, "case_detail", None) or getattr(mod, "get_reestr_case", None) or getattr(mod, "get_case", None)
    if callable(fn):
        res = _call_with_db(fn, db, number)
        if isinstance(res, tuple):
            return res
        return res, res.get("log", res.get("logs", []))
    row = db.one("SELECT * FROM reestr_cases WHERE number = ? AND deleted_at = ''", (number,))
    if not row:
        raise ApiError(404, "Запись реестра не найдена.")
    logs = db.q("SELECT * FROM reestr_log WHERE number = ? ORDER BY id DESC LIMIT 200", (number,))
    return row, logs


def _save_case_edit(
    request: Request,
    number: str,
    parsed_fields: dict,
    actor: str,
    *,
    edit_token: str,
    mode: str,
    mod,
) -> None:
    if mode == "demo":
        _stub_store(request).update_case(
            number,
            parsed_fields,
            actor,
            edit_token=edit_token,
        )
        return
    if mode != "db":
        raise ApiError(503, "Бэкенд реестра не подключён.")
    db = request.app.state.db
    with db.tx() as conn:
        _ensure_reestr_version_col(conn)
        row_raw = conn.execute(
            "SELECT * FROM reestr_cases WHERE number = ? AND deleted_at = ''",
            (number,),
        ).fetchone()
        if row_raw is None:
            raise ApiError(404, "Запись реестра не найдена.")
        current = dict(row_raw)
        if not _verify_edit_token(current, edit_token):
            raise ApiError(409, "Дело изменено, обновите страницу.")
        current_ver = _row_version_int(current)
        changed_fields = {
            key: val for key, val in parsed_fields.items()
            if _field_changed(current.get(key), val, key)
        }
        if changed_fields:
            moment = now_msk_iso()
            mod.upsert_reestr(conn, number, changed_fields, actor=actor, via="manual", now=moment)
            after_raw = conn.execute(
                "SELECT version FROM reestr_cases WHERE number = ?",
                (number,),
            ).fetchone()
            if after_raw is not None and _row_version_int(dict(after_raw)) <= current_ver:
                conn.execute(
                    "UPDATE reestr_cases SET version = ? WHERE number = ?",
                    (current_ver + 1, number),
                )


def _delete_case(
    request: Request,
    number: str,
    actor: str,
    *,
    edit_token: str,
    mode: str,
    mod,
) -> None:
    if mode == "demo":
        _stub_store(request).soft_delete(number, actor, edit_token=edit_token)
        return
    if mode != "db":
        raise ApiError(503, "Бэкенд реестра не подключён.")
    db = request.app.state.db
    fn = getattr(mod, "soft_delete", None) or getattr(mod, "delete_reestr", None) or getattr(mod, "soft_delete_reestr", None)
    if callable(fn):
        params = list(inspect.signature(fn).parameters.values())
        if params and params[0].name == "conn":
            with db.tx() as conn:
                _ensure_reestr_version_col(conn)
                row = conn.execute(
                    "SELECT * FROM reestr_cases WHERE number = ? AND deleted_at = ''",
                    (number,),
                ).fetchone()
                if row is None:
                    raise ApiError(404, "Запись реестра не найдена.")
                if not _verify_edit_token(dict(row), edit_token):
                    raise ApiError(409, "Дело изменено, обновите страницу.")
                fn(conn, number, actor=actor)
            return
        row = db.one("SELECT * FROM reestr_cases WHERE number = ? AND deleted_at = ''", (number,))
        if row is None:
            raise ApiError(404, "Запись реестра не найдена.")
        if not _verify_edit_token(row, edit_token):
            raise ApiError(409, "Дело изменено, обновите страницу.")
        _call_with_db(fn, db, number, actor=actor)
        return
    with db.tx() as conn:
        _ensure_reestr_version_col(conn)
        row = conn.execute(
            "SELECT * FROM reestr_cases WHERE number = ? AND deleted_at = ''",
            (number,),
        ).fetchone()
        if row is None:
            raise ApiError(404, "Запись реестра не найдена.")
        current = dict(row)
        if not _verify_edit_token(current, edit_token):
            raise ApiError(409, "Дело изменено, обновите страницу.")
        moment = now_msk_iso()
        next_ver = _row_version_int(current) + 1
        conn.execute(
            "UPDATE reestr_cases SET deleted_at = ?, last_change_at = ?, updated_at = ?, version = ? WHERE number = ?",
            (moment, moment, moment, next_ver, number),
        )
        conn.execute(
            "INSERT INTO reestr_log (number, at, actor, via, field, old_value, new_value) "
            "VALUES (?, ?, ?, 'manual', '_delete', '', ?)",
            (number, moment, actor, moment),
        )


def _package_id_map(db, rows: list[dict]) -> tuple[set[int], dict[str, int]]:
    pkg_ids = {int(r["package_id"]) for r in rows if r.get("package_id")}
    numbers = {str(r["number"]) for r in rows if r.get("number")}
    existing_ids: set[int] = set()
    by_number: dict[str, int] = {}
    if pkg_ids:
        placeholders = ",".join("?" for _ in pkg_ids)
        for row in db.q(f"SELECT id FROM packages WHERE id IN ({placeholders})", tuple(pkg_ids)):
            existing_ids.add(int(row["id"]))
    if numbers:
        placeholders = ",".join("?" for _ in numbers)
        for row in db.q(f"SELECT id, number FROM packages WHERE number IN ({placeholders})", tuple(numbers)):
            by_number[str(row["number"])] = int(row["id"])
    return existing_ids, by_number


def _view_row(
    row: dict,
    settings: dict[str, str],
    *,
    existing_pkg_ids: set[int] | None = None,
    pkg_by_number: dict[str, int] | None = None,
    demo_query: bool = False,
) -> dict:
    unparsed = set(_parse_json_list(row.get("unparsed_json")))
    manual = set(_parse_json_list(row.get("manual_json")))
    out = dict(row)
    out["unparsed"] = unparsed
    out["manual"] = manual
    out["version"] = _row_version(row)
    out["stage_label"] = STAGE_LABEL.get(row.get("reestr_stage", ""), row.get("reestr_stage", ""))
    out["updated_label"] = _fmt_msk_dt(row.get("last_change_at") or row.get("updated_at") or "")
    out["received_label"] = _fmt_msk_dt(row.get("received_at") or "")
    out["last_change_label"] = _fmt_msk_dt(row.get("last_change_at") or "")
    out["f02_order_date_label"] = _fmt_date_ru(row.get("f02_order_date") or "")
    out["f15_our_order_date_label"] = _fmt_date_ru(row.get("f15_our_order_date") or "")

    amt = row.get("f09_amount_rub")
    out["f09_amount_label"] = money(amt) if amt is not None and amt != "" else ""

    c_no = row.get("f01_order_no") or ""
    c_dt = out["f02_order_date_label"]
    if c_no and c_dt:
        out["customer_order_joined"] = f"{c_no} от {c_dt}"
    else:
        out["customer_order_joined"] = c_no or c_dt

    o_no = row.get("f15_our_order_no") or ""
    o_dt = out["f15_our_order_date_label"]
    if o_no and o_dt:
        out["our_order_joined"] = f"{o_no} от {o_dt}"
    else:
        out["our_order_joined"] = o_no or o_dt

    if settings.get("id_source") == "case_number":
        out["id_display"] = row.get("number") or ""
    else:
        out["id_display"] = row.get("f12_ext_id") or ""

    out["tn_label"] = "да" if int(row.get("f17_tn_sent") or 0) == 1 else "нет"
    out["tn_sent_label"] = _fmt_msk_dt(row.get("tn_sent_at") or "") if row.get("tn_sent_at") else ""

    linked_pkg_id = None
    raw_pkg_id = row.get("package_id")
    if raw_pkg_id and existing_pkg_ids and int(raw_pkg_id) in existing_pkg_ids:
        linked_pkg_id = int(raw_pkg_id)
    elif pkg_by_number and row.get("number") in pkg_by_number:
        linked_pkg_id = pkg_by_number[row["number"]]
    out["linked_package_id"] = linked_pkg_id
    out["package_href"] = f"/packages/{linked_pkg_id}" if linked_pkg_id else ""
    out["card_href"] = f"/reestr/{row['number']}{'?demo=1' if demo_query else ''}"
    return out


def _view_log(entry: dict) -> dict:
    item = dict(entry)
    field = item.get("field") or ""
    item["at_label"] = _fmt_msk_dt(item.get("at") or "")
    item["field_label"] = FIELD_LABELS.get(field, field)
    old_v = item.get("old_value") or ""
    new_v = item.get("new_value") or ""
    if field in {"_stage", "_create"}:
        old_v = STAGE_LABEL.get(old_v, old_v)
        new_v = STAGE_LABEL.get(new_v, new_v)
    elif field == "f17_tn_sent":
        old_v = "да" if old_v == "1" else ("нет" if old_v == "0" else old_v)
        new_v = "да" if new_v == "1" else ("нет" if new_v == "0" else new_v)
    item["old_label"] = old_v or "—"
    item["new_label"] = new_v or "—"
    return item


def _parse_date(raw: str, label: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if not _DATE_RE.fullmatch(val):
        raise ApiError(422, f"Неверная дата «{label}»: нужен формат ГГГГ-ММ-ДД.")
    try:
        date.fromisoformat(val)
    except ValueError as exc:
        raise ApiError(422, f"Несуществующая дата «{label}».") from exc
    return val


def _extract_filters(request: Request, settings: dict[str, str]) -> tuple[dict, bool]:
    qp = request.query_params
    explicit_dates = "date_from" in qp or "date_to" in qp
    raw_from = qp.get("date_from", "")
    raw_to = qp.get("date_to", "")
    if not explicit_dates and settings.get("default_period") == "today":
        today = today_msk()
        raw_from = today
        raw_to = today

    filters = {
        "date_from": raw_from.strip(),
        "date_to": raw_to.strip(),
        "date_by": (qp.get("date_by") or "received").strip(),
        "stage": (qp.get("stage") or "").strip(),
        "customer": (qp.get("customer") or "").strip(),
        "carrier": (qp.get("carrier") or "").strip(),
        "driver": (qp.get("driver") or "").strip(),
        "tn": (qp.get("tn") or "").strip(),
        "q": (qp.get("q") or "").strip()[:QUERY_MAX],
        "sort": (qp.get("sort") or "").strip(),
        "dir": (qp.get("dir") or "").strip().lower(),
        "page": _page_num(qp.get("page", "")),
    }
    return filters, explicit_dates


def _validate_filters(filters: dict) -> None:
    d_from = _parse_date(filters["date_from"], "С")
    d_to = _parse_date(filters["date_to"], "По")
    if d_from and d_to and d_from > d_to:
        raise ApiError(422, "Дата начала периода больше даты окончания.")
    if filters["date_by"] not in {"received", "order"}:
        raise ApiError(422, "Неверный тип даты периода.")
    if filters["stage"] and filters["stage"] not in STAGE_LABEL:
        raise ApiError(422, "Неизвестная стадия реестра.")
    if filters["tn"] and filters["tn"] not in {"yes", "no"}:
        raise ApiError(422, "Фильтр ТН допускает значения: все, да или нет.")
    check_sort(filters.get("sort", ""), filters.get("dir", ""))


def _build_query(
    filters: dict,
    explicit_dates: bool = True,
    *,
    demo_query: bool = False,
    **overrides,
) -> str:
    merged = dict(filters)
    merged.update(overrides)
    params: list[tuple[str, str]] = []
    if explicit_dates or merged.get("date_from") or merged.get("date_to"):
        params.append(("date_from", merged.get("date_from", "")))
        params.append(("date_to", merged.get("date_to", "")))
    if merged.get("date_by") and merged["date_by"] != "received":
        params.append(("date_by", merged["date_by"]))
    if merged.get("stage"):
        params.append(("stage", merged["stage"]))
    if merged.get("customer"):
        params.append(("customer", merged["customer"]))
    if merged.get("carrier"):
        params.append(("carrier", merged["carrier"]))
    if merged.get("driver"):
        params.append(("driver", merged["driver"]))
    if merged.get("tn"):
        params.append(("tn", merged["tn"]))
    if merged.get("q"):
        params.append(("q", merged["q"]))
    if merged.get("sort"):
        params.append(("sort", merged["sort"]))
        params.append(("dir", merged.get("dir") or "asc"))
    page = int(merged.get("page") or 1)
    if page > 1:
        params.append(("page", str(page)))
    if demo_query:
        params.append(("demo", "1"))
    return urlencode(params)


def _render_reestr(
    request: Request,
    settings: dict[str, str],
    filters: dict,
    explicit_dates: bool,
    *,
    mode: str,
    mod,
    demo_query: bool = False,
    filter_err: str = "",
    status_code: int = 200,
    settings_form: dict[str, str] | None = None,
    settings_err: str = "",
    backend_err: str = "",
):
    backend_unavailable = mode == "unavailable"
    if backend_unavailable or filter_err:
        data = {"items": [], "totals": _compute_totals([]), "page": 1, "pages": 1, "total": 0}
    else:
        data = _select_reestr(request, filters, mode=mode, mod=mod)

    raw_items = data.get("items") or []
    existing_pkg_ids, pkg_by_number = (
        _package_id_map(request.app.state.db, raw_items) if raw_items else (set(), {})
    )
    rows = [
        _view_row(
            item,
            settings,
            existing_pkg_ids=existing_pkg_ids,
            pkg_by_number=pkg_by_number,
            demo_query=demo_query,
        )
        for item in raw_items
    ]
    totals = data.get("totals") or _compute_totals(raw_items)
    totals = dict(totals)
    totals["amount_sum_label"] = money(totals.get("amount_sum") or 0)

    page = int(data.get("page") or 1)
    pages = int(data.get("pages") or 1)
    total = int(data.get("total") or 0)
    offset = (page - 1) * LIST_PAGE_SIZE

    def stage_href(code: str) -> str:
        qs = _build_query(filters, explicit_dates=True, demo_query=demo_query, stage=code, page=1)
        return f"/reestr?{qs}" if qs else "/reestr"

    cur_sort = filters.get("sort") or ""
    cur_dir = (filters.get("dir") or "asc") if cur_sort else ""

    def sort_href(code: str) -> str:
        # Повторный клик по той же колонке меняет направление, новая колонка начинает с возрастания.
        new_dir = ("desc" if cur_dir == "asc" else "asc") if cur_sort == code else "asc"
        qs = _build_query(filters, explicit_dates=True, demo_query=demo_query, sort=code, dir=new_dir, page=1)
        return f"/reestr?{qs}"

    def sort_state(code: str) -> str:
        if cur_sort != code:
            return "none"
        return "ascending" if cur_dir == "asc" else "descending"

    # ВАЖНО ДЛЯ S3-6: выгрузка использует те же query-параметры фильтров.
    export_qs = _build_query(filters, explicit_dates=True, demo_query=demo_query, page=1)
    export_href = f"/reestr/export.xlsx?{export_qs}" if export_qs else "/reestr/export.xlsx"

    prev_qs = _build_query(filters, explicit_dates=True, demo_query=demo_query, page=page - 1)
    next_qs = _build_query(filters, explicit_dates=True, demo_query=demo_query, page=page + 1)

    ctx = base_ctx(request, "reestr")
    note_code = request.query_params.get("note", "")
    if note_code in REESTR_NOTES and not backend_unavailable:
        ctx["note"] = REESTR_NOTES[note_code]
    if backend_err:
        ctx["err"] = backend_err
    elif settings_err:
        ctx["err"] = settings_err

    reestr_reset_href = "/reestr?demo=1" if demo_query else "/reestr"
    reestr_all_href = "/reestr?date_from=&date_to=&demo=1" if demo_query else "/reestr?date_from=&date_to="

    ctx.update({
        "rows": rows,
        "totals": totals,
        "filters": filters,
        "filter_err": filter_err,
        "settings": settings_form or settings,
        "settings_labels": SETTINGS_LABELS,
        "reestr_stages": REESTR_STAGES,
        "stage_href": stage_href,
        "sort_href": sort_href,
        "sort_state": sort_state,
        "sort_options": SORT_OPTIONS,
        "export_href": export_href,
        "demo_mode": mode == "demo",
        "demo_query": demo_query,
        "backend_unavailable": backend_unavailable,
        "reestr_reset_href": reestr_reset_href,
        "reestr_all_href": reestr_all_href,
        "pager": {
            "page": page,
            "pages": pages,
            "start": offset + 1 if rows else 0,
            "stop": offset + len(rows),
            "total": total,
            "prev": (f"/reestr?{prev_qs}" if prev_qs else "/reestr") if page > 1 else "",
            "next": (f"/reestr?{next_qs}" if next_qs else "/reestr") if page < pages else "",
        },
    })
    return templates.TemplateResponse(request, "reestr.html", ctx, status_code=status_code)


def _unavailable_reestr_response(request: Request, *, demo_query: bool = False):
    settings = dict(DEFAULT_SETTINGS)
    filters, explicit_dates = _extract_filters(request, settings)
    return _render_reestr(
        request,
        settings,
        filters,
        explicit_dates,
        mode="unavailable",
        mod=None,
        demo_query=demo_query,
        status_code=503,
        backend_err="Реестр заявок не подключён: отсутствует модуль app.reestr или таблица reestr_cases.",
    )


def _unavailable_card_response(request: Request):
    ctx = base_ctx(request, "reestr")
    ctx["err"] = "Реестр заявок не подключён: отсутствует модуль app.reestr или таблица reestr_cases."
    ctx.update({
        "missing_title": "ATI Delivery · CRM — реестр не подключён",
        "missing_heading": "Реестр заявок не подключён",
        "missing_text": "Отсутствует модуль app.reestr или таблица reestr_cases в базе CRM. Для просмотра тестовых данных используйте ?demo=1 или REESTR_DEMO=1.",
        "missing_back_href": "/reestr",
        "missing_back_label": "К реестру",
    })
    return templates.TemplateResponse(request, "missing.html", ctx, status_code=503)


@router.get("/reestr")
def page_reestr(request: Request):
    mode, mod = _backend_mode(request)
    demo_query = _demo_query_enabled(request)
    if mode == "unavailable":
        return _unavailable_reestr_response(request, demo_query=demo_query)
    settings = _get_settings(request, mode=mode, mod=mod)
    filters, explicit_dates = _extract_filters(request, settings)
    try:
        _validate_filters(filters)
    except ApiError as exc:
        return _render_reestr(
            request,
            settings,
            filters,
            explicit_dates,
            mode=mode,
            mod=mod,
            demo_query=demo_query,
            filter_err=exc.message,
            status_code=exc.status,
        )
    return _render_reestr(
        request,
        settings,
        filters,
        explicit_dates,
        mode=mode,
        mod=mod,
        demo_query=demo_query,
    )


@router.post("/reestr/settings")
async def page_reestr_settings(request: Request):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_admin(request)
    except ApiError as exc:
        return _json_fail(exc)

    mode, mod = _backend_mode(request, form)
    demo_query = _demo_query_enabled(request, form)
    if mode == "unavailable":
        return _unavailable_reestr_response(request, demo_query=demo_query)

    current_settings = _get_settings(request, mode=mode, mod=mod)
    candidate = {}
    for key in ("close_hour", "id_source", "pair_mode_customer", "pair_mode_ours", "default_period"):
        raw = _form_last(form, key).strip()
        candidate[key] = raw or str(current_settings.get(key, ""))

    err = ""
    if not _HOUR_RE.fullmatch(candidate["close_hour"]):
        err = "Час закрытия дня должен быть в формате ЧЧ:ММ (например 19:00)."
    elif candidate["id_source"] not in {"case_number", "ext_id", "manual"}:
        err = "Неверный источник колонки id."
    elif candidate["pair_mode_customer"] not in {"split", "joined"}:
        err = "Неверный режим колонок заявки заказчика."
    elif candidate["pair_mode_ours"] not in {"joined", "split"}:
        err = "Неверный режим колонок нашей заявки."
    elif candidate["default_period"] not in {"today", "all"}:
        err = "Неверный период по умолчанию."

    current_settings = _get_settings(request, mode=mode, mod=mod)
    if err:
        filters, explicit_dates = _extract_filters(request, current_settings)
        return _render_reestr(
            request,
            current_settings,
            filters,
            explicit_dates,
            mode=mode,
            mod=mod,
            demo_query=demo_query,
            status_code=422,
            settings_form=candidate,
            settings_err=err,
        )

    try:
        _save_settings(request, candidate, mode=mode, mod=mod)
    except ApiError as exc:
        filters, explicit_dates = _extract_filters(request, current_settings)
        return _render_reestr(
            request,
            current_settings,
            filters,
            explicit_dates,
            mode=mode,
            mod=mod,
            demo_query=demo_query,
            status_code=exc.status,
            settings_form=candidate,
            settings_err=exc.message,
        )
    target = "/reestr?note=settings&demo=1" if demo_query else "/reestr?note=settings"
    return RedirectResponse(target, status_code=303)


def _load_card_or_404(
    request: Request,
    number: str,
    *,
    mode: str,
    mod,
    demo_query: bool = False,
):
    try:
        _, _, canon = canonical_number(number)
        row, logs = _get_case(request, canon, mode=mode, mod=mod)
    except ApiError:
        return None
    settings = _get_settings(request, mode=mode, mod=mod)
    existing_pkg_ids, pkg_by_number = _package_id_map(request.app.state.db, [row])
    item = _view_row(
        row,
        settings,
        existing_pkg_ids=existing_pkg_ids,
        pkg_by_number=pkg_by_number,
        demo_query=demo_query,
    )
    return item, [_view_log(entry) for entry in logs]


def _format_conflict_value(key: str, val, *, raw_text: str | None = None) -> str:
    if key == "f17_tn_sent":
        return "да" if int(val or 0) == 1 else "нет"
    if key in {"f02_order_date", "f15_our_order_date"}:
        return _fmt_date_ru(str(val or "")) or "—"
    if key == "f09_amount_rub":
        if val is None or val == "":
            return raw_text if raw_text else "—"
        return money(int(val))
    text = str(val or "")
    return text or "—"


def _conflict_diffs(fresh_item: dict, parsed: dict, raw_form: dict) -> list[dict]:
    diffs: list[dict] = []
    for key in ALL_EDIT_FIELDS:
        if _field_changed(fresh_item.get(key), parsed.get(key), key):
            diffs.append({
                "field": key,
                "label": FIELD_LABELS.get(key, key),
                "current": _format_conflict_value(key, fresh_item.get(key)),
                "submitted": _format_conflict_value(
                    key,
                    parsed.get(key),
                    raw_text=str(raw_form.get(key) or ""),
                ),
            })
    return diffs


def _raw_conflict_diffs(fresh_item: dict, form) -> list[dict]:
    """Сравнивает отправленные строковые поля с актуальной записью без разбора сумм и дат."""
    diffs: list[dict] = []
    for key in ALL_EDIT_FIELDS:
        if key == "f17_tn_sent":
            cur_val = 1 if int(fresh_item.get(key) or 0) == 1 else 0
            if key not in form and not cur_val:
                continue
            sub_val = 1 if _form_last(form, key).strip() in {"1", "on", "true", "yes"} else 0
            if cur_val != sub_val:
                diffs.append({
                    "field": key,
                    "label": FIELD_LABELS.get(key, key),
                    "current": "да" if cur_val else "нет",
                    "submitted": "да" if sub_val else "нет",
                })
            continue
        if key not in form:
            continue
        sub_raw = _form_last(form, key).replace("\x00", "").strip()
        if key == "f09_amount_rub":
            cur_amt = fresh_item.get(key)
            cur_raw = "" if cur_amt in (None, "") else str(int(cur_amt))
            cur_label = _format_conflict_value(key, cur_amt)
        elif key in {"f02_order_date", "f15_our_order_date"}:
            cur_raw = str(fresh_item.get(key) or "")
            cur_label = _format_conflict_value(key, cur_raw)
        else:
            cur_raw = str(fresh_item.get(key) or "")
            cur_label = cur_raw or "—"
        if sub_raw != cur_raw:
            sub_label = (sub_raw[:500] + "…") if len(sub_raw) > 500 else (sub_raw or "—")
            diffs.append({
                "field": key,
                "label": FIELD_LABELS.get(key, key),
                "current": cur_label,
                "submitted": sub_label,
            })
    return diffs


def _card_ctx(
    request: Request,
    item: dict,
    logs: list[dict],
    *,
    mode: str,
    demo_query: bool,
    form_data: dict | None = None,
    edit_token: str | None = None,
    confirm_delete: bool = False,
    conflict: bool = False,
    conflict_diffs: list[dict] | None = None,
    err: str = "",
) -> dict:
    ctx = base_ctx(request, "reestr", current_id=item.get("linked_package_id"))
    note_code = request.query_params.get("note", "")
    if note_code in REESTR_NOTES and not err:
        ctx["note"] = REESTR_NOTES[note_code]
    if err:
        ctx["err"] = err
    ctx.update({
        "item": item,
        "form_data": item if conflict else (form_data or item),
        "edit_token": "" if conflict else (_make_edit_token(item) if edit_token is None else edit_token),
        "logs": logs,
        "confirm_delete": False if conflict else confirm_delete,
        "conflict": conflict,
        "conflict_diffs": conflict_diffs or [],
        "demo_mode": mode == "demo",
        "demo_query": demo_query,
        "reestr_href": "/reestr?demo=1" if demo_query else "/reestr",
        "edit_action": f"/reestr/{item['number']}/edit{'?demo=1' if demo_query else ''}",
        "delete_confirm_href": f"/reestr/{item['number']}/delete{'?demo=1' if demo_query else ''}",
        "delete_action": f"/reestr/{item['number']}/delete{'?demo=1' if demo_query else ''}",
    })
    return ctx


@router.get("/api/reestr")
def api_reestr(request: Request):
    mode, mod = _backend_mode(request)
    if mode != "db":
        raise ApiError(503, "Бэкенд реестра не подключён.")
    with request.app.state.db.tx() as conn:
        return mod.select_reestr(conn, dict(request.query_params))


@router.get("/api/reestr/{number}")
def api_reestr_one(request: Request, number: str):
    mode, mod = _backend_mode(request)
    if mode != "db":
        raise ApiError(503, "Бэкенд реестра не подключён.")
    with request.app.state.db.tx() as conn:
        return mod.case_detail(conn, number)


@router.get("/reestr/export.xlsx")
def export_reestr(request: Request):
    mode, mod = _backend_mode(request)
    if mode != "db":
        raise ApiError(503, "Бэкенд реестра не подключён.")
    import app.reestr_xlsx as xlsx
    moment = mod.now_msk()
    with request.app.state.db.tx() as conn:
        payload = mod.select_reestr(conn, dict(request.query_params), now=moment, paginate=False)
    blob = xlsx.xlsx_bytes(
        payload["items"],
        payload["settings"],
        now=moment,
        date_from=payload["filters"]["date_from"],
        date_to=payload["filters"]["date_to"],
    )
    filename = xlsx.export_filename(moment)
    return Response(
        content=blob,
        media_type=xlsx.XLSX_MIME,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ВАЖНО ДЛЯ S3-6: маршрут @router.get("/reestr/export.xlsx") должен быть
# объявлен ДО @router.get("/reestr/{number}"), иначе карточка перехватит
# запрос выгрузки (number="export.xlsx") и вернёт 404.
@router.get("/reestr/{number}")
def page_reestr_card(request: Request, number: str):
    mode, mod = _backend_mode(request)
    demo_query = _demo_query_enabled(request)
    if mode == "unavailable":
        return _unavailable_card_response(request)
    loaded = _load_card_or_404(request, number, mode=mode, mod=mod, demo_query=demo_query)
    if loaded is None:
        ctx = base_ctx(request, "reestr")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    item, logs = loaded
    ctx = _card_ctx(request, item, logs, mode=mode, demo_query=demo_query)
    return templates.TemplateResponse(request, "reestr_card.html", ctx)


@router.get("/reestr/{number}/delete")
def page_reestr_delete_confirm(request: Request, number: str):
    require_admin(request)
    mode, mod = _backend_mode(request)
    demo_query = _demo_query_enabled(request)
    if mode == "unavailable":
        return _unavailable_card_response(request)
    loaded = _load_card_or_404(request, number, mode=mode, mod=mod, demo_query=demo_query)
    if loaded is None:
        ctx = base_ctx(request, "reestr")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    item, logs = loaded
    ctx = _card_ctx(request, item, logs, mode=mode, demo_query=demo_query, confirm_delete=True)
    return templates.TemplateResponse(request, "reestr_card.html", ctx)


def _parse_edit_form(form) -> tuple[dict, dict, str]:
    raw_form: dict = {}
    parsed: dict = {}
    err = ""

    for key in TEXT_FIELDS:
        val = _form_last(form, key).replace("\x00", "").strip()
        raw_form[key] = val
        if len(val) > 500 and not err:
            err = f"Поле «{FIELD_LABELS[key]}» длиннее 500 символов."
        parsed[key] = val[:500]

    for key in ("f02_order_date", "f15_our_order_date"):
        val = _form_last(form, key).strip()
        raw_form[key] = val
        if val and not err:
            try:
                _parse_date(val, FIELD_LABELS[key])
            except ApiError as exc:
                err = exc.message
        parsed[key] = val

    raw_amt = _form_last(form, "f09_amount_rub").strip()
    raw_form["f09_amount_rub"] = raw_amt
    if raw_amt == "":
        parsed["f09_amount_rub"] = None
    else:
        cleaned = raw_amt.replace(" ", "").replace("\u00a0", "").replace("₽", "")
        if not re.fullmatch(r"[0-9]+", cleaned):
            if not err:
                err = "Сумма должна быть целым неотрицательным числом."
        elif len(cleaned) > 64:
            if not err:
                err = "Сумма слишком велика (максимум 100 000 000 ₽)."
        else:
            significant = cleaned.lstrip("0") or "0"
            if len(significant) > 9 or int(significant) > 100_000_000:
                if not err:
                    err = "Сумма слишком велика (максимум 100 000 000 ₽)."
            else:
                parsed["f09_amount_rub"] = int(significant)

    tn_val = 1 if _form_last(form, "f17_tn_sent").strip() in {"1", "on", "true", "yes"} else 0
    raw_form["f17_tn_sent"] = tn_val
    parsed["f17_tn_sent"] = tn_val
    return parsed, raw_form, err


@router.post("/reestr/{number}/edit")
async def page_reestr_edit(request: Request, number: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_writer(request)
    except ApiError as exc:
        return _json_fail(exc)

    mode, mod = _backend_mode(request, form)
    demo_query = _demo_query_enabled(request, form)
    if mode == "unavailable":
        return _unavailable_card_response(request)

    loaded = _load_card_or_404(request, number, mode=mode, mod=mod, demo_query=demo_query)
    if loaded is None:
        ctx = base_ctx(request, "reestr")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    item, logs = loaded

    submitted_token = _form_last(form, "edit_token")
    if not _verify_edit_token(item, submitted_token):
        ctx = _card_ctx(
            request,
            item,
            logs,
            mode=mode,
            demo_query=demo_query,
            conflict=True,
            conflict_diffs=_raw_conflict_diffs(item, form),
            err="Дело изменено, обновите страницу.",
        )
        return templates.TemplateResponse(request, "reestr_card.html", ctx, status_code=409)

    parsed, raw_form, err = _parse_edit_form(form)

    if err:
        ctx = _card_ctx(
            request,
            item,
            logs,
            mode=mode,
            demo_query=demo_query,
            form_data={**item, **raw_form},
            edit_token=submitted_token,
            err=err,
        )
        return templates.TemplateResponse(request, "reestr_card.html", ctx, status_code=422)

    try:
        _save_case_edit(
            request,
            item["number"],
            parsed,
            _actor_login(request),
            edit_token=submitted_token,
            mode=mode,
            mod=mod,
        )
    except ApiError as exc:
        if exc.status == 404:
            ctx = base_ctx(request, "reestr")
            return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
        fresh = _load_card_or_404(request, item["number"], mode=mode, mod=mod, demo_query=demo_query)
        fresh_item, fresh_logs = fresh if fresh is not None else (item, logs)
        if exc.status == 409:
            ctx = _card_ctx(
                request,
                fresh_item,
                fresh_logs,
                mode=mode,
                demo_query=demo_query,
                conflict=True,
                conflict_diffs=_conflict_diffs(fresh_item, parsed, raw_form),
                err=exc.message,
            )
            return templates.TemplateResponse(request, "reestr_card.html", ctx, status_code=409)
        kept_token = submitted_token if _verify_edit_token(fresh_item, submitted_token) else ""
        ctx = _card_ctx(
            request,
            fresh_item,
            fresh_logs,
            mode=mode,
            demo_query=demo_query,
            form_data={**fresh_item, **raw_form},
            edit_token=kept_token,
            err=exc.message,
        )
        return templates.TemplateResponse(request, "reestr_card.html", ctx, status_code=exc.status)

    suffix = "note=saved&demo=1" if demo_query else "note=saved"
    return RedirectResponse(f"/reestr/{item['number']}?{suffix}", status_code=303)


@router.post("/reestr/{number}/delete")
async def page_reestr_delete(request: Request, number: str):
    form = await request.form()
    try:
        check_csrf(request, form.get("csrf"))
        require_admin(request)
    except ApiError as exc:
        return _json_fail(exc)

    mode, mod = _backend_mode(request, form)
    demo_query = _demo_query_enabled(request, form)
    if mode == "unavailable":
        return _unavailable_card_response(request)

    loaded = _load_card_or_404(request, number, mode=mode, mod=mod, demo_query=demo_query)
    if loaded is None:
        ctx = base_ctx(request, "reestr")
        return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
    item, logs = loaded

    submitted_token = _form_last(form, "edit_token")
    if not _verify_edit_token(item, submitted_token):
        ctx = _card_ctx(
            request,
            item,
            logs,
            mode=mode,
            demo_query=demo_query,
            conflict=True,
            err="Дело изменено, обновите страницу.",
        )
        return templates.TemplateResponse(request, "reestr_card.html", ctx, status_code=409)

    try:
        _delete_case(
            request,
            item["number"],
            _actor_login(request),
            edit_token=submitted_token,
            mode=mode,
            mod=mod,
        )
    except ApiError as exc:
        if exc.status == 404:
            ctx = base_ctx(request, "reestr")
            return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
        if exc.status == 409:
            loaded = _load_card_or_404(request, number, mode=mode, mod=mod, demo_query=demo_query)
            if loaded is None:
                ctx = base_ctx(request, "reestr")
                return templates.TemplateResponse(request, "missing.html", ctx, status_code=404)
            fresh_item, fresh_logs = loaded
            ctx = _card_ctx(
                request,
                fresh_item,
                fresh_logs,
                mode=mode,
                demo_query=demo_query,
                conflict=True,
                err=exc.message,
            )
            return templates.TemplateResponse(request, "reestr_card.html", ctx, status_code=409)
        raise

    suffix = "note=deleted&demo=1" if demo_query else "note=deleted"
    return RedirectResponse(f"/reestr?{suffix}", status_code=303)

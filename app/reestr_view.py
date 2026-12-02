"""Сортировка и поиск по номеру дела для реестра заявок.

Чистые функции без обращения к БД: их использует и app.reestr (боевая выборка),
и демо-заглушка в app.reestr_ui. Сортировка серверная: на странице 50 строк из многих,
поэтому сортировать только видимую страницу нельзя.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from app.logic import ApiError

# Порядок как на воронке: от «Принята» к «Архиву», «Отказ» в конце.
_STAGE_FUNNEL = (
    "prinyata", "podpisana", "otpravlena", "zerkalo", "v_puti",
    "vygruzhen", "tn_otpravleny", "arhiv", "otkaz",
)

# код колонки -> (тип, поле строки). Типы: num (номер дела), text, date, ts, int, stage.
SORT_COLUMNS: dict[str, tuple[str, str]] = {
    "number": ("num", "number"),
    "f01": ("text", "f01_order_no"),
    "f02": ("date", "f02_order_date"),
    "f03": ("text", "f03_customer"),
    "f04": ("text", "f04_customer_inn"),
    "f05": ("text", "f05_customer_addr"),
    "f06": ("text", "f06_route"),
    "f07": ("text", "f07_driver"),
    "f08": ("text", "f08_vehicle"),
    "f09": ("int", "f09_amount_rub"),
    "f10": ("text", "f10_payment"),
    "f11": ("text", "f11_postal_addr"),
    "f12": ("text", "f12_ext_id"),
    "f13": ("text", "f13_carrier"),
    "f14": ("text", "f14_carrier_inn"),
    "f15": ("text", "f15_our_order_no"),
    "f15d": ("date", "f15_our_order_date"),
    "f16": ("text", "f16_requests"),
    "f17": ("int", "f17_tn_sent"),
    "stage": ("stage", "reestr_stage"),
    "updated": ("ts", "last_change_at"),
}
SORT_DIRS = ("asc", "desc")
QUERY_MAX = 40

_NUM_RE = re.compile(r"\d+")
_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2212"
_MSK = timezone(timedelta(hours=3))


def check_sort(sort: str, direction: str) -> tuple[str, str]:
    """Проверяет параметры сортировки. Пустая сортировка — порядок по умолчанию."""
    sort = (sort or "").strip()
    direction = (direction or "").strip().lower()
    if sort and sort not in SORT_COLUMNS:
        raise ApiError(422, "Неизвестная колонка сортировки.")
    if direction and direction not in SORT_DIRS:
        raise ApiError(422, "Порядок сортировки: asc или desc.")
    if not sort:
        return "", ""
    return sort, direction or "asc"


def normalize_case_query(raw: str) -> str:
    """Приводит ввод к виду для поиска: без пробелов и дефисов, регистр не важен.

    Латинская «d» в начале считается русской «д» (раскладка). Пустой результат — поиска нет.
    """
    text = (raw or "").strip()[:QUERY_MAX]
    for ch in _DASHES:
        text = text.replace(ch, "-")
    text = re.sub(r"[\s\-]+", "", text).casefold()
    if text.startswith("d"):
        text = "д" + text[1:]
    return text


def case_query_matches(number: str, raw_query: str) -> bool:
    """Поиск по номеру дела вида Д-2026-0003. Подходит и часть номера: «0003», «2026-03», «д-2026»."""
    needle = normalize_case_query(raw_query)
    if not needle:
        return True
    hay = re.sub(r"[\s\-]+", "", (number or "")).casefold()
    return needle in hay


def _natural(text: str) -> str:
    return _NUM_RE.sub(lambda m: m.group().zfill(12), text.casefold())


def _number_key(value) -> tuple:
    match = re.fullmatch(r"\D*-(\d{4})-(\d+)", str(value or "").strip())
    if match:
        return (0, int(match.group(1)), int(match.group(2)), "")
    return (1, 0, 0, _natural(str(value or "")))


def _ts_key(value) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_MSK)
    return moment.timestamp()


def _date_key(value) -> str | None:
    text = str(value or "").strip()
    return text if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else None


def _int_key(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _key_for(kind: str, row: dict, field: str):
    value = row.get(field)
    if kind == "num":
        return _number_key(value)
    if kind == "text":
        text = str(value or "").strip()
        return _natural(text) if text else None
    if kind == "date":
        return _date_key(value)
    if kind == "ts":
        return _ts_key(value or row.get("updated_at"))
    if kind == "int":
        return _int_key(value)
    if kind == "stage":
        code = str(value or "")
        return _STAGE_FUNNEL.index(code) if code in _STAGE_FUNNEL else len(_STAGE_FUNNEL)
    return None


def sort_rows(rows: list[dict], sort: str, direction: str = "asc", *, id_source: str = "") -> list[dict]:
    """Сортирует строки реестра. Даты как даты, суммы как числа, номера дел по году и порядковому.

    Пустые значения всегда в конце, в любом направлении. Равные ключи сохраняют прежний порядок
    (по умолчанию это «поступила» от новых к старым).
    """
    sort, direction = check_sort(sort, direction)
    if not sort:
        return rows
    kind, field = SORT_COLUMNS[sort]
    if sort == "f12" and id_source == "case_number":
        kind, field = "num", "number"
    keyed = [(_key_for(kind, row, field), row) for row in rows]
    present = [pair for pair in keyed if pair[0] is not None]
    missing = [pair for pair in keyed if pair[0] is None]
    present.sort(key=lambda pair: pair[0], reverse=direction == "desc")
    return [row for _key, row in present] + [row for _key, row in missing]

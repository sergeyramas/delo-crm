"""Excel реестра. Библиотека openpyxl. Планировщика и рассылки нет.

Первая строка листа — отметка о сборе данных, вторая — заголовки Андрея.
Номер дела в файл не входит, кроме колонки id при id_source=case_number.
"""

from __future__ import annotations

from datetime import date, datetime
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.reestr import MSK, now_msk

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHEET_NAME = "Реестр заявок"
UNPARSED = "не разобрано"
EMPTY_MARK = "записей за день нет"

# Порядок Андрея при настройках по умолчанию (17 колонок).
_CUSTOMER_NO = ("customer_no", "Номер заявки заказчика", "text", "f01_order_no")
_CUSTOMER_DATE = ("customer_date", "Дата заявки заказчика", "date", "f02_order_date")
_CUSTOMER_JOINED = ("customer_joined", "№ от дата", "pair", ("f01_order_no", "f02_order_date"))
_TAIL_BEFORE_OURS = (
    ("customer", "Организация (заказчик)", "text", "f03_customer"),
    ("customer_inn", "ИНН заказчика", "text", "f04_customer_inn"),
    ("customer_addr", "Юридический адрес заказчика", "text", "f05_customer_addr"),
    ("route", "Маршрут", "text", "f06_route"),
    ("driver", "Водитель", "text", "f07_driver"),
    ("vehicle", "Авто", "text", "f08_vehicle"),
    ("amount", "Сумма", "amount", "f09_amount_rub"),
    ("payment", "Сроки / форма оплаты", "text", "f10_payment"),
    ("postal", "Почтовый адрес", "text", "f11_postal_addr"),
    ("ext_id", "id", "id", "f12_ext_id"),
    ("carrier", "Перевозчик", "text", "f13_carrier"),
    ("carrier_inn", "ИНН перевозчика", "text", "f14_carrier_inn"),
)
_OURS_JOINED = ("ours_joined", "Номер / дата заявки (наша, перевозчику)", "pair", ("f15_our_order_no", "f15_our_order_date"))
_OURS_NO = ("ours_no", "Номер заявки (наша, перевозчику)", "text", "f15_our_order_no")
_OURS_DATE = ("ours_date", "Дата заявки (наша, перевозчику)", "date", "f15_our_order_date")
_AFTER = (
    ("requests", "Просьбы заказчика", "text", "f16_requests"),
    ("tn", "ТН отправлены (да/нет)", "tn", "f17_tn_sent"),
)


def column_plan(settings: dict) -> list[tuple]:
    columns = []
    if settings.get("pair_mode_customer") == "joined":
        columns.append(_CUSTOMER_JOINED)
    else:
        columns.extend((_CUSTOMER_NO, _CUSTOMER_DATE))
    columns.extend(_TAIL_BEFORE_OURS)
    if settings.get("pair_mode_ours") == "split":
        columns.extend((_OURS_NO, _OURS_DATE))
    else:
        columns.append(_OURS_JOINED)
    columns.extend(_AFTER)
    return columns


def _parse_stamp_time(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        current = datetime.fromisoformat(text)
    except ValueError:
        return None
    if current.tzinfo is None:
        current = current.replace(tzinfo=MSK)
    return current.astimezone(MSK)


def _hhmm(rows: list[dict]) -> str | None:
    best = None
    for row in rows:
        current = _parse_stamp_time(row.get("last_change_at") or "")
        if current is None:
            continue
        if best is None or current > best:
            best = current
    if best is None:
        return None
    return best.strftime("%H:%M")


def _as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = (value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _closed(now: datetime, close_hour: str) -> bool:
    try:
        hour, minute = close_hour.split(":", 1)
        boundary = (int(hour), int(minute))
    except (ValueError, AttributeError):
        boundary = (19, 0)
    return (now.hour, now.minute) >= boundary


def collection_mark(rows: list[dict], date_from, date_to, close_hour: str, now) -> str:
    """Отметка первой строки. `now` задаёт проверку, системные часы не двигаем."""
    moment = now_msk(now)
    today = moment.date()
    start = _as_date(date_from)
    end = _as_date(date_to)
    includes_today = (start is None or start <= today) and (end is None or today <= end)
    entirely_past = end is not None and end < today
    hhmm = _hhmm(rows)
    if hhmm is None:
        return EMPTY_MARK
    if entirely_past or (includes_today and _closed(moment, close_hour)):
        return f"Данные собраны на {hhmm}"
    if includes_today and not _closed(moment, close_hour):
        return f"Данные на {hhmm} (день не закрыт)"
    return f"Данные собраны на {hhmm}"


def _unparsed(row: dict, key: str) -> bool:
    names = row.get("unparsed")
    if isinstance(names, list):
        return key in names
    return False


def _text_cell(row: dict, key: str):
    if _unparsed(row, key) or not (row.get(key) or ""):
        return UNPARSED
    return row.get(key) or ""


def _date_cell(row: dict, key: str):
    if _unparsed(row, key) or not (row.get(key) or ""):
        return UNPARSED
    parsed = _as_date(row.get(key))
    if parsed is None:
        return row.get(key) or UNPARSED
    return parsed


def _pair_cell(row: dict, number_key: str, date_key: str):
    number = "" if _unparsed(row, number_key) else (row.get(number_key) or "")
    parsed = None if _unparsed(row, date_key) else _as_date(row.get(date_key))
    if not number and parsed is None:
        return UNPARSED
    if number and parsed is not None:
        return f"{number} от {parsed.strftime('%d.%m.%Y')}"
    if number:
        return number
    return parsed.strftime("%d.%m.%Y")


def _id_cell(row: dict, settings: dict):
    source = settings.get("id_source") or "case_number"
    ext = row.get("f12_ext_id") or ""
    if source == "case_number":
        return row.get("number") or UNPARSED
    if source == "ext_id":
        if ext and not _unparsed(row, "f12_ext_id"):
            return ext
        if ext:
            return ext
        return row.get("number") or UNPARSED
    if ext and not _unparsed(row, "f12_ext_id"):
        return ext
    return UNPARSED


def _cell_value(row: dict, column: tuple, settings: dict):
    kind = column[2]
    if kind == "text":
        return _text_cell(row, column[3])
    if kind == "date":
        return _date_cell(row, column[3])
    if kind == "amount":
        if row.get("f09_amount_rub") is None or _unparsed(row, "f09_amount_rub"):
            return UNPARSED
        return int(row["f09_amount_rub"])
    if kind == "tn":
        return "да" if int(row.get("f17_tn_sent") or 0) == 1 else "нет"
    if kind == "id":
        return _id_cell(row, settings)
    if kind == "pair":
        number_key, date_key = column[3]
        return _pair_cell(row, number_key, date_key)
    return ""


def export_filename(now) -> str:
    moment = now_msk(now)
    return f"reestr_{moment.strftime('%Y-%m-%d_%H%M')}.xlsx"


def build_workbook(rows: list[dict], settings: dict, *, now, date_from="", date_to="") -> Workbook:
    columns = column_plan(settings)
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET_NAME
    width = len(columns)
    mark = collection_mark(rows, date_from, date_to, settings.get("close_hour") or "19:00", now)
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=width)
    stamp = sheet.cell(1, 1, mark)
    stamp.font = Font(italic=True)
    stamp.alignment = Alignment(horizontal="left", vertical="center")
    header_font = Font(bold=True)
    header_fill = PatternFill("solid", fgColor="D9E2F3")
    for index, column in enumerate(columns, start=1):
        cell = sheet.cell(2, index, column[1])
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        sheet.column_dimensions[get_column_letter(index)].width = min(42, max(14, len(column[1]) + 2))
    sheet.row_dimensions[1].height = 22
    sheet.freeze_panes = "A3"
    for row_index, row in enumerate(rows, start=3):
        for col_index, column in enumerate(columns, start=1):
            value = _cell_value(row, column, settings)
            cell = sheet.cell(row_index, col_index, value)
            if column[2] == "amount" and isinstance(value, int):
                cell.number_format = "#,##0"
            elif column[2] == "date" and isinstance(value, date) and not isinstance(value, datetime):
                cell.number_format = "DD.MM.YYYY"
    sheet.auto_filter.ref = f"A2:{get_column_letter(width)}{max(2, 2 + len(rows))}"
    return book


def xlsx_bytes(rows: list[dict], settings: dict, *, now, date_from="", date_to="") -> bytes:
    book = build_workbook(rows, settings, now=now, date_from=date_from, date_to=date_to)
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()

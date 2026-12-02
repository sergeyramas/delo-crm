"""Excel реестра: столбцы Андрея, сумма числом, отметка 19:00, период по умолчанию."""

from datetime import datetime, timedelta
from io import BytesIO

from openpyxl import load_workbook

from app.reestr import MSK, SETTING_DEFAULTS, upsert_reestr
from app.reestr_xlsx import build_workbook, collection_mark


def _inbound(client, number):
    response = client.post(
        "/s/inbound/doc",
        json={
            "source": "manual",
            "number": number,
            "client_name": "ООО Тестовый заказчик",
            "text": "заявка",
            "idempotent": True,
        },
        headers={"X-Inbound-Secret": client.app.state.settings.inbound_secret},
    )
    assert response.status_code == 200, response.text


def _sample_row():
    return {
        "number": "Д-2026-0101",
        "f01_order_no": "T-17",
        "f02_order_date": "2026-12-01",
        "f03_customer": "ООО Тестовый заказчик",
        "f04_customer_inn": "",
        "f05_customer_addr": "",
        "f06_route": "Город А -> Город Б",
        "f07_driver": "Иванов Тест",
        "f08_vehicle": "А000АА21",
        "f09_amount_rub": 150000,
        "f10_payment": "по сканам",
        "f11_postal_addr": "",
        "f12_ext_id": "",
        "f13_carrier": "ИП Образцов",
        "f14_carrier_inn": "",
        "f15_our_order_no": "Д-2026-0101",
        "f15_our_order_date": "2026-12-01",
        "f16_requests": "просьба позвонить",
        "f17_tn_sent": 0,
        "unparsed": ["f04_customer_inn", "f05_customer_addr", "f11_postal_addr", "f12_ext_id", "f14_carrier_inn"],
        "last_change_at": "2026-12-01T18:40:00+03:00",
    }


def _book(settings, now):
    book = build_workbook(
        [_sample_row()],
        settings,
        now=now,
        date_from="2026-12-01",
        date_to="2026-12-01",
    )
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return load_workbook(buffer)


def test_headers_amount_and_close_mark():
    settings = dict(SETTING_DEFAULTS)
    open_day = datetime(2026, 12, 1, 18, 59, tzinfo=MSK)
    closed = datetime(2026, 12, 1, 19, 1, tzinfo=MSK)
    morning = datetime(2026, 12, 1, 10, 0, tzinfo=MSK)
    assert collection_mark([_sample_row()], "2026-12-01", "2026-12-01", "19:00", open_day) == (
        "Данные на 18:40 (день не закрыт)"
    )
    assert collection_mark([_sample_row()], "2026-12-01", "2026-12-01", "19:00", closed) == (
        "Данные собраны на 18:40"
    )
    assert collection_mark([_sample_row()], "2026-11-01", "2026-11-30", "19:00", morning) == (
        "Данные собраны на 18:40"
    )
    assert collection_mark([], "2026-12-01", "2026-12-01", "19:00", closed) == "записей за день нет"

    opened = _book(settings, open_day)
    sheet = opened.active
    assert sheet.title == "Реестр заявок"
    assert sheet["A1"].value == "Данные на 18:40 (день не закрыт)"
    assert sheet.freeze_panes == "A3"
    headers = [cell.value for cell in sheet[2]]
    assert headers == [
        "Номер заявки заказчика",
        "Дата заявки заказчика",
        "Организация (заказчик)",
        "ИНН заказчика",
        "Юридический адрес заказчика",
        "Маршрут",
        "Водитель",
        "Авто",
        "Сумма",
        "Сроки / форма оплаты",
        "Почтовый адрес",
        "id",
        "Перевозчик",
        "ИНН перевозчика",
        "Номер / дата заявки (наша, перевозчику)",
        "Просьбы заказчика",
        "ТН отправлены (да/нет)",
    ]
    assert len(headers) == 17
    assert sheet.cell(3, 9).value == 150000
    assert isinstance(sheet.cell(3, 9).value, int)
    assert sheet.cell(3, 9).number_format == "#,##0"
    assert sheet.cell(3, 4).value == "не разобрано"
    assert sheet.cell(3, 12).value == "Д-2026-0101"
    assert sheet.cell(3, 17).value == "нет"
    closed_book = _book(settings, closed)
    assert closed_book.active["A1"].value == "Данные собраны на 18:40"


def test_settings_change_columns_without_code_edits():
    row = _sample_row()
    joined = dict(SETTING_DEFAULTS)
    joined["pair_mode_customer"] = "joined"
    book = build_workbook([row], joined, now=datetime(2026, 12, 1, 12, tzinfo=MSK), date_from="2026-12-01", date_to="2026-12-01")
    headers = [cell.value for cell in book.active[2]]
    assert len(headers) == 16
    assert headers[0] == "№ от дата"
    assert book.active.cell(3, 1).value == "T-17 от 01.12.2026"

    split = dict(SETTING_DEFAULTS)
    split["pair_mode_ours"] = "split"
    book = build_workbook([row], split, now=datetime(2026, 12, 1, 12, tzinfo=MSK), date_from="2026-12-01", date_to="2026-12-01")
    headers = [cell.value for cell in book.active[2]]
    assert len(headers) == 18
    assert "Номер заявки (наша, перевозчику)" in headers
    assert "Дата заявки (наша, перевозчику)" in headers

    manual = dict(SETTING_DEFAULTS)
    manual["id_source"] = "manual"
    book = build_workbook([row], manual, now=datetime(2026, 12, 1, 12, tzinfo=MSK), date_from="2026-12-01", date_to="2026-12-01")
    assert book.active.cell(3, 12).value == "не разобрано"
    external = dict(row)
    external["f12_ext_id"] = "ATI-TEST-1"
    external["unparsed"] = [name for name in row["unparsed"] if name != "f12_ext_id"]
    by_ext = dict(SETTING_DEFAULTS)
    by_ext["id_source"] = "ext_id"
    book = build_workbook([external], by_ext, now=datetime(2026, 12, 1, 12, tzinfo=MSK), date_from="2026-12-01", date_to="2026-12-01")
    assert book.active.cell(3, 12).value == "ATI-TEST-1"


def test_default_period_is_today_and_matches_api(client):
    today = datetime.now(MSK)
    yesterday = today - timedelta(days=1)
    _inbound(client, "Д-2026-0201")
    _inbound(client, "Д-2026-0202")
    db = client.app.state.db
    with db.tx() as conn:
        upsert_reestr(
            conn, "Д-2026-0201",
            {"f03_customer": "ООО Тестовый заказчик", "f09_amount_rub": 50000},
            actor="robot", via="robot", now=today,
        )
        upsert_reestr(
            conn, "Д-2026-0202",
            {"f03_customer": "ИП Образцов", "f09_amount_rub": 80000},
            actor="robot", via="robot", now=yesterday,
        )
    api = client.get("/api/reestr")
    assert api.status_code == 200, api.text
    body = api.json()
    assert body["total"] == 1
    assert body["items"][0]["number"] == "Д-2026-0201"
    exported = client.get("/reestr/export.xlsx")
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    disposition = exported.headers["content-disposition"]
    assert "attachment;" in disposition
    assert "reestr_" in disposition
    assert disposition.endswith('.xlsx"') or ".xlsx" in disposition
    book = load_workbook(BytesIO(exported.content))
    data = [row for row in book.active.iter_rows(min_row=3, values_only=True) if any(row)]
    assert len(data) == body["total"] == len(body["items"])
    wide = client.get("/api/reestr", params={"date_from": "2020-01-01", "date_to": "2099-12-31"})
    wide_file = client.get("/reestr/export.xlsx", params={"date_from": "2020-01-01", "date_to": "2099-12-31"})
    wide_book = load_workbook(BytesIO(wide_file.content))
    wide_rows = [row for row in wide_book.active.iter_rows(min_row=3, values_only=True) if any(row)]
    assert len(wide_rows) == wide.json()["total"] == 2

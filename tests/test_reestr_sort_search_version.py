"""PR #10, правки по приёмке: сортировка по заголовкам, поиск по номеру дела, карточки, версия."""

import re

import pytest

from app.logic import ApiError
from app.reestr import upsert_reestr
from app.reestr_view import case_query_matches, check_sort, normalize_case_query, sort_rows
from app.version import clean_version, detect_version
from tests.test_reestr_api import _inbound

WIDE = {"date_from": "2026-01-01", "date_to": "2026-12-31"}

CASES = [
    # номер, поступила, поля, стадия CRM
    ("Д-2026-0002", "2026-12-01T10:00:00+03:00", {
        "f02_order_date": "2026-11-15", "f03_customer": "Бета", "f09_amount_rub": 9000}, "nahodka"),
    ("Д-2026-0010", "2026-12-01T11:00:00+03:00", {
        "f02_order_date": "2026-02-03", "f03_customer": "Альфа", "f09_amount_rub": 120000}, "v_puti"),
    ("Д-2026-0003", "2026-12-01T12:00:00+03:00", {
        "f02_order_date": "2026-12-01", "f03_customer": "Гамма", "f09_amount_rub": 1500}, "otkaz"),
    ("Д-2026-0004", "2026-12-01T13:00:00+03:00", {"f03_customer": "Дельта"}, "nahodka"),
]


def _seed(client):
    db = client.app.state.db
    for number, moment, fields, stage in CASES:
        _inbound(client, number)
        with db.tx() as conn:
            upsert_reestr(conn, number, fields, actor="robot", via="robot", crm_stage=stage, now=moment)


def _api(client, **params):
    response = client.get("/api/reestr", params={**WIDE, **params})
    assert response.status_code == 200, response.text
    return response.json()


def _numbers(payload):
    return [item["number"] for item in payload["items"]]


# --- сортировка ---

def test_sort_numbers_as_numbers_and_empty_always_last(client):
    _seed(client)
    asc = _numbers(_api(client, sort="f09", dir="asc"))
    # 1500 < 9000 < 120000, а как строки было бы 120000 < 1500 < 9000. Пустая сумма в конце.
    assert asc == ["Д-2026-0003", "Д-2026-0002", "Д-2026-0010", "Д-2026-0004"]
    desc = _numbers(_api(client, sort="f09", dir="desc"))
    assert desc == ["Д-2026-0010", "Д-2026-0002", "Д-2026-0003", "Д-2026-0004"]


def test_sort_dates_as_dates(client):
    _seed(client)
    asc = _numbers(_api(client, sort="f02", dir="asc"))
    assert asc == ["Д-2026-0010", "Д-2026-0002", "Д-2026-0003", "Д-2026-0004"]
    desc = _numbers(_api(client, sort="f02", dir="desc"))
    assert desc == ["Д-2026-0003", "Д-2026-0002", "Д-2026-0010", "Д-2026-0004"]


def test_sort_case_number_by_year_and_sequence_not_text(client):
    _seed(client)
    # 0010 после 0004 по порядковому номеру
    assert _numbers(_api(client, sort="number", dir="asc")) == [
        "Д-2026-0002", "Д-2026-0003", "Д-2026-0004", "Д-2026-0010"]
    assert _numbers(_api(client, sort="number", dir="desc")) == [
        "Д-2026-0010", "Д-2026-0004", "Д-2026-0003", "Д-2026-0002"]


def test_sort_text_and_stage(client):
    _seed(client)
    assert _numbers(_api(client, sort="f03", dir="asc")) == [
        "Д-2026-0010", "Д-2026-0002", "Д-2026-0003", "Д-2026-0004"]
    stages = [item["reestr_stage"] for item in _api(client, sort="stage", dir="asc")["items"]]
    assert stages[0] == "prinyata" and stages[-1] == "otkaz"


def test_sort_applies_before_paging(client):
    _seed(client)
    first = _api(client, sort="f09", dir="desc", limit=2, page=1)
    second = _api(client, sort="f09", dir="desc", limit=2, page=2)
    assert _numbers(first) == ["Д-2026-0010", "Д-2026-0002"]
    assert _numbers(second) == ["Д-2026-0003", "Д-2026-0004"]


def test_default_order_without_sort_is_unchanged(client):
    _seed(client)
    assert _numbers(_api(client)) == [
        "Д-2026-0004", "Д-2026-0003", "Д-2026-0010", "Д-2026-0002"]


def test_sort_rejects_unknown_column_and_direction(client):
    _seed(client)
    assert client.get("/api/reestr", params={**WIDE, "sort": "drop_table"}).status_code == 422
    assert client.get("/api/reestr", params={**WIDE, "sort": "f09", "dir": "sideways"}).status_code == 422
    with pytest.raises(ApiError):
        check_sort("nope", "asc")
    assert check_sort("", "desc") == ("", "")
    assert check_sort("f09", "") == ("f09", "asc")


def test_sort_rows_keeps_order_of_equal_keys():
    rows = [
        {"number": "Д-2026-0001", "f03_customer": "А"},
        {"number": "Д-2026-0002", "f03_customer": "А"},
        {"number": "Д-2026-0003", "f03_customer": ""},
    ]
    assert [r["number"] for r in sort_rows(rows, "f03", "desc")] == [
        "Д-2026-0001", "Д-2026-0002", "Д-2026-0003"]


def test_sort_timestamps_with_different_offsets():
    rows = [
        {"number": "Д-2026-0001", "last_change_at": "2026-12-01T12:00:00+03:00"},
        {"number": "Д-2026-0002", "last_change_at": "2026-12-01T10:00:00+00:00"},  # 13:00 МСК
        {"number": "Д-2026-0003", "last_change_at": ""},
    ]
    assert [r["number"] for r in sort_rows(rows, "updated", "asc")] == [
        "Д-2026-0001", "Д-2026-0002", "Д-2026-0003"]


# --- поиск по номеру дела ---

def test_search_matches_full_and_partial_numbers(client):
    _seed(client)
    assert _numbers(_api(client, q="Д-2026-0003")) == ["Д-2026-0003"]
    assert _numbers(_api(client, q="0003")) == ["Д-2026-0003"]
    assert _numbers(_api(client, q="д-2026-001")) == ["Д-2026-0010"]
    assert _numbers(_api(client, q="  2026 0004 ")) == ["Д-2026-0004"]
    assert _numbers(_api(client, q="d-2026-0002")) == ["Д-2026-0002"]  # латинская d с раскладки
    assert len(_api(client, q="Д-2026")["items"]) == 4
    assert _api(client, q="9999")["items"] == []
    assert len(_api(client, q="")["items"]) == 4
    assert len(_api(client, q="---")["items"]) == 4


def test_search_unit():
    assert normalize_case_query(" Д – 2026 – 0003 ") == "д20260003"
    assert case_query_matches("Д-2026-0003", "0003")
    assert case_query_matches("Д-2026-0003", "д-2026-03") is False
    assert case_query_matches("Д-2026-0003", "")


def test_search_combines_with_filters_and_sort(client):
    _seed(client)
    result = _api(client, q="2026-00", customer="Альфа", sort="f09", dir="desc")
    assert _numbers(result) == ["Д-2026-0010"]
    assert result["totals"]["total"] == 1


def test_excel_export_respects_search(client):
    _seed(client)
    response = client.get("/reestr/export.xlsx", params={**WIDE, "q": "0003"})
    assert response.status_code == 200
    from io import BytesIO

    from openpyxl import load_workbook

    sheet = load_workbook(BytesIO(response.content)).active
    flat = " ".join(str(c.value) for row in sheet.iter_rows() for c in row if c.value is not None)
    assert "Д-2026-0003" in flat
    assert "Д-2026-0002" not in flat


# --- страница /reestr ---

def _page(client, **params):
    response = client.get("/reestr", params={**WIDE, **params})
    assert response.status_code == 200, response.text
    return response.text


def _table_numbers(html):
    table = html.split('<table class="reestr-table">')[1].split("</table>")[0]
    body = table.split("<tbody>")[1]
    return re.findall(r'<a class="num" href="[^"]*">([^<]+)</a>', body)


def test_page_headers_are_sort_links_and_toggle_direction(client):
    _seed(client)
    html = _page(client)
    # без сортировки ни одна колонка не активна, ссылка начинает с возрастания
    assert 'aria-sort="none"' in html and 'aria-sort="ascending"' not in html
    assert 'href="/reestr?date_from=2026-01-01&amp;date_to=2026-12-31&amp;sort=f09&amp;dir=asc"' in html

    asc = _page(client, sort="f09", dir="asc")
    assert asc.count('aria-sort="ascending"') == 1
    assert "▲" in asc
    # повторный клик по той же колонке ведёт на убывание
    assert "sort=f09&amp;dir=desc" in asc
    assert _table_numbers(asc) == ["Д-2026-0003", "Д-2026-0002", "Д-2026-0010", "Д-2026-0004"]

    desc = _page(client, sort="f09", dir="desc")
    assert desc.count('aria-sort="descending"') == 1
    assert "▼" in desc
    assert "sort=f09&amp;dir=asc" in desc
    assert _table_numbers(desc) == ["Д-2026-0010", "Д-2026-0002", "Д-2026-0003", "Д-2026-0004"]


def test_page_sort_and_search_survive_pager_and_stage_links(client):
    _seed(client)
    html = _page(client, sort="f03", dir="desc", q="2026")
    assert "q=2026" in html
    assert "sort=f03&amp;dir=desc" in html
    # ссылки стадий не теряют сортировку и поиск
    assert re.search(r'href="/reestr\?[^"]*stage=v_puti[^"]*sort=f03[^"]*"', html)


def test_page_search_field_and_empty_message(client):
    _seed(client)
    html = _page(client, q="0003")
    assert 'name="q"' in html and 'value="0003"' in html
    assert _table_numbers(html) == ["Д-2026-0003"]
    empty = _page(client, q="7777")
    assert "Дел с номером «7777»" in empty


def test_page_bad_sort_shows_error_not_500(client):
    _seed(client)
    response = client.get("/reestr", params={**WIDE, "sort": "zzz"})
    assert response.status_code == 422
    assert "Неизвестная колонка сортировки" in response.text


def test_page_has_cards_for_narrow_screens(client):
    _seed(client)
    html = _page(client)
    assert 'class="reestr-cards"' in html
    cards = html.split('<ul class="reestr-cards"')[1].split("</ul>")[0]
    assert cards.count('class="reestr-cardrow"') == 4
    first = cards.split('class="reestr-cardrow"')[1]
    for needle in ("Д-2026-0004", "Дельта", "Заказчик", "Маршрут", "Сумма", "Дата заявки", "подробнее"):
        assert needle in first, needle
    assert re.search(r'class="chip st-[a-z_]+"', first)
    link = re.search(r'<a class="btn small" href="([^"]+)">подробнее', first).group(1)
    assert link.startswith("/packages/") or link.startswith("/reestr/")
    # карточки включает только CSS: до 480 px таблица скрыта
    css = client.get("/static/app.css").text
    assert re.search(r"@media\(max-width:480px\)\{[^}]*\.reestr-table-wrap\{display:none\}[^}]*\.reestr-cards\{display:block\}", css)
    assert re.search(r"\.reestr-cards\{display:none", css)


def test_page_still_has_no_js_or_inline_styles(client):
    _seed(client)
    html = _page(client, sort="f09", dir="desc", q="00")
    lowered = html.lower()
    assert "<script" not in lowered
    assert not re.search(r"\sstyle\s*=", lowered)
    assert not re.search(r"\son[a-z]+\s*=", lowered)


def test_demo_mode_sorts_and_searches(client):
    html = client.get("/reestr?demo=1&date_from=&date_to=&q=0901").text
    assert "Д-2026-0901" in html
    html = client.get("/reestr?demo=1&date_from=&date_to=&sort=number&dir=desc").text
    assert 'aria-sort="descending"' in html


# --- версия в подвале ---

def test_footer_shows_dev_without_any_source(client, monkeypatch, tmp_path):
    from app import version

    for name in version.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    assert detect_version(tmp_path) == "dev"


def test_footer_version_from_env_and_files(monkeypatch, tmp_path):
    from app import version

    for name in version.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "COMMIT").write_text("7aea48a1b2c3d4e5f60718293a4b5c6d7e8f9a0b\n")
    assert detect_version(tmp_path) == "7aea48a"
    (tmp_path / "VERSION").write_text("1.4.2\n")
    assert detect_version(tmp_path) == "1.4.2"  # VERSION идёт раньше COMMIT
    monkeypatch.setenv("DELO_VERSION", "f7a49c6")
    assert detect_version(tmp_path) == "f7a49c6"
    # COMMIT рядом с каталогом кода (так лежит у тестовой копии)
    code = tmp_path / "app"
    code.mkdir()
    for name in version.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "VERSION").unlink()
    assert detect_version(code) == "7aea48a"


def test_version_from_git_head(monkeypatch, tmp_path):
    from app import version

    for name in version.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    sha = "0123456789abcdef0123456789abcdef01234567"
    git = tmp_path / "repo" / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text(sha + "\n")
    assert detect_version(tmp_path / "repo") == "0123456"


def test_version_never_shows_unsafe_values(monkeypatch, tmp_path):
    secret_like = "token=sk_live_ABCDEF/1234567890 password"
    assert clean_version(secret_like) == ""
    assert clean_version("<script>alert(1)</script>") == ""
    assert clean_version("x" * 80) == ""
    assert clean_version("") == ""
    assert clean_version("v1.2.3-rc1") == "v1.2.3-rc1"
    monkeypatch.setenv("DELO_VERSION", secret_like)
    assert detect_version(tmp_path / "none", environ={"DELO_VERSION": secret_like}) == "dev"


def test_footer_renders_version_on_every_page(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import version
    from tests.conftest import SECRET

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "delo.db"))
    monkeypatch.setenv("INBOUND_SECRET", SECRET)
    monkeypatch.setenv("AUTH_MODE", "off")
    monkeypatch.setenv("NOTIFY_TG", "0")
    monkeypatch.setenv("MESSENGER_CHECK", "off")
    monkeypatch.setenv("DELO_VERSION", "9.9.9-test")
    monkeypatch.setenv("TG_BOT_TOKEN", "123456:SECRET-TOKEN-VALUE")
    version.get_version.cache_clear()
    try:
        from app.main import create_app

        local = TestClient(create_app())
        for path in ("/", "/reestr", "/carriers"):
            html = local.get(path).text
            assert '<footer class="foot">' in html, path
            assert 'версия <span class="ver">9.9.9-test</span>' in html, path
            assert "SECRET-TOKEN-VALUE" not in html
    finally:
        version.get_version.cache_clear()


def test_footer_default_is_dev(client, monkeypatch):
    from app import version

    for name in version.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    version.get_version.cache_clear()
    try:
        html = client.get("/reestr").text
        m = re.search(r'версия <span class="ver">([^<]*)</span>', html)
        assert m and m.group(1)  # в checkout без env и файлов: dev или короткий sha из .git
    finally:
        version.get_version.cache_clear()

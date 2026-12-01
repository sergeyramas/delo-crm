"""Импорт существующих дел в reestr_cases. Боевые файлы не читает.

Запуск на тестовом CSV (по умолчанию ничего не пишет в базу):

    python tools/import_reestr_cases.py \\
        --reestr tests/data/reestr_sample.csv \\
        --archive tests/data/reestr_archive_sample.csv \\
        --protocol /tmp/import-protocol.csv

Запись в базу (повтор не создаёт вторую строку с тем же номером):

    python tools/import_reestr_cases.py --apply \\
        --reestr tests/data/reestr_sample.csv \\
        --archive tests/data/reestr_archive_sample.csv

Колонки источника (разделитель «;»), как в реестре делопроизводства:
skvoznoj_n, data, klient, marshrut, gruz, stavka, srok, komu, status,
krasnye_flagi, reshenie, podpisano_klient, podpisano_perevozchik,
pochta_out, pochta_in_skan, tg_thread, otkryto, kommentarij,
email_klient, email_perevozchik, message_id_out, max_user_id,
channels_mirror, client_sent_at, client_to, mirror_status,
mirror_channels, mirror_to, mirror_sent_at, client_reply, mirror_reply.

Необязательные добавки, если колонка есть: voditel, plate, vehicle.
ИНН и адреса в этих колонках нет: они остаются пустыми и помечаются
«не разобрано». Номер «1» становится Д-ГГГГ-0001 по году из колонки data.
Пропуски номеров между 1 и максимумом пишутся в протокол как
«не найдено в источниках» и не выдумываются. Строка, которая есть и в
основном файле, и в архиве, берётся из архива.

Пакет создаёт create_inbound, строку реестра — upsert_reestr(via='import').
Повторный --apply ищет дело по номеру и не плодит дубль.
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings
from app.domain import STAGE_STATUS, STATUS_STAGE
from app.logic import ApiError, apply_patch, canonical_number, create_inbound
from tools.import_reestr import LABEL_TARGET, RowError, norm_header, normalize_number, parse_date, split_route

PROTOCOL_COLUMNS = ("source_file", "row_no", "number", "result", "empty_fields", "reason")
RESULT_OK = "перенесена"
RESULT_EMPTY = "перенесена с пустыми полями"
RESULT_FAIL = "не перенесена"
DUPLICATE_MARK = "дубль номера, взята архивная"


@dataclass
class Parsed:
    origin: str
    source_file: str
    row_no: int
    number: str
    when: str
    raw: dict
    fields: dict
    empty_fields: list[str]
    stage: str
    route_from: str
    route_to: str
    cargo: str
    comment: str


@dataclass
class ProtocolRow:
    source_file: str = ""
    row_no: str = ""
    number: str = ""
    result: str = ""
    empty_fields: str = ""
    reason: str = ""


def parse_amount(raw: str):
    text = (raw or "").strip()
    if not text:
        return None
    match = re.search(r"\d[\d\s\u00a0]*", text)
    if not match:
        return None
    digits = re.sub(r"\D", "", match.group(0))
    if not digits:
        return None
    return int(digits)


def result_label(empty_fields: list[str], failed: bool) -> str:
    if failed:
        return RESULT_FAIL
    if empty_fields:
        return RESULT_EMPTY
    return RESULT_OK


def crm_stage(status: str) -> str:
    text = (status or "").strip().lower().replace("ё", "е")
    if not text:
        return "nahodka"
    if text in STAGE_STATUS:
        return text
    if text in STATUS_STAGE:
        return STATUS_STAGE[text]
    pair = LABEL_TARGET.get(text)
    if pair:
        return pair[0]
    return "nahodka"


def read_table(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    if not reader.fieldnames or "skvoznoj_n" not in {norm_header(name) for name in reader.fieldnames if name}:
        raise SystemExit(f"В {path.name} нет колонки skvoznoj_n.")
    rows = []
    for raw in reader:
        item = {}
        for key, value in raw.items():
            if not key:
                continue
            item[norm_header(key)] = (value or "").strip()
        rows.append(item)
    return rows


def _put(fields: dict, empty: list[str], key: str, value: str) -> None:
    text = (value or "").strip()
    fields[key] = text
    if not text:
        empty.append(key)


def map_fields(raw: dict, when: str) -> tuple[dict, list[str], str, str]:
    fields: dict = {}
    empty: list[str] = []
    _put(fields, empty, "f01_order_no", "")
    _put(fields, empty, "f02_order_date", when)
    _put(fields, empty, "f03_customer", raw.get("klient", ""))
    _put(fields, empty, "f04_customer_inn", raw.get("inn_klient", ""))
    _put(fields, empty, "f05_customer_addr", raw.get("addr_klient", ""))
    _put(fields, empty, "f06_route", raw.get("marshrut", ""))
    vehicle = " ".join(part for part in (raw.get("plate", ""), raw.get("vehicle", "")) if part).strip()
    _put(fields, empty, "f07_driver", raw.get("voditel", ""))
    _put(fields, empty, "f08_vehicle", vehicle)
    amount = parse_amount(raw.get("stavka", ""))
    fields["f09_amount_rub"] = amount
    if amount is None:
        empty.append("f09_amount_rub")
    _put(fields, empty, "f10_payment", raw.get("srok", ""))
    _put(fields, empty, "f11_postal_addr", raw.get("addr_post", ""))
    _put(fields, empty, "f12_ext_id", raw.get("ext_id", ""))
    _put(fields, empty, "f13_carrier", raw.get("komu", ""))
    _put(fields, empty, "f14_carrier_inn", raw.get("inn_perevoz", ""))
    _put(fields, empty, "f16_requests", raw.get("kommentarij", ""))
    mirror = (raw.get("mirror_sent_at") or "").strip()
    if mirror:
        fields["mirror_sent_at"] = mirror
    route_from, route_to = split_route(raw.get("marshrut", ""))
    return fields, empty, route_from, route_to


def parse_file(path: Path, origin: str) -> tuple[list[Parsed], list[ProtocolRow]]:
    parsed: list[Parsed] = []
    failed: list[ProtocolRow] = []
    for index, raw in enumerate(read_table(path), start=1):
        number_raw = raw.get("skvoznoj_n", "")
        try:
            when = parse_date(raw.get("data", ""))
            if not when and re.fullmatch(r"\d{1,6}", number_raw.strip()):
                raise ValueError("Нет даты, номер без года не из чего собрать.")
            number = normalize_number(number_raw, when)
            fields, empty, route_from, route_to = map_fields(raw, when)
        except (ValueError, ApiError, RowError) as exc:
            message = exc.message if isinstance(exc, ApiError) else str(exc)
            failed.append(ProtocolRow(
                source_file=path.name,
                row_no=str(index),
                number=number_raw,
                result=RESULT_FAIL,
                reason=message,
            ))
            continue
        parsed.append(Parsed(
            origin=origin,
            source_file=path.name,
            row_no=index,
            number=number,
            when=when,
            raw=raw,
            fields=fields,
            empty_fields=empty,
            stage=crm_stage(raw.get("status", "")),
            route_from=route_from,
            route_to=route_to,
            cargo=(raw.get("gruz") or "").strip(),
            comment=(raw.get("kommentarij") or "").strip(),
        ))
    return parsed, failed


def choose(group: list[Parsed]) -> tuple[Parsed, str, str]:
    archives = [item for item in group if item.origin == "archive"]
    mains = [item for item in group if item.origin == "main"]
    if archives and mains:
        chosen = archives[-1]
        row_no = f"{','.join(str(item.row_no) for item in mains)};{','.join(str(item.row_no) for item in archives)}"
        reason = (
            f"{DUPLICATE_MARK} (основной row {','.join(str(item.row_no) for item in mains)}, "
            f"архив row {','.join(str(item.row_no) for item in archives)})"
        )
        return chosen, row_no, reason
    chosen = (archives or mains)[-1]
    return chosen, str(chosen.row_no), ""


def missing_numbers(numbers: list[str]) -> list[str]:
    by_year: dict[int, set[int]] = {}
    for number in numbers:
        year, seq, _canon = canonical_number(number)
        by_year.setdefault(year, set()).add(seq)
    missing = []
    for year, seqs in sorted(by_year.items()):
        for seq in range(1, max(seqs) + 1):
            if seq not in seqs:
                text = f"Д-{year}-{seq:04d}" if seq < 10000 else f"Д-{year}-{seq}"
                missing.append(canonical_number(text)[2])
    return missing


def build_plan(main_path: Path, archive_paths: list[Path]) -> tuple[list[tuple[Parsed, ProtocolRow]], list[ProtocolRow]]:
    grouped: dict[str, list[Parsed]] = {}
    order: list[str] = []
    failed: list[ProtocolRow] = []
    parsed, bad = parse_file(main_path, "main")
    failed.extend(bad)
    for item in parsed:
        if item.number not in grouped:
            order.append(item.number)
            grouped[item.number] = []
        grouped[item.number].append(item)
    for path in archive_paths:
        parsed, bad = parse_file(path, "archive")
        failed.extend(bad)
        for item in parsed:
            if item.number not in grouped:
                order.append(item.number)
                grouped[item.number] = []
            grouped[item.number].append(item)
    planned: list[tuple[Parsed, ProtocolRow]] = []
    rows: list[ProtocolRow] = []
    for number in order:
        chosen, row_no, reason = choose(grouped[number])
        protocol = ProtocolRow(
            source_file=chosen.source_file,
            row_no=row_no,
            number=number,
            result=result_label(chosen.empty_fields, False),
            empty_fields=",".join(chosen.empty_fields),
            reason=reason,
        )
        rows.append(protocol)
        planned.append((chosen, protocol))
    for number in missing_numbers(list(grouped)):
        rows.append(ProtocolRow(
            source_file="",
            row_no="",
            number=number,
            result=RESULT_FAIL,
            reason="не найдено в источниках",
        ))
    rows.extend(failed)
    return planned, rows


def _write_case(db, settings, item: Parsed) -> None:
    _year, seq, number = canonical_number(item.number)
    if item.stage == "otkaz" and not item.comment:
        raise ApiError(422, "Для отказа нужен комментарий.")
    payload = {
        "source": "manual",
        "number": number,
        "idempotent": True,
        "text": "Импорт строки реестра",
        "thread_id": f"reestr:{seq}",
        "client_name": item.fields.get("f03_customer") or "",
        "route_from": item.route_from,
        "route_to": item.route_to,
        "cargo": item.cargo,
        "carrier_name": item.fields.get("f13_carrier") or "",
        "driver_name": item.fields.get("f07_driver") or "",
    }
    if item.fields.get("f09_amount_rub") is not None:
        payload["rate_rub"] = item.fields["f09_amount_rub"]
    email = (item.raw.get("email_klient") or "").strip()
    if email:
        payload["client_email"] = email
    create_inbound(db, settings, payload)
    if item.stage != "nahodka":
        patch = {"stage": item.stage, "actor": "import", "comment": item.comment}
        apply_patch(db, settings, number, patch)
    with db.tx() as conn:
        from app.reestr import upsert_reestr

        upsert_reestr(
            conn,
            number,
            item.fields,
            actor="import",
            via="import",
            crm_stage=item.stage,
        )


def render_protocol(rows: list[ProtocolRow]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=PROTOCOL_COLUMNS, delimiter=";", lineterminator="\n")
    writer.writeheader()
    transferred = 0
    gaps = 0
    duplicates = 0
    failed = 0
    for row in rows:
        writer.writerow({
            "source_file": row.source_file,
            "row_no": row.row_no,
            "number": row.number,
            "result": row.result,
            "empty_fields": row.empty_fields,
            "reason": row.reason,
        })
        if row.reason == "не найдено в источниках":
            gaps += 1
        elif row.result == RESULT_FAIL:
            failed += 1
        else:
            transferred += 1
        if DUPLICATE_MARK in row.reason:
            duplicates += 1
    summary = ProtocolRow(
        result="итого",
        reason=f"перенесено={transferred} пропуски={gaps} дубли={duplicates} не_перенесено={failed}",
    )
    writer.writerow({
        "source_file": summary.source_file,
        "row_no": summary.row_no,
        "number": summary.number,
        "result": summary.result,
        "empty_fields": summary.empty_fields,
        "reason": summary.reason,
    })
    return buffer.getvalue()


def run(main_path: Path, archive_paths: list[Path], *, apply: bool, protocol_path: Path | None) -> str:
    planned, rows = build_plan(main_path, archive_paths)
    if apply:
        settings = Settings.from_env()
        from app.db import Database

        db = Database(settings)
        db.init()
        for item, protocol in planned:
            if protocol.result == RESULT_FAIL:
                continue
            try:
                _write_case(db, settings, item)
            except ApiError as exc:
                protocol.result = RESULT_FAIL
                protocol.reason = (protocol.reason + "; " if protocol.reason else "") + exc.message
                protocol.empty_fields = ""
    text = render_protocol(rows)
    mode = "apply" if apply else "dry-run"
    printed = f"режим: {mode}\n" + text
    sys.stdout.write(printed)
    if protocol_path is not None:
        protocol_path.parent.mkdir(parents=True, exist_ok=True)
        protocol_path.write_text(text, encoding="utf-8")
    return printed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Импорт reestr.csv в реестр CRM. По умолчанию сухой прогон.")
    parser.add_argument("--reestr", required=True, help="Основной reestr.csv")
    parser.add_argument("--archive", action="append", default=[], help="Архив, можно несколько раз")
    parser.add_argument("--protocol", default="", help="Куда записать import-protocol.csv")
    parser.add_argument("--apply", action="store_true", help="Писать в базу. Без флага — только протокол.")
    parser.add_argument("--dry-run", action="store_true", help="Ничего не писать в базу (так и есть по умолчанию).")
    args = parser.parse_args(argv)
    main_path = Path(args.reestr)
    if not main_path.is_file():
        sys.stderr.write(f"Нет файла {main_path}\n")
        return 2
    archives = []
    for raw in args.archive:
        path = Path(raw)
        if not path.is_file():
            sys.stderr.write(f"Нет файла {path}\n")
            return 2
        archives.append(path)
    protocol = Path(args.protocol) if args.protocol else None
    run(main_path, archives, apply=bool(args.apply), protocol_path=protocol)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

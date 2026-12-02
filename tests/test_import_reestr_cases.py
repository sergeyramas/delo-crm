"""Импортёр дел реестра на выдуманном CSV. Базу пишет только --apply."""

from pathlib import Path

from app.config import Settings
from tools.import_reestr_cases import main, parse_amount, result_label

ROOT = Path(__file__).resolve().parent
SAMPLE = ROOT / "data" / "reestr_sample.csv"
ARCHIVE = ROOT / "data" / "reestr_archive_sample.csv"


def test_labels_and_amount():
    assert result_label([], False) == "перенесена"
    assert result_label(["f04_customer_inn"], False) == "перенесена с пустыми полями"
    assert result_label([], True) == "не перенесена"
    assert parse_amount("150 000") == 150000
    assert parse_amount("80 000") == 80000
    assert parse_amount("договорная") is None
    assert parse_amount("") is None


def test_dry_run_prints_protocol_and_does_not_write(env, capsys):
    code = main([
        "--reestr", str(SAMPLE),
        "--archive", str(ARCHIVE),
        "--dry-run",
    ])
    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith("режим: dry-run")
    assert "не найдено в источниках" in out
    assert "Д-2026-0002" in out
    assert "дубль номера, взята архивная" in out
    assert "перенесена с пустыми полями" in out
    assert "f04_customer_inn" in out
    assert "не перенесена" in out
    assert "abc" in out
    assert not Settings.from_env().sqlite_path.exists()


def test_apply_twice_is_stable(env, capsys):
    args = ["--apply", "--reestr", str(SAMPLE), "--archive", str(ARCHIVE)]
    assert main(args) == 0
    first = capsys.readouterr().out
    assert first.startswith("режим: apply")
    from app.db import Database

    db = Database(Settings.from_env())
    numbers = {row["number"] for row in db.q("SELECT number FROM reestr_cases")}
    assert numbers == {"Д-2026-0001", "Д-2026-0003"}
    assert "Д-2026-0002" not in numbers
    row3 = db.one("SELECT f03_customer, reestr_stage, f09_amount_rub FROM reestr_cases WHERE number = 'Д-2026-0003'")
    assert row3["f03_customer"] == "ИП Образцов"
    assert row3["reestr_stage"] == "otkaz"
    assert row3["f09_amount_rub"] == 80000
    count = db.one("SELECT COUNT(*) AS n FROM reestr_cases")["n"]
    assert main(args) == 0
    second = capsys.readouterr().out
    assert "дубль номера, взята архивная" in second
    assert db.one("SELECT COUNT(*) AS n FROM reestr_cases")["n"] == count
    assert db.one("SELECT COUNT(*) AS n FROM packages")["n"] == count

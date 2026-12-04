"""N3-6: напоминания и эскалация. Только синтетические учебные данные."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.db import Database
from app import reminders
from app.reminders import (
    MSK,
    close_cycle,
    escalation_due,
    is_quiet_hours,
    next_send_at,
    pending_steps,
    set_autopause,
    start_cycle,
    target_allowed,
    tick,
    to_msk,
)

TBILISI = ZoneInfo("Asia/Tbilisi")

TRAINING_ID = 900_000_000_001
# На один ниже учебного порога: проверяем ровно границу, не настоящий id.
LIVE_ID = 899_999_999_999
START = "2026-12-03T09:00:00"
TITLE = "Сделка Т-0001"


def _settings(monkeypatch, *, enabled: str = "1", live: str = "0") -> Settings:
    for name in ("REMINDERS_ENABLED", "REMINDERS_LIVE_USERS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REMINDERS_ENABLED", enabled)
    monkeypatch.setenv("REMINDERS_LIVE_USERS_ENABLED", live)
    return Settings.from_env()


@pytest.fixture()
def db(env):
    settings = Settings.from_env()
    database = Database(settings)
    database.init()
    return database


def _target(
    name: str = "Тестов Тест Тестович",
    uid: int = TRAINING_ID,
    training: bool = True,
) -> dict:
    return {
        "name": name,
        "max_user_id": uid,
        "is_training": training,
        "channel": "max",
        "phone": "+7 900 000-00-00",
    }


def _targets(**overrides) -> dict:
    base = {
        "driver": _target("Тестов Тест Тестович (водитель)", TRAINING_ID),
        "carrier": _target("Тестов Тест Тестович (перевозчик)", TRAINING_ID + 1),
        "dispatcher": _target("Тестов Тест Тестович (диспетчер)", TRAINING_ID + 2),
        "andrey": _target("Тестов Тест Тестович (руководитель)", TRAINING_ID + 3),
    }
    base.update(overrides)
    return base


def _recorder():
    calls: list[dict] = []

    def sender(item: dict) -> bool:
        calls.append(item)
        return True

    return calls, sender


def _start(db, *, started_at: str = START, targets: dict | None = None, key: str = "cycle-1") -> None:
    start_cycle(
        db,
        "deal",
        1,
        key,
        started_at,
        targets or _targets(),
        title=TITLE,
        is_training=True,
    )


# --- 1. Тихие часы строго по МСК -------------------------------------------


@pytest.mark.parametrize(
    "moment,quiet,resume",
    [
        (datetime(2026, 12, 3, 21, 59, tzinfo=MSK), False, datetime(2026, 12, 3, 21, 59, tzinfo=MSK)),
        (datetime(2026, 12, 3, 22, 0, tzinfo=MSK), True, datetime(2026, 12, 4, 6, 0, tzinfo=MSK)),
        (datetime(2026, 12, 3, 5, 59, tzinfo=MSK), True, datetime(2026, 12, 3, 6, 0, tzinfo=MSK)),
        (datetime(2026, 12, 3, 6, 0, tzinfo=MSK), False, datetime(2026, 12, 3, 6, 0, tzinfo=MSK)),
    ],
)
def test_quiet_hours_msk_boundaries(moment, quiet, resume):
    assert is_quiet_hours(moment) is quiet
    assert next_send_at(moment) == resume


@pytest.mark.parametrize(
    "tbilisi,quiet,resume_msk",
    [
        # 21:59 Тбилиси = 20:59 МСК — ещё не тихо.
        (datetime(2026, 12, 3, 21, 59, tzinfo=TBILISI), False, datetime(2026, 12, 3, 20, 59, tzinfo=MSK)),
        # 22:00 Тбилиси = 21:00 МСК — ещё не тихо (нельзя брать UTC+4 как МСК).
        (datetime(2026, 12, 3, 22, 0, tzinfo=TBILISI), False, datetime(2026, 12, 3, 21, 0, tzinfo=MSK)),
        # 05:59 Тбилиси = 04:59 МСК — тихо, перенос на 06:00 МСК.
        (datetime(2026, 12, 3, 5, 59, tzinfo=TBILISI), True, datetime(2026, 12, 3, 6, 0, tzinfo=MSK)),
        # 06:00 Тбилиси = 05:00 МСК — всё ещё тихо, перенос на 06:00 МСК.
        (datetime(2026, 12, 3, 6, 0, tzinfo=TBILISI), True, datetime(2026, 12, 3, 6, 0, tzinfo=MSK)),
    ],
)
def test_quiet_hours_tbilisi_is_not_msk(tbilisi, quiet, resume_msk):
    assert to_msk(tbilisi).utcoffset() == timedelta(hours=3)
    assert is_quiet_hours(tbilisi) is quiet
    assert next_send_at(tbilisi) == resume_msk


def test_utc_is_converted_not_treated_as_msk():
    # 19:00 UTC = 22:00 МСК — уже тихо.
    assert is_quiet_hours(datetime(2026, 12, 3, 19, 0, tzinfo=ZoneInfo("UTC"))) is True
    # 03:00 UTC = 06:00 МСК — уже можно.
    assert is_quiet_hours(datetime(2026, 12, 3, 3, 0, tzinfo=ZoneInfo("UTC"))) is False


def test_planned_step_in_quiet_hours_moves_to_0600_msk():
    # 19:00 + 4 ч = 23:00 МСК → 06:00 следующего дня.
    due = escalation_due("2026-12-03T19:00:00", 1)
    assert due == datetime(2026, 12, 4, 6, 0, tzinfo=MSK)


# --- 2. Лестница 4ч -> 24ч -> диспетчер -> +24ч Андрей ---------------------


def test_full_escalation_ladder(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    rows = pending_steps(db, "deal", 1, "cycle-1")
    assert [row["step"] for row in rows] == [1, 2, 3]
    assert rows[0]["scheduled_at"] == "2026-12-03T13:00:00+03:00"
    assert rows[1]["scheduled_at"] == "2026-12-04T09:00:00+03:00"
    assert rows[2]["scheduled_at"] == "2026-12-04T09:00:00+03:00"

    calls, sender = _recorder()
    assert tick(db, settings, "2026-12-03T12:59:00", sender) == []
    first = tick(db, settings, "2026-12-03T13:00:00", sender)
    assert [item["step"] for item in first] == [1]
    assert first[0]["recipient_kind"] == "driver"

    # Повтор на +24 ч и диспетчер в тот же срок.
    day2 = tick(db, settings, "2026-12-04T09:00:00", sender)
    assert [item["step"] for item in day2] == [2, 3]
    assert day2[0]["recipient_kind"] == "driver"
    assert day2[1]["recipient_kind"] == "dispatcher"

    # Андрей — ровно +24 ч после фактической отправки диспетчеру.
    day3 = tick(db, settings, "2026-12-05T09:00:00", sender)
    assert [item["step"] for item in day3] == [4]
    assert day3[0]["recipient_kind"] == "andrey"
    assert "Андрею" in day3[0]["body"]
    assert len(calls) == 4


def test_step1_falls_back_to_carrier_when_no_driver(db, monkeypatch):
    settings = _settings(monkeypatch)
    targets = _targets()
    targets.pop("driver")
    _start(db, targets=targets)
    calls, sender = _recorder()
    sent = tick(db, settings, "2026-12-03T13:00:00", sender)
    assert len(sent) == 1
    assert sent[0]["recipient_kind"] == "carrier"
    assert len(calls) == 1


# --- 3. Идемпотентность -----------------------------------------------------


def test_repeated_tick_sends_no_duplicate(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    calls, sender = _recorder()
    first = tick(db, settings, "2026-12-03T13:00:00", sender)
    second = tick(db, settings, "2026-12-03T13:00:01", sender)
    third = tick(db, settings, "2026-12-03T13:05:00", sender)
    assert len(first) == 1
    assert second == []
    assert third == []
    assert len(calls) == 1
    assert db.one("SELECT COUNT(*) AS n FROM reminder_dispatches")["n"] == 3


def test_start_cycle_twice_is_idempotent(db):
    _start(db)
    _start(db)
    rows = pending_steps(db, "deal", 1, "cycle-1")
    assert len(rows) == 3
    keys = db.q("SELECT idempotency_key FROM reminder_dispatches ORDER BY step")
    assert len({row["idempotency_key"] for row in keys}) == 3


def test_unique_key_blocks_manual_duplicate(db):
    _start(db)
    row = db.one("SELECT * FROM reminder_dispatches WHERE step = 1")
    with pytest.raises(Exception):
        with db.tx() as conn:
            conn.execute(
                """INSERT INTO reminder_dispatches (
                    entity_type, entity_id, cycle_key, step, idempotency_key,
                    body, status, scheduled_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, '', 'pending', ?, '', '')""",
                (
                    row["entity_type"],
                    row["entity_id"],
                    row["cycle_key"],
                    row["step"],
                    "manual-duplicate-key",
                    row["scheduled_at"],
                ),
            )


# --- 4. REMINDERS_ENABLED=0 ----------------------------------------------------


@pytest.mark.parametrize("raw", ["0", "", "true", "yes", "on", " 1 ", "2"])
def test_reminders_disabled_sends_nothing(db, monkeypatch, raw):
    settings = _settings(monkeypatch, enabled=raw)
    assert settings.reminders_enabled is False
    _start(db)
    calls, sender = _recorder()
    assert tick(db, settings, "2026-12-03T13:00:00", sender) == []
    assert calls == []
    rows = pending_steps(db, "deal", 1, "cycle-1")
    assert {row["status"] for row in rows} == {"pending"}


def test_reminders_enabled_only_exact_one(db, monkeypatch):
    for raw, expected in (("1", True), ("0", False), ("true", False), (" 1 ", False)):
        settings = _settings(monkeypatch, enabled=raw)
        assert settings.reminders_enabled is expected, raw


def test_live_users_flag_strict(env, monkeypatch):
    for raw, expected in (("1", True), ("true", False), ("", False), (" 1 ", False)):
        monkeypatch.setenv("REMINDERS_LIVE_USERS_ENABLED", raw)
        assert Settings.from_env().reminders_live_users_enabled is expected, raw


# --- 5. Отмена, закрытие и автопауза ---------------------------------------


@pytest.mark.parametrize("state", ["closed", "cancelled"])
def test_close_or_cancel_stops_ladder(db, monkeypatch, state):
    settings = _settings(monkeypatch)
    _start(db)
    assert close_cycle(db, "deal", 1, "cycle-1", state=state, now="2026-12-03T12:00:00")
    calls, sender = _recorder()
    assert tick(db, settings, "2026-12-03T13:00:00", sender) == []
    assert calls == []
    rows = pending_steps(db, "deal", 1, "cycle-1")
    assert {row["status"] for row in rows} == {"cancelled"}


def test_autopause_stops_then_resumes(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    assert set_autopause(db, "deal", 1, "cycle-1", True, now="2026-12-03T12:00:00")
    calls, sender = _recorder()
    assert tick(db, settings, "2026-12-03T13:00:00", sender) == []
    assert calls == []
    assert pending_steps(db, "deal", 1, "cycle-1")[0]["status"] == "pending"

    set_autopause(db, "deal", 1, "cycle-1", False, now="2026-12-03T13:00:00")
    sent = tick(db, settings, "2026-12-03T13:00:01", sender)
    assert [item["step"] for item in sent] == [1]


def test_closed_cycle_does_not_send_later_steps(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    calls, sender = _recorder()
    tick(db, settings, "2026-12-03T13:00:00", sender)
    close_cycle(db, "deal", 1, "cycle-1", state="closed", now="2026-12-03T14:00:00")
    assert tick(db, settings, "2026-12-04T09:00:00", sender) == []
    assert len(calls) == 1


# --- 6. Учебный барьер живых получателей ----------------------------------


def test_live_target_blocked_fail_closed(db, monkeypatch):
    settings = _settings(monkeypatch, live="0")
    _start(db, targets=_targets(driver=_target(uid=LIVE_ID, training=False)))
    calls, sender = _recorder()
    sent = tick(db, settings, "2026-12-03T13:00:00", sender)
    assert sent == []
    assert calls == []
    row = db.one("SELECT status, detail FROM reminder_dispatches WHERE step = 1")
    assert row["status"] == "blocked"
    assert row["detail"] == "live_user_blocked"


def test_synthetic_id_with_training_false_blocked(db, monkeypatch):
    settings = _settings(monkeypatch, live="0")
    _start(db, targets=_targets(driver=_target(uid=TRAINING_ID, training=False)))
    calls, sender = _recorder()
    assert tick(db, settings, "2026-12-03T13:00:00", sender) == []
    assert calls == []


def test_missing_target_id_blocked(db, monkeypatch):
    settings = _settings(monkeypatch, live="0")
    _start(db, targets=_targets(driver={"name": "Тестов Тест Тестович", "is_training": True}))
    calls, sender = _recorder()
    assert tick(db, settings, "2026-12-03T13:00:00", sender) == []
    assert calls == []


def test_live_target_allowed_only_with_live_flag(db, monkeypatch):
    settings = _settings(monkeypatch, live="1")
    _start(db, targets=_targets(driver=_target(uid=LIVE_ID, training=False)))
    calls, sender = _recorder()
    sent = tick(db, settings, "2026-12-03T13:00:00", sender)
    assert [item["step"] for item in sent] == [1]
    assert len(calls) == 1


def test_target_allowed_matrix():
    assert target_allowed(_target(), live_users_enabled=False) is True
    assert target_allowed(_target(uid=LIVE_ID, training=True), live_users_enabled=False) is False
    assert target_allowed(_target(uid=TRAINING_ID, training=False), live_users_enabled=False) is False
    assert target_allowed(_target(uid=LIVE_ID, training=False), live_users_enabled=True) is True
    assert target_allowed({}, live_users_enabled=False) is False


# --- 7. Тик в тихие часы ----------------------------------------------------


def test_tick_defers_until_0600_msk(db, monkeypatch):
    settings = _settings(monkeypatch)
    # Старт 17:00 → шаг 1 в 21:00 (не тихо), к 23:00 он уже просрочен.
    _start(db, started_at="2026-12-03T17:00:00")
    calls, sender = _recorder()
    assert tick(db, settings, "2026-12-03T23:00:00", sender) == []
    assert calls == []
    # 06:00 следующего дня — уже можно.
    sent = tick(db, settings, "2026-12-04T06:00:00", sender)
    assert [item["step"] for item in sent] == [1]
    assert len(calls) == 1


# --- 8. Андрей: ровно +24 ч после отправки диспетчеру ----------------------


def test_step4_planned_exactly_24h_after_dispatcher():
    assert escalation_due(
        "2026-12-03T09:00:00", 4, step3_sent_at="2026-12-04T09:00:00"
    ) == datetime(2026, 12, 5, 9, 0, tzinfo=MSK)
    # 23:00 + 24 ч = 23:00 следующих суток: тихие часы переносят на 06:00.
    assert escalation_due(
        "2026-12-03T09:00:00", 4, step3_sent_at="2026-12-04T23:00:00"
    ) == datetime(2026, 12, 6, 6, 0, tzinfo=MSK)


def test_sent_at_and_step4_use_time_after_sender_returns(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    calls: list[dict] = []
    clock = {"now": to_msk("2026-12-03T13:00:00")}

    def sender(item: dict) -> bool:
        calls.append(item)
        # Диспетчеру сообщение уходит 5 минут: тик стартовал в 09:00, sender
        # вернулся в 09:05. Отсчёт Андрея обязан идти от 09:05.
        if item["step"] == 3:
            clock["now"] = clock["now"] + timedelta(minutes=5)
        return True

    tick(db, settings, "2026-12-03T13:00:00", sender, clock=lambda: clock["now"])
    clock["now"] = to_msk("2026-12-04T09:00:00")
    sent = tick(db, settings, "2026-12-04T09:00:00", sender, clock=lambda: clock["now"])
    assert [item["step"] for item in sent] == [2, 3]
    assert db.one("SELECT sent_at FROM reminder_dispatches WHERE step = 3")[
        "sent_at"
    ] == "2026-12-04T09:05:00+03:00"
    step4 = db.one("SELECT scheduled_at FROM reminder_dispatches WHERE step = 4")
    assert step4["scheduled_at"] == "2026-12-05T09:05:00+03:00"
    # Ровно на сутки позже фактической отправки, а не от старта тика в 09:00.
    assert step4["scheduled_at"] != "2026-12-05T09:00:00+03:00"


def test_step4_not_available_before_24h(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    calls, sender = _recorder()
    tick(db, settings, "2026-12-03T13:00:00", sender)
    tick(db, settings, "2026-12-04T09:00:00", sender)
    step4 = db.one("SELECT scheduled_at FROM reminder_dispatches WHERE step = 4")
    assert step4["scheduled_at"] == "2026-12-05T09:00:00+03:00"

    # +23 ч 59 мин после отправки диспетчеру — рано, отправки нет.
    assert tick(db, settings, "2026-12-05T08:59:00", sender) == []
    assert len(calls) == 3
    assert db.one("SELECT status FROM reminder_dispatches WHERE step = 4")["status"] == "pending"

    # ровно +24 ч — можно.
    sent = tick(db, settings, "2026-12-05T09:00:00", sender)
    assert [item["step"] for item in sent] == [4]
    assert len(calls) == 4


# --- 9. Гонка закрытия/автопаузы с захватом шага ---------------------------


def test_claim_refuses_when_cycle_autopaused_or_closed(db, monkeypatch):
    _settings(monkeypatch)
    _start(db)
    moment = to_msk("2026-12-03T13:00:00")
    row = db.one("SELECT * FROM reminder_dispatches WHERE step = 1")

    set_autopause(db, "deal", 1, "cycle-1", True, now="2026-12-03T12:00:00")
    assert reminders._claim(db, row, moment) is False
    assert db.one("SELECT status FROM reminder_dispatches WHERE step = 1")["status"] == "pending"

    set_autopause(db, "deal", 1, "cycle-1", False, now="2026-12-03T12:30:00")
    close_cycle(db, "deal", 1, "cycle-1", state="closed", now="2026-12-03T12:45:00")
    assert reminders._claim(db, row, moment) is False
    assert db.one("SELECT status FROM reminder_dispatches WHERE step = 1")["status"] == "cancelled"


def test_autopause_between_claim_and_send_blocks_delivery(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    calls, sender = _recorder()
    real_claim = reminders._claim

    def claim_then_pause(db_, row_, moment_):
        claimed = real_claim(db_, row_, moment_)
        if claimed:
            set_autopause(db, "deal", 1, "cycle-1", True, now="2026-12-03T12:59:00")
        return claimed

    monkeypatch.setattr(reminders, "_claim", claim_then_pause)
    assert tick(db, settings, "2026-12-03T13:00:00", sender) == []
    assert calls == []
    # Автопауза не сжигает шаг: он вернулся в очередь.
    assert db.one("SELECT status FROM reminder_dispatches WHERE step = 1")["status"] == "pending"


@pytest.mark.parametrize("action", ["pause", "close"])
def test_pause_or_close_before_sender_blocks_sender(db, monkeypatch, action):
    """Пауза/закрытие, зафиксированные до старта sender, дают 0 вызовов sender."""
    settings = _settings(monkeypatch)
    _start(db)
    calls, sender = _recorder()
    real_claim = reminders._claim

    def claim_then_stop_from_other_thread(db_, row_, moment_):
        claimed = real_claim(db_, row_, moment_)
        if not claimed:
            return claimed

        def stop() -> None:
            if action == "pause":
                set_autopause(db, "deal", 1, "cycle-1", True, now="2026-12-03T12:59:00")
            else:
                close_cycle(db, "deal", 1, "cycle-1", state="closed", now="2026-12-03T12:59:00")

        worker = threading.Thread(target=stop)
        worker.start()
        worker.join()
        assert not worker.is_alive()
        return True

    monkeypatch.setattr(reminders, "_claim", claim_then_stop_from_other_thread)
    assert tick(db, settings, "2026-12-03T13:00:00", sender) == []
    assert calls == []
    expected = "pending" if action == "pause" else "cancelled"
    assert db.one("SELECT status FROM reminder_dispatches WHERE step = 1")["status"] == expected


def test_close_between_claim_and_send_blocks_delivery(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    calls, sender = _recorder()
    real_claim = reminders._claim

    def claim_then_close(db_, row_, moment_):
        claimed = real_claim(db_, row_, moment_)
        if claimed:
            close_cycle(db, "deal", 1, "cycle-1", state="closed", now="2026-12-03T12:59:00")
        return claimed

    monkeypatch.setattr(reminders, "_claim", claim_then_close)
    assert tick(db, settings, "2026-12-03T13:00:00", sender) == []
    assert calls == []
    assert db.one("SELECT status FROM reminder_dispatches WHERE step = 1")["status"] == "cancelled"


# --- 10. Порядок шагов: диспетчер не раньше повтора водителю ---------------


def test_claim_blocks_order_when_previous_step_pending(db, monkeypatch):
    _settings(monkeypatch)
    _start(db)
    moment = to_msk("2026-12-04T09:00:00")
    step3 = db.one("SELECT * FROM reminder_dispatches WHERE step = 3")
    assert reminders._claim(db, step3, moment) is False
    assert db.one("SELECT status FROM reminder_dispatches WHERE step = 3")["status"] == "pending"


def test_dispatcher_not_sent_while_driver_repeat_pending(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    # Повтор водителю ещё не отправлен и даже не просрочен, а диспетчер уже «горит».
    with db.tx() as conn:
        conn.execute(
            "UPDATE reminder_dispatches SET scheduled_at = '2026-12-09T09:00:00+03:00' WHERE step = 2"
        )
    calls, sender = _recorder()
    sent = tick(db, settings, "2026-12-04T09:00:00", sender)
    assert [item["step"] for item in sent] == [1]
    statuses = {row["step"]: row["status"] for row in pending_steps(db, "deal", 1, "cycle-1")}
    assert statuses[3] == "pending"
    assert 3 not in [item["step"] for item in calls]


# --- 11. Атомарность: status='sent' шага 3 и шаг Андрея --------------------


def test_step3_and_step4_are_written_atomically(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    calls, sender = _recorder()
    tick(db, settings, "2026-12-03T13:00:00", sender)
    dispatcher_calls = [item for item in calls if item["step"] == 3]
    assert dispatcher_calls == []

    real_insert = reminders._insert_step4
    state = {"fail": True}

    def flaky_insert(conn, cycle, moment):
        if state["fail"]:
            state["fail"] = False
            raise RuntimeError("boom")
        return real_insert(conn, cycle, moment)

    monkeypatch.setattr(reminders, "_insert_step4", flaky_insert)
    assert [item["step"] for item in tick(db, settings, "2026-12-04T09:00:00", sender)] == [2, 3]
    # Sender диспетчеру вызван ровно один раз, несмотря на сбой вставки шага 4.
    assert [item["step"] for item in calls].count(3) == 1
    # Шаг 3 зафиксирован как sent — повторного вызова sender и дубля не будет.
    assert db.one("SELECT status FROM reminder_dispatches WHERE step = 3")["status"] == "sent"
    assert db.one("SELECT COUNT(*) AS n FROM reminder_dispatches WHERE step = 4")["n"] == 0

    # Следующий тик досоздаёт шаг Андрея сверкой — sender больше не вызывается.
    sent = tick(db, settings, "2026-12-04T09:00:00", sender)
    assert sent == []
    assert [item["step"] for item in calls].count(3) == 1
    assert db.one("SELECT status FROM reminder_dispatches WHERE step = 3")["status"] == "sent"
    step4 = db.one("SELECT scheduled_at FROM reminder_dispatches WHERE step = 4")
    assert step4["scheduled_at"] == "2026-12-05T09:00:00+03:00"


# --- 12. Шаг Андрея наследует учебный признак цикла ------------------------


def test_step4_inherits_training_flag_from_cycle(db, monkeypatch):
    settings = _settings(monkeypatch, live="0")
    andrey = {"name": "Тестов Тест Тестович (руководитель)", "max_user_id": TRAINING_ID + 3}
    start_cycle(
        db,
        "deal",
        1,
        "cycle-1",
        START,
        _targets(andrey=andrey),
        title=TITLE,
        is_training=False,
    )
    calls, sender = _recorder()
    tick(db, settings, "2026-12-03T13:00:00", sender)
    tick(db, settings, "2026-12-04T09:00:00", sender)
    assert db.one("SELECT target_is_training FROM reminder_dispatches WHERE step = 4")[
        "target_is_training"
    ] == 0

    # Синтетический id не спасает: учебный признак цикла False, боевой флаг выключен.
    assert tick(db, settings, "2026-12-05T09:00:00", sender) == []
    row = db.one("SELECT status, detail FROM reminder_dispatches WHERE step = 4")
    assert row["status"] == "blocked"
    assert row["detail"] == "live_user_blocked"


# --- 13. Без явного sender доставка не фиксируется -------------------------


def test_tick_requires_explicit_sender(db, monkeypatch):
    settings = _settings(monkeypatch)
    _start(db)
    with pytest.raises(ValueError):
        tick(db, settings, "2026-12-03T13:00:00")
    assert {row["status"] for row in pending_steps(db, "deal", 1, "cycle-1")} == {"pending"}


def test_disabled_tick_without_sender_is_noop(db, monkeypatch):
    settings = _settings(monkeypatch, enabled="0")
    _start(db)
    assert tick(db, settings, "2026-12-03T13:00:00") == []
    assert {row["status"] for row in pending_steps(db, "deal", 1, "cycle-1")} == {"pending"}


def test_complete_step_db_failure_keeps_at_most_once(db, monkeypatch):
    """Сбой записи status='sent' после успешного sender не возвращает шаг в pending."""
    from app import reminders as reminders_mod

    settings = _settings(monkeypatch)
    _start(db)
    calls, sender = _recorder()

    def _boom(*_args, **_kwargs):
        raise RuntimeError("db_write_failed")

    monkeypatch.setattr(reminders_mod, "_complete_step", _boom)
    assert tick(db, settings, "2026-12-03T13:00:00", sender) == []
    assert len(calls) == 1
    row = db.one("SELECT status FROM reminder_dispatches WHERE step = 1")
    assert row["status"] == "sending"

    # Повторный тик не вызывает sender повторно (at-most-once).
    assert tick(db, settings, "2026-12-03T13:05:00", sender) == []
    assert len(calls) == 1



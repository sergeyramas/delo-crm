"""N3-6: планировщик напоминаний и эскалации.

Лестница одного цикла:

    шаг 1  +4 ч  → водитель/перевозчик
    шаг 2  +24 ч → повтор водителю/перевозчику
    шаг 3  +24 ч → диспетчер
    шаг 4  +24 ч после отправки диспетчеру → Андрей

Правила:
- ``REMINDERS_ENABLED != "1"`` — ``tick`` не читает очередь, ничего не отправляет
  и не запускает фоновых потоков. Флаг читается только как точная строка "1".
- Тихие часы 22:00–06:00 строго по МСК (Europe/Moscow, UTC+3). Отправка,
  попавшая в тихие часы, переносится на ближайшие 06:00 МСК. Время Тбилиси
  (UTC+4) и UTC сюда не подмешивается: все входные времена приводятся к МСК.
- Закрытие/отмена цикла или ``autopause_active=True`` останавливают лестницу.
- Идемпотентность держат UNIQUE(entity_type, entity_id, cycle_key, step) и
  UNIQUE(idempotency_key) в SQLite; повторный ``tick`` дубль не отправит.

Модуль намеренно не делает сетевых вызовов. Реальный канал доставки
передаётся в ``tick(..., sender=...)``. Без явного sender ``tick`` падает:
заглушка не имеет права писать ``status='sent'`` и выдавать себя за доставку.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, time, timedelta, timezone
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

log = logging.getLogger("delo.reminders")

MSK = ZoneInfo("Europe/Moscow")

# Тихие часы: [22:00, 06:00) по МСК.
QUIET_FROM = time(22, 0)
QUIET_UNTIL = time(6, 0)

# Всё, что ниже порога, — живой пользователь, а не синтетический учебный.
SYNTHETIC_USER_ID_MIN = 900_000_000_000

STEPS = (1, 2, 3, 4)
STEP_OFFSETS = {
    1: timedelta(hours=4),
    2: timedelta(hours=24),
    3: timedelta(hours=24),
    4: timedelta(hours=24),
}
STEP_TITLES = {
    1: "Напоминание водителю/перевозчику",
    2: "Повторное напоминание водителю/перевозчику",
    3: "Эскалация диспетчеру",
    4: "Эскалация Андрею",
}
STEP_MESSAGES = {
    1: "Напоминание: статус по «{entity}» не подтверждён (шаг 1, +4 ч).",
    2: "Повторное напоминание: статус по «{entity}» всё ещё не подтверждён (шаг 2, +24 ч).",
    3: "Эскалация диспетчеру: по «{entity}» нет подтверждения после двух напоминаний (шаг 3).",
    4: "Эскалация Андрею: диспетчер уведомлён 24 ч назад, статус по «{entity}» не подтверждён (шаг 4).",
}


# --- Время -----------------------------------------------------------------


def to_msk(value: datetime | str) -> datetime:
    """Привести время к Europe/Moscow.

    Наивное время трактуется как МСК: база хранит московские отметки, а не
    локальное время сервера. Aware-время (Тбилиси, UTC) переводится в МСК.
    """
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise TypeError("Ожидается datetime или ISO-строка.")
    if value.tzinfo is None:
        return value.replace(tzinfo=MSK)
    return value.astimezone(MSK)


def _now(value: datetime | str | None = None) -> datetime:
    if value is None:
        value = datetime.now(timezone.utc)
    return to_msk(value)


def is_quiet_hours(value: datetime | str) -> bool:
    """22:00–06:00 МСК: 22:00 уже тихо, 06:00 уже можно."""
    moment = to_msk(value)
    minutes = moment.hour * 60 + moment.minute
    return minutes >= QUIET_FROM.hour * 60 or minutes < QUIET_UNTIL.hour * 60


def quiet_resume(value: datetime | str) -> datetime:
    """Ближайшие 06:00 МСК, если время в тихих часах; иначе — само время."""
    moment = to_msk(value)
    if not is_quiet_hours(moment):
        return moment
    if moment.hour >= QUIET_FROM.hour:
        moment = moment + timedelta(days=1)
    return moment.replace(hour=QUIET_UNTIL.hour, minute=0, second=0, microsecond=0)


# Понятные псевдонимы для внешних вызовов и тестов.
next_send_at = quiet_resume
is_quiet = is_quiet_hours


def escalation_due(
    started_at: datetime | str,
    step: int,
    step3_sent_at: datetime | str | None = None,
) -> datetime:
    """Плановое время шага с переносом из тихих часов.

    Шаги 1–3 считаются от старта цикла. Шаг 4 — ровно +24 ч от фактической
    отправки диспетчеру (шаг 3), а не от старта: если диспетчер получил
    сообщение в 06:00 после тихих часов, Андрей получает его через 24 ч.
    """
    if step not in STEPS:
        raise ValueError("step должен быть 1, 2, 3 или 4.")
    if step == 4:
        if step3_sent_at is None:
            raise ValueError("Для шага 4 нужно время отправки диспетчеру.")
        # Ровно +24 ч от фактической отправки диспетчеру, а не от старта цикла.
        base = to_msk(step3_sent_at) + STEP_OFFSETS[4]
    else:
        base = to_msk(started_at) + STEP_OFFSETS[step]
    return quiet_resume(base)


# --- Барьер получателей -----------------------------------------------------


def _target_uid(target: Mapping[str, Any] | None) -> int | None:
    if not isinstance(target, Mapping):
        return None
    raw = target.get("max_user_id")
    if raw is None:
        raw = target.get("target_max_user_id")
    if raw is None:
        raw = target.get("user_id")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        uid = int(raw)
    except (TypeError, ValueError):
        return None
    return uid if uid > 0 else None


def _target_is_training(
    target: Mapping[str, Any] | None,
    uid: int | None,
    default: bool | None = None,
) -> bool:
    raw = target.get("is_training") if isinstance(target, Mapping) else None
    if raw is None:
        raw = default
    if raw is None:
        # Синтетический id без явной отметки считаем учебным; живой — нет.
        return uid is not None and uid >= SYNTHETIC_USER_ID_MIN
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return bool(raw)


def target_allowed(
    target: Mapping[str, Any] | None,
    live_users_enabled: bool = False,
) -> bool:
    """Учебный барьер, fail-closed.

    Пропускаем только синтетического учебного адресата (id >= 900000000000 и
    is_training=True) либо любого адресата при явно включённом боевом флаге.
    Без id, с is_training=False или с живым id при выключенном флаге — отказ.
    """
    uid = _target_uid(target)
    if uid is None:
        return False
    if live_users_enabled:
        return True
    return _target_is_training(target, uid) and uid >= SYNTHETIC_USER_ID_MIN


def target_blocked(target: Mapping[str, Any] | None, live_users_enabled: bool = False) -> bool:
    return not target_allowed(target, live_users_enabled)


# --- Планирование -----------------------------------------------------------


def _iso(value: datetime | str) -> str:
    return to_msk(value).isoformat(timespec="seconds")


def _target_for_step(
    targets: Mapping[str, Any],
    step: int,
) -> tuple[str, Mapping[str, Any] | None]:
    if step in (1, 2):
        kinds = ("driver", "carrier")
    elif step == 3:
        kinds = ("dispatcher",)
    else:
        kinds = ("andrey",)
    for kind in kinds:
        target = targets.get(kind)
        if isinstance(target, Mapping):
            return kind, target
    return "", None


def _insert_step(
    conn,
    *,
    entity_type: str,
    entity_id: int,
    cycle_key: str,
    step: int,
    scheduled_at: datetime,
    targets: Mapping[str, Any],
    title: str,
    default_training: bool | None,
    moment: datetime,
) -> bool:
    kind, target = _target_for_step(targets, step)
    uid = _target_uid(target)
    training = _target_is_training(target, uid, default_training)
    body = STEP_MESSAGES[step].format(entity=title or f"{entity_type} #{entity_id}")
    due = quiet_resume(scheduled_at)
    key = f"reminder:{entity_type}:{entity_id}:{cycle_key}:{step}"
    cursor = conn.execute(
        """INSERT OR IGNORE INTO reminder_dispatches (
            entity_type, entity_id, cycle_key, step, idempotency_key,
            recipient_kind, recipient_name, target_max_user_id, target_is_training,
            body, status, scheduled_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
        (
            entity_type,
            int(entity_id),
            cycle_key,
            step,
            key,
            kind,
            str((target or {}).get("name", "")),
            uid,
            1 if training else 0,
            body,
            _iso(due),
            _iso(moment),
            _iso(moment),
        ),
    )
    return cursor.rowcount == 1


def start_cycle(
    db,
    entity_type: str,
    entity_id: int,
    cycle_key: str,
    started_at: datetime | str,
    targets: Mapping[str, Any],
    *,
    title: str = "",
    is_training: bool | None = None,
    now: datetime | str | None = None,
) -> bool:
    """Завести цикл и шаги 1–3. Повторный вызов идемпотентен.

    ``targets`` — словарь получателей: ``driver``, ``carrier``, ``dispatcher``,
    ``andrey``. У каждого: ``name``, ``max_user_id``, при необходимости
    ``is_training`` и ``channel``. Шаг 1–2 идёт водителю, если он есть, иначе
    перевозчику.
    """
    if not entity_type or not cycle_key:
        raise ValueError("entity_type и cycle_key обязательны.")
    started = to_msk(started_at)
    moment = _now(now if now is not None else started)
    clean_targets: dict[str, dict] = {}
    for kind, target in (targets or {}).items():
        if isinstance(target, Mapping):
            clean_targets[str(kind)] = dict(target)
    created = False
    with db.tx() as conn:
        cursor = conn.execute(
            """INSERT OR IGNORE INTO reminder_cycles (
                entity_type, entity_id, cycle_key, title, started_at, state,
                autopause_active, is_training, targets_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'open', 0, ?, ?, ?, ?)""",
            (
                entity_type,
                int(entity_id),
                cycle_key,
                title,
                _iso(started),
                1 if is_training else 0,
                json.dumps(clean_targets, ensure_ascii=False, sort_keys=True),
                _iso(moment),
                _iso(moment),
            ),
        )
        created = cursor.rowcount == 1
        for step in (1, 2, 3):
            _insert_step(
                conn,
                entity_type=entity_type,
                entity_id=int(entity_id),
                cycle_key=cycle_key,
                step=step,
                scheduled_at=escalation_due(started, step),
                targets=clean_targets,
                title=title,
                default_training=is_training,
                moment=moment,
            )
    return created


def pending_steps(db, entity_type: str, entity_id: int, cycle_key: str) -> list[dict]:
    """Строки шагов цикла — для проверок и экрана."""
    return db.q(
        """SELECT step, status, recipient_kind, recipient_name, scheduled_at, sent_at, detail
           FROM reminder_dispatches
           WHERE entity_type = ? AND entity_id = ? AND cycle_key = ?
           ORDER BY step, id""",
        (entity_type, int(entity_id), cycle_key),
    )


# --- Отправка ---------------------------------------------------------------


def _claim(db, row: dict, moment: datetime) -> bool:
    """Захватить шаг на отправку одной транзакцией.

    В том же ``BEGIN IMMEDIATE`` перечитываются состояние цикла
    (``state='open'`` и ``autopause_active=0``) и предыдущие шаги: закрытие или
    автопауза между выборкой и захватом отправку не пропустят, а параллельный
    тик не отправит диспетчеру раньше повтора водителю. Предыдущий шаг в
    ``pending``/``sending`` держит очередь; ``sent``/``blocked``/``failed`` —
    уже завершённые исходы и лестницу не закупоривают.
    """
    with db.tx() as conn:
        fresh = conn.execute(
            """SELECT state, autopause_active FROM reminder_cycles
               WHERE entity_type = ? AND entity_id = ? AND cycle_key = ?""",
            (row["entity_type"], row["entity_id"], row["cycle_key"]),
        ).fetchone()
        if fresh is None or fresh["state"] != "open" or fresh["autopause_active"]:
            return False
        blocking = conn.execute(
            """SELECT COUNT(*) AS n FROM reminder_dispatches
               WHERE entity_type = ? AND entity_id = ? AND cycle_key = ?
                 AND step < ? AND status IN ('pending', 'sending')""",
            (row["entity_type"], row["entity_id"], row["cycle_key"], int(row["step"])),
        ).fetchone()
        if blocking["n"]:
            return False
        cursor = conn.execute(
            """UPDATE reminder_dispatches
               SET status = 'sending', attempts = attempts + 1, updated_at = ?
               WHERE id = ? AND status = 'pending'""",
            (_iso(moment), row["id"]),
        )
        return cursor.rowcount == 1


def _release_claim(db, row: dict, moment: datetime) -> None:
    """Вернуть шаг в очередь: пауза или сбой фиксации не теряют эскалацию."""
    with db.tx() as conn:
        conn.execute(
            """UPDATE reminder_dispatches
               SET status = 'pending', updated_at = ?
               WHERE id = ? AND status = 'sending'""",
            (_iso(moment), row["id"]),
        )


def _finish(db, row: dict, status: str, moment: datetime, detail: str = "") -> None:
    with db.tx() as conn:
        conn.execute(
            """UPDATE reminder_dispatches
               SET status = ?, sent_at = ?, detail = ?, updated_at = ?
               WHERE id = ? AND status = 'sending'""",
            (
                status,
                _iso(moment) if status == "sent" else "",
                detail,
                _iso(moment),
                row["id"],
            ),
        )


def _mark_blocked(db, row: dict, moment: datetime, detail: str) -> None:
    with db.tx() as conn:
        conn.execute(
            """UPDATE reminder_dispatches
               SET status = 'blocked', detail = ?, updated_at = ?
               WHERE id = ? AND status = 'pending'""",
            (detail, _iso(moment), row["id"]),
        )


def _target_from_row(row: dict) -> dict:
    return {
        "max_user_id": row.get("target_max_user_id"),
        "is_training": bool(row.get("target_is_training")),
        "name": row.get("recipient_name", ""),
    }


def _pre_send_gate(db, cycle: dict, row: dict, moment: datetime) -> bool:
    """Проверка непосредственно перед отправкой.

    Между захватом и сетевой отправкой цикл могли закрыть или поставить на
    паузу. Шаг, который закрытие уже сняло (``cancelled``), не отправляется;
    при автопаузе шаг возвращается в очередь и уйдёт после её снятия.
    """
    info = db.one(
        """SELECT c.state AS state, c.autopause_active AS autopause_active,
                  d.status AS status
           FROM reminder_cycles c
           JOIN reminder_dispatches d
             ON d.entity_type = c.entity_type
            AND d.entity_id = c.entity_id
            AND d.cycle_key = c.cycle_key
           WHERE c.id = ? AND d.id = ?""",
        (cycle["id"], row["id"]),
    )
    if info is None or info["status"] != "sending":
        return False
    if info["state"] == "open" and not info["autopause_active"]:
        return True
    if info["state"] == "open":
        _release_claim(db, row, moment)
    else:
        _finish(db, row, "cancelled", moment, "cycle_closed")
    return False


def _insert_step4(conn, cycle: dict, moment: datetime) -> bool:
    """Создать шаг Андрея в уже открытой транзакции."""
    try:
        targets = json.loads(cycle.get("targets_json") or "{}")
    except (TypeError, ValueError):
        targets = {}
    if not isinstance(targets, Mapping):
        targets = {}
    due = escalation_due(cycle["started_at"], 4, step3_sent_at=moment)
    return _insert_step(
        conn,
        entity_type=cycle["entity_type"],
        entity_id=int(cycle["entity_id"]),
        cycle_key=cycle["cycle_key"],
        step=4,
        scheduled_at=due,
        targets=targets,
        title=cycle.get("title", ""),
        # Шаг Андрея наследует учебный признак цикла: боевой флаг не должен
        # «оживить» учебную лестницу, даже если у адресата синтетический id.
        default_training=bool(cycle.get("is_training")),
        moment=moment,
    )


def _complete_step(db, cycle: dict, row: dict, moment: datetime) -> None:
    """Отметить отправку (``status='sent'``) и попытаться создать шаг Андрея.

    Отправка и запись ``sent`` фиксируются первой транзакцией: после успешного
    вызова sender шаг нельзя откатывать в ``pending`` — иначе повторный тик
    отправит диспетчеру дубль. Шаг 4 создаётся отдельной транзакцией; сбой
    вставки не отменяет ``sent`` шага 3, а недостающий шаг 4 досоздаёт
    идемпотентный :func:`_reconcile_step4` в начале следующего ``tick``.
    """
    with db.tx() as conn:
        cursor = conn.execute(
            """UPDATE reminder_dispatches
               SET status = 'sent', sent_at = ?, detail = '', updated_at = ?
               WHERE id = ? AND status = 'sending'""",
            (_iso(moment), _iso(moment), row["id"]),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("step_claim_lost")
    if int(row["step"]) != 3:
        return
    try:
        with db.tx() as conn:
            _insert_step4(conn, cycle, moment)
    except Exception as exc:  # noqa: BLE001 — шаг 3 уже sent, доберём его сверкой
        log.warning(
            "reminder step 3 sent but step 4 not created (%s); reconciliation will retry",
            type(exc).__name__,
        )


def _reconcile_step4(db, moment: datetime) -> int:
    """Досоздать недостающие шаги Андрея по уже отправленным шагам 3.

    Идемпотентно закрывает окно между успешным sender и вставкой шага 4:
    для всех открытых циклов с ``status='sent'`` шагом 3 и без шага 4 строка
    создаётся от ``step3.sent_at`` + 24 ч. Sender при этом не вызывается.
    """
    rows = db.q(
        """SELECT c.entity_type, c.entity_id, c.cycle_key, c.title,
                  c.started_at, c.is_training, c.targets_json,
                  d.sent_at AS step3_sent_at
           FROM reminder_cycles c
           JOIN reminder_dispatches d
             ON d.entity_type = c.entity_type
            AND d.entity_id = c.entity_id
            AND d.cycle_key = c.cycle_key
            AND d.step = 3
            AND d.status = 'sent'
           WHERE c.state = 'open'
             AND NOT EXISTS (
                 SELECT 1 FROM reminder_dispatches d4
                 WHERE d4.entity_type = c.entity_type
                   AND d4.entity_id = c.entity_id
                   AND d4.cycle_key = c.cycle_key
                   AND d4.step = 4)
           ORDER BY c.id"""
    )
    created = 0
    for row in rows:
        try:
            base = to_msk(row["step3_sent_at"]) if row["step3_sent_at"] else moment
        except (TypeError, ValueError):
            base = moment
        try:
            with db.tx() as conn:
                if _insert_step4(conn, row, base):
                    created += 1
        except Exception as exc:  # noqa: BLE001 — следующая сверка попробует снова
            log.warning(
                "step 4 reconciliation failed for %s #%s/%s (%s)",
                row["entity_type"],
                row["entity_id"],
                row["cycle_key"],
                type(exc).__name__,
            )
    return created


def tick(
    db,
    settings,
    now: datetime | str | None = None,
    sender: Callable[[dict], Any] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> list[dict]:
    """Один проход планировщика. Возвращает отправленные шаги.

    При ``REMINDERS_ENABLED != "1"`` — пустой список и никаких записей/потоков.
    При тихих часах по МСК — пустой список: шаги остаются в очереди до 06:00.
    Без явного ``sender`` — ``ValueError``: заглушка не считается доставкой и не
    имеет права оставлять ``status='sent'``.

    ``clock`` — источник времени после успешного sender: ``sent_at`` и отсчёт
    шага Андрея берутся от момента, когда доставка реально завершилась, а не от
    начала тика. Без ``clock`` при явном ``now`` сохраняется прежнее поведение
    (время тика), иначе берётся реальное время после sender.
    """
    if not bool(getattr(settings, "reminders_enabled", False)):
        return []
    if sender is None:
        raise ValueError("tick() требует явный sender: заглушка не считается доставкой.")
    moment = _now(now)
    if clock is not None:
        post_send_clock: Callable[[], datetime] = lambda: _now(clock())
    elif now is not None:
        post_send_clock = lambda: moment
    else:
        post_send_clock = lambda: _now(None)
    # Досоздать шаг Андрея там, где прошлый тик успел отправить диспетчеру,
    # но не успел вставить шаг 4. Sender не вызывается, дубля нет.
    try:
        _reconcile_step4(db, moment)
    except Exception as exc:  # noqa: BLE001 — сверка не должна ронять тик
        log.warning("step 4 reconciliation failed (%s)", type(exc).__name__)
    if is_quiet_hours(moment):
        return []
    live_users = bool(getattr(settings, "reminders_live_users_enabled", False))
    send = sender
    sent: list[dict] = []
    cycles = db.q(
        """SELECT * FROM reminder_cycles
           WHERE state = 'open' AND autopause_active = 0
           ORDER BY id"""
    )
    for cycle in cycles:
        sent.extend(_tick_cycle(db, cycle, moment, live_users, send, post_send_clock))
    return sent


def _tick_cycle(
    db,
    cycle: dict,
    moment: datetime,
    live_users: bool,
    send,
    post_send_clock: Callable[[], datetime],
) -> list[dict]:
    rows = db.q(
        """SELECT * FROM reminder_dispatches
           WHERE entity_type = ? AND entity_id = ? AND cycle_key = ?
             AND status = 'pending' AND scheduled_at <= ?
           ORDER BY step, id""",
        (
            cycle["entity_type"],
            cycle["entity_id"],
            cycle["cycle_key"],
            _iso(moment),
        ),
    )
    sent: list[dict] = []
    for row in rows:
        if not row.get("recipient_kind"):
            _mark_blocked(db, row, moment, "no_recipient")
            continue
        target = _target_from_row(row)
        if not target_allowed(target, live_users):
            _mark_blocked(db, row, moment, "live_user_blocked")
            continue
        # Состояние цикла, очередь предыдущих шагов и захват — одной транзакцией.
        if not _claim(db, row, moment):
            continue
        # Критическая секция «проверка цикла + отправка» под per-DB RLock:
        # set_autopause/close_cycle берут тот же lock (внутри db.tx()), поэтому
        # пауза или закрытие, случившиеся до старта sender, гарантированно видны
        # проверке, а не проскакивают в окно между проверкой и вызовом.
        with db.lock:
            if not _pre_send_gate(db, cycle, row, moment):
                continue
            item = dict(row)
            item["target"] = target
            item["scheduled_at"] = row["scheduled_at"]
            item["idempotency_key"] = row.get("idempotency_key", "")
            try:
                result = send(item)
                if result is False:
                    raise RuntimeError("sender_returned_false")
            except Exception as exc:  # noqa: BLE001 — сбой канала не должен ронять тик
                # At-most-once: после сбоя шаг не повторяем, иначе возможен дубль.
                _finish(db, row, "failed", moment, type(exc).__name__)
                log.warning("reminder step %s failed (%s)", row["id"], type(exc).__name__)
                continue
            # Время фиксируется ПОСЛЕ успешного sender: доставка могла занять
            # минуты, и шаг Андрея обязан считаться от факта, а не от начала тика.
            sent_moment = post_send_clock()
            try:
                _complete_step(db, cycle, row, sent_moment)
            except Exception as exc:  # noqa: BLE001
                # At-most-once: sender уже выполнен, в pending НЕ возвращаем
                # (иначе следующий тик отправит дубль). Шаг остаётся в sending
                # для аварийной сверки.
                log.warning("reminder step %s not persisted after send (%s)", row["id"], type(exc).__name__)
                continue
            item["status"] = "sent"
            item["sent_at"] = _iso(sent_moment)
            sent.append(item)
    return sent


# --- Остановка лестницы -----------------------------------------------------


def close_cycle(
    db,
    entity_type: str,
    entity_id: int,
    cycle_key: str,
    state: str = "closed",
    now: datetime | str | None = None,
) -> bool:
    """Закрыть или отменить цикл; pending-шаги больше не отправляются."""
    if state not in {"closed", "cancelled"}:
        raise ValueError("state должен быть closed или cancelled.")
    moment = _now(now)
    with db.tx() as conn:
        cursor = conn.execute(
            """UPDATE reminder_cycles
               SET state = ?, updated_at = ?
               WHERE entity_type = ? AND entity_id = ? AND cycle_key = ?""",
            (state, _iso(moment), entity_type, int(entity_id), cycle_key),
        )
        conn.execute(
            """UPDATE reminder_dispatches
               SET status = 'cancelled', detail = ?, updated_at = ?
               WHERE entity_type = ? AND entity_id = ? AND cycle_key = ?
                 AND status IN ('pending', 'sending')""",
            (state, _iso(moment), entity_type, int(entity_id), cycle_key),
        )
    return cursor.rowcount > 0


def set_autopause(
    db,
    entity_type: str,
    entity_id: int,
    cycle_key: str,
    active: bool,
    now: datetime | str | None = None,
) -> bool:
    """Включить/выключить автопаузу цикла. Pending-шаги остаются в очереди."""
    moment = _now(now)
    with db.tx() as conn:
        cursor = conn.execute(
            """UPDATE reminder_cycles
               SET autopause_active = ?, updated_at = ?
               WHERE entity_type = ? AND entity_id = ? AND cycle_key = ?""",
            (1 if active else 0, _iso(moment), entity_type, int(entity_id), cycle_key),
        )
    return cursor.rowcount > 0

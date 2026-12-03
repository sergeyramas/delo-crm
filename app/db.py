"""SQLite. Одна база, явные транзакции, номера не переиспользуются."""

from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

from app.config import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    contact_name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY,
    number TEXT NOT NULL UNIQUE,
    year INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    client_id INTEGER REFERENCES clients(id),
    route_from TEXT NOT NULL DEFAULT '',
    route_to TEXT NOT NULL DEFAULT '',
    cargo TEXT NOT NULL DEFAULT '',
    weight TEXT NOT NULL DEFAULT '',
    pallets TEXT NOT NULL DEFAULT '',
    rate_rub INTEGER,
    carrier_rate_rub INTEGER,
    load_date TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    source_detail TEXT NOT NULL DEFAULT '',
    list_note TEXT NOT NULL DEFAULT '',
    hint TEXT NOT NULL DEFAULT '',
    board_title TEXT NOT NULL DEFAULT '',
    board_note TEXT NOT NULL DEFAULT '',
    meta_left TEXT NOT NULL DEFAULT '',
    meta_right TEXT NOT NULL DEFAULT '',
    kanban_pos INTEGER NOT NULL DEFAULT 0,
    subject TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL DEFAULT '',
    carrier_name TEXT NOT NULL DEFAULT '',
    carrier_email TEXT NOT NULL DEFAULT '',
    carrier_contract TEXT NOT NULL DEFAULT '',
    driver_name TEXT NOT NULL DEFAULT '',
    driver_channel TEXT NOT NULL DEFAULT '',
    plate TEXT NOT NULL DEFAULT '',
    vehicle TEXT NOT NULL DEFAULT '',
    gate TEXT NOT NULL DEFAULT '',
    flags TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT '',
    refusal_comment TEXT NOT NULL DEFAULT '',
    signed_client INTEGER NOT NULL DEFAULT 0,
    signed_carrier INTEGER NOT NULL DEFAULT 0,
    stage_times_json TEXT NOT NULL DEFAULT '{}',
    carrier_party_id INTEGER,
    driver_party_id INTEGER,
    carrier_id INTEGER,
    vehicle_id INTEGER,
    driver_id INTEGER,
    cargo_volume TEXT NOT NULL DEFAULT '',
    load_window TEXT NOT NULL DEFAULT '',
    payment_terms TEXT NOT NULL DEFAULT '',
    shipper_contact TEXT NOT NULL DEFAULT '',
    gps_status TEXT NOT NULL DEFAULT 'off',
    gps_invited_at TEXT NOT NULL DEFAULT '',
    dispatcher_login TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(year, seq)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
    stored_name TEXT NOT NULL,
    original_name TEXT NOT NULL,
    size INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    carrier_id INTEGER,
    driver_id INTEGER
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    state_label TEXT NOT NULL DEFAULT 'Приложен',
    file_id INTEGER REFERENCES files(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    bucket TEXT NOT NULL,
    due_label TEXT NOT NULL DEFAULT '',
    assignee TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS year_counters (
    year INTEGER PRIMARY KEY,
    last_seq INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_packages_status ON packages(status);
CREATE INDEX IF NOT EXISTS idx_packages_stage ON packages(stage);
CREATE INDEX IF NOT EXISTS idx_events_pkg ON events(package_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_packages_thread
    ON packages(thread_id) WHERE thread_id <> '';

CREATE TABLE IF NOT EXISTS parties (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    contact_name TEXT NOT NULL DEFAULT '',
    company TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    phone_key TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    email_key TEXT NOT NULL DEFAULT '',
    inn TEXT NOT NULL DEFAULT '',
    inn_key TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    vehicle TEXT NOT NULL DEFAULT '',
    plate TEXT NOT NULL DEFAULT '',
    license_no TEXT NOT NULL DEFAULT '',
    passport_no TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    contract TEXT NOT NULL DEFAULT '',
    tg_status TEXT NOT NULL DEFAULT 'unknown',
    wa_status TEXT NOT NULL DEFAULT 'unknown',
    max_status TEXT NOT NULL DEFAULT 'unknown',
    messengers_checked_at TEXT NOT NULL DEFAULT '',
    gps_status TEXT NOT NULL DEFAULT 'off',
    gps_invited_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roles (
    code TEXT PRIMARY KEY,
    label TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    login TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    role_code TEXT NOT NULL REFERENCES roles(code),
    password_hash TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbound_messages (
    id INTEGER PRIMARY KEY,
    party_id INTEGER NOT NULL REFERENCES parties(id),
    channel TEXT NOT NULL,
    body TEXT NOT NULL,
    signature TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

INSERT OR IGNORE INTO roles (code, label) VALUES
    ('admin', 'Админ'),
    ('dispatcher', 'Диспетчер'),
    ('operator', 'Оператор');

CREATE INDEX IF NOT EXISTS idx_parties_kind_inn ON parties(kind, inn_key);
CREATE INDEX IF NOT EXISTS idx_parties_kind_phone ON parties(kind, phone_key);
CREATE INDEX IF NOT EXISTS idx_parties_kind_email ON parties(kind, email_key);
CREATE INDEX IF NOT EXISTS idx_outbound_party ON outbound_messages(party_id, id);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    package_id INTEGER REFERENCES packages(id) ON DELETE SET NULL,
    party_id INTEGER REFERENCES parties(id) ON DELETE SET NULL,
    channel TEXT NOT NULL,
    direction TEXT NOT NULL,
    status TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    body_text TEXT NOT NULL DEFAULT '',
    body_html TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT '',
    thread_key TEXT NOT NULL DEFAULT '',
    sent_at TEXT NOT NULL DEFAULT '',
    delivered_at TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL DEFAULT '',
    author_user TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_pkg_sent ON messages(package_id, sent_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_channel_ext
    ON messages(channel, external_id) WHERE external_id <> '';

CREATE TABLE IF NOT EXISTS party_scans (
    id INTEGER PRIMARY KEY,
    party_id INTEGER NOT NULL REFERENCES parties(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    original_name TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    plate TEXT NOT NULL DEFAULT '',
    vehicle TEXT NOT NULL DEFAULT '',
    -- Водитель (drivers.id) на момент загрузки паспорта / ВУ: по нему проверяется согласие при выдаче.
    -- NULL у СТС и у старых строк: паспорт и ВУ без привязки не отдаются.
    driver_id INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(party_id, kind)
);

CREATE TABLE IF NOT EXISTS expeditor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    name TEXT NOT NULL DEFAULT '',
    inn TEXT NOT NULL DEFAULT '',
    ogrnip TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    bank TEXT NOT NULL DEFAULT '',
    account TEXT NOT NULL DEFAULT '',
    bik TEXT NOT NULL DEFAULT '',
    corr_account TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    dispatcher_name TEXT NOT NULL DEFAULT '',
    dispatcher_phone TEXT NOT NULL DEFAULT '',
    ati_code TEXT NOT NULL DEFAULT '',
    edo_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS carriers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    inn TEXT NOT NULL DEFAULT '',
    ogrn TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    max_contact TEXT NOT NULL DEFAULT '',
    tg_contact TEXT NOT NULL DEFAULT '',
    wa_contact TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    pd_consent INTEGER NOT NULL DEFAULT 0,
    pd_consent_at TEXT NOT NULL DEFAULT '',
    pd_consent_status TEXT NOT NULL DEFAULT 'none',
    pd_consent_revoked_at TEXT,
    -- N3-2: версия бланка и хеш документа личного согласия (без самих ПДн).
    pd_consent_version TEXT NOT NULL DEFAULT '',
    pd_consent_document_sha256 TEXT NOT NULL DEFAULT '',
    ati_absent INTEGER NOT NULL DEFAULT 0,
    signer_is_director INTEGER NOT NULL DEFAULT 1,
    owner_login TEXT NOT NULL DEFAULT '',
    -- Серверный признак учебной карточки (seed_c1_training). Из API и форм не принимается.
    is_training INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vehicles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    carrier_id INTEGER NOT NULL REFERENCES carriers(id) ON DELETE CASCADE,
    make_model TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    volume TEXT NOT NULL DEFAULT '',
    loading TEXT NOT NULL DEFAULT '',
    plate TEXT NOT NULL DEFAULT '',
    trailer_plate TEXT NOT NULL DEFAULT '',
    vin TEXT NOT NULL DEFAULT '',
    sts_series TEXT NOT NULL DEFAULT '',
    sts_number TEXT NOT NULL DEFAULT '',
    owner_is_carrier INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drivers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    carrier_id INTEGER NOT NULL REFERENCES carriers(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    birth_date TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    passport_series TEXT NOT NULL DEFAULT '',
    passport_number TEXT NOT NULL DEFAULT '',
    passport_issued_by TEXT NOT NULL DEFAULT '',
    passport_issued_at TEXT NOT NULL DEFAULT '',
    passport_dept_code TEXT NOT NULL DEFAULT '',
    license_series TEXT NOT NULL DEFAULT '',
    license_number TEXT NOT NULL DEFAULT '',
    license_issued_at TEXT NOT NULL DEFAULT '',
    license_issued_by TEXT NOT NULL DEFAULT '',
    license_valid_until TEXT NOT NULL DEFAULT '',
    license_categories TEXT NOT NULL DEFAULT '',
    consent INTEGER NOT NULL DEFAULT 0,
    consent_at TEXT NOT NULL DEFAULT '',
    consent_status TEXT NOT NULL DEFAULT 'none',
    consent_revoked_at TEXT,
    -- N3-2: версия бланка и хеш документа личного согласия (без самих ПДн).
    consent_version TEXT NOT NULL DEFAULT '',
    consent_document_sha256 TEXT NOT NULL DEFAULT '',
    user_is_carrier INTEGER NOT NULL DEFAULT 0,
    gps_status TEXT NOT NULL DEFAULT 'off',
    gps_invited_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fleet_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_kind TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    file_kind TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    original_name TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

-- Снимок прежних согласий для обратимой миграции в needs_reconfirm (up/down по batch_id).
CREATE TABLE IF NOT EXISTS consent_migration_backup (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    entity_type TEXT NOT NULL, -- 'driver' | 'carrier'
    entity_id INTEGER NOT NULL,
    prev_consent INTEGER NOT NULL,
    prev_consent_status TEXT NOT NULL,
    prev_consent_at TEXT NOT NULL,
    migrated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_consent_backup_batch ON consent_migration_backup(batch_id);

CREATE TABLE IF NOT EXISTS negotiations (
    id INTEGER PRIMARY KEY,
    package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
    author TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS package_doc_tracks (
    id INTEGER PRIMARY KEY,
    package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
    recipient TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    status_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(package_id, recipient)
);

CREATE TABLE IF NOT EXISTS checklist_items (
    id INTEGER PRIMARY KEY,
    owner_type TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    required TEXT NOT NULL DEFAULT 'yes',
    status TEXT NOT NULL DEFAULT 'empty',
    received_at TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL DEFAULT '',
    reviewed_by TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    file_id INTEGER,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(owner_type, owner_id, code)
);
CREATE INDEX IF NOT EXISTS idx_checklist_owner ON checklist_items(owner_type, owner_id);

CREATE INDEX IF NOT EXISTS idx_vehicles_carrier ON vehicles(carrier_id);
CREATE INDEX IF NOT EXISTS idx_drivers_carrier ON drivers(carrier_id);
CREATE INDEX IF NOT EXISTS idx_fleet_files_owner ON fleet_files(owner_kind, owner_id);
CREATE INDEX IF NOT EXISTS idx_negotiations_pkg ON negotiations(package_id, id);
CREATE INDEX IF NOT EXISTS idx_tracks_pkg ON package_doc_tracks(package_id);

-- Точки GPS. expires_at пустой, пока рейс не завершён
-- (стадия не dostavlen / originaly / otkaz). После завершения точка живёт 30 суток.
CREATE TABLE IF NOT EXISTS gps_points (
    id INTEGER PRIMARY KEY,
    package_id INTEGER REFERENCES packages(id) ON DELETE CASCADE,
    party_id INTEGER REFERENCES parties(id) ON DELETE CASCADE,
    driver_id INTEGER REFERENCES drivers(id) ON DELETE CASCADE,
    lat REAL,
    lon REAL,
    recorded_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'stub',
    expires_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gps_drafts (
    id INTEGER PRIMARY KEY,
    package_id INTEGER REFERENCES packages(id) ON DELETE CASCADE,
    party_id INTEGER REFERENCES parties(id) ON DELETE CASCADE,
    driver_id INTEGER REFERENCES drivers(id) ON DELETE CASCADE,
    channel TEXT NOT NULL,
    body TEXT NOT NULL,
    attachment TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    actor TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gps_polls (
    id INTEGER PRIMARY KEY,
    package_id INTEGER,
    party_id INTEGER,
    driver_id INTEGER,
    endpoint TEXT NOT NULL,
    called INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gps_points_pkg ON gps_points(package_id, id);
CREATE INDEX IF NOT EXISTS idx_gps_drafts_party ON gps_drafts(party_id, id);
CREATE INDEX IF NOT EXISTS idx_gps_polls_party ON gps_polls(party_id, id);

-- N3-6: планировщик напоминаний и эскалации.
-- Цикл — один «заход» лестницы (4ч → 24ч → диспетчер → +24ч Андрей) для сущности.
-- Состояние, автопауза и получатели живут здесь, а не в packages/tasks: модуль
-- app/reminders.py самодостаточен и не зависит от карточки сделки.
CREATE TABLE IF NOT EXISTS reminder_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    cycle_key TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',       -- open | closed | cancelled
    autopause_active INTEGER NOT NULL DEFAULT 0,
    is_training INTEGER NOT NULL DEFAULT 0,
    targets_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_type, entity_id, cycle_key)
);
CREATE INDEX IF NOT EXISTS idx_reminder_cycles_open
    ON reminder_cycles(state, autopause_active);

-- Одна строка = один шаг лестницы. UNIQUE(entity_type, entity_id, cycle_key, step)
-- и уникальный idempotency_key не дают повторному тику отправить дубль.
CREATE TABLE IF NOT EXISTS reminder_dispatches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    cycle_key TEXT NOT NULL,
    step INTEGER NOT NULL CHECK (step BETWEEN 1 AND 4),
    idempotency_key TEXT NOT NULL UNIQUE,
    recipient_kind TEXT NOT NULL DEFAULT '',
    recipient_name TEXT NOT NULL DEFAULT '',
    target_max_user_id INTEGER,
    target_is_training INTEGER NOT NULL DEFAULT 0,
    body TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | sending | sent | blocked | cancelled | failed
    scheduled_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    sent_at TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_type, entity_id, cycle_key, step)
);
CREATE INDEX IF NOT EXISTS idx_reminder_dispatches_due
    ON reminder_dispatches(status, scheduled_at);

-- N3-5: тонкий мост ramos ↔ delo-crm (ADR-E §2.2).
-- Один ключ идемпотентности = один сохранённый ответ. Повтор с тем же ключом и тем же
-- хешем запроса возвращает сохранённый ответ (200), с другим хешем — 409.
CREATE TABLE IF NOT EXISTS bridge_idempotency (
    key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    status_code INTEGER NOT NULL DEFAULT 200,
    sub TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- Аудит пишущих вызовов моста: verified sub из X-Bridge-Session, а не actor из тела.
CREATE TABLE IF NOT EXISTS bridge_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sub TEXT NOT NULL,
    role TEXT NOT NULL,
    action TEXT NOT NULL,
    idempotency_key TEXT NOT NULL DEFAULT '',
    carrier_id INTEGER,
    driver_id INTEGER,
    replay INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bridge_audit_key ON bridge_audit(idempotency_key);

-- N3-2: привязка MAX-пользователя к карточке перевозчика/водителя.
-- Одна строка = один max_user_id. ПДн здесь нет: только id карточки и роль.
CREATE TABLE IF NOT EXISTS driver_max_links (
    max_user_id TEXT PRIMARY KEY,
    carrier_id INTEGER REFERENCES carriers(id) ON DELETE CASCADE,
    driver_id INTEGER REFERENCES drivers(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'driver',
    self_driven INTEGER NOT NULL DEFAULT 0,
    invite_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_driver_max_links_carrier ON driver_max_links(carrier_id);
CREATE INDEX IF NOT EXISTS idx_driver_max_links_driver ON driver_max_links(driver_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_driver_max_links_invite
    ON driver_max_links(invite_id) WHERE invite_id != '';

-- N3-2: метаданные файла ПДн из /s/driver/documents. Содержимое не передаётся,
-- поэтому здесь только имя, sha256 и код пункта. file_id ответа = id этой строки.
CREATE TABLE IF NOT EXISTS driver_document_meta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    max_user_id TEXT NOT NULL,
    driver_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    item_status TEXT NOT NULL DEFAULT 'review',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_driver_document_meta_driver
    ON driver_document_meta(driver_id, code);

-- N3-2: идемпотентность /s/driver/*. Один ключ = один сохранённый ответ.
-- Повтор с тем же маршрутом и телом — 200 replay, с другим телом — 409.
CREATE TABLE IF NOT EXISTS driver_idempotency (
    key TEXT PRIMARY KEY,
    route TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    status_code INTEGER NOT NULL DEFAULT 200,
    created_at TEXT NOT NULL
);

-- W4 N4-1: исходящая отправка подписанного заказа заказчику через мост N3-5.
-- Один idempotency_key = одна попытка. Строка со status='sending' фиксируется
-- коммитом ДО сетевого вызова: повтор запроса не отправляет письмо заново.
-- ПДн нет: только ссылки на дело/получателя и sha256 вложения.
CREATE TABLE IF NOT EXISTS bridge_order_sends (
    idempotency_key TEXT PRIMARY KEY,
    case_ref TEXT,
    recipient_ref TEXT,
    file_sha256 TEXT,
    status TEXT,
    stage TEXT,
    message_id TEXT,
    created_at TEXT
);

-- W4 N4-2c: квитанции доставки заказа. receipt_sha256 уникален: повтор
-- квитанции идемпотентен. Ручная (manual_upload) всегда создаёт новую строку
-- и никогда не перезаписывает серверную (source='server').
CREATE TABLE IF NOT EXISTS bridge_delivery_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_ref TEXT,
    sign_id INTEGER,
    source TEXT,
    channel TEXT,
    max_message_id TEXT,
    sent_at_msk TEXT,
    file_sha256 TEXT,
    receipt_sha256 TEXT UNIQUE,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_bridge_delivery_receipts_sign
    ON bridge_delivery_receipts(sign_id, source);
"""


# Таблицы, где id не должен переиспользоваться (иначе осиротевшие чек-листы, файлы
# и права прилипнут к чужой карточке). В старых базах они созданы без AUTOINCREMENT.
AUTOINCREMENT_TABLES = ("carriers", "vehicles", "drivers", "fleet_files")

# ADR-E §2.4: дата отзыва согласия nullable. Пустое значение — NULL, а не ''.
# Базы после круга r1 создали эти колонки как NOT NULL DEFAULT '': их пересобираем (см. _migrate_autoincrement).
NULLABLE_REVOKED_COLUMNS = {"drivers": "consent_revoked_at", "carriers": "pd_consent_revoked_at"}


def _table_ddl(table: str) -> str:
    """Актуальный CREATE TABLE из SCHEMA (единственный источник правды)."""
    found = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", SCHEMA, re.S)
    if found is None:
        raise RuntimeError(f"В SCHEMA нет таблицы {table}")
    return found.group(0)


def _table_indexes(table: str) -> list[str]:
    """CREATE INDEX из SCHEMA для таблицы: DROP TABLE уносит индексы вместе с таблицей."""
    pattern = rf"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS \w+\s+ON {table}\s*\([^;]*\);"
    return re.findall(pattern, SCHEMA)


class Database:
    def __init__(self, settings: Settings) -> None:
        self.path = settings.sqlite_path
        self.data_dir = settings.data_dir
        self.lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "files").mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 5000")

    def init(self) -> None:
        with self.lock:
            self.conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(packages)")}
        adds = {
            "carrier_party_id": "carrier_party_id INTEGER",
            "driver_party_id": "driver_party_id INTEGER",
            "carrier_id": "carrier_id INTEGER",
            "vehicle_id": "vehicle_id INTEGER",
            "driver_id": "driver_id INTEGER",
            "cargo_volume": "cargo_volume TEXT NOT NULL DEFAULT ''",
            "load_window": "load_window TEXT NOT NULL DEFAULT ''",
            "payment_terms": "payment_terms TEXT NOT NULL DEFAULT ''",
            "shipper_contact": "shipper_contact TEXT NOT NULL DEFAULT ''",
            "gps_status": "gps_status TEXT NOT NULL DEFAULT 'off'",
            "gps_invited_at": "gps_invited_at TEXT NOT NULL DEFAULT ''",
            "dispatcher_login": "dispatcher_login TEXT NOT NULL DEFAULT ''",
        }
        for name, ddl in adds.items():
            if name not in cols:
                self.conn.execute(f"ALTER TABLE packages ADD COLUMN {ddl}")
        party_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(parties)")}
        if "gps_status" not in party_cols:
            self.conn.execute("ALTER TABLE parties ADD COLUMN gps_status TEXT NOT NULL DEFAULT 'off'")
        if "gps_invited_at" not in party_cols:
            self.conn.execute("ALTER TABLE parties ADD COLUMN gps_invited_at TEXT NOT NULL DEFAULT ''")
        scan_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(party_scans)")}
        if "driver_id" not in scan_cols:
            # Старые сканы остаются с driver_id IS NULL: паспорт и ВУ без привязки к водителю закрыты до перезагрузки.
            self.conn.execute("ALTER TABLE party_scans ADD COLUMN driver_id INTEGER")
        driver_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(drivers)")}
        if "gps_status" not in driver_cols:
            self.conn.execute("ALTER TABLE drivers ADD COLUMN gps_status TEXT NOT NULL DEFAULT 'off'")
        if "gps_invited_at" not in driver_cols:
            self.conn.execute("ALTER TABLE drivers ADD COLUMN gps_invited_at TEXT NOT NULL DEFAULT ''")
        # Согласие ПДн по каждому человеку отдельно (N1-3, ADR-E §2.4).
        if "consent_status" not in driver_cols:
            self.conn.execute("ALTER TABLE drivers ADD COLUMN consent_status TEXT NOT NULL DEFAULT 'none'")
        if "consent_revoked_at" not in driver_cols:
            self.conn.execute("ALTER TABLE drivers ADD COLUMN consent_revoked_at TEXT")
        if "consent_version" not in driver_cols:
            self.conn.execute("ALTER TABLE drivers ADD COLUMN consent_version TEXT NOT NULL DEFAULT ''")
        if "consent_document_sha256" not in driver_cols:
            self.conn.execute(
                "ALTER TABLE drivers ADD COLUMN consent_document_sha256 TEXT NOT NULL DEFAULT ''"
            )
        carrier_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(carriers)")}
        if "pd_consent" not in carrier_cols:
            self.conn.execute("ALTER TABLE carriers ADD COLUMN pd_consent INTEGER NOT NULL DEFAULT 0")
        if "pd_consent_at" not in carrier_cols:
            self.conn.execute("ALTER TABLE carriers ADD COLUMN pd_consent_at TEXT NOT NULL DEFAULT ''")
        if "pd_consent_status" not in carrier_cols:
            self.conn.execute("ALTER TABLE carriers ADD COLUMN pd_consent_status TEXT NOT NULL DEFAULT 'none'")
        if "pd_consent_revoked_at" not in carrier_cols:
            self.conn.execute("ALTER TABLE carriers ADD COLUMN pd_consent_revoked_at TEXT")
        if "pd_consent_version" not in carrier_cols:
            self.conn.execute(
                "ALTER TABLE carriers ADD COLUMN pd_consent_version TEXT NOT NULL DEFAULT ''"
            )
        if "pd_consent_document_sha256" not in carrier_cols:
            self.conn.execute(
                "ALTER TABLE carriers ADD COLUMN pd_consent_document_sha256 TEXT NOT NULL DEFAULT ''"
            )
        if "ati_absent" not in carrier_cols:
            self.conn.execute("ALTER TABLE carriers ADD COLUMN ati_absent INTEGER NOT NULL DEFAULT 0")
        if "signer_is_director" not in carrier_cols:
            self.conn.execute("ALTER TABLE carriers ADD COLUMN signer_is_director INTEGER NOT NULL DEFAULT 1")
        if "owner_login" not in carrier_cols:
            self.conn.execute("ALTER TABLE carriers ADD COLUMN owner_login TEXT NOT NULL DEFAULT ''")
        if "is_training" not in carrier_cols:
            # Неподделываемый признак учебной карточки: ставится только серверным сидом seed_c1_training,
            # по редактируемому полю note при миграции не выводится.
            self.conn.execute("ALTER TABLE carriers ADD COLUMN is_training INTEGER NOT NULL DEFAULT 0")
        vehicle_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(vehicles)")}
        if "owner_is_carrier" not in vehicle_cols:
            self.conn.execute("ALTER TABLE vehicles ADD COLUMN owner_is_carrier INTEGER NOT NULL DEFAULT 1")
        file_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(files)")}
        if "carrier_id" not in file_cols:
            # Владелец собранной карточки перевозчика фиксируется на момент сборки.
            # Старые PDF до миграции остаются с carrier_id IS NULL: до пересборки доступны только admin.
            self.conn.execute("ALTER TABLE files ADD COLUMN carrier_id INTEGER")
        if "driver_id" not in file_cols:
            # Водитель, чьи паспортные реквизиты вошли в собранный PDF карточки. Старые PDF остаются с
            # driver_id IS NULL (привязка не подтверждена) и не отдаются никому, включая admin, до пересборки.
            self.conn.execute("ALTER TABLE files ADD COLUMN driver_id INTEGER")
        # Колонки выше уже добавлены, поэтому пересборка копирует и самую старую схему без потери данных.
        self._migrate_autoincrement()
        # Пустая дата отзыва — NULL (колонка уже nullable после пересборки выше).
        self.conn.execute("UPDATE drivers SET consent_revoked_at = NULL WHERE consent_revoked_at = ''")
        self.conn.execute("UPDATE carriers SET pd_consent_revoked_at = NULL WHERE pd_consent_revoked_at = ''")
        self.conn.execute(
            "INSERT OR IGNORE INTO expeditor (id, updated_at) VALUES (1, '')"
        )
        self._drop_orphan_checklist_items()

    def _fk_violations(self) -> set[tuple]:
        return {tuple(row) for row in self.conn.execute("PRAGMA foreign_key_check").fetchall()}

    def _migrate_autoincrement(self) -> None:
        """Идемпотентно пересоздаёт carriers/vehicles/drivers/fleet_files с AUTOINCREMENT.

        Порядок из документации SQLite (12-шаговая перестройка): foreign_keys=OFF вне транзакции,
        BEGIN IMMEDIATE, создать <t>__new, скопировать со всеми id, DROP старой, RENAME новой,
        индексы, foreign_key_check до COMMIT, foreign_keys=ON. Старую таблицу не переименовываем:
        в SQLite 3.26+ RENAME переписал бы ссылки REFERENCES в соседних таблицах на <t>__old.
        """
        pending = []
        for table in AUTOINCREMENT_TABLES:
            row = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            if row is None:
                continue
            rebuild = "AUTOINCREMENT" not in (row["sql"] or "").upper()
            revoked = NULLABLE_REVOKED_COLUMNS.get(table)
            if revoked and not rebuild:
                for col in self.conn.execute(f"PRAGMA table_info({table})").fetchall():
                    if col["name"] == revoked and col["notnull"]:
                        rebuild = True
            if rebuild:
                pending.append(table)
        if not pending:
            return
        self.conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                before = self._fk_violations()
                for table in pending:
                    self._rebuild_with_autoincrement(table)
                created = self._fk_violations() - before
                if created:
                    raise sqlite3.IntegrityError(f"Миграция AUTOINCREMENT нарушила внешние ключи: {sorted(created)[:5]}")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")
        finally:
            self.conn.execute("PRAGMA foreign_keys = ON")

    def _sequence_of(self, table: str) -> int:
        """Прежний seq из sqlite_sequence (0, если таблицы или строки нет)."""
        exists = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
        ).fetchone()
        if exists is None:
            return 0
        row = self.conn.execute("SELECT MAX(seq) FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def _rebuild_with_autoincrement(self, table: str) -> None:
        fresh = f"{table}__new"
        self.conn.execute(f"DROP TABLE IF EXISTS {fresh}")
        ddl = _table_ddl(table).replace(f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TABLE {fresh} (", 1)
        self.conn.execute(ddl)
        old_cols = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
        # Прежний счётчик AUTOINCREMENT читаем ДО DROP: DROP TABLE стирает его строку в sqlite_sequence,
        # а id удалённых записей не должны выдаваться снова (max(id) их уже не помнит).
        prev_seq = self._sequence_of(table)
        targets: list[str] = []
        sources: list[str] = []
        for col in self.conn.execute(f"PRAGMA table_info({fresh})").fetchall():
            name = col["name"]
            if name in old_cols:
                targets.append(f'"{name}"')
                if name == NULLABLE_REVOKED_COLUMNS.get(table):
                    # Пустая строка прежней схемы превращается в NULL.
                    sources.append(f'NULLIF("{name}", \'\')')
                else:
                    sources.append(f'"{name}"')
            elif col["notnull"] and col["dflt_value"] is None and not col["pk"]:
                # NOT NULL без DEFAULT в старой схеме отсутствует: заполняем нейтральным значением.
                targets.append(f'"{name}"')
                sources.append("0" if str(col["type"]).upper() == "INTEGER" else "''")
        self.conn.execute(
            f"INSERT INTO {fresh} ({', '.join(targets)}) SELECT {', '.join(sources)} FROM {table}"
        )
        self.conn.execute(f"DROP TABLE {table}")
        self.conn.execute(f"ALTER TABLE {fresh} RENAME TO {table}")
        top = self.conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0]
        # У sqlite_sequence нет UNIQUE по name: INSERT OR REPLACE задвоил бы строку, поэтому DELETE + INSERT.
        self.conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
        self.conn.execute(
            "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, max(prev_seq, int(top or 0)))
        )
        for statement in _table_indexes(table):
            self.conn.execute(statement)

    def _drop_orphan_checklist_items(self) -> None:
        """Пункты чек-листа без владельца.

        В базах, созданных до AUTOINCREMENT, SQLite может выдать новому перевозчику,
        ТС или водителю id удалённого. Осиротевшая строка тогда прилипла бы к чужой
        карточке со старой зелёной галочкой. Чистим при каждом старте; новые таблицы
        создаются с AUTOINCREMENT, а delete_* чистят пункты в своей транзакции.
        """
        for owner_type, table in (("carrier", "carriers"), ("vehicle", "vehicles"), ("driver", "drivers")):
            self.conn.execute(
                f"DELETE FROM checklist_items WHERE owner_type = ? AND owner_id NOT IN (SELECT id FROM {table})",
                (owner_type,),
            )

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        # Не вкладывать tx() в tx(): второе BEGIN упадёт.
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

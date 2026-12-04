"""Настройки только из окружения. Секреты в репозиторий не пишем."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _flag(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _strict_flag(name: str) -> bool:
    """Флаг /s/driver/*: только точное значение "1".

    "true", "yes", "on", "2", "", " 1 " и любые другие строки — это выключено:
    контракт с ручными статусами и ПДн нельзя включить опечаткой в окружении.
    Значение не нормализуется: даже пробелы по краям делают флаг выключенным.
    """
    return os.getenv(name) == "1"


def _positive_float(name: str, default: float) -> float:
    """Положительное конечное число из окружения; мусор и опечатки — default."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    sqlite_path: Path
    inbound_secret: str
    auth_mode: str
    ui_user: str
    ui_password: str
    ui_gate_secret: str
    display_name: str
    notify_tg: bool
    tg_token: str
    tg_chat: str
    messenger_check: str
    messenger_tg_token: str
    messenger_wa_token: str
    messenger_max_token: str
    # Контракт /s/driver/* (driver-api-v1). По умолчанию выключен: заглушки W2 отвечают 503.
    driver_api_v1_enabled: bool = False
    # Живые max_user_id (< 900000000000) запрещены, пока флаг не включён явно.
    driver_api_live_users_enabled: bool = False
    # Глобальный рубильник живых MAX-пользователей. Если LIVE_MAX_USERS_ENABLED задан,
    # разрешает их только точное значение "1"; любое другое значение — fail-closed.
    # Переменная не задана — действует только driver_api_live_users_enabled.
    live_max_users_enabled: bool = True
    # N3-6: планировщик напоминаний/эскалации. Выключен по умолчанию: тик ничего
    # не отправляет и фоновых потоков не запускает. Только точное значение "1".
    reminders_enabled: bool = False
    # Живые получатели (is_training=False или max_user_id < 900000000000).
    # 0 — только синтетические учебные адресаты. Только точное значение "1".
    reminders_live_users_enabled: bool = False
    # N3-5: тонкий мост ramos ↔ delo-crm (ADR-E §2.2). Выключен по умолчанию:
    # любой /api/bridge/v1/* отвечает 503 bridge_disabled. Только точное значение "1".
    bridge_enabled: bool = False
    # Выделенный ключ подписи моста (HMAC-SHA256), изолирован от INBOUND_SECRET /s/*.
    # Пустой или короче 32 байт — мост отвечает 503 (fail-closed). В repr не попадает.
    bridge_signing_key: str = ""
    # W4 N4-1: отправка подписанного заказа заказчику через мост N3-5.
    # По умолчанию выключена: POST /s/bridge/send-order отвечает 503 send_disabled.
    # Разрешает только точное значение "1"; true/yes/on/2 — выключено.
    send_enabled: bool = False
    # Водительские файлы (паспорт, ВУ, СТС) заказчику не уходят НИКОГДА.
    # Допустимо только точное значение "0"; пустое или любое другое — False,
    # и маршрут отвечает 503 driver_docs_forbidden (fail-closed).
    attach_driver_docs_disabled: bool = True
    # Таймаут SMTP-транспорта в секундах (DELO_SEND_TIMEOUT_SEC), по умолчанию 30.
    # Транспорт внедряется в app.state.mail_transport; без него — disabled stub.
    send_timeout_sec: float = 30.0
    # N3-2: необязательная подпись приглашения для POST /s/driver/bind (HMAC-SHA256).
    # Пусто — подпись не проверяется (шлюз bot-ati-delivery доверенный). Задана —
    # каждая привязка обязана нести X-Invite-Proof или invite_proof, иначе 403.
    # В repr не попадает.
    driver_invite_signing_secret: str = ""

    def __repr__(self) -> str:
        return (
            f"Settings(auth_mode={self.auth_mode!r}, notify_tg={self.notify_tg}, "
            f"sqlite_path={self.sqlite_path})"
        )

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = Path(os.environ.get("DATA_DIR") or (ROOT / "data")).expanduser()
        sqlite = Path(os.environ.get("SQLITE_PATH") or (data_dir / "delo.db")).expanduser()
        auth_mode = os.environ.get("AUTH_MODE", "off").strip().lower() or "off"
        if auth_mode not in {"off", "basic", "proxy"}:
            raise RuntimeError("AUTH_MODE должен быть off, basic или proxy.")
        ui_user = os.environ.get("UI_USER", "")
        ui_password = os.environ.get("UI_PASSWORD", "")
        named_passwords = (
            os.environ.get("DELO_USER_SERGEY_PASSWORD", "").strip()
            or os.environ.get("DELO_USER_ANDREY_PASSWORD", "").strip()
        )
        if auth_mode == "basic" and not (ui_user and ui_password) and not named_passwords:
            raise RuntimeError(
                "AUTH_MODE=basic требует UI_USER/UI_PASSWORD или пароли "
                "DELO_USER_SERGEY_PASSWORD и DELO_USER_ANDREY_PASSWORD."
            )
        messenger_check = os.environ.get("MESSENGER_CHECK", "off").strip().lower() or "off"
        if messenger_check not in {"off", "mock", "live"}:
            raise RuntimeError("MESSENGER_CHECK должен быть off, mock или live.")
        display = os.environ.get("UI_DISPLAY_NAME", "").strip() or "Андрей (логист)"
        live_max_users_enabled = _strict_flag("LIVE_MAX_USERS_ENABLED")
        send_timeout = _positive_float("DELO_SEND_TIMEOUT_SEC", 30.0)
        return cls(
            data_dir=data_dir,
            sqlite_path=sqlite,
            inbound_secret=os.environ.get("INBOUND_SECRET", ""),
            auth_mode=auth_mode,
            ui_user=ui_user,
            ui_password=ui_password,
            ui_gate_secret=os.environ.get("UI_GATE_SECRET", ""),
            display_name=display,
            notify_tg=_flag("NOTIFY_TG", "0"),
            tg_token=os.environ.get("TG_BOT_TOKEN", ""),
            tg_chat=os.environ.get("TG_CHAT_ID", ""),
            messenger_check=messenger_check,
            messenger_tg_token=os.environ.get("MESSENGER_TG_TOKEN", ""),
            messenger_wa_token=os.environ.get("MESSENGER_WA_TOKEN", ""),
            messenger_max_token=os.environ.get("MESSENGER_MAX_TOKEN", ""),
            driver_api_v1_enabled=_strict_flag("DRIVER_API_V1_ENABLED"),
            driver_api_live_users_enabled=_strict_flag("DRIVER_API_LIVE_USERS_ENABLED"),
            live_max_users_enabled=live_max_users_enabled,
            reminders_enabled=_strict_flag("REMINDERS_ENABLED"),
            reminders_live_users_enabled=_strict_flag("REMINDERS_LIVE_USERS_ENABLED"),
            bridge_enabled=_strict_flag("DELO_BRIDGE_ENABLED"),
            bridge_signing_key=os.environ.get("DELO_BRIDGE_SIGNING_KEY", ""),
            send_enabled=_strict_flag("DELO_SEND_ENABLED"),
            # Строго "0": отсутствие переменной тоже означает "0" (водительские файлы запрещены).
            attach_driver_docs_disabled=os.environ.get("DELO_ATTACH_DRIVER_DOCS", "0") == "0",
            send_timeout_sec=send_timeout,
            driver_invite_signing_secret=os.environ.get("DRIVER_INVITE_SIGNING_SECRET", ""),
        )

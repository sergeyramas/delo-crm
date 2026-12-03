"""W4 N4-1 / N4-2c: отправка заказа и квитанции доставки через мост N3-5.

Два узких маршрута рядом с read-проекцией моста:

* ``POST /s/bridge/send-order`` — одно PDF-вложение заказчику. Авторизация та же,
  что у N3-5 (X-Bridge-Session + X-Bridge-Signature-256), поэтому модуль работает
  только с уже проверенным запросом.
* ``POST /s/bridge/receipt`` — идемпотентная квитанция доставки (серверная или
  ручная). Ручная никогда не перезаписывает серверную.

Жёсткие инварианты:
* водительские файлы (паспорт, ВУ, СТС) заказчику не уходят никогда:
  ``DELO_ATTACH_DRIVER_DOCS`` должен быть строго ``"0"``;
* отправка разрешена только при ``DELO_SEND_ENABLED == "1"`` (иначе 503);
* ровно один PDF: начало ``%PDF-``, размер ≤ 5 MiB, sha256 совпадает;
* строка ``status='sending'`` коммитится ДО сетевого вызова: повтор запроса
  возвращает сохранённый результат и письмо не отправляет.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import sqlite3
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Protocol, runtime_checkable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.domain import now_iso

router = APIRouter()


def _bridge():
    """Ленивый импорт N3-5: app/bridge.py подключает этот роутер в конце файла.

    Обратный импорт на уровне модуля дал бы цикл (bridge → bridge_send → bridge).
    """
    from app import bridge as bridge_module

    return bridge_module


def _error(status: int, code: str, message: str) -> JSONResponse:
    return _bridge()._error(status, code, message)


def _authenticate(request: Request, raw: bytes, idempotency_key: str = ""):
    return _bridge()._authenticate(request, raw, idempotency_key)


def _config_error(request: Request) -> JSONResponse | None:
    return _bridge()._config_error(request)


def _encoding_error(request: Request) -> JSONResponse | None:
    return _bridge()._encoding_error(request)


def _valid_idempotency_key(value: str) -> bool:
    return _bridge()._valid_idempotency_key(value)


MAX_PDF_BYTES = 5 * 1024 * 1024
PDF_MAGIC = b"%PDF-"
REF_MAX = 200
FILE_NAME_MAX = 255

SEND_FIELDS = frozenset(
    {"idempotency_key", "case_ref", "recipient_ref", "file_name", "file_sha256", "file_b64"}
)
RECEIPT_FIELDS = frozenset(
    {
        "case_ref",
        "sign_id",
        "source",
        "channel",
        "max_message_id",
        "sent_at_msk",
        "file_sha256",
        "receipt_sha256",
    }
)
RECEIPT_SOURCES = frozenset({"server", "manual_upload"})
RECEIPT_CHANNELS = frozenset({"smtp", "max_test"})

_SHA256_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_SENT_AT_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+03:00", re.ASCII
)


class PreSmtpError(Exception):
    """Отказ до отправки письма: SMTP не настроен, отказ получателя и т.п.

    Такой отказ безопасно повторять с новым ключом идемпотентности: письмо
    гарантированно не ушло. Всё, что случилось после старта DATA, сюда не относится.
    """


@runtime_checkable
class MailTransport(Protocol):
    """Транспорт письма. Возвращает Message-ID, присвоенный сообщению."""

    def send(self, msg: EmailMessage, timeout: float) -> str: ...


class DisabledTransport:
    """Транспорт не задан: письмо не уходит, отказ фиксируется до соединения.

    В app/ нет SMTP-клиента намеренно (guard tests/test_crm.py): боевой транспорт
    внедряется в app.state.mail_transport при запуске, без правок этого модуля.
    """

    def send(self, msg: EmailMessage, timeout: float) -> str:
        raise PreSmtpError("smtp_not_configured")


def _default_transport() -> MailTransport:
    return DisabledTransport()


def _json_payload(raw: bytes) -> tuple[dict | None, JSONResponse | None]:
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, _error(422, "invalid_json", "Тело запроса — битый JSON.")
    if not isinstance(payload, dict):
        return None, _error(422, "invalid_json", "Тело запроса должно быть JSON-объектом.")
    return payload, None


def _text(payload: dict, name: str, code: str, limit: int) -> tuple[str | None, JSONResponse | None]:
    """Строка без управляющих символов: заголовки письма и refs не ломаются."""
    value = payload.get(name)
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
        return None, _error(422, code, f"{name} — строка 1..{limit}.")
    value = value.strip()
    if any(ord(ch) < 32 for ch in value):
        return None, _error(422, code, f"{name} содержит управляющие символы.")
    return value, None


def _sha256(value: object) -> str | None:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        return None
    return value


def _pdf_attachment(payload: dict) -> tuple[bytes | None, str | None, JSONResponse | None]:
    """Ровно одно вложение file_b64: массив, file/files/attachments — 422 attachment_count."""
    if any(name in payload for name in ("file", "files", "attachments")):
        return None, None, _error(
            422, "attachment_count", "Нужно ровно одно вложение: file_b64 (не массив)."
        )
    encoded = payload.get("file_b64")
    if encoded is None or isinstance(encoded, (list, tuple)):
        return None, None, _error(
            422, "attachment_count", "Нужно ровно одно вложение: file_b64 (не массив)."
        )
    if not isinstance(encoded, str):
        return None, None, _error(422, "invalid_pdf", "file_b64 должен быть base64-строкой.")
    try:
        blob = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        return None, None, _error(422, "invalid_pdf", "file_b64 не декодируется как base64.")
    if not blob or len(blob) > MAX_PDF_BYTES or not blob.startswith(PDF_MAGIC):
        return None, None, _error(
            422, "invalid_pdf", "Вложение должно быть PDF (%PDF-) не больше 5 МиБ."
        )
    digest = hashlib.sha256(blob).hexdigest()
    given = _sha256(payload.get("file_sha256"))
    if given is None or not hmac.compare_digest(digest, given):
        return None, None, _error(422, "sha_mismatch", "sha256(file_b64) не совпадает с file_sha256.")
    return blob, digest, None


def _build_message(case_ref: str, recipient_ref: str, file_name: str, blob: bytes) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = f"Заказ {case_ref}"
    msg["From"] = "noreply@delo-crm.local"
    msg["To"] = recipient_ref
    msg["Message-ID"] = make_msgid(domain="delo-crm.local")
    msg.set_content("Во вложении подписанный заказ. Файл сформирован автоматически.")
    msg.add_attachment(blob, maintype="application", subtype="pdf", filename=file_name)
    return msg


def _send_response(row, replay: bool) -> JSONResponse:
    """Сохранённый/финальный результат одной попытки отправки."""
    status = row["status"] or "uncertain"
    if status == "sent":
        return JSONResponse(
            {
                "ok": True,
                "status": "sent",
                "stage": row["stage"] or "smtp",
                "message_id": row["message_id"] or "",
                "case_ref": row["case_ref"],
                "idempotent_replay": replay,
            },
            status_code=200,
        )
    if status == "failed":
        return JSONResponse(
            {
                "ok": False,
                "status": "failed",
                "stage": row["stage"] or "pre_smtp",
                "case_ref": row["case_ref"],
                "idempotent_replay": replay,
            },
            status_code=502,
        )
    # 'sending' (процесс упал до фиксации) и 'uncertain' одинаково опасны для повтора.
    return JSONResponse(
        {
            "ok": True,
            "status": "uncertain",
            "case_ref": row["case_ref"],
            "idempotent_replay": replay,
        },
        status_code=202,
    )


def _audit(conn, sub: str, role: str, action: str, key: str, replay: bool, moment: str) -> None:
    conn.execute(
        """INSERT INTO bridge_audit (
               sub, role, action, idempotency_key, replay, created_at
           ) VALUES (?, ?, ?, ?, ?, ?)""",
        (sub, role, action, key, 1 if replay else 0, moment),
    )


def _finish_send(
    db,
    key: str,
    status: str,
    stage: str,
    message_id: str,
    sub: str,
    role: str,
    moment: str,
) -> None:
    """Финальный статус попытки. Пишется после сетевого вызова, в отдельной транзакции."""
    with db.tx() as conn:
        conn.execute(
            """UPDATE bridge_order_sends
               SET status = ?, stage = ?, message_id = ?
               WHERE idempotency_key = ?""",
            (status, stage, message_id, key),
        )
        _audit(conn, sub, role, "send-order", key, False, moment)


@router.post("/s/bridge/send-order")
async def send_order(request: Request):
    error = _config_error(request) or _encoding_error(request)
    if error is not None:
        return error
    raw = await request.body()
    if len(raw) > _bridge().MAX_BODY:
        return _error(413, "payload_too_large", "Тело запроса больше 12 МБ.")
    header_key = request.headers.get("idempotency-key", "")
    claims, error = _authenticate(request, raw, header_key)
    if error is not None:
        return error
    if claims is None:
        return _error(401, "bridge_session_invalid", "Контекст сессии не проверен.")

    settings = request.app.state.settings
    # Водительские файлы не уходят заказчику никогда: только строгое "0" в окружении.
    if not settings.attach_driver_docs_disabled:
        return _error(
            503,
            "driver_docs_forbidden",
            "DELO_ATTACH_DRIVER_DOCS должен быть строго 0: водительские файлы не отправляются.",
        )
    if not settings.send_enabled:
        return _error(503, "send_disabled", "Отправка выключена (DELO_SEND_ENABLED=0).")

    payload, error = _json_payload(raw)
    if error is not None:
        return error
    if payload is None:
        return _error(422, "invalid_json", "Тело запроса не разобрано.")
    if any(name in payload for name in ("file", "files", "attachments")):
        return _error(422, "attachment_count", "Нужно ровно одно вложение: file_b64 (не массив).")
    unknown = sorted(set(payload) - SEND_FIELDS)
    if unknown:
        return _error(422, "field_not_allowed", "Поля вне allowlist отправки запрещены.")

    key = payload.get("idempotency_key") or header_key
    if not isinstance(key, str) or not _valid_idempotency_key(key):
        return _error(
            422,
            "invalid_idempotency_key",
            "Нужен idempotency_key: 8–128 печатных ASCII-символов без пробелов.",
        )
    if header_key and header_key != key:
        return _error(
            422, "invalid_idempotency_key", "Idempotency-Key заголовка не совпадает с телом."
        )

    case_ref, error = _text(payload, "case_ref", "invalid_case_ref", REF_MAX)
    if error is not None:
        return error
    recipient_ref, error = _text(payload, "recipient_ref", "invalid_recipient_ref", REF_MAX)
    if error is not None:
        return error
    file_name, error = _text(payload, "file_name", "invalid_file_name", FILE_NAME_MAX)
    if error is not None:
        return error
    if case_ref is None or recipient_ref is None or file_name is None:
        return _error(422, "invalid_json", "Поля отправки не разобраны.")
    if "/" in file_name or "\\" in file_name:
        return _error(422, "invalid_file_name", "file_name не должен содержать путь.")
    blob, digest, error = _pdf_attachment(payload)
    if error is not None:
        return error
    if blob is None or digest is None:
        return _error(422, "invalid_pdf", "Вложение не разобрано.")

    db = request.app.state.db
    moment = now_iso()
    with db.tx() as conn:
        previous = conn.execute(
            "SELECT * FROM bridge_order_sends WHERE idempotency_key = ?", (key,)
        ).fetchone()
        if previous is not None:
            if not hmac.compare_digest(previous["file_sha256"] or "", digest):
                return _error(
                    409,
                    "idempotency_conflict",
                    "idempotency_key уже использован с другим файлом.",
                )
            _audit(conn, claims["sub"], claims["role"], "send-order", key, True, moment)
            return _send_response(previous, replay=True)
        try:
            # 'sending' фиксируется коммитом до сетевого вызова: повтор не отправит письмо.
            conn.execute(
                """INSERT INTO bridge_order_sends (
                       idempotency_key, case_ref, recipient_ref, file_sha256,
                       status, stage, message_id, created_at
                   ) VALUES (?, ?, ?, ?, 'sending', 'smtp', '', ?)""",
                (key, case_ref, recipient_ref, digest, moment),
            )
        except sqlite3.IntegrityError:
            previous = conn.execute(
                "SELECT * FROM bridge_order_sends WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if previous is None:
                raise
            if not hmac.compare_digest(previous["file_sha256"] or "", digest):
                return _error(
                    409,
                    "idempotency_conflict",
                    "idempotency_key уже использован с другим файлом.",
                )
            _audit(conn, claims["sub"], claims["role"], "send-order", key, True, moment)
            return _send_response(previous, replay=True)
        _audit(conn, claims["sub"], claims["role"], "send-order", key, False, moment)

    transport = getattr(request.app.state, "mail_transport", None) or _default_transport()
    message = _build_message(case_ref, recipient_ref, file_name, blob)
    try:
        message_id = transport.send(message, settings.send_timeout_sec)
    except PreSmtpError:
        _finish_send(db, key, "failed", "pre_smtp", "", claims["sub"], claims["role"], now_iso())
        return JSONResponse(
            {
                "ok": False,
                "status": "failed",
                "stage": "pre_smtp",
                "case_ref": case_ref,
                "idempotent_replay": False,
            },
            status_code=502,
        )
    except (TimeoutError, ConnectionError):
        # Письмо могло уйти: повтор с тем же ключом вернёт uncertain и не отправит снова.
        _finish_send(db, key, "uncertain", "smtp", "", claims["sub"], claims["role"], now_iso())
        return JSONResponse(
            {
                "ok": True,
                "status": "uncertain",
                "case_ref": case_ref,
                "idempotent_replay": False,
            },
            status_code=202,
        )
    except ValueError:
        _finish_send(db, key, "failed", "pre_smtp", "", claims["sub"], claims["role"], now_iso())
        return JSONResponse(
            {
                "ok": False,
                "status": "failed",
                "stage": "pre_smtp",
                "case_ref": case_ref,
                "idempotent_replay": False,
            },
            status_code=502,
        )
    except Exception:
        # Неизвестный сбой транспорта после старта: безопаснее uncertain, чем дубль.
        _finish_send(db, key, "uncertain", "smtp", "", claims["sub"], claims["role"], now_iso())
        return JSONResponse(
            {
                "ok": True,
                "status": "uncertain",
                "case_ref": case_ref,
                "idempotent_replay": False,
            },
            status_code=202,
        )
    if not isinstance(message_id, str) or not message_id:
        message_id = str(message.get("Message-ID") or "")
    _finish_send(db, key, "sent", "smtp", message_id, claims["sub"], claims["role"], now_iso())
    return JSONResponse(
        {
            "ok": True,
            "status": "sent",
            "stage": "smtp",
            "message_id": message_id,
            "case_ref": case_ref,
            "idempotent_replay": False,
        },
        status_code=200,
    )


def _receipt_response(row, replay: bool) -> JSONResponse:
    return JSONResponse(
        {
            "ok": True,
            "receipt_id": int(row["id"]),
            "case_ref": row["case_ref"],
            "sign_id": row["sign_id"],
            "source": row["source"],
            "channel": row["channel"],
            "receipt_sha256": row["receipt_sha256"],
            "idempotent_replay": replay,
        },
        status_code=200,
    )


@router.post("/s/bridge/receipt")
async def delivery_receipt(request: Request):
    error = _config_error(request) or _encoding_error(request)
    if error is not None:
        return error
    raw = await request.body()
    if len(raw) > _bridge().MAX_BODY:
        return _error(413, "payload_too_large", "Тело запроса больше 12 МБ.")
    claims, error = _authenticate(request, raw, request.headers.get("idempotency-key", ""))
    if error is not None:
        return error
    if claims is None:
        return _error(401, "bridge_session_invalid", "Контекст сессии не проверен.")

    payload, error = _json_payload(raw)
    if error is not None:
        return error
    if payload is None:
        return _error(422, "invalid_json", "Тело запроса не разобрано.")
    unknown = sorted(set(payload) - RECEIPT_FIELDS)
    if unknown:
        return _error(422, "field_not_allowed", "Поля вне allowlist квитанции запрещены.")

    case_ref, error = _text(payload, "case_ref", "invalid_case_ref", REF_MAX)
    if error is not None:
        return error
    sign_id = payload.get("sign_id")
    if type(sign_id) is not int or sign_id <= 0:
        return _error(422, "invalid_sign_id", "sign_id — положительное целое.")
    source = payload.get("source")
    if not isinstance(source, str) or source not in RECEIPT_SOURCES:
        return _error(422, "invalid_source", "source — server или manual_upload.")
    channel = payload.get("channel")
    if not isinstance(channel, str) or channel not in RECEIPT_CHANNELS:
        return _error(422, "invalid_channel", "channel — smtp или max_test.")
    max_message_id = payload.get("max_message_id")
    if max_message_id is not None:
        if not isinstance(max_message_id, str) or len(max_message_id) > REF_MAX:
            return _error(422, "invalid_max_message_id", "max_message_id — строка до 200.")
        if any(ord(ch) < 32 for ch in max_message_id):
            return _error(422, "invalid_max_message_id", "max_message_id с управляющими символами.")
    sent_at_msk = payload.get("sent_at_msk")
    if sent_at_msk is not None:
        if not isinstance(sent_at_msk, str) or _SENT_AT_RE.fullmatch(sent_at_msk) is None:
            return _error(
                422,
                "invalid_sent_at_msk",
                "sent_at_msk — YYYY-MM-DDTHH:MM:SS+03:00 (московское время).",
            )
    file_sha256 = _sha256(payload.get("file_sha256"))
    if file_sha256 is None:
        return _error(422, "invalid_file_sha256", "file_sha256 — 64 строчных hex.")
    receipt_sha256 = _sha256(payload.get("receipt_sha256"))
    if receipt_sha256 is None:
        return _error(422, "invalid_receipt_sha256", "receipt_sha256 — 64 строчных hex.")

    db = request.app.state.db
    moment = now_iso()
    with db.tx() as conn:
        previous = conn.execute(
            "SELECT * FROM bridge_delivery_receipts WHERE receipt_sha256 = ?",
            (receipt_sha256,),
        ).fetchone()
        if previous is not None:
            _audit(conn, claims["sub"], claims["role"], "receipt", receipt_sha256, True, moment)
            return _receipt_response(previous, replay=True)
        if source == "server":
            existing_server = conn.execute(
                """SELECT * FROM bridge_delivery_receipts
                   WHERE sign_id = ? AND source = 'server' LIMIT 1""",
                (sign_id,),
            ).fetchone()
            if existing_server is not None:
                return _error(
                    409,
                    "receipt_conflict",
                    "Серверная квитанция для sign_id уже есть и не перезаписывается.",
                )
        try:
            cur = conn.execute(
                """INSERT INTO bridge_delivery_receipts (
                       case_ref, sign_id, source, channel, max_message_id,
                       sent_at_msk, file_sha256, receipt_sha256, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    case_ref,
                    sign_id,
                    source,
                    channel,
                    max_message_id,
                    sent_at_msk,
                    file_sha256,
                    receipt_sha256,
                    moment,
                ),
            )
        except sqlite3.IntegrityError:
            previous = conn.execute(
                "SELECT * FROM bridge_delivery_receipts WHERE receipt_sha256 = ?",
                (receipt_sha256,),
            ).fetchone()
            if previous is None:
                raise
            _audit(conn, claims["sub"], claims["role"], "receipt", receipt_sha256, True, moment)
            return _receipt_response(previous, replay=True)
        receipt_id = int(cur.lastrowid)
        _audit(conn, claims["sub"], claims["role"], "receipt", receipt_sha256, False, moment)

    return JSONResponse(
        {
            "ok": True,
            "receipt_id": receipt_id,
            "case_ref": case_ref,
            "sign_id": sign_id,
            "source": source,
            "channel": channel,
            "receipt_sha256": receipt_sha256,
            "idempotent_replay": False,
        },
        status_code=200,
    )

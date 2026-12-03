"""Тонкий мост ramos ↔ delo-crm (ADR-E §2.2, задача N3-5).

Только нечувствительная read-проекция C1 и узкие идемпотентные команды.
Ни ПДн, ни ручных статусов C1 здесь нет; единственный файл, который покидает
CRM, — один подписанный PDF заказа (W4 N4-1, app/bridge_send.py), водительские
документы не уходят никогда.

Аутентификация — подписанный контекст живой человеческой сессии диспетчера:
  X-Bridge-Session: v1.<payload_b64url>.<sig_b64url>
Подпись сессии: HMAC-SHA256(key, "delo-bridge-session-v1\\n" + payload_b64url).
Подпись запроса: HMAC-SHA256(key, "delo-bridge-req-v1\\n{ts}\\n{METHOD}\\n
{path_with_query}\\n{idempotency_key}\\n{session_token}\\n{sha256_raw_body_hex}").

Сервисный секрет /s/* и поле actor в JSON мостом не принимаются.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.checklist import (
    REQUIRED_YES,
    after_fleet_change,
    driver_has_pd_consent,
)
from app.domain import now_iso

router = APIRouter()

MAX_BODY = 12 * 1024 * 1024
KEY_MIN_BYTES = 32
SESSION_TTL_MAX = 300
CLOCK_SKEW_MAX = 30
IDEM_MIN = 8
IDEM_MAX = 128
IDS_MAX = 50
TOKEN_MAX = 8192

SESSION_DOMAIN = b"delo-bridge-session-v1\n"
REQUEST_DOMAIN = "delo-bridge-req-v1\n"
HUMAN_ROLES = frozenset({"admin", "dispatcher"})
DRAFT_ROLES = frozenset({"carrier", "driver", "carrier_driver"})
DRAFT_FIELDS = frozenset(
    {"display_name", "role", "self_driven", "carrier_id", "driver_display_name", "is_training"}
)

_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)
_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_SHA256_PREFIX = "sha256="
_TIMESTAMP_RE = re.compile(r"[0-9]{1,12}", re.ASCII)
_CARRIER_ID_RE = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)

# Zero-PDn: ни на чтении, ни на записи мост не пропускает персональные данные.
# Срабатывают телефоны/ИНН/ОГРН/счета/паспорта (длинные цифровые группы), email,
# ссылки, буквенно-цифровые номера документов, инициалы и ФИО с отчеством.
_PDN_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PDN_URL_RE = re.compile(r"(?i)(?:https?://|www\.)\S+")
_PDN_DIGITS_RE = re.compile(r"[0-9][0-9\s\-().+]*")
_PDN_DOC_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]{6,}")
_PDN_WORD_RE = re.compile(r"[А-ЯЁа-яёA-Za-z]+")
_PDN_PATRONYMIC_RE = re.compile(r"(?i)(?:ович|евич|ёвич|овна|евна|ёвна|ична|инична)$")
_PDN_INITIALS_RE = re.compile(
    r"(?:[А-ЯЁ]\s*\.\s*){2,}"
    r"|(?:[А-ЯЁ]\s*\.\s*[А-ЯЁ][а-яё]{2,})"
    r"|(?:[А-ЯЁ][а-яё]{2,}\s+(?:[А-ЯЁ]\s*\.\s*){1,2})"
)
_PDN_SURNAME_RE = re.compile(
    r"(?i)(?:ов|ев|ёв|ин|ын|ский|цкий|енко|чук|ук|юк|ич|ян|дзе|швили)$"
)
_PDN_ORG_MARKERS = frozenset(
    {"ооо", "оао", "зао", "ао", "пао", "ип", "тоо", "ано", "нко", "гуп", "муп", "фгбу", "оо", "llc", "ltd", "inc", "gmbh"}
)
_PDN_COMPANY_WORDS = frozenset(
    {
        "транс",
        "логистик",
        "логистика",
        "перевозчик",
        "авто",
        "экспресс",
        "сервис",
        "групп",
        "группа",
        "компани",
        "компания",
        "строй",
        "торг",
        "плюс",
        "транспорт",
        "карго",
    }
)


def _looks_like_two_part_name(words: list[str]) -> bool:
    """«Иванов Иван» — фамилия + имя; компанию вроде «ООО Транс» не трогаем."""
    if len(words) != 2:
        return False
    first, second = words
    if first.lower() in _PDN_ORG_MARKERS or second.lower() in _PDN_ORG_MARKERS:
        return False
    if second.lower() in _PDN_COMPANY_WORDS:
        return False
    if not first[:1].isupper() or not second[:1].isupper():
        return False
    return bool(_PDN_SURNAME_RE.search(first))


def _contains_pdn(text: str) -> bool:
    """Есть ли в строке персональные данные/реквизиты, которые нельзя отдавать наружу."""
    if not text:
        return False
    if _PDN_EMAIL_RE.search(text) or _PDN_URL_RE.search(text):
        return True
    # Телефон, ИНН, ОГРН, счёт, БИК, серия+номер паспорта: 9+ цифр с разделителями.
    for match in _PDN_DIGITS_RE.finditer(text):
        if sum(ch.isdigit() for ch in match.group(0)) >= 9:
            return True
    # Буквенно-цифровые номера документов: 77АВ123456, AB1234567 и т.п.
    for match in _PDN_DOC_RE.finditer(text):
        token = match.group(0)
        if any(ch.isdigit() for ch in token) and any(ch.isalpha() for ch in token):
            return True
    if _PDN_INITIALS_RE.search(text):
        return True
    words = _PDN_WORD_RE.findall(text)
    if any(_PDN_PATRONYMIC_RE.search(word) for word in words):
        return True
    return _looks_like_two_part_name(words)


# Строгий allowlist полных форматов безопасных названий (Zero-PDn).
# По умолчанию наружу уходит псевдоним; произвольные слова после «Перевозчик» /
# «Водитель» (например, «Перевозчик Анна Ким», «Водитель Анна Ким») отклоняются
# как ПДн на записи (422 pdn_forbidden) и псевдонимизируются на чтении.
_SAFE_ORG_RE = re.compile(
    r'^(?:ООО|АО|ПАО|ЗАО|ТК)\s+["«]?[А-ЯЁA-Z0-9][А-ЯЁа-яёA-Za-z0-9\s\-]{0,70}["»]?$'
)
_SAFE_CARRIER_ALIAS_RE = re.compile(
    r"^(?:Перевозчик\s*(?:#\d{1,9}|№\d{1,9}|\d{1,9})"
    r"|Учебный\s+перевозчик(?:\s+(?:#?\d{1,9}|черновик))?)$",
    re.IGNORECASE,
)
_SAFE_DRIVER_ALIAS_RE = re.compile(
    r"^(?:Водитель\s*(?:#\d{1,9}|№\d{1,9}|\d{1,9}"
    r"|(?:первый|второй|третий|учебный|черновик)(?:\s+(?:учебный|черновик|#?\d{1,9}))*)"
    r"|Учебный\s+водитель(?:\s+(?:#?\d{1,9}|черновик))?)$",
    re.IGNORECASE,
)


def _is_safe_carrier_name(name: str) -> bool:
    """Название юрлица (ООО/АО/ПАО/ЗАО/ТК) или строгий номерной/учебный алиас без ПДн."""
    if not name or _contains_pdn(name):
        return False
    return bool(_SAFE_ORG_RE.fullmatch(name) or _SAFE_CARRIER_ALIAS_RE.fullmatch(name))


def _is_safe_driver_name(name: str) -> bool:
    """Строгий номерной/учебный алиас водителя; «Водитель Анна Ким» сюда не проходит."""
    if not name or _contains_pdn(name):
        return False
    return bool(_SAFE_DRIVER_ALIAS_RE.fullmatch(name))


def _carrier_display_name(raw: str | None, carrier_id: int) -> str:
    """Наружу — только allowlist-название, иначе псевдоним «Перевозчик #<id>»."""
    name = (raw or "").strip()
    return name if _is_safe_carrier_name(name) else f"Перевозчик #{carrier_id}"


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, "message": message}, status_code=status)


def _b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not _B64URL_RE.fullmatch(text):
        raise ValueError("not base64url")
    padded = text + "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("not base64url") from exc


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _path_with_query(request: Request) -> str:
    """Сырой path + query ровно в том виде, в каком их подписал клиент."""
    raw_path = request.scope.get("raw_path") or b""
    raw_query = request.scope.get("query_string") or b""
    path = raw_path.decode("latin-1") if raw_path else request.url.path
    query = raw_query.decode("latin-1")
    return f"{path}?{query}" if query else path


def _config_error(request: Request) -> JSONResponse | None:
    """Флаг и ключ проверяются до любой аутентификации: fail-closed 503."""
    settings = request.app.state.settings
    if not settings.bridge_enabled:
        return _error(503, "bridge_disabled", "Мост выключен (DELO_BRIDGE_ENABLED=0).")
    key = settings.bridge_signing_key.encode("utf-8")
    if len(key) < KEY_MIN_BYTES:
        return _error(
            503,
            "bridge_key_unavailable",
            "Ключ подписи моста не настроен или короче 32 байт.",
        )
    return None


def _encoding_error(request: Request) -> JSONResponse | None:
    if (request.headers.get("content-encoding") or "").strip():
        return _error(415, "bridge_encoding_unsupported", "Content-Encoding не поддерживается.")
    return None


def _session_claims(key: bytes, token: str) -> tuple[dict | None, JSONResponse | None]:
    """Проверить подпись и поля X-Bridge-Session. Роль проверяется отдельно (403)."""
    if not token:
        return None, _error(401, "bridge_session_required", "Нужен X-Bridge-Session.")
    if len(token) > TOKEN_MAX:
        return None, _error(401, "bridge_session_invalid", "X-Bridge-Session слишком длинный.")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1" or not parts[1] or not parts[2]:
        return None, _error(401, "bridge_session_invalid", "Неверный формат X-Bridge-Session.")
    payload_b64, sig_b64 = parts[1], parts[2]
    if _B64URL_RE.fullmatch(payload_b64) is None or _B64URL_RE.fullmatch(sig_b64) is None:
        return None, _error(401, "bridge_session_invalid", "X-Bridge-Session не base64url.")
    expected = _b64url_encode(
        hmac.new(key, SESSION_DOMAIN + payload_b64.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(expected, sig_b64):
        return None, _error(401, "bridge_session_invalid", "Неверная подпись сессии.")
    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, _error(401, "bridge_session_invalid", "Полезная нагрузка сессии не JSON.")
    if not isinstance(payload, dict):
        return None, _error(401, "bridge_session_invalid", "Полезная нагрузка сессии — не объект.")
    sub = payload.get("sub")
    role = payload.get("role")
    iat = payload.get("iat")
    exp = payload.get("exp")
    jti = payload.get("jti")
    if not isinstance(sub, str) or not 1 <= len(sub) <= 128:
        return None, _error(401, "bridge_session_invalid", "В сессии нет корректного sub.")
    if not isinstance(role, str) or not role:
        return None, _error(401, "bridge_session_invalid", "В сессии нет роли.")
    if type(iat) is not int or type(exp) is not int:
        return None, _error(401, "bridge_session_invalid", "iat/exp должны быть целыми.")
    if exp <= iat or exp - iat > SESSION_TTL_MAX:
        return None, _error(401, "bridge_session_invalid", "Срок жизни сессии больше 300 секунд.")
    if not isinstance(jti, str) or not 16 <= len(jti) <= 128:
        return None, _error(401, "bridge_session_invalid", "jti должен быть не короче 16 символов.")
    moment = int(time.time())
    if moment < iat - CLOCK_SKEW_MAX:
        return None, _error(401, "bridge_session_invalid", "Сессия ещё не действует.")
    if moment > exp + CLOCK_SKEW_MAX:
        return None, _error(401, "bridge_session_invalid", "Сессия истекла.")
    return {"sub": sub, "role": role, "iat": iat, "exp": exp, "jti": jti}, None


def _verify_request(
    request: Request, key: bytes, token: str, idempotency_key: str, raw: bytes
) -> JSONResponse | None:
    timestamp_raw = request.headers.get("x-bridge-timestamp", "")
    if _TIMESTAMP_RE.fullmatch(timestamp_raw) is None:
        return _error(401, "bridge_timestamp_invalid", "Нужен X-Bridge-Timestamp (unix, секунды).")
    timestamp = int(timestamp_raw)
    if abs(int(time.time()) - timestamp) > CLOCK_SKEW_MAX:
        return _error(401, "bridge_timestamp_invalid", "X-Bridge-Timestamp вне окна ±30 секунд.")
    header = request.headers.get("x-bridge-signature-256", "")
    if not header.startswith(_SHA256_PREFIX):
        return _error(401, "bridge_signature_invalid", "Нужен X-Bridge-Signature-256.")
    given = header[len(_SHA256_PREFIX) :]
    if _HEX64_RE.fullmatch(given) is None:
        return _error(401, "bridge_signature_invalid", "Подпись запроса не в формате sha256=<hex>.")
    body_hex = hashlib.sha256(raw).hexdigest()
    message = (
        f"{REQUEST_DOMAIN}{timestamp_raw}\n{request.method.upper()}\n"
        f"{_path_with_query(request)}\n{idempotency_key}\n{token}\n{body_hex}"
    )
    expected = hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, given):
        return _error(401, "bridge_signature_invalid", "Неверная подпись запроса.")
    return None


def _authenticate(
    request: Request, raw: bytes, idempotency_key: str = ""
) -> tuple[dict | None, JSONResponse | None]:
    """Порядок: сессия → роль → timestamp → подпись запроса."""
    key = request.app.state.settings.bridge_signing_key.encode("utf-8")
    token = request.headers.get("x-bridge-session", "")
    claims, error = _session_claims(key, token)
    if error is not None:
        return None, error
    if claims is None:
        return None, _error(401, "bridge_session_invalid", "Контекст сессии не проверен.")
    if claims["role"] not in HUMAN_ROLES:
        return None, _error(
            403,
            "bridge_role_forbidden",
            "Мост доступен только роли admin или dispatcher.",
        )
    error = _verify_request(request, key, token, idempotency_key, raw)
    if error is not None:
        return None, error
    return claims, None


def _valid_idempotency_key(value: str) -> bool:
    return (
        IDEM_MIN <= len(value) <= IDEM_MAX
        and all(33 <= ord(ch) <= 126 for ch in value)
    )


def _summary_rows(conn, carrier_rows: list[dict]) -> list[dict]:
    """Нечувствительная сводка: без телефонов, паспортов, ВУ, СТС, ИНН, email и файлов."""
    out: list[dict] = []
    for carrier in carrier_rows:
        carrier_id = int(carrier["id"])
        drivers = [
            dict(row)
            for row in conn.execute(
                """SELECT id, name, phone, carrier_id, consent, consent_status, user_is_carrier
                   FROM drivers WHERE carrier_id = ? ORDER BY id""",
                (carrier_id,),
            ).fetchall()
        ]
        self_driven = any(bool(driver.get("user_is_carrier")) for driver in drivers)
        items = conn.execute(
            """SELECT required, status FROM checklist_items
               WHERE (owner_type = 'carrier' AND owner_id = ?)
                  OR (owner_type = 'vehicle' AND owner_id IN
                      (SELECT id FROM vehicles WHERE carrier_id = ?))
                  OR (owner_type = 'driver' AND owner_id IN
                      (SELECT id FROM drivers WHERE carrier_id = ?))""",
            (carrier_id, carrier_id, carrier_id),
        ).fetchall()
        required = [row for row in items if row["required"] == REQUIRED_YES]
        total = len(required)
        ready = sum(1 for row in required if row["status"] == "green")
        if total == 0:
            light = "none"
        elif ready == total:
            light = "green"
        elif any(row["status"] == "rejected" for row in required):
            light = "red"
        else:
            light = "yellow"
        out.append(
            {
                "carrier_id": carrier_id,
                # Сырое ФИО/ПДн физлица наружу не уходит: только allowlist-название
                # компании либо псевдоним «Перевозчик #<id>».
                "display_name": _carrier_display_name(carrier.get("name"), carrier_id),
                "role": "carrier_driver" if self_driven else "carrier",
                "self_driven": self_driven,
                "has_max_link": bool((carrier.get("max_contact") or "").strip()),
                "c1": {"ready": ready, "total": total, "traffic_light": light},
                "drivers": [
                    {
                        "driver_id": int(driver["id"]),
                        # ФИО водителя — ПДн физлица: наружу ВСЕГДА только псевдоним.
                        "display_name": f"Водитель #{int(driver['id'])}",
                        # MAX-привязка выпускается по телефону; наружу отдаём только признак.
                        "has_max_link": bool((driver.get("phone") or "").strip()),
                        "consent_ok": bool(driver_has_pd_consent(conn, carrier, driver)),
                    }
                    for driver in drivers
                ],
            }
        )
    return out


def _carrier_row(conn, carrier_id: int) -> dict | None:
    """Только поля, нужные мосту: без ИНН, телефонов, email и прочих ПДн."""
    row = conn.execute(
        """SELECT id, name, max_contact, is_training, pd_consent, pd_consent_status
           FROM carriers WHERE id = ?""",
        (carrier_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _ids_from_query(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    parts = raw.split(",")
    if not parts or len(parts) > IDS_MAX:
        return None
    ids: list[int] = []
    for part in parts:
        if _CARRIER_ID_RE.fullmatch(part) is None:
            return None
        value = int(part)
        if value not in ids:
            ids.append(value)
    return ids or None


def _int_param(raw: str | None, default: int, minimum: int, maximum: int) -> int | None:
    if raw in (None, ""):
        return default
    if re.fullmatch(r"[0-9]{1,10}", raw, re.ASCII) is None:
        return None
    value = int(raw)
    if value < minimum or value > maximum:
        return None
    return value


@router.get("/api/bridge/v1/carriers/{carrier_id}/summary")
async def carrier_summary(request: Request, carrier_id: int):
    error = _config_error(request) or _encoding_error(request)
    if error is not None:
        return error
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return _error(413, "payload_too_large", "Тело запроса больше 12 МБ.")
    _claims, error = _authenticate(request, raw)
    if error is not None:
        return error
    conn = request.app.state.db.conn
    with request.app.state.db.lock:
        carrier = _carrier_row(conn, carrier_id)
        if carrier is None:
            return _error(404, "carrier_not_found", "Перевозчик не найден.")
        return _summary_rows(conn, [carrier])[0]


@router.get("/api/bridge/v1/carriers/summaries")
async def carrier_summaries(request: Request, ids: str | None = None):
    error = _config_error(request) or _encoding_error(request)
    if error is not None:
        return error
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return _error(413, "payload_too_large", "Тело запроса больше 12 МБ.")
    _claims, error = _authenticate(request, raw)
    if error is not None:
        return error
    wanted = _ids_from_query(ids)
    if wanted is None:
        return _error(422, "invalid_ids", "ids — до 50 положительных целых через запятую.")
    conn = request.app.state.db.conn
    with request.app.state.db.lock:
        rows = []
        for carrier_id in wanted:
            carrier = _carrier_row(conn, carrier_id)
            if carrier is not None:
                rows.append(carrier)
        return {"summaries": _summary_rows(conn, rows)}


@router.get("/api/bridge/v1/carriers/list")
async def carrier_list(request: Request, limit: str | None = None, offset: str | None = None):
    error = _config_error(request) or _encoding_error(request)
    if error is not None:
        return error
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return _error(413, "payload_too_large", "Тело запроса больше 12 МБ.")
    _claims, error = _authenticate(request, raw)
    if error is not None:
        return error
    limit_value = _int_param(limit, 50, 1, IDS_MAX)
    offset_value = _int_param(offset, 0, 0, 10_000_000)
    if limit_value is None or offset_value is None:
        return _error(422, "invalid_pagination", "limit — 1..50, offset — неотрицательное целое.")
    conn = request.app.state.db.conn
    with request.app.state.db.lock:
        total = conn.execute("SELECT COUNT(*) AS n FROM carriers").fetchone()["n"]
        rows = conn.execute(
            "SELECT * FROM carriers ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (limit_value, offset_value),
        ).fetchall()
        return {
            "carriers": _summary_rows(conn, [dict(row) for row in rows]),
            "limit": limit_value,
            "offset": offset_value,
            "total": total,
        }


def _draft_error(payload: dict) -> tuple[dict | None, JSONResponse | None]:
    unknown = sorted(set(payload) - DRAFT_FIELDS)
    if unknown:
        return None, _error(
            422,
            "field_not_allowed",
            "Поля вне allowlist моста запрещены (в том числе ПДн и статусы).",
        )
    display_name = payload.get("display_name")
    if not isinstance(display_name, str) or not 1 <= len(display_name.strip()) <= 300:
        return None, _error(422, "invalid_display_name", "display_name — строка 1..300.")
    display_name = display_name.strip()
    if any(ord(ch) < 32 for ch in display_name):
        return None, _error(422, "invalid_display_name", "display_name содержит управляющие символы.")
    if not _is_safe_carrier_name(display_name):
        return None, _error(
            422,
            "pdn_forbidden",
            "display_name должен быть безопасным названием (ООО/АО/ПАО/ЗАО/ТК/Перевозчик/"
            "Учебн) без ПДн и реквизитов.",
        )
    role = payload.get("role")
    if not isinstance(role, str) or role not in DRAFT_ROLES:
        return None, _error(422, "invalid_role", "role — carrier, driver или carrier_driver.")
    self_driven = payload.get("self_driven", False)
    if type(self_driven) is not bool:
        return None, _error(422, "invalid_self_driven", "self_driven — только bool.")
    is_training = payload.get("is_training", True)
    if type(is_training) is not bool:
        return None, _error(422, "invalid_is_training", "is_training — только bool.")
    carrier_id = payload.get("carrier_id")
    if carrier_id is not None and (type(carrier_id) is not int or carrier_id <= 0):
        return None, _error(422, "invalid_carrier_id", "carrier_id — положительное целое.")
    driver_name = payload.get("driver_display_name")
    if driver_name is not None:
        if not isinstance(driver_name, str) or not 1 <= len(driver_name.strip()) <= 200:
            return None, _error(422, "invalid_driver_display_name", "driver_display_name — строка 1..200.")
        driver_name = driver_name.strip()
        if any(ord(ch) < 32 for ch in driver_name):
            return None, _error(
                422, "invalid_driver_display_name", "driver_display_name содержит управляющие символы."
            )
        if not _is_safe_driver_name(driver_name):
            return None, _error(
                422,
                "pdn_forbidden",
                "driver_display_name должен быть безопасным алиасом (Водитель/Учебн) "
                "без ПДн и реквизитов.",
            )
    if role == "driver" and carrier_id is None:
        return None, _error(422, "carrier_id_required", "Роль driver требует carrier_id.")
    if role == "carrier" and self_driven:
        return None, _error(422, "invalid_combination", "role=carrier несовместим с self_driven=true.")
    # Наёмный водитель (role=driver или carrier_driver при self_driven=false)
    # без имени упал бы на NOT NULL в drivers.name: требуем непустое имя заранее.
    if role in {"driver", "carrier_driver"} and self_driven is False and driver_name is None:
        return None, _error(
            422,
            "driver_display_name_required",
            "Для наёмного водителя нужен непустой driver_display_name.",
        )
    return {
        "display_name": display_name,
        "role": role,
        "self_driven": self_driven,
        "carrier_id": carrier_id,
        "driver_display_name": driver_name if isinstance(driver_name, str) else None,
        "is_training": is_training,
    }, None


def _create_draft(conn, values: dict, moment: str) -> tuple[int, int | None]:
    """Создать/привязать черновик. Только draft/received: статусы C1 не двигаются."""
    carrier_id = values["carrier_id"]
    role = values["role"]
    self_driven = values["self_driven"]
    changed = False
    if carrier_id is None:
        cur = conn.execute(
            """INSERT INTO carriers (
                   name, kind, inn, ogrn, phone, email, max_contact, tg_contact, wa_contact,
                   note, owner_login, is_training, created_at, updated_at
               ) VALUES (?, '', '', '', '', '', '', '', '', '', '', ?, ?, ?)""",
            (values["display_name"], 1 if values["is_training"] else 0, moment, moment),
        )
        carrier_id = int(cur.lastrowid)
        changed = True
    driver_id: int | None = None
    if role in {"driver", "carrier_driver"}:
        if self_driven:
            existing = conn.execute(
                "SELECT id FROM drivers WHERE carrier_id = ? AND user_is_carrier = 1 ORDER BY id LIMIT 1",
                (carrier_id,),
            ).fetchone()
            if existing is not None:
                # Один субъект «сам за рулём»: повторная команда не плодит второго водителя.
                driver_id = int(existing["id"])
            else:
                cur = conn.execute(
                    """INSERT INTO drivers (
                           carrier_id, name, consent, consent_at, consent_status,
                           user_is_carrier, created_at, updated_at
                       ) VALUES (?, ?, 0, '', 'none', 1, ?, ?)""",
                    (carrier_id, values["driver_display_name"] or values["display_name"], moment, moment),
                )
                driver_id = int(cur.lastrowid)
                changed = True
        else:
            cur = conn.execute(
                """INSERT INTO drivers (
                       carrier_id, name, consent, consent_at, consent_status,
                       user_is_carrier, created_at, updated_at
                   ) VALUES (?, ?, 0, '', 'none', 0, ?, ?)""",
                (carrier_id, values["driver_display_name"], moment, moment),
            )
            driver_id = int(cur.lastrowid)
            changed = True
    if changed:
        conn.execute("UPDATE carriers SET updated_at = ? WHERE id = ?", (moment, carrier_id))
        after_fleet_change(conn, carrier_id, moment)
    return carrier_id, driver_id


def _draft_response(conn, carrier_id: int, driver_id: int | None, values: dict, replay: bool) -> dict:
    carrier = _carrier_row(conn, carrier_id)
    summary = _summary_rows(conn, [carrier])[0]
    return {
        "ok": True,
        "idempotent_replay": replay,
        "draft": {
            "carrier_id": carrier_id,
            "driver_id": driver_id,
            "role": values["role"],
            "self_driven": values["self_driven"],
            "status": "draft",
            # Для существующей карточки признак берём из БД, а не из запроса.
            "is_training": bool(carrier.get("is_training")),
        },
        "summary": summary,
    }


@router.post("/api/bridge/v1/carriers/draft")
async def carrier_draft(request: Request):
    error = _config_error(request) or _encoding_error(request)
    if error is not None:
        return error
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return _error(413, "payload_too_large", "Тело запроса больше 12 МБ.")
    idempotency_key = request.headers.get("idempotency-key", "")
    claims, error = _authenticate(request, raw, idempotency_key)
    if error is not None:
        return error
    if claims is None:
        return _error(401, "bridge_session_invalid", "Контекст сессии не проверен.")
    if not _valid_idempotency_key(idempotency_key):
        return _error(
            422,
            "invalid_idempotency_key",
            "Нужен Idempotency-Key: 8–128 печатных ASCII-символов без пробелов.",
        )
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError, RecursionError):
        return _error(422, "invalid_json", "Тело запроса — битый JSON.")
    if not isinstance(payload, dict):
        return _error(422, "invalid_json", "Тело запроса должно быть JSON-объектом.")
    values, error = _draft_error(payload)
    if error is not None:
        return error
    if values is None:
        return _error(422, "invalid_json", "Тело черновика не разобрано.")
    moment = now_iso()
    request_hash = hashlib.sha256(
        b"delo-bridge-draft-v1\n"
        + claims["sub"].encode("utf-8")
        + b"\n"
        + _path_with_query(request).encode("latin-1")
        + b"\n"
        + idempotency_key.encode("ascii")
        + b"\n"
        + raw
    ).hexdigest()
    db = request.app.state.db
    with db.tx() as conn:
        previous = conn.execute(
            "SELECT request_hash, response_json, status_code FROM bridge_idempotency WHERE key = ?",
            (idempotency_key,),
        ).fetchone()
        if previous is not None:
            if not hmac.compare_digest(previous["request_hash"], request_hash):
                return _error(
                    409,
                    "idempotency_conflict",
                    "Idempotency-Key уже использован с другим телом запроса.",
                )
            saved = json.loads(previous["response_json"])
            saved["idempotent_replay"] = True
            conn.execute(
                """INSERT INTO bridge_audit (
                       sub, role, action, idempotency_key, carrier_id, driver_id, replay, created_at
                   ) VALUES (?, ?, 'carriers/draft', ?, ?, ?, 1, ?)""",
                (
                    claims["sub"],
                    claims["role"],
                    idempotency_key,
                    saved.get("draft", {}).get("carrier_id"),
                    saved.get("draft", {}).get("driver_id"),
                    moment,
                ),
            )
            return JSONResponse(saved, status_code=previous["status_code"] or 200)
        existing = values["carrier_id"]
        if existing is not None and _carrier_row(conn, existing) is None:
            return _error(404, "carrier_not_found", "Перевозчик не найден.")
        carrier_id, driver_id = _create_draft(conn, values, moment)
        response = _draft_response(conn, carrier_id, driver_id, values, replay=False)
        conn.execute(
            """INSERT INTO bridge_idempotency (
                   key, request_hash, response_json, status_code, sub, created_at
               ) VALUES (?, ?, ?, 200, ?, ?)""",
            (
                idempotency_key,
                request_hash,
                json.dumps(response, ensure_ascii=False),
                claims["sub"],
                moment,
            ),
        )
        conn.execute(
            """INSERT INTO bridge_audit (
                   sub, role, action, idempotency_key, carrier_id, driver_id, replay, created_at
               ) VALUES (?, ?, 'carriers/draft', ?, ?, ?, 0, ?)""",
            (claims["sub"], claims["role"], idempotency_key, carrier_id, driver_id, moment),
        )
    return JSONResponse(response, status_code=200)


# --- W4 N4-1 / N4-2c: отправка заказа и квитанция доставки -------------------
# Те же подпись сессии/запроса и лимиты тела, что у N3-5 выше. Импорт в конце:
# app/bridge_send.py берёт проверку подписи отсюда лениво, чтобы не было цикла.
from app.bridge_send import router as bridge_send_router  # noqa: E402

router.include_router(bridge_send_router)

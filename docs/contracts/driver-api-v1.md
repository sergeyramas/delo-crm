# Контракт `/s/driver/*` — driver-api-v1

**Статус:** W2 (N2-2) — контракт и заглушки за фиче-флагами. Реальная запись — W3 (N3-2).
**Владелец данных:** `delo-crm` (System of Record). **Нейтрален** к 8а (Grok-бот) и 8б (скрипты / `max/gateway.py`): вызывающая сторона не важна, важны запрос и ответ.
**Секретов, IP, хостов и реальных ПДн в документе нет.** Примеры — только учебные значения (`max_user_id >= 900000000000`, «Тестов Тест Тестович», `+7 900 000-00-00`).

---

## 1. Назначение и границы

`delo-crm` — единственный источник правды для:

- перевозчиков (`carrier_id`) и водителей (`driver_id`, включая связку `self_driven`);
- транспортных средств и статуса допуска;
- чек-листа документов C1 (`received` / `review` / `green` / `rejected`, отметка «кода ATI нет»);
- индивидуальных согласий на обработку ПДн **строго по каждому физлицу отдельно** (включая `needs_reconfirm`);
- файлов и реквизитов ПДн (паспорт, ВУ, СТС, согласия).

Контракт `ramos ↔ delo-crm` — read-проекция и одна узкая идемпотентная команда черновика (ADR-E §2.2). Двусторонняя синхронизация справочников, зеркалирование таблиц и двойная запись запрещены.

**ПДн в другие контуры не уходят.** Сканы и реквизиты паспорта/ВУ не копируются в `ramos`, не публикуются в ленте «Связь» и не передаются вызывающей стороне.

---

## 2. Фиче-флаги

| Переменная окружения | По умолчанию | Поведение при `0` |
|---|---|---|
| `DRIVER_API_V1_ENABLED` | `0` (выключен) | Все `/s/driver/*` после проверки `X-Inbound-Secret` отвечают `503` `driver_api_disabled`. |
| `DRIVER_API_LIVE_USERS_ENABLED` | `0` | `max_user_id < 900000000000` отклоняются `403` `live_user_blocked`. |
| `PD_CONSENT_BLANK_APPROVED` | `0` | Реальные паспорта/ВУ запрещены; на учебной карточке допустим только встроенный учебный шаблон `TRAINING_PNG`. |

Флаги `DRIVER_API_V1_ENABLED` и `DRIVER_API_LIVE_USERS_ENABLED` читаются при старте приложения и включаются **только точным значением `"1"`** (без `strip()` и любой нормализации: `" 1 "`, `"1 "`, `" 1"`, `true`, `yes`, `on`, `2`, `01`, пустая строка и любые другие значения выключают флаг — контракт с ручными статусами и ПДн нельзя включить опечаткой в окружении).

---

## 3. Общие правила

- **Транспорт:** HTTP + JSON, `Content-Type: application/json`.
- **Аутентификация:** заголовок `X-Inbound-Secret` (сервисный секрет `/s/*`). Секрет в query и в теле не принимается. Секрет не заменяет вход человека: человеческие действия (`green`, `rejected`, «кода ATI нет») идут только через `/api/*` с Basic-сессией и (для действий от лица сотрудника) подписанным контекстом диспетчера (§4.3).
- **Секрет на сервере пустой или короче 16 байт:** любой `/s/driver/*` отвечает `401` `unauthorized` — как при отсутствующем или неверном заголовке. `503` в этом случае запрещён: до аутентификации нельзя раскрывать состояние конфигурации и имя флага. Старые `/s/*` сохраняют прежнее поведение (`503` «Шлюз не настроен»).
- **Идемпотентность:** все `POST` требуют `Idempotency-Key` — 8–128 печатных ASCII-символов без пробелов. Повтор с тем же ключом и тем же телом возвращает прежний результат; тот же ключ с другим телом — `409`.
- **Ограничение тела:** не более 12 МБ; больше — `413` `payload_too_large`.
- **Порядок проверок (строго):**
  1. `X-Inbound-Secret` (включая проверку, что серверный секрет настроен) — нет/неверный/серверный секрет пуст или короткий → `401` `unauthorized`; секрет без прав человека на человеческом маршруте → `403`.
  2. `DRIVER_API_V1_ENABLED` — выключен → `503`.
  3. Тело и JSON — пустое тело, битый JSON, не объект → `422` `invalid_json`.
  4. `max_user_id` — не строго целое `> 0` → `422` `invalid_max_user_id` (в `GET` — только query-строка из 1–19 десятичных цифр без знака и пробелов; в `POST` — только JSON-`int`, не `bool`/`str`/`float`).
  5. Live gate — `< 900000000000` при выключенном флаге → `403` `live_user_blocked`.
  6. BLOCKER 1 — `status` ∈ {`green`, `rejected`} → `403` `manual_status_forbidden`; ключ `ati_absent` → `403` `ati_absent_forbidden`.
  7. `apply_to_driver` — любой ключ, любое значение → `422` `apply_to_driver_forbidden`.
  8. `Idempotency-Key` — невалидный → `422` `invalid_idempotency_key`.
  9. Бизнес-гейты W3 (`B03`, `self_driven`, `invite_id`) — `409`.
  10. Заглушка W2 — `501` `not_implemented_w3`.
- **Формат ошибки (единый для всех 5 маршрутов):** `{"ok": false, "error": "<код>", "message": "<текст для человека>"}`.
- **Формат успеха:** `{"ok": true, "contract": "driver-api-v1", ...}`.
- **Заглушка W2:** валидный запрос при включённом флаге возвращает `501` `{"ok": false, "error": "not_implemented_w3", "message": "Контракт /s/driver/* будет реализован в Волне W3 (N3-2).", "contract": "driver-api-v1", "stub": true}`.

### 3.1. Инварианты (BLOCKER 1 — возврат запрещён)

`/s/driver/*` **никогда**:

- не ставит `green` и `rejected`;
- не ставит и не снимает отметку «кода ATI нет» (`ati_absent`);
- не отдаёт реквизиты паспорта/ВУ (серия, номер, кем выдан, дата);
- не отдаёт URL/пути/содержимое сканов ПДн;
- не принимает растиражированное согласие (`apply_to_driver`).

Нарушение любого пункта — дефект уровня BLOCKER, а не пожелание. Проверки 6–7 выполняются на **всех** `POST`-маршрутах до любых бизнес-гейтов и до `501`; при конфликте `manual_status_forbidden` важнее `apply_to_driver_forbidden`.

---

## 4. Эндпоинты

### 4.1. `GET /s/driver/health`

Готовность контракта без утечки секретов.

**Запрос:** заголовок `X-Inbound-Secret`. Тело и query не нужны.

**Ответ `200`:**

```json
{
  "ok": true,
  "contract": "driver-api-v1",
  "enabled": true,
  "live_users_enabled": false,
  "pd_consent_blank_approved": false,
  "stub": true
}
```

**Ошибки:** `401` `unauthorized` — нет/неверный секрет, серверный секрет пуст или короче 16 байт; `503` `driver_api_disabled` — контракт выключен.

---

### 4.2. `GET /s/driver/status?max_user_id=900000000001`

Сводка допуска C1 для привязки MAX-пользователя. Только коды документов и агрегаты, без ПДн.

**Query:** `max_user_id` — обязательно. Строго `^[1-9][0-9]{0,18}$`: десятичные цифры, 1–19 знаков, без знака, пробелов, дробной части и ведущих нулей. Всё остальное (`abc`, `-5`, `0`, `1.5`, ` 12`, 20+ цифр, отсутствие параметра) → `422` `invalid_max_user_id`, никогда `500`.

**Ответ `200` (W3; в W2 — `501`):**

```json
{
  "ok": true,
  "contract": "driver-api-v1",
  "max_user_id": 900000000001,
  "carrier_id": 10,
  "driver_id": 20,
  "self_driven": false,
  "checklist": {"green": 3, "total": 7},
  "consent_status": "active",
  "documents": ["V-PASSPORT", "V-RIGHT", "V-STS"],
  "ati_absent": false
}
```

- `checklist` — «X из N»: только обязательные пункты C1 со статусом `green`.
- `consent_status`: `absent` | `active` | `needs_reconfirm`.
- `documents` — коды пунктов C1 без имён файлов, путей и реквизитов.
- `ati_absent` — только чтение агрегата; выставление через этот контракт запрещено.

**Ошибки:** `401` `unauthorized`; `403` `live_user_blocked`; `422` `invalid_max_user_id`; `503` `driver_api_disabled`.

---

### 4.3. `POST /s/driver/bind`

Идемпотентная привязка `max_user_id` к карточке перевозчика/водителя. Создаёт только черновик (`draft` / `received`), ПДн не передаются.

**Заголовки:** `X-Inbound-Secret`, `Idempotency-Key` (обязателен); при **любом** вызове команды A2 от лица сотрудника — ещё `X-Dispatcher-Context` (см. §4.3.1).

**Тело:**

```json
{
  "max_user_id": 900000000001,
  "invite_id": "inv-test-0001",
  "role": "driver",
  "carrier_id": 10,
  "driver_id": 20,
  "self_driven": false
}
```

| Поле | Тип | Обязательно | Правила |
|---|---|---|---|
| `max_user_id` | int | да | `> 0`, только JSON-`int` (не `bool`/`str`/`float`) |
| `invite_id` | string | да | 1–128 символов, выдаётся `ramos` |
| `role` | string | да | `driver` \| `carrier` \| `carrier_driver` |
| `carrier_id` | int | нет | `> 0`, если передан |
| `driver_id` | int | нет | `> 0`, если передан |
| `self_driven` | bool | нет | `true` — перевозчик сам за рулём; один субъект, без дубля |

**Запрещено:** `apply_to_driver` в любом виде → `422` `apply_to_driver_forbidden`; `status` ∈ {`green`, `rejected`} → `403` `manual_status_forbidden`; ключ `ati_absent` → `403` `ati_absent_forbidden`.

#### 4.3.1. Действие от лица сотрудника (ADR-E §2.2)

Мост `ramos → delo-crm` (A2) действует **от лица сотрудника**, а не анонимного сервиса. Сервисный секрет `/s/*` подтверждает только контур и не подтверждает человека, поэтому по ADR-E §2.2 подписанный контекст живой человеческой сессии диспетчера обязателен для **любого** вызова команды A2 от лица сотрудника: и при создании новой карточки, и при привязке **уже существующей** карточки со стороны `ramos`. Сужения до одной только новой карточки нет.

- заголовок `X-Dispatcher-Context` — короткоживущий токен (HMAC или JWT), подписанный сервисом входа `delo-crm`;
- обязательные поля токена: `login`, `role`, `exp` (дополнительно допускается `sid`);
- токен проверяется по подписи, сроку `exp` и роли: только `admin` / `dispatcher`;
- отсутствие контекста → `401` `dispatcher_context_required`; неверная подпись, истёкший `exp` или недостаточная роль → `403` `dispatcher_context_invalid` / `dispatcher_context_role_denied`.

Сервисный секрет **не заменяет** контекст диспетчера: секрет без контекста не даёт права ни создавать карточку, ни привязывать существующую от лица сотрудника. Контекст не передаётся в другие контуры, не логируется и не сохраняется.

Единственное исключение — не команда сотрудника: привязка **уже существующего** водителя по **погашенному** `invite_id` выполняется по сервисному секрету, потому что приглашение уже подтверждено самим субъектом ПДн в `ramos`. Такая привязка строго следует подтверждённому `invite_id` и **не создаёт новых прав допуска**: не меняет роль, не выдаёт доступ к чужим карточкам и не открывает ПДн. Повторное использование погашенного приглашения для другой карточки → `409` `invite_already_used`.

В W2 контекст диспетчера не проверяется: запрос доходит до заглушки `501` и ничего не записывает. Обязательная проверка `X-Dispatcher-Context` на всех командах A2 — W3 (N3-2).

**Ответ `200` (W3):**

```json
{
  "ok": true,
  "contract": "driver-api-v1",
  "binding": {
    "max_user_id": 900000000001,
    "carrier_id": 10,
    "driver_id": 20,
    "self_driven": false
  },
  "idempotent_replay": false
}
```

**Ошибки:** `401` `unauthorized` / `dispatcher_context_required`; `403` `live_user_blocked` / `manual_status_forbidden` / `ati_absent_forbidden` / `dispatcher_context_invalid` / `dispatcher_context_role_denied`; `409` `invite_expired` / `invite_already_used` / `self_driven_conflict` / `idempotency_conflict`; `422` `invalid_json` / `invalid_max_user_id` / `invalid_invite_id` / `invalid_role` / `apply_to_driver_forbidden` / `invalid_idempotency_key`; `503` `driver_api_disabled`.

---

### 4.4. `POST /s/driver/consent`

Фиксация **личного** согласия субъекта на обработку ПДн. Согласие одного водителя не открывает документы другого и перевозчика.

**Заголовки:** `X-Inbound-Secret`, `Idempotency-Key` (обязателен).

**Тело:**

```json
{
  "max_user_id": 900000000001,
  "driver_id": 20,
  "consent": true,
  "blank_version": "pd-consent-v1",
  "source": "max_bot"
}
```

| Поле | Тип | Обязательно | Правила |
|---|---|---|---|
| `max_user_id` | int | да | `> 0`, только JSON-`int` |
| `driver_id` | int | да | `> 0` |
| `consent` | bool | да | только `true`; `false` — `422` |
| `blank_version` | string | да | 1–64 символа, версия утверждённого бланка |
| `source` | string | да | `max_bot` \| `web` \| `manual` |

**Запрещено:** поле `apply_to_driver` в любом виде (в том числе `false`) → `422` `apply_to_driver_forbidden`; `status` ∈ {`green`, `rejected`} → `403` `manual_status_forbidden`; ключ `ati_absent` → `403` `ati_absent_forbidden`.

**Ответ `200` (W3):**

```json
{
  "ok": true,
  "contract": "driver-api-v1",
  "driver_id": 20,
  "consent_status": "active",
  "blank_version": "pd-consent-v1",
  "recorded_at": "2026-12-02T12:00:00+03:00"
}
```

**Ошибки:** `401` `unauthorized`; `403` `live_user_blocked` / `manual_status_forbidden` / `ati_absent_forbidden`; `409` `b03_already_active` / `idempotency_conflict`; `422` `invalid_json` / `invalid_max_user_id` / `invalid_driver_id` / `consent_required` / `apply_to_driver_forbidden` / `invalid_idempotency_key`; `503` `driver_api_disabled`.

---

### 4.5. `POST /s/driver/documents`

Приём метаданных файла ПДн. Тело содержит только метаданные; содержимое файла передаётся отдельно и только после `B03`.

**Заголовки:** `X-Inbound-Secret`, `Idempotency-Key` (обязателен).

**Тело:**

```json
{
  "max_user_id": 900000000001,
  "driver_id": 20,
  "code": "V-PASSPORT",
  "filename": "training-passport.png",
  "sha256": "0000000000000000000000000000000000000000000000000000000000000000"
}
```

| Поле | Тип | Обязательно | Правила |
|---|---|---|---|
| `max_user_id` | int | да | `> 0`, только JSON-`int` |
| `driver_id` | int | да | `> 0` |
| `code` | string | да | код пункта C1 (`V-PASSPORT`, `V-RIGHT`, `V-STS`, `C-ATI`, …) |
| `filename` | string | да | 1–255 символов, без пути |
| `sha256` | string | да | 64 hex-символа |

**Гейты:**

- до `B03` (`consent_status != active`) файлы ПДн не принимаются → `409` `b03_consent_required`;
- при `PD_CONSENT_BLANK_APPROVED=0` для паспорта/ВУ допускается только встроенный учебный шаблон `TRAINING_PNG`; любой другой файл → `409` `pd_blank_not_approved`;
- поле `status` со значением `green` или `rejected` → `403` `manual_status_forbidden`;
- присутствие `ati_absent` → `403` `ati_absent_forbidden`;
- поле `apply_to_driver` в любом виде → `422` `apply_to_driver_forbidden`.

**Ответ `200` (W3):**

```json
{
  "ok": true,
  "contract": "driver-api-v1",
  "file_id": 100,
  "code": "V-PASSPORT",
  "item_status": "review",
  "sha256": "0000000000000000000000000000000000000000000000000000000000000000"
}
```

`item_status` после загрузки — только `received` или `review`, никогда `green`/`rejected`.

**Ошибки:** `401` `unauthorized`; `403` `live_user_blocked` / `manual_status_forbidden` / `ati_absent_forbidden`; `409` `b03_consent_required` / `pd_blank_not_approved` / `idempotency_conflict`; `422` `invalid_json` / `invalid_max_user_id` / `invalid_driver_id` / `invalid_code` / `invalid_filename` / `invalid_sha256` / `apply_to_driver_forbidden` / `invalid_idempotency_key`; `503` `driver_api_disabled`.

---

## 5. Матрица ошибок и ретраи

Все ошибки `/s/driver/*` — единый JSON `{"ok": false, "error": "<код>", "message": "<текст>"}` на всех 5 маршрутах.

| HTTP | `error` | Когда | Ретраить |
|---|---|---|---|
| `401` | `unauthorized` | нет/неверный `X-Inbound-Secret`; серверный секрет пуст или короче 16 байт (никогда не `503`) | нет |
| `401` | `dispatcher_context_required` | нет `X-Dispatcher-Context` при любом вызове команды A2 от лица сотрудника — создание и привязка карточки (W3) | нет |
| `403` | `live_user_blocked` | живой `max_user_id` при выключенном live-флаге | нет |
| `403` | `manual_status_forbidden` | попытка выставить `green`/`rejected` сервисом | нет |
| `403` | `ati_absent_forbidden` | попытка выставить «кода ATI нет» сервисом | нет |
| `403` | `dispatcher_context_invalid` / `dispatcher_context_role_denied` | контекст диспетчера неверен/истёк или роль ниже `admin`/`dispatcher` (W3) | нет |
| `409` | `b03_consent_required` | нет личного согласия ПДн | нет, сначала `B03` |
| `409` | `pd_blank_not_approved` | реальный паспорт/ВУ до утверждения бланка | нет |
| `409` | `invite_expired` / `invite_already_used` / `self_driven_conflict` / `idempotency_conflict` | конфликт состояния приглашения/привязки/ключа | нет, сверить состояние |
| `413` | `payload_too_large` | тело больше 12 МБ | нет, уменьшить тело |
| `422` | `invalid_json` | пустое тело, битый JSON или JSON не объект | нет, исправить тело |
| `422` | `invalid_max_user_id` | не строго целое `> 0` / не 1–19 десятичных цифр в query | нет, исправить запрос |
| `422` | `apply_to_driver_forbidden` | любое присутствие `apply_to_driver` на любом `POST` | нет |
| `422` | `invalid_idempotency_key` | нет/невалидный `Idempotency-Key` | нет |
| `422` | `invalid_*`, `consent_required` | прочие невалидные поля | нет, исправить запрос |
| `503` | `driver_api_disabled` | `DRIVER_API_V1_ENABLED` не равен точному `1` | да, с backoff |
| `501` | `not_implemented_w3` | заглушка W2 | нет, ждать W3 |

Retry-политика: `401`/`403`/`409`/`413`/`422`/`501` не ретраятся. `503` — экспоненциальный backoff (1 с → 2 с → 4 с, максимум 3 попытки, суммарно ≤ 30 с), затем в журнал вызывающей стороны.

---

## 6. JSON Schema (draft 2020-12) / OpenAPI 3.1 фрагмент

Ниже — валидный фрагмент `components`/`paths` для OpenAPI 3.1 (диалект JSON Schema 2020-12). Значения учебные; схемы не содержат секретов, хостов и реальных ПДн.

```json
{
  "openapi": "3.1.0",
  "info": {
    "title": "driver-api-v1",
    "version": "1.0.0",
    "description": "Контракт /s/driver/* (W2, заглушки за фиче-флагами)."
  },
  "servers": [{"url": "/"}],
  "components": {
    "securitySchemes": {
      "serviceSecret": {"type": "apiKey", "in": "header", "name": "X-Inbound-Secret"},
      "dispatcherContext": {"type": "apiKey", "in": "header", "name": "X-Dispatcher-Context"}
    },
    "parameters": {
      "IdempotencyKey": {
        "name": "Idempotency-Key",
        "in": "header",
        "required": true,
        "schema": {"type": "string", "minLength": 8, "maxLength": 128, "pattern": "^[\\x21-\\x7E]{8,128}$"}
      },
      "MaxUserIdQuery": {
        "name": "max_user_id",
        "in": "query",
        "required": true,
        "schema": {"type": "string", "pattern": "^[1-9][0-9]{0,18}$"}
      }
    },
    "schemas": {
      "MaxUserId": {"type": "integer", "minimum": 1, "maximum": 9999999999999999999},
      "Error": {
        "type": "object",
        "required": ["ok", "error", "message"],
        "properties": {
          "ok": {"const": false},
          "error": {
            "type": "string",
            "enum": [
              "unauthorized",
              "dispatcher_context_required",
              "driver_api_disabled",
              "live_user_blocked",
              "manual_status_forbidden",
              "ati_absent_forbidden",
              "dispatcher_context_invalid",
              "dispatcher_context_role_denied",
              "invalid_json",
              "invalid_max_user_id",
              "apply_to_driver_forbidden",
              "invalid_idempotency_key",
              "payload_too_large",
              "b03_consent_required",
              "pd_blank_not_approved",
              "invite_expired",
              "invite_already_used",
              "self_driven_conflict",
              "idempotency_conflict",
              "not_implemented_w3"
            ]
          },
          "message": {"type": "string", "minLength": 1}
        }
      },
      "StubResponse": {
        "type": "object",
        "required": ["ok", "error", "message", "contract", "stub"],
        "properties": {
          "ok": {"const": false},
          "error": {"const": "not_implemented_w3"},
          "message": {"type": "string", "minLength": 1},
          "contract": {"const": "driver-api-v1"},
          "stub": {"const": true}
        }
      },
      "Health": {
        "type": "object",
        "required": ["ok", "contract", "enabled", "live_users_enabled", "pd_consent_blank_approved", "stub"],
        "properties": {
          "ok": {"const": true},
          "contract": {"const": "driver-api-v1"},
          "enabled": {"const": true},
          "live_users_enabled": {"type": "boolean"},
          "pd_consent_blank_approved": {"type": "boolean"},
          "stub": {"const": true}
        }
      },
      "Status": {
        "type": "object",
        "required": [
          "ok",
          "contract",
          "max_user_id",
          "carrier_id",
          "driver_id",
          "self_driven",
          "checklist",
          "consent_status",
          "documents",
          "ati_absent"
        ],
        "properties": {
          "ok": {"const": true},
          "contract": {"const": "driver-api-v1"},
          "max_user_id": {"$ref": "#/components/schemas/MaxUserId"},
          "carrier_id": {"type": "integer", "minimum": 1},
          "driver_id": {"type": "integer", "minimum": 1},
          "self_driven": {"type": "boolean"},
          "checklist": {
            "type": "object",
            "required": ["green", "total"],
            "properties": {
              "green": {"type": "integer", "minimum": 0},
              "total": {"type": "integer", "minimum": 0}
            }
          },
          "consent_status": {"enum": ["absent", "active", "needs_reconfirm"]},
          "documents": {"type": "array", "items": {"type": "string"}, "uniqueItems": true},
          "ati_absent": {"type": "boolean"}
        }
      },
      "BindRequest": {
        "type": "object",
        "required": ["max_user_id", "invite_id", "role"],
        "properties": {
          "max_user_id": {"$ref": "#/components/schemas/MaxUserId"},
          "invite_id": {"type": "string", "minLength": 1, "maxLength": 128},
          "role": {"enum": ["driver", "carrier", "carrier_driver"]},
          "carrier_id": {"type": "integer", "minimum": 1},
          "driver_id": {"type": "integer", "minimum": 1},
          "self_driven": {"type": "boolean"}
        }
      },
      "BindResponse": {
        "type": "object",
        "required": ["ok", "contract", "binding", "idempotent_replay"],
        "properties": {
          "ok": {"const": true},
          "contract": {"const": "driver-api-v1"},
          "binding": {
            "type": "object",
            "required": ["max_user_id", "carrier_id", "driver_id", "self_driven"],
            "properties": {
              "max_user_id": {"$ref": "#/components/schemas/MaxUserId"},
              "carrier_id": {"type": "integer", "minimum": 1},
              "driver_id": {"type": "integer", "minimum": 1},
              "self_driven": {"type": "boolean"}
            }
          },
          "idempotent_replay": {"type": "boolean"}
        }
      },
      "ConsentRequest": {
        "type": "object",
        "required": ["max_user_id", "driver_id", "consent", "blank_version", "source"],
        "properties": {
          "max_user_id": {"$ref": "#/components/schemas/MaxUserId"},
          "driver_id": {"type": "integer", "minimum": 1},
          "consent": {"const": true},
          "blank_version": {"type": "string", "minLength": 1, "maxLength": 64},
          "source": {"enum": ["max_bot", "web", "manual"]}
        }
      },
      "ConsentResponse": {
        "type": "object",
        "required": ["ok", "contract", "driver_id", "consent_status", "blank_version", "recorded_at"],
        "properties": {
          "ok": {"const": true},
          "contract": {"const": "driver-api-v1"},
          "driver_id": {"type": "integer", "minimum": 1},
          "consent_status": {"enum": ["active", "needs_reconfirm"]},
          "blank_version": {"type": "string", "minLength": 1, "maxLength": 64},
          "recorded_at": {"type": "string", "format": "date-time"}
        }
      },
      "DocumentsRequest": {
        "type": "object",
        "required": ["max_user_id", "driver_id", "code", "filename", "sha256"],
        "properties": {
          "max_user_id": {"$ref": "#/components/schemas/MaxUserId"},
          "driver_id": {"type": "integer", "minimum": 1},
          "code": {"type": "string", "minLength": 1, "pattern": "^[A-Z0-9-]+$"},
          "filename": {"type": "string", "minLength": 1, "maxLength": 255, "pattern": "^[^/\\\\]+$"},
          "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"}
        }
      },
      "DocumentsResponse": {
        "type": "object",
        "required": ["ok", "contract", "file_id", "code", "item_status", "sha256"],
        "properties": {
          "ok": {"const": true},
          "contract": {"const": "driver-api-v1"},
          "file_id": {"type": "integer", "minimum": 1},
          "code": {"type": "string"},
          "item_status": {"enum": ["received", "review"]},
          "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"}
        }
      }
    },
    "responses": {
      "Unauthorized": {
        "description": "Нет/неверный сервисный секрет либо серверный секрет не настроен.",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
      },
      "LiveUserBlocked": {
        "description": "Живой max_user_id при выключенном live-флаге.",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
      },
      "Invalid": {
        "description": "Невалидный JSON, поле или заголовок.",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
      },
      "ForbiddenAction": {
        "description": "Запрещённое сервису действие: ручной статус, отметка ATI или apply_to_driver.",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
      },
      "Disabled": {
        "description": "Контракт выключен: DRIVER_API_V1_ENABLED не равен точному 1.",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
      },
      "Stub": {
        "description": "Заглушка W2: запрос валиден, записи нет.",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/StubResponse"}}}
      },
      "Conflict": {
        "description": "Конфликт состояния: приглашение, self_driven или Idempotency-Key.",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
      },
      "PayloadTooLarge": {
        "description": "Тело запроса больше 12 МБ.",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}
      }
    }
  },
  "paths": {
    "/s/driver/health": {
      "get": {
        "summary": "Готовность контракта",
        "security": [{"serviceSecret": []}],
        "responses": {
          "200": {
            "description": "Контракт включён.",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Health"}}}
          },
          "401": {"$ref": "#/components/responses/Unauthorized"},
          "503": {"$ref": "#/components/responses/Disabled"}
        }
      }
    },
    "/s/driver/status": {
      "get": {
        "summary": "Сводка допуска C1 по max_user_id",
        "security": [{"serviceSecret": []}],
        "parameters": [{"$ref": "#/components/parameters/MaxUserIdQuery"}],
        "responses": {
          "200": {
            "description": "Сводка (W3).",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Status"}}}
          },
          "401": {"$ref": "#/components/responses/Unauthorized"},
          "403": {"$ref": "#/components/responses/LiveUserBlocked"},
          "422": {"$ref": "#/components/responses/Invalid"},
          "503": {"$ref": "#/components/responses/Disabled"},
          "501": {"$ref": "#/components/responses/Stub"}
        }
      }
    },
    "/s/driver/bind": {
      "post": {
        "summary": "Идемпотентная привязка max_user_id к черновику карточки",
        "description": "Любой вызов команды A2 от лица сотрудника — и создание карточки, и привязка существующей — требует подписанный X-Dispatcher-Context (ADR-E §2.2). Единственное исключение: привязка существующего водителя по погашенному invite_id самим субъектом идёт по сервисному секрету без новых прав допуска.",
        "security": [{"serviceSecret": []}, {"serviceSecret": [], "dispatcherContext": []}],
        "parameters": [{"$ref": "#/components/parameters/IdempotencyKey"}],
        "requestBody": {
          "required": true,
          "content": {"application/json": {"schema": {"$ref": "#/components/schemas/BindRequest"}}}
        },
        "responses": {
          "200": {
            "description": "Черновик создан или повторён идемпотентно (W3).",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/BindResponse"}}}
          },
          "401": {"$ref": "#/components/responses/Unauthorized"},
          "403": {"$ref": "#/components/responses/ForbiddenAction"},
          "409": {"$ref": "#/components/responses/Conflict"},
          "413": {"$ref": "#/components/responses/PayloadTooLarge"},
          "422": {"$ref": "#/components/responses/Invalid"},
          "503": {"$ref": "#/components/responses/Disabled"},
          "501": {"$ref": "#/components/responses/Stub"}
        }
      }
    },
    "/s/driver/consent": {
      "post": {
        "summary": "Личное согласие субъекта на обработку ПДн",
        "security": [{"serviceSecret": []}],
        "parameters": [{"$ref": "#/components/parameters/IdempotencyKey"}],
        "requestBody": {
          "required": true,
          "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ConsentRequest"}}}
        },
        "responses": {
          "200": {
            "description": "Согласие зафиксировано (W3).",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ConsentResponse"}}}
          },
          "401": {"$ref": "#/components/responses/Unauthorized"},
          "403": {"$ref": "#/components/responses/ForbiddenAction"},
          "409": {"$ref": "#/components/responses/Conflict"},
          "413": {"$ref": "#/components/responses/PayloadTooLarge"},
          "422": {"$ref": "#/components/responses/Invalid"},
          "503": {"$ref": "#/components/responses/Disabled"},
          "501": {"$ref": "#/components/responses/Stub"}
        }
      }
    },
    "/s/driver/documents": {
      "post": {
        "summary": "Метаданные файла ПДн (без содержимого)",
        "security": [{"serviceSecret": []}],
        "parameters": [{"$ref": "#/components/parameters/IdempotencyKey"}],
        "requestBody": {
          "required": true,
          "content": {"application/json": {"schema": {"$ref": "#/components/schemas/DocumentsRequest"}}}
        },
        "responses": {
          "200": {
            "description": "Метаданные приняты, статус пункта received/review (W3).",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/DocumentsResponse"}}}
          },
          "401": {"$ref": "#/components/responses/Unauthorized"},
          "403": {"$ref": "#/components/responses/ForbiddenAction"},
          "409": {"$ref": "#/components/responses/Conflict"},
          "413": {"$ref": "#/components/responses/PayloadTooLarge"},
          "422": {"$ref": "#/components/responses/Invalid"},
          "503": {"$ref": "#/components/responses/Disabled"},
          "501": {"$ref": "#/components/responses/Stub"}
        }
      }
    }
  }
}
```

---

## 7. Совместимость 8а / 8б

- Контракт не зависит от устройства Grok-бота (8а) и скриптов/`max/gateway.py` (8б): обе стороны используют одни и те же 5 эндпоинтов, заголовки и коды ошибок.
- Вызывающая сторона не хранит копию карточки, статусов C1 или согласий и не принимает решений о допуске — только читает `status` и передаёт факты.
- `idempotency-key` генерируется вызывающей стороной (UUID либо детерминированный ключ события) и переиспользуется при ретраях.
- `green`, `rejected` и «кода ATI нет» через этот контракт не выставляются ни при каких флагах.

---

## 8. Открытые пункты W3 (N3-2)

- Реальные чтение/запись карточек, связки `self_driven`, согласий и метаданных файлов.
- Проверка `X-Dispatcher-Context` при любом вызове команды A2 от лица сотрудника — создание и привязка карточки (ADR-E §2.2).
- Проверка `invite_id` по `trip_id` и статусу рейса на стороне `ramos`.
- Загрузка содержимого файла после `B03` с проверкой `sha256` и учебного шаблона.
- Каскад при отзыве согласия (`consent_revoked_at`) — за пределами W1–W4 (ADR-E §2.4).

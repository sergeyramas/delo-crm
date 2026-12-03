# Контракт моста `ramos ↔ delo-crm` — delo-bridge-v1 (N3-5)

**Статус:** реализовано в `delo-crm` (N3-5), ADR-E §2.2. Только нечувствительная
read-проекция C1 и одна узкая идемпотентная команда черновика.
**Секретов, хостов и реальных ПДн в документе нет.** Примеры — учебные.

---

## 1. Границы

Разрешено:

- читать нечувствительную сводку перевозчика/водителей;
- идемпотентно создать/привязать **черновик** карточки перевозчика/водителя,
  включая `self_driven`.

Запрещено и не реализовано:

- `crm_sync`, зеркалирование таблиц, dual writes;
- передача ПДн: телефонов, паспортов, ВУ, СТС, ИНН, email, файлов и ссылок;
- ручные статусы C1 (`green`, `rejected`, «кода ATI нет»);
- приём сервисного секрета `/s/*` и поля `actor` в JSON.

---

## 2. Фиче-флаги

| Переменная | По умолчанию | Поведение |
|---|---|---|
| `DELO_BRIDGE_ENABLED` | `0` | Включается **только** точным значением `"1"`; иначе любой `/api/bridge/v1/*` → `503 bridge_disabled`. |
| `DELO_BRIDGE_SIGNING_KEY` | пусто | Выделенный HMAC-ключ, **≥ 32 байт**. Пустой/короткий → `503 bridge_key_unavailable` (fail-closed). Изолирован от `INBOUND_SECRET`. |

Флаг читается при старте приложения (`app/config.py`), без `strip()` и нормализации.

---

## 3. Аутентификация

Все маршруты требуют три заголовка. Basic-вход и `X-Inbound-Secret` не заменяют их.

### 3.1. `X-Bridge-Session`

```
v1.<payload_b64url>.<sig_b64url>
```

`payload` — JSON-объект:

| Поле | Тип | Правило |
|---|---|---|
| `sub` | string | идентификатор сотрудника, 1–128 символов |
| `role` | string | `admin` \| `dispatcher`; иная роль → `403 bridge_role_forbidden` |
| `iat` | int | unix-время выпуска |
| `exp` | int | `exp > iat`, `exp - iat ≤ 300` |
| `jti` | string | 16–128 символов |

Подпись:

```
sig = HMAC-SHA256(key, "delo-bridge-session-v1\n" + payload_b64url)
```

Допустимый сдвиг часов — ±30 с. Подпись, срок и поля проверяются
`hmac.compare_digest`.

### 3.2. `X-Bridge-Timestamp`

Unix-время в секундах. Окно — ±30 с (то же, что допустимый сдвиг часов сессии).

### 3.3. `X-Bridge-Signature-256`

```
sha256 = HMAC-SHA256(key,
  "delo-bridge-req-v1\n" +
  "{timestamp}\n" +
  "{METHOD}\n" +
  "{path_with_query}\n" +
  "{idempotency_key_or_empty}\n" +
  "{session_token}\n" +
  "{sha256_raw_body_hex}"
)
```

Заголовок: `X-Bridge-Signature-256: sha256=<hex>`. Для GET тело пустое,
`idempotency_key_or_empty` = `""`.

Непустой `Content-Encoding` → `415 bridge_encoding_unsupported`.

---

## 4. Read-проекция

### 4.1. `GET /api/bridge/v1/carriers/{carrier_id}/summary`

`200` — объект сводки. Несуществующий id → `404 carrier_not_found`.

### 4.2. `GET /api/bridge/v1/carriers/summaries?ids=1,2`

До 50 id через запятую. Ответ: `{"summaries": [<сводка>, ...]}`; неизвестные id
пропускаются. Ошибка разбора/больше 50 → `422 invalid_ids`.

### 4.3. `GET /api/bridge/v1/carriers/list?limit=50&offset=0`

`limit` — 1..50, `offset` ≥ 0. Ответ:
`{"carriers": [<сводка>, ...], "limit": n, "offset": n, "total": n}`.
Ошибка → `422 invalid_pagination`.

### 4.4. Сводка (строго эти поля)

```json
{
  "carrier_id": 10,
  "display_name": "ООО Учебный Перевозчик",
  "role": "carrier",
  "self_driven": false,
  "has_max_link": true,
  "c1": {"ready": 3, "total": 8, "traffic_light": "yellow"},
  "drivers": [
    {
      "driver_id": 20,
      "display_name": "Водитель #20",
      "has_max_link": true,
      "consent_ok": true
    }
  ]
}
```

- `display_name` — **zero-PDn по строгому allowlist**, а не по эвристике ФИО.
  Название перевозчика отдаётся как есть **только** если оно начинается с
  `ООО`/`АО`/`ПАО`/`ЗАО`/`ТК`/`Перевозчик`/`Учебн` и не содержит ПДн/реквизитов
  (телефонов, паспортов, ИНН/ОГРН/счетов, email, ссылок, инициалов,
  буквенно-цифровых номеров документов). Всё остальное — включая `Анна Ким`,
  ИП с ФИО и прочие имена физлиц — по умолчанию заменяется на
  `Перевозчик #<carrier_id>`.
- `drivers[].display_name` — **всегда** псевдоним `Водитель #<driver_id>`.
  Сырое имя водителя (ФИО физлица) наружу не отдаётся никогда, независимо от
  того, похоже ли оно на ФИО.
- `role`: `carrier` либо `carrier_driver` (если в карточке есть водитель-владелец).
- `self_driven`: есть водитель с `user_is_carrier = 1`.
- `has_max_link`: в карточке заполнен MAX-контакт перевозчика; у водителя —
  телефон, по которому выпускается привязка MAX. Наружу отдаётся только `bool`.
- `c1`: обязательные пункты перевозчика, его ТС и водителей.
  `traffic_light`: `green` — все `green`; `red` — есть `rejected`; `yellow` —
  иначе; `none` — обязательных пунктов нет.
- `consent_ok`: действующее индивидуальное согласие ПДн этого водителя.

Никаких других полей (телефоны, паспорт, ВУ, СТС, ИНН, email, файлы, ссылки)
в ответе нет.

---

## 5. Команда черновика

### 5.1. `POST /api/bridge/v1/carriers/draft`

Обязателен `Idempotency-Key`: 8–128 печатных ASCII без пробелов.
Иначе `422 invalid_idempotency_key`.

Allowlist полей (любое другое поле → `422 field_not_allowed`, включая
`passport`, `phone`, `inn`, `email`, `status`, `actor`):

| Поле | Тип | Правило |
|---|---|---|
| `display_name` | string | 1–300, обязательное; строгий allowlist безопасного названия (см. ниже) |
| `role` | string | `carrier` \| `driver` \| `carrier_driver` |
| `self_driven` | bool | по умолчанию `false` |
| `carrier_id` | int | > 0; привязка к существующей карточке |
| `driver_display_name` | string | 1–200; строгий allowlist алиаса водителя (см. ниже); обязателен для наёмного водителя |
| `is_training` | bool | по умолчанию `true` (безопасный черновик) |

Правила:

- `role = driver` требует `carrier_id`;
- `role = carrier` несовместим с `self_driven = true`;
- наёмный водитель (`role` = `driver` или `carrier_driver` при
  `self_driven = false`) требует непустой `driver_display_name`, иначе
  `422 driver_display_name_required` (без падения на NOT NULL);
- `display_name` и `driver_display_name` проверяются по **строгому allowlist**,
  а не по эвристике ФИО:
  - `display_name` принимается, только если начинается с
    `ООО`/`АО`/`ПАО`/`ЗАО`/`ТК`/`Перевозчик`/`Учебн` и не содержит ПДн;
  - `driver_display_name` принимается, только если начинается с
    `Водитель`/`Учебн` и не содержит ПДн;
  - ПДн/реквизиты — телефоны, паспорта, ИНН/ОГРН/счета, email, ссылки,
    инициалы, буквенно-цифровые номера документов;
  - всё остальное, включая `Анна Ким`, ИП с ФИО и любое сырое имя физлица →
    `422 pdn_forbidden`, запись не создаётся;
- `self_driven = true` создаёт **одного** водителя-владельца; повторная команда
  к тому же перевозчику переиспользует его и не плодит дубль;
- создаются только черновые сущности: пункты C1 остаются `empty`,
  `ati_absent = 0`, `green`/`rejected` не выставляются никогда;
- ПДн не принимаются и не сохраняются.

### 5.2. Ответ `200`

```json
{
  "ok": true,
  "idempotent_replay": false,
  "draft": {
    "carrier_id": 10,
    "driver_id": 20,
    "role": "carrier_driver",
    "self_driven": true,
    "status": "draft",
    "is_training": true
  },
  "summary": { "...": "та же нечувствительная сводка" }
}
```

### 5.3. Идемпотентность

Таблица `bridge_idempotency`:

- тот же `Idempotency-Key` + тот же хеш запроса → `200`, сохранённый ответ,
  `idempotent_replay: true`;
- тот же ключ + другой хеш → `409 idempotency_conflict`, новых записей нет.

Аудит (`bridge_audit`) фиксирует `sub` и `role` из проверенной сессии, а не
`actor` из тела.

---

## 6. Коды ошибок

| Код | HTTP | Когда |
|---|---|---|
| `bridge_disabled` | 503 | `DELO_BRIDGE_ENABLED != "1"` |
| `bridge_key_unavailable` | 503 | ключ пуст или < 32 байт |
| `bridge_session_required` | 401 | нет `X-Bridge-Session` |
| `bridge_session_invalid` | 401 | формат, подпись, TTL, `jti`, `sub`, `iat/exp` |
| `bridge_role_forbidden` | 403 | роль не `admin`/`dispatcher` |
| `bridge_timestamp_invalid` | 401 | нет/битый timestamp или вне ±30 с |
| `bridge_signature_invalid` | 401 | нет/битая подпись запроса |
| `bridge_encoding_unsupported` | 415 | непустой `Content-Encoding` |
| `carrier_not_found` | 404 | нет карточки |
| `invalid_ids` | 422 | `ids` пуст, битый или > 50 |
| `invalid_pagination` | 422 | `limit`/`offset` |
| `field_not_allowed` | 422 | поле вне allowlist (ПДн/статус/actor) |
| `pdn_forbidden` | 422 | `display_name`/`driver_display_name` вне строгого allowlist безопасного названия/алиаса или содержат ПДн |
| `driver_display_name_required` | 422 | наёмный водитель без непустого `driver_display_name` |
| `invalid_idempotency_key` | 422 | ключ вне 8–128 printable ASCII |
| `idempotency_conflict` | 409 | тот же ключ, другое тело |
| `invalid_json` | 422 | тело не JSON-объект |
| `invalid_*` | 422 | `display_name`, `role`, `self_driven`, `carrier_id`, `is_training` |

Единый формат ошибки: `{"ok": false, "error": "<код>", "message": "<текст>"}`.

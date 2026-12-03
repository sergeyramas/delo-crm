# Учебный чек-лист документов (C1)

Канон списка: `wiki/projects/ati-delivery-bot/delo/driver-checklist-ip-samozanyaty.md`.
ТЗ: `wiki/projects/ati-delivery-bot/2026-12-02/DOC-CHECKLIST.md`, §1 и §3.

На тестовом контуре у карточки перевозчика и водителя появляются пункты по форме (ИП / ООО / самозанятый) со статусами `empty`, `received`, `review`, `green`, `rejected`. Счётчик «X из N» считает только обязательные пункты со статусом `green`. Зелёную галочку и отклонение ставит только человек (диспетчер или Андрей). Загрузка файла переводит пункт в `received` и сразу в `review`, но не в `green`.

Паспорт (`V-PASSPORT`, `C-IP-ID`, `C-NP-ID`) нельзя перевести в `received`, `review` или `green` без флага согласия `pd_consent` / `consent`. При галочке «сам за рулём» (`user_is_carrier`) паспорт и телефон не дублируются, `V-RIGHT` не обязателен.

Пункт `C-ATI` закрывается либо ручной зелёной галочкой (код указан), либо явной отметкой «кода ATI нет». Отметка ставит `carriers.ati_absent=1` и переводит пункт в `green` с заметкой «кода ATI нет» — он входит в «X из N» как обычный зелёный. Снятие отметки сбрасывает пункт в `empty`, если он был закрыт именно этой отметкой.

## Водитель без документов

`POST /s/carriers/{id}/drivers` принимает минимум: ФИО (`name`), привязку к перевозчику и необязательный флаг `user_is_carrier`. Согласие и документы при создании не нужны: все пункты стартуют в `empty`, счётчик «0 из N». Первое создание отвечает **201**, повтор по ключу дедупа — **200** и та же карточка. Ключ: нормализованное ФИО (casefold, `ё` и `е` считаются одной буквой, края и любые пробелы → один пробел); для «сам за рулём» сначала ищется уже существующая карточка с `user_is_carrier=1` у этого перевозчика. Поля существующей карточки не меняются; исключение — повтор с `user_is_carrier`, который поднимает флаг у найденной по ФИО карточки, не перезаписывая остальные поля.

Документы досылаются тем же путём `POST /s/carriers/{id}/checklist/items/{code}/file`; после файла пункт сразу `review`. Паспорт принимается и хранится только после согласия: без него загрузка паспорта и запись непустых паспортных полей при создании/обновлении отвечают **409**, файл и поля не сохраняются.

## API

Маршруты `/s/*` требуют секрет шлюза `X-Inbound-Secret`. Секрет даёт только бота/скрипт: `green`, `rejected` и «кода ATI нет» на `/s/*` всегда **403**, даже с `kind=human` в теле и даже с верным Basic.

Зелёную галочку, отклонение и отметку «кода ATI нет» ставит только человек, вошедший в Д21 (HTTP Basic, таблица `users`, роль `dispatcher` или `admin`), через `/api/carriers/{id}/checklist*`. Единственная точка определения человека — `require_human_user(request, manual=True)` в `app/api.py`: нет входа и нет секрета — **401**; секрет без человека — **403**; роль `operator` — **403**. Запись защищена CSRF: `Content-Type: application/json`, свой Origin, без `Sec-Fetch-Site: cross-site`, совпадение `delo_csrf` и `X-CSRF-Token`. Актёр и роль берутся из аутентификации (`actor_from_user`), `parse_actor` JSON не читает; `kind`/`role`/`id` в теле игнорируются. В журнал (`reviewed_by`) пишется `users.id` вошедшего.

- `POST /s/checklists/c1-training` — создать учебные карточки (повтор не плодит дубли). Нужен флаг `C1_TRAINING_ENABLED=1` (только точное значение `1`). По умолчанию выключен, ответ **404** «Учебный сид выключен.» даже с секретом шлюза.
- `GET /s/carriers/{id}/checklist` — пункты, счётчик и флаги `pd_consent`, `ati_absent` (секрет шлюза).
- `POST /s/carriers/{id}/checklist/consent` — учебный флаг согласия.
- `POST /s/carriers/{id}/checklist/items/{code}/file` — загрузить учебный PNG/JPG/PDF (без зелёной галочки).
- `GET /s/carriers/{id}/checklist/items/{item_id}/file` — отдать файл пункта этого перевозчика; путь только из записи пункта и `fleet_files`, вне каталога `files` — **404**.
- `PATCH /s/carriers/{id}/checklist/items/{item_id}` — шлюз ставит только `received`/`review`; `green`/`rejected` — **403**.
- `POST /s/carriers/{id}/checklist/ati-absent` — всегда **403**.
- `GET /api/carriers/{id}/checklist` — карточка для вошедшего человека.
- `PATCH /api/carriers/{id}/checklist/items/{item_id}` — `{ "status": "green"|"rejected", "note": "..." }`.
- `POST /api/carriers/{id}/checklist/ati-absent` — `{ "ati_absent": true|false }`.

## Тесты

```sh
.venv/bin/pytest -q tests/test_checklist_c1.py
.venv/bin/pytest -q
```

`GET /s/carriers/{id}/checklist/items/{item_id}/file` ищет файл только по записи пункта этого перевозчика: `checklist_items.file_id` → `fleet_files.stored_name`, без пути из запроса. После `Path.resolve()` путь обязан лежать внутри `DATA_DIR/files`, иначе **404** (как и чужой пункт, пункт без файла, отсутствующая строка или файл на диске). Для картинок и PDF ответ `inline`, для остального — `attachment`; имя безопасное: код пункта и расширение из белого списка (`V-LICENSE.png`), `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`. Статусы пунктов этот маршрут не меняет.

Учебные снимки карточек: `tests/fixtures/c1-card-0-of-n.json` (после загрузки СТС, ещё без зелёных) и `tests/fixtures/c1-card-3-of-n.json` (три зелёных пункта после ручной галочки). В фикстурах только учебные ФИО и статусы, без реальных ПДн.

Этот контур не ходит в MAX, hermes, RamOS и прод.

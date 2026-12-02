# Учебный чек-лист документов (C1)

Канон списка: `wiki/projects/ati-delivery-bot/delo/driver-checklist-ip-samozanyaty.md`.
ТЗ: `wiki/projects/ati-delivery-bot/2026-12-02/DOC-CHECKLIST.md`, §1 и §3.

На тестовом контуре у карточки перевозчика и водителя появляются пункты по форме (ИП / ООО / самозанятый) со статусами `empty`, `received`, `review`, `green`, `rejected`. Счётчик «X из N» считает только обязательные пункты со статусом `green`. Зелёную галочку и отклонение ставит только человек (диспетчер или Андрей). Загрузка файла переводит пункт в `received` и сразу в `review`, но не в `green`.

Паспорт (`V-PASSPORT`, `C-IP-ID`, `C-NP-ID`) нельзя перевести в `received`, `review` или `green` без флага согласия `pd_consent` / `consent`. При галочке «сам за рулём» (`user_is_carrier`) паспорт и телефон не дублируются, `V-RIGHT` не обязателен.

Пункт `C-ATI` закрывается либо ручной зелёной галочкой (код указан), либо явной отметкой «кода ATI нет». Отметка ставит `carriers.ati_absent=1` и переводит пункт в `green` с заметкой «кода ATI нет» — он входит в «X из N» как обычный зелёный. Снятие отметки сбрасывает пункт в `empty`, если он был закрыт именно этой отметкой.

## API

Все пути требуют секрет шлюза `X-Inbound-Secret`, как остальные `/s/*`.

- `POST /s/checklists/c1-training` — создать учебные карточки (повтор не плодит дубли). Дополнительно нужен флаг окружения `C1_TRAINING_ENABLED=1` (только точное значение `1`; `true`/`yes`/`on` не включают). По умолчанию выключен. Если флаг выключен, ответ **404** «Учебный сид выключен.» — даже при верном секрете шлюза, чтобы на проде засев не прошёл.
- `GET /s/carriers/{id}/checklist` — пункты, счётчик и флаги `pd_consent`, `ati_absent`.
- `POST /s/carriers/{id}/checklist/consent` — учебный флаг согласия.
- `POST /s/carriers/{id}/checklist/ati-absent` — отметка «кода ATI нет»: `{ "ati_absent": true, "actor": { "kind": "human", "id": "test-dispatcher", "role": "dispatcher" } }`. Роль только `dispatcher` или `admin`. Бот, скрипт и flash получают **403**. `{ "ati_absent": false, "actor": ... }` снимает отметку.
- `POST /s/carriers/{id}/checklist/items/{code}/file` — загрузить учебный PNG/JPG/PDF.
- `PATCH /s/carriers/{id}/checklist/items/{item_id}` — `{ "status": "green"|"rejected", "actor": { "kind": "human", "id": "test-dispatcher", "role": "dispatcher" }, "note": "..." }`.

## Тесты

```sh
.venv/bin/pytest -q tests/test_checklist_c1.py
.venv/bin/pytest -q
```

Учебные снимки карточек: `tests/fixtures/c1-card-0-of-n.json` (после загрузки СТС, ещё без зелёных) и `tests/fixtures/c1-card-3-of-n.json` (три зелёных пункта после ручной галочки). В фикстурах только учебные ФИО и статусы, без реальных ПДн.

Этот контур не ходит в MAX, hermes, RamOS и прод.

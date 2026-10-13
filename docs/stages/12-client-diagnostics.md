# Серверная часть диагностики клиента

Развёрнуто на VPS 2026-10-04 после явного подтверждения тимлида. Обновлены
только два файла портала, создана новая резервная копия кода и Telegram SQLite.
Проверки: 11 изолированных backend-тестов на VPS, /health 200, диагностический
API без session возвращает 401 через ASGI и nginx HTTPS, новые таблицы созданы.
Портал, nginx и x-ui active; отчётное время GMT+03:00. Реальная доставка
отчёта в Telegram пока не проверялась. Повторные изменения VPS требуют нового
подтверждения; commit и публикация APK отдельно.

## Контракт

- `POST /portal/api/client/v1/diagnostics/incidents` — schema_version 1,
  incident_id 32 lowercase hex, started/created Unix milliseconds,
  app/core/Android versions, safe server_id/network/vpn_state,
  last_ping_ms, enum reason и 1–80 строго типизированных событий.
- `POST /portal/api/client/v1/diagnostics/incidents/{id}/recovery` —
  recovered_at_ms, duration_ms (nullable), observation_interrupted.
  При interrupted=true длительность должна быть null.
- Только HTTPS + Bearer device session, username выводится на сервере.
  Xray и billing entitlement не запрашиваются для диагностики.
- Лишние поля и свободный текст отклоняются; ошибки не отражают входные
  значения. Body ≤128 KiB, сформированный TXT ≤64 KiB. 6 новых отчётов
  на пользователя за час; повтор того же отчёта не расходует лимит.
- 202 + `{incident_id, status: "accepted"}` означает запись в SQLite.
  Одинаковый id/payload идемпотентен, другой payload — 409; чужой recovery — 404.
  Ошибка хранилища — безопасный 503; rate limit — 429 с Retry-After.

Новый `app/client_diagnostics.py` добавляет только две собственные таблицы в
существующую Telegram SQLite: `client_diagnostic_incidents` и
`client_diagnostic_deliveries`, плюс индекс `diagnostic_due`.
Инициализация использует CREATE IF NOT EXISTS; таблицы бота, биллинг и
device sessions не переписываются. Операции записи используют транзакции
и параметры SQL. Очередь переживает перезапуск, lease составляет 120 секунд.

Worker запускается из lifespan с существующим bot, без второго polling.
При выключенном Telegram он только очищает истёкшие записи. Retention — 14 дней
от получения сервером. Повтор Telegram: 1/5/15/60 минут с RetryAfter.
Файл отправляется всем текущим admin_chat_ids, recovery — после файла каждому
администратору. Удалённым аккаунтам и удалённым администраторам новые доставки
не выполняются. Успешные получатели не повторяются при отказе другого получателя.
Неоднозначный ответ Telegram может дать дубль; id включён в сообщения.

Все даты в TXT, имени файла, уведомлении, времени получения/отправки и recovery
явно GMT+03:00. Системный timezone сервера менять не требуется.

## Процедура повторного развёртывания — после подтверждения

1. Сделать новый согласованный backup существующей Telegram SQLite штатным
   способом. Не удалять и не перезаписывать предыдущие backup.
2. Передать `portal/app/client_diagnostics.py` и изменённый `portal/app/main.py`
   через SCP во временную директорию VPS; проверить diff с работающей версией.
3. Установить эти файлы в `/opt/family-portal/app/` с владельцем family-portal
   и правами `u=rw,go=` согласно обычной процедуре. Новых зависимостей нет.
4. С согласия тимлида перезапустить family-portal. Проверить startup, наличие
   новых таблиц/индекса и отсутствие ошибок worker. Firewall, Xray, 3X-UI,
   config.yaml и токен бота не менять.
5. С отдельного тестового аккаунта отправить один синтетический инцидент и
   recovery, проверить реальную доставку утверждённым администраторам и GMT+3.
   Не имитировать массовые сбои у семейных пользователей.
6. После проверки серверной доставки отдельно утвердить commit/публикацию APK.

Rollback: после согласования вернуть предыдущие `main.py` и состав кода портала,
перезапустить сервис; новые таблицы можно оставить — старый код их не использует.
Не удалять БД, записи старого бота или backup. До появления серверных endpoints
новая APK хранит отчёты локально и повторяет отправку с backoff.

## Локальные проверки

```powershell
$env:PYTHONPATH = (Resolve-Path .\portal).Path
python -m unittest discover -s portal/tests -v
```

Используется Python-окружение с существующим `portal/requirements.txt`.
Тесты создают временную SQLite и FakeBot; не подключаются к VPS и Telegram.
Подробности приложения: [DIAGNOSTICS.md](../../android-poc/DIAGNOSTICS.md).


## Автоматическая диагностика 0.1.0.8

Расширение описано в android-poc/DIAGNOSTICS.md: прямые/профильные DNS/TCP/TLS/HTTPS
пробы, ручной запуск, безопасные категории ошибок ядра, схема 2 и история VPS.
«Обход VPN» расположен перед последней карточкой «Логи и диагностика».
Локальная подписанная APK — 0.1.0.8/versionCode 9. Развёртывание backend, коммит
и публикация требуют отдельного согласования. Сначала backend, затем APK.
Android QA выполняется на отдельном эмуляторе; телефон пользователя не используется.


### Сервер 0.1.0.8 развёрнут — 06.10.2026

По явному подтверждению установлены client_diagnostics.py, diagnostic_health.py и
health_monitor.py с backup `/var/backups/family-vpn/diagnostics-008-20261006-002950-d2475f5c` и перезапуском портала. 16 изолированных
проверок до установки и 16 после неё прошли; /health 200, POST/GET auth 401, nginx
HTTPS auth 401. Все службы и минутный таймер активны. Прежние backup/config/units
сохранены. Подробности в app/build/distribution/0.1.0.8/SERVER_DEPLOYMENT.md.
Коммит, публикация и установка APK не выполнялись.

Read-only проверка подтвердила три снимка истории; последний за 06.10.2026
00:32:40 GMT+3, все проверки успешны (DNS 14 ms, HTTPS 50 ms).

## Сессии отправки 0.1.0.9 (локальная реализация)

Добавлены только backend client_sessions.py и client_api.py; Android использует
строгий POST /portal/api/client/v1/sessions/refresh-safe с refresh_token и
refresh_request_id (32 lowercase hex). Успешный ответ echo ID и оставшиеся TTL;
повтор исходной пары безопасен лишь пока successor текущий, не истёк и не отозван.
SQLite client_refresh_replay хранит source/request hashes и случайный seed;
токены воспроизводятся HMAC с session_secret и разделением access/refresh.
Открытых токенов в БД нет. Legacy /sessions/refresh не меняет семантику.

Новый маршрут отсутствует на backend 0.1.0.8: APK откладывает отчёты с backoff,
сохраняя pending. После обновления backend возобновит safe refresh автоматически.
Смена session_secret — отдельное эксплуатационное событие: replay с прежним
ключом не восстанавливается автоматически. Текущие сроки access 15 минут,
refresh 30 дней сохраняются. Существующие diagnostics endpoints/schema/units/config
не меняются этим обновлением. Потребуется отдельно согласованный деплой двух
файлов, резервная копия кода/SQLite и перезапуск портала; VPS ещё не изменён.

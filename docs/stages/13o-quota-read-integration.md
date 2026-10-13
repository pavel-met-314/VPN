# Этап 5Р — проект подключения общего read view

Статус: локальный пакет утверждён и выполнен. VPS и рабочая конфигурация
не менялись; production активации ledger нет.

## Проверенные точки подключения

- ConnectionService.access сейчас вычисляет квоту через native
  ClientTraffic.is_depleted. Его используют client_api._profile_set и
  main.load_connection_data: общий вход для Android, импорта, QR и подписок.
- client_api._profile_set уже разделяет 403 VPN_ACCESS_DENIED и
  503 PROFILE_UNAVAILABLE. main.load_connection_data также разделяет 403/503.
  Unknown нового сервиса должен стать ошибкой чтения, а не allowed=False,
  иначе существующие callers ошибочно превратят pending в подтверждённый запрет.
- main.safe_get_traffic, AdminService, бот и cron имеют отдельные native
  чтения. Подключение выдачи профилей само по себе не переводит статистику
  и административные изменения на ledger.
- A12.2 и A12.7 пока закрепляют native расход. Новую семантику нужно
  явно описать до реализации, сохранив legacy режим.

## Рекомендуемый следующий пакет

Локальная интеграция с явно внедряемым QuotaService в ConnectionService,
по умолчанию без него. Не добавлять пока production путь БД, feature flag,
AppConfig-поля или автоматический поиск quota.db. Production callers пока
продолжают создавать legacy ConnectionService. Так можно проверить общий
вход и HTTP поведение до появления worker и безопасных административных команд.

Для ledger режима идентификатор account — PortalUser.username; соответствие
username/email проверяется будущей миграцией. Обе роли получают одно решение.
Отсутствие записи для выбранного ledger аккаунта — unknown; автоматический
fallback к native запрещён. Наличие записи в БД не активирует режим само.

AccountAccess получает необязательный quota: QuotaView. traffic остаётся
native для срока, online и диагностики; его up/down/used не подменяются.
QuotaService denied переводится в существующие внутренние причины:
disabled/manual → disabled, quota → quota_exhausted, expiry → expired,
billing → unpaid; stale → accounting_stale (только внутреннее значение).
При нескольких причинах приоритет: disabled/manual, quota, expiry, billing,
stale. Полный список остаётся в AccessView, без нового HTTP enum.
Unknown вызывает отдельную ошибку чтения AccountStateUnavailable,
наследующую LookupError. Callers возвращают существующую временную 503.
Сессии, refresh, сохранённые профили и выбор подключения не меняются.

## Предлагаемое уточнение contracts.md

Добавить A12.10 «Поэтапное подключение общего quota ledger»:

1. Legacy режим сохраняет A12.2: native up+down и прежний лимит.
   Ledger режим использует legacy_base + delta_bytes одного аккаунта;
   native счётчики не прибавляются к нему. Режим выбирается явно, одновременно
   для основного и резервного; перевод на production отдельно утверждается.
2. Оплата/продление/переключение не снимают quota/manual latch. Срок и
   native enable остаются дополнительными ограничениями. Временный read
   отказ, отсутствующая запись и apply_pending без известного запрета
   дают 503 PROFILE_UNAVAILABLE, не 401/403 и не удаление профиля.
3. Известный запрет, включая finite stale >15000 ms, даёт общий 403
   VPN_ACCESS_DENIED. Known denial сохраняется при apply_pending.
   403 ограничивает выдачу; не является доказательством завершения уже
   открытых VPN сессий. При одном stale общий restart не разрешён.
4. Безлимит limit=0 не запрещается только из-за возраста наблюдения.
   Degraded история остаётся видимой в read view, сама по себе доступ
   не запрещает. Ошибка опроса не обновляет valid_at.
5. Публичные схемы VpnProfile/VpnProfileSet v1 и идентификаторы неизменны.
   Нового endpoint статистики и новых HTTP error codes в этом пакете нет.
6. Частичная локальная интеграция не объявляется production миграцией.
   До активации нужны worker, подтверждение runtime, guard для всех enable
   путей, единое отображение расхода и отдельное утверждение установки.

Это уточнение применяется только к явно включённому ledger режиму;
существующие native формулы остаются верными для legacy аккаунтов.

## Файлы следующего пакета и проверки

Изменить только contracts.md, portal/app/connections.py,
portal/tests/test_connections.py; добавить отдельные интеграционные тесты
portal/tests/test_quota_read_integration.py при необходимости.
client_api.py и main.py сначала оставить без правок: они уже преобразуют
ошибку чтения в 503. Тестами проверить оба фактических пути через внедрение
ConnectionService с reader; если потребуется изменение callers, отдельно
согласовать конкретную правку.

Проверки: неизменность legacy; одна общая ledger квота обеих ролей;
native quota не заменяет ledger; missing/corrupt/read error/pending → 503;
quota/manual/expiry/billing/stale → 403; stale 15000/15001 ms;
unlimited/degraded; отсутствие fallback, мутаций БД/сессий и выдачи
credentials при отказе. Существующие tests connections/client API/портала
прогнать вместе с quota tests. Реальные ссылки и секреты не использовать.

Откат локальный: убрать внедрение/новые поля и вернуть утверждённый diff
этого пакета, сохранив остальные незакоммиченные изменения. VPS откат не
нужен, поскольку установки и серверных изменений здесь нет.

## Что требуется утвердить

Уточнение A12.10 и перечисленный локальный пакет с явным внедрением,
без production активации. Production worker/админ guard/статистика и
VPS остаются отдельными последующими этапами.

## Результат утверждённого пакета

В contracts.md добавлен A12.10. В ConnectionService добавлено явное
необязательное внедрение QuotaService и поле AccountAccess.quota.
Без внедрения сохранено прежнее поведение. AccountStateUnavailable
наследует LookupError; unknown не превращается в подтверждённый denial.
client_api.py и main.py не изменялись: фактические функции выдачи проверены
с внедрённым реальным сервисом и временным quota.db.

Добавлено семь интеграционных тестов в test_quota_read_integration.py:
username identity, ledger против native, отсутствие fallback, pending
после снятия запрета, известные причины, граница stale, ошибки/повреждения
и безлимит/degraded без мутации. Каталог профилей при 403/503 не вызывается.
Старые проверки двух ролей и выдачи профилей также прошли.

Всего 82 успешные проверки: quota 30, connections 27, client API 9,
connection delivery 16. Использовано подготовленное локальное окружение
familyvpn-connections-stage2-9212de78; новых зависимостей не добавлено.
Production callers продолжают legacy конструирование, поэтому нет изменения
поведения семьи или установки на сервер. Git commit не выполнялся.

Следующий отдельный этап — проект сериализованных административных команд
и guard для enable/оплаты/продления: read view сам по себе не защищает
XuiAdmin от восстановления exhausted аккаунта. До утверждения состава
файлов эти существующие модули не менять.

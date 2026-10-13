# Подготовка клиентов портала для worker

Дата: 12.10.2026. Основание: следующий этап после 13ak; config/client factories
из согласованного архитектурного пакета 13y/A12.22. Только локальная подготовка.

## Реализация

`AppConfig.quota_clients` содержит приватный frozen `_QuotaClientConfig`.
YAML section `quota_worker` отсутствует в старых конфигурациях и по умолчанию
равна enabled=false, accounts=[] и стандартным deployment paths. Пример
конфигурации дополнен явно выключенной секцией, без секретов.

Parser строго проверяет boolean, whitelist полей, список уникальных username
из config.users, разные абсолютные пути без traversal/control chars.
Deployment POSIX paths допускаются при чтении выключенной конфигурации
на Windows; staged clients строятся на платформе с абсолютными local paths.
Дополнительные credentials/UID/options не принимаются. Включение enabled=true
пока отклоняется QUOTA_CALLER_CUTOVER_NOT_ACCEPTED: частичный переход при
оставшихся legacy writers не должен выглядеть как production activation.

Приватная `_prepare_quota_clients` создаёт только explicit staged bundle:
SocketClient для commands, read-only QuotaSnapshotReader, BrokerClient с
expected_uid=0 и общий _BrokerAccessService из 13aj. Нужен непустой account
allowlist. Подготовка не открывает SQLite, не создаёт listener/файлы,
не соединяется с сетью и не стартует worker. Writer, scheduler, XuiAdmin
не создаются.

Bundle.submit принимает готовый typed Command и проверяет выбранный account
перед отправкой. Principal/idempotency ID не преобразуются в фиктивный
Telegram actor. Production SocketClient сохраняет single attempt и строгую
проверку response; потерянный ответ автоматически не повторяется. Principal
должен получать доверенный caller после HTTP/Telegram authorization, а
окончательная проверка account/actor остаётся у worker.

## Проверки

10 новых tests в `test_quota_portal_clients.py`: defaults и staged config,
отсутствие network/DB IO при factory, запрет включения, strict booleans,
account allowlist/duplicates/unknown fields, absolute paths/traversal/aliases,
typed command mapping, отказ чужому account до socket, отсутствие retry,
read unknown без создания отсутствующей DB.

Windows targeted config/clients/connections — 37 tests OK.
Linux clients/composition/lifecycle/connections — 56 tests OK, 1 root-only
skipped. Общий Windows quota/connections/admin suite и SHA256 записаны в
`evidence/13al-portal-clients.json`. Web read integration по-прежнему исключён
из-за отсутствующего itsdangerous в локальном окружении; HTTP callers не
менялись. Исправленная промежуточная syntax ошибка была только в новом test.

## Оставшаяся работа

Это подготовка wiring, а не caller cutover. main.py/client_api.py,
AdminService, HTML/Telegram/Mini App/cron ещё используют прежние пути.
Ни выбор staged accounts, ни private factory автоматически их не переключают.
Shared command socket parent/peer ownership, reader UID/WAL права и legacy
mutation gates требуют отдельной deployment приёмки. Command client пока
использует существующий транспорт без нового server UID proof; ожидание
root peer относится только к broker. Python bundle не является sandbox
security boundary.

Следующий этап: command caller adapter, durable admin pending/completed
mapping и запрет legacy записи для явно migrated аккаунтов. До полного
перевода callers и runtime proof/enable recovery включение останется запрещено.
VPS, production config/units, broker, HTTP/wire contracts, runtime_accepted,
каноническая память и git commits не изменены.

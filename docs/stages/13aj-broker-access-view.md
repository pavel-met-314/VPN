# Единое локальное представление доступа

Дата: 12.10.2026. Основание: следующий этап после 13ai, read composition
по архитектуре 13y/A12.22. Только локальные изменения.

## Результат

В `quota_service.py` добавлен приватный `_BrokerAccessService`; существующий
QuotaService и его legacy callers не изменены. `_WorkerComposition.access`
получает read-only QuotaSnapshotReader и тот же root-peer BrokerClient,
который используется scheduler и safety intents. Создание сборки не вызывает
RPC. Сигнатуры публичных HTTP/command/broker протоколов не изменены.

Access view объединяет ledger quota/reasons/pending, переданный native
enable/expiry и bounded broker snapshot. Inbox pending виден через общий
transactional ledger reader, без запуска collector и без обновления valid_at.
Native counters не заменяют ledger used_bytes; missing ledger не создаётся.

Любой валидный известный запрет даёт denied: manual/billing/expiry/quota/stale,
native disabled или broker_fenced. Ошибка другого источника не скрывает
такой запрет. Ранний guard broker виден даже до появления stale в quota.db.
Текст reason от broker не выводится: используется фиксированный broker_fenced.
Ошибки adapters также превращаются в фиксированные безопасные причины.

Если известного запрета нет, результат unknown: снимок broker доказывает
только fence/lease, а не full-role runtime membership. Отсутствие запрета
или lease_verified=true не дают allowed. Pending, отсутствующие источники и
неподтверждённый finite lease отражаются отдельными причинами. Unlimited
не требует finite lease, но также не заменяет runtime proof.

Общий deadline равен monotonic start + 4 секунды; время чтения ledger
уменьшает оставшийся бюджет RPC, таймаут не начинается заново. Если deadline
исчерпан, broker не вызывается. Произвольный injected reader не прерывается
насильно; production SQLite reader ограничивает ожидание блокировки 1 секундой.
Read не вызывает observe/publish/reconcile/reserve и не пишет SQLite.

## Проверки

12 новых access tests: ранний broker guard, сохранение каждого независимого
deny при ошибках других источников, pending inbox, missing DB, finite/unlimited,
невалидные broker replies, общий deadline, сохранность ledger и отсутствие
мутирующих RPC, billing/expiry. Composition tests дополнены проверкой wiring
и access без worker cycle. Linux root socket fixture передаёт generation,
publication и snapshot через настоящий AF_UNIX/SO_PEERCRED.

Результаты и SHA256 текущих исходников: `evidence/13aj-access-view.json`.
Windows web read integration исключён из общего quota набора по известному
отсутствию itsdangerous в локальном окружении; web callers не менялись.
Первый targeted test использовал несуществующее fixture поле XuiAdmin.db;
исправлен только fixture на synthetic ClientTraffic.

## Оставшаяся работа

View пока подключён только к explicit local composition. CommandEndpoint
snapshot сохраняет предыдущий unavailable wire contract; публичные readers,
HTML/Telegram/API/cron ещё не переведены. Native traffic/payment policy
передаются caller, полного атомарного снимка всех источников нет. Unknown
не является доказательством полного runtime deny.

Следующий этап: inherited command listener и управляемый lifecycle worker,
затем caller routing и full runtime access proof/owned enable recovery.
Полный worker/broker/Xray стенд и десять аккаунтов со строгими 15 секундами
всё ещё требуют приёмки. VPS, production units/config, runtime_accepted,
contracts.md и каноническая память не изменены; коммит не выполнялся.

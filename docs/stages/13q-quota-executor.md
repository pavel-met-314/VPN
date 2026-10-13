# Этап 5Т — исполнитель сохранённых административных команд

Статус: локальный пакет утверждён и выполнен. Production callers,
конфигурация и VPS не изменены; реальные runtime/policy adapters отсутствуют.

## Ограничения текущей реализации

commands содержит только prepared, CHECK(state='prepared') и UNIQUE(account).
Нельзя просто добавить confirmed: нужна транзакционная миграция собственной
таблицы с сохранением всех command IDs/payload/target и истории replay.
Открытие старого журнала не должно потерять pending команды.

XuiAdmin.set_client_expiry применяет абсолютный срок, но не проверяет ожидаемое
исходное состояние и не различает внешний drift от повтора уже записанного
target. Он может по native depleted дополнительно уменьшить enable; это
нужно сохранить в applied target, а не подтвердить другой target.
Перезапуск проверяет только is-active. Это подтверждает работу службы,
но не применение конкретного клиента, поколения или прекращение старых сессий.
Следовательно, одного успешного restart недостаточно для confirmed.

## Предлагаемый локальный пакет

Изменить quota_commands.py, quota_store.py и xui_admin.py; добавить
quota_executor.py и тесты. Добавить A12.12 в contracts.md. AdminService,
бот, cron, конфигурация и реальные службы пока не подключаются.
Все проверки выполняются на временных БД и подставном runtime adapter.
Новых зависимостей/прав sudo нет. На VPS не выполнять restart.

### Журнал и миграция

Перестроить только commands в BEGIN IMMEDIATE: убрать общий UNIQUE(account),
сохранить PK id и все исходные данные; создать частичный уникальный индекс
по account для нетерминальных команд. Состояния: prepared, applying,
awaiting_runtime, awaiting_policy, confirmed, blocked. Blocked сохраняет busy
до ручной сверки, не означает разрешение следующей команды.
confirmed освобождает account, но сохраняет запись для replay.
Prepared target неизменяем; execution target и проверки записываются отдельно.
Миграция crash-safe и повторяемая, неизвестная версия схемы отклоняется.

### Сериализация и повторная проверка

Исполнитель — один владелец локального worker lock на явно переданный путь.
Неблокирующий системный lock освобождается ОС при crash; PID файл или TTL
не заменяет lock. Тот же lock обязателен для будущего collector и prepare.
QuotaStore получает необязательное явное внедрение этого gate; legacy режим
не меняется. Для ledger worker экземпляров отсутствие gate запрещает запуск
executor. Все observation, reason/reconcile/tick и команды проходят gate.
SQLite lock не удерживается во время runtime вызовов.

Перед applying заново читать snapshot под общим gate. Смена периода — blocked;
смена revision сама по себе нормальна при опросах: перечитать актуальные
причины и записать checked revision, а не отвергать любое изменение revision.
Enable никогда не повышается относительно prepared target. Новые quota/manual/
stale/pending или native depleted могут только уменьшить execution enable.
Missing/corrupt/future state запрещает внешнюю запись; без fallback.
Гарантия сериализации относится к сотрудничающим project writers;
изменения из панели остаются внешними и требуют проверки drift.

### Адаптер XuiAdmin

Добавить отдельную функцию применения абсолютного target: доверенные email,
inbound, expected source и target; без повторного расчёта days.
В одной x-ui транзакции сверить canonical, traffic и все привязки:
совпадает source → записать target; совпадает ранее записанный execution
target → replay без нового продления; иное → drift, rollback без перезаписи.
Проверять состав привязок/UUID по локальному fingerprint без вывода секретов;
не сводить совпадение только к одной expiry записи. Противоречие привязок
не скрывать через логический AND enable.
Native depleted может уменьшить execution enable; скорректированный target
сначала сохраняется durable в quota.db, затем применяется. Проверка native
состояния повторяется в write транзакции; дополнительная гонка/depletion
возвращает отказ и требует нового безопасного target, а не молчаливую поправку.
limitIp, UUID, Reality и счётчики не менять.

Сначала durable applying/target, затем x-ui commit. Crash после commit
восстанавливается сравнением с execution target; исходные дни не добавляются.
При неоднозначности blocked, busy сохраняется. Не повторять side effect
лишь потому, что потерян ответ.

### Runtime и оплата

После SQLite сверки awaiting_runtime. RuntimeVerifier должен подтвердить
конкретные привязки/enable/срок и актуальное поколение; true от is-active
не принимать как эту проверку. Ошибка/неизвестность оставляет pending.
Подставной verifier используется в локальных тестах. Production verifier
и restart helper пока не реализуются и отдельно согласуются с правами.

После runtime — awaiting_policy. Отдельный policy finalizer проверяет
заявку/idempotency и применяет paid, затем подтверждает согласованное состояние.
Пока production finalizer отсутствует, команды нельзя объявлять полностью
confirmed. Локально интерфейс проверяется fake finalizer с crash/replay.
Quota/manual latch не снимается. Очистка billing/expiry допускается только
отдельной durable сверкой после фактического срока/paid; этот пакет не
очищает старые intents без доказательства их применения.

## Проверки и откат

- Миграция старой prepared команды сохраняет payload/target; crash до commit
  сохраняет старую таблицу. После confirmed replay сохраняется, новая команда
  того же аккаунта становится допустимой.
- Изменение квоты между prepare/execute, смена периода, stale, pending,
  ошибочный snapshot запрещают опасное включение; revision от нового опроса
  не обнуляет срок и не вызывает лишний drift.
- Два процесса executor/collector не выполняют взаимоисключающие операции
  одновременно; crash освобождает lock без удаления чужого lock файла.
- Real SQLite XuiAdmin adapter: обе привязки, native depletion, drift,
  rollback второй записи, retry после commit без повторного продления.
- Crash перед/после каждой durable стадии; lost response runtime/policy;
  verifier unavailable не даёт confirmed, quota/manual не очищаются.
- Прежние quota, connections, client API и delivery тесты проходят.

Изменения только локальные. Откат — вернуть diff пакета, не откатывать
чужие изменения и не удалять БД/бэкапы. Миграцию тестовых БД проверять на
копиях. Любая production установка потребует бэкапа и отдельного согласия.

## Для утверждения

Локальный executor, системный gate, миграция журнала и абсолютный XuiAdmin
adapter в перечисленных файлах. Runtime/policy интерфейсы тестируются на
подставных исполнителях; рабочая оплата и VPS не подключаются. Unknown/drift
сохраняют busy до сверки, срок не пересчитывается при повторе.

## Результат локального пакета

Добавлены quota_gate.py, quota_executor.py и test_quota_executor.py.
Обновлены quota_commands.py, quota_store.py, XuiAdmin и контракт A12.12;
два прежних теста журнала уточнены для нового pending marker. Snapshot
теперь учитывает незавершённые команды, не меняя counters/blocks/intents.
Продление записывает исходный fingerprint; старые команды без него
сохраняются, но blocked до ручной сверки. Это консервативное правило
не позволяет принять неизвестные текущие UUID/привязки за старый source.

Реализованы migration v1→v2, replay/освобождение account после confirmed,
системный gate для сотрудничающих writers, абсолютный compare-and-apply,
persist execution target перед x-ui commit и возобновление после crash.
Runtime/policy proof — явно внедряемые интерфейсы; tests используют fake
adapters. XuiAdmin абсолютный метод никогда не перезапускает службу.
Отдельной recovery команды снятия blocked и production verifier пока нет.

Проверены actual дочерние процессы os._exit на applying/x-ui commit/
awaiting_runtime/awaiting_policy/policy_applied/confirmed; повтор не
прибавляет срок. Crash миграции сохраняет v1, новая миграция сохраняет target.
Проверены межпроцессная блокировка collector, освобождение gate при crash,
quota/manual/stale/revision/period/pending, missing/corrupt состояние,
native depletion race, несовпадение привязок/UUID, rollback второй записи,
runtime generation change и отсутствие полной проверки runtime.

Итог: 113 успешных проверок — quota 61 (20 новых executor/gate/adapter),
connections 27, client API 9, delivery 16. Проверка diff не выявила ошибок
пробелов. Тесты выполнены в прежнем подготовленном локальном окружении;
новых dependencies, git commit, установки и серверных restart не было.

Следующий этап — отдельный проект реальных runtime/policy adapters и
маршрутизации admin callers через worker. Не считать имеющийся тестовый
confirmed доказательством production оплаты или работы VPN на VPS.

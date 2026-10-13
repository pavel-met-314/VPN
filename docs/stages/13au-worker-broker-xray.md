# 13au — настоящий collector, root broker и Xray: потеря связи

Дата: 12.10.2026. Локальный этап после 13at; runtime_accepted=false.

Добавлен scripts/13au-worker-broker-xray-lab.py. В runner 13ag добавлены
optional scenario hooks для StatsService/policy, lab socket group и scope.
Defaults прежних сценариев сохранены. Production broker и portal code не изменены.

## Стенд и проверка

Использован уже имеющийся pinned Xray26.6.1 archive из ignored android build.
Archive/binary SHA проверены до запуска; загрузок/обновления Xray не было.
Настоящие localhost VLESS connections/echo, native SQLite WAL writer и root
broker запускаются в disposable tree/transient systemd sandbox предыдущего lab.
StatsService и user traffic counters включаются только в fixture config.

Отдельный child UID1000/GID1000 с supplementary nogroup65534 использует реальные
QuotaStore, WorkerGate, QuotaCollector, StatsReader, XrayReadApi и BrokerClient.
Числовой UID допустим для subprocess без NSS account; systemd SocketGroup использует
существующий nogroup. Permanent identities/units не создавались.
Схема quota ledger создаётся настоящим QuotaStore, без ручной имитации observe rows.
Native mapping/generation, статистика API и Unix root peer настоящие.

Evidence: [13au-worker-broker-xray.json](evidence/13au-worker-broker-xray.json).
Все 22 проверки true:

- Ненулевые реальные Xray counters сохранены в checkpoints и complete observation.
- Broker принимает durable event; explicit reconcile подтверждает fresh lease и
  снимает logical fence. Runtime users при этом не возвращаются.
- SIGSTOP только disposable broker main моделирует недоступность при живом socket;
  bounded generation RPC завершается без complete observation/publication.
  attempt_at обновляется, valid_at остаётся прежним. В finally broker получает SIGCONT.
- После clean stop только broker service следующий запрос активирует его через
  оставшийся manager socket. Cold start не восстанавливает старую lease.
  Новое настоящее наблюдение публикуется и reconcile подтверждается.
- SIGKILL collector не останавливает broker/Xray. Persisted fence становится active
  при возрасте последнего observation 9200ms (9.085s после kill); API подтверждает
  отсутствие обоих users, новые соединения отклоняются.
- Обе broker phases clean; child/echo/native writer/Xray reaped; transient units и
  временные runtime/state trees удалены. После прогона list-units lab prefix пуст.

Initial cold fence уже удаляет users. Поэтому timing выше проверяет переход
fresh logical lease -> active fence при сохранённом отсутствии users, а не время
удаления повторно добавленных users из работающего runtime. Имеющиеся streams
переживают начальное rmu; завершение sessions этим этапом не доказано.
Строгие15s/ранний guard6s и production broker hash сохранены.

Первые disposable попытки выявили ошибки самого harness: ledger должен быть
создан до первого broker snapshot; transient socket после остановки может быть
выгружен; publication может временно уступать independent fence. Исправлены
инициализация настоящим QuotaStore, SIGSTOP/SIGCONT outage и bounded повтор
публикации одного immutable event. Retry существует только в lab и не меняет
production BrokerClient. Финальный evidence создан после исправлений.

Windows related: 37 tests OK, 3 platform skips. Linux related: 37 tests OK.
Модули: collector, broker_client, scheduler, composition. AST обоих lab scripts OK.
Предыдущие default13ag/13ah systemd сценарии в этом этапе не перезапускались:
их default numeric SocketGroup1000 отсутствует в текущем NSS.
Hashes/results: [13au-validation.json](evidence/13au-validation.json).

## Границы и следующий этап

Это настоящий collector process, но не полная _compose_worker/WorkerScheduler
с deployment session/FD3/ownership/inbox из13at. Финансовые операции, caller cutover,
10 accounts под нагрузкой, Reality, native3X-UI reload и termination не приняты.
Production code/dependency package/identities/allowlists и activation gate закрыты.
Следующий узкий этап: включить эту настоящую цепочку в worker deployment session
и повторить восстановление, сохраняя одну durable команду.

VPS, permanent units, canonical docs/context и commits не изменены. Отдельно
подготовлено review-first предложение памяти; оно не применено.

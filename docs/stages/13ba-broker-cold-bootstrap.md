# 13ba — cold broker restart и bootstrap native WAL

Дата: 2026-10-13. Одноразовый локальный WSL/systemd стенд; production-код не менялся.

## Результат

Проверен порядок запуска: холодный broker отказывает без native WAL/SHM,
не создаёт их сам и не принимает старую lease. После явного запуска native owner
он обслуживает запросы. Native owner затем закрывается; read-only broker удерживает
sidecars, и настоящий session-bound worker выполняет финансовую команду.

Перед SIGKILL broker имеет подтверждённую lease от реально сохранённого collector
event. Новый процесс фиксирует отсутствие restored lease **до** приёма запросов,
проверяет fence через настоящую Xray API и сохраняет запрет новых соединений.
После отдельного crash/restart worker команда завершается с одной квитанцией и
одним продлением на 30 дней; policy остаётся disabled.

Итог: 45 checks true. Это локальная проверка поведения; production bootstrap
orchestration не реализован и runtime acceptance остаётся false.

## Что добавлено

`scripts/13ba-broker-cold-bootstrap-lab.py` использует fixtures 13av/13ag,
collector setup 13au и реального native SQLite owner UID 65534. Native owner
инициализирует WAL штатным SQLite connection, без ручного удаления/перезаписи
native файлов. Весь native store одноразовый и расположен в локальном fixture.

Root probe использует текущие Broker, NativeSnapshotReader, XrayRuntimeAdapter,
LedgerSource, BrokerSupervisor, SO_PEERCRED и manager FD3. Он закрывает reader
перед освобождением journal guard и пишет два вида безопасных сведений:
startup checks до service.run и результат завершённого процесса. PID и booleans
относятся только к disposable процессам. Тексты исключений, client bindings,
UUID и конфигурация не попадают в evidence.

Порядок сценария:

1. Остановить disposable broker штатно и подтвердить закрытие native reader
   до journal release. Закрыть последний native owner; WAL/SHM исчезают штатно.
2. Запустить broker без sidecars. Зафиксировать `SUPERVISOR_UNAVAILABLE`,
   отсутствие verified native fence и восстановленной lease. Проверить, что
   native sidecars не созданы.
3. Явно запустить local native owner, подтвердить worker ownership файлов,
   сбросить failed state только disposable units и запустить broker.
4. Подтвердить успешный запрос настоящего non-root worker с root peer.
   Закрыть native owner до финансового сценария; дополнительного keepalive нет.
5. Принять команду, записать реальный native commit и оставить её awaiting_runtime
   без receipt. Опубликовать сохранённое complete collector observation через
   worker UID и подтвердить verified lease.
6. SIGKILL broker, дождаться reap старого PID и запустить новый экземпляр.
   Проверить startup proof без старой lease, fence и фактический отказ новых
   VLESS connections. Socket activation может перезапустить процесс раньше
   явного start; проверка не требует промежуточного MainPID=0.
7. Выполнить crash/restart worker, подтвердить immutable command replay,
   реальный runtime proof, один receipt/одно продление и cleanup.

Граница ожидаемого отказа важна: failed bootstrap хранится отдельно как
ожидаемый результат негативного опыта, не подменяется успешным runtime proof.
После восстановления успешные proof и cleanup проверяются самостоятельно.

## Проверки и evidence

- `docs/stages/evidence/13ba-broker-cold-bootstrap-final.json`: 45 checks true.
  Metadata содержит ожидаемый missing-sidecars failure и отдельный startup
  record нового PID после SIGKILL; cold_start_has_no_restored_lease=true и
  cold_start_fences_actual_memberships=true.
- Linux: `python3 -B -m unittest discover -s scripts/tests -p test_quota_broker.py`:
  108 tests, OK, 5.049 с.
- Windows: AST parse нового lab, OK. Windows broker suite не повторялся:
  production source и tests остались теми же, что в 13az.
- Inventory `family-quota-bound-lab-*` и `family-quota-xray-lab-*` после cleanup:
  пуст. Оба native owners и Xray/native parent reaped; fixture удалён.
- Hash broker неизменен:
  `6087a60fa37376f1417b1a52ef6e59f25f7c47955bfda43d63c2b0c479bf6077`.

Первый evidence `13ba-broker-cold-bootstrap.json` сохранён со статусом failed:
borrowed client helper отбрасывал result snapshot, поэтому две assertion не могли
подтвердить lease/fence. Клиент исправлен только в новом lab; production protocol
не менялся. Итоговый опыт включает дополнительные startup checks для SIGKILL.

## Ограничения и следующий шаг

Native owner fixture является настоящим SQLite процессом с ожидаемыми правами,
но не production 3X-UI процессом. Проверка не утверждает готовность production
service ordering или автоматического repair. Отсутствующие/заменённые sidecars
по-прежнему требуют корректного native owner и нового broker процесса.

Строгая lease 15 с и guard 6 с сохранены. В этом сценарии cold start заранее
удаляет users; он не измеряет время удаления изначально присутствующих users
под нагрузкой. Existing streams сохраняются; termination и runtime enable
по-прежнему не реализованы. Релиз закрыт.

Следующий локальный этап: проверить строгие 15 секунд с фактически присутствующими
memberships перед guard, измерить момент удаления users и отказ новых соединений,
включая конкурирующий bounded запрос. Это закроет пробел предыдущих guard опытов,
где memberships уже отсутствовали. Production acceptance, startup orchestration,
runtime enable и termination останутся отдельными условиями допуска.

VPS не изменён, коммит не создан. Предложение Barry Cache подготовлено в
`.context-state/proposals/13ba-broker-cold-bootstrap.patch`; каноническая память
не изменена, применять только после отдельного yes.

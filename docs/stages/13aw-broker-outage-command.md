# 13aw — недоступность broker во время подтверждения команды

Дата: 13.10.2026. Локальный этап после13av; production acceptance закрыта.

Добавлен scripts/13aw-broker-outage-command-lab.py. Стенд13av получил optional
before-crash/after-recovery hooks, optional publication prerequisite и lab-only
фиксацию отрицательного результата настоящего RuntimeVerifier. Defaults прежнего
сценария сохранены; production portal/broker/units не изменены.

## Проверка финансового восстановления

Используется связанный стенд13av: actual pinned Xray26.6.1/API/statistics/VLESS,
root broker, worker65534 с _DeploymentSession/_compose_worker/FD3/WAL, portal1301.
Команда extend30 применяется к уже отключённому disposable клиенту.

После native commit commands journal находится в awaiting_runtime, inbox —
executing, квитанций ещё нет. Harness явно запускает disposable broker service
и приостанавливает его через SIGSTOP. Проверяется реальный process State=T/t.
Finance-only pause снимается; worker сам вызывает настоящий RuntimeVerifier.
Наблюдаемый результат verified=false/RUNTIME_UNAVAILABLE_OR_DRIFT сохраняется
lab hook без подмены proof. В finally broker всегда получает SIGCONT.

[Финальный evidence](evidence/13aw-broker-outage-command-final.json): 39 checks true.

- При недоступном broker commands остаётся awaiting_runtime; квитанций0,
  native срок увеличен только один раз, enable=false.
- Worker PID, pinned gate и ownership inode сохранены.
- Portal session replay того же command ID возвращает executing, без завершения.
  Inbox executing и внутренний commands awaiting_runtime — разные контракты.
- Новые VLESS connections отклоняются; users уже удалены начальным cold fence.
- После SIGCONT/stop старый broker PID действительно исчезает из /proc.
  Socket activation может сразу создать новый PID, поэтому MainPID=0 не является
  корректным условием удаления старого процесса.
- Затем SIGKILL worker и явный restart повторяют восстановление13av. Та же команда
  завершается с настоящим native/generation/API proof, одной receipt и одним30-day
  target. Clean restart/completed replay не создаёт вторую операцию.
- Проверены cleanup временных units/processes/runtime/state/session trees.

Время до отрицательного proof и pending replay в финальном прогоне8.227s. Это
не измерение fence deadline: SIGSTOP приостанавливает и independent fence thread.
Строгие15s/guard6s не менялись; защита включённых пользователей при остановленном
broker этим сценарием не доказана. Runtime enable/termination не реализованы.

## Обнаруженная нерешённая проблема

В нескольких подготовительных прогонах broker самостоятельно завершился до
искусственного outage, код SUPERVISOR_UNAVAILABLE. Финальный evidence сохраняет
broker_phase_before_injection с этим результатом. После SIGSTOP также возможен
SUPERVISOR_UNAVAILABLE: остановка процесса может просрочить текущий fence callback.
Причина самостоятельного завершения до injection пока не установлена; её нельзя
считать исправленной или приписывать конкретному SQL/API без диагностики.

39 checks подтверждают финансовую корректность и recovery при недоступности,
но не непрерывную устойчивость broker. Publication до outage не является
предусловием этого сценария: она иногда не наблюдалась в8s на начальном cold fence.
Default13av сохраняет обязательную publication check и повторно прошёл30checks:
[13aw-bound-regression.json](evidence/13aw-bound-regression.json).
Следующий этап — диагностировать воспроизводимый SUPERVISOR_UNAVAILABLE и связь
с initial fence/publication/native commit, сохраняя строгие сроки и fail-closed.

Первые failed disposable attempts сохранены отдельно; финальный evidence не
перезаписывает failed13aw-broker-outage-command.json. Временный runtime mask был
опробован, не обеспечил нужного outage у transient service и удалён. Окончательный
стенд использует SIGSTOP/SIGCONT; inventory units и runtime mask symlinks пуст.

## Проверки и границы

Linux related60 tests OK. Windows60 tests OK, 3 platform skips (57 выполнены).
Модули executor, worker, runtime, broker_client, composition. Windows прогон занял
940.684s, Linux7.058s; это наблюдение текущего окружения, причина различия не изучена.
AST обоих изменённых lab scripts OK. Hashes: [13aw-validation.json](evidence/13aw-validation.json).

Production broker SHA сохранён. VPS/permanent units/commits/canonical docs/context
не изменены; runtime_accepted=false. 10-account load, Reality, настоящая3X-UI
reload, production identities/package/caller activation остаются непринятыми.
Review-first предложение памяти подготовлено отдельно и не применено.

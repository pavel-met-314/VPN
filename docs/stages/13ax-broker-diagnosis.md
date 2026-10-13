# 13ax — диагностика самостоятельного завершения broker

Дата: 2026-10-13. Только одноразовый локальный WSL/systemd стенд.

Диагностика завершена: воспроизведены два пути к `SUPERVISOR_UNAVAILABLE`
без SIGSTOP broker. Исправление production-кода и допуск к релизу не выполнены.

## Подтверждённые причины в стенде

1. Native SQLite работает в WAL. В baseline на первом SELECT в
   `NativeSnapshotReader._capture` получен `SQLITE_READONLY_DIRECTORY` (1544).
   В этот момент рядом с DB нет ни WAL, ни SHM; DB принадлежит worker,
   права 0640. Проверка statvfs в namespace broker показывает, что родительский
   mount не read-only. Поэтому источник отказа здесь — необходимость SQLite
   создать служебные файлы при отсутствии подходящих прав, а не только
   `ProtectSystem=strict`. Broker имеет CAP_DAC_READ_SEARCH, без CAP_DAC_OVERRIDE,
   и открывает DB через `mode=ro`. Ошибка превращается в
   `NATIVE_MAPPING_UNAVAILABLE`, затем `FENCE_ENFORCEMENT_UNAVAILABLE` и
   `SUPERVISOR_UNAVAILABLE`.
2. Контрольный опыт удерживает открытое WAL-соединение только в fixture,
   заранее создаёт WAL/SHM с владельцем worker и правами 0640. Он убирает
   ошибку SQLite, но сохраняет другой путь отказа: `RUNTIME_DRIFT` в
   `XrayRuntimeAdapter.disable_new` на проверке повторного snapshot.
   Подробный контроль фиксирует изменение только `expiry`, на 2592000000 мс
   (30 дней); roles не меняются. Это реальный native commit команды продления,
   попавший между двумя чтениями fence. Supervisor считает любой результат
   `unavailable` фатальным, даже когда bounded fallback уже мог удалить users.
   Fallback сам по себе не является подтверждённым успешным tick.

Оба пути подтверждены для текущего fixture. Нельзя утверждать, что каждый
предыдущий отказ 13aw вызван одним из них: у старых запусков нет внутренних
трассировок. На VPS причины не проверялись.

## Что добавлено

`scripts/13ax-broker-diagnosis-lab.py` использует настоящие session-bound
worker, root broker, Xray API и native SQLite из 13av/13au/13ag.
Трассировка исключений отключает line events, пишет только тип, allowlisted
код, номер строки, PID/время и безопасные метаданные файлов. Для drift wrapper
reader сохраняет последнее значение в thread-local памяти; наружу попадают
только названия изменённых полей и разница срока. Он возвращает настоящий
snapshot без изменения. Тексты исключений, SQL-параметры, идентификаторы
клиентов и содержимое snapshot в evidence не записываются.

`--native-wal` — исключительно контроль fixture: отдельное открытое соединение
удерживает его WAL/SHM до окончания сценария. Это не решение для production,
не дополнительное разрешение записи для broker и не изменение его алгоритма.

## Проверки и evidence

Все пути ниже относительны `docs/stages/evidence/`:

| Запуск | Результат | Значение |
|---|---|---|
| `13ax-broker-diagnosis-1.json` | failed | Первая проба; ошибка сценария, трасса не сохранена |
| `13ax-broker-diagnosis-2.json` | 29 checks true | Есть native OperationalError и завершение supervisor |
| `13ax-broker-diagnosis-3.json` | failed | SQL error 1544; повторные cold starts и провал recovery |
| `13ax-broker-diagnosis-baseline.json` | 29 checks true | WAL mode, отсутствуют WAL/SHM при SQL error 1544 |
| `13ax-broker-diagnosis-wal-control.json` | 29 checks true | SQL error устранён контрольным keepalive; остаётся RUNTIME_DRIFT |
| `13ax-broker-diagnosis-wal-repeat.json` | 29 checks true | SQL error отсутствует; поздняя проверка DISABLE_NOT_VERIFIED |
| `13ax-broker-diagnosis-drift.json` | 29 checks true | Зафиксирован drift только expiry, +30 дней |
| `13ax-broker-diagnosis-final.json` | 29 checks true | SQL/supervisor error не возникли; итоговый script проверен |

Статус `local_xray_sandbox_checks_passed` проверяет восстановление команды,
один receipt/одно продление и cleanup. Он **не проверяет непрерывное здоровье
broker**: сведения о промежуточном `SUPERVISOR_UNAVAILABLE` сохранены отдельно.
В этом сценарии publication не prerequisite; тест публикации здесь не заявлен.
В повторе WAL-контроля `DISABLE_NOT_VERIFIED` возникает на итоговом условии,
которое объединяет membership, snapshot и generation. Его конкретная ветвь
в этом запуске не записана; нельзя отдельно заявлять доказанный membership drift.
Последний опыт прошёл без supervisor error: гонка непостоянна. Это не исправление
и не доказательство её отсутствия; production-код между опытами не менялся.

Linux: `python3 -B -m unittest discover -s scripts/tests -p test_quota_broker.py`:
93 tests, OK, 5.000 с. Windows: AST parse нового script, OK. Тяжёлые Windows
наборы предыдущего этапа повторно не запускались. После опытов inventory
`family-quota-bound-lab-*` и `family-quota-xray-lab-*` пуст; fixtures удалены.

Broker SHA256 остаётся
`c2a5cbdd104167989d2c0b5743e76d24fdd8d196a202e46ac56f6847b161434f`.
Строгая lease 15 с и guard 6 с сохранены; этот этап не является новым измерением
срока фактического удаления users или завершения существующих соединений.

## Следующий этап

Разработать и проверить ограниченное восстановление fence при concurrent native
commit и независимый безопасный способ read-only чтения native WAL при исчезновении
служебных файлов. Не ослаблять drift proof, не использовать immutable SQLite для
живой DB и не добавлять broker права native mutation ради прохождения теста.
Понадобятся проверки отсутствующего SHM, commit между snapshots, исчерпания
общего deadline, сохранения fail-closed и удаления users до строгих 15 секунд.
До этого runtime acceptance остаётся false. VPS, production units и каноническая
память не изменены; коммит не создан.

Предложение Barry Cache: подготовлено отдельно в
`.context-state/proposals/13ax-broker-diagnosis.patch`; применять только после yes.

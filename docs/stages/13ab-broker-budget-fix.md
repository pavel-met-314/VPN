# 13ab — исправление бюджета broker fence

Дата: 2026-10-12. Исправление двух дефектов [13aa](13aa-broker-liveness.md).
Изменён standalone `scripts/family-quota-broker`, focused tests и локальные
lab scripts. Portal code, публичные request/proof schemas и contracts.md
не менялись. VPS, службы, firewall и рабочие конфиги не затронуты.

## Изменение

reserve/get/publish/reconcile используют deadline-aware RLock acquisition.
Ожидание lock входит в исходный бюджет; исчерпанный deadline не разрешает
runtime side effects. Во время fence cycle новые runtime requests получают
FENCE_IN_PROGRESS до side effect. Повторная проверка после acquire закрывает
гонку с уже ожидающим запросом. Generation read и portal snapshot не включают
доступ. Fence остаётся независимым от WorkerGate.

Общий программный бюджет fence cycle — 5 s. Каждый оставшийся аккаунт получает
долю оставшегося времени, ограниченную сверху прежними 4 s. Deadline вычислен
до ожидания lock и не превышает cycle deadline. Early timeout расходует только
свою долю; поздние аккаунты получают оставшееся время. Обработчик ошибки
использует тот же deadline, поэтому после timeout второго RPC не запускает.
Fast failure ещё допускает conservative disable в оставшееся время; успешное
enforcement после ошибки не объявляется, результат остаётся unavailable.
Supervisor как прежде прекращает работу после unavailable tick.

Source/journal SQLite используют thread-local бюджет runtime scope.
Busy timeout обновляется перед statement и commit, ограничен оставшимся
временем и прежними 0.5 s. Progress handler прерывает длинный SQL после deadline.
Read-only LedgerSource не пишет quota.db. SQLite transaction не удерживается
во время RPC. Ошибка при открытии source transaction закрывает connection.
Отказ journal/source/lock не превращается в verified enforcement или lease.

## Проверки

Broker suite: Linux **81 tests OK**, Windows **81 tests OK, 13 skipped**.
Новые tests: lock deadline без publication, fence priority без reservation/restart,
два timeout на десять аккаунтов, занятый ledger и refresh journal busy timeout
после предшествующей работы. Client suite Linux: **9 tests OK**.
Полный portal suite не повторялся: portal code не изменялся.

Windows SQLite/filesystem иногда дают большие задержки при коротком budget.
Для Windows проверяется установленный remaining busy timeout; строгие wall-time
SQLite assertions и capacity timing проверяются только на целевой Linux platform.
Это не подтверждение production timing на Windows.

Изолированный fault lab с настоящими Linux children/journal/RLock:
[`evidence/13ab-liveness-fixed.json`](evidence/13ab-liveness-fixed.json).
Первый исправный account обработан через **1.030 s** вместо 16.124 s.
Весь tick — **1.198 s**, slow accounts получили ровно по одной попытке;
они остались unavailable, восемь исправных — fenced, logical fences сохранены.
Запрос с deadline 0.1 s завершился DEADLINE через **0.100 s** вместо 2 s.
Для wall-time проверки lock предусмотрена tolerance 0.05 s.

Реальный Xray 26.6.1, десять synthetic accounts на двух localhost inbound:
[`evidence/13ab-xray-capacity.json`](evidence/13ab-xray-capacity.json).
Все **10 checks true**, cold fence — **2.135 s**. После внешней загрузки
пользователей оба inbound полностью пусты; подтверждены прежние rmu/session/
restart/proc generation checks. UUID/email в отчёты не включены.
Binary/archive SHA и broker source SHA сохранены для связи evidence с кодом.
Source/native snapshots в Xray lab всё ещё synthetic; root/3X-UI не тестировались.
Предыдущий успешный capacity run занимал 2.473 s.

Повторение в непривилегированной Linux-сессии из корня checkout:

```bash
python3 -B scripts/13aa-broker-liveness-lab.py --expect-fixed \
  --report /path/to/new-budget-result.json
python3 -B scripts/13z-broker-linux-lab.py --accounts 10 \
  --archive /path/to/Xray-linux-64.zip --report /path/to/new-xray-result.json
python3 -B -m unittest discover -s scripts/tests -p test_quota_broker.py
```

Report paths новые; существующий report не перезаписывается.
Без --expect-fixed 13aa остаётся reproducer прежнего дефекта и не является
passing acceptance command для исправленного кода.

## Границы результата

Два воспроизведённых дефекта 13aa устранены локально. **runtime_accepted=false**
в обоих reports. Планируемый бюджет 5 s не означает hard real-time гарантию:
OS scheduling, filesystem/fsync и cleanup subprocess не прерываются произвольно
в Python. Бюджет охватывает ожидания/SQL/RPC, но hardware/kernel stalls требуют
service acceptance и мониторинга. Bounded command cleanup может выходить за
RPC deadline; оставшиеся slots пересчитываются после него.

Проверена capacity десяти аккаунтов на данном локальном стенде; большее число,
нагрузка production и общий отказ API не приняты. При отказе runtime физический
deny для недоступных аккаунтов не доказан; persisted fence только блокирует recovery.
Полный SLA относительно возраста observation >15000 ms не проверен этим пакетом:
ещё нужны real lease expiry и непрерывный supervisor с конкурирующими клиентами.
Срок обхода после stale threshold нельзя выдавать за момент истечения lease.
Остаются root units/UID/ACL/namespace/DBus/proc/WAL, actual installed binary,
Reality/3X-UI persistence и production recovery/composition. Acceptance manifest
не создавался. Следующий локальный пакет — полный lease-expiry/supervisor scenario.

Коммита нет. Предложение Barry Cache:
`.context-state/proposals/13ab-broker-budget-fix.patch`, проверено и не применено.

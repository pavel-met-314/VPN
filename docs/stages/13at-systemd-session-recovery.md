# Systemd FD3: deployment session и восстановление

Дата: 12.10.2026. Локальный этап после 13as.

## Исправление связанной сборки

SocketServer.from_systemd раньше требовал socket owner == worker UID. Это
несовместимо с root-owned socket новой deployment session. Добавлены private
optional owner_uid/group_gid arguments. Default сохраняет старую проверку.
При явной session `_run_systemd_worker` передаёт owner_uid=0 и shared_gid
из её report. FD3 metadata/type/path/mode/protected parent проверки сохраняются;
session проверяет реальные worker credentials/composition до начала loops.
Новый actual-nonroot FD3 test отвергает default/wrong group/bool owner и принимает
только явно выбранные root owner и правильную группу, сохраняя исходный FD3.
HTTP и command wire schema не менялись.

## Стенд

`scripts/13at-session-systemd-lab.py` создаёт disposable root-owned /run tree
с schema2 manifest, ownership/gate, реальными synthetic SQLite quota/x-ui/bot
fixtures и WAL/SHM. Копия самого probe code root-owned, её hash записан в
локальный preflight manifest. Dependency tree из repository не аутентифицирован
этим hash; это не production installation.

Transient systemd service/socket имеют случайный lab prefix. Worker запускается
через существующий nobody/nogroup (UID/GID65534), портал — отдельный child UID1301
с declared shared GID65534. Permanent users/groups не создаются. Первый вариант
с numeric group1302, затем1000, был отклонён systemd/NSS как Unknown group;
окружение не имеет этих групп. Использована существующая nogroup, без ослабления
preflight ownership/UID правил. nobody используется только для локального lab,
не предлагается как production worker identity.

Socket root:nogroup 0660 создаёт systemd, передаёт как FD3 и удаляет при остановке
socket unit. Service использует NoNewPrivileges, UMask0027, KillMode=control-group,
Restart=no, TimeoutStopSec15 и RuntimeMaxSec70. Это набор local lab properties,
не полная production sandbox/capability приёмка.

## Проверенные сценарии

17 lab checks, все true (evidence/13at-systemd-session-lab.json):

- FD3/LISTEN_PID/LISTEN_FDS и actual worker UID/GID; second worker rejection.
- Portal read-only WAL и durable accepted inbox через Unix command socket.
- Test-only pause financial tick оставляет команду accepted перед SIGKILL.
- Systemd kill main, затем явный reset-failed/start: новый PID получает тот же
  manager socket, читает сохранённый inbox и завершает тот же command ID.
- SIGTERM/обычная остановка возвращает clean и восстанавливает signal handler.
- Повторный start и replay completed не создают новое продление/financial receipt.
- Ровно одна receipt и один +30 day target; inode ledger/ownership/socket сохранены.
- Socket unit сам удаляет свой socket; temporary tree удалён.

Повторы definite WORKER_BUSY в lab сохраняют один immutable command ID и ограничены
deadline. Ambiguous transport exceptions не перезапускают операцию новым ID.
Recovery запускает оператор test harness; автоматическая production Restart policy
этим не принята. Probe pause marker существует только в disposable fixture.

Final Windows related: 42 tests OK, 11 platform skips. Final Linux related:
50 tests OK, без skips; включены activation/lifecycle/transport/ownership/session.
После lab отдельный list-units по lab prefix пуст. Permanent units/VPS не тронуты.
Hashes/general results: evidence/13at-systemd-session-validation.json.

## Оставшиеся границы

Broker RPC и runtime roles/generation proof в этом lab синтетические. Настоящие
Xray processes/connections, полное отключение активных sessions и строгая lease
с реальным worker/broker load ещё не проверены вместе с этой deployment session.
Root-owned production code/dependency package, configured allowlists, dedicated
accounts/units и authority activation также не приняты. enabled=true по-прежнему
запрещён; runtime_accepted=false, production manifests не созданы.

Следующий этап — связанный локальный worker/broker/Xray прогон, начиная с
недоступности broker и аварийного восстановления. Строгие 15 секунд с ранней
блокировкой и broker binary не изменены. Commit и canonical memory не изменены;
подготовлен только memory proposal.

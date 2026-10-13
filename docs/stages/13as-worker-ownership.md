# Единственный worker и реальная SQLite/socket интеграция

Дата: 12.10.2026. Локальный этап после 13ar.

## Реализация

Private preflight manifest переведён в schema_version=2: обязательны
ownership_path и ownership_identity=[device,inode]. Это отдельный заранее
созданный root:shared_gid regular single-link 0640 файл, непустой, в protected
root directory. Path отличается от gate/ledger/sockets/code. Версия 1
отвергается; production manifests не создавались и не обновлялись.

Worker session до открытия mutation gate и сборки journals получает exclusive
nonblocking flock отдельного ownership inode через O_RDONLY/O_NOFOLLOW.
FD удерживается до session.close/process exit. Файл не создаётся, не пишется,
не удаляется и не меняет inode. Portal session эту блокировку не получает;
общий mutation gate остаётся свободен между отдельными операциями. Второй
worker session отказывает до construction/dispatch. Busy не обходится через
TTL, PID-файл, unlink или reset. Process death освобождает kernel lock.

Ownership check сверяет path/FD/inode и PID создавшего объект процесса, чтобы
унаследованный после fork объект не считался новой worker session. PID не
используется как эвристика освобождения lock. Обычное закрытие FD, а не
LOCK_UN, не снимает блокировку через унаследованный descriptor родителя.
Открытые descriptors не передаются через exec по умолчанию Python.

Runtime отмечает session active до начала loops и снимает отметку только после
завершения всех component threads. Session.close при active runtime возвращает
WORKER_STILL_RUNNING без освобождения ownership. Shutdown incomplete сохраняет
lock и non-daemon threads. В нормальном пути caller закрывает session после
полного runtime stop. Явное finish_worker — внутренний trusted lifecycle hook,
не внешнее разрешение обходить проверку живых threads.

## Проверки

7 новых Linux checks: второй worker/portal coexistence/clean reacquire,
active close protection, ownership replacement, version1 reject, SIGKILL
recovery без PID/TTL, реальный incomplete shutdown с сохранением lock и
интеграционный запуск worker + portal.

Интеграционный тест использует disposable root-owned дерево /run и два настоящих
процесса UID1300/1301 с GID1302. Worker session собрана до QuotaStore/worker
composition. Используются настоящие SQLite quota/x-ui/bot fixtures, WAL/SHM,
pinned gate, ownership lock и root-prebound inherited Unix listener.
Worker запускает существующие scheduler/SocketServer/Runtime. Portal читает
ledger mode=ro при существующих WAL/SHM и отправляет типизированную команду.
SO_PEERCRED допускает UID1301 и отвергает root peer до чтения payload.
Transient WORKER_BUSY повторяется с тем же immutable command ID в пределах
test deadline. Completed replay сохраняет одну financial receipt и одно
продление на 30 дней. SIGTERM даёт clean stop; ledger inode сохранён,
новая worker session затем допускается. Отдельный SIGKILL test подтверждает
автоматическое освобождение kernel ownership при гибели процесса.

Final Windows related: 50 tests OK, 29 Linux-only skips. Final Linux related:
64 tests OK, без skips. Evidence/hashes: evidence/13as-worker-ownership.json.
Permanent accounts/groups/services не создаются, fixture tree удаляется.

## Границы

Listener передан через pass_fds, а не получен новым worker через systemd FD3.
Broker RPC и runtime role/generation proof в интеграции синтетические; Xray
и настоящие VPN соединения не запускались этим тестом. Manifest code hash
относится к synthetic fixture file, не аутентифицирует исполняемый test harness
или полный production Python tree. Это приёмка ownership/SQLite/WAL/transport
для staged composition, не production runtime attestation.

Root может заменить inode/manifest; проверки обнаруживают drift, но не
ограничивают root. Shared group даёт trusted portal право читать ownership
file; произвольный код портала способен захватить flock и вызвать отказ сервиса.
Production authority loader/units, полный dependency tree, capability sandbox
и полный worker/broker/Xray release остаются непринятыми.

Следующий этап — повторить связанный запуск через systemd FD3 и проверить
остановку/восстановление с новой session и ownership, затем полный broker/Xray
прогон. VPS, broker, production config/units, runtime_accepted и commits не
изменены. Строгие 15 секунд с ранней блокировкой сохранены. Canonical memory
не изменена; подготовлен только proposal.

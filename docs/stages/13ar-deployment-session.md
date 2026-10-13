# Привязка deployment preflight к lifecycle

Дата: 12.10.2026. Локальный этап после 13aq.

## Реализация

`_DeploymentSession(config, manifest_path, role=worker|portal)` — приватная
явная staged composition. До открытия gate выполняет preflight и проверяет
реальные real/effective/saved UID процесса: все должны совпасть с объявленным
UID роли. Root UID, root real/effective/saved GID или root supplementary group
не допускаются. Объявленный shared_gid должен быть effective или supplementary
group процесса. Config/manifest/hash и report identities повторно сверяются.

`_PinnedWorkerGate` наследует интерфейс WorkerGate, удерживает один FD ранее
созданного root lock с O_RDWR/O_NOFOLLOW без O_CREAT/append/truncate. Содержимое
lock не изменяется. Перед каждым внешним и вложенным hold сверяет descriptor
и path с исходным device/inode, правами и protected ancestors. После flock
повторяет проверку перед yield. Закрытый, отсутствующий, заменённый или пустой
gate не создаётся/не переоткрывается. Разные FD одного inode взаимно блокируются
через flock; вложенные hold одного потока реентерабельны.

Сессия имеет check/close и context-manager интерфейс. close во время hold
возвращает WORKER_BUSY, не закрывая используемый descriptor. Владелец staged
composition удерживает session до полного завершения runtime и затем закрывает
её. Gate не блокируется на весь lifecycle: portal и worker сохраняют возможность
последовательно выполнять отдельные операции под общим lock.

`_WorkerRuntime`/`_run_systemd_worker` принимают optional deployment session.
При её инъекции check_worker выполняется до старта обоих loops: проверяется
совпадение session gate/ledger с endpoint inbox, scheduler worker inbox, safety
и collector. Затем supervisor повторяет проверку примерно раз в секунду.
Drift/error проходит через существующий finally: stop обоим компонентам,
bounded join и закрытие listener только после остановки accept loop. Зависший
adapter сохраняет WORKER_SHUTDOWN_INCOMPLETE и non-daemon thread.

`_prepare_session_caller_routing` требует portal session с совпадающим preflight
scope и использует её pinned gate. При каждом разрешении такого routing вызывается
session.check; ошибка не возвращает старый путь. Существующие локальные фабрики
и disabled default остаются для fixtures; startup не создаёт session автоматически.
YAML enabled=true и runtime_accepted остаются запрещёнными/false.

## Проверки

10 новых tests: initial validation до loops, drift-stop обоих loops, reentrant
pinned gate без изменений файла, close while held, inter-instance flock conflict,
замена/missing gate без создания, actual/saved UID/root group rejects,
closed session/replaced ledger, точное worker composition binding,
portal routing drift и реальные child process sessions обеих ролей.

Linux disposable root fixture запускает дочерние процессы UID1300/1301 с
GID1302. Они действительно создают worker/portal sessions, читают manifest/code
и открывают существующий lock без root saved credentials. Для отдельных отказов
credentials дополнительно подменяются в тесте. Permanent users/groups/units
не создаются. Supervisor stop test использует cooperative synthetic loops,
не полный systemd worker/Xray процесс.

Final Windows related: 41 tests OK, 10 platform skips. Final Linux related:
57 tests OK, без skips. Включены preflight/lifecycle/composition/expiry и на
Windows caller routing. Hashes: evidence/13ar-deployment-session.json.

## Границы

Pinned FD позволяет обнаружить замену имени, но не мешает root её выполнить.
Проверки не являются атомарной транзакцией всех files и не гарантируют отсутствие
drift после check. Периодический supervisor check — cooperative, не независимый
deadline watchdog; строгую finite lease продолжает обеспечивать broker.
Проверка UID/GID не заменяет всю systemd sandbox/capability/cgroup приёмку.
Manifest authenticates один code file, не полный dependency tree. SQLite WAL
readability и реальные миграции пока не проверены этим Linux fixture.

Это pin project mutation gate, не отдельный lifetime ownership lock: запуск
второго worker ещё не исключается. Внешний raw/private writer и trusted process
compromise не покрываются. Production authority loader/units и end-to-end
worker/broker/Xray остаются непринятыми. Следующий этап — lifetime single-worker
ownership и интеграционный запуск с реальными SQLite/socket/service credentials.

VPS, broker, production config/units, runtime_accepted и commits не изменены.
Строгие 15 секунд с ранней блокировкой сохранены. Canonical memory не изменена.

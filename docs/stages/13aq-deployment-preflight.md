# Проверка доверенной конфигурации и файловых прав

Дата: 12.10.2026. Локальный этап после 13ap.

## Результат

Добавлен приватный read-only `_inspect_deployment(config, manifest_path)` в
quota_deployment.py. Он не включён в startup/factories, не создаёт routing,
не подключается к socket, не открывает SQLite writer и не меняет права.
При успехе возвращает immutable point-in-time report с inode identities и
объявленными UID/GID. runtime_accepted всегда false. Ошибка имеет только
фиксированный DEPLOYMENT_PREFLIGHT_UNAVAILABLE без содержимого конфигурации.

Отдельный caller preflight manifest не заменяет broker deployment.json.
Его точная private schema: schema_version=1, mode=preflight,
runtime_accepted=false, worker_uid, portal_uid, shared_gid, accounts,
ledger_path, gate_path, gate_identity=[device,inode], command_socket,
broker_socket, code_path, code_sha256. Accounts — username -> email и
inbound_remark; они должны точно совпасть с выбранными disabled settings и
effective inbound портала. UID worker/portal положительные и разные;
GID положительный. Пять paths абсолютные, нормализованные и разные.
Unknown/duplicate JSON keys, enabled settings и runtime_accepted=true отвергаются.

Root manifest должен быть обычным single-link файлом 0640 root:shared_gid.
Manifest и code читаются с O_NOFOLLOW, ограничением размера и сверкой inode/
size/mtime/ctime до и после чтения. Code должен быть root-owned без group/other
write и special mode bits; его SHA256 сверяется с manifest. Этот hash относится
к одному указанному файлу, не ко всему Python dependency tree.

Все защищённые ancestors root-owned, без group/other write и symlinks. Gate —
root:shared_gid regular single-link 0660, непустой; device/inode совпадают с
manifest. Command/broker sockets — root:shared_gid 0660 в root-owned directory.
Ledger parent — worker:shared_gid 0750 под защищёнными ancestors; ledger и
существующие WAL/SHM — worker:shared_gid regular single-link 0640. Extended access
и default ACL отвергаются вместо предположения, что mode bits полностью описывают
доступ. Missing files не создаются и небезопасные права не исправляются автоматически.

## Проверки

15 новых tests: 3 portable schema tests и 12 Linux root fixture tests. На Linux
проверены владельцы/права/симлинки/hardlinks, missing ledger, замена/пустота gate,
socket type/owner/mode, code digest/write, WAL/SHM, ACL при корректных mode bits,
и сохранение inode/mtime файлов после успешной проверки.

Disposable fixture существует только в отдельном временном каталоге /run.
Два дочерних процесса реально переходят в UID 1300 и 1301 с GID 1302:
оба читают ledger и открывают gate; portal не пишет ledger; worker пишет
ledger и создаёт sidecar; ни один не может удалить/заменить IPC entry.
Постоянные пользователи/groups/services не создаются. В fixture нет настоящей
VPN базы и соединения с Xray: это проверка Linux DAC, не runtime приёмка.

Final Windows related: 37 tests OK, 12 Linux-only skips. Final Linux related:
50 tests OK, без skips. Включены expiry/composition/scheduler и на Windows
caller routing. Первичный Windows schema test выявил обработку POSIX paths
через Windows Path; исправлено использованием PurePosixPath в parser/fixture.
Evidence: evidence/13aq-deployment-preflight.json.

## Граница приёмки

Report отражает момент проверки, не удерживает inode и не запрещает дальнейшую
подмену root/worker. Результат не является activation token и не снимает guard.
Не проверяются group membership настоящих service processes, systemd socket
activation/peer credentials, SQLite migration/schema/WAL readability, все
code dependencies, mount/MAC sandbox и runtime account/role/generation proof.
Синтетические UID тестов не означают готовые production accounts.

Следующий этап — связать verified paths/identities с lifecycle worker и callers,
удерживать ownership без создания/замены gate, проверить реальные service
credentials; после этого нужна полная worker/broker/Xray приёмка.

VPS, units, production config, broker, runtime_accepted и caller activation не
менялись. Строгие 15 секунд с ранней блокировкой сохранены. Коммита нет;
canonical docs/context не изменены, подготовлен только memory proposal.

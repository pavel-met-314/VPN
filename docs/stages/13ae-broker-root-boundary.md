# 13ae — реальная локальная root/UID/FD3/WAL граница

После раннего guard из13ad проверена следующая часть production acceptance:
права файлов, root journal ownership, socket activation и разделение worker/portal
через Linux kernel credentials. Код брокера, его units и публичные контракты
не менялись. Добавлен только `scripts/13ae-broker-root-boundary-lab.py`.

## Изоляция и границы проверки

Lab запускается root в локальном WSL, а не на VPS. Единственное Linux дерево
создаётся через TemporaryDirectory с уникальным префиксом
`/var/lib/family-quota-acceptance-`. Его ancestors root-owned без group/other write,
что позволяет использовать production validators без mock/patch. Копия broker
root-owned0644 в каталоге0755; конфиг0600 в каталоге0700; state0700 и journal0600.
Все новые файлы удалены вместе с временным деревом; дочерние процессы завершены.

UID1000 worker и UID1001 portal используются только для дочерних процессов;
новые OS users/groups не создаются. Shared GID1000 передаётся явно, supplementary
groups очищены. Outsider UID65534 проверяется с GID65534 и затем со shared GID1000.
User/group database, реальные конфиги, systemd и firewall не меняются.

Runtime injected: generation=`g`, disable возвращает полные absent roles. Xray,
VLESS/Reality, DBus и настоящий x-ui в этом lab отсутствуют. Настоящие Broker,
LedgerSource, Endpoint, UnixTransport и Linux socket/filesystem используются.
Это отдельное evidence границы доступа, а не полноценный production startup.

## Проверки и результат

**28 checks true**, `status=local_boundary_checks_passed`, `runtime_accepted=false`.
Evidence: [`evidence/13ae-root-boundary.json`](evidence/13ae-root-boundary.json).

- Secure root config принят только при root owner/0600/single-link/protected
  ancestors. Реальные group-readable file, symlink, hardlink, nonroot owner и
  writable ancestor отвергнуты production secure_root_json.
- Второй отдельный root процесс не захватывает flock, пока первый владеет им.
  После close ownership освобождается; hardlinked journal отвергнут.
- Worker пишет временную SQLite WAL DB. Root LedgerSource видит committed
  revision1 и2 при живом writer и существующем WAL. UPDATE через broker connection
  возвращает именно SQLITE_READONLY, а не просто любую SQL ошибку.
- Отдельный root child получает настоящий listening FD3 и LISTEN_PID своего PID.
  activated_listener принимает его и делает descriptor noninheritable. Multiple
  activation FDs, nonroot EUID и world-writable socket отвергнуты без mock.
  Переменные activation задаёт lab child; systemd не выполняет передачу FD здесь.
- Socket root:GID1000 mode0660. Worker получает generation, portal — только
  snapshot; generation/reserve/get/publish/reconcile для portal отвергнуты.
  Endpoint проверяет ACL до разбора полей запрещённой операции: mutation payload
  не создаётся и side effects не выполняются.
- Outsider без группы не может connect; outsider со shared group получает
  PEER_FORBIDDEN. Server фиксирует три различных SO_PEERCRED UID, клиент проверяет
  root peer. Это реальный kernel boundary, не подстановка peer_uid.
- Worker и portal не читают config/journal, не заменяют socket и не записывают
  broker code. Permission checks выполняются отдельными nonroot процессами.
- Transport thread штатно завершён, writer reaped, временное root tree удалено.

`systemd-analyze verify` в WSL systemd255 выполнил статическую проверку точных
временных копий broker.service/socket: exit0, stdout/stderr пустые. Только для
разрешения dependency добавлен временный stub x-ui.service с ExecStart=true.
Units не установлены и не запущены; статическая проверка не принимает
CapabilityBoundingSet, namespaces, IPAddressAllow, ProtectSystem/Home или DBus.
Broker/lab/unit SHA256 в evidence связывают результат с exact исходниками.

## Повторение

На Windows из корня репозитория, только для локального WSL lab:

```powershell
wsl.exe -u root -e /usr/bin/python3 -I -B `
  /mnt/c/Users/Huawei/Desktop/VPN/scripts/13ae-broker-root-boundary-lab.py `
  --report /mnt/c/Users/Huawei/Desktop/VPN/android-poc/app/build/root-boundary-new.json
```

Report должен иметь новое имя; существующие файлы не перезаписываются. Файл
содержит только checks/provenance, без реальных secret/UUID/email/socket paths.

## Следующая граница приёмки

Остаётся actual service sandbox в disposable Linux environment: socket manager
activation, capabilities, чтение proc другого UID, DBus permissions и read-only
native snapshot/WAL при ProtectSystem/Home. Затем production composition,
Reality/native persistence/recovery и target capacity. Ни этот пакет, ни13ad
не разрешают автоматически создать deployment.json с runtime_accepted=True.

Broker suite93tests из13ad не повторялся: production source не менялся. Новая
lab проверена исполнением, AST и exact hashes. VPS не затронут, коммита нет.
Предложение Barry Cache `.context-state/proposals/13ae-broker-root-boundary.patch`
подготовлено отдельно; каноническая память не изменена.

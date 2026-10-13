# 13af — локальная приёмка systemd sandbox

Добавлен `scripts/13af-broker-systemd-lab.py`. В WSL systemd255 выполнена реальная
активация уникального временного socket/service. VPS, production units, broker
source и contracts не изменены. Результат: **21 checks true**, status
`local_sandbox_checks_passed`, runtime_accepted=False.

Evidence: [`evidence/13af-systemd-sandbox.json`](evidence/13af-systemd-sandbox.json).

Service получает ограничения [Service] из подготовленного broker.service.
Для lab заменены ExecStart, StateDirectory/ReadWritePaths и Restart=no;
добавлен RuntimeMaxSec30. Socket создаёт systemd с root:GID1000 mode0660;
FD3 и LISTEN_PID передаёт manager, без подстановки activation в probe.
Production dependencies/conditions/install/restart policy этим не приняты.

Проверены реальные effective/bounding capabilities: только CAP_SYS_PTRACE и
CAP_DAC_READ_SEARCH; NoNewPrivs=1. Production LinuxProcessIdentity читает proc
дочернего sleep другого UID и подтверждает live identity. Это не Xray identity
и не проверка termination/restart настоящего x-ui.

NativeSnapshotReader читает synthetic native x-ui DB в живом worker-owned WAL
под ProtectSystem=strict/ProtectHome=true. Snapshot включает две роли и disabled
policy; UPDATE через mode=ro возвращает SQLITE_READONLY. Запись вне разрешённого
state запрещена; home fixture скрыт; manager создаёт root state0700, запись внутри
работает. Production bounded_command выполняет read-only systemctl show собственного
test unit через DBus и получает его настоящий MainPID. Restart authority не проверялась.

Loopback TCP разрешён. Подключение sandbox через локальный nonloopback адрес
таймаутится с errno11, без accept на тестовом сервере. Контрольные подключения к
тому же endpoint вне sandbox до/после проходят. Начальный harness принимал только
EPERM/EACCES и отклонил этот run; затем добавлены контрольные подключения и наблюдение
accept вместо безусловного засчитывания любого timeout. Внешняя сеть не использовалась.
IPAddressDeny/Allow не ослаблялись. IPv6 и все возможные network namespaces не приняты.

Service/socket остановлены, worker и его sleep reaped; временные state/home
каталоги удалены с проверкой точных уникальных путей. Runtime probe и native fixtures
не используют реальные email/UUID/секреты; evidence содержит только checks/hashes.
Source SHA broker и unit совпадают с13ad/13ae. Production suite не повторялся,
поскольку production code не менялся; lab проверена исполнением и AST/hash.

Следующий этап: объединить настоящий Xray/API/VLESS и production runtime adapter
с этим sandbox, затем native persistence/recovery и полную worker composition.
Не создавать deployment.json runtime_accepted=True по результатам частичного lab.
Коммита нет; каноническая память не изменена. Предложение Barry Cache:
`.context-state/proposals/13af-broker-systemd-sandbox.patch`, не применено.

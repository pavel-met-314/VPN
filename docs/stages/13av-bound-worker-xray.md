# 13av — полная сборка worker с настоящим broker/Xray

Дата: 13.10.2026. Следующий локальный этап после13au. Runtime acceptance закрыта.

Добавлен scripts/13av-bound-worker-xray-lab.py. Runner13ag принимает изменённый
socket path из trusted scenario preparation и optional client group; initial
peer UID берётся из fixture broker configuration. Probe13au получает optional
worker/portal UID из fixture config. Старые defaults1000/1001 сохранены.
Production portal/broker/systemd units не изменены.

## Связанный стенд

Использован существующий pinned Xray26.6.1 archive; archive/binary SHA проверены.
Настоящие localhost VLESS/API/StatsService/echo и root broker работают в disposable
transient systemd sandbox13ag. Broker читает настоящий quota ledger mode=ro и
реальный native snapshot, принимает SO_PEERCRED UID65534 worker/UID1301 portal.

Session fixture создаётся в защищённом /run tree: schema2 preflight manifest,
runtime_accepted=false, root-owned gate/ownership/code и manager sockets.
Worker service nobody/nogroup65534 получает FD3 command socket и использует
_DeploymentSession, _compose_worker, _run_systemd_worker без замены broker RPC.
Настоящие WorkerScheduler, collector, финансовый executor и policy finalizer
используют один pinned gate/ledger; quota WAL удерживается отдельной connection.
Portal child1301 читает WAL через свою session и отправляет typed command.

Native SQLite fixture берётся через SQLite backup из исходной native WAL fixture.
Только эта disposable копия получает служебные updated_at/last_online columns и
future expiry; worker-owned копия становится единым native path broker/executor.
Реальный 3X-UI generator/reload этим не проверяется. Original native writer
используется как parent настоящего Xray для proc generation identity.

RuntimeVerifier и RuntimePolicyReader читают настоящие native bindings/generation
и полный список API users. Для чтения membership используется lab-only ReadApi
wrapper над существующим broker XrayApi parser, с pinned binary capability и
observed omitted-empty-users schema. Он нормализует tuples в контракт verifier
и предоставляет только tags/users. Generic portal XrayReadApi по-прежнему
отвергает omitted empty users; production adapter/installation не активированы.
StatsReader использует обычный XrayReadApi и настоящий StatsService.

Hash manifest аутентифицирует только копию probe code, не весь dependency tree.
Root-owned bound.json содержит только disposable fixture data. Это не готовый
production code package или OS isolation against arbitrary trusted worker code.

## Сбой после native commit

Команда bound-native-commit-command: typed telegram_admin1, extend30 для fixture
с enable=false. Продление сохраняет отключение; runtime enable path не нужен.
Pause hooks существуют только в lab: начальная пауза удерживает accepted inbox;
после настоящего apply_absolute_target pause marker удерживает awaiting_runtime.

[Основной evidence](evidence/13av-bound-worker-xray.json): 30 checks, все true.

- Actual UID/FD3/session, portal read-only WAL и durable accepted inbox.
- Полный scheduler получает ненулевые actual Xray counters и broker подтверждает
  опубликованный committed event (marker создаётся только после published response).
- Native expiry уже увеличен на30days, enable=false, commands awaiting_runtime;
  financial receipt ещё отсутствует. Именно здесь systemd SIGKILL worker main.
- После явного reset-failed/start новый PID получает тот же socket/ledger inode.
  Та же команда проходит настоящий runtime proof и завершается.
- SIGTERM чисто закрывает session и восстанавливает signal handler.
- После следующего clean restart replay completed сохраняет одну receipt и ровно
  один30-day target. Stored final proof verified, обе роли absent.
- Новые VLESS connections отклоняются. Manager удаляет worker socket; временные
  session/runtime/state trees, lab units, echo/native writer/Xray удалены/закрыты.

Первый disposable запуск выявил только неверный UID initial diagnostic client
в общем runner:1000 вместо65534. Связанное восстановление уже прошло, но общий
check остался false. Исправлен scenario UID/group; финальный evidence все true.

## Регрессия и границы

[Повтор13au](evidence/13av-collector-regression.json): 22 checks, все true;
observation age at independent fence9138ms. Native users уже absent после cold
fence, поэтому это timing logical fence, не timed removal reintroduced users.

Windows related: 66 tests, OK, 31 platform skips (35 выполнены).
Linux related: 66 tests, OK, без skips. Проверены composition, collector,
broker_client, systemd_session, deployment/session/ownership и runtime verifier.
AST трёх lab scripts OK. После обоих прогонов list-units xray/bound prefixes пуст.
Hashes/results: [13av-validation.json](evidence/13av-validation.json).

Строгие15s/guard6s и production broker SHA сохранены. Existing sessions переживают
начальное rmu; их termination не доказана. Финансовый recovery проверен только
для отключённого клиента, без auto-enable, payment approval и production billing.
10-account load, Reality, настоящая3X-UI reload, production identity/package/units
и caller activation остаются непринятыми. VPS не изменён; commits не созданы.

Следующий узкий этап — недоступность broker во время awaiting_runtime у полной
session-bound сборки: команда остаётся незавершённой без receipt, затем та же
команда восстанавливается после возвращения broker. Canonical docs/context не
изменены; подготовлен отдельный review-first proposal.

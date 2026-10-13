# 13ag — настоящий Xray/API/VLESS под broker sandbox

Добавлен `scripts/13ag-broker-xray-sandbox-lab.py`. В локальном WSL запущены
настоящий Xray26.6.1 под UID1000 и временный root broker socket/service под
ограничениями подготовленного unit. Финальный результат: **20 checks true**,
`status=local_xray_sandbox_checks_passed`, `runtime_accepted=false`.

Evidence: [`evidence/13ag-xray-sandbox.json`](evidence/13ag-xray-sandbox.json).

## Состав стенда

Pinned archive/binary SHA проверены до запуска. Xray executable root-owned0755,
конфиг и native DB содержат только случайную synthetic identity. Native writer
под UID1000 держит SQLite WAL и является отдельным родителем Xray; API CLI
принадлежит broker service, поэтому discovery не путает его с сервером Xray.
API и два VLESS inbound слушают только loopback на временных портах. TCP/security
none; outbound разрешает только точный loopback echo endpoint, остальные назначения
blackhole. Reality/443/настоящая панель здесь не используются.

Systemd manager создаёт socket root:GID1000 mode0660 и передаёт FD3/LISTEN_PID.
Service использует NoNewPrivileges, ProtectSystem/Home, PrivateTmp, bounding
capabilities, network restrictions и resource limits из broker.service.
Effective/bounding capabilities точно CAP_SYS_PTRACE + CAP_DAC_READ_SEARCH,
NoNewPrivs=1. Lab заменяет ExecStart, StateDirectory/ReadWritePaths и Restart=no;
добавляет RuntimeMaxSec40. Units имеют уникальные имена; используется --collect.
Production dependency/condition/install/restart policy не проверяются.

В service работают настоящие production LinuxProcessIdentity, XrayApi,
NativeSnapshotReader, XrayRuntimeAdapter, Broker, root journal, Endpoint и
BrokerSupervisor. Native DB schema/данные synthetic, но её чтение/WAL настоящие.
Quota source/target injected: это не полная LedgerSource/worker composition.
Native enable=False при initially present runtime users — намеренная подготовка
тестовой fixture, не production enable/recovery или согласованная платёжная политика.

## Что подтверждено

- До удаления оба runtime пользователя присутствуют; два VLESS streams открыты.
- Broker durably reserve выполняет disable_new через настоящий API; replay той
  же action возвращает replayed. Broker get выдаёт полное подтверждение absent
  для primary/reserve, стабильную generation/native policy. Termination не заявлен.
- Новые VLESS соединения на обоих inbound отвергаются; два уже открытых streams
  продолжают echo. Generation не изменилась, native policy не изменилась.
- Cold fence повторно применён, logical fence active; production supervisor
  отвечает настоящему worker UID1000 через socket, клиент подтверждает root peer.
- SIGTERM через stop тестового unit завершает supervisor с освобождением journal.
  Socket/service остановлены; Xray/native writer и echo thread завершены/reaped.
  Временные config/native WAL/runtime tree и state удалены после остановки процессов.

Первый run обнаружил ошибку стенда: diagnostic client был запущен root вместо
worker UID, и Endpoint правильно отказал. Этот run failed, не принят; он сохранён
отдельно в `evidence/13ag-xray-sandbox-root-client.json`. После запуска клиента
с UID/GID1000 пройдено18 checks; финальный run с двумя дополнительными cleanup
checks дал20/20. Broker ACL и production code не менялись.

## Проверки и следующие ограничения

Lab выполнена целиком; AST и source SHA evidence проверены. Hash включает сам
runner, broker, используемые13z/13ae/13af helpers и broker.service. Production
source/units/contracts не менялись; suite93tests из13ad повторно не запускался.
VPS не затронут, реальных конфигов/секретов/deployment manifest не создавалось.

Остаются native persistence/recovery и возврат после restart/external reload,
настоящая quota ledger/worker/caller composition, строгие15s при10accounts уже
под этим sandbox, Reality и target VPS capacity/failure acceptance. Этот20-check
run не доказывает всё перечисленное и не разрешает runtime_accepted=True.

Коммита нет. Предложение Barry Cache:
`.context-state/proposals/13ag-broker-xray-sandbox.patch`, подготовлено отдельно,
не применено. Каноническая память не изменена.

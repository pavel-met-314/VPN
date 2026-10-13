# 13ac — реальный lease expiry и конкурирующие клиенты

Дата: 2026-10-12. Продолжение [13ab](13ab-broker-budget-fix.md).
**12 функциональных проверок прошли; строгий физический deadline 15 s не принят.**
Изменены lab scripts, ожидание остановки BrokerSupervisor и два focused tests.
VPS, services/firewall/рабочие конфиги, portal code и contracts.md не менялись.

## Стенд

Команда в непривилегированной Linux-сессии из корня checkout:

```bash
python3 -B scripts/13z-broker-linux-lab.py --accounts 10 --lease-supervisor \
  --archive /path/to/Xray-linux-64.zip --report /path/to/new-result.json
```

`scripts/13ac-broker-lease-lab.py` — helper этого стенда, не самостоятельный CLI.
Архив/binary — тот же exact official Xray26.6.1 из 13z/13ab. Только localhost:
два VLESS TCP inbound, API и echo. UUID/email синтетические, в отчёте отсутствуют.
Реальные Broker, LedgerSource на временной SQLite, durable complete observation
events/checkpoints, journal, /proc identity, API, UnixTransport/SO_PEERCRED,
BrokerSupervisor и VLESS соединения. Native reader остаётся fixture.

Девять аккаунтов finite=100; десятый unlimited=0. Сначала reconcile через
реальные absent memberships/disabled fixture policy очищает cold logical fences.
Затем оператор стенда добавляет synthetic users в собственный Xray через adu:
[официальный код команды](https://github.com/XTLS/Xray-core/blob/v26.6.1/main/commands/all/api/inbound_user_add.go).
Это подготовка разрешённого состояния стенда, не production enable/recovery.
Успех adu проверяется полным чтением users; его stdout не публикуется.
Native fixture policy остаётся disabled — real paid/native policy composition
этот сценарий не принимает. После открытия 20 живых streams новые complete
observations записываются в ledger и публикуются, затем новые observations прекращаются.

CLI и Xray имеют разных родителей, как broker и 3X-UI в production:
disposable Python parent владеет только Xray, relay SIGTERM и reap ребёнка.
Первый вариант с общим родителем ошибочно позволял generation discovery видеть
одновременно API CLI и Xray. Исправлена topology fixture; проверка identity
в production broker не ослаблялась. Cleanup касается только owned process group.

Unix socket принадлежит локальному UID/GID, mode0660. В helper заменена ТОЛЬКО
root listener ownership/ancestor validation на проверку локального UID/socket.
Остальные framing/peer UID/ACL/endpoint/supervisor операции настоящие.
Это не приёмка root ownership, systemd activation или другого portal UID.

## Конкуренция и результат

Клиент через Unix socket чередует generation и replay последнего event ID.
За итоговый run: 599 успешных ответов, включая 248 replay, 102 unavailable
(fence priority/stale rejection), ноль transport errors. Другой клиент отправляет
один байт неполного header примерно на возрасте observation13.5s; FRAME_TIMEOUT
подтверждён при продолжающейся обработке fence. Новые VLESS подключения ко всем
18 finite roles проверяются регулярно, с сохранением last-success/first-denial
intervals. Timeout/refused не засчитываются как доказательство deny.

Все 12 checks true:

- 18 finite roles были доступны, затем отвергают новые соединения.
- Logical fences active и runtime memberships absent для всех finite accounts.
- Replay не изменил monotonic expiry ни одного lease.
- Реальные peer requests/replay обработаны, incomplete frame получил timeout.
- Уже открытые 20 streams продолжают echo; unlimited принимает новые соединения.
- Generation не изменилась, общего restart нет; supervisor жив в момент deny.
- Штатный shutdown завершился без живых потоков и с освобождением ownership.

Итоговое evidence: [`evidence/13ac-lease-supervisor.json`](evidence/13ac-lease-supervisor.json).
First denial age **15.124 s**, last denial age **17.144 s** относительно последнего
valid_at, то есть **2.144 s после stale threshold** для последнего role.
Last success после 15 s также записан в intervals: это подтверждённый оставшийся
доступ, а не только задержка обнаружения уже закрытого соединения.
Измерения являются наблюдениями данного run, не universal latency guarantee.

Два предшествующих topology-correct run дали last denial17.145s и17.208s.
`all_denied_by_15_seconds=false`; CLI заканчивается ненулевым кодом,
status=functional_passed_timing_unaccepted. Это ожидаемый отказ строгой timing
приёмки, а не PASS. `runtime_accepted=false`, acceptance manifest не создаётся.
Broker, lab и helper SHA в evidence связывают результаты с exact исходниками.

## Исправленный shutdown defect

Повторный run выявил intermittent shutdown error: fence cycle может занимать
5s, но supervisor ожидал thread только1s. Во время штатного stop callback
иногда ещё работал; ownership правильно не освобождался, но stop был ошибочным.
Supervisor теперь ждёт FENCE_CYCLE_SECONDS+1, то есть6s. После timeout остаётся
проверка is_alive и запрет release. Budget не делает произвольный callback bounded.
Tests подтвердили ожидание compliant1.2s callback и сохранение ownership при
blocked callback после deadline; тестовый поток затем явно освобождается/reaped.

Broker suite: Linux **83 tests OK**, Windows **83 tests OK /13 skipped**.
AST/evidence hashes проверены. Portal suite не повторялся: portal code не менялся.
Root units имеют TimeoutStopSec10; полный transport+callback+shutdown под этим
лимитом, service capabilities/ACL/DBus/proc/WAL ещё требуют отдельной приёмки.

## Решение о гарантии времени — для тимлида

Текущий A12.22 требует deny после >15000ms без valid observation. Проверка stale
после истечения lease и последующий последовательный rmu обход не обеспечивают
физическое закрытие к этому моменту. Порог обнаружения и срок завершения нельзя
молча считать одной гарантией или менять 15s на20s без решения тимлида.

Вариант A (рекомендуется для сохранения строгого safety срока): enforce deadline
равен valid_at+15000ms. Enforcement планируется ЗАРАНЕЕ с запасом на lock,
допущенный runtime action, обход, CLI cleanup и scheduling. Доступ может закрываться
до момента stale. Нужен отдельный reason для этого guard, согласованная семантика
fresh observation/recovery и measured capacity/admission rules, чтобы долгий
action не съедал запас. Размер запаса этим пакетом не утверждён: просто5s недостаточно
обосновать при уже допущенном4s action. Нельзя ослаблять identity/proof ради срока.

Вариант B: сохранить15s как stale threshold, отдельно утвердить maximum deadline
физического enforcement, например target20s для десяти аккаунтов. Это ослабление
срока physical deny; текущий успешный run17.144s не доказывает target20s при отказах
или конкурирующем runtime action. Требуются admission/capacity tests и явное
изменение контракта, до этого release gate остаётся closed.

Ни один вариант не разрешает общий restart для stale, bypass broker или enable
при unknown proof. Выбор и изменение reason/deadline semantics утверждает тимлид
согласно team-manifest.md, правило4. До решения contracts.md и production timing
не меняются. Root/VPS/Reality/3X-UI persistence/recovery ещё не приняты.

Коммита нет. Предложение Barry Cache:
`.context-state/proposals/13ac-broker-lease-supervisor.patch`, не применено.

# Общий worker и командная политика — архитектурный пакет

Дата: 11.10.2026, Europe/Moscow. Основание: утверждение тимлида следующего
локального этапа, отдельного UID worker и проекта restart-пути для termination.
Контракт: contracts.md A12.22. Статус: архитектура зафиксирована; production
реализация и VPS установка не выполнены. Исполнитель архитектуры — основной
чат, без субагентов. Production-код реализует назначенный тимлидом разработчик.

## 1. Результат этапа и рабочая точка

Разработчик сдаёт одну локальную композицию: durable command transport,
worker, enforcement broker, завершение intents, общие factories/read view
и routing текущих callers. Проверки выполняются на synthetic SQLite и Linux
стенде. До приёмки код не включается для user02 и не устанавливается на VPS.

Установлены только observer user02 и generation-read helper, а также ранее
backend safe refresh 0.1.0.9. Shadow package не равен текущим локальным modules.
Reserve выключен, user02 связан только с primary. Root shadow.db не является
production authority. Этот этап не создаёт binding, не меняет UUID/limitIp,
Reality, версии Xray/3X-UI, firewall, Android и release artifacts.

## 2. Composition и владение

```text
HTML admin / Telegram bot / Mini App     billing_cron
                |                           |
        проверенный human principal    system expiry trigger
                +-------------+-------------+
                              |
                  Unix command socket / inbox
                              |
                    family-quota worker
              collector / commands / intent executor
                  |             |             |
              quota.db       XuiAdmin     runtime broker socket
                  |             |             |
         read-only snapshot   x-ui.db   root-owned broker + action journal
                  |                           |
          общий access view             фиксированный Xray API / restart
```

Предлагаемые deployment paths (не созданы):

| Ресурс | Владение / доступ |
| --- | --- |
| `/opt/family-quota-worker` | root-owned код; worker read/execute |
| `/etc/family-quota/worker.json` | root:family-quota 0640, mappings/allowlists/paths; без bot token и session_secret |
| `/var/lib/family-quota` | family-quota:family-quota-read 0750 |
| quota.db, WAL/SHM | worker RW, reader group R; portal без записи в каталог/файлы |
| `/run/family-quota` | root-owned parent, заранее созданные lock/socket entries |
| `command.sock` | listener создан systemd socket unit, передан worker; family-portal разрешён ACL |
| `project.lock` | один root-owned inode, группа участников с RW для lock; каталог без их rename/unlink |
| `/usr/local/libexec/family-quota-broker` | root:root, stdlib-only privileged code, без импорта portal |
| `/etc/family-quota/broker.json` | root-owned фиксированный operation/account/role allowlist |
| `/var/lib/family-quota-broker` | root-only action receipts/freshness fence |
| `broker.sock` | root-owned listener; family-quota operations, family-portal только snapshot |

Worker unit использует User=family-quota, NoNewPrivileges=true,
ProtectSystem=strict, ProtectHome=true, ограниченные ReadWritePaths,
AF_UNIX и только необходимый numeric loopback API. Broker отдельный root
service с собственным ограниченным filesystem/network/capability проектом;
не копировать capabilities observer без анализа restart потребностей.
Restart=on-failure worker не заменяет независимый stale контроль.

Command listener создаёт root-managed family-quota-worker.socket:
ListenStream=/run/family-quota/command.sock, SocketUser=family-quota,
SocketGroup=family-portal, SocketMode=0660. Worker принимает inherited FD,
проверяя LISTEN_PID/FD type/path; произвольный inherited socket не принимает.
Worker не делает bind/unlink в root-owned parent. Socket unit не обслуживает
протокол самостоятельно: при worker failure client получает timeout/unavailable,
не ложный accepted. Broker listener создаёт root process в том же защищённом
parent. Приёмка проверяет права entries после service/socket restart.

Read-only SQLite reader требует доступных existing WAL/SHM. Проверить доступ
под настоящим reader UID после restart/checkpoint: ошибка даёт unavailable,
не создание sidecars и не временную выдачу RW каталога. Worker и portal
не должны загружать ledger с разных paths/schema versions. Конфигурация
portal содержит explicit migrated accounts и reader/socket paths, disabled
по умолчанию; никаких автоматических discovery по файлам.

Access view дополнительно получает bounded broker snapshot с active fences
и action progress. Root broker status читается через отдельную read-only
operation, разрешённую family-portal по SO_PEERCRED, без права runtime mutation.
Чтение нельзя вести только через worker: при его смерти broker может поставить
stale fence, которого ещё нет в quota.db. Known broker denial сохраняется;
broker unavailable/несверенный generation/незавершённая action при отсутствии
known denial дают unknown. Для снимков сравниваются account/period/mapping
version/generation и revisions до/после; противоречие не даёт allowed.
Read consumers не снимают fence и не пишут ledger.

Worker получает необходимые права на x-ui.db и bot.db и их SQLite journals
через конкретный согласованный ACL набор, не root и не широкую запись в /etc.
Новый code directory root-owned. Финансовые и session таблицы bot.db остаются
в той же БД; отдельный UID не даёт table-level защиты от trusted portal writers.

## 3. Транспорт и авторизация

Operations и внутренние формы (схема, не production implementation):

```text
submit: schema_version, operation, command_id, account, action,
        principal={kind, subject}, days, payment_request_id
get:    schema_version, operation, command_id
snapshot: schema_version, operation, account

response: schema_version, status, command_id?, command_state?, result?, error?
status: accepted | pending | completed | blocked | conflict | unavailable
```

Requests не содержат email, UUID, tags, inbound IDs, expiry, enable, paid,
filesystem paths или аргументы root-команд. GET response возвращает только
санитарные status/policy/usage, а не весь prepared/execution объект.
Snapshot не содержит внутренние fingerprints/credential bindings.
Cap request/response 16 KiB, один length-prefixed JSON на соединение;
connection/frame deadline 2 s, bounded queue/connections, никаких silent
truncation. Accepted означает только durable inbox; операция исполняется
после возврата ответа. Poll результата вне event loop и без user request lock.

Portal socket peer — family-portal. Auth адаптер получает Telegram principal
из validated initData или bot update; HTML principal из cookie require_admin.
Worker проверяет allowlist повторно. Caller не принимает principal из тела
публичного HTTP-запроса. Это доверенная процессная граница: worker доверяет
авторизованному portal process в вопросе человеческой идентичности.

Cron работает как trusted portal caller и может отправить только
system/billing_cron expiry reconciliation. Worker сам сверяет текущий paid,
expiry и native state; сообщение cron не предоставляет произвольный disable,
enable или financial operation. Системный principal не записывается в
Telegram admin_chat_id. Worker дополнительно сам планирует expiry reconciliation,
потому что почасовой cron не обеспечивает своевременную policy enforcement.

Human actions: require_payment, set_free, extend, approve_payment, disable,
reconcile_access. HTML сохраняет только прежние require/free controls;
новую кнопку восстановления можно добавить лишь в согласованную admin
поверхность, без произвольного reset/quota recovery. Approve доступен Telegram
админам как раньше. reject_payment остаётся отдельной идемпотентной store
операцией без Xray side effect; claim/approve конфликтуют транзакционно.

Principal входит в identity command/receipt. Для portal/system новые receipts
используют typed principal, а не integer sentinel. Старые numeric actors и
старые receipt JSON сохраняются неизменёнными, для replay используется их
историческая сериализация. Нельзя пересоздать receipt с новой JSON формой
или приписать system права человеческого actor. Подробные DB миграции
реализуются в commands/store слоях с неизвестной schema → отказ.

HTML CSRF: signed session-bound operation token + origin check; token содержит
action/target/operation id, время действия; повтор того же token не меняет ID.
Mini App использует существующий Idempotency-Key. Bot command_id определяется
из update/callback id, action и account; не из времени повторной обработки.
Cron operation id определяется текущим expiry/policy revision. Worker
возвращает конфликт на повтор с другой identity, в том числе другим actor.
Секреты/CSRF token/исходный initData не сохраняются в журнале quota.

## 4. Приём команды и финансовая совместимость

1. Validate frame, peer/principal/action/account и trustworthy mapping.
2. Под gate сохранить inbox identity и accepted; это durable граница HTTP
   retry. Pending inbox виден в apply_pending, но расход не меняет.
3. Worker перечитывает account/native/source fingerprint; claim заявки
   привязан к inbox command до prepare. Crash после claim допускает только
   recovery того же владельца/command; чужой processing claim не захватывается.
4. Prepare сохраняет рассчитанный financial target один раз, затем existing
   executor применяет абсолютный target и проверяет runtime/policy receipt.
5. Human completed отдаётся только после command confirmed. При target
   enable=False response сообщает сохранённый срок и заблокированный доступ;
   уведомление не обещает «VPN восстановлен» по факту финансового commit.
6. Lost response восстанавливает тот же inbox/command/admin action. Worker
   не отправляет Telegram; текущий notifier после результата остаётся best
   effort. Процессный crash может потерять уведомление, что не отменяет оплату.

Финансовый command journal остаётся в quota.db; inbox accepted/preparing
не выдаётся за existing prepared. Один активный financial command на account
сохраняется. Internal safety intents обслуживаются независимо от финансового
busy, чтобы зависшая оплата не блокировала выключение exhausted/stale.
Safety target может только уменьшить enable, не менять expiry/paid/counters.
Совместимость accepted inbox и executor self-pending exemption требует
явного совпадения command_id; нельзя исключить все pending аккаунта.

## 5. Gate, планировщик и deadlines

Все worker mutations quota.db и migrated XuiAdmin writes используют один
WorkerGate. Legacy project x-ui mutation/restart также входит в этот gate,
выполняет проверку explicit migrated account guard и не обходит worker при
unavailable. Это cooperation, а не защита от внешней панели.

Порядок: project gate → короткая quota transaction → commit → bounded
XuiAdmin/CLI/broker operation → отдельная quota transaction. SQLite locks
никогда не удерживаются через RPC. Broker не получает project gate и не
делает обратный callback в удерживающий gate worker. Его runtime lock
сериализует обычные apply с независимым stale fence.

Poll target 5 s. Worker исполняет одну bounded command стадию за проход,
затем проверяет overdue collector/tick/expiry. Не держать gate на полный
цикл многих proof/restart/retry, как это возможно у текущего synchronous
QuotaEntry/QuotaExecutor. Accepted submit/get не ждёт runtime окончания.
Длинный broker action запускается отдельно: worker durable reservation,
release gate, poll broker status, затем re-acquire gate и заново сверить
period/fingerprint/reasons; старый target не повышается автоматически.

Собственные CLI deadlines и global operation budget учитывают generation
read до/после. Сумма отдельных timeout не заменяет global deadline.
Потеря valid observation >15 s остаётся stale независимо от выполняемой
команды. Нельзя освежать valid_at по worker heartbeat или receipt.

## 6. Runtime broker и независимая защита finite account

Root broker нужен для фиксированного generation read и x-ui restart; он
не пишет x-ui.db, не вызывает произвольный Python/systemctl и не читает
bot token/session_secret. Runtime API adapter вызывается только с approved
binary/endpoint/role mapping. Mutating operation names/schema здесь не
угадываются: подтвердить установленную версию до включения adapter.

Интерфейсы broker: generation, reserve_action, get_action, snapshot, apply_disable_new,
restart_terminate, publish_observation, reconcile_fence. Переданные paths,
service names, email/UUID/raw config запрещены. Account/action_id/target_hash
сверяются с root-owned allowlist и durable worker request. Response/error
санитарные; private internal bindings никогда не попадают в response.
Root broker socket принимает family-portal только для snapshot; mutation,
generation и action journal доступ разрешён только worker UID. Поэтому
socket ACL предоставляет portal соединение, а operation ACL внутри broker
обязательна; файловый режим сам по себе не различает read/mutation.

Action journal broker root-owned, с записью reservation до side effect.
Identity включает operation, immutable target hash, frozen intent IDs,
expected old generation. Worker и broker replay не запускают второй restart.
Crash до reservation не имеет действия; после reservation действие может
быть неизвестно. Даже если старый generation ещё жив, это не доказательство
отсутствия уже запущенной restart job. Требуется ручная сверка, не новый ID.
Crash после действия проверяется по process identity и target membership.

Finite lease контролируется broker независимо от worker. Publish принимает
только referenced durable complete stable observation; broker read-only
сверяет account/period/revision/valid_at и текущий generation, не верит
переданному future timestamp. Повтор revision не сдвигает deadline.
Persisted wall timestamp сопоставляется с monotonic deadline на текущем boot;
после broker restart свежесть сначала заново проверяется, до этого finite
enable запрещён. Backward/future clock и generation unknown — unavailable.

При >15000 ms broker ставит собственный durable stale fence и адресно
запрещает новые runtime подключения обеих ролей без общего restart. Fence
не снимается новым heartbeat. Worker при возврате идемпотентно импортирует
broker receipt как stale reason/intent и может выполнить reconcile_access
после полного fresh observation и policy проверки. Broker не пишет quota.db.
Worker enable requests проходят broker и не могут пересечь active fence.
Runtime DB enable не объявляется VPN allowed без final proof.

Если API removal не поддерживается или полное absence proof невозможно,
status unavailable, finite activation запрещена. Unlimited при одном stale
не отключается. Непрерывность observer не является доказательством finite
fail-closed. Отказ самого broker не гарантирует runtime выключение; отдельная
service liveness проверка и startup reconciliation обязательны, общее
автоматическое аварийное restart по такой ошибке не разрешается.

External panel может изменить runtime вне broker. Broker повторяет fence
проверку на новых поколениях и во время stale; fingerprints/CLI membership
различают drift. Окно обнаружения не объявляется мгновенной гарантией.
Production приёмка должна измерить этот сценарий; квота остаётся с задержкой.

## 7. Intents и отдельный termination proof

Сначала crash-safe migration intents states/pending predicate, затем executor.
Mapping states: pending → applying → awaiting_new_connections →
awaiting_termination (если требуется) → done; blocked/superseded имеют
durable reason и action reference. Superseded считается settled лишь после
сверки отсутствия непроверенного side effect. Старые pending не теряются.

Перед исполнением проверяются текущие period, reason, fingerprint и роли.
Аккаунт без причины не получает старый disable; смена revision от poll не
является отменой. Уже начатое действие сначала reconciled по receipt.
Known deny остаётся deny при pending; cleared reasons + pending дают unknown.
Financial confirmed не освобождает intent и не разрешает доступ сам по себе.

Restart batch применяется только к уже durable disabled targets и причинам
quota/manual/billing/expiry. Одна и та же generation может быть общим old
generation для нескольких frozen intents. Proof не распространяется на
intent, возникший после reservation. Final observation перед planned restart
сохраняет последний измеренный расход; ошибка сохраняет accounting_gap,
не отменяет уже необходимый safe disable и не выдумывает аварийный хвост.

TerminationProofV1 (внутренний санитарный объект):

```text
schema_version=1, action_id, target_hash, intent_ids,
old_generation, new_generation, old_process_identity_gone,
checked_at, roles_checked, disabled_membership_verified,
policy_verified, existing_sessions_terminated
```

Требования: broker recorded old generation; независимый reader подтвердил,
что старый approved Xray process identity отсутствует; new generation
стабильный и отличается; все expected roles absent/inactive; XuiAdmin policy
совпадает с disabled target до/после RPC; proof свежий ≤5 s. Timestamp future,
PID reuse, wrong UUID, полный список unavailable/{} и drift отвергаются.
Этот proof означает прекращение сессий старого процесса, не отсутствие
всех будущих packets/буферов у телефона и не гарантированную длительность
восстановления. Synthetic стенд отдельно измеряет прерывание старых передач.

Для stale intent proof только new-connections. Его done не снимает stale
reason/fence и не объявляет existing_sessions_terminated=true.
Quota/manual latch не снимает ни command completed, ни intent done.

## 8. Reconcile access

Не менять утверждённый financial target после оплаты. Если срок сохранён,
но enable=False, отдельная команда восстановления содержит identity и
expected disable ownership: account, reason, producing action/intent и
период. Worker подтверждает fresh observation, подходящий paid/expiry,
отсутствие quota/manual/native depletion, settled safety actions и drift.
Только подтверждённые billing/expiry/stale причины можно устранить.

После durable reconciliation сохраняется отдельный абсолютный enable target,
runtime apply/verifier и broker fence reconciliation. Read allowed только
после всех proof и финальной проверки snapshot. Если новая причина возникла
между prepare/apply, enable отменяется/понижается. Native disable без
ownership не «лечится»; manual recovery, новый период/reset и увеличение
лимита не добавляются этим пакетом.

## 9. Точные области реализации

| Исполнитель/область | Файлы и минимальные обязанности |
| --- | --- |
| Архитектор | contracts.md A12.22 и этот документ; без production-кода |
| Назначенный разработчик transport/composition | новые portal/app/quota_transport.py, quota_worker.py, quota_composition.py; reader/client factories и explicit disabled config в config.py/config.example.yaml |
| Тот же назначенный исполнитель state/recovery | quota_commands.py, quota_store.py, quota_reader.py, quota_entry.py, quota_executor.py, quota_policy.py, quota_runtime_apply.py; новый quota_intents.py; typed principal/inbox/intents migration и bounded стадии |
| Policy/store adapter | telegram_store.py, admin_service.py; receipts/recovery, quota command result и безопасные уведомления |
| Caller integration | main.py, client_api.py, tg_admin.py, telegram_bot.py, billing_cron.py; transport/read injection, migrated guard, общий gate legacy DB mutations/restart |
| Read display | connections.py, quota_service.py, dashboard.html, billing_blocked.html; ledger total/quality отдельно от native up/down; неизвестность не отображать как ноль |
| Xray adapters | xui_admin.py только согласованные capture/absolute write и guard hooks; quota_runtime.py/quota_runtime_adapters.py отдельные typed proof, unavailable mutating adapter до подтверждения schema |
| Privileged code/install project | новый scripts/family-quota-broker; новые scripts/systemd/family-quota-worker.service, family-quota-worker.socket и family-quota-broker.service; installer/manifest/backup plan scripts/13y-worker-package.py |
| Проверки | новые portal/tests/test_quota_transport.py, test_quota_worker.py, test_quota_intents.py, test_quota_composition.py; нужные existing quota/admin/API/delivery/cron tests; scripts/tests/test_quota_broker.py |

Тимлид назначает исполнителя явно; автоматическое создание разработчиков
или новых чатов не разрешено. Изменение сигнатур оформляется минимальными
diff перечисленных callers. Иных модулей/новых зависимостей не добавлять
без согласования. Existing quota logic переиспользуется; role maps встраиваются
по account, чтобы user02 primary-only не выдавался за dual binding proof.
При добавлении reserve меняется trusted mapping version, pending commands
проходят сверку, никаких silent исключений отсутствующей обязательной роли.

## 10. Минимальная приёмка

1. Transport: native AF_UNIX peer UID/ACL на Linux, malformed/duplicate/extra
   JSON/oversized/incomplete frame/slow client, queue cap, чужой actor/account,
   unauthenticated HTTP до вызова transport, CSRF, replay/conflict после crash.
2. Writer ownership: portal reader UID не пишет quota.db/sidecars и не
   создаёт missing ledger; process crash освобождает shared gate; нельзя
   подменить inode/socket. Legacy methods migrated account guard срабатывает
   и при отсутствующем worker, native fallback запрещён.
3. Finance: lost submit/claim/prepare/Xui commit/policy receipt/admin result;
   concurrent approve; same account busy; старые receipt/payload неизменны;
   approval сохраняет paid; HTML/cron без искусственного Telegram actor.
4. Intents: old pending migration/crash, одинаковый disable replay, period
   change/supersession, новые причины, disable parallel pending finance,
   batch только frozen IDs; action reservation crash не даёт второй restart.
5. Runtime: primary-only и dual-role accounts, disabled reserve, empty list
   schema, full absence/presence, wrong UUID/type, drift панели, stale proof,
   generation change/PID reuse; files/is-active не заменяют runtime proof.
6. Termination: настоящий Xray на isolated Linux и synthetic peers передают
   длинные потоки; после disabled target/restart старые процессы/передачи
   прекращены и новые подключения не проходят на обеих ролях. Зафиксировать
   перерасход/latency; byte-exact и отсутствие аварийного хвоста не обещать.
7. Liveness: collector error/kill/hang, worker kill/hang с удерживаемым gate,
   broker restart/недоступность, clock rollback/будущий valid_at; >15 s stale
   finite запрещает новые подключения без общего restart; unlimited не
   блокируется только по stale. Отложенный enable не пересекает fence.
8. Recovery: paid срок с enable=False; billing/expiry/stale восстановление,
   manual/quota сохраняются; подмена ownership/drift даёт отказ; crash на
   каждой стадии восстановления не открывает доступ по старому snapshot.
9. Callers: portal/API/QR/подписки/Mini App/бот/cron дают одно решение и общий
   ledger used для migrated account; другие аккаунты остаются legacy;
   safe refresh, owner очереди, VpnProfile IDs и manual Clash неизменны.

Windows unittest проверяет store/transport codec/composition с synthetic
adapters; ACL/Unix socket/root broker/systemd и termination требуют Linux.
Mocks не считаются проверкой runtime capability. VPS probes и трафик
пользователя в эту локальную приёмку не входят.

## 11. Будущий VPS пакет, backup и откат

После локальной приёмки разработчик предоставляет точный manifest/SHA
code/config/unit/helpers, required ACL diff и rollback preview. До этого
никакого scp/install/start/restart/изменения sudoers/firewall на VPS.
Generation helper уже установлен для family-portal; новое приложение broker
не приписывает себе это право. Root-owned broker вызывает только fixed helper
напрямую. Код и Python modules broker не размещают в writable portal path.

До отдельно разрешённого изменения: fresh safe SQLite backup x-ui/bot/visits,
production quota.db/inbox и broker journal (если уже существуют), согласованные
config/code/units/ACL; off-site hash/integrity. Отсутствующий новый ресурс
помечается absent, не создаётся ради backup. Старые архивы сохраняются.
Перед cutover сравнить текущие серверные файлы, не копировать весь WIP.

Установка сначала с production/migrated/enforcement flags disabled и без
смены доступа. Старый shadow observer сохраняется отдельно. Новый ledger
получает самостоятельный согласованный stable L/R boundary; shadow snapshot
не копируется как authority. Cutover user02, reserve binding/firewall,
finite synthetic VPS probe и phone acceptance — отдельное решение.

Откат до cutover возвращает только новый deployment пакет. После cutover
сначала сохранить deny/fences, authoritative used/latch/intents и текущие
financial receipts, прекратить выдачу reserve. Нельзя включить legacy enable
path для migrated blocked аккаунта или вернуть stale DB поверх новых оплат.
Если безопасная обратная миграция расхода не доказана, аккаунт остаётся
явно deny/unknown; worker/broker выключают лишь после отдельного согласованного
плана сохранения запретов. Обратный перенос ledger в native не автоматизируется.

## 12. Проверка архитектурного пакета

При восстановлении контекста в этом чате прошли 235 portal unittest и
4 standalone generation-helper tests; это baseline до данного документа,
не тест отсутствующей worker/broker реализации. Off-site backup hash совпал
с санитарным evidence. VPS/Android в чате не проверялись.

Архитектурные критерии проверены по existing interfaces: typed principal
потребует изменения numeric actor adapter; synchronous entry держит gate
через весь executor; intents пока не имеют executor; installed read helper
не предоставляет restart и несовместим с sudo из NoNewPrivileges unit;
read-only membership не доказывает termination. Эти изменения явно входят
в пакет, existing code не объявляется соответствующим A12.22 автоматически.

Неопределённые runtime capabilities (mutating RPC и полная empty schema)
являются обязательными проверками разработчика, а не разрешением менять
версии Xray/3X-UI. Независимый finite fence требует отдельной Linux приёмки.
Следующий шаг тимлида — назначить реализацию этого пакета по A12.22.

## 13. Первый локальный пакет реализации — command entry

11.10.2026 тимлид разрешил перейти в роль разработчика. Реализован только
приём команд: `portal/app/quota_transport.py` и отдельные тесты
`portal/tests/test_quota_transport.py`. Production factories не подключены.

- Типизированные principal: Telegram admin, portal admin, billing cron.
  Peer UID проверяется по Linux SO_PEERCRED; actor/account проверяются
  отдельно по настройке trusted caller. Проверка HTTP/Telegram credentials
  остаётся обязанностью будущего caller adapter.
- Inbox создаётся атомарно только внутри существующего ledger, под shared
  WorkerGate. Accepted возвращается после commit. Повтор идентичного
  command ID сохраняет запись; изменение payload даёт conflict.
- JSON protocol v1: submit/get/snapshot, length-prefixed frames до 16 KiB,
  deadline до 2 s, bounded concurrent connections. Сервер принимает готовый
  listener; systemd adapter проверяет inherited descriptor и metadata,
  не создаёт fallback socket. Клиент не выполняет автоматические retries.
- Payload не содержит native targets/expiry/credentials. Errors санитарные,
  ответы клиента строго проверяются; get сообщает только pending.
- Snapshot объединяет ledger pending с inbox, но без broker всегда
  unavailable: known deny остаётся denied, остальное unknown. Allowed
  этим пакетом не выдаётся.

Проверки: Windows `unittest discover -s portal/tests -p test_quota_*.py -q`:
151 тест, OK, 8 Linux-only skipped. WSL Ubuntu 24.04
`unittest discover -s portal/tests -p test_quota_transport.py -q`:
22 теста, OK. Использованы существующие Python environments, без зависимостей.
Проверены реальное завершение subprocess до/после commit, competing processes,
повтор после потери socket response, peer UID, frame limits, deadline и
отказ без создания отсутствующего ledger. Linux socket tests работают
с временным listener обычного UID; positive systemd activation и deployed
ACL отдельного worker UID ещё не проверены.

Ограничения: inbox пока хранит только accepted и не имеет consumer/terminal
transitions. Одна незавершённая запись на аккаунт блокирует следующую;
общая очередь ограничена. Executor/collector/broker, typed financial receipt
migration, legacy writer gate, portal/bot/cron callers, unit/ACL deployment
и termination proof остаются следующими пакетами. Existing QuotaSnapshotReader
не подключён к inbox: интеграция чтения требуется до production cutover.
VPS, runtime и данные пользователей этим локальным пакетом не изменены.

## 14. Второй локальный пакет — consumer и executor stages

11.10.2026 по команде «Следующий шаг» добавлен `portal/app/quota_worker.py`
с `InboxWorker` и адаптером существующего `QuotaExecutor`. Inbox получил
schema v2 и состояния accepted → preparing → executing → completed/blocked.
Миграция v1 атомарная, сохраняет исходный payload/accepted timestamp;
неизвестная schema не заменяется. Ограничения раздела 13 о полном отсутствии
consumer/terminal transitions относятся только к первому пакету.

Один `tick` выполняет подготовку либо одну executor стадию, после чего
освобождает shared gate. Выбор round robin не позволяет одному ожидающему
аккаунту заблокировать все остальные. SQLite transaction не удерживается
через backend calls. `QuotaExecutor.step` использует одну итерацию existing
state machine; прежний `run` по умолчанию сохраняет бюджет 6 итераций.
Это ещё не global deadline и не независимый runtime broker scheduler.

При восстановлении preparing сначала читается существующий financial
journal, затем сверяется immutable identity. Повтор не вычисляет новый срок.
Confirmed journal после потери ответа восстанавливает completed inbox без
повторной финансовой операции. Fresh inbox не может присвоить ID ранее
существовавшего legacy command. Completed освобождает аккаунт и active cap;
blocked сохраняет busy. Исторические completed receipts не удаляются.
GET выдаёт только command ID/state и статус pending/completed/blocked,
не prepared/execution/финансовые proof. Snapshot без broker остаётся unknown
либо known denied и никогда не выдаёт allowed.

Совместимый subset backend: Telegram admin extend/require_payment/set_free/
disable с существующим numeric financial actor и настоящим policy finalizer.
Portal/system/reconcile_access/expiry_reconcile/approve_payment остаются
accepted с локальным результатом ADAPTER_NOT_CONNECTED, без native writes
и payment claim. Typed receipt migration и command-owned claim recovery
нужны до их подключения; подставлять фиктивный actor запрещено.
Authorization повторно проверяется на каждой стадии worker.

Проверки: Windows quota suite — 165 тестов, OK (8 Linux-only skipped).
WSL Ubuntu 24.04 worker suite — 14 тестов, OK; transport suite — 22 теста, OK.
Тесты используют временные реальные ledger/x-ui/bot SQLite, настоящий
XuiAdmin/QuotaCommands/QuotaPolicyFinalizer и synthetic runtime proofs.
Проверены receipt, абсолютный target, crash subprocess после подготовки,
потеря подтверждения до terminal inbox commit, schema rollback, gate release,
authorization, account busy и fairness. Synthetic proof не подтверждает
termination реальных сессий или capability runtime на VPS.

Production entry points/units/broker/collector/safety intents/legacy gates
не подключены. Worker не запускается автоматически. VPS и Android не менялись,
коммит не создавался. Следующий локальный пакет: typed financial receipts и
claim ownership/recovery; затем adapters для остальных principal/actions.

## 15. Третий локальный пакет — typed finance и payment ownership

По следующей команде тимлида добавлен `portal/app/quota_finance.py`.
Изменения ограничены financial identity в QuotaCommands/QuotaPolicyFinalizer/
TelegramStore, backend worker и отдельными `test_quota_finance.py`.

Новые commands/receipts содержат `principal={kind,subject}` вместо actor_id;
форматы взаимно исключаются. Структура command table (schema v2) сохраняется:
это новая discriminated JSON identity, а не переписывание historical rows.
Старые numeric payload/result/receipt bytes сохраняются и replay используют
старую сериализацию. New worker composition передаёт typed principal в
typed executor factory; historical numeric commands требуют legacy factory.
System principal не допускается к финансовым операциям.

QuotaFinance явно и атомарно создаёт schema v1 с quota_payment_claims
в существующей bot DB, открываемой mode=rw. Это не auto-migration при startup
обычного TelegramStore. Отсутствующая БД не создаётся; неизвестная schema
отклоняется; version проверяется также перед claim/typed finalization.
Claim identity содержит command ID, account/email mapping, action/days/
request ID и principal. Request ID и command ID уникальны.

Pending → processing и ownership row commit происходят в одной транзакции.
Recovery разрешён только для точной identity; processing без ownership
journal не присваивается даже тому же numeric admin. После claim failure
подготовки не освобождает заявку автоматически: исходная команда повторяет
claim и сохраняет единожды рассчитанный absolute target. Blocked ownership
требует будущего явного recovery/review, без timeout takeover.

Typed policy finalization проверяет command-owned claim, затем атомарно
обновляет billing policy, approved request и receipt. Approve сохраняет
прежний paid/free режим. Legacy release/finalize/resolve и numeric quota
approval не изменяют command-owned request; resolve сериализован с claim,
чтобы проверка pending не пересекалась с новым ownership commit.
Journal/claims/receipts не удаляются и не переписываются.

Backend с подключёнными QuotaFinance и typed factory поддерживает human
extend/require_payment/set_free/disable и Telegram approve_payment, включая
portal principal без вымышленного Telegram ID. HTML UI/Telegram handlers
ещё не подключены к transport. System expiry и reconcile_access остаются
ADAPTER_NOT_CONNECTED: это отдельные safety adapters, не финансовая операция.

Проверки: quota suite Windows 178 тестов, OK (8 Linux-only skipped).
Общий portal suite Windows 284 теста, OK (8 skipped); после него добавлен
тест отсутствующей bot DB и усилено mode=rw открытие, итоговый financial
suite Windows 14 тестов, OK. WSL Ubuntu 24.04 financial suite: 14 тестов, OK.
Tests используют временные SQLite и synthetic runtime proofs. Проверены
конкуренция claims, subprocess exit до/после claim/policy commit, потеря
ответа, recovery после native read failure, typed identity conflict,
numeric receipt byte preservation, неизвестная schema и атомарный rollback.

Production factories, VPS, Android и runtime services не изменены. Будущий
deployment manifest должен включать quota_finance и его dependencies:
обновление одного telegram_store.py без новых модулей не является пакетом.
Следующий локальный этап — safety intents/expiry reconciliation и scheduler;
broker/finite fence/termination proof остаются обязательными до cutover.

## 16. Четвёртый локальный пакет — safety intents, expiry и scheduler

По следующей команде тимлида реализованы `quota_intents.py` и
`quota_scheduler.py`, отдельные tests; scoped changes в QuotaStore,
QuotaCommands и QuotaCollector. Production factories не подключены.

IntentJournal атомарно добавляет execution и intent_schema v1 к прежней
intents table; old pending rows сохраняются. Unknown schema/state не
пересоздаётся. Стадии: pending/applying/awaiting_new_connections/
awaiting_termination/done/blocked/superseded. Blocked сохраняет issue и
имеющуюся action reference. Только untouched pending с исчезнувшей причиной
может стать superseded без side effect; started intent сперва reconciled.
Done/superseded settled; остальные, включая blocked, держат apply_pending.

SafetyIntents выполняет одну disable-only стадию и не меняет expiry, paid,
ledger used/checkpoints. Persisted target проверяется при recovery: enable
обязательно False, source/target expiry/fingerprint неизменны. Drift/смена
period блокирует intent; poll revision сам по себе не отменяет действие.
Refresh только добавляет stale/expiry/billing, не снимает latch и не включает
native доступ. Unlimited при одной потере свежести не получает stale intent.

Native disable commit и crash recovery используют absolute target. Далее
нужен injected broker с bounded generation/reserve/get и собственным
durable action journal. Worker записывает неизменную reservation ДО dispatch:
account/period/frozen intent IDs/target hash/old generation/action ID.
После lost response или crash reservation только poll; повторный reserve
автоматически не выполняется. Crash до dispatch после worker reservation
может оставить unknown outcome и требует будущей ручной сверки.
Прямых systemctl/restart/runtime mutation implementations в пакете нет.

Membership proof не считается termination. Stale disable_new становится
done после fresh schema v2 membership/policy proof и сохраняет stale reason.
Остальные причины требуют отдельный TerminationProofV1: exact reservation,
old process gone, отличающийся stable new generation, обе роли absent/inactive,
disabled policy и freshness <=5 s. Period/native policy перечитываются после
RPC. Intent после reservation не покрывается ранее frozen proof.
Без broker native выключается, но intent не становится done.

Ledger read теперь учитывает accepted/noncompleted inbox и все unsettled
intents, включая QuotaSnapshotReader. Preparing/executing financial command
исключает из self-pending только свой точный command ID; остальные pending
сохраняются. Financial confirmed не освобождает safety intents.

WorkerScheduler по явному вызову обслуживает policy/expiry, один account
poll, одну safety и одну command стадию. QuotaCollector.poll_account даёт
account-level boundary между RPC. Observation interval до 5 s, общий
cooperative cycle budget до 5 s; overrun прекращает оставшиеся стадии.
Worker heartbeat не обновляет valid_at. Это НЕ hard timeout произвольного
Python callback: blocking adapter, большое число аккаунтов и долгие proof
не дают доказанной finite fail-closed гарантии. Independent broker fence
и observation capacity/liveness приёмка остаются обязательными.
Loop запускается только явным run(stop); unit/CLI/автозапуска нет.

ExpiryBackend обслуживает system/billing_cron expiry_reconcile через текущую
policy, без присланного expiry/enable/financial target. Completion требует
settled intents и отсутствия чужих pending commands. CombinedBackend
сочетает financial и expiry routes без неоднозначного fallback. Human
reconcile_access/clear reasons/enable recovery этим пакетом не реализованы.

Проверки: общий portal suite Windows — 308 тестов, OK (8 Linux-only skipped).
Новые intent/scheduler suites — по 23 теста, OK; повторная проверка после
последних scoped изменений прошла на Windows и WSL Ubuntu 24.04. Temporary
реальные ledger/x-ui/bot DB, synthetic broker/runtime/process proofs.
Проверены native commit subprocess crash, ambiguous reservation, lost broker
response, drift/period/future proof, stale/unlimited/expiry/billing, очередь
при pending financial runtime, budget overrun, reader pending и миграция.
Synthetic termination proof не подтверждает прекращение сессий на VPS.
VPS/Android/production services не изменены, коммит не создавался.
Следующий локальный пакет — root broker/action journal и независимый finite
stale fence, затем real Linux capabilities/ACL/process identity приёмка.

## 17. Пятый локальный пакет — ядро broker и independent stale fence

Добавлены standalone stdlib `scripts/family-quota-broker` и отдельные tests.
Это локальное ядро с injected runtime, не установленный root daemon.
CLI завершается с RUNTIME_CAPABILITY_NOT_CONFIGURED; Unix listener,
production runtime adapter, systemd и root-owned configuration ещё отсутствуют.
VPS, Xray, worker composition и production factories не изменены.

Broker читает worker ledger через mode=ro/query_only без WorkerGate.
Собственный SQLite journal v1 фиксирует attempt_reserved ДО runtime RPC;
повтор exact action возвращает сохранённую reservation. Frozen intent IDs
и old generation защищены от повторной reservation другим action ID.
После crash/lost response автоматический повтор restart отсутствует.
SQLite transaction не удерживается во время runtime RPC. Unknown schema
отклоняется без пересоздания journal. Endpoint проверяет точные поля и UID:
portal только snapshot, worker — ограниченные broker operations.
Linux SO_PEERCRED проверен, но listener/права socket ещё не реализованы.

Membership proof отдельно от termination: последний требует отличающийся
stable generation и подтверждение old process gone от trusted adapter.
Synthetic runtime tests не доказывают прекращение реальных Xray сессий.
Caller не передаёт executable, unit, путь или native identity.

Finite lease выдаётся по committed complete observation из ledger,
с совпадающими revision/checkpoints/generation и valid_at не старше 15 s.
Повтор observation и новый revision с прежним valid_at не продлевают lease.
Monotonic deadline, session/boot binding и cold-start fence не позволяют
перенести lease через рестарт broker. Publish не снимает persisted fence.
Recovery проверяет свежесть, отсутствие reasons/pending и disabled membership;
оно не включает доступ. Полный owned access recovery остаётся отдельным этапом.

Independent fence loop повторяет disable_new при missing/expired lease,
generation drift и clock rollback. Не выполняет restart, не меняет expiry,
used или финансовую policy. При недоступном/locked ledger пытается запретить
новые подключения для ранее известных finite accounts; результат остаётся
unavailable, если enforcement не подтверждён. Unlimited stale не выключает.
Произвольный blocking callback не ограничен hard timeout этим ядром;
реальный bounded adapter и capacity/liveness приёмка обязательны до cutover.

Проверки: Windows — 21 тест, OK (1 Linux-only skipped); WSL Ubuntu 24.04 —
21 тест, OK. Temporary SQLite, synthetic runtime; проверены subprocess exit
после reservation, ambiguous response, duplicate generation, durable event
validation, lease replay, clock rollback, cold start, worker lock independence,
locked ledger fallback, operation ACL и настоящий Linux SO_PEERCRED.
Коммит/деплой не выполнялись. Крупный этап broker ещё не завершён:
далее secure Unix transport, реальный runtime adapter и Linux proof приёмка.

## 18. Шестой локальный пакет — broker Unix transport

В standalone broker добавлен UnixTransport, без imports из portal.
Одна length-prefixed JSON команда и один ответ на соединение; предел 16 КиБ.
Header и body имеют общий absolute monotonic deadline 2 s, ответ — отдельный
2 s deadline. Duplicate keys на любой глубине, NaN/Infinity, invalid UTF-8,
не-object JSON, truncated/oversized frames отклоняются. Ошибки sanitised.
После потери ответа операция не повторяется; pipelined команда не выполняется.

SO_PEERCRED проверяется ДО чтения request. Worker и portal остаются отдельными
UID, portal имеет только snapshot operation ACL. Listener должен быть AF_UNIX,
SOCK_STREAM, listening, с точным trusted absolute filesystem path.
Файл socket: root owner, точный trusted group, mode 0660. Все parent directories
проверяются через lstat: root owner, directory, без group/other write и symlinks.
Abstract sockets, socketpair listener и другой path не принимаются.

activated_listener требует matching LISTEN_PID, ровно один FD и root EUID,
принимает только FD 3. Не создаёт fallback socket, не выполняет bind/unlink/
chmod. Path/group задаются будущей trusted composition, не request.
Transport обслуживает соединения последовательно; serve(stop) использует
accept timeout 0.1 s. Fence thread не запускается transport автоматически:
independent supervisor и bounded runtime callbacks ещё предстоит подключить.
Socket deadline не прерывает произвольный blocking endpoint/runtime callback.

Проверки broker suite: Windows — 34 теста, OK (7 Linux-only skipped);
WSL Ubuntu 24.04 — 34 теста, OK. Новые 13 tests проверяют strict framing,
absolute read timeout, response cap, отсутствие activation fallback,
настоящий kernel UID, запрет до чтения body, single dispatch/pipelining,
malformed/slow request без dispatch, lost response без retry и unsafe listener.
Linux transport проверен через реальные локальные socketpair; root-owned
systemd activation и end-to-end service не запускались.

main по-прежнему RUNTIME_CAPABILITY_NOT_CONFIGURED: production adapter,
config loader, worker client и units отсутствуют. VPS/production services,
каноническая память и существующие modules не изменены; коммит не создавался.
Следующий пакет — real bounded runtime adapter и process identity proof;
до cutover также необходимы production composition/ACL и Linux acceptance.

## 19. Седьмой локальный пакет — process identity и fixed process adapter

В standalone broker добавлены LinuxProcessIdentity, FixedProcessRuntime и
bounded_command. Portal modules и production factories не изменены.
Это process-only adapter: policy/memberships/disable_new не реализованы,
поэтому подключать его как полный broker runtime нельзя.

Linux reader сверяет boot UUID, PID, starttime из /proc/stat, device/inode
approved binary. Generation определяется среди direct children MainPID x-ui;
ровно один approved child обязателен. Parent/child ticks, binary и boot
перепроверяются; ambiguous process tree даёт unavailable.
old_gone принимает persisted generation, а не произвольный PID/path caller.
PID отсутствует, starttime изменился или boot сменился — old identity gone.
Если PID directory существует, но stat недоступен, proof не выдаётся.
Смена executable без смены starttime не подтверждает завершение процесса.
Один old_gone не является полным termination proof: broker также требует
stable new generation, disabled native policy и runtime membership evidence.

FixedProcessRuntime содержит только fixed systemctl show MainPID x-ui и
fixed restart x-ui. Нет caller-controlled unit/command/path и retry.
Общий absolute deadline передаётся subprocess; stdin закрыт, shell=False,
environment минимальный, output cap, timeout/overflow/nonzero exit fail closed.
Linux process group убирается также при удержании stdout descendants;
reap cleanup допускает до 0.2 s сверх operation deadline. /proc filesystem
reads не имеют hard interruption; adapter ещё требует service hardening.
Timeout restart означает unknown outcome, не отсутствие systemd job.
Ни один реальный systemctl вызов этим пакетом не выполнялся.

Проверки: Windows — 44 теста, OK (9 Linux-only skipped);
WSL Ubuntu 24.04 — 44 теста, OK. Новые 10 tests покрывают PID reuse,
boot drift, missing/incomplete stat, ambiguous approved children, fixed argv,
shared deadline/no retry, subprocess failure/overflow/timeout и закрытый stdout.
Реальный Linux Python child дал stable identity: alive -> old_gone False,
после terminate/reap -> True. Это проверка /proc identity, не Xray sessions.

main остаётся RUNTIME_CAPABILITY_NOT_CONFIGURED. Для следующего пакета нужен
подтверждённый mutating Xray API и complete empty membership schema; read-only
runtime evidence не разрешает угадывать disable RPC. Далее полный bounded
membership/disable adapter, production composition и isolated Linux acceptance.
VPS, systemd services, каноническая память и бэкапы не изменены; коммит не создан.

## 20. Восьмой локальный пакет — bounded Xray membership/disable adapter

Добавлены XrayApi и XrayRuntimeAdapter в standalone broker; без portal imports.
Официальный source установленной по прежнему audit версии 26.6.1:
- https://github.com/XTLS/Xray-core/blob/v26.6.1/main/commands/all/api/inbound_user_remove.go
- https://github.com/XTLS/Xray-core/blob/v26.6.1/main/commands/all/api/inbound_user.go
- https://github.com/XTLS/Xray-core/blob/v26.6.1/common/reflect/marshal.go

rmu использует AlterInbound/RemoveUserOperation с tag и email. CLI печатает
ошибку отдельного удаления, но не обязательно завершает процесс с nonzero
exit: stdout/exit status не признаются membership proof. Полные lsi и
inbounduser lists читаются после mutation; email-filtered read не используется.
Этот source подтверждает контракт upstream, не capability установленного binary.

Trusted composition передаёт binary/числовой loopback endpoint, root allowlist
account/role/tag/email/UUID и read-only native snapshot reader. Caller payload
не содержит этих данных. Adapter отклоняет shared identity между accounts,
unknown account, mapping drift и alias UUID/email. Все роли проверяются ДО
первого удаления. Missing tag активной роли — unknown; отсутствующая disabled
роль — inactive. Present user в disabled role всё равно требует удаления.

Полный adapter не создаётся без capability evidence: binary SHA256,
rmu_confirmed=True и точная empty_users form explicit/omitted. Без evidence
mutation недоступна. SHA проверяется при создании, dev/inode/size/mtime/ctime
до/после RPC; atime не считается binary drift. Evidence ещё НЕ получено
на VPS, trusted loader и native snapshot provider ещё НЕ реализованы.
Synthetic evidence в tests не разрешает production activation.
{} считается пустым списком только при явно подтверждённой omitted форме;
null, duplicate keys/users, unknown fields/type и malformed UUID отклоняются.

Disable-only операция сохраняет native policy/expiry/финансы, не делает restart.
Удаляются только present users; absent replay не отправляет rmu повторно.
После действий сверяются полные membership lists, policy/bindings и generation.
Timeout/lost response может означать частичное применение, автоматического
повтора внутри операции нет; read-only reconciliation показывает обе роли.
Fence допускает removal при ещё enabled native policy, поскольку worker
может быть недоступен; это не enable/изменение DB и не termination proof.

Проверки: Windows — 56 tests, OK (9 Linux-only skipped);
WSL Ubuntu 24.04 — 56 tests, OK. Новые 12 tests: две роли/replay, exit-zero
failure, preflight identity conflict, native/generation drift, missing tag,
capability/hash gate, empty schema, malformed/duplicate lists, loopback-only,
binary replacement, shared bindings и partial lost response без retry.
Вызовы rmu полностью synthetic, реальных удалений Xray не выполнялось.

main остаётся RUNTIME_CAPABILITY_NOT_CONFIGURED. До запуска нужны trusted
read-only native provider, root-owned config/evidence loader, isolated Linux
capability acceptance на точном binary и worker/service composition.
VPS/services/каноническая память/бэкапы не изменены; коммит не создавался.

## 21. Девятый локальный пакет — native reader и trusted configuration loader

В standalone broker добавлены NativeSnapshotReader, validate_accounts,
strict_json, secure_root_json и load_broker_configuration. Portal modules
не изменены, imports из writable portal code в broker не добавлены.

Native reader читает существующую x-ui DB через mode=ro/query_only, одной
transaction. Отсутствующая БД не создаётся. SQLite busy wait ограничен 0.2 s
и оставшимся deadline; progress handler прерывает SQL после budget expiry.
Filesystem operations/JSON parsing не получают hard interruption.
Canonical client, traffic и две mapped local bindings обязательны;
unknown/legacy schema, extra/missing/remote bindings, UUID/tag/remark drift,
несогласованные expiry/enable и invalid JSON дают sanitised unavailable.
Queries ограничивают duplicate rows, settings — 4 МиБ/10000 clients.
Reader не меняет expiry, enable, limitIp, used или финансовую policy.
Fingerprint byte-compatible с XuiAdmin._target_state: sorted inbound IDs,
transport/settings и удаление только target enable/expiry из fingerprint.
Compatibility test сравнил результаты на реальной temporary SQLite DB.
Private email/UUID остаются только во внутреннем snapshot и root allowlist.

Default fixed configuration: /etc/family-quota/broker.json и отдельный
/etc/family-quota/capability.json. Paths не задаются через CLI/request.
Оба файла: regular, root owner, mode 0600, один hard link; O_NOFOLLOW/
O_NONBLOCK при open, fstat до/после bounded read. Все ancestors — root-owned
directories без symlinks/group/other write. Unknown fields/duplicate keys/
NaN отвергаются. Отсутствующий файл не создаётся; errors не содержат raw data.

Schema v1 config содержит только worker_uid, portal_uid, socket_gid,
api_server и accounts. Worker/portal UID различны и nonroot; numeric endpoint
только loopback. Account имеет ровно primary/reserve roles, distinct local
inbound IDs/remarks/tags и один email/UUID; shared identity между accounts
запрещена. Capability содержит exact SHA256/rmu_confirmed/empty_users form.
Config loader не выполняет RPC и не превращает существование evidence файла
в проверку mutation: real isolated binary acceptance ещё требуется.

Проверки broker suite: Windows — 66 tests, OK (10 Linux-only skipped);
WSL Ubuntu 24.04 — 66 tests, OK. Новые 10 tests: fingerprint compatibility и
неизменность DB, missing DB, policy/mapping/remote drift, lock/budget failure,
sanitised schema error, strict config/UID/endpoint/capability и shared bindings.
Linux test использует реальные open/read/O_NOFOLLOW, modes и hardlinks;
root ownership/ancestors эмулированы, поскольку test UID nonroot.
Это не приёмка production root-owned service filesystem.

main по-прежнему RUNTIME_CAPABILITY_NOT_CONFIGURED; loader/reader ещё не
включены в production supervisor. Следующий пакет — startup composition,
independent fence supervisor и worker broker client, затем isolated Linux
capability/service acceptance. VPS/configuration files/services/бэкапы и
каноническая память не изменены; коммит не создавался.

## 22. Десятый локальный пакет — supervisor composition и worker broker client

Standalone broker получил BrokerSupervisor, acquire_journal и compose_supervisor.
Добавлен отдельный portal/app/quota_broker_client.py; существующие caller
modules/scheduler/factories не изменены. Client совместим с generation/reserve/
get интерфейсом SafetyIntents; также предоставляет snapshot, publish_observation
и reconcile_fence. Automatic observation publication ещё не подключена.

Supervisor проверяет listener и выполняет startup fence ДО transport accept.
Дальнейший fence обслуживается отдельным thread, не потоком чтения frames.
Startup/unexpected fence failure останавливает transport; errors санитарные.
Shutdown закрывает listener, выставляет stop, ожидает fence до 1 s. Если callback
ещё жив, ownership lock не освобождается и shutdown unavailable. Hard shutdown
blocking runtime и capacity/liveness гарантия требуют service/adapter acceptance.
Supervisor single-use; автоматического повторного старта в нём нет.

Trusted root-only factory загружает strict config/capability, собирает native
reader, Xray/process adapters, ledger source, broker и Endpoint. Ledger/journal/
socket absolute paths передаются trusted deployment manifest, не CLI/request;
неподтверждённый production ledger path не придуман. Factory не вызывается main.
Перед созданием journal проверяются config и exact binary capability gate.
Root-owned state directory mode0700, root regular single-link journal/lock
mode0600, secure ancestors/O_NOFOLLOW обязательны. flock удерживается весь
service lifetime; second instance отвергается, existing journal не truncates.
Никакие old state/backup файлы не unlink/overwrite.

Worker client: one connection/request, root expected peer UID по умолчанию,
SO_PEERCRED ДО send. Connect/write/read входят в один absolute caller deadline
с cap4 s; trusted test UID override не идёт из request. No retry при ambiguous
response/timeout. Response/proof schemas, roles, booleans и operation identity
проверяются; raw server errors/данные не выдаются. Membership отдельно от
termination; reservation hash/intent binding/policy freshness дополнительно
проверяет SafetyIntents. Snapshot только fence view, не access_state=allowed.

Проверки: broker suite Windows — 72 tests, OK (12 Linux-only skipped);
WSL Ubuntu 24.04 — 72 tests, OK. Client suite Windows — 9 tests, OK
(2 Linux-only skipped); WSL — 9 tests, OK. Real local Unix tests подтвердили
slow incomplete frame при продолжающемся fence tick, peer UID до payload,
successful generation roundtrip и lost response без второго подключения.
Linux flock реален; root ownership/ancestors в lock test эмулированы.
Startup/failure/lifecycle tests используют synthetic broker, не Xray.
Общий portal suite Windows: 317 tests, OK (10 Linux-only skipped).

Production main остаётся RUNTIME_CAPABILITY_NOT_CONFIGURED. Unit/CLI activation,
signal integration, реальная filesystem/capability/session acceptance и подключение
worker scheduler ещё отсутствуют. Следующий пакет — service entrypoint/units и
observation publication wiring, затем isolated Linux acceptance до VPS cutover.
VPS/services/config files/бэкапы и каноническая память не изменены; коммита нет.

## 23. Одиннадцатый локальный пакет — entrypoint, units и observation publication

Standalone main получил явный --serve; иные arguments/без activation дают
sanitised BROKER_STARTUP_UNAVAILABLE, без runtime side effects. Обязательны
root EUID, matching LISTEN_PID/один FD3, защищённые config/capability и новый
root-owned /etc/family-quota/deployment.json. Manifest schema1 содержит
ledger_path, binary_sha256, runtime_accepted=True; неизвестные поля, relative
path и numeric boolean отклоняются. Manifest не генерируется автоматически:
это attestation оператора ПОСЛЕ isolated Linux capability/session acceptance,
не замена приёмки. SHA сравнивается с capability до listener и при повторной
загрузке config в compose; XrayApi проверяет exact binary SHA.
Ledger path утверждается manifest, journal/socket fixed в code.

SIGTERM/SIGINT выставляют stop; прежние handlers восстанавливаются.
Supervisor владеет runtime shutdown/journal lock; entrypoint закрывает
listener и освобождает compose ownership при ошибке до run. Tests main
используют synthetic service/listener/signals, реальные root/Xray actions
не выполняются. Сам import не запускает сервис.

Подготовлены scripts/systemd/family-quota-broker.service и .socket.
Root socket 0660, группа family-quota-broker-access, parent0755, Accept=no.
Group membership и совпадение numeric config socket_gid ещё требуется
проверить при deployment; группа на VPS не создавалась. Service запускается
также через multi-user.target: один socket activation без работающего broker
не обеспечивает independent finite fence. Root state directory0700/umask0077,
strict filesystem, private tmp, loopback-only network, ограниченные capabilities
и control-group shutdown. NoNewPrivileges не требует sudo из broker.
Restart on failure использует durable journal/cold-start fence, но не является
доказанной liveness гарантией; service namespace/API/DBus/proc/WAL permissions
и ресурсы должны пройти реальную Linux acceptance до cutover.
Unit configuration semantics reference:
https://github.com/systemd/systemd/blob/main/man/systemd.socket.xml

WorkerScheduler получает explicit optional broker. Complete committed account
observation публикует только event_id ПОСЛЕ poll_account/освобождения gate.
Broker сам проверяет payload/checkpoints/revision/generation/valid_at.
Publication ограничена оставшимся cycle budget и cap4 s; reply строго
published/bool replayed. Incomplete/unstable event не отправляется.
Lost response не повторяется на heartbeat; next observation имеет новый ID.
Publication не снимает fence, не включает доступ и не вызывает reconcile_fence.
Бюджетный overrun прекращает safety/financial стадии как прежде.
Production worker factory ещё не передаёт broker автоматически.

Проверки: broker suite Windows — 76 tests, OK (12 Linux-only skipped);
WSL Ubuntu 24.04 — 76 tests, OK. Scheduler suite Windows/WSL — по 12 tests, OK.
Новые tests проверяют entrypoint/manifest/hash gate/signals, committed event
reference, отсутствие gate во время publish, incomplete/failure/no-heartbeat-retry,
budget и invalid reply. systemd-analyze verify: обе units OK на WSL; повторная
проверка Linux temporary copies mode0644 без warnings. Первые warnings
были только о synthetic permissions /mnt/c, units не устанавливались.
Общий portal suite Windows: 322 tests, OK (10 Linux-only skipped).

Следующий пакет — isolated Linux runtime acceptance на точном Xray binary,
socket/service UID/ACL и real termination/liveness; затем access recovery и
полная worker/caller production composition. Acceptance manifest/evidence
на VPS не создавались. VPS/services/firewall/configs/бэкапы и каноническая
память не изменены; коммит не создавался.

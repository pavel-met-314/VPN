# 13ah — cold restart, native-fixture reload и reconcile

Добавлен `scripts/13ah-broker-recovery-lab.py`. В13ag runner добавлены optional
scenario hooks только для lab: выбор probe, fixture producer и дополнительный
сценарий. Default13ag повторно прошёл20checks. Production broker/units/portal/
contracts не менялись. VPS не затронут.

Recovery run: **26 итоговых checks true**, сохранены успешные snapshots первых
двух фаз, `runtime_accepted=false`. Evidence:
[`evidence/13ah-recovery-sandbox.json`](evidence/13ah-recovery-sandbox.json).
Regression: [`evidence/13ah-base-regression.json`](evidence/13ah-base-regression.json).

## Настоящие компоненты и fixture

Как в13ag: pinned Xray26.6.1/API/VLESS, real proc identity, native SQLite WAL,
root broker journal, transient systemd socket/service и sandbox из broker unit.
Здесь вместо injected quota source используется настоящий LedgerSource в каждом
broker process. Временную quota DB и complete observation events пишет отдельный
UID1000 fixture process. Broker читает её mode=ro/query_only; второго quota writer
в broker нет. Данные observation/checkpoint синтетические и согласованы между
таблицами; настоящий collector/worker accounting этим не принят.

Native генератор — тестовый: читает enable=False из fixture native DB и создаёт
новый Xray config без пользователей. Это проверка controlled native-fixture reload,
не запуск настоящего 3X-UI и не доказательство его persistence/config generator.
Все перезапуски относятся только к уникальным временным lab service и Xray child.

## Фазы

1. Startup broker восстанавливает durable active fence и не доверяет lease
   предыдущего процесса. Cold fence удаляет пользователей с двух inbound.
   Полная первая observation из ledger публикуется: fence остаётся active.
   Reconcile подтверждает свежий event, disabled native policy и absent roles,
   снимает только logical fence. Runtime users остаются absent, новые соединения
   запрещены, открытые streams продолжают работать до planned Xray reload.
2. Broker service остановлен с clean shutdown. Native fixture generator создаёт
   empty-client config, Xray действительно перезапускается. Обе memberships absent.
   Socket activation запускает новый broker process с тем же журналом. Lease
   unknown, cold fence active; observation старой generation отвергнута именно
   OBSERVATION_UNAVAILABLE. Новые соединения по-прежнему запрещены.
3. Broker вновь остановлен. External fixture reload намеренно запускает Xray со
   старым user-present config, хотя native policy остаётся disabled. API подтверждает
   наличие пользователей в обоих inbound. Новый broker process автоматически
   применяет cold fence, удаляет их, не принимает старое observation. Новые VLESS
   соединения после startup отвергнуты. Окно доступа во время остановленного broker
   и внешнего reload не заявляется защищённым: совместный отказ/обход не гарантирован.
4. UID1000 producer фиксирует revision2 и новый complete event текущей generation.
   Реальный worker UID1000 вызывает publish через Unix socket: fence остаётся active.
   Reconcile нового event проходит проверку disabled/absent/stable generation;
   logical fence снят, но VLESS подключения всё ещё отвергаются. Enable отсутствует.

Service shutdown освобождает journal ownership. Xray/native writer и echo thread
reaped; runtime/native/ledger/state trees удалены после остановки процессов.
Документируемые checks не заявляют сохранение streams через planned Xray restart.

## Проверки и оставшаяся работа

Recovery26checks true; snapshots phase1/2 также проверены перед переходом.
Default13ag20checks true после новых hooks. AST и exact source hashes обоих
evidence проверены; broker source совпадает с13ad. Production suite93tests не
повторялся, поскольку production code не менялся. Evidence без identity/email/
generation/секретов; настоящие config/deployment manifest не создавались.

Owned runtime enable path не реализован. Этот пакет проверяет безопасное снятие
логического fence, а не восстановление платного доступа. Остаются полная
worker/caller composition, настоящий 3X-UI/native persistence/enable recovery,
10accounts/строгие15s под sandbox, Reality и target VPS failure/capacity acceptance.
Runtime acceptance gate остаётся закрытым; никаких новых разрешений на VPS нет.

Коммита нет. Предложение Barry Cache:
`.context-state/proposals/13ah-broker-recovery.patch`, подготовлено, не применено.
Каноническая память не изменена.

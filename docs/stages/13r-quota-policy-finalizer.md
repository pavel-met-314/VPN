# Этап 5У — реальная финализация оплаты без подключения рабочих callers

Статус: локальный пакет утверждён и выполнен. Существующие HTTP/Telegram
callers, конфигурация и VPS не подключены и не менялись.

## Результат проверки

TelegramStore уже содержит billing_policy, payment_requests, admin_actions.
claim_payment_request переводит pending в processing с admin_chat_id;
finalize_payment_request отдельно подтверждает заявку. set_requires_payment
пишет другой транзакцией. Простое последовательное использование этих методов
не даёт атомарной финализации режима оплаты, заявки и receipt команды.

AdminService._begin_action возвращает ошибку для failed action и не имеет
пути resume сохранённой quota команды. Подключать его сейчас без изменения
recovery нельзя. Бот использует AdminService; cron имеет собственный путь.
Их маршрутизацию оставить отдельным пакетом после finalizer.

Выявлена разница семантики: approve_payment_request сейчас сохраняет
requires_payment, а обычное extend устанавливает paid=True. Новый planner
пока использует extend и paid=True для обоих случаев. Рекомендация:
сохранить существующее поведение approval, выделив action=approve_payment
с обязательным payment_request_id и target paid=current_paid. Не менять
бесплатного пользователя на платного из-за подтверждения его заявки.

## Предлагаемый следующий пакет

Реализовать настоящий SQLite policy finalizer локально, на временных БД,
без подключения к рабочим HTTP/Telegram обработчикам. RuntimeVerifier
остаётся явно тестовым в интеграционных тестах; итог не означает deployment.

Файлы:
- quota_commands.py: добавить approve_payment и сохранение доверенного
  actor_id для административной команды; значения входят в retry identity.
- telegram_store.py: новый отдельный метод атомарной финализации quota
  policy; прежние методы и legacy callers не менять.
- новый quota_policy.py: adapter для executor, проверяющий доверенное
  сопоставление username/email/actor/command/request.
- contracts.md: A12.13 и уточнение approval semantics в A12.11.
- новые тесты finalizer; обновить command/executor тесты по новым полям.

### Политика действий

Extend без заявки: продлить срок, paid=True. Approve_payment с заявкой:
продлить срок, сохранить исходный paid. Set_free: paid=False.
Require_payment: paid=True. Disable: сохранить исходный paid.
Оба продления рассчитывают expiry ровно один раз. Actor_id — доверенный
идентификатор администратора, не поле из публичного неподтверждённого запроса.
Авторизация остаётся обязанностью будущего AdminService adapter; finalizer
не должен выдавать себя за самостоятельный механизм авторизации.

### Одна транзакция в bot.db

BEGIN IMMEDIATE проверяет receipt по command_id. Если уже есть совпадающий
полный payload (account/email/action/request/actor/source/target), вернуть
тот же proof; другое содержимое отклонить. Receipt без реального commit
не может быть основанием verified=True.

Проверить текущий paid: допустим ожидаемый source; неожиданный drift без
receipt запрещает перезапись, даже если случайно совпадает с target.
Для approve_payment проверить заявку, username/email, processing и владельца
actor_id. Заявка другого аккаунта, rejected/approved чужой командой или
processing другого администратора не подтверждается.
Claim остаётся подготовительной обязанностью будущего entry adapter;
finalizer не захватывает pending заявку задним числом после применения VPN.

Записать target paid, approved заявку (для approve_payment) и receipt одной
транзакцией. Таблица receipt имеет UNIQUE(command_id) и уникальную связь с
подтверждённой payment_request_id, чтобы другая команда не оплатила одну
заявку повторно. Для остальных действий нет привязки к заявке.
Использовать параметры SQL; новые таблицы создаются явно штатной инициализацией
TelegramStore, с сохранением существующих данных. Результат proof содержит
command_id/request_id/paid/verified, без токенов и профилей.

Не очищать quota/manual/billing/expiry blocks и intents. Снятие последних
потребует отдельной сверки ledger/runtime. Оплаченный срок с enable=False
можно подтвердить; это не обещание доступа к VPN.

### Восстановление после сбоя

Crash до bot.db commit не оставляет частичной оплаты/receipt.
Crash после commit, но до quota confirmed восстанавливается через receipt
той же команды; повтор не продлевает срок и не подтверждает заявку повторно.
Ошибки/конфликт finalizer оставляют awaiting_policy или blocked по явно
определённому типу ошибки, не снимают busy автоматически.
Две БД не считаются атомарными: policy receipt и quota confirmed остаются
раздельными durable стадиями, сверяемыми после restart процесса.

## Почему runtime идёт отдельно

Имеющийся restart_xui проверяет только is-active; успешный pilot использовал
дополнительные синтетические подключения и наблюдения поколения. Это нельзя
превратить в универсальный production proof всех пользователей.
Нужен отдельный проект доступного на установленной версии способа проверки
активных привязок, срока/enable и поколения, с ограниченными привилегиями.
До подтверждённого способа настоящий RuntimeVerifier должен оставаться
unavailable; fake verifier не включать в рабочую конфигурацию.
Не хранить pilot panel cookies и не расширять sudo до произвольного shell.

## Проверки и откат

Real временные bot.db/quota.db/x-ui.db: replay, payload/actor конфликт,
неправильный аккаунт/заявка, другой processing owner, native policy drift,
два command IDs для одной заявки, конкурентная финализация, сохранение paid
при approval, обычное extend/free/require/disable. Реальные дочерние процессы
падают до/после bot.db commit; после запуска receipt восстанавливает команду.
Интеграция с executor использует real policy adapter, fake runtime;
quota/manual и отключение не снимаются. Прежние проверки проходят.

Откат — только diff локального пакета, без удаления БД или бэкапов.
VPS/службы/реальные платежи не меняются и перерыва VPN здесь нет.

## Для утверждения

Локальный реальный policy finalizer, перечисленные файлы/тесты/контракт,
отдельный approve_payment с сохранением paid режима. Подключение AdminService,
runtime verifier и VPS остаются следующими согласуемыми этапами.

## Результат утверждённого пакета

Добавлен quota_policy.py; TelegramStore получил отдельный метод и таблицу
quota_policy_receipts. Одна транзакция сохраняет policy/request/receipt.
QuotaCommands поддерживает approve_payment с сохранением paid и actor_id
в retry payload. Прежние записанные targets не изменяются; payload без actor
читается/replay, но настоящий finalizer его не принимает.

Adapter сверяет доверенный mapping, awaiting_policy и durable command.
Receipt связывает полный prepared target: снижение execution enable после
оплаты не меняет финансовую идентичность. При replay также проверяется
текущее paid/approved состояние, чтобы не скрыть последующую ручную правку.
Конфликты и ошибки оставляют awaiting_policy/busy, не снимают ledger запреты.

Новые tests используют реальные временные bot.db/quota.db/x-ui.db и real
policy adapter с fake runtime. Проверены paid/free approval, extend/free/
require/disable, actor/payload/mapping конфликты, чужие и закрытые заявки,
policy drift, конкурентные одинаковые/разные команды, quota/manual,
снижение enable после receipt, legacy retry. Дочерние процессы os._exit
до/после commit проверяют rollback policy/request/receipt и восстановление
executor без нового продления срока.

Итог: 142 успешные проверки — quota 75 (14 новых policy), TelegramStore 6,
AdminService 6, Telegram admin adapter 3, connections 27, client API 9,
delivery 16. Проверка diff не выявила ошибок пробелов.

AdminService, бот, cron, XuiAdmin и quota_executor в этом пакете не менялись.
Новых dependencies, git commit, установки, реальных платежей и restart нет.
Далее нужен отдельный проект реального runtime подтверждения; подключение
admin callers допускается только вместе с проверяемым recovery/claim путём.

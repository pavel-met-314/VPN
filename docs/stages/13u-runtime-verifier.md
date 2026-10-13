# Этап 5Ц — локальный RuntimeVerifier на read API

Статус: локальный пакет реализован после утверждения. VPS не менялся.
Основание: на установленном Xray 26.6.1 подтверждены lsi и inbounduser.

## Что проверять отдельно

Runtime отвечает на вопрос, присутствует ли нужный email/UUID в каждом
ожидаемом inbound. Expiry обеспечивает политика canonical/3X-UI; read RPC
пользователя не доказывает применение expiry в ядре. Поэтому прежний единый
proof с expiry/enable уточнить: policy snapshot и runtime membership имеют
разные источники. Отсутствие пользователя запрещает новые подключения,
но не доказывает закрытие ранее открытых VPN сессий.

## Предлагаемый локальный пакет

Новый portal/app/quota_runtime.py и его тесты; уточнение quota_executor.py
для типизированного proof; обновление executor/policy интеграционных тестов;
contracts.md A12.15. Existing admin callers, worker units, права и VPS не
подключать. Новых зависимостей нет.

### Источники и ожидаемые роли

Verifier получает явно внедрённые generation reader, bounded read API adapter
и policy reader. Policy reader сверяет canonical/traffic/settings всех
привязок с execution.applied и выдаёт доверенный набор ожидаемых ролей:
role, inbound_id, точный runtime tag, email/UUID, inbound_enabled.
Role-to-tag mapping должен быть подтверждён существующей конфигурацией и
привязками; не угадывать tag по порту или префиксу. Missing/ambiguous mapping
даёт unknown. Привязки и транспорт привязаны к source fingerprint.

На локальном этапе policy reader и role mapping предоставляются тестовыми
фикстурами, не считаются уже готовым production resolver. CLI read adapter
может иметь реальную реализацию только для проверенных lsi/inbounduser;
его production запуск и Linux generation права отдельно согласуются.

### Проверка runtime

1. Прочитать boot_id/PID/start_ticks/exe identity и monotonic deadline.
2. Получить policy snapshot до RPC, сверить fingerprint/expiry/enable и роли.
3. Через lsi прочитать точный набор активных tags, без mutating API.
4. Для каждой ожидаемой активной роли получить список пользователей inbound
   (inbounduser по точному tag). Требовать ровно одну запись нужного email,
   совпадение UUID и поддерживаемого типа account. Для ожидаемого отсутствия
   user проверять успешный полный список, а не трактовать произвольную
   RPC ошибку как «отключён». Отсутствующий в успешном lsi tag допустим только
   для заведомо выключенного inbound; включённому inbound это не proof.
5. После всех RPC повторить policy snapshot и generation. Любой drift,
   смена boot/PID/ticks, timeout, неизвестная JSON schema, дубликаты tags/
   пользователей, неполный набор ролей или неправильный UUID дают unknown.

Если общий enable=False, ожидать отсутствие клиента во всех привязках,
а не только primary. При общем enable=True и выключенном reserve inbound
primary может быть present, reserve — подтверждённо inactive. Это отражает
состояние роли и не обещает возможность подключиться к отключённому резерву.

Proof не содержит UUID/email/профилей: версия схемы, verified, generation,
policy fingerprint/expiry/enable, checked_at, roles_checked и
new_connections_state_verified. Отдельный existing_sessions_terminated=false:
read-only verifier не подтверждает принудительный обрыв старых сессий.
Timeout или unknown возвращают verified=false с безопасной причиной.

### Executor и совместимость

Executor принимает только новый proof schema; старый fake dict без разделения
источников не должен дать confirmed. Сверяет policy часть с execution.applied,
полный набор ожидаемых ролей и свежесть proof. Повтор после policy сохраняет
прежнее требование одного generation. Confirmed означает подтверждение
target policy и допуска новых соединений, не завершение старых sessions.
Enforcement terminate-intent остаётся отдельным проектом/пилотной проверкой.

Публичные HTTP schemas/error codes, refresh и cached profiles не меняются.
Unknown остаётся awaiting_runtime/awaiting_policy и не снимает busy или latch.
Оплата может получить receipt после подтверждения нового runtime membership,
но это не доказательство termination. Legacy callbacks не подключаются.

## Проверки

Синтетические local fixtures: обе роли present; reserve inbound выключен;
общий disable и users отсутствуют; один user всё ещё present; wrong UUID/type;
duplicate users/tags; missing role mapping; RPC timeout/error/unknown schema;
generation/PID reuse/boot change и policy drift между двумя snapshots;
свежесть/deadline; секреты не попадают в proof/errors. Bounded CLI runner
никогда не вызывает mutating commands. Executor с новым verifier и real
policy adapter использует временные SQLite и подставные read RPC.
Старый недостаточный proof отклоняется. Прежние проверки проходят.

## Что остаётся после пакета

Подтверждение production role-to-tag mapping, Linux generation reader rights,
read RPC parser на фактических ответах, установка/worker/collector и
административная маршрутизация требуют дальнейших согласованных шагов.
Недостаточные права не обходятся fake proof. Нет restart, обновлений,
limitIp изменений или покупки второго VPS.

## Для утверждения

Локальный verifier, новая семантика внутреннего proof и перечисленные файлы
с тестами/контрактом. Чётко разделить проверку новых соединений и завершение
старых сессий. На VPS ничего не выполнять в этом пакете.

## Результат реализации

Добавлен quota_runtime.py с явно внедрёнными readers и нормализованным
ReadApi интерфейсом. Проверены обе роли, disabled reserve, общий disable,
дубликаты, неверный UUID/type, неполная schema, drift и deadline. Ошибки
санитизируются. Executor принимает только schema_version=2, сверяет полный
набор ролей и свежесть до 5 s, включая повтор после последних чтений.
Интеграция использует настоящий локальный policy finalizer и временные БД.

CLI transport/parser сознательно ещё не реализован: точная фактическая schema
полного списка пользователей не подтверждена. ReadApi adapter обязан сам
ограничивать транспортное время/объём; verifier не прерывает произвольный
Python callback. Production generation reader и mapping тоже не подключены.
Это локальная проверяемая логика, не готовое подтверждение состояния VPS.

Контракт A12.15 уточняет внутренний proof; HTTP схемы не менялись.

Проверка: все 188 тестов portal/tests прошли, включая 82 теста quota и
7 новых runtime/integration проверок. Серверные команды не выполнялись;
коммит и деплой не делались.

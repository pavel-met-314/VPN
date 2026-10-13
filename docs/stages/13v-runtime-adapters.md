# Следующий этап: реальные read adapters

Статус: локальный пакет утверждён; подготовка probe завершена, запуск VPS
ожидает отдельного подтверждения. Production adapters ещё не завершены.

## Основание

Локальный RuntimeVerifier работает через внедрённые readers. Фактическая
schema полного inbounduser ответа и lsi пока не зафиксирована; прежний probe
проверял только одного отфильтрованного клиента. В ClientBinding нет runtime
tag. ConnectionService сопоставляет роли по remark, но это не runtime mapping.
Capture_target_state возвращает fingerprint отдельно от ролей; два отдельных
чтения не должны выдавать несогласованный policy snapshot.

## Предлагаемый пакет

1. Локально подготовить scripts/13v-runtime-shape.py и его тесты. Он читает
   generated config и выполняет только lsi и полный inbounduser для текущего
   действующего VLESS inbound, без email фильтра. Endpoint только единственный
   числовой loopback. До/после проверяет generation; timeout 4 s на вызов,
   общий deadline и output cap 128 KiB. Не делает VPN transfers.
   Выводит только известные имена полей, типы JSON, counts и результаты
   сравнения. Значения tag/email/UUID/account fields/config не выводит.
   Неизвестные field names тоже не публикует: только unknown_fields=true.
   Проверяет представление пустых repeated fields и account @type;
   отсутствие клиентов не выводит из ошибки RPC.
2. Проверить этот script локальными синтетическими fixtures и санитарными
   ошибками. Его копирование и запуск на VPS отдельно согласовать после
   готовности конкретного файла и checksum. Если /proc/exe требует sudo,
   использовать отдельный терминал для ввода пароля; права не менять.
3. По подтверждённой schema реализовать portal/app/quota_runtime_adapters.py:
   строгий JSON parser, дубликаты JSON keys запрещены, protobuf account type
   нормализуется в vless только при точном подтверждённом типе. CLI runner
   без shell, разрешены только lsi/inbounduser, без email фильтра; bounded
   stdout/stderr, monotonic deadline, безопасное завершение только своих
   вспомогательных процессов. Linux generation reader проверяет
   boot_id/PID/start_ticks/exe device/inode; недостаточные права дают unknown.
4. Добавить read-only snapshot method в xui_admin.py: policy/fingerprint и
   client bindings читаются в одной SQLite transaction. Переиспользовать
   _target_state, не менять write methods и legacy callers. Adapter открывает
   существующую БД mode=ro, не создаёт БД и не выполняет schema migration.
5. Mapping получает доверенный явный role/inbound_id/runtime-tag набор,
   проверяет его по конфигурации подключений и bindings. Не вычисляет tag
   из port/remark. Недоступный выключенный reserve требует явного mapping;
   generated config сам по себе не доказывает loaded runtime. Нет mapping —
   unknown. Remote node пока отклоняется, интерфейс допускает будущий node.
6. Тесты adapters и интеграция с RuntimeVerifier/executor на временных БД;
   contracts.md A12.16 и результат в этом документе. Никаких новых библиотек.

## Границы и проверки

Проверить malformed/duplicate JSON, неподтверждённые типы, пустые списки,
truncated/overflow output, timeout, nonzero exit, generation/PID reuse,
role/UUID drift, disabled reserve, неизвестные/remote bindings и отсутствие
секретов в errors/proofs. Повторить относящиеся к изменению тесты портала.

Этот этап не включает worker/collector, оплату, активацию семейного резерва,
restart, firewall, sudoers, limitIp или обновление Xray/3X-UI. Чтение API
не подтверждает прекращение уже открытых сессий. Существующие бэкапы и
профили сохраняются. Локальный откат — удалить новые adapters/probe и вернуть
только изменения read snapshot/контракта этого пакета; прежнюю работу не трогать.

## Утверждение

Сначала утвердить перечисленный локальный пакет (новые scripts/modules/tests,
read method xui_admin.py и контракт). Затем отдельно утвердить конкретный
read-only запуск probe на VPS. После него завершить adapters в рамках пакета.
До подтверждения VPS probe реальную schema не угадывать.

## Подготовленные изменения

scripts/13v-runtime-shape.py и девять тестов: whitelist read RPC, санитарная
структура ответа, malformed/duplicate JSON, generation/deadline, таймаут
реального вспомогательного процесса, overflow/nonzero exit. Все прошли.
Вместе с прежним audit: 23 script tests passed.
Добавлен capture_runtime_snapshot в xui_admin.py: одна mode=ro transaction,
policy и bindings; две проверки прошли (полнота/отсутствие изменений БД и
отказ без создания отсутствующей БД). Контракт A12.16 отражает этот статус.

## Конкретный серверный шаг для подтверждения

SHA256 probe: 220991b5f1e7cfe30c17bf0d6299ea506f211245e884de96d5b72db667352c82.

После подтверждения: перепроверить текущий единственный Xray PID; скопировать
точные bytes во вновь создаваемый файл
/tmp/family-runtime-shape-20261011-220991b5.py без перезаписи, owner vpnadmin,
mode0600; сверить SHA256. Выполнить /usr/bin/python3 -I -B с явными текущим
PID, binary /usr/local/x-ui/bin/xray-linux-amd64 и config
/usr/local/x-ui/bin/config.json. Для /proc/exe потребуется sudo, пароль
пользователь вводит только в отдельном терминале; sudoers не меняется.
Сохранить только санитарный JSON в новом файле и локальном ignored QA каталоге.

Скрипт читает config и делает два read RPC на loopback, не пишет БД, не меняет
доступ, службы или firewall, не создаёт VPN трафик. Отключение VPN не требуется.
Рабочие backups/прежние evidence не удалять. После результата реализовать
строгий parser/adapter по фактической schema в рамках утверждённого пакета.

## Запуск после подтверждения пользователя

Найден единственный PID 578019. Точные bytes скрипта переданы через новый
случайный upload файл; SHA256 проверен на сервере, конечный script создан
через O_EXCL с mode0600, прежние файлы не перезаписаны.
Открыт отдельный интерактивный SSH терминал для sudo-пароля пользователя.
Результат записывается с запретом перезаписи в новый result.json; пароль
не передаётся агенту. На момент последней проверки результат ещё пуст:
ожидается ввод пароля/завершение probe. Успех проверки не объявлен.
Локальный указатель evidence: android-poc/app/build/runtime-shape-current.txt.

## Полученный результат

После ввода пароля fetched runtime-shape.json: generation_stable=true,
lsi имеет root object/inbounds array/tag string; inbounduser — root object,
users array из 10 записей, email string и account object/id string.
Все 10 клиентов совпали с generated config. Empty list не наблюдался.
Тип account не подтверждён: recognized_vless_account_type=false, account
имеет unknown_fields=true. Это не ошибка VPN и не повод менять Xray.
Нельзя нормализовать неподтверждённый тип как vless.

Подготовлено локальное уточнение probe: добавить allowlisted поле type и
санитарные boolean сравнения двух известных названий поля (@type/type) с
фиксированными кандидатами protobuf URL, protobuf name и short vless.
Неизвестные значения не выводятся. 10 тестов probe прошли.
Новый SHA256: eafbf535befd9a576104611eebe84611a82db40e26d20f8df6a0e999d5d9f692.

Дополнительный запуск требует подтверждения: новый файл
/tmp/family-runtime-shape-20261011-eafbf535.py и отдельный result JSON,
тот же единственный loopback API и два read RPC, те же PID/binary/config
после перепроверки процесса, без restart/БД writes. Пароль — только в
отдельном окне. Старый script/result сохраняются. До запуска строгий
production parser остаётся незавершённым; unsupported type даёт unknown.

## Продолжение по общему разрешению пользователя

Повторный probe также подтвердил 10 UUID/email, стабильный generation и
тот же shape. @type/type не распознаны. Дополнительный ограниченный read RPC
без sudo проверил фиксированный _TypedMessage_: у всех 10 account значение
xray.proxy.vless.Account; кроме него/id неизвестных account fields нет.
Flow у этих записей отсутствует. Значения account в stdout не выводились.
Эта последняя type проверка сравнила /proc/stat до/после, не является полным
generation proof и не объявляется таковым. Полный generation ранее проверен
probe с sudo. Источник фактического type — RPC сервера, не предположение.

Добавлен quota_runtime_adapters.py: bounded CLI runner, Linux generation с
exe identity, строгий parser подтверждённых lsi/inbounduser shapes и
RuntimePolicyReader с доверенным явным role/id/remark/tag mapping. Ошибки
санитизируются, localhost only, email filter/reset/mutating RPC отсутствуют.
Пустой {} не нормализуется в users:[] — отсутствие пока unknown. Mapper
читает единый read-only snapshot и отклоняет extra/remote/missing bindings.
Этот mapper ещё не настроен/не установлен на VPS.
Девять adapter tests прошли, включая executor и настоящий payment receipt.

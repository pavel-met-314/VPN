# Рабочая интеграция: user02, общий учёт и команды

Пользователь разрешил продолжать без отдельных утверждений и выбрал user02
для первого рабочего пилота. Запреты limitIp/обновлений/публикации секретов
сохраняются. Субагенты не используются.

## Реализовано локально

quota_runtime_adapters.py: фактические lsi/inbounduser schemas, bounded CLI,
полный список пользователей, exact _TypedMessage_=xray.proxy.vless.Account,
read-only policy/bindings snapshot и явный trusted role mapping.

quota_collector.py: сериализованный один poll, два направления одного email
на аккаунт независимо от числа подключений. statsquery всегда reset=false.
Перед/после generation, deadline, обязательны обе directions. Ошибка не
обновляет valid_at, finite stale создаёт latch/intent по прежней политике.
Потери поколения сохраняются как degraded gap. Collector не мигрирует,
не включает VPN, не завершает intents и пока не запускается службой.
Фактический серверный statsquery подтвердил root stat, два направления и
name/value shape; значения и email не публиковались, counters не сбрасывались.

quota_entry.py: доверенный административный вход только для явно migrated
accounts и configured admin IDs. Prepare/execute под shared gate; approve
claim до runtime, чужие claims не забираются. Exact retry не добавляет дни.
Потерянный prepare response при наличии durable command сохраняет claim;
ошибка до prepare освобождает только новый claim данного входа.
Это внутренний сервис, не публичный endpoint. Рабочие callers ещё legacy.

Проверки: adapters 9, collector 6, entry 6. Полный портал после adapters и
collector: 205 tests passed; entry добавлен после этого и отдельно прошёл.

## Проверка user02 на VPS

scripts/13w-pilot-inventory.py читает config и x-ui.db mode=ro. Выводит только
target existence/state, inbound IDs/ports/counts, UUID equality flags и native
used/limit. Никогда email/UUID/credentials/config values. Script SHA проверен
после передачи; открыт отдельный sudo терминал. Пароль вводит пользователь.
На последней проверке JSON ещё пуст, результат inventory не объявлен.
Службы/firewall/профили/working config не менялись.

## До рабочего cutover ещё требуется

- Завершить inventory и подтвердить точный mapping user02, обе local bindings
  и общий существующий limit/expiry/payment. Выключенный reserve не включать
  до готовности общего доступа и rollback.
- Подключить командный runtime apply и отдельное завершение intents:
  read membership не доказывает termination старых сессий. SQLite-only apply
  не заменяет применение к Xray. Restart helper должен быть ограничен,
  сохранять доказательства и поддерживать recovery без двойного действия.
- Маршрутизировать все project writers для migrated user02 через shared gate
  и entry (портал, бот, cron), а все access/used views через общий snapshot.
  Нельзя оставить legacy enable обходом exhausted latch.
- Production worker/collector composition, credentials-free process discovery,
  ограниченные права/systemd units и включение сначала shadow-only.
- Fresh backup/off-site SHA, стабильный L/R cutover без сброса расхода,
  user02-only activation, проверки block/payment/stale/recovery и отката.
- Проверка Android/портала/Hiddify/Clash и затем включение семейного резерва.

Этап не объявляется завершённым или deployed по локальным тестам.

## Текущее продолжение

Inventory user02 завершён: одна привязка к primary inbound 1/443, reserve
inbound 3/2443 выключен и к user02 не привязан. Аккаунт enabled, expiry=0,
native limit=0, native used=4777663476 bytes. Config connections пока пуст.
Состояние рабочей системы при inventory не менялось.

RuntimeVerifier различает полностью проверенное стабильное несовпадение
membership (RUNTIME_STATE_NOT_APPLIED) и unknown API/schema/drift.
quota_runtime_apply.py резервирует durable action marker до внешнего действия:
для того же command/target автоматического второго restart не будет даже
после crash/потери ответа. Возможен безопасный остановленный retry, если crash
случился между marker и действием; требуется сверка, не слепой повтор.
RuntimeApply не является runtime proof или session termination proof.
Привилегированное действие пока только внедрённый callback, на VPS не установлено.

AdminService получил optional quota entry/service для явно migrated accounts:
require/free/extend/approve используют новый путь и ledger total в admin view.
Остальные accounts и конструкторы сохраняют legacy. Processing admin action
можно повторно сверить через quota journal; failed result восстанавливается
только после confirmed quota command. TelegramStore legacy busy поведение
сохраняется по умолчанию. Portal/Telegram/cron composition ещё не подключена.

Итог полного локального запуска: 222 portal tests passed; 105 quota tests
прошли до последних apply/admin routing дополнений. Crash after action marker,
lost prepare/action/admin result, busy replay и exhausted payment проверены.

Перед следующими серверными изменениями открыт отдельный sudo терминал для
fresh backup ранее проверенным 13a-pilot-backup.py (SHA после scp сверён).
Создаёт новый архив без удаления старых; службы не перезапускает.
На последней проверке result отсутствует: ожидается пароль/backup completion.
Указатель remote result лежит в ignored QA/user02-backup-remote.txt.
Без готового проверенного backup рабочий cutover не начинать.

## Fresh backup и теневой наблюдатель

Backup PASS: /var/backups/family-vpn/reserve-pilot-20261011T105247Z/snapshot.tar.gz.
SHA256 ba51538792fc5e497171321202289b59937c988f098ff86b57618628c5a97b8c.
Архив скопирован без перезаписи в
C:/Users/Huawei/Desktop/VPN-backups/user02-before-cutover-20261011T105247Z;
off-site SHA совпал. Старые архивы не удалялись, working VPN не менялся.

Подготовлен отдельный shadow package из 11 строго разрешённых файлов:
SHA256 2c7f4877dd91791e85c59213db871b249dba8056e3285ae1d7e2091d16c76bad.
Новый service family-quota-shadow-user02 использует только stdlib runtime,
read-only XuiDatabase, Linux generation и statsquery reset=false. Пишет только
/var/lib/family-quota-shadow-user02/shadow.db и санитарный summary. Не подключён
к доступу, оплате или profile issuance. Restart policy относится к shadow
observer, не к x-ui. Root нужен для /proc/exe; NoNewPrivileges, ограниченные
capabilities, readonly filesystem и loopback network policy заданы в unit.

Первичная shadow baseline: native L + delta после raw R. Generation вокруг
L/R обязателен, историческая неполнота legacy_partial сохраняется. Наблюдатель
после restart использует прежний checkpoint, не повторяет baseline.
Отключённые/отсутствующие counters не подменяются нулём.

Installer создаёт только новые code/data/config/unit paths; отказывает,
если они уже существуют, проверяет package SHA и точный manifest, не делает
tar extractall. Start/enable затрагивает лишь новый shadow service. При отсутствии
трёх свежих samples новый service stop/disable, evidence сохраняется.
Данные рабочей системы не восстанавливаются из старой БД.

Локально прошли три bootstrap tests и две проверки package integrity/traversal.
Installer и package скопированы, SHA обоих сверены. Открыт sudo терминал
установки; на последней проверке result отсутствует/пуст. Установка не
объявляется успешной до PASS и дополнительных observations.
Ignored QA pointer: user02-shadow-install-remote.txt в текущем runtime-shape QA.

## Подтверждённый запуск 11 октября

Первичная установка завершилась безопасным FAIL: у user02 в live StatsService
ещё отсутствовали оба счётчика. Пустой ответ не был принят за нулевой расход;
новый shadow service остановлен/выключен, рабочие службы не менялись.

Через исходное primary подключение user02 выполнен короткий отдельный native
клиентский запрос: HTTP 200, 214 bytes. Перед запуском сверены existing UUID,
enable, expiry и limitIp=0 без изменения этих полей. Временный клиент завершён,
его собственные временные файлы убраны; profile/ссылки в чат не выводились.

Resume проверил байты/SHA всех установленного кода и unit по прежнему immutable
package. PASS: три свежих samples, revision=3, quality=degraded. Последующая
read-only systemctl проверка: observer active/running, NRestarts=0,
ExecMainStatus=0. legacy_partial относится к исходному native L, не скрывается.
Это не подтверждение finite enforcement или рабочего reserve.

Подготовлен scripts/13w-shadow-status.py: два fresh samples через 6 секунд,
проверка revision/valid_at/неубывания total и active рабочего x-ui/портала.
Скрипт не меняет working VPN; generic failure не печатает исключения/секреты.
Три локальные проверки readiness/progress прошли. Uploaded SHA сверён,
открыт отдельный sudo терминал. Итог ещё не получен; pointer в ignored QA:
user02-shadow-status-remote.txt.

## Чтение ledger для пилота

Добавлен QuotaSnapshotReader: mode=ro, query_only, один read transaction,
без инициализации отсутствующей БД. Общая выборка с QuotaStore исключает
различия pending/stale между reader/writer. Отсутствующий period теперь
возвращает контролируемый unavailable вместо TypeError.

ConnectionService получил explicit quota_accounts для постепенного cutover:
выбранный аккаунт использует injected ledger; остальные остаются legacy.
Unknown выбранного аккаунта даёт 503 без native fallback. Default injection
сохранён. Проверены concurrent WAL snapshot, неизменность БД при чтении,
missing/schema/period failures, сохранение legacy других аккаунтов и 503 pilot.
Working factories и права рабочего ledger ещё не менялись. Установленный shadow
package не заменялся этим новым локальным кодом.

Контрольный shadow status PASS: revision=86, два fresh samples advancing,
used_bytes=4777663476, limit_bytes=0, единственный gap legacy_partial.
x-ui и family-portal active до/после контроля. Весь локальный портал после
read-only/selection правок: 233 tests passed. Неактивный reserve остаётся
непривязанным к user02.

Следующее продолжение: [13x-generation-helper.md](13x-generation-helper.md).
Новый helper позволяет future worker работать от family-portal без root
импорта portal code; полномочия ограничены чтением core generation.

Generation helper установлен PASS и реально вызван от family-portal через
ограниченное sudo -n правило. Рабочие VPN службы не перезапускались. Root shadow
остаётся observer; production factories, общий worker, session termination,
bindings и reserve ещё не включены. Следующее обязательное действие — сборка
общего worker и маршрутизация project writers, затем user02 cutover.

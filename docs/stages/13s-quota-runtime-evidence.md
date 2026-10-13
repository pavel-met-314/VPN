# Этап 5Ф — подтверждение фактического runtime

Статус: локальный audit script, тесты и A12.14 утверждены и реализованы.
На VPS скрипт не копировался и не запускался; работающие службы не менялись.

## Что подтверждает текущий код

XuiAdmin абсолютный adapter проверяет SQLite и привязки, но не активный Xray.
restart_xui проверяет is-active. QuotaExecutor требует конкретный proof с
fingerprint/expiry/enable/generation; реальные источники этих данных пока
отсутствуют. Существующие successful pilot scripts проверяли только одного
синтетического клиента, новый generation и два управляемых сетевых запроса.
Их нельзя выдавать за универсальный verifier каждого семейного аккаунта.

Pilot generation использует PID/start_ticks; полноценная постоянная
идентичность процесса должна включать boot_id, PID и start_ticks, как уже
делает observer. Проверить процесс до и после сбора evidence. Изменение
generation, недоступность или устаревшая выборка дают unavailable.

## Ключевая граница доказательства

SQLite, panel API и текущий generated config не доказывают, что конкретное
состояние загружено процессом. Config мог измениться после старта, а динамическое
изменение runtime могло не попасть в файл. Доступность порта и успешный запрос
также не доказывают expiry и полный набор привязок; неуспешный запрос может
быть сетевым сбоем, а не запретом аккаунта.

Поэтому до проверки доступных возможностей установленной версии нельзя
выбрать точный механизм runtime proof. Не обещать GetUser/список клиентов
по RPC без проверки фактической поддержки. Xray/3X-UI не обновлять.

## Рекомендуемый следующий пакет: read-only инвентаризация

Подготовить локально новый scripts/13s-runtime-audit.py и его тесты.
Его отдельное выполнение на VPS согласовать после локальных проверок.
На этом пакете не менять quota_executor/XuiAdmin/production конфигурацию.
Документировать формат audit в A12.14, отдельно от confirmed proof.

Audit с явно заданными доверенными PID/путями:
- читает boot_id, /proc/PID/stat и exe, сравнивает process identity до/после;
- определяет установленную версию и доступные read-only API команды по
  разрешённому бинарнику; не запускает run/restart/update и не угадывает RPC;
- читает только нужные безопасные поля generated config: наличие
  HandlerService/StatsService, локальность API, число inbound и структура
  клиентских идентификаторов. UUID/email/config/Reality не выводятся;
- выводит только санитарный JSON: generation_stable, версии, capability
  names/flags, api_loopback, counts, evidence_time и unavailable reasons.
  Ни PID command line, ни полный config, ни ответы с credentials не печатать.
- использует ограниченные timeout и объём входа/выхода. Ошибки доступа не
  обходятся расширением прав. Read-only аудит не даёт verified=True.

Не подключаться к panel с pilot cookies. Не создавать пользователей,
inbound, firewall rules, runtime mutation или новый root helper. При отсутствии
нужного read RPC отметить это явно, не имитировать proof через is-active.
Если для /proc/config потребуется privileged чтение, отдельно согласовать
единственную ограниченную команду после проверки скрипта; не расширять sudoers.

### Возможные решения по результатам аудита

1. Если доступен проверяемый read API активных клиентов/привязок: проект
   adapter с generation вокруг RPC и сравнение с durable target. Срок
   подтверждается только там, где он действительно применяется/наблюдается;
   не приписывать expiry ядру, если его обеспечивает отдельная панель.
2. Если такого API нет: рассмотреть отдельный управляемый apply/restart
   helper с durable attestation загрузки и generation, закрывающий неизвестные
   динамические изменения. Одного чтения файла после restart недостаточно.
   Этот вариант затрагивает VPS и может прервать VPN, требует нового согласия.
3. Если достаточного доказательства получить нельзя: настоящий verifier
   остаётся unavailable; production ledger/admin активация откладывается,
   legacy режим продолжает работу. Fake verifier в рабочую схему не переносить.

## Локальные проверки

Фикстуры без реальных секретов: stat с пробелами/скобками в process name,
PID reuse, boot change, исчезновение процесса, смена generation во время
чтения, malformed/oversized config, API наружу, отсутствующие API команды,
timeout бинарника и исключение случайных credentials из stdout/stderr.
Проверить whitelist допустимых операций: никакого restart/write/update.
Реальные family profiles и QR не использовать.

## После локального пакета

Согласовать запуск санитарного audit на VPS без изменения работающей
службы. Сначала определить нужные права/пути, затем выполнить один audit.
Сохранить безопасный отчёт локально, не копировать config/секреты в чат.
На основании результата подготовить конкретный production verifier и его
проверки. Server restart, новая роль sudo, collector и activation сюда не входят.

## Для утверждения

Новый read-only audit script, тесты и A12.14. Без выполнения на VPS в этом
утверждении. Это необходимая проверка возможностей перед реализацией
настоящего RuntimeVerifier, а не новая имитация подтверждения.

## Результат локального пакета

Добавлены scripts/13s-runtime-audit.py и scripts/tests/test_runtime_audit.py.
Настоящие read операции ограничены /proc, указанным config и новыми CLI
процессами version/api --help. Проверяется boot/PID/start_ticks/exe inode.
Ни RPC, ни restart работающего Xray нет. Panel version и поддержка active
user RPC остаются unknown; сведения help не подменяют проверку API.

Config cap 4 MiB, CLI output cap 128 KiB, timeout 4s и bounded cleanup.
Не печатаются сырые config/CLI/ошибки/argv/пути/идентификаторы клиентов.
inventory_complete означает лишь успешный сбор, verified всегда false.
Учитываются IPv4/IPv6 numeric loopback и неоднозначный API inbound.
Сведения файла не объявляются активной загруженной конфигурацией.

Локальные фикстуры и настоящие дочерние процессы проверяют stat с пробелами
и скобками, inode/boot/generation изменения, отсутствие прав/процесса,
malformed/duplicate/oversized config, API наружу, CLI whitelist, tabbed help,
timeout/output cap/exit error и отсутствие synthetic secrets в stdout/stderr.
Скрипт не импортирует production quota executor и не создаёт БД/файлы.
Все 14 автоматических проверок прошли; проверка diff без ошибок пробелов.
Новых dependencies, git commit и серверных действий не было.

Следующий отдельный шаг — согласованный санитарный запуск на VPS после
проверки конкретных PID/binary/config и необходимых прав. Сначала сохранить
безопасный отчёт, затем выбрать реальный способ runtime proof. Этот пакет
не является разрешением на helper/sudoers/restart/production миграцию.

# Этап 5О — управление пилотом без клиентского VPN/SSH

10 октября 2026. Локальный этап. VPS не посещался, повтор трафика не выполнялся.

## Изменения

13m-server-controller.py выполняет управление на сервере: native panel
только http://127.0.0.1:24025, local probes/subprocess и файлы root guardian.
Windows tunnel, SSH и его stdout не используются. Session/cookies остаются
в защищённом private; будущий перенос сессии требует свежей авторизации и
зашифрованной доставки файлов, не вывода в чат. Пароли не сохраняются.

13m-detached.py отделяет controller и watchdog в независимые process sessions
с stdin=/dev/null, stdout/stderr в приватные файлы, close_fds=True.
Watchdog запускается первым. Launch один на защищённый каталог, PID/start_ticks
контроллера сохранены. 13m-launch.py допускает только явный флаг запуска,
новый staged /tmp/family-enforcement-<32hex>, текущего владельца и mode700,
обязательные staged файлы, server-local panel и запущенный observer.
Это не systemd daemon/автозапуск и не открытие панели наружу.

13m-server-cleanup.py независимо пытается выключить synthetic и резерв,
удалить только собственное неизменённое правило, остановить observer и вернуть
splice. Важное отличие от 5Н: routing restore до splice restart, чтобы новый
generated config не сохранил исключение. Посторонние edits не перезаписываются;
ошибка конфликтующего собственного правила явно сохраняется.

13m-watchdog.py ограничен 240 секундами до вмешательства; затем до 120 секунд
ожидает guardian restoration и выполняет финальные проверки. При необходимости
останавливает только зарегистрированный controller с совпавшими PID/ticks/path.
Повторно вызывает идемпотентный cleanup, сверяет guardian RESTORED,
отсутствие правила в generated config и результаты finish-cleanup/verify-final.
Выставление markers само по себе не считается проверенным откатом.
При проблеме панели/guardian/проверок rollback_verified=false; полного отката
при произвольном отказе сервера не гарантируем.

## Локальная проверка

Два Linux lifecycle теста (4,2 секунды): SIGHUP управляющей process session
не остановил detached worker/watchdog; SIGKILL controller оставил watchdog
живым, и тестовый cleanup завершился. Проверены повторный launch, приватность
каталога и максимальный deadline. Backend в этих тестах синтетический.
Реальный SSH disconnect не выполнялся: sshd на локальном стенде отсутствует.
Это проверка process/terminal hangup, не end-to-end рабочего SSH пилота.

Два теста server cleanup проверяют порядок routing→restart и независимое
выполнение stop/restore при panel errors. Пять native adapter и четыре executor
теста повторно прошли. Все новые модули компилируются. Никаких реальных
production panel calls, TLS передач или рестартов этим этапом не было.

## Следующий рабочий пакет и приёмка

Новый отдельный пилот с теми же границами: synthetic threshold2MiB,
panel64MiB, две producer-paced загрузки по8MiB, source180s, observer5s,
grace15s. Три плановых общих restart (splice/quota/restore), возможны дополнительные
fallback панели. Старый Windows 13l-runner для повтора не использовать.

До запуска: новый backup/off-site hash/integrity и семейные fingerprints;
staged files/ACL, новые panel cookies с base server-local, routing plan/test
до запуска source, root guardian/observer с отдельным архивированием journal.
Staged finish-cleanup.py должен завершать только собственные процессы;
verify-final.py проверяет реальный bind443 из БД, а не 127.0.0.1 по умолчанию.
Оба helper из предыдущего QA пакета необходимо перенести и проверить до launch.
Root guardian должен оставаться detached и разрешать один synthetic quota restart.

SSH используется только для доставки/старта/получения evidence. После
подтверждения launch разорвать своё SSH соединение; не повторять launch.
Controller и watchdog продолжают на сервере. После возврата SSH требуются
enforcement PASS по полным evidence и watchdog rollback_verified=true,
семейные fingerprints/health/443/отсутствие temporary rule/listeners,
закрытие собственной panel session и сохранение журналов/backups.
Если watchdog не подтвердил откат — результат не принимается независимо
от статуса передачи. Неподтверждённое выполнение после потери SSH сначала
сверять по launch/intent/result, не выполнять повторные загрузки.

Новые VPS mutations/доставка session cookies/трафик требуют отдельного явного
утверждения этого пакета. Текущее выполнение ограничено локальной подготовкой.
Production contract/source traffic, лимиты семьи, APK, commit/release не менялись.

## Утверждённый рабочий повтор — PASS

После явного утверждения выполнен один новый bounded synthetic пилот.
До изменений создан новый backup, проверены hash/integrity и защищённая
off-site копия. Routing diff проверен штатным Xray -test и применён hot.
Panel session безопасно перенесена в private с server-local base, mode600;
никаких паролей/профилей в чат не выводилось.

Отдельный controller/watchdog запущены на VPS, SSH launcher завершился.
Windows panel tunnel также потерял соединение при restart. Последующий SSH
read временно получил Connection closed; controller продолжил работу и
подтвердил enforcement, watchdog независимо завершил откат.
Это рабочая проверка независимости от закрытого SSH launcher и потерянного
Windows tunnel, не тест аварии всего VPS или SIGKILL controller на VPS.

Порог ledger2MiB обнаружен на 3 775 666 bytes (age1888ms, без issues,
поколение стабильно). Обе передачи имели HTTP200 и положительный частичный
body до перерыва; завершились после trigger с curl exit56:
primary2 547 712 bytes, reserve2 555 904 bytes из8MiB каждая.
После подтверждённого restart оба новых probes дали HTTP000/exit35,
ноль payload при independently healthy TLS source. Executor intent durable
terminate=1/done=1; неизменённый verify_result повторно принял evidence.
Enforcement status PASS, family_preserved=true, cleanup_errors=[].

Source принял ровно два запроса, передал5 120 000 полезных bytes и остановлен;
максимум16MiB не превышен. Перерасход за опрос/disable/restart наблюдается;
этот результат не доказывает byte-exact лимит или отсутствие потерянного
аварийного хвоста. Проба grace15s при потере collector на VPS отдельно не
выполнялась; политика ранее проверена локально.

Watchdog rollback_verified=true, guardian_restored=true, обе независимые
финальные проверки прошли. Повторные read-only проверки подтвердили:
synthetic/резерв disabled, limitIp сохранён, правило отсутствует в template
и generated config, временные listeners/процессы отсутствуют, splice drop-in
и service override отсутствуют. Все10 семейных записей, привязки и основной
config совпали с baseline; x-ui/портал active, health200, реальный listener443
доступен. Observer inactive. Native logout инвалидировал server session;
server/local cookies и session удалены, собственный tunnel завершён.

Три плановых возврата TCP443:1,058 /1,051 /1,050 секунды.
Дополнительных routing restart не было. Это доступность listener, а не
гарантия времени восстановления VPN на телефоне.

Evidence сохранены на сервере и в ignored qa-enforcement-detached-*.
Archive SHA256 совпал при скачивании, обе SQLite integrity_check=ok.
Журналы, intent и backups сохранены; старые архивы не удалены.
Watchdog не повторяет panel calls во время уже успешно запрошенного restore:
при cleanup_errors=[] ждёт guardian и всё равно проверяет окончательное
состояние независимо. Это изменение проверено непосредственно в пилоте.

Семейный резерв, постоянный splice/collector, миграция расхода, production
enforcement и API/Android deployment не выполнены. Следующий этап — отдельно
подготовить production интеграцию с migration boundary/единственным writer,
durable quota latch и проверкой fail-closed при потере учёта. PASS данного
synthetic пилота не разрешает автоматически включать резерв для семьи.

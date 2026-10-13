# Android — проверка и приёмка

Дата: 02.10.2026. Это локальная тестовая сборка, не стабильный опубликованный релиз.
Приватные адреса, credentials, профили и логи ядра в отчёт не включать.

## Автоматические проверки

- `:app:testDebugUnitTest`: стабильность канала, versionCode, некорректные метаданные,
  HTTPS/redirect hosts, конфликт allowlist/denylist, повреждённая контрольная сумма.
- `:app:assembleDebugAndroidTest`: Android JSON и PackageManager без тестовых libraries.
  `ClientSmokeInstrumentation` запускается только в disposable debug-приложении без
  сохранённого API-профиля и JSON. Проверяет строгие JSON numbers, ABI, исключения,
  удалённые приложения, конфликт allowlist, неизменность импорта и ping при выключенном VPN.
  Дополнительно запускает реальный главный экран: пароль скрыт по умолчанию,
  глазик показывает/скрывает текст, выделение сохраняется, recreation очищает
  пароль; кнопка назад в Settings — ImageButton, возвращающая на главный экран.
- `assembleDebug/lintDebug`, `assembleRelease/lintRelease`, `git diff --check`.
- Подпись v2/v3 и совпадение сертификата с опубликованной 0.1.0-alpha.1;
  versionCode 4, versionName 0.1.0.3, release не debuggable, ARM64 и license assets.
- update.json и SHA256SUMS должны соответствовать подписанной APK.

Пример запуска instrumentation на выбранном эмуляторе, после установки debug и test APK:

```powershell
& adb -s '<emulator-id>' shell am instrument -w `
  com.familyvpn.android.debug.test/com.familyvpn.poc.ClientSmokeInstrumentation
```

Тестовые файлы создаются в приватном хранилище debug-приложения и удаляются самим
тестом. Уже существующий профиль/импорт тест не перезаписывает: вместо этого он
останавливается. На телефоне семьи этот harness не запускать.

## UI на эмуляторе Android 16

- Светлая/тёмная темы: главный экран и Settings, читаемость, прокрутка, системные отступы.
- ru/en: все основные подписи, кнопки, ошибки и уведомления. Выбор сохраняется после
  нового открытия. Переключение темы/языка не вызывает дополнительный refresh.
- Увеличенный шрифт: кнопки не обрезаются; выбор языка становится вертикальным.
- Маскирование и показ пароля; пароль не сохраняется при recreation/process restart.
- App traversal: реальный перечень, поиск, системный переключатель, флажки, Apply,
  сохранение списка, корректное обозначение неприменённых изменений.
- Update: текущая версия, ручная проверка, ошибка сети/отсутствие стабильного релиза.

## Выполнено 02.10.2026 для 0.1.0.2

- Debug и release собраны; оба lint: 0 ошибок, 3 предупреждения
  (существующий INVALID_UID, targetSdk 35, доступная более новая версия Gradle).
- 6 JVM-тестов: 0 failures/errors; 9 Android instrumentation checks прошли.
- Подписанная release 0.1.0.2 установлена поверх 0.1.0-alpha.1 на изолированном
  Android 16 эмуляторе. Package UID сохранился; сертификат совпал, v2/v3 проверены.
  Проверка совместимости обновления не заменяет проверку сохранности реального профиля.
- ru/en, светлая/тёмная тема, возврат на главный экран и сохранение после force-stop
  проверены. При font_scale 1.5 кнопки языка вертикальные, подписи читаемы.
- Поиск Chrome, показ системных приложений, флажок и Apply без активного VPN
  проверены; сохранённое количество исключений пережило новый запуск.
- Release-проверка публичного канала завершилась без более новой совместимой
  стабильной версии. Job 2401 зарегистрирован: PERIODIC 24h, PERSISTED, сеть обязательна.
- update.json/SHA256SUMS соответствуют итоговой APK; release не debuggable,
  ARM64 и license assets присутствуют. `git diff --check` прошёл.
- Интерфейсные снимки находятся в игнорируемом app/build/final-*.png.
  Эмулятор использовал отдельную копию данных; пользовательские AVD не очищались.

Реальный трафик, APK download → Android confirmation → install и уведомление
о будущей стабильной версии ещё не проверены end-to-end. Физический телефон
не подключён; networking gate остаётся открытым. Коммит, публикация и VPS-деплой
не выполнялись; docs/context не изменялась.

## Исправления 0.1.0.3 — выполнено 02.10.2026

- Переработаны симметричная шестерёнка и центрирование значков; добавлены
  eye/eye-off и стрелка назад по образцу. Значки векторные, обе темы поддержаны.
- Маскирование задаётся явно после setSingleLine; глазик не меняет inputType,
  сохраняет текст и выделение. Пароль не сохраняется при recreation.
- Toast «Профиль успешно добавлен» (ru/en) показывается после успешной проверки
  и сохранения API-профиля. При ошибке успех не показывается. Реальный вход
  с пользовательскими credentials для этой проверки не выполнялся.
- 14 Android checks прошли: прежние 9 плюс 5 проверок UI пароля и кнопки назад.
- Debug и release собраны; lint 0 ошибок, 3 прежних предупреждения.
  VersionName 0.1.0.3, versionCode 4; подписанная APK и update.json согласованы.
- Подписанная 0.1.0.3 успешно установлена поверх 0.1.0.2 на изолированном
  эмуляторе. Проверка физического телефона и реального профиля остаётся открытой.
- Предыдущая 0.1.0.2 и её контрольная сумма сохранены. Публикация, VPS-деплой,
  коммит и применение предложений docs/context не выполнялись.

## Обязательные проверки на физическом телефоне

03.10.2026 проверена подписанная 0.1.0.4 на Samsung / Android 16.
Подробные результаты и границы проверки:
[PHONE_QA_2026-10-03.md](PHONE_QA_2026-10-03.md).
Вход/выход, реальный трафик на Wi-Fi и мобильной сети, пинг, потеря сети,
обход и снятие исключения при выключенном VPN проверены.
**Стабильный выпуск заблокирован:** Apply при активном VPN вызывает
`WindowManager.BadTokenException` и остановку туннеля. Полный цикл обновления,
суточное наблюдение и длительная работа остаются открыты.
Таблица ниже задаёт ожидаемое поведение; её строки не означают успешное прохождение.

Проверять именно подписанную APK. Подключить телефон к ПК по запросу тимлида.
Старый PoC, данные приложения и Hiddify не удалять.

| Сценарий | Ожидаемый результат |
| --- | --- |
| Вход, собственный профиль, выход | Поведение A1–A5 сохраняется; API-сбой не удаляет сохранённый профиль |
| Wi-Fi/мобильная сеть | Реальный трафик, DNS и выходной IP через VPS; сравнение с Hiddify |
| Пинг | HTTPS-проверка проходит через VPN, обновляется нажатием; без VPN — «—» |
| Ошибка пинга | «Недоступно», без автоматического отключения VPN |
| Смена сети | Старое значение сброшено; новое измерение через текущий туннель |
| Обход банка/браузера | Выбранное приложение выходит напрямую, контрольное — через VPS |
| Снятие исключения | После Apply приложение снова использует VPN |
| Apply при активном VPN | Предупреждение, краткий разрыв, новая конфигурация; без циклов переподключения |
| Сон, фон, длительная работа | Нет аварий/утечек; состояние ядра не заменяет проверку интернета |
| Уведомления | Разрешение/отказ, одно уведомление на новую стабильную версию, открытие Update |
| Суточное задание | Сохранено после reboot; принудительный QA-запуск и суточное наблюдение |
| Загрузка APK | Прогресс, отмена, ошибки сети и нехватки места; текущая установка сохранена |
| Установка | Проверка хеша/пакета/подписи, системное подтверждение, отмена без повторного открытия |
| Обновление поверх release | Прежний сертификат; профиль и настройки сохранены |

Для end-to-end Update нужен отдельно согласованный настоящий стабильный релиз
с корректными APK/update.json/SHA256SUMS/исходниками. Не публиковать искусственный
stable-релиз ради QA. Неверный хеш/подпись проверять изолированными fixtures,
не подменяя публичные release-assets.

Networking gate остаётся открытым до проверки этой матрицы и решения тимлида.

## Подготовка стабильной 0.1.0.5 — 03.10.2026

Тимлид сообщил о собственной проверке и явно разрешил нетестовый выпуск.
Предыдущее решение по 0.1.0.4 сохраняется в отчёте как история найденного дефекта.

- VersionCode 6; исправлен Activity-контекст диалога Apply при активном VPN,
  с сохранением выбранной светлой/тёмной темы и локализованных подписей.
- Пометка «Тестовая версия» оставлена только в debug.
- Debug/release собраны; lint: 0 ошибок, 3 прежних предупреждения.
- 6 JVM-тестов: 0 failures/errors.
- 15 Android checks на изолированном Android 16 эмуляторе прошли, включая
  открытие диалога в режиме активного VPN, отмену и сохранность списка исключений.
  Первоначальная проверка через accessibility root оказалась ненадёжной;
  итоговая проверка наблюдает фокус реального окна и возврат после отмены.
- Подпись v2/v3 проверена; сертификат совпадает с предыдущим постоянным ключом.
- APK, update.json и SHA256SUMS согласованы; только ARM64, minSdk 24,
  targetSdk 35, release не debuggable.
- Повтор исправленного сценария на физическом телефоне в этой сессии
  не выполнялся: тимлид явно отказался от повторного подключения телефона,
  подтвердил собственную проверку и решение о выпуске. Остальные ограничения
  прежней физической проверки перечислены в PHONE_QA_2026-10-03.md.

Публикация проводится по решению тимлида; незавершённые проверки
не объявляются выполненными только из-за перевода релиза в stable.

## Доменные исключения 0.1.0.6 — 03.10.2026

Подготовлена локальная подписанная версия 0.1.0.6, versionCode 7.
Коммит, публикация, VPS и API портала не затрагивались.

- 10 JVM-тестов: 6 прежних + 4 нормализации URL/IDN, ошибочного ввода,
  дубликатов и границ поддоменов; 0 failures/errors.
- Debug/release собраны; lint: 0 ошибок, 3 прежних предупреждения.
- На изолированном Android 16 эмуляторе прошли прежние 15 Android checks
  и DomainBypassChecks: legacy-миграция приложений, default пустого списка
  доменов/включённых поддоменов, атомарная запись, отказ некорректного значения,
  вкладки, оба языка/темы, сохранность черновика и строки поиска при recreation,
  добавление/дубликат/удаление/Apply, отмена диалога при активном VPN.
- Libbox.checkConfig принял domain и domain_suffix в синтетическом полном
  импортированном JSON и конфигурации API-профиля. Проверены порядок DNS/sniff/
  bypass/прежних правил, уникальный direct tag, сохранность DNS servers/rules,
  прежних маршрутов и исходного JSON. Импорт без DNS servers отклонён до мутации.
- DomainNetworkChecks прошёл с настоящим TUN и локальным SOCKS5 стендом:
  example.test DIRECT, control.test PROXY; m.example.test PROXY в exact-режиме
  и DIRECT с поддоменами; badexample.test остаётся PROXY на том же IP.
  После снятия исключений корневой/поддомен снова PROXY. Исключённый отдельный
  UID com.familyvpn.qa работает DIRECT, контрольный запрос другого UID — PROXY;
  после снятия исключения helper снова PROXY. Несовместимый кандидат без DNS
  сохраняет настройки, исходный импорт и действующий туннель.
- Для нативной проверки использован x86_64 libbox из того же закреплённого
  commit 1.14.2, Go 1.25.5 и тех же build tags. ARM-транслятор эмулятора дал
  SIGILL внутри libndk_translation; это не считается успешной проверкой ARM64.
  Production libbox.so побайтно совпадает с подписанной 0.1.0.5.
- Подпись v2/v3 проверена; сертификат SHA-256 совпадает с постоянным ключом:
  b9ad02cb8389777a2955ae84e14abc51cce68f8ae0bfcc55aec594aae1434594.
  APK только ARM64, minSdk 24, targetSdk 35, release не debuggable.
  SHA-256 APK: 6a66c93b31c83d704ce38e9190b6bfa7955e2bf26a874d6d020050e38750743f.
  update.json/SHA256SUMS согласованы с APK. Старые артефакты сохранены.

Стенд и команды: [qa/domain-network/README.md](qa/domain-network/README.md).
Сетевые проверки выполнялись на HTTP sniff, без VPS. TLS/QUIC и DNS reverse
mapping проверены конфигурационно; end-to-end трафик этих механизмов и новая
функция на физическом ARM64 телефоне в этой сессии не проверялись.
Это границы проверки новой функции, а не отмена прежнего стабильного 0.1.0.5.
Решение о публикации 0.1.0.6 принимается отдельно после просмотра результата.

## Локальная проверка диагностики 0.1.0.7 — 2026-10-04

- JVM: 16 тестов прошли (6 прежних policy, 4 domain normalizer, 6 diagnostics).
  Проверены GMT+3, 3/2 раунда, grace, scheduling gap, interruption и monotonic time.
- Backend: 50 тестов прошли, включая 11 diagnostics. Авторизация без Xray,
  строгая схема/ограничения, idempotency/conflict/rate limit, чужой recovery,
  GMT+3 и предельные timestamp, безопасный 503, lease/retry/TTL и per-admin delivery.
- ClientSmokeInstrumentation: прежние UI/domain проверки и DiagnosticChecks
  прошли на отдельном Android 16 x86_64 debug-эмуляторе с закреплённым QA-ядром.
  Новые проверки включают кольцо/очередь, redaction, повреждённую строку,
  immutable TXT, последние 80 событий, восстановление, retention, просмотр
  ru/en dark/light, ручные/автоматические инциденты, Retry-After, владельца,
  сохранение rotated token до отправки и остановку ambiguous refresh.
- Release assemble/lint прошли: 0 ошибок, 3 прежних предупреждения
  AndroidPlatformBridge INVALID_UID, targetSdk 35 и версия Gradle plugin.
- Signature v2/v3: прежний сертификат SHA-256
  b9ad02cb8389777a2955ae84e14abc51cce68f8ae0bfcc55aec594aae1434594.
  Native ARM64 libbox.so побайтно совпадает с локальной 0.1.0.6.
- APK SHA-256: ce57dd4e957df9139cb7152376ce537fe555cdb745e68b411a4206325bc7f4b7.
  Артефакты: app/build/distribution/0.1.0.7/.

Инциденты и доставка испытывались синтетическими результатами и mock-клиентами,
без реального Telegram и пользовательского телефона. Реальное обновление
портала и end-to-end доставка админам остаются отдельной проверкой после
согласования развёртывания. Это локальная кандидатная сборка, не публикация.

Сетевой регресс 0.1.0.7 также прошёл: HTTP TUN direct/proxy, общий IP,
exact/suffix boundary, снятие доменного исключения и сочетание с обходом
приложений. Стенд loopback, без VPS; INSTRUMENTATION_CODE -1.


## Автоматическая диагностика 0.1.0.8

Расширение описано в android-poc/DIAGNOSTICS.md: прямые/профильные DNS/TCP/TLS/HTTPS
пробы, ручной запуск, безопасные категории ошибок ядра, схема 2 и история VPS.
«Обход VPN» расположен перед последней карточкой «Логи и диагностика».
Локальная подписанная APK — 0.1.0.8/versionCode 9. Развёртывание backend, коммит
и публикация требуют отдельного согласования. Сначала backend, затем APK.
Android QA выполняется на отдельном эмуляторе; телефон пользователя не используется.

## Приёмка 0.1.0.9: устойчивые сессии

Backend: temp SQLite, concurrent same token/ID, backend restart, replay after
access expiry, refresh expiry, wrong ID, legacy reuse, logout/admin revoke,
changed secret, strict safe body/422 redaction. Android: pending persisted before
HTTP, failure before send, ambiguous response + memory reset, successor write
failure, expired replay successor committed before next rotation, memory access
reuse, backend update required, true auth stop, legacy uncertainty/profile/settings,
owner mismatch and report/recovery retry. Main thread status-read must complete
while another thread holds the operation lock. Reauth selection checks cover
same portal+username without profile GET, old profile_id match, foreign account,
foreign portal and identity fetch failure.

Instrumentation uses only an own disposable debug emulator and synthetic data.
The `session_restart=prepare` / force-stop / `session_restart=resume` scenario
checks actual Android process restart; API is replaced by a synthetic client.
This is not production HTTP response-loss or real Telegram delivery.
Phone installation, old Android runtime and live DNS/TLS/QUIC scenarios remain
separate acceptance work. Actual run evidence is in distribution/0.1.0.9/VERIFICATION.md.

## Manual primary/reserve — local stage 4

Contract: contracts.md A12; implementation/results: docs/stages/13-manual-connections.md.
Disposable debug emulator only; do not use an installation containing real profiles.
Full ClientSmokeInstrumentation includes ManagedConnectionChecks. Optional arguments:
`connections_only=true`, `native_connections=true`, `connection_restart=prepare/resume`.
Native checks require VPN permission on the own QA emulator; synthetic peers use loopback.
No VPS, live credentials or Telegram delivery are involved. Production ARM64 library
is unchanged; the emulator uses the existing separate qaLibbox x86 artifact.

Acceptance: selected vs active; choose without reconnect; serialized explicit switch;
native validation before disruption; core-start failure without fallback; HTTPS failure
keeps chosen runtime; active bypass apply does not consume a pending selection;
legacy encrypted migration; process restart; cached unavailable vs explicit disabled;
403/expired denial; 404/405 fallback only; malformed/incomplete catalogs; same-account
session restoration vs foreign owner; refresh race preserves selection; diagnostic
snapshot/owner and interrupted observation; imported JSON remains separate.

08.10.2026: 21 JVM tests passed; Debug/Release compile/lint passed; full Android 16
instrumentation, optional native loopback checks and process restart passed.
Local evidence: app/build/qa-connections-stage4/. Phone and real two-inbound networking,
quota enforcement, signing/version bump and publication remain future stages.

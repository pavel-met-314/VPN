# Общие фабрики существующих callers

Дата: 12.10.2026. Следующий локальный этап после 13an.

## Результат

Конструкторы в main.py, client_api.py, tg_admin.py, telegram_bot.py и
billing_cron.py используют приватные общие фабрики quota_composition.py.
Без явной инъекции `_quota_routing` сохраняется прежний путь. Объект
`_CallerRouting` готовится отдельной trusted фабрикой с общим WorkerGate,
фиксированными settings и соответствием username/email/effective inbound.
Изменение settings или привязки после подготовки отклоняет routing.

Загрузка YAML не создаёт этот объект. Даже непустой quota_worker.accounts при
enabled=false не переводит аккаунты на новый путь; enabled=true по-прежнему
отклоняется. Это локальная сборка зависимостей, не production migrated authority.

При инъекции HTML/API читатели используют общий read-only quota view. Fence
даёт отказ до генерации персонального профиля; снятый fence без полной runtime
приёмки сохраняет unknown/503. Mini App и бот передают выбранные admin actions
через worker bridge с настоящим Telegram principal и используют guarded legacy
writer/store. Pending или недоступный worker не вызывает старое продление.
Действующий worker сохраняет исходные writer/store для завершения команды.

HTML billing form для выбранного аккаунта отвечает 503 до native/policy записи:
cookie admin не предоставляет Telegram principal, подмена актёра не допускается.
При любом явном routing cron сохраняет чтение и напоминания, но пропускает старые
native disable и global restart, включая невыбранные аккаунты. Иначе общий restart
мог бы затронуть выбранные аккаунты. Новый system-expiry dispatch здесь не создан;
его отсутствие не позволяет принимать эту сборку как production cutover.

## Проверки

9 новых caller tests: disabled default, изменение scope, fence/read unknown без
выдачи профилей, недоступность worker без fallback, bot pending/completed/replay
с одним financial receipt, Mini App authentication перед command submit,
HTML отказ до записи и cron default/routed поведение. Все внешние уведомления
в этих проверках подменены; используются только синтетические локальные базы.

Полный Windows portal discovery: 394 tests, OK, 14 skipped (до добавления двух
дополнительных caller checks). Финальный related прогон включает все 9 caller
checks и фабрики/guards/bridge. Linux related проверяет чистые quota модули;
web tests на Linux не запускались. Числа и hashes: evidence/13ao-caller-routing.json.

Для Windows web проверки зависимости из существующего requirements установлены
в игнорируемый `.context-state/runtime/portal-deps`: itsdangerous 2.2.0,
qrcode 8.0, bcrypt 4.0.1. Исходно отсутствовали первые две библиотеки, а глобальный
bcrypt был несовместим с passlib. Глобальное окружение и requirements не изменены.

## Граница этапа

Routing/guards доверяют Python composition и не являются OS security boundary.
Raw instances/private SQL могут обходить их. Межпроцессный gate inode, отдельные
UID, permanent units, production authority/config loader, HTML principal,
system-expiry commands и полный worker/broker/Xray runtime требуют приёмки.
Mixed accounts временно теряют старые операции с global restart при инъекции.

VPS, production config/units, runtime_accepted и broker не изменены. Строгая
15-секундная lease с ранней блокировкой сохранена. Commit не создан,
каноническая память docs/context не изменена.

Следующий этап — подготовить доверенный deployment routing/authority и закрыть
оставшиеся system callers до разрешения production activation.

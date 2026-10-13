# Защита legacy мутаций в staged composition

Дата: 12.10.2026. Основание: следующий этап после 13am; legacy guard hooks
и общая сериализация из 13y/A12.22. Explicit локальная подготовка.

## Результат

В `quota_composition.py` добавлены приватные legacy adapters и фабрики.
Оригинальные XuiAdmin/TelegramStore не изменены: worker продолжает использовать
свои trusted writer adapters. Guarded legacy instances требуют непустой
выбранный account set и тот же WorkerGate, что используется worker.
Нет загрузки authority из shadow.db/наличия процесса/доступности broker.

Guarded XuiAdmin отклоняет все пять старых операций для managed email:
extend, set expiry, expire now, clear expiry, disable. Reject выполняется до
SQLite open/commit. apply_absolute_target закрыт в legacy instance как
worker-only операция. Прямой и background restart не запускают process/thread.
Так как x-ui restart влияет на все роли, restart=true для любого аккаунта
также отклоняется до commit при наличии managed accounts. Unmanaged mutation
с restart=false выполняется под shared gate; нового runtime apply этим нет.

Guarded bot store отклоняет set_requires_payment для managed username,
legacy claim/release/finalize/resolve его payment request и worker financial
finalizer. Отсутствующий request fail closed. Чтение request ownership и
разрешённая unmanaged запись выполняются под shared gate. Read/admin-action
journal/прочие metadata методы делегируются без изменения. Создание нового
pending payment request не является approval/claim и сохраняется.

`_prepare_guarded_admin_service` соединяет matched worker bridge, read view,
guarded native writer и guarded policy store. Конструирование не вызывает
RPC. Managed admin actions уходят через worker; legacy fallback в этом
instance защищён. Worker executor использует исходные writer/store и может
завершить согласованную команду. Существующие public signatures/HTTP/wire
protocol и production config activation не менялись.

## Проверки

12 новых guard tests: managed native операции до DB open, глобальный restart
до commit для other account, отсутствие process/thread, absolute-target escape,
shared gate конкурентного unmanaged вызова, managed/unmanaged policy,
payment claims/finalizers, unknown request, explicit gate/selection, busy gate,
согласованная admin factory. Bridge test дополнен полным pending->completed
с guarded AdminService и отдельным worker writer.

Windows initial guard suite: 12 OK. Windows общий quota/connections/admin и
Linux related результаты, hashes: `evidence/13an-legacy-guards.json`.
Web read integration по-прежнему исключён из общего Windows прогона по
отсутствующему itsdangerous; web routes здесь не менялись.

## Граница гарантии

Это cooperative guard для trusted Python callers, не OS sandbox. Прямое
создание raw XuiAdmin/TelegramStore, обращение к приватному SQL/файлу и
неинжектированные старые callers могут обходить его. Правильный gate inode,
deployment права и ownership отдельных UID требуют отдельной приёмки.
Store proxy перечисляет защищаемые policy/payment методы; новые mutators
должны отдельно включаться в guard review.

main.py, Telegram bot, Mini App и billing_cron ещё не переведены на общие
factories. Staged account selection пока не production migrated authority.
enabled=true всё ещё запрещён. Поэтому глобальная защита работающего VPS
не заявляется; отсутствие broker не снимает запрет у guarded instance.
С mixed managed/legacy accounts старые global-restart операции будут busy/
failed до отдельного broker-owned runtime routing, что нельзя включать скрыто.

Следующий этап — перевод caller constructors на единые factories с
disabled default, явным выбором authority и проверками отсутствия fallback.
VPS, production config/units, broker, runtime_accepted, HTTP/wire contracts,
каноническая память и git commits не изменены.

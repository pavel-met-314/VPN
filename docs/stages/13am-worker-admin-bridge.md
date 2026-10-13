# Адаптер админских команд к worker

Дата: 12.10.2026. Основание: следующий этап после 13al; staged caller bridge
по архитектуре 13y/A12.22. Подключение явно через dependency injection.

## Реализация

В `quota_entry.py` добавлен приватный `_WorkerAdminEntry`, совместимый с
существующим quota_entry slot AdminService. Он отправляет Command через
staged clients, не выполняет QuotaExecutor локально и не пишет quota.db/x-ui.
`_prepare_worker_admin_entry` в composition создаёт adapter из выбранных
accounts, настоящих config.telegram.admin_chat_ids и read-only XuiDatabase.
AdminService и существующие HTML/Mini App Telegram-auth principal используют
Principal(telegram_admin, real actor ID); новый portal username principal в
этот bridge не добавлен. Публичные сигнатуры/HTTP/wire protocol не менялись.

AdminService сохраняет processing admin action перед dispatch и использует
стабильный command ID admin-action:<record-id>. Accepted/preparing/executing,
blocked/unavailable и неизвестный результат дают REQUEST_BUSY. Они не
закрывают admin action, не освобождают worker payment claim, не вызывают
старые extend/expiry/claim methods. Повтор с тем же admin key — отдельный
явный запрос с тем же command ID. Изменение immutable identity — conflict.
После потерянного ответа adapter не делает автоматического второго dispatch.

Completion допускается только при accepted reply с совпадающим command ID
и command_state=completed, плюс read-only transaction quota.db подтверждает:
inbox completed, commands confirmed, точное совпадение typed inbox payload,
prepared account/email/actor/action/days/payment ID и target/policy proof.
Target expiry/paid соответствуют prepared; enable не может стать true против
prepared false. Этот read не создаёт отсутствующую DB и не мигрирует schema.
Затем прежний complete_admin_action сохраняет результат. Потерянный ответ
после commit восстанавливается из succeeded admin record без нового dispatch.

Completed financial receipt является историческим результатом команды.
Adapter отдельно получает текущий общий access view: unknown отображается
как vpn_state=unknown, known deny как disabled. Отсутствие fence и completed
команды не объявляются действующим VPN доступом. Существующий локальный
QuotaEntry без нового access_status сохраняет прежнее поведение.

## Проверки

11 новых tests: pending->completed/replay без legacy extend, потерянный
submit response без retry, unavailable worker без policy/native изменения,
worker-owned payment claim/approve с сохранением free policy, потеря admin
completion response, ложный completed без ledger receipt, tampered proof,
conflict admin key, broker deny после financial completion и config factory.
Linux test также проходит через настоящие SocketClient/SocketServer,
SO_PEERCRED, durable inbox и worker stages, а не только endpoint mock.

Windows bridge suite: 11 tests OK, 1 Linux-only skipped. Linux bridge: 11 OK.
Linux related bridge/routing/clients/composition/finance: 50 OK, 1 root-only
skipped (до добавления отдельного socket bridge test). Общий Windows набор
quota/connections/admin и SHA256: `evidence/13am-admin-bridge.json`.
Web read integration по-прежнему исключён по отсутствующему itsdangerous.

## Границы

Production callers не подключены автоматически. enabled=true продолжает
отклоняться; в config нет migrated authority. Выбранные accounts не идут в
legacy writers только в явно инжектированном AdminService instance. Global
legacy mutation guards, billing_cron, другие bot команды и HTML mutation
paths ещё требуют полного перевода. Reject payment action не переведён.
Конкурирующие independent writers/shared gate и ownership deployment не
принимаются этим локальным bridge.

Receipt чтение использует worker-owned ledger; доступ portal UID к WAL/SHM
нужно принять отдельно. Исторические completed результаты не перепроверяют
live runtime при admin succeeded replay; для текущего состояния используется
read view. Runtime/counters/broker proofs в финансовых tests синтетические;
реальный socket test не является full actual Xray/broker приёмкой.

Следующий этап: общий guard legacy мутаций для явно migrated accounts и
интеграция оставшихся callers. Production cutover остаётся выключенным.
VPS, broker, runtime_accepted, HTTP/wire contracts и каноническая память не
изменены; коммит не выполнялся.

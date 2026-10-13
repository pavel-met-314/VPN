# Системная проверка истечения срока через worker

Дата: 12.10.2026. Локальный этап после 13ao. Закрывает system caller cron;
deployment authority и включение production остаются отдельным этапом.

## Реализация

Приватный `_WorkerExpiryEntry` в quota_entry.py и общая фабрика
`_expiry_caller_entry` готовят только типизированную команду expiry_reconcile.
Principal фиксирован: system/billing_cron. В запросе нет времени, email,
target enable/expiry, payment approval или Telegram ID. Worker повторно читает
свою текущую policy через существующий ExpiryBackend/SafetyIntents.

Entry под shared WorkerGate читает существующий ledger через read-only reader,
native traffic и billing policy через SQLite mode=ro/query_only. Исчезнувший
файл/аккаунт, неправильное состояние, busy gate и socket error не вызывают
старой записи или создания пустой БД. Gate освобождается до socket IO.

Стабильный command ID — SHA256 от account, ledger period, native expiry,
сохранённого requires_payment/updated_at и последнего financial receipt ID
для аккаунта. Receipt ID различает одинаковые policy values при секундной
точности existing updated_at. Это локальный fingerprint версии trusted policy,
не новая monotonic policy-revision schema и не доказательство runtime authority.
Обычная observation/stale revision ledger не меняет ключ. Потеря ответа и
повтор после завершения при неизменной policy повторяют прежнюю команду.
Изменение периода/срока/policy создаёт другую reconciliation; busy старого
inbox не обходится. Все старые receipts сохраняются.

Cron при явном routing отправляет reconciliation для selected expired paid
accounts до проверки Telegram link и независимо от bot_token. Unlimited,
future и free accounts entry не отправляет. Disabled default остаётся старым.
В routed instance старые native disable/global restart по-прежнему запрещены
для всех accounts. Для невыбранных accounts новый dispatch не добавлен.
Accepted — подтверждение приёма inbox, не завершения отключения/доступа.
Ошибки дают фиксированное сообщение в журнале без payload и private exception.

## Проверки

13 новых synthetic checks: fixed system power; default disabled; lost response
с durable replay; неизменность ключа при ledger revision; изменение receipt/
expiry; busy без native записи; future/free/unlimited; отсутствующие файлы без
создания; неверный response/command ID; unknown account; renewed native expiry
перед worker execution; safety termination перед completed без financial receipt;
cron без link/token; освобождение gate перед transport.

Windows related: 56 tests OK, 2 platform skips. Linux related: 47 tests OK,
без skips. Включены существующие composition/scheduler/admin bridge и на Windows
caller routing. Внешние уведомления подменены; broker runtime proof синтетический,
не результат реального Xray/VPS. Hashes: evidence/13ap-system-expiry-caller.json.

## Оставшиеся границы

Factory доступна лишь через trusted local injection; YAML enabled=true всё
ещё запрещён. Непустой accounts список сам по себе не включает worker.
Deployment/root-owned authority loader, UID/permissions/gate inode ownership,
HTML principal и полный worker/broker/Xray runtime не приняты. Current policy
fingerprint рассчитывается по существующим journals, без schema migration;
raw legacy SQL, rollback/replacement файлов и trusted-process compromise этой
cooperative границей не покрываются. Для live deployment нужна отдельная приёмка.

VPS, production config/units, broker и runtime_accepted не изменены. Строгая
15-секундная lease с ранней блокировкой сохранена. Commit и canonical memory
не изменены. Следующий этап — доверенная deployment authority и согласованная
проверка путей/прав перед production activation.

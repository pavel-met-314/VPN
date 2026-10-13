# Локальная сборка worker

Дата: 12.10.2026. Основание: следующий этап после 13ah; ранее согласованная
архитектура A12.22 и пакет 13y. Production cutover не выполнен.

## Реализация

`portal/app/quota_composition.py` содержит приватную `_compose_worker`.
Она принимает существующий migrated ledger, доверенные XuiAdmin/policy/runtime
adapters, allowlist аккаунтов, Authorization и BrokerClient с expected_uid=0.
Сборка возвращает CommandEndpoint и WorkerScheduler. Публичный wire contract
и production callers не изменены.

Один WorkerGate и quota.db используются Inbox, QuotaCommands, IntentJournal,
collector, SafetyIntents и обоими command backends. Финансовые операции
подключены через typed principal, QuotaFinance и QuotaPolicyFinalizer; старые
numeric actor journals сохраняют существующий recovery путь. System
expiry_reconcile обслуживается отдельным backend.

Collector читает generation через тот же BrokerClient до/после stats poll;
scheduler публикует только завершённое наблюдение, уже записанное в ledger.
SafetyIntents использует этот же broker для durable reserve/get. Корневой
broker продолжает самостоятельно обеспечивать строгие 15 секунд с ранним
guard; параметры broker этим этапом не изменены.

Перед созданием журналов проверяются mapping, roles, совпадение трёх
allowlists и наличие каждого account в ledger. Автоматической migration
baseline, запуска потока, socket bind/unlink, native write или RPC при сборке
нет. Создание journal schemas является явным локальным побочным эффектом.
Миграции разных SQLite баз не являются одной общей транзакцией.

## Проверки

Новые тесты `portal/tests/test_quota_composition.py` проверяют:

- общий gate, отсутствие runtime действий при сборке;
- committed observation -> BrokerClient publication;
- отсутствие публикации при ошибке stats;
- typed portal receipt, replay и recovery после повторной сборки;
- command-owned payment claim и подтверждение;
- отказ чужому peer/principal, несовпадающим allowlists и non-root broker;
- сохранение awaiting_runtime при отсутствии runtime proof;
- реальный Linux Unix socket/root SO_PEERCRED с generation и publication.

Linux root: 9 новых тестов OK. Linux обычный UID: связанные composition,
worker, finance, intents, scheduler — 65 тестов OK, 1 root-only skipped.
Windows: результат общего набора квот фиксируется в evidence/13ai-composition.json.

Первый общий Linux запуск был некорректно настроен: subprocess не наследовал
PYTHONPATH; системный Python также не содержит FastAPI. Повтор связанных
модулей с заданным PYTHONPATH успешен. Windows fixture сначала использовала
Linux default socket path; исправлено на абсолютный temporary path.
Windows web read integration требует отсутствующий itsdangerous, поэтому
не включён в повтор общего набора; production web routes здесь не менялись.

## Границы приёмки и следующий этап

Это завершённая локальная сборка существующих компонентов, но ещё не весь
production composition из 13y. Runtime verifier поставляется явно; в тестах
его proof синтетический. Root transport тест использует fixture endpoint,
а не полный настоящий broker/Xray. Автоматический runtime applier и enable
recovery отсутствуют: несовпадающий runtime остаётся pending. Отдельно нужны
общий broker-aware access view, inherited listener/service lifecycle,
перевод callers и полный worker/broker/Xray стенд на 10 аккаунтов.

Настоящий 3X-UI generator/persistence, Reality и capacity VPS по-прежнему
не приняты. runtime_accepted не изменён. VPS, рабочие сервисы, contracts.md,
каноническая память и git commits этим этапом не изменены.

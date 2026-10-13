# Управляемый lifecycle worker

Дата: 12.10.2026. Основание: следующий локальный этап после 13aj.
Архитектура 13y/A12.22. Production установка не выполнена.

## Реализация

В `quota_composition.py` добавлены приватные `_WorkerRuntime` и
`_run_systemd_worker`. Последний принимает готовую explicit composition,
проверяет inherited FD3 через существующий SocketServer.from_systemd и только
потом запускает обработку. Проверяются LISTEN_PID/FDS, Unix stream listener,
путь, socket owner/mode и root-owned parent. Fallback bind/unlink отсутствует.
Исходный FD3 остаётся открытым до завершения процесса; runtime закрывает
свою копию listener, не меняя inode manager-owned socket.

SocketServer и WorkerScheduler работают в двух non-daemon потоках под одним
stop Event. Неожиданный выход или исключение любой части останавливает
другую и возвращает фиксированную безопасную ошибку. Внешняя остановка,
SIGTERM/SIGINT прекращают циклы; существующие signal handlers восстановлены
при выходе. Signal entry разрешён только из main thread. Runtime одноразовый,
повторный запуск того же объекта запрещён.

Остановка использует общий join deadline, максимум 10 секунд. Зависший
adapter даёт WORKER_SHUTDOWN_INCOMPLETE; оставшийся non-daemon поток не
выдаётся за остановленный. Финальное прекращение такого процесса должно
обеспечивать process manager (KillMode=control-group/TimeoutStopSec). Это не
жёсткое прерывание Python callable и не новая гарантия bounded RPC.

Принятые команды сохраняются в durable inbox. Остановка не объявляет
pending-команду выполненной. Broker independently продолжает freshness fence;
worker lifecycle не меняет строгие 15 секунд/ранний guard.

## Локальные проверки

`test_quota_lifecycle.py`: pre-stop, one-shot запуск, exception/неожиданный
выход component, остановка sibling, sanitization, зависший non-daemon adapter,
неверный endpoint/activation metadata, восстановление signal handlers.
Linux socket tests проверяют durable accepted, сохранение inode и draining
незавершённого frame перед чистой остановкой.

Linux related suite lifecycle/transport/composition: 41 тест OK, 1 root-only
skipped. Windows общий quota suite и SHA256: `evidence/13ak-lifecycle.json`.
Web read integration остаётся исключён из-за отсутствующего itsdangerous.

`scripts/13ak-worker-lifecycle-lab.py` создаёт только уникальные локальные
transient family-quota-worker-lab-* service/socket units. Root-owned parent,
socket 0660 owner UID1000, worker UID1000, NNP, KillMode=control-group.
Стенд использует настоящие composition/scheduler/inbox/commands/SQLite receipts,
но synthetic XuiAdmin fixtures, counters и broker/runtime proofs.
Менеджер реально передаёт FD3; command socket активирует service. Команда
extend проходит до completed и создаёт ровно одну receipt. SIGTERM через
остановку service корректно возвращает runtime; socket inode остаётся до
остановки socket-unit. Все процессы, units и временный каталог очищены.
12 проверок true: `evidence/13ak-systemd-lifecycle.json`.

Первый прогон получил явный WORKER_BUSY во время shared gate collector:
команда не была принята, поэтому последующий get не мог подтвердить completed.
Неуспешный отчёт сохранён как `13ak-systemd-lifecycle-first-failure.json`.
Исправлен только lab client: bounded retry разрешён исключительно для
явного WORKER_BUSY до accepted; lost/ambiguous response автоматически не
повторяется. Production SocketClient/SocketServer не менялись.

## Граница приёмки

Нет готового production config loader, manifest/install package и постоянных
worker units. Параллельные worker deployments не принимаются этим этапом:
transient manager запускает один service instance, shared gate сериализует
стадии, но не является отдельной lifetime-lock worker. Полный sandbox/ACL
worker, reader ownership, restart/crash recovery и caller routing требуют
отдельной приёмки. Тестовый root client UID0 не заменяет портал UID на VPS.

Следующий этап — trusted reader/client factories и явное выключенное
подключение callers; затем полный worker/broker/Xray стенд, runtime proof и
owned enable recovery. VPS, текущие службы, contracts.md, broker code/units,
runtime_accepted, каноническая память и git commits не изменены.

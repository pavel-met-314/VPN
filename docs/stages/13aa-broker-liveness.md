# 13aa — приёмка задержек независимого fence

Дата: 2026-10-12. Продолжение [13z](13z-broker-linux-lab.md).
**Результат: приёмка заблокирована двумя воспроизводимыми дефектами бюджета.**
Успешный 13z проверил отдельные реальные Xray действия, но не гарантировал
сроки обработки нескольких аккаунтов при отказах. Этот пакет проверяет сроки.

## Стенд и evidence

`scripts/13aa-broker-liveness-lab.py` запускается непривилегированно в WSL.
Использует настоящий Broker/fence_tick, runtime lock, временный SQLite journal
и production bounded_command с настоящими Linux дочерними процессами.
Runtime и Source — синтетические; Xray/API/systemd/VPS не запускаются.
10 конечных аккаунтов имеют cold fence. У первых двух disable_new запускает
собственный Python sleeper; bounded_command завершает и reaps его при deadline.
Остальные восемь исправны и сразу подтверждают absent обоих membership.
Это изолированная имитация медленного RPC, а не измерение реального Xray.

Обезличенный итог: [`evidence/13aa-broker-liveness.json`](evidence/13aa-broker-liveness.json).
В первом запуске задержка третьего аккаунта составила 16.107 s.
В итоговом — **16.124 s**, весь обход занял 16.249 s.
Все пять checks подтверждают воспроизведение сценария, а не прохождение приёмки.
`first_healthy_within_15_seconds=false`, `runtime_accepted=false`.

## Дефект 1: последовательные тайм-ауты задерживают исправные аккаунты

`Broker.fence_tick()` выделяет 4 s на аккаунт. После ошибки обработчик
enforcement_unavailable повторно вызывает disable_new с НОВЫМИ 4 s.
Два первых аккаунта поэтому занимают примерно 16 s до первой попытки
отключить третий. Cold fences в журнале сохранены для всех аккаунтов;
это не подтверждает закрытие новых подключений в runtime.
У медленных аккаунтов результат unavailable, у восьми исправных — fenced.
Supervisor обнаруживает unavailable только ПОСЛЕ завершения всего tick.
Остановка/Restart service сами по себе не заменяют runtime enforcement.

Этот сценарий уже начинает со stale/cold запрета. Измеренные 16.124 s —
дополнительная задержка внутри обхода, а не возраст свежего observation.
Тест не моделирует публикацию lease, истечение 15 s или packet-level доступ.
Тем не менее он демонстрирует отсутствие ограниченного обслуживания исправных
аккаунтов и не позволяет подтвердить требование A12.22 о finite stale denial.

## Дефект 2: время ожидания runtime lock не входит в deadline

Отдельный thread удерживает настоящий broker RLock 2 s.
publish_observation получает deadline через 0.1 s. Вызов возвращает DEADLINE
только через **2.000 s**, после получения lock и проверки поколения.
Новый lease не публикуется, но ожидающий вызов не завершается в свой бюджет.
В production generation adapter проверяет deadline; fixture воспроизводит эту
проверку. Если holder зависнет, обычный `with RLock` не ограничивает ожидание.
Client socket timeout не останавливает серверный callback.

## Повторение

На Linux без root, из корня checkout:

```bash
python3 -B scripts/13aa-broker-liveness-lab.py --report /path/to/new-result.json
```

Report path новый; существующие файлы не перезаписываются. В текущей реализации
скрипт возвращает ненулевой код: воспроизведённый дефект имеет код 2 в Python.
Вывод WSL launcher в текущем Windows окружении сообщает exit 1.
Проверены syntax/style, точное совпадение сохранённого JSON с результатом запуска,
а также применимость patch-preview. Production broker/portal код не менялся,
поэтому прежние unit suites не перезапускались.

## Следующий пакет исправления

Граница: standalone broker, его focused tests и локальная повторная приёмка.
Публичные request/proof schemas и запрет общего restart при stale сохраняются.

- Учитывать ожидание runtime lock в исходном deadline запроса.
- Ограничить весь fence cycle и резервировать время для каждого аккаунта;
  ошибка раннего аккаунта не должна расходовать бюджет остальных.
- Повторная попытка enforcement не получает новый бюджет после тайм-аута.
- Включить чтение source, journal writes и cleanup в расчёт общего бюджета;
  ограничение только RPC недостаточно. Ввести проверяемую границу capacity.
- Проверить отказ generation/source/journal, конкурирующий запрос и отсутствие
  голодания поздних аккаунтов; затем повторить real Xray fixture с теми же
  бюджетами. Не ослаблять proof/policy/identity проверки ради скорости.

Конкретные численные бюджеты требуют measured capacity acceptance; данный
пакет не утверждает новую гарантию времени или новый контракт.
При недоступном runtime нельзя выдавать successful enforcement на основании
одного journal fence. Приёмка остаётся blocked до исправления и повторных проверок.

VPS/firewall/services/configs, contracts.md и каноническая память не изменены.
Коммит не создавался. Предложение Barry Cache:
`.context-state/proposals/13aa-broker-liveness.patch` — preview, не применён.

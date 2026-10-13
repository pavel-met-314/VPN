# 13bb — строгие 15 секунд с присутствующими Xray users

Локальный этап завершён двумя успешными опытами. Production broker, lease 15 с,
guard 6 с, бюджеты и права systemd не изменены. VPS не затронут, коммит не создан.

## Сценарий

`scripts/13bb-live-membership-deadline-lab.py` использует существующий disposable
systemd/Xray host 13ag и настоящий non-root QuotaCollector/StatsReader/BrokerClient
13au. После cold fence collector сохраняет complete observation, публикует её и
явно reconciles fence. Только стенд добавляет пользователей через Xray API adu.
Проверяются оба memberships и успешные новые echo connections перед SIGKILL collector.
Native fixture остаётся с отключённой policy; это внешнее runtime изменение,
а не реализация production enable или доказательство полного lifecycle включения.

Отсчёт ведётся от durable accounts.valid_at, а не от SIGKILL. После потери
collector valid_at не меняется. Проверка ждёт одновременно отсутствия обоих
memberships, активного journal fence и завершённого успешного fence_tick proof.
После этого проверяет отказ новых соединений. Cleanup начинается после proof.

В competing сценарии отдельный non-root клиент повторно публикует тот же
committed event. Lab-only wrapper задерживает настоящий generation вызов внутри
request runtime lock до admission deadline минус 120 мс. Fence thread не задерживается.
Оригинальный generation и все native/API проверки остаются настоящими. Это
контролируемая конкуренция одного запроса и одного account, не нагрузочный тест.
Диагностика пишет только типизированные Unavailable codes/имена функций.

## Результаты

| Опыт | Checks | Полный proof удаления и отказ соединений, возраст observation |
| --- | --- | --- |
| baseline-proof | 22 true | 9216 мс |
| contention-final | 25 true | 9258 мс |

Competing admission budget 3,345 с, удержание lock 3,226 с; запрос завершился
до guard deadline и вернул replayed=true. Observation не продлена. Оба итоговых
broker завершились штатно; errors=[] до cleanup. Existing streams не прекращены.

Evidence: `evidence/13bb-live-membership-baseline-proof.json` и
`evidence/13bb-live-membership-contention-final.json`.
Broker SHA256: `6087a60fa37376f1417b1a52ef6e59f25f7c47955bfda43d63c2b0c479bf6077`.
Pinned Xray 26.6.1 используется из существующего архива, без обновления.

Linux `python3 -B -m unittest discover -s scripts/tests -p test_quota_broker.py`:
108 tests OK, 14,274 с. Windows AST нового lab: OK. Inventory disposable units
`family-quota-xray-lab-*`, `family-quota-bound-lab-*` пуст. Все дочерние процессы
reaped, временные runtime/state удалены.

## Неуспешные предварительные опыты

Все evidence сохранены. `baseline.json` и `diagnostic.json`: adu вернул код 0,
но не добавил users из-за отсутствующего port; исправлен только fixture config,
успех теперь проверяется по числу добавленных users и реальным API memberships.

`baseline-final.json`: удаление/отказ на 9182 мс, но SUPERVISOR_UNAVAILABLE;
ожидания завершённого runtime proof ещё не было. Причина не установлена:
возможная гонка cleanup не подтверждена и не считается объяснением сбоя.
`contention.json`: lab delay попал в fence thread; admission 4 с и replay check
не прошли, supervisor unavailable. Wrapper исправлен: задержка только при
отсутствии _fencing. `proof-diagnostic.json` после исправления прошёл; в двух
финальных опытах дополнительно проверяется завершённый fence_tick.

## Допуск и следующий шаг

Этап закрывает локальный пробел измерения с фактически присутствующими users.
Он не доказывает строгий срок при произвольной нагрузке, нескольких accounts,
неограниченных задержках ОС или production startup orchestration. Релиз закрыт:
runtime enable, termination существующих streams и production acceptance отсутствуют.

Следующий узкий локальный шаг: проверить воспроизводимость удаления серией опытов
с диагностикой завершённого proof и supervisor ошибок; расследовать ранний
SUPERVISOR_UNAVAILABLE, если повторится. После стабилизации переходить к
termination существующих streams в disposable fixture.

Предложение Barry Cache: `.context-state/proposals/13bb-live-membership-deadline.patch`.
Каноническая память не изменена; patch применять только после отдельного yes.

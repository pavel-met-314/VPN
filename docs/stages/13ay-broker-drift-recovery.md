# 13ay — ограниченное восстановление fence после native commit

Дата: 2026-10-13. Изменения локальные; runtime acceptance остаётся false.

## Результат

Исправлен проверенный путь отказа при однократном изменении native policy между
двумя чтениями fence. Broker повторяет полную проверку один раз с тем же deadline.
Реальный session-bound worker продлил отключённого клиента на 30 дней между
snapshot чтениями настоящего root broker. Drift обнаружен, broker продолжил
работу, команда восстановилась после crash, создан один receipt и одно продление.

Это завершение части работ по concurrent commit. Причина
`SQLITE_READONLY_DIRECTORY` при исчезновении native WAL/SHM **не исправлена**;
с новым broker она снова воспроизведена. Релиз остаётся заблокирован.

## Изменения

В `scripts/family-quota-broker` изменены только две функции:

- `Broker._fence_account`: один повтор `runtime.disable_new` разрешён только
  для `Unavailable('RUNTIME_DRIFT')`. Проверяется исходный deadline до каждой
  попытки. Не меняются lease, lock, account slot, journal fence и guard.
  Второй drift возвращает прежний fail-closed отказ. Старый best-effort fallback
  остаётся: максимум две попытки proof плюс одна fallback, все в одном deadline.
  Ошибки mapping/API и `DISABLE_NOT_VERIFIED` не получают новый proof retry.
- `XrayRuntimeAdapter.disable_new`: итоговое условие разделено. Изменение
  native snapshot/generation даёт `RUNTIME_DRIFT`, а присутствующие users при
  стабильном snapshot дают `DISABLE_NOT_VERIFIED`. Полная проверка привязок,
  generation и отсутствия memberships сохранена. Сам адаптер не повторяет RPC.

`scripts/tests/test_quota_broker.py`: пять новых проверок — реальный deadline
повтора без обновления lease, исчерпание slot без следующей попытки, ограничение
повторного drift, отсутствие proof retry для mapping error и поздний policy commit
после удаления users. Старые проверки конфликтующих identities, потерянного ответа
RPC, неэффективного удаления, старых observations и guard продолжают проходить.

`scripts/13ay-broker-drift-recovery-lab.py`: одноразовый стенд использует 13av,
13au, 13ag и безопасную трассировку 13ax. Только disposable worker copy получает
синхронизацию перед настоящим `XuiAdmin.apply_absolute_target`. Broker reader
ожидает настоящий commit после первого snapshot в `disable_new`; значение
snapshot не подменяется. Дополнительное ожидание ограничено исходным deadline
и одной секундой. Root authority hash пересчитан для этой worker copy.

WAL keepalive и права 0640 на native WAL/SHM используются только для изоляции
проблемы commit от отдельной проблемы SQLite. Это не production-решение для WAL.
Права broker, production units и остальные модули портала не изменены.

## Проверки

| Проверка | Результат |
|---|---|
| Linux `unittest discover -s scripts/tests -p test_quota_broker.py` | 98 tests, OK, 5.340 с |
| Windows та же команда | 98 обнаружено, 85 выполнено, 13 Linux-only skipped, OK, 15.705 с |
| Controlled native commit, `13ay-broker-drift-controlled-5.json` | 31 checks true; +30 дней, roles unchanged; supervisor не завершился |
| Первый успешный controlled опыт, `13ay-broker-drift-controlled-4.json` | 31 checks true |
| Collector/guard regression, `13ay-collector-guard-regression.json` | 22 checks true; observation age 9239 мс, worker loss → fence 9.092 с |
| Native WAL baseline, `13ay-native-wal-unresolved.json` | Финансовое recovery 29 checks true; отдельно зафиксирован SQL error 1544 и supervisor exit |
| AST broker, нового lab и тестов | OK |
| Inventory временных worker/broker units после cleanup | пуст |

Evidence находится в `docs/stages/evidence/`; итоговые hashes и ограничения —
`13ay-validation.json`. Все experiments используют существующий pinned Xray
архив; скачиваний и обновлений Xray не было.

Неудачные промежуточные evidence сохранены: первые две попытки имели ошибку
group ownership disposable authority после её перезаписи; она исправлена в lab.
Третья попытка (`...controlled-final.json`) прошла recovery, но не смогла
подтвердить попадание commit между snapshot чтениями; false check сохранён.
После уточнения точки синхронизации подтверждение получено, затем повторено.
Ни один из этих failures не обозначен успешным итогом.

Guard regression проверяет ранний логический fence и отсутствие memberships,
которые cold start уже удалил. Это не новое измерение времени удаления
изначально присутствующих users под нагрузкой. Текущие соединения в fixture
сохраняются; termination и runtime enable не реализованы. Lease остаётся
строго 15 секунд, guard 6 секунд, cycle 5 секунд и account slot 4 секунды.

Новый broker SHA256:
`ea60ffefca84e9cf47f9075cef8854aceeae7d84a3ec866bcac4ff3aedf95e49`.
Предыдущий SHA256 из 13ax:
`c2a5cbdd104167989d2c0b5743e76d24fdd8d196a202e46ac56f6847b161434f`.

## Следующий шаг

Доработать жизненный цикл read-only native SQLite reader: проверить, может ли
удержание read-only WAL connection сохранить служебные файлы без stale snapshots
и без записи broker в native DB. Нужны отдельные тесты удаления WAL/SHM,
закрытия последнего writer, crash/restart, замены inode DB и нового commit.
Если служебные файлы уже отсутствуют, отсутствие корректного snapshot должно
оставаться fail-closed; immutable чтение живой DB и расширение write permissions
не являются допустимым обходом. Это ещё не утверждённая архитектура.

VPS не изменён, коммит не создан. Предложение Barry Cache подготовлено в
`.context-state/proposals/13ay-broker-drift-recovery.patch`; каноническая память
не изменена, применение требует отдельного yes.

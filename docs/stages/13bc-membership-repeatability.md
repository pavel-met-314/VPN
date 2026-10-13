# 13bc — повторяемость удаления и диагностика остановки

Локальный этап выполнен. Production broker и предыдущие lab scripts не изменены;
VPS не затронут, коммит не создан. Строгая lease 15 с, guard 6 с и бюджеты сохранены.

## Серия с завершённым proof

Новый `scripts/13bc-membership-repeatability-lab.py` использует настоящий collector,
root broker, native WAL и pinned Xray из 13bb/13ag. После удаления users ожидание
завершённого успешного fence_tick сохранено. Дополнительные 600 мс позволяют
проверить последующие enforcement cycles до штатной остановки. Диагностика
содержит только коды ошибок, имена функций, PID, время и reason fence.

Итоговая последовательная серия: три baseline и три competing опыта.

| Evidence | Checks true | Возраст observation при полном proof/отказе новых connections |
| --- | --- | --- |
| 13bc-final-repeat-1.json | 23 | 9216 мс |
| 13bc-final-repeat-2.json | 26 | 9203 мс |
| 13bc-final-repeat-3.json | 23 | 9195 мс |
| 13bc-final-repeat-4.json | 26 | 9236 мс |
| 13bc-final-repeat-5.json | 23 | 9226 мс |
| 13bc-final-repeat-6.json | 26 | 9212 мс |

Во всех шести опытах после публикации complete observation verified fence имеет
reason=lease_expiring; нет enforcement/supervisor failures до stop, broker_clean_stop=true.
Competing request возвращает replayed=true, valid_at не продлевается, runtime lock
освобождается до admission deadline. Это проверка одного account и ограниченной
конкуренции, не доказательство срока при произвольной нагрузке.

## Негативный опыт: отмена proof при остановке

`evidence/13bc-shutdown-race-proof.json`: 23 checks true. После настоящего удаления
обоих users стенд останавливает через SIGSTOP только следующий disposable Xray
CLI subprocess inbounduser. До завершения proof вызывается systemctl stop только
случайного transient lab service. Main Xray/native writer не останавливаются этой
инъекцией. В стенде выбран порядок завершения потоков, при котором supervisor
получает fence failure до возврата transport: после stop transport ждёт marker
fence-failed до 2 с и дополнительно 50 мс. Production lifecycle не меняется.

Полученная цепочка:

`CLI returncode=-15 → COMMAND_FAILED → fence unavailable → FENCE_ENFORCEMENT_UNAVAILABLE → SUPERVISOR_UNAVAILABLE`.

В metadata сохранён исходный expected_negative_probe с issue_type=Unavailable
и broker_error_code=SUPERVISOR_UNAVAILABLE. Этот отказ не считается успешным
runtime proof. Для общего cleanup host получает отдельную копию cold-start checks;
ошибка сохранена в evidence. Повторный stop уже остановленного service не нужен:
после успешного явного stop marker разрешает host остановить только socket.
Все итоговые cleanup checks true, процессы reaped, временные деревья удалены.

Опыт подтверждает воспроизводимый механизм отмены CLI при остановке. Без трассы
первого сбоя 13bb его историческую причину установить нельзя. Результат не
доказывает отсутствие других причин SUPERVISOR_UNAVAILABLE.

## Сохранённые предварительные результаты

`13bc-shutdown-race.json`: cancellation/fence failure наблюдались, но supervisor
завершился раньше установки failed flag и верхний код не возник; кроме того,
повторный stop отсутствующего service дал failed cleanup assertion.
`13bc-shutdown-race-final.json`: вся цепочка подтверждена, но повторный stop
service всё ещё дал failed assertion. Оба evidence сохранены без перезаписи.

Первая серия `13bc-repeat-1..3.json` прошла. `13bc-repeat-4.json` сохранил отказ
assertion: удаление отмечено в 5536 мс, раньше ожидаемого guard; верхний срок
15 с соблюдён, supervisor штатный. Reason fence в этой версии ещё не записывался.
После добавления reason итоговая серия 6/6 прошла и ранний случай не повторился.
Причина ранней блокировки остаётся неустановленной; ослабления assertion нет.

## Проверки и границы

Linux broker suite: 108 tests OK, 14,738 с. Windows AST нового script: OK.
Broker SHA256 неизменен:
`6087a60fa37376f1417b1a52ef6e59f25f7c47955bfda43d63c2b0c479bf6077`.
Inventory transient units family-quota-xray-lab-* / family-quota-bound-lab-* пуст.
Итоговая агрегированная проверка: `evidence/13bc-validation.json`.

Релиз закрыт: production runtime enable, termination existing streams и acceptance
не реализованы. Следующий узкий локальный шаг — проверить раннюю блокировку
с контролируемыми wall/monotonic часами и явным reason, прежде чем переходить
к termination существующих streams. Историческая ранняя блокировка не объявлена
исправленной на основании шести успешных опытов.

Предложение Barry Cache подготовлено в
`.context-state/proposals/13bc-membership-repeatability.patch`; каноническая память
не изменена, применять только после отдельного yes.

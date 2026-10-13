# 13bd — диагностика раннего fence и двух часов

Дата: 13.10.2026, Europe/Moscow. Только локальный WSL/systemd/Xray стенд.
Реализация узкого пакета разрешена тимлидом после декомпозиции.

## Результат

Новый ранний fence воспроизведён и объяснён собственной трассой:
`13bd-final-repeat-6.json`, reason=`clock_rollback`. Между соседними cycles
wall clock уменьшился на 720 мс при росте monotonic на 100,418137 мс.
Broker сохранил fence и получил полный proof удаления обеих memberships
при возрасте observation 1749 мс по wall и 2567,954 мс по monotonic.
Observation, revision, broker session и generation связаны с этим proof;
старый cold-start proof отвергнут. Это настоящее защитное выключение,
а не только ошибочное показание возраста или старый marker.

Причина исторического `13bc-repeat-4.json` (5536 мс) **по-прежнему не доказана**:
там отсутствуют reason и исходная пара часов. Новая трасса подтверждает
совместимый механизм, но не восстанавливает утраченные исторические сведения.
Источник корректировки wall clock ОС/WSL не исследовался. Системные часы
стендом не изменялись, fault injection в этом реальном опыте отсутствовала.

Первоначальная серия содержит **5 обычных PASS из 6**, один сохранённый FAIL.
После добавления детерминированного контроля нового перехода два дополнительных
реальных опыта прошли. Failed evidence не переписан и не объявлен PASS.
Production runtime acceptance и cutover остаются закрытыми.

## Область изменений

- `scripts/13bd-early-fence-diagnosis-lab.py` — новый standalone lab.
- `scripts/tests/test_13bd_early_fence_diagnosis.py` — 17 новых unittest.
- Этот отчёт и новые уникальные `docs/stages/evidence/13bd-*.json`.

Production broker, portal modules, contracts, предыдущие labs/evidence,
systemd units и `docs/context/` не изменены. VPS, коммит, deployment,
publication, enable/reconcile_access и termination не выполнялись.
Строгие 15000 мс, guard 6 с, cycle 5 с и account slot 4 с сохранены.

## Измерение и привязка proof

Для disposable collector внедрена только функция clock. В точке, где
`QuotaCollector.poll_account` получает `observed_ms`, она записывает
`wall_ms` между двумя `monotonic_ns` samples. Сохранённый `valid_at` должен
совпасть с этим wall sample. Интервал monotonic возраста рассчитывается
по двум границам исходной и конечной пары; wall возраст хранится отдельно.
Отсчёт начинается от observation, а не от SIGKILL collector.

Disposable импорт broker получает локальные wrappers и trace hooks:
publication/replay, reconcile, admission, cycle, выбранный fence reason,
read-only ledger snapshot, runtime disable и завершение полного proof.
Дополнительных SQL/RPC проверок для tracing не вводится; фиксируются возвраты
существующих методов. Сведения ограничены timings, flags, codes, counts,
revision/valid_at и SHA256 identity; UUID, email, tags, raw exceptions,
конфигурация и приватные пути не публикуются.

Proof принимается только от успешно завершённого `fence_tick`, если:

1. Совпадают event/revision/valid_at, hashes period/generation, boot/session.
2. Cycle новее исходного cold-start marker; disable начат после подтверждения
   присутствующих memberships и успешных новых соединений обеих ролей.
3. Настоящий `XrayRuntimeAdapter.disable_new` вернул полный stable proof
   `primary=absent`, `reserve=absent`, а cycle завершился `fenced`.
4. Независимый host poll также прочитал отсутствие обоих users, после чего
   настоящие новые connections обеих ролей получили отказ.

Вместо boolean наличия `enforcement.json` используется append-only JSONL
с identity и cycle. Незавершённая последняя строка не принимается;
объём чтения ограничен 2 MiB. Старые/неполные/неуспешные proofs отвергаются
отдельными негативными тестами и настоящим cold-start proof каждого lab.

`removal_ages` — время, когда host впервые **заметил** отсутствие обоих users,
не точный момент RPC removal. В competing режиме опрос начинается после
запуска competitor около 5,5 с. Поэтому в раннем опыте host увидел отсутствие
позже уже завершённого proof. Независимые опросы могут также заметить removal
после broker proof; это не перестановка runtime событий.

## Реальная серия

Закреплённый Xray 26.6.1, существующий архив и binary SHA из 13bc.
Один account, две роли, настоящий non-root collector, root broker,
native WAL и адресные API removals. Native fixture policy остаётся disabled;
добавление users через fixture API не является production runtime enable.

| Evidence | Режим | Checks true / всего | Removal wall, мс | Proof wall / monotonic upper, мс | Denial wall, мс | Итог |
| --- | --- | --- | --- | --- | --- | --- |
| 13bd-final-repeat-1.json | baseline | 28/28 | 9197 | 9210 / 9210,740 | 9250 | PASS |
| 13bd-final-repeat-2.json | competing | 32/32 | 9207 | 9212 / 9211,785 | 9259 | PASS |
| 13bd-final-repeat-3.json | baseline | 28/28 | 9227 | 9214 / 9213,640 | 9230 | PASS |
| 13bd-final-repeat-4.json | competing | 32/32 | 9190 | 9193 / 9192,625 | 9243 | PASS |
| 13bd-final-repeat-5.json | baseline | 28/28 | 9167 | 9204 / 9203,496 | 9219 | PASS |
| 13bd-final-repeat-6.json | competing | 29/32 | 4733 | 1749 / 2567,954 | 4735 | FAIL обычных assertions; clock_rollback доказан |
| 13bd-final-repeat-7.json | baseline | 28/28 | 9220 | 9246 / 9245,789 | 9280 | PASS финального source |
| 13bd-final-repeat-8.json | competing | 32/32 | 9182 | 9197 / 9197,265 | 9234 | PASS финального source |

В обычных опытах reason=`lease_expiring`. Removal и full proof сохраняют
проверку `9000 <= age < 15000` отдельно по wall и monotonic. Отказ новых
соединений проверен по обоим clocks раньше 15000 мс. Assertions не ослаблены.
Competing replay сохраняет event/valid_at/expires, lock освобождается до
admission deadline. После proof supervisor работает ещё 600 мс.
Все восемь опытов имеют `broker_clean_stop=true` и подтверждённый cleanup.

## Подтверждённая цепочка нового раннего случая

В `13bd-final-repeat-6.json`:

- Cycle 26 завершился `fresh`, snapshot `reconciled`, lease_verified=true.
  Wall sample `1791900544792`, monotonic `201165299573` ns.
- Cycle 27 начался с wall `1791900544072`, monotonic `201265717710` ns.
  `_last_wall=1791900544792`, `_last_mono=201.165267592` s.
  Wall меньше предыдущего; monotonic продолжает расти. Между samples
  смещение wall относительно monotonic изменилось примерно на −820,418 мс.
- `_fence_account` выбрал `clock_rollback`; snapshot остался lease_verified=true,
  но fenced=true. Полный disable proof завершился в том же cycle 27.
- Host увидел users absent на 5552,013 мс monotonic / 4733 мс wall;
  новые соединения отказали на 5554,078 мс monotonic / 4735 мс wall.
- Event/revision/valid_at/session/generation proof совпадают с опубликованной
  lease. Marker cold start не участвовал, valid_at после потери не обновлялся.
- Competing request получил 3,999206 с budget: enforcement уже был завершён,
  `enforced=True` освобождает admission, но не снимает persisted fence.
  Его replay не продлил первоначальный expires.

Три false checks сохранены: обычный reason, нижний порог возраста removal
и обычный диапазон full proof. Верхний предел 15 с для обоих clocks соблюдён;
shutdown/enforcement failure отсутствуют. Нельзя называть этот опыт успешным
обычным guard regression только потому, что доступ закрыт своевременно.

## Контролируемые часы и тесты

`13bd-controlled-clocks-rollback-replay.json`: 13 сценариев, по четыре
проверки каждый, все true. Используется настоящий класс Broker и temporary
journal, но synthetic source/runtime и внедрённые clocks; это не Xray proof.

Покрыты 8999/9000/9001 мс; wall forward при mono=5536 мс; wall/monotonic rollback;
переход fresh cycle → wall −720 мс при mono +100 мс; missing lease;
generation/period change; monotonic expiry при молодом wall возрасте;
невозможность продлить lease обратным wall ходом; unlimited без stale removal.

Wall forward при mono=5536 мс даёт `lease_expiring`, но его wall возраст
уже 9000 мс. Это само по себе не объясняет исторический **wall** возраст 5536 мс.
Отдельный тест измерителя показывает, как wall rollback может скрыть возраст
свыше 15 с по monotonic; такая пара должна оставаться видна, а не усредняться.

| Проверка | Результат |
| --- | --- |
| Windows новые tests | 17 tests OK, 0,659 с |
| WSL Linux новые tests | 17 tests OK, 0,776 с |
| WSL Linux существующий broker suite | 108 tests, exit 0 |
| Windows AST lab и tests | OK |
| Inventory transient xray/bound lab units | пусто |
| Inventory disposable trees в /var/lib | 0 |
| Hashes семи итоговых 13bc evidence | совпадают с 13bc-validation.json |

Команды новых tests: `python -B -m unittest discover -s scripts/tests -p
test_13bd_early_fence_diagnosis.py`; Linux — тот же unittest через
`wsl.exe -u root -- /usr/bin/python3 -B`, с абсолютным WSL путём к scripts/tests.
Полные timings, hashes и статусы всех 13 новых experiment evidence:
`evidence/13bd-validation.json`.

Предварительные `13bd-baseline-1.json`, `13bd-competing-1.json` и два ранних
controlled reports сохранены. Evidence хранит source SHA **своего запуска**.
Финальный lab после серии 1–6 дополнен только controlled rollback replay;
его текущему SHA соответствуют rollback-replay report и реальные runs 7–8.
Старые source hashes не переписывались ради совпадения с новым файлом.

Production broker SHA остаётся
`6087a60fa37376f1417b1a52ef6e59f25f7c47955bfda43d63c2b0c479bf6077`.

## Границы результата

Изолированный ранний fence по rollback теперь имеет полный наблюдаемый механизм.
Происхождение изменения системных wall часов и историческая причина 5536 мс
не установлены; исторический SUPERVISOR_UNAVAILABLE из 13bb также остаётся открытым.
Не вводится допуск clock rollback, автоматическое снятие fence или новый retry.
Production fix в этом пакете не предлагается: наблюдаемое действие соответствует
существующему fail-closed правилу.

Контролируемые часы не доказывают runtime capabilities. Реальная серия не
доказывает срок при произвольной нагрузке, многих accounts, неограниченных
задержках ОС либо совместной смерти broker/worker. Existing streams сохраняются;
termination, runtime enable/recovery, production native bootstrap/ordering,
production authority/ACL и caller cutover этим пакетом не реализованы.
Переход к следующей реализации требует отдельного решения тимлида.

## Предложение Barry Cache — не применено

Ни один файл канонической памяти не изменён. Предлагается только добавить
проверенные факты в `docs/context/LOG.md` после отдельного yes на этот diff.
Новых архитектурных решений и утверждения исторической причины здесь нет.

```diff
diff --git a/docs/context/LOG.md b/docs/context/LOG.md
--- a/docs/context/LOG.md
+++ b/docs/context/LOG.md
@@ -1,3 +1,9 @@
 # Context Log
 
 Barry Cache records reviewed context changes here.
+
+## 2026-10-13 — локальная диагностика 13bd
+
+Новый ранний fence в 13bd-final-repeat-6.json вызван wall rollback: −720 мс при monotonic +100,418 мс. Reason clock_rollback и полный proof связаны с текущей observation; обычный опыт сохранён как FAIL.
+Контроль перехода воспроизведён; 17 новых tests проходят на Windows/Linux. Историческая причина 13bc 5536 мс и сбоя supervisor 13bb не доказана. Production/cutover остаются закрытыми.
+Источники: docs/stages/13bd-early-fence-diagnosis.md, docs/stages/evidence/13bd-validation.json.
```

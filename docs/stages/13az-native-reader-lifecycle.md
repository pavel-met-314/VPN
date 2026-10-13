# 13az — жизненный цикл read-only native SQLite reader

Дата: 2026-10-13. Только локальные изменения и одноразовые WSL/systemd стенды.

## Результат

Broker удерживает read-only SQLite connection между snapshot чтениями.
После закрытия native writer служебные WAL/SHM сохраняются, настоящий worker
может записать новый commit, а broker видит свежую policy. Локальный lifecycle
сценарий прошёл 32 проверки без SQLite/supervisor error и без внешнего native
keepalive после старта broker. Concurrent commit regression прошёл 31 проверку.

Это устраняет проверенный штатный путь исчезновения sidecars после закрытия
последнего writer при уже подключённом broker. Если WAL/SHM отсутствуют **до**
подключения либо удалены/подменены извне, reader отказывает. Автоматическое
восстановление native файлов не добавлено; runtime acceptance остаётся false.

## Изменения и инварианты

В `scripts/family-quota-broker`:

- `NativeSnapshotReader` хранит одно `mode=ro`, `query_only` соединение. Lock
  сериализует вызовы из разных threads и ограничивает ожидание исходным deadline.
  Каждый вызов начинает новую транзакцию и завершает её через rollback, включая
  ошибки. Между snapshots нет активной read transaction, поэтому новые commits
  видимы, а writer не удерживается старым snapshot.
- Busy timeout и progress handler обновляются под текущий deadline до чтения.
  Старый progress budget не переносится на следующий вызов. SQLite busy wait
  ограничен 0.2 с и оставшимся бюджетом; общий broker deadline не обновляется.
- Проверяются device/inode БД и WAL/SHM до/после чтения; regular file и single
  link обязательны. Header читается через отдельный read-only descriptor с
  `O_NOFOLLOW`, если он доступен. Для WAL header наличие обоих sidecars проверяется
  до открытия SQLite: отсутствующие native файлы broker не создаёт.
- При ошибке чтения, изменении inode или нарушении mapping connection закрывается
  и reader становится terminal. Он не переключается молча на заменённую БД.
  `close()` идемпотентен; после него вызовы запрещены.
- `compose_supervisor` закрывает native reader до освобождения journal ownership
  на штатном shutdown и закрывает его при ошибке composition. Supervisor сначала
  завершает fence thread, как и ранее.

Нативные SQL writes, chmod/chown, immutable mode, отключение SQLite locks и новые
права broker не добавлены. Production systemd units и модули портала не изменены.
Строгая lease 15 с, guard 6 с, cycle 5 с и account slot 4 с сохранены.

## Проверки

В `scripts/tests/test_quota_broker.py` добавлены 10 проверок: удержание WAL после
закрытия writer; свежий commit; отсутствие создания sidecars при холодном старте;
замена inode БД; удаление и замена SHM; сериализация threads и terminal close;
deadline ожидания lock; обновление progress budget; закрытие reader до journal.
Reader fixtures теперь явно закрываются для корректного cleanup на Windows.

У существующего теста admission исправлено сравнение float с погрешностью 1e-12 с:
промежуточный прогон дал разницу примерно 1.4e-14 с. Это только численная точность
assertion; production deadline и guard не менялись. Ошибка indentation при этой
правке исправлена до итоговых проверок. Mock composition test также приведён к
реальному инварианту `endpoint.broker is broker`.

| Проверка | Итог |
|---|---|
| Linux broker suite | 108 tests, OK, 5.046 с |
| Windows broker suite | 108 обнаружено, 92 выполнено, 16 Linux-only skips, OK, 13.312 с |
| `13az-native-reader-lifecycle-accepted-local.json` | 32 checks true; SQL/supervisor errors отсутствуют |
| `13az-native-reader-drift-regression.json` | 31 checks true; настоящий +30-day commit между fence snapshots |
| `13az-collector-guard-final.json` | 22 checks true; observation age 9271 мс, worker loss → fence 9.124 с |
| AST broker, tests, нового lab | OK |
| Inventory disposable worker/broker units после cleanup | пуст |

Evidence находится в `docs/stages/evidence/`. Итоговый source hash и ограничения
сохранены в `13az-validation.json`. Broker SHA256:
`6087a60fa37376f1417b1a52ef6e59f25f7c47955bfda43d63c2b0c479bf6077`.
Предыдущий SHA256 из 13ay:
`ea60ffefca84e9cf47f9075cef8854aceeae7d84a3ec866bcac4ff3aedf95e49`.

## Границы стенда

Первый borrowed baseline (`13az-native-reader-baseline.json`) не достиг financial
commit milestone. Старый copy fixture создаёт sidecars из root backup connection;
их удержание reader меняет прежний случайный lifecycle. В новом lab disposable
native owner явно работает как UID 65534, с worker-owned sidecars. Backup-only
connections предварительно закрываются GC. Native owner закрывается до запуска
финансовой команды, и проверяются сохранённые inode WAL/SHM. После этого внешний
writer/keepalive не участвует. Это fixture setup, не изменение прав на VPS.
Промежуточные неудачные evidence не перезаписаны.

Успешный native commit/recovery включает SIGKILL и перезапуск настоящего worker,
одну квитанцию, одно продление, proof текущей native policy и отсутствия users.
Persistent SQLite source не заменяет проверку generation и mapping.

Guard regression проверяет ранний логический fence при уже удалённых cold start
memberships; она не измеряет удаление изначально присутствующих users под нагрузкой.
Существующие соединения сохраняются; termination и runtime enable не реализованы.
Fixture publication не prerequisite для financial lifecycle сценария.

## Следующий этап

Проверить cold broker restart и порядок bootstrap native WAL без внешнего
keepalive: старт с отсутствующими sidecars должен отказать, старт после их
создания настоящим native owner — пройти; SIGKILL/restart broker не должен
восстановить старую lease. Нужна совместная проверка штатного shutdown,
writer outage и повторного worker command recovery. Автоматический repair либо
production startup orchestration пока не утверждены и не реализованы.

VPS не изменён, коммит не создан. Предложение Barry Cache:
`.context-state/proposals/13az-native-reader-lifecycle.patch`; каноническая память
не изменена, применять только после отдельного yes.

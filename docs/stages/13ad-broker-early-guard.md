# 13ad — строгие 15 секунд и ранний guard

Тимлид утвердил: «Сохранить строгие 15 секунд и начинать блокировку заранее».
Контракт A12.22 в `contracts.md` обновлён в рамках этого решения. Срок физического
запрета новых подключений остаётся valid_at+15000ms. Доступ finite account может
закрываться раньше; unlimited не блокируется только из-за возраста observation.

## Реализация

`scripts/family-quota-broker` начинает guard `lease_expiring` за **6 секунд** до
истечения lease: 5s полного fence cycle плюс 1s на polling100ms, CLI cleanup200ms
и scheduling. Для последнего observation это возраст9s. Число является локальным
engineering budget, не доказательством SLA на любом VPS или при произвольных отказах.

Deadline reserve/get/publish/reconcile ограничен самым ранним guard среди finite
leases, для которых enforcement ещё не подтверждён. Ограничение действует до
ожидания runtime lock и повторно после захвата; тот же deadline передаётся runtime
и SQLite. Поэтому уже допущенная4s команда не получает дополнительные4s после
начала guard. При истёкшем guard — FENCE_GUARD_PENDING до reservation/side effect.
Пока lock занят bounded командой, а все finite leases ещё до guard, очередной
poll возвращает deferred. Это не proof свежести и не продление lease. Cold/unknown,
clock rollback и наступивший guard не допускают такое отложенное выполнение.

Guard виден в snapshot и записывается как durable fence. Полная проверка всех
runtime roles освобождает admission, но не снимает fence. Publish/replay сами не
разрешают доступ. Для reconcile нужно новое полное observation до его guard,
native enable=False, отсутствие всех runtime memberships и стабильная generation.
Ни guard, ни reconcile не включают runtime и не выполняют общий restart.

Время проверки generation при публикации расходует lease: monotonic expiry
вычисляется относительно sample до проверки, а wall age повторно проверяется
после неё. Replay и новая revision с прежним valid_at срок не продлевают.

Production Xray adapter возвращает проверенный список roles после disable_new:
полные post-removal membership reads, стабильные native mapping и generation.
Fence использует этот результат без повторения тех же трёх CLI reads. None от
старого injected adapter требует отдельного memberships; неполный результат
остаётся unavailable и admission не освобождает. Identity/proof не ослаблены.

## Локальная приёмка

Тот же unprivileged WSL lab: официальный Xray26.6.1 с pinned hash, реальный
VLESS/API/proc/Unix SO_PEERCRED/supervisor, временный настоящий quota ledger и
broker journal. Native policy injected; root listener validation заменена локальной
проверкой UID/socket. Реальная VPS/systemd/Reality/native persistence не приняты.

Первый early-guard run запретил18roles к12.037s, но один account slot не успел
закончить повторные CLI reads: supervisor корректно вернул unavailable, shutdown
check false. Это FAILED, не PASS. Результат сохранён в
`evidence/13ad-early-guard-before-proof.json`. После использования полного adapter
proof два прогона с тем же broker source дали last denial10.988s и11.499s,
12 functional checks true, zero transport errors, clean shutdown. После исправления
sample до generation ещё один прогон дал11.504s.

Финальный helper продолжает peer/replay traffic за15.2s и повторно проверяет deny
18roles после строгого срока; surviving old streams/unlimited также проверяются
после него. Evidence с hash exact исходников:
`evidence/13ad-early-guard.json`. Все результаты описывают измеренные локальные
прогоны, а не worst-case guarantee. runtime_accepted=False, manifest не создан.

Broker suite включает проверки границы9s/15s, сокращённого command deadline,
shared lock для разных accounts, bounded конкурентной команды/deferred poll,
guard recovery, replay, wall jumps, времени generation и полноты adapter proof.
Финальный run: first denial9.229s, last denial11.321s, все13 checks true,
all_denied_by_15_seconds=True, status=passed. Запрет18roles повторно подтверждён
после15.2s. Peer:432 OK,128 replay,176 unavailable,0 transport errors;
incomplete header пересёк guard и получил FRAME_TIMEOUT. Все9 finite fenced,
1 unlimited,0 unavailable в последнем tick; supervisor errors отсутствуют.

Linux: **93 tests OK**. Windows: **93 tests OK,13 skipped**. Fault injection
`13aa-broker-liveness-lab.py --expect-fixed`:5checks true, первые healthy disable
через1.026s, lock response0.100s при budget0.1s, два slow account ровно по одной
попытке без нового budget. Evidence: `evidence/13ad-early-guard-faults.json`.
AST, exact source hashes evidence и `git apply --check` предложения проверены.
Portal code не менялся, portal suite повторно не запускался.

## Что осталось

Нужна отдельная приёмка root units/ACL/activation/DBus/proc/WAL, production
composition, Reality/native persistence/recovery и capacity при сбоях на целевом
сервере. Ни shutdown Xray/API, ни kernel/SQLite fsync stall нельзя превратить в
гарантию15s этим локальным измерением. Existing sessions при guard сохраняются:
строгий срок относится к новым подключениям.

VPS и каноническая память не изменены. Коммита нет. Предложение Barry Cache:
`.context-state/proposals/13ad-broker-early-guard.patch`, подготовлено отдельно и
не применено.

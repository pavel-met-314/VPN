# 13z — изолированная приёмка брокера на реальном Xray

Дата: 2026-10-12. Продолжение локального пакета 13y, раздел 23.

Результат: **9 проверок прошли** в WSL/Linux под непривилегированным UID.
Скрипт: `scripts/13z-broker-linux-lab.py`; сохранённый обезличенный результат:
[`evidence/13z-xray-26.6.1.json`](evidence/13z-xray-26.6.1.json).
VPS, службы, firewall, рабочие конфиги и каноническая память не изменены.

## Границы стенда

Использован Linux amd64 binary из [официального релиза Xray 26.6.1](https://github.com/XTLS/Xray-core/releases/tag/v26.6.1).
SHA256 архива проверен по metadata официального release asset:
`136e822e99e616692550723e8b607cd8858c62a390aea5704938bc27930904ba`.
SHA256 распакованного binary:
`402c34d5d537a48c858d6d227c1e660eda8bf8abe9d1258d54faa66b8b263b78`.
Этот hash не подтверждает совпадение с установленным binary на VPS.

API, два VLESS TCP inbound и echo server слушают только 127.0.0.1.
UUID случайный и синтетический, email — fixture; в отчёт они не попадают.
Freedom разрешает только TCP к точному loopback echo endpoint, остальное
направляется в blackhole. У Xray 26.6.1 Freedom по умолчанию блокирует
loopback для VLESS, поэтому локальная fixture задаёт узкое finalRules allow:
[официальный код](https://github.com/XTLS/Xray-core/blob/v26.6.1/proxy/freedom/freedom.go).
Первоначальный тайм-аут из-за этого ограничения не был принят за блокировку
пользователя. EOF/reset считаются отказом, timeout/refused дают failed run.

Скрипт загружает настоящий standalone broker и XrayRuntimeAdapter.
XrayApi вызывает настоящий CLI/API, LinuxProcessIdentity читает настоящий
/proc, Broker пишет временный journal. Native snapshot и ledger source
синтетические; это не приёмка реальной 3X-UI DB и worker ledger.
Process adapter завершает и запускает только собственный дочерний Popen:
systemctl не вызывается. Перезапуск использует fixture без клиентов.
TemporaryDirectory очищается; собственный процесс завершается и reaped
при успехе и ошибке. Echo listener закрывается в context manager.
После итогового запуска `pgrep -a -x xray` не обнаружил процессов Xray.

## Подтверждённое поведение

1. После rmu primary новое VLESS-соединение отвергнуто.
2. Уже открытая primary-сессия после rmu продолжает обмен echo данными.
3. Broker reserve/get выдал existing_sessions_terminated proof после
   перезапуска собственного Xray и проверки membership обоих inbound.
4. Старый process identity исчез — проверено независимо через /proc.
5. Поколение процесса изменилось.
6. Обе старые TCP-сессии получили EOF/reset.
7. Новые подключения к primary и reserve после перезапуска отвергнуты.
8. После внешней загрузки fixture с пользователями оба membership сначала
   present, затем cold fence повторно удалил их через реальный API.
9. После fence новые подключения к обоим inbound отвергнуты.

Пустой inbounduser ответ на этом exact binary — `{}` (omitted users).
Это наблюдение разрешает omitted только для проверенного hash, не произвольных
версий. rmu сам по себе не доказывает завершение существующих сессий.

## Повторение

На непривилегированной Linux-сессии, с заранее скачанным официальным архивом:

```bash
python3 -B scripts/13z-broker-linux-lab.py \
  --archive /path/to/Xray-linux-64.zip \
  --report /path/to/new-lab-result.json
```

Report path должен быть новым: скрипт не перезаписывает существующие файлы.
Итоговый запуск — exit 0, status passed, все 9 boolean checks true.
Повторный успешный запуск подтвердил результат после ужесточения обработки
тайм-аутов и очистки ресурсов. Исправлялась только fixture; production broker
не изменялся. Полные portal tests не повторялись: код портала не менялся.

## Что ещё требуется до production

`runtime_accepted` в отчёте намеренно **false**. Стенд не создаёт capability
или deployment manifest и не разрешает включение production entrypoint.
Остаются root service/socket UID/ACL, namespace/capabilities/DBus/proc/WAL,
реальный installed binary и 3X-UI persistence при рестарте, VLESS Reality,
finite lease/liveness при отказах и нагрузке, access recovery и полная
production worker/caller composition. Cold fence вызван вручную в этом
стенде; bounded 15s liveness и работа supervisor под нагрузкой не доказаны.
Любые действия с работающим VPS требуют отдельного подтверждения.

Предложение памяти: `.context-state/proposals/13z-broker-linux-lab.patch`;
подготовлено для просмотра и не применено. Коммит не создавался.

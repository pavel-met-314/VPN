# Этап 5Х — подготовленный запуск санитарного аудита на VPS

Статус: копирование и однократный privileged запуск утверждены. Скрипт
скопирован и проверен; sudo -n отказал (требуется пароль). Аудит не выполнен.

10 октября 2026 найден один процесс Xray (PID 578019 на момент проверки).
Binary: /usr/local/x-ui/bin/xray-linux-amd64.
Config: /usr/local/x-ui/bin/config.json, доступен для чтения vpnadmin.
Чтение /proc/PID/exe для проверки inode недоступно vpnadmin, поэтому
полноценный аудит требует ограниченного однократного root запуска.
Службы, настройки, firewall и процессы не изменялись.

## Конкретные действия для утверждения

1. Перед копированием повторно найти единственный Xray PID по comm без sudo.
   Если нет единственного кандидата, остановиться; не выбирать произвольно.
2. Проверить отсутствие нового временного файла и скопировать только
   scripts/13s-runtime-audit.py в
   /tmp/family-runtime-audit-20261010-6c7a5ba1.py. Не перезаписывать существующий.
   Владелец vpnadmin, права 0600. Не менять рабочий каталог или конфигурацию.
3. Сверить SHA256 с локальным проверенным скриптом:
   6c7a5ba1e97e089537a21abcf2808cca562367bedbe4fb87b8200ef350498b0e.
   При несовпадении остановиться.
4. Однократно выполнить:

```bash
sudo -n /usr/bin/python3 -I -B \
  /tmp/family-runtime-audit-20261010-6c7a5ba1.py \
  --pid <current-single-xray-pid> \
  --binary /usr/local/x-ui/bin/xray-linux-amd64 \
  --config /usr/local/x-ui/bin/config.json
```

-I исключает пользовательское окружение и импорт соседних файлов;
-B исключает запись Python bytecode. Script читает /proc и config,
запускает только новые version/api --help CLI процессы с timeout/cap.
Реальный работающий Xray не перезапускает и не останавливает.
Если существующая sudo политика не допускает запуск, не менять sudoers:
сообщить отказ и согласовать другой способ отдельно.

5. Принять только JSON предусмотренной схемы, сохранить санитарный отчёт
   локально в ignored QA каталоге. Сырой config/CLI stdout/stderr не публиковать.
   verified=false ожидается даже при успешном сборе inventory.

Это разрешение не распространяется на restart/helper/firewall/collector,
изменение limitIp, обновление Xray/3X-UI или запуск VPN probes.
Оплата, профили и family quota не меняются; тестового трафика через VPN нет.
Временный script и безопасный отчёт сохраняются для воспроизводимости;
бэкапы и прежние evidence не удаляются.

## Результат

Заполнить после отдельного утверждения и выполнения. По inventory выбрать
следующий механизм проверки runtime; CLI help не является доказательством
наличия работающего read RPC или применения конкретного account target.

## Выполнение 11 октября 2026

Перед копированием найден один Xray PID 578019. Новый временный файл
создан без перезаписи; SHA256 и owner vpnadmin/mode0600 проверены.
Первая передача текстовым pipeline была отклонена проверкой SHA до создания
файла; передача точных bytes прошла. Script соответствует утверждённому hash.

Согласованный sudo -n /usr/bin/python3 -I -B запуск отказал: password required.
Python audit под root не стартовал, JSON отчёта нет. Sudoers не менялся,
другие root способы не использовались; процессы/БД/службы не менялись.
Для продолжения пользователь может выполнить ту же команду интерактивно
на VPS, введя пароль только в терминале:

```bash
sudo /usr/bin/python3 -I -B \
  /tmp/family-runtime-audit-20261010-6c7a5ba1.py \
  --pid 578019 \
  --binary /usr/local/x-ui/bin/xray-linux-amd64 \
  --config /usr/local/x-ui/bin/config.json
```

Перед задержанным запуском PID нужно перепроверить: при смене процесса
скрипт откажет безопасно, не подбирая другой самостоятельно.
В чат передавать только санитарный JSON, никогда пароль или config.

## Продолжение: пользователь ввёл sudo пароль в отдельном окне

Пользователь явно попросил открыть отдельное окно и сам ввести пароль.
Открыт интерактивный SSH терминал; пароль не передавался в чат/агенту.
Выполнена та же согласованная команда Python -I -B. Sanitary stdout сохранён
в новый /tmp/family-runtime-audit-20261010-6c7a5ba1-result.json (umask077),
отчёт скачан в ignored qa-runtime-audit-*; указатель runtime-audit-current.txt.

Результат: generation_stable=true, Xray 26.6.1, HandlerService/StatsService
присутствуют, один API inbound на loopback. Generated config содержит два
inbound и 10 клиентских записей; у них нет enable/expiryTime полей.
inventory_complete=false: API_HELP_UNAVAILABLE. Это ошибка получения help,
а не доказательство отсутствия RPC. Panel version не аудирована,
active_users_rpc_support=unknown, verified=false.

Службы/конфигурация/firewall/БД не менялись, restart не выполнялся.
Следующий этап: проверить поддерживаемый read-only синтаксис CLI help и
доступный способ проверки active state, отдельно согласовав дополнительный
запуск. Не выбирать restart или объявлять configured file runtime proof
на основании этого частичного inventory.

## Дополнительная read-only проверка API 11 октября 2026

Пользователь отдельно утвердил дополнительные команды только для чтения.
Без sudo успешно выполнены help api, help api inbounduser/lsi/inboundusercount.
Причина предыдущего API_HELP_UNAVAILABLE — неподходящий синтаксис
api --help; установленная CLI поддерживает help api. Это не отсутствие API.

В help присутствуют lsi, inbounduser и inboundusercount. Затем проверены
реальные read RPC на единственном loopback endpoint из config: lsi и
inbounduser для одного уже существующего клиента действующего inbound.
Оба вызова exit=0 и дали JSON. Ответ inbounduser содержит одну запись,
email и account.id совпали с ожидаемыми значениями config. Ни email/UUID,
ни полный ответ RPC в stdout не печатались. Сохранён только санитарный
read-api-probe.json в текущем ignored QA каталоге.

Это подтверждает доступность чтения одного активного клиента, но не полный
production proof: generation вокруг RPC не проверен в этом probe, все
аккаунты/резерв/expiry не проверялись. Enable/expiry отсутствуют в generated
клиентском config; нельзя приписывать их ядру без отдельной модели панели.
Никаких mutating RPC, restart, конфигурационных правок или VPN transfers нет.

Следующий локальный пакет — проект RuntimeVerifier на lsi/inbounduser:
generation вокруг чтения, сопоставление всех требуемых привязок и UUID,
fail-closed при unknown; expiry отдельно сверяется с канонической политикой.
Нужно согласовать уточнение прежнего универсального proof: факт наличия
клиента в runtime и срок политики не являются одним и тем же источником.

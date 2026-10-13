# Ограниченное чтение поколения Xray

Цель: production worker и портал остаются family-portal; только чтение
защищённой /proc metadata выполняется отдельным root-owned helper.

`scripts/family-quota-generation` устанавливается в
`/usr/local/sbin/family-quota-generation`, root:root 0755. Использует системный
Python с -I, stdlib, фиксированные x-ui service/binary и /proc; не импортирует
код из writable portal. Аргументы/входные paths запрещены. Возвращает только
boot UUID, PID/starttime/dev/inode; конфигурацию и credentials не читает.
Нужно ровно одно совпадение approved binary среди детей x-ui; проверяются
starttime ребёнка и родителя до/после для защиты от PID reuse/race.

Новая отдельная sudoers запись разрешает family-portal только этот executable
с пустыми аргументами (`""`). Не расширяет существующее право restart x-ui.
Installer `13x-install-generation.py` проверяет SHA source, exclusive paths и
root-owned parent directories. Сначала проверяет draft через visudo, затем
новую запись и реальный вызов из-под family-portal. При failure удаляет только
созданные им helper/rule; рабочие configs/DB/services/backups не меняет.

`PrivilegedGenerationReader` делает bounded sudo -n вызов, принимает строго
schema_version=1 и generation; unknown/malformed/duplicate/extra fields
дают unavailable. Включение в production factories пока не выполнено.

Локально: две adapter проверки и четыре проверки helper (точный executable,
неоднозначность, parent PID reuse, отказ от внешних аргументов) прошли.
Предыдущий общий запуск портала: 233 tests passed. Production runtime apply,
завершение старых сессий, bindings и reserve этим helper не включаются.

Rollback: удалить только новую sudoers запись и helper после проверки их
принадлежности установке. Это не требует перезапуска рабочего VPN.

Установка на VPS подтверждена PASS: portal_user_verified=true. SHA обоих
переданных файлов сверён до запуска. Реальный sudo -n вызов от family-portal
прошёл; working_vpn_changes=false. Новое разрешение ограничено чтением.
Ignored QA evidence: generation-helper-install.json в текущем runtime-shape QA.

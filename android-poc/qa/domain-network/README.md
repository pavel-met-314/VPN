# Изолированная проверка обхода доменов

Стенд использует только отдельный эмулятор без пользовательского профиля.
HTTP origin на 127.0.0.1:38080 отвечает DIRECT; SOCKS5 relay на 127.0.0.1:38081
помечает запрос и ответ становится PROXY. Relay пересылает только на этот origin.
Несколько тестовых Host используют один IP: это проверяет отсутствие IP-исключений.
Отдельный APK com.familyvpn.qa проверяет обход по UID. VPS и портал не используются.

Выполнять из android-poc/, используя явный serial собственного эмулятора.
Подготовить закреплённые Go/NDK/gomobile, как описано в основном README.
ARM-транслятор Android 16 эмулятора не поддерживает часть инструкций libbox;
QA-ядро собирается из того же commit и с теми же tags для x86_64.
Release всегда использует app/libs/libbox.aar ARM64; qaLibbox влияет только на debug.

```powershell
.\build-libbox.ps1 -SingBoxSource <pinned-source> -AndroidNdkPath <ndk-path> -QaEmulator
$qaAar = (Resolve-Path app/build/qa-emulator/libbox-x86.aar).Path
.\gradlew.bat "-PqaLibbox=$qaAar" :app:assembleDebug :app:assembleDebugAndroidTest
.\gradlew.bat -p qa/domain-network/probe assembleDebug
```

В отдельном терминале запустить `python qa/domain-network/server.py`.
Затем установить только в пустой debug-инстанс собственного эмулятора:

```powershell
$qaSerial = '<disposable-emulator-serial>'
adb -s $qaSerial install -r app/build/outputs/apk/debug/app-debug.apk
adb -s $qaSerial install -r app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk
adb -s $qaSerial install -r qa/domain-network/probe/build/outputs/apk/debug/FamilyVpnPhoneQa-debug.apk
adb -s $qaSerial shell appops set com.familyvpn.android.debug ACTIVATE_VPN allow
adb -s $qaSerial shell pm grant com.familyvpn.android.debug android.permission.POST_NOTIFICATIONS
adb -s $qaSerial shell am instrument -w -e domain_network true com.familyvpn.android.debug.test/com.familyvpn.poc.ClientSmokeInstrumentation
adb -s $qaSerial uninstall com.familyvpn.qa
```

Успех: INSTRUMENTATION_CODE -1 и domain_checks/domain_network без failure.
Гварды запрещают запуск при наличии API-профиля или импортированного JSON.
Fixtures удаляются, настройки восстанавливаются, тестовый VPN отключается.
После проверки остановить server.py и собственный эмулятор. Не очищать
пользовательский AVD и не выполнять эти команды на физическом телефоне.

Проверяются exact/suffix, граница badexample.test, контрольный домен, снятие
исключений, сочетание с обходом приложения и отказ несовместимого кандидата.
Сеть проверяет HTTP sniff; TLS/QUIC и DNS reverse mapping проверяются
конфигурационно закреплённым ядром, без заявления об end-to-end прохождении.

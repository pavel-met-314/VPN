# CONTRACTS.md — Telegram Mini App для администрирования Family VPN

> Версия: 0.5 (MVP)
> Дата: 2026-08-04
> Статус: утверждён тимлидом для декомпозиции
> Владелец контрактов: архитектор

## 1. Цель и границы MVP

Telegram Mini App предоставляет администраторам мобильный веб-интерфейс внутри Telegram для управления существующими пользователями Family VPN.

В MVP входят:

1. Сводка и список пользователей.
2. Карточка пользователя со статусом VPN, сроком доступа, трафиком и Telegram-привязкой.
3. Продление доступа строго на `telegram.payment.days` (сейчас 30 дней).
4. Перевод пользователя в режим «требуется оплата» с немедленным истечением доступа.
5. Перевод пользователя в режим «бесплатный» без срока действия.
6. Просмотр ожидающих заявок «Я оплатил», их подтверждение и отклонение.
7. Сохранение существующих команд `/who`, `/pay`, `/free`, `/extend`, `/admin` и ручного сценария оплаты.

Не входят в MVP:

- приём платежей или webhook платёжного провайдера;
- создание, удаление или переименование пользователей;
- изменение `limitIp`, UUID, Reality или inbound-конфигурации;
- произвольный срок продления из Mini App;
- управление системными сервисами, firewall или 3X-UI;
- замена существующего веб-портала пользователя;
- деплой на VPS.

## 2. Обязательные инварианты

1. Панель 3X-UI остаётся доступна только на `127.0.0.1`.
2. Mini App обращается только к FastAPI; прямого доступа браузера к `x-ui.db` нет.
3. `xui_db.py` остаётся read-only.
4. Все записи в `x-ui.db` выполняются только через публичные методы `XuiAdmin`.
5. Для 3X-UI 3.3.1+ `XuiAdmin` синхронизирует каноническую запись `clients`
   с совместимыми `inbounds.settings` и `client_traffics`; успешная операция
   не должна оставлять эти представления состояния в противоречии.
6. `limitIp` не читается и не изменяется новым функционалом.
7. Администратор определяется по Telegram `user.id`, который должен входить в `config.telegram.admin_chat_ids`.
8. Нельзя доверять `Telegram.WebApp.initDataUnsafe`. Сервер принимает и проверяет только исходную строку `Telegram.WebApp.initData`.
9. Любая изменяющая операция требует уникальный `Idempotency-Key` и не должна применяться дважды.
10. Подтверждение одной заявки «Я оплатил» может продлить доступ только один раз, даже при конкурентных запросах.
11. Ошибка чтения одного клиента не должна скрывать остальных клиентов из списка.
12. Секреты, VLESS-ссылки, UUID и subscription-токены не возвращаются Admin API.
13. Существующие команды бота сохраняют текущее поведение и используют тот же сервис административных операций, что и Mini App.

## 3. Владение модулями

| Область | Разрешённые файлы | Ответственность |
|---|---|---|
| Хранилище | `portal/app/telegram_store.py`, тесты хранилища | заявки, политики оплаты, идемпотентность и журнал действий |
| Сервис операций | новый `portal/app/admin_service.py`, его тесты | чтение агрегированного состояния и оркестрация изменений |
| Авторизация и HTTP API | новые `portal/app/telegram_webapp_auth.py`, `portal/app/tg_admin.py`, минимальное подключение router в `main.py`, тесты API | проверка `initData`, Admin API, HTTP-ошибки |
| Mini App и запуск из бота | новый шаблон и статические файлы Mini App, `telegram_bot.py`, `config.py`, `config.example.yaml`, одна локальная страница `GET /portal/tg-admin/` в `main.py`, UI-тесты | интерфейс, кнопка запуска, конфигурация URL и HTML-оболочка Mini App |

Разработчик не меняет файлы другой области. Если для интеграции требуется соседний файл, он возвращает отдельный минимальный diff и просит тимлида назначить владельца изменения.

## 4. Общие типы данных

Ниже приведены контрактные структуры. Конкретная реализация может использовать `dataclass`, `TypedDict` или Pydantic, но имена полей и семантика должны сохраняться.

### 4.1. AdminPrincipal

```python
@dataclass(frozen=True)
class AdminPrincipal:
    telegram_user_id: int
    telegram_username: str | None
    display_name: str
    auth_date: int
```

Правила:

- `telegram_user_id` берётся только из успешно проверенного `initData.user.id`;
- `telegram_username` не используется для авторизации;
- `auth_date` — Unix timestamp исходной Telegram-сессии.

### 4.2. AdminUserView

```python
@dataclass(frozen=True)
class AdminUserView:
    username: str
    display_name: str
    client_email: str
    requires_payment: bool
    telegram_linked: bool
    vpn_state: Literal["active", "expired", "disabled", "unknown"]
    expiry_ms: int | None
    expiry_display: str | None
    traffic_used_bytes: int | None
    traffic_used_display: str | None
    last_online_ms: int | None
    last_online_display: str | None
    pending_payment_request_id: int | None
```

Правила вычисления `vpn_state`:

1. `traffic is None` или ошибка чтения → `unknown`.
2. `traffic.enable is False` → `disabled`.
3. `traffic.is_expired is True` → `expired`.
4. Иначе → `active`.

`expiry_ms == 0` означает доступ без срока. В JSON он передаётся как `0`, а не `null`. `null` означает, что состояние неизвестно.

### 4.3. PaymentRequestView

```python
@dataclass(frozen=True)
class PaymentRequestView:
    id: int
    username: str
    display_name: str
    client_email: str
    telegram_chat_id: int
    status: Literal["pending", "processing", "approved", "rejected"]
    created_at: str
    resolved_at: str | None
    admin_telegram_id: int | None
```

Внешний Admin API не возвращает `telegram_chat_id`; поле доступно только сервису для уведомления пользователя.

### 4.4. AdminActionResult

```python
@dataclass(frozen=True)
class AdminActionResult:
    action_id: int
    action: Literal[
        "require_payment",
        "set_free",
        "extend_30_days",
        "approve_payment_request",
        "reject_payment_request",
    ]
    target_username: str
    client_email: str
    requires_payment: bool
    vpn_state: Literal["active", "expired", "disabled", "unknown"]
    expiry_ms: int | None
    expiry_display: str | None
    payment_request_id: int | None
    replayed: bool
    notification_sent: bool | None
```

`replayed=True` означает, что ответ восстановлен по уже завершённому `Idempotency-Key`; действие повторно не выполнялось.

`notification_sent` заполняется HTTP- или Telegram-адаптером после попытки уведомления: `True` — отправлено, `False` — отправка не удалась, `None` — у пользователя нет Telegram-привязки или уведомление для действия не требуется.

### 4.5. AdminActionRecord

```python
@dataclass(frozen=True)
class AdminActionRecord:
    id: int
    idempotency_key: str
    admin_telegram_id: int
    action: str
    target_username: str
    payment_request_id: int | None
    status: Literal["processing", "succeeded", "failed"]
    result_json: str | None
    error_code: str | None
    created_at: str
    completed_at: str | None
```

### 4.6. AdminSummary

```python
@dataclass(frozen=True)
class AdminSummary:
    total: int
    active: int
    expired: int
    disabled: int
    unknown: int
    requires_payment: int
    pending_payment_requests: int
```

## 5. Контракт конфигурации

В `TelegramConfig` добавляется поле:

```python
admin_mini_app_url: str
```

YAML:

```yaml
telegram:
  admin_mini_app_url: "https://<portal-host>/portal/tg-admin/"
```

Правила:

- пустая строка отключает кнопку Mini App, не влияя на остальные функции бота;
- production URL обязан использовать `https://`;
- URL не содержит токенов, подписей и других секретов;
- значение добавляется в `portal/config.example.yaml` только с плейсхолдером;
- `bot_token` никогда не передаётся браузеру.

## 6. Контракт авторизации Telegram Mini App

Модуль: `portal/app/telegram_webapp_auth.py`.

Публичный интерфейс:

```python
class TelegramInitDataError(ValueError):
    code: Literal[
        "MISSING_INIT_DATA",
        "INVALID_SIGNATURE",
        "INVALID_USER",
        "AUTH_EXPIRED",
        "NOT_ADMIN",
    ]


def validate_admin_init_data(
    raw_init_data: str,
    *,
    bot_token: str,
    admin_chat_ids: frozenset[int],
    now_ts: int | None = None,
    max_age_seconds: int = 600,
) -> AdminPrincipal:
    ...
```

Алгоритм проверки:

1. Отклонить пустую строку.
2. Разобрать query string без потери исходных значений.
3. Извлечь `hash`; не включать его в `data_check_string`.
4. Отсортировать остальные пары по имени и соединить `\n`.
5. Вычислить секрет и HMAC-SHA-256 по алгоритму Telegram Web Apps.
6. Сравнить подпись через constant-time comparison.
7. Разобрать `user` как JSON и проверить целочисленный `user.id`.
8. Проверить `0 <= now_ts - auth_date <= max_age_seconds` с допустимым рассинхроном будущего времени не более 30 секунд.
9. Проверить `user.id in admin_chat_ids`.
10. Вернуть `AdminPrincipal`.

HTTP-клиент передаёт исходную строку в заголовке:

```http
X-Telegram-Init-Data: <raw Telegram.WebApp.initData>
```

Admin API не принимает Telegram user ID отдельным параметром запроса.

## 7. Контракт хранилища TelegramStore

Существующие таблицы сохраняются. Статусы `payment_requests` расширяются значением `processing`.

### 7.1. Новая таблица admin_actions

```sql
CREATE TABLE IF NOT EXISTS admin_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    admin_telegram_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    target_username TEXT NOT NULL,
    payment_request_id INTEGER,
    status TEXT NOT NULL,
    result_json TEXT,
    error_code TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT
)
```

Допустимые `status`: `processing`, `succeeded`, `failed`.

### 7.2. Новые публичные методы

Контрактная ошибка хранилища:

```python
class TelegramStoreError(RuntimeError):
    code: Literal["REQUEST_BUSY", "IDEMPOTENCY_CONFLICT"]

    def __init__(self, code: str) -> None:
        ...
```

`str(exc)` не является частью публичного контракта. Вызывающий код принимает решения только по `exc.code`.

```python
def list_payment_requests(
    self,
    *,
    status: str | None = None,
    limit: int = 100,
) -> list[PaymentRequest]:
    ...


def get_open_payment_request_for_user(
    self,
    username: str,
) -> PaymentRequest | None:
    ...


def claim_payment_request(
    self,
    request_id: int,
    *,
    admin_chat_id: int,
) -> PaymentRequest | None:
    ...


def release_payment_request(
    self,
    request_id: int,
    *,
    admin_chat_id: int,
) -> bool:
    ...


def finalize_payment_request(
    self,
    request_id: int,
    *,
    from_status: Literal["pending", "processing"],
    status: Literal["approved", "rejected"],
    admin_chat_id: int,
) -> bool:
    ...


def begin_admin_action(
    self,
    *,
    idempotency_key: str,
    admin_telegram_id: int,
    action: str,
    target_username: str,
    payment_request_id: int | None = None,
) -> tuple[AdminActionRecord, bool]:
    ...


def complete_admin_action(
    self,
    action_id: int,
    *,
    result_json: str,
) -> None:
    ...


def fail_admin_action(
    self,
    action_id: int,
    *,
    error_code: str,
) -> None:
    ...
```

Семантика:

- `list_payment_requests` сортирует записи по `created_at DESC, id DESC`; `limit` находится в диапазоне 1–100;
- `get_open_payment_request_for_user` считает открытыми `pending` и `processing`;
- `create_payment_request` также запрещает новую заявку при наличии `pending` или `processing`;
- `claim_payment_request` выполняет один условный SQL `UPDATE ... WHERE id=? AND status='pending'`, переводит запись в `processing` и возвращает заявку только победившему запросу;
- `release_payment_request` возвращает `processing → pending` только для того же администратора;
- `finalize_payment_request` выполняет условный переход с обязательной проверкой `from_status` и администратора;
- успешное подтверждение использует `processing → approved`;
- отклонение использует `pending → rejected`; заявка в `processing` не отклоняется;
- `begin_admin_action` возвращает `(record, True)` только для новой записи;
- существующий ключ со статусом `succeeded` возвращает `(record, False)`; вызывающий код восстанавливает результат из `record.result_json` и отмечает его как replay;
- существующий ключ со статусом `failed` возвращает `(record, False)`; вызывающий код возвращает сохранённую ошибку из `record.error_code` без автоматического повтора действия;
- существующий ключ со статусом `processing` выбрасывает `TelegramStoreError(code="REQUEST_BUSY")`;
- если для существующего ключа не совпадает хотя бы одно из полей `admin_telegram_id`, `action`, `target_username` или `payment_request_id`, метод выбрасывает `TelegramStoreError(code="IDEMPOTENCY_CONFLICT")` независимо от статуса записи;
- проверка совпадения параметров выполняется до обработки статуса существующей записи;
- в `result_json` запрещено сохранять секреты и VLESS-данные.

Существующий метод `resolve_payment_request()` сохраняется для обратной совместимости команд на период миграции, но новый сервис использует атомарные методы выше.

## 8. Контракт AdminService

Модуль: новый `portal/app/admin_service.py`.

Зависимости конструктора:

```python
class AdminService:
    def __init__(
        self,
        *,
        config: AppConfig,
        store: TelegramStore,
        xui_ro: XuiDatabase,
        xui_admin: XuiAdmin,
    ) -> None:
        ...
```

Публичный интерфейс:

```python
def get_summary(self) -> AdminSummary:
    ...


def list_users(self) -> list[AdminUserView]:
    ...


def get_user(self, username: str) -> AdminUserView:
    ...


def list_payment_requests(
    self,
    *,
    status: Literal["pending", "approved", "rejected"] = "pending",
) -> list[PaymentRequestView]:
    ...


def require_payment(
    self,
    username: str,
    *,
    principal: AdminPrincipal,
    idempotency_key: str,
) -> AdminActionResult:
    ...


def set_free(
    self,
    username: str,
    *,
    principal: AdminPrincipal,
    idempotency_key: str,
) -> AdminActionResult:
    ...


def extend_default_period(
    self,
    username: str,
    *,
    principal: AdminPrincipal,
    idempotency_key: str,
) -> AdminActionResult:
    ...


def approve_payment_request(
    self,
    request_id: int,
    *,
    principal: AdminPrincipal,
    idempotency_key: str,
) -> AdminActionResult:
    ...


def reject_payment_request(
    self,
    request_id: int,
    *,
    principal: AdminPrincipal,
    idempotency_key: str,
) -> AdminActionResult:
    ...
```

### 8.1. Семантика операций

`require_payment`:

1. Проверить пользователя по `config.users`.
2. Зарегистрировать идемпотентное действие.
3. Вызвать `XuiAdmin.expire_client_now(...)`.
4. Только после успешной записи в 3X-UI вызвать `store.set_requires_payment(username, True)`.
5. Завершить действие и вернуть состояние.

`set_free`:

1. Вызвать `XuiAdmin.clear_client_expiry(...)`.
2. После успеха установить `requires_payment=False`.

`extend_default_period`:

1. Использовать только `config.telegram.payment.days`.
2. Вызвать `XuiAdmin.extend_client(...)`.
3. После успеха установить `requires_payment=True`, сохраняя текущую семантику `/extend`.

`approve_payment_request`:

1. Зарегистрировать идемпотентное действие.
2. Атомарно захватить только `pending` заявку.
3. Проверить соответствие `request.username`, `request.client_email` и текущего `PortalUser`.
4. Продлить на `config.telegram.payment.days`.
5. Перевести заявку `processing → approved`.
6. Не менять `requires_payment`: платный режим сохраняется.
7. При ошибке до изменения 3X-UI вернуть заявку в `pending`.
8. Если 3X-UI уже изменён, а финализация заявки не удалась, зафиксировать `PARTIAL_FAILURE`; автоматическое повторное продление запрещено.

`reject_payment_request`:

1. Не изменять 3X-UI и `billing_policy`.
2. Атомарно перевести только `pending → rejected`.

Все операции возвращают доменные ошибки, а не `HTTPException`:

```python
class AdminServiceError(RuntimeError):
    code: Literal[
        "USER_NOT_FOUND",
        "REQUEST_NOT_FOUND",
        "REQUEST_ALREADY_RESOLVED",
        "REQUEST_BUSY",
        "IDEMPOTENCY_CONFLICT",
        "XUI_READ_FAILED",
        "XUI_WRITE_FAILED",
        "STORE_WRITE_FAILED",
        "PARTIAL_FAILURE",
    ]
```

## 9. Контракт HTTP API

Router: `portal/app/tg_admin.py`. Префикс: `/portal/api/tg-admin`.

Каждый endpoint требует `X-Telegram-Init-Data`. Каждый `POST` дополнительно требует `Idempotency-Key` длиной 16–128 ASCII-символов. Рекомендуемый клиентский формат ключа — UUID v4.

Авторизация администратора выполняется раньше зависимостей `AdminService`, `TelegramStore` и `XuiAdmin`. Поэтому запрос без валидного `initData` всегда получает `401/403`, даже если внутреннее хранилище или x-ui временно недоступны.

### 9.1. Чтение

| Метод и путь | Ответ |
|---|---|
| `GET /portal/api/tg-admin/me` | `AdminPrincipal` без `auth_date` |
| `GET /portal/api/tg-admin/summary` | счётчики пользователей и открытых заявок |
| `GET /portal/api/tg-admin/users` | `{ "items": AdminUserView[] }` |
| `GET /portal/api/tg-admin/users/{username}` | `AdminUserView` |
| `GET /portal/api/tg-admin/payment-requests?status=pending` | `{ "items": PaymentRequestView[] }` без `telegram_chat_id` |

`AdminSummary` JSON:

```json
{
  "total": 10,
  "active": 7,
  "expired": 1,
  "disabled": 1,
  "unknown": 1,
  "requires_payment": 6,
  "pending_payment_requests": 2
}
```

### 9.2. Изменения

| Метод и путь | Тело | Действие |
|---|---|---|
| `POST /users/{username}/require-payment` | отсутствует | истечь сейчас, включить оплату |
| `POST /users/{username}/set-free` | отсутствует | бессрочный бесплатный доступ |
| `POST /users/{username}/extend` | отсутствует | продлить на настроенные 30 дней |
| `POST /payment-requests/{id}/approve` | отсутствует | подтвердить заявку и продлить |
| `POST /payment-requests/{id}/reject` | отсутствует | отклонить заявку |

Полные пути начинаются с `/portal/api/tg-admin`.

Успех: HTTP `200` и JSON-представление `AdminActionResult` в `snake_case`.

### 9.3. Ошибки

Единый формат:

```json
{
  "error": {
    "code": "REQUEST_ALREADY_RESOLVED",
    "message": "Заявка уже обработана",
    "retryable": false
  }
}
```

| HTTP | Коды |
|---|---|
| `400` | некорректный путь, статус, заголовок или idempotency key |
| `401` | `MISSING_INIT_DATA`, `INVALID_SIGNATURE`, `INVALID_USER`, `AUTH_EXPIRED` |
| `403` | `NOT_ADMIN` |
| `404` | `USER_NOT_FOUND`, `REQUEST_NOT_FOUND` |
| `409` | `REQUEST_ALREADY_RESOLVED`, `REQUEST_BUSY`, `IDEMPOTENCY_CONFLICT` |
| `500` | `XUI_WRITE_FAILED`, `STORE_WRITE_FAILED`, `PARTIAL_FAILURE` |
| `503` | хранилище или x-ui.db временно недоступны |

Текст исключения SQLite, путь к БД и вывод `systemctl` не возвращаются клиенту. Полные детали пишутся только в серверный лог.

## 10. Контракт страницы Mini App

Страница: `GET /portal/tg-admin/`.

Маршрут возвращает только HTML-оболочку Mini App и не выполняет административных операций. Он может открываться без cookie портала; доступ к данным и действиям всё равно закрыт проверкой Telegram `initData` в Admin API. Разработчику UI разрешена только эта локальная добавка в `main.py`; существующие маршруты и зависимости не изменяются.

Минимальная структура:

1. Верхняя сводка: активные, требуют оплату, ожидают подтверждения.
2. Вкладка «Пользователи» с поиском по `display_name`, `username`, `client_email`.
3. Вкладка «Заявки» с числом ожидающих заявок.
4. Карточка пользователя с состоянием VPN, сроком, трафиком и TG-привязкой.
5. Кнопки: «Продлить на 30 дней», «Требовать оплату», «Бесплатный доступ».
6. Для заявки: «Подтвердить +30 дней» и «Отклонить».

UX-инварианты:

- интерфейс mobile-first и использует цвета `Telegram.WebApp.themeParams`;
- до успешной загрузки `/me` изменяющие кнопки недоступны;
- каждое опасное действие требует отдельного подтверждения с именем пользователя и эффектом;
- после первого нажатия кнопка блокируется до ответа;
- один пользовательский жест создаёт один новый `Idempotency-Key`, повтор HTTP-запроса использует тот же ключ;
- ошибка показывается рядом с действием, без вывода внутренних исключений;
- после успеха обновляются карточка, сводка и список заявок без перезагрузки всей страницы;
- VLESS, QR и subscription URL в DOM не загружаются;
- если Mini App открыт вне Telegram и `initData` пуст, отображается только сообщение «Откройте панель из Telegram-бота».

Frontend не вычисляет права администратора самостоятельно. Наличие кнопок не является механизмом авторизации.

## 11. Контракт запуска из Telegram-бота

При непустом `config.telegram.admin_mini_app_url`:

- бот отправляет администраторам отдельное сообщение с `InlineKeyboardMarkup` и `InlineKeyboardButton` «Админ-панель» типа `web_app`;
- inline-кнопка добавляется только для чатов, прошедших текущую проверку `is_admin(chat_id)`;
- `ReplyKeyboardMarkup` сохраняет только обычные кнопки «Список», «Справка админа», «Статус»;
- запуск через `KeyboardButton.web_app` в reply-клавиатуре запрещён: согласно Telegram `WebAppInitData` при таком запуске пуст, поэтому HMAC-авторизация Admin API невозможна;
- inline-кнопка отправляется вместе с ответом на `/start` администратора и при явном вызове `/admin`;
- существующие slash-команды сохраняются;
- ошибка создания кнопки или открытия Mini App не должна останавливать polling;
- URL берётся только из конфигурации.

Для MVP кнопка меню через `setChatMenuButton` и Main Mini App через BotFather необязательны. Они могут быть добавлены позднее как дополнительные точки входа, но не заменяют admin-only inline-кнопку.

## 12. Уведомления после действий

Router получает notifier через фабрику:

```python
from collections.abc import Awaitable, Callable

AdminUserNotifier = Callable[[str, str], Awaitable[bool | None]]


def create_tg_admin_router(
    *,
    get_config: Callable[[], AppConfig],
    get_store: Callable[[], TelegramStore | None],
    notify_user: AdminUserNotifier,
) -> APIRouter:
    ...
```

Аргументы notifier:

- первый — `target_username` портала;
- второй — готовый текст уведомления без секретов.

Результат notifier:

- `True` — сообщение отправлено;
- `False` — Telegram-вызов завершился ошибкой;
- `None` — пользователь не привязан к Telegram или Telegram-приложение недоступно.

Адаптер notifier в `main.py` использует уже работающие `_telegram_store` и `_telegram_app`; он не создаёт второй экземпляр бота и не запускает отдельный event loop.

После успешных действий сервис возвращает данные, необходимые адаптеру для уведомления привязанного пользователя:

| Действие | Уведомление |
|---|---|
| `require_payment` | требуется оплата, доступ приостановлен |
| `set_free` | включён бесплатный бессрочный доступ |
| `extend_30_days` | срок продлён до `expiry_display` |
| `approve_payment_request` | оплата подтверждена, срок продлён |
| `reject_payment_request` | заявка отклонена |

Отправка Telegram-сообщения выполняется best effort: её ошибка логируется, но не откатывает уже успешную операцию с доступом. API в этом случае возвращает успех с дополнительным полем `notification_sent: false`.

Уведомление отправляется только если `AdminActionResult.replayed is False`. Replay HTTP-запроса не отправляет повторное сообщение и возвращает `notification_sent: null`.

Поскольку методы `AdminService` синхронные, async endpoint вызывает изменяющую сервисную операцию в worker thread, после чего ожидает async notifier в основном event loop. Блокировать event loop синхронной записью SQLite или x-ui запрещено.

## 13. Порядок интеграции подзадач

1. **Разработчик хранилища** реализует методы раздела 7 и тесты конкурентного захвата заявки.
2. **Разработчик сервиса** реализует раздел 8 поверх утверждённого интерфейса хранилища и существующих `XuiDatabase`/`XuiAdmin`.
3. **Разработчик API** реализует проверку Telegram и router по разделам 6 и 9.
4. **Разработчик UI/бота** реализует разделы 5, 10 и 11 после стабилизации JSON-схем API.
5. Тимлид интегрирует минимальные изменения `main.py`, затем запускаются общие тесты.

Зависимости направлены только в одну сторону:

```text
Mini App / Telegram bot
          │
          ▼
      tg_admin API
          │
          ▼
     AdminService
       │       │
       ▼       ▼
TelegramStore  XuiDatabase/XuiAdmin
```

UI и API не выполняют SQL и не вызывают приватные методы `XuiAdmin`.

## 14. Минимальные тесты интерфейсов

### Хранилище

- одновременно захватить одну заявку может только один запрос;
- `create_payment_request` не создаёт вторую открытую заявку при статусе `processing`;
- повторный `Idempotency-Key` возвращает существующее действие;
- конфликт параметров при том же ключе отклоняется;
- существующее действие `processing` приводит к `TelegramStoreError(code="REQUEST_BUSY")`;
- существующее действие `failed` возвращается без повторного выполнения и сохраняет исходный `error_code`;
- параметризованные SQL-запросы используются для всех пользовательских значений.

### Авторизация

- корректный `initData` администратора принимается;
- изменённое поле `user` ломает подпись;
- просроченный `auth_date` отклоняется;
- валидный Telegram-пользователь вне `admin_chat_ids` получает 403;
- `initDataUnsafe` нигде не используется для серверной авторизации.

### Сервис

- `require_payment` вызывает expiry, затем меняет policy;
- `set_free` очищает expiry, затем меняет policy;
- `extend_default_period` использует значение из конфигурации;
- двойное подтверждение заявки не вызывает двойное продление;
- ошибка Xui оставляет заявку `pending`;
- ошибка финализации после успешного Xui отмечается `PARTIAL_FAILURE` и не допускает автоматический повтор.

### API и UI

- каждый endpoint закрыт Telegram-авторизацией;
- при недоступном хранилище запрос без авторизации всё равно получает `401`, а не `503`;
- каждый POST требует `Idempotency-Key`;
- API не возвращает `bot_token`, UUID, VLESS или subscription URL;
- успешное новое действие вызывает notifier один раз, replay не вызывает notifier повторно;
- ошибка notifier не меняет успешный результат операции и даёт `notification_sent=false`;
- подтверждение опасного действия содержит пользователя и эффект;
- admin Mini App запускается через `InlineKeyboardButton.web_app`; reply-клавиатура не содержит `KeyboardButton.web_app`;
- существующие команды Telegram продолжают работать.

## 15. Критерии приёмки MVP

MVP считается готовым, когда:

1. Администратор открывает панель кнопкой из приватного чата с ботом.
2. Неадминистратор не может получить данные ни через UI, ни прямым HTTP-запросом.
3. Отображаются все пользователи из `config.users`, включая клиентов с ошибкой чтения `x-ui.db`.
4. Для каждого пользователя корректно показаны policy, VPN-состояние, срок и TG-привязка.
5. Все пять изменяющих операций из раздела 9.2 работают и требуют подтверждения.
6. Повтор или гонка запросов не приводит к двойному продлению.
7. Существующая ручная кнопка «Я оплатил» и административные команды работают.
8. Автотесты раздела 14 проходят.
9. В diff отсутствуют изменения `limitIp`, Reality, inbound-портов, firewall и секретов.
10. Деплой выполняется отдельно и только после явного подтверждения тимлида.

## 16. Правило изменения контракта

Если реализация требует изменить поле, endpoint, статус, порядок побочных эффектов или владение файлами, разработчик останавливает эту часть работы и сообщает тимлиду:

1. какой пункт контракта невозможно выполнить;
2. почему;
3. предлагаемое минимальное изменение;
4. какие другие подзадачи оно затрагивает.

До обновления этого файла зависимые разработчики продолжают работу только по неизменившимся контрактам.

---

# Android-клиент Family VPN — проект контракта входа и профиля v1

> Схема входа через существующую учётную запись портала принята тимлидом
> 2026-09-29; локальная реализация разрешена следующим запросом тимлида.
> Это не свидетельство закрытия Android networking gate и не разрешение деплоя.
> Контракт Telegram Mini App выше остаётся версией 0.5 без изменений.

## A1. Пользователь и право на профиль

- Пользователь вводит в Android-приложении существующие `username` и пароль портала.
  Отдельных десяти аккаунтов или выбираемого списка чужих профилей нет.
- Сервер проверяет пароль по `config.users[username].password_hash`. Пароль не
  сохраняется приложением и не включается в токены, профиль или журналы.
- После входа сервер определяет `client_email` и `inbound_remark` только по
  своей записи `PortalUser`. Клиент не может передать или изменить эти значения
  через API. Один пользователь получает только свой VPN-профиль.
- Существующие cookie-сессии портала и ссылки подписки остаются для сайта и
  Hiddify; Android API не принимает их вместо токена устройства.
- До выдачи профиля сервер проверяет политику оплаты и текущее состояние
  клиента в 3X-UI. Отключённому или просроченному клиенту профиль не выдаётся.
  Ошибка чтения 3X-UI возвращается как временная ошибка сервера, а не как
  подтверждённый отзыв доступа.

## A2. Токены устройства

| Токен | Время жизни | Хранение на телефоне | Хранение на сервере |
| --- | --- | --- | --- |
| Access | 15 минут | только в памяти процесса | хеш, связь с пользователем и сессией устройства |
| Refresh | 30 дней | зашифрованный файл в приватном хранилище; ключ в Android Keystore | хеш, связь с пользователем и сессией устройства |

- Токены — криптографически стойкие непрозрачные значения; API принимает access token в
  `Authorization: Bearer`. Они не являются VLESS credentials.
- Каждый refresh одноразовый: сервер атомарно заменяет его новым токеном,
  продлевая сессию не более чем на 30 дней от последнего успешного обновления.
  Повторное предъявление уже использованного refresh отзывает сессию устройства,
  кроме идемпотентного повтора той же операции через `/sessions/refresh-safe`
  по утверждённому разделу A11.
- Выход из приложения отзывает сессию устройства и удаляет локальные токены и
  профиль. Для утерянного устройства требуется отдельная серверная операция
  отзыва его сессии.
- Недоступность API не разрывает уже работающее VPN-соединение и не удаляет
  последний полученный профиль. Явный отказ авторизации не маскируется как
  временная недоступность.
- Отзыв токена устройства сам по себе не отзывает уже выданный VLESS UUID.
  Избирательный отзыв VPN-доступа одного устройства потребует отдельных
  credentials для каждого устройства в будущем; `limitIp` не меняется.

## A3. HTTPS API (проект)

Префикс: `/portal/api/client/v1`. Все ответы с токенами и профилем:
`Cache-Control: no-store`. Секреты не попадают в URL, логи и сообщения об
ошибках. Допускается только HTTPS.

| Метод и путь | Вход | Результат |
| --- | --- | --- |
| `POST /sessions` | `username`, `password`, `device_name` | `access_token`, `expires_in=900`, `refresh_token`, `refresh_expires_in=2592000` |
| `POST /sessions/refresh` | `refresh_token` | новая пара токенов с теми же сроками |
| `POST /sessions/refresh-safe` | `refresh_token`, `refresh_request_id` | одна ротация либо повтор её результата, echo request ID и оставшиеся сроки; A11 |
| `DELETE /sessions/current` | access token | отзыв текущей сессии; повторный запрос безопасен |
| `GET /profile` | access token | только `VpnProfile v1` текущего пользователя |

- Для `POST /sessions` действуют ограничения попыток по учётной записи и
  доверенному адресу клиента, одинаковый ответ на неизвестный логин и неверный
  пароль. API не доверяет произвольному `X-Forwarded-For` от клиента.
- Сессии устройств и хеши токенов хранятся в отдельной таблице SQLite;
  `config.yaml` остаётся источником учётных записей. Схема таблицы и
  административный отзыв будут утверждаться перед реализацией backend.
- `401 AUTH_REQUIRED` — отсутствующий, истёкший или отозванный токен;
  `401 INVALID_CREDENTIALS` — неверный логин или пароль;
  `403 HTTPS_REQUIRED` — запрос пришёл без HTTPS;
  `403 VPN_ACCESS_DENIED` — вход успешен, но VPN-клиент отключён или просрочен;
  `429 RATE_LIMITED` — превышены попытки входа;
  `503 PROFILE_UNAVAILABLE` — временно нельзя прочитать профиль.

## A4. VpnProfile v1 (проект)

JSON-поля:

```text
schema_version: 1
profile_id: string              # стабильный непрозрачный ID профиля
server_id: string               # логический ID узла, сейчас один VPS
display_name: string            # имя для интерфейса
expires_at_ms: integer          # 0 = без срока; неизвестное состояние даёт 503
endpoint: {
  address: string
  port: integer
}
vless: {
  uuid: string
  encryption: string
  flow: string | null
}
reality: {
  server_name: string
  public_key: string
  short_id: string
  fingerprint: string
  spider_x: string | null
}
policy: {
  routing: "full_tunnel"
  dns: "remote"
}
```

- Ответ содержит параметры только текущего пользователя, а не `vless://`,
  subscription URL, полный sing-box JSON или данные других пользователей.
- Поля `vless` и `reality` чувствительны: клиент хранит профиль в приватном
  зашифрованном файле с ключом Android Keystore, исключает его из резервного
  копирования и диагностических отчётов.
- `AndroidConfigBuilder` преобразует эту схему в конфиг закреплённой версии
  sing-box. TUN, DNS-серверы, MTU, IPv4/IPv6 и конкретные правила маршрутизации
  определяются отдельным контрактом ConfigBuilder после networking gate.
- Добавление запасных серверов потребует `VpnProfileSet` и отдельного
  утверждения; текущий ответ содержит один профиль.

## A5. Приёмка контракта перед реализацией

Перед деплоем тимлид проверяет маршруты, схему серверных сессий и способ
отзыва потерянного устройства. Минимальные
проверки: чужой профиль недоступен; повтор refresh не создаёт вторую сессию;
logout отзывает сессию; временный сбой API не удаляет локальный профиль;
заблокированный клиент не получает новый профиль; старый сайт и подписки
сохраняют поведение.

## A6. Android UI и локальные настройки (согласовано 02.10.2026)

План реализовать дизайн по четырём референсам подтверждён тимлидом запросом
«реализуй этот план». Локальная сборка: 0.1.0.2, versionCode 3, статус тестовый.
Это не закрытие networking gate и не разрешение публикации стабильного релиза.

- Native Kotlin/Android Views; светлая и тёмная темы с фиолетовыми акцентами.
- Language: ru/en; первый запуск следует языку телефона (ru, иначе en).
- Theme: system/light/dark, по умолчанию system.
- Выбор сохраняется отдельно от credentials. Язык/тема не перезапускают VPN
  и не инициируют дополнительную ротацию refresh token.
- Исторический 0.1.0-alpha.1 не переименовывается. Подпись и applicationId сохраняются.
- Sign out при недоступном API сообщает об ошибке и сохраняет профиль/сессию
  для повторной попытки; локальный выход без серверного отзыва отдельно не реализован.

## A7. HTTPS-задержка через VPN

- Пинг означает длительность HTTPS-запроса через VPN, включая DNS/TLS, не ICMP RTT.
- Цель: https://www.gstatic.com/generate_204; успех только HTTP 204 без редиректов.
- Измерение после подключения и по нажатию; единственный запрос, общий предел 10 секунд.
- Network.openConnection привязан к VPN Network, без fallback на физическую сеть.
- VPN выключен: «—»; ожидание: индикатор; ошибка: «Недоступно».
- Смена сети/отключение отменяют результат предыдущего измерения.
- Успешный запрос подтверждает доступность этой цели в момент измерения,
  но не эквивалентность Hiddify и не долговременную устойчивость.

## A8. Локальный обход приложений и доменов

- Выбранные package names исключаются из VPN через addDisallowedApplication.
- Список локальный; QUERY_ALL_PACKAGES нужен для фоновых/системных приложений.
  Перечень приложений не отправляется на сервер.
- Отображаются установленные приложения текущего Android-пользователя с INTERNET;
  системные раскрываются переключателем. Family VPN и его собственный UID не выбираются.
- Пустой первоначальный список; сохранение только кнопкой Apply.
- Активный VPN: подтверждение краткого разрыва, проверка конфига, переподключение.
- Пользовательские исключения объединяются с exclude_package импортированного JSON
  в памяти. Рабочий исходный JSON и VpnProfile v1 не изменяются.
- Непустой include_package конфликтует с обходом; применение отклоняется до разрыва.
- Удалённые приложения пропускаются. Пакеты с общим UID исключаются совместно.
- Изменение маршрутизации включается в незакрытый networking gate.

Доменные исключения (Android 0.1.0.6):

- Вкладки «Приложения» / «Домены», локальный ввод домена или HTTP(S)-ссылки.
  Внешнего поиска/каталога нет; домены не отправляются порталу.
- Нормализация регистра, пути, параметров, порта, завершающей точки и IDN;
  IP, маски, некорректные имена и дубликаты не добавляются.
- Общий флажок поддоменов включён по умолчанию. Черновик переживает смену
  вкладки, языка, темы и recreation; приложения/домены/флажок записываются
  одной операцией только после Apply. Старые исключения приложений сохраняются.
- RuntimeConfig дополняет копию профиля: DNS hijack → sniff HTTP/TLS/QUIC →
  domain/domain_suffix → прежние маршруты. Новый direct outbound имеет
  уникальный тег; DNS servers/rules сохраняются, reverse_mapping включается.
- Суффикс учитывает границы DNS-меток: example.com не включает badexample.com.
  Исключения по разрешённым IP не создаются; CDN-домены добавляются вручную.
  При неопределённом домене действует обычный маршрут профиля.
- Непустой список требует DNS servers в импортированном профиле. Проверка
  Libbox.checkConfig проводится до сохранения настроек или замены профиля;
  несовместимый кандидат сохраняет прежний профиль и настройки.
  До появления профиля проверяется структура правил на нейтральной конфигурации;
  реальная конфигурация дополнительно проверяется при входе/импорте/подключении.
- Исключённое приложение целиком обходит VPN; доменные правила действуют
  для приложений, чей трафик поступает в туннель.

## A9. Update и уведомления

Источник: публичные GitHub Releases репозитория pavel-met-314/VPN.
Отбираются только недрафтовые стабильные Android-релизы, с tag android-vn.n.n.n,
корректным update.json и совместимой ARM64 APK. Максимальный version_code выше
установленного определяет обновление; строка версии не используется для сравнения.

- Ручная проверка немедленно; фоновая раз в сутки через JobScheduler/JobService.
- При открытии повторить проверку, если нет успешной проверки за последние 24 часа.
- Задание требует сеть, сохраняется после reboot; Android может отложить выполнение.
- Ошибка API/метаданных не означает, что установлена последняя версия.
- Уведомление одно на version_code; Android 13+ требует POST_NOTIFICATIONS.
- Отказ от уведомлений не блокирует ручной Update.
- Установка: явное действие пользователя → приватная загрузка APK → SHA-256,
  package/version/совместимость/сертификат → PackageInstaller → системное подтверждение.
- Для Android 8+ при необходимости разрешается установка из этого источника.
- Используется прежний release-ключ; downgrade/чужой пакет/другая подпись запрещены.
- APK передаётся через installer session без публичного файлового provider.
- Debug может проверить список релизов, но не устанавливает release поверх debug.

## A10. Публичные release-метаданные v1

Asset: update.json, без секретов. Генерируется build-release.ps1 из подписанной APK.

```json
{
  "schema_version": 1,
  "application_id": "com.familyvpn.android",
  "version_name": "0.1.0.2",
  "version_code": 3,
  "min_sdk": 24,
  "abi": "arm64-v8a",
  "apk_asset": "FamilyVPN-0.1.0.2-arm64.apk",
  "sha256": "<64 lowercase hex characters>"
}
```

Числовые поля — целые JSON numbers. Метаданные, tag и APK должны согласовываться.
Начальные asset URLs принадлежат указанному репозиторию; HTTPS-редиректы допускаются
только на GitHub download hosts. Релиз без валидных метаданных не устанавливается.
Публикация требует APK, update.json, SHA256SUMS и соответствующих GPL-исходников.
Тестовые релизы остаются prerelease и не предлагаются механизмом Update.

## Диагностика клиента (0.1.0.7)

Авторизованные HTTPS endpoints incidents/recovery, schema_version 1,
server-derived username, ограниченные enum events, body ≤128 KiB,
TXT ≤64 KiB, 6 новых инцидентов на пользователя в час, retention 14 дней.
202 подтверждает durable SQLite acceptance, не получение Telegram.
Idempotency: (username, incident_id) + неизменный payload; конфликт — 409.
Авторизация диагностики не зависит от работоспособности Xray или billing.
Все отчётные времена — GMT+03:00. Токен бота остаётся на сервере.
Полный контракт: [docs/stages/12-client-diagnostics.md](docs/stages/12-client-diagnostics.md).


## Diagnostics schema 2 (0.1.0.8)

Existing authenticated HTTPS diagnostics POST accepts schema 1 and 2. Version 2
adds launch (AUTOMATIC/MANUAL), failed_rounds (3/0), diagnostic_state (COMPLETE,
PARTIAL, INTERRUPTED, RATE_LIMITED, BUSY), diagnostic_finished_at_ms, probes (max 24),
core_errors (max 80) and assessment. Manual reason may be UNKNOWN; no manual recovery.
Each probe contains time_ms, route (DIRECT/PROFILE), fixed target identifier,
phase (DNS/TCP/TLS/HTTPS), bounded code/duration_ms and cache_possible. Raw hosts,
IP addresses, log messages and secrets are not accepted. RUNNING is local only.
GET /portal/api/client/v1/diagnostics/incidents/{incident_id} returns only the
owner's retained server_context. Separate minute snapshots are correlated by
unverified client timestamps; imported server evidence is unrelated. Old reports,
leases, backoff and deduplication remain compatible. All rendered time is GMT+3.

## A11. Устойчивое обновление сессии и доставка отчётов (0.1.0.9)

Утверждено тимлидом 07.10.2026: предложение
`.context-state/proposals/client-session-009.md` и отдельно новый маршрут
`POST /portal/api/client/v1/sessions/refresh-safe`. Локальная реализация Android
и backend разрешена; деплой, телефон, реальная Telegram-отправка, коммит и
публикация требуют самостоятельного согласования. Версия APK 0.1.0.9,
versionCode 10, прежние applicationId/сертификат и ARM64 ядро.

### HTTP и серверная сессия

- Legacy `POST /sessions/refresh` сохраняет прежние поля и поведение, включая
  отзыв сессии при повторном предъявлении использованного refresh token.
- Новый `POST /sessions/refresh-safe` требует HTTPS и строгий JSON только с
  `refresh_token` и `refresh_request_id`. ID — 32 lowercase hex, полученные
  из CSPRNG; он не заменяет токен авторизации и не попадает в журналы.
- Успешный ответ содержит `access_token`, `refresh_token`, целочисленные
  `expires_in`, `refresh_expires_in` и точный echo `refresh_request_id`.
  Заголовок `Cache-Control: no-store` обязателен.
- Некорректное тело safe-запроса возвращает `422 INVALID_REFRESH_REQUEST`
  без исходных значений полей; размер тела ограничен 4 KiB. SQLite-инициализация
  и ротация выполняются вне основного asyncio event loop.
- Первый запрос выполняет одну атомарную ротацию. Повтор той же пары исходного
  token/ID возвращает ту же пару successor-токенов, пока successor остаётся
  текущим, сессия не отозвана и refresh не истёк. Повтор не выполняет вторую
  ротацию и не продлевает исходные сроки.
- Access TTL остаётся 15 минут, refresh TTL — 30 дней от успешной ротации.
  Safe-ответ возвращает оставшиеся сроки. При уже истёкшем access
  `expires_in=0`: Android фиксирует successor, затем получает новый access
  следующей самостоятельной ротацией.
- Использованный токен с другим ID либо через legacy endpoint сохраняет защиту
  от replay. Старый ID после следующей успешной ротации не предоставляет
  доступ. Logout и административный отзыв имеют приоритет над повтором.
- SQLite хранит хэши токенов/ID, случайный generation seed и сроки, без открытых
  токенов. Successor может воспроизводиться HMAC-SHA256 с разделением назначения
  ключей и существующим `session_secret`, без новых зависимостей. Смена этого
  секрета — отдельное эксплуатационное событие, не автоматическое восстановление
  сессии при несовпадении ключа.
- На старом backend новый маршрут возвращает 404/405. Android трактует это как
  временный `BACKEND_UPDATE_REQUIRED`, сохраняет pending и очередь, использует
  backoff. Legacy fallback запрещён: старый endpoint игнорирует неизвестные поля
  тела и не обеспечивает безопасный повтор. Ответ без правильного echo не
  считается успешно завершённой безопасной ротацией.

### Android и миграция

- Общий координатор сериализует refresh для отчётов/recovery, синхронизации,
  входа, выхода и фонового поддержания сессии. До запроса он атомарно сохраняет
  исходный refresh token и ID незавершённой операции в существующем зашифрованном
  AtomicFile. После сетевой ошибки, сбоя записи или process restart повторяется
  та же операция; successor фиксируется до отправки отчёта.
- Access token хранится только в памяти и переиспользуется до истечения.
  Таймаут, отсутствие сети и 5xx не требуют логина и не удаляют профиль;
  очередь повторяется после восстановления сети. Явный `AUTH_REQUIRED`
  останавливает автоматические попытки до повторной авторизации.
- Служебная попытка обновления выполняется при запуске и примерно раз в сутки
  через JobScheduler. Android может отложить её; бессрочная сессия не обещается.
  После истечения refresh либо отзыва повторный вход остаётся необходимым.
- Повторный вход той же учётной записи восстанавливает авторизацию независимо
  от загрузки нового VPN-профиля; сохранённый профиль и работающий туннель
  не заменяются только ради отправки отчёта. Для новых входов username хранится
  в зашифрованном SavedClient и проверяется вместе с точным portal origin.
- У сохранённой 0.1.0.8 нет username: при первом явном повторном входе нужен
  успешный `/profile` GET для сверки стабильного `profile_id`. При совпадении
  прежний профиль сохраняется; ошибка проверки не привязывает новую сессию
  к чужому сохранённому профилю/очереди. Смена аккаунта не меняет owner старых
  отчётов. Поведение явного `VPN_ACCESS_DENIED` при обычной синхронизации
  сохраняется, технический отказ авторизации с ним не смешивается.
- Миграция сохраняет настройки/профиль. Потерянный successor старого refresh
  без ID нельзя гарантированно восстановить: для такой legacy-сессии может
  понадобиться один повторный вход. Пароль не сохраняется и не отправляется
  фоновыми задачами.

### Минимальная приёмка

Потеря ответа после серверного commit; ошибка до получения сервером запроса;
process/backend restart; сбой локальной записи после ответа; истёкший access
при replay; истёкший refresh; реальный отзыв; неверный ID; отсутствие нового
endpoint; legacy API; конкурентные report/recovery/sync/logout; смена владельца;
сохранность профиля и настроек после миграции. Проверки используют временные
SQLite и собственный disposable Android debug-эмулятор. FakeBot не доказывает
реальную Telegram-доставку. APK/update.json/SHA256SUMS и подпись проверяются
перед передачей; соответствующие GPL-исходники — перед публикацией.

## A12. Основное и резервное подключения — ручной выбор

План утверждён тимлидом 08.10.2026. Работа идёт отдельными этапами.
Этап 1 фиксирует контракт и приёмку; этот раздел не подтверждает реализацию
или развёртывание. Визуальное оформление согласуется отдельно. Субагенты
не используются. Действия на VPS, коммит и публикация согласуются отдельно.
Порядок этапов: `docs/stages/13-manual-connections.md`.

### A12.1. Подключение, узел и клиент

- `connection_id`: `primary` или `reserve`; это вариант подключения, не VPS.
- `node_id`: логический узел. На первом этапе оба варианта относятся к `primary`.
  В будущем reserve может относиться к другому узлу без смены connection_id.
  Удалённый управляющий адаптер и глобальные квоты между VPS сейчас не реализуются.
- Основной inbound и его credentials сохраняются. Резерв: отдельный inbound
  VLESS/Reality TCP/Vision на 2443, отдельные Reality ключи/short ID и другой
  проверенный target/SNI. Конкретный target/SNI утверждается перед пилотом.
- Используется один существующий канонический клиент 3X-UI 3.3.1: прежние email
  и UUID, две связи client_inbounds. Создание копии клиента с отдельной квотой
  запрещено. Привязка выполняется штатными средствами 3X-UI, не ручным SQL.
- Источник персональных привязок: PortalUser.client_email -> clients ->
  client_inbounds. Пользователь не передаёт email/UUID/inbound через API.
- Каталог конфигурации описывает роли connection_id, node_id и inbound_remark;
  на первом этапе address/db_path берутся из существующей локальной конфигурации.
  Отсутствие нового каталога означает только primary; существующий пользовательский
  inbound_remark override сохраняется. Credentials читаются из 3X-UI.
- extra_nodes не является персональным каталогом. Непустой legacy extra_nodes
  требует отдельной проверки сопоставления до включения управляемого набора.
- Общими остаются IP, VPS, Xray и часть сетевого пути. Резерв не считается
  защитой от падения всего VPS или доказанным решением блокировки оператором.

### A12.2. Общая политика доступа и трафика

Для этой функции правило ниже уточняет A1 и проверку профиля: requires_payment
означает платный режим, а не немедленный запрет выдачи профиля. Доступ зависит
от общего состояния клиента, срока и квоты. Это правило применяется одинаково
к Android, порталу, QR, импорту и обеим подпискам.

- Источники: billing_policy — режим оплаты; clients — канонические enable,
  expiry_time и total_gb; client_traffics — общий локальный up/down по email.
  У paid клиента срок должен быть известен и положителен; отсутствие такого
  срока не считается оплаченной бессрочной подпиской и не разрешает доступ.
- Общий enable=False, истёкший срок или исчерпанная конечная квота запрещают
  оба варианта. Ошибка чтения даёт временную ошибку, не подтверждённый отзыв.
  Отключение одного inbound влияет на его доступность, не на общий enable.
- Продление вычисляет max(now, current_expiry) + payment.days один раз.
  Для бессрочного current_expiry=0 базой является now. Обе привязки получают
  одну дату, не два последовательных продления.
- «Требовать оплату» выставляет общий expiry=now и paid режим. Подтверждение
  оплаты продлевает срок один раз и сохраняет paid режим, как в разделе 8.1.
  Повтор Idempotency-Key или одной заявки не продлевает срок повторно.
- set_free снимает expiry и paid режим, но не восстанавливает enable=False
  автоматически и не снимает исчерпанную квоту. Восстановление после отключения
  должно быть явным административным действием, а не побочным эффектом смены режима.
- XuiAdmin атомарно синхронизирует канонический клиент, общий traffic state
  и expiry/enable клиента в settings всех его связанных локальных inbound.
  Параметры Reality, UUID и limitIp не изменяются.
- Применение к runtime проверяется отдельно от SQLite commit. Неуспешное
  применение или финализация другой SQLite фиксируются как partial failure;
  повтор восстанавливает рассчитанное состояние без нового добавления дней.
- Cron и уведомления работают по аккаунту, не по числу подключений.
- used_bytes = client_traffics.up + down, один раз по email. Счётчик общий
  для локальных inbound; его нельзя суммировать повторно через client_inbounds.
  При одновременных соединениях расход входит в одну квоту.
- Текущие total_gb и правила сброса сохраняются; новая квота не назначается.
  Переключение, импорт и добавление привязки не обнуляют историю или трафик.
  Продление срока не является сбросом квоты.
- Для аккаунта показывается общий расход; inbound totals — расход всех клиентов
  данного inbound. Точные per-user/per-connection bytes не выводятся из общего
  счётчика и не обещаются. Нативный предел имеет задержку штатного учёта 3X-UI.

### A12.3. VpnProfileSet v1 и совместимость HTTP

Новый `GET /portal/api/client/v1/profiles`: тот же access token, HTTPS и
Cache-Control: no-store. Не выбирает соединение на телефоне.

```text
schema_version: 1
profile_set_id: string
default_connection_id: "primary"
connections: [
  {
    connection_id: "primary" | "reserve",
    display_name: string,
    node_id: string,
    status: "available" | "disabled" | "unavailable",
    profile: VpnProfile v1 | null
  }
]
```

- profile_set_id равен существующему primary.profile_id: непрозрачный стабильный
  ID аккаунта. Primary profile_id остаётся прежним; reserve profile_id отдельный
  и стабильный. profile.server_id равен node_id, на первом этапе `primary` у обоих.
- connections содержит primary и, если настроен, reserve, в этом порядке,
  без дубликатов. available означает наличие корректной разрешённой конфигурации,
  не результат сетевого health-check. Только available содержит profile.
- disabled — явное отключение/снятие привязки; cached profile нельзя запускать.
  unavailable — временно нельзя прочитать/построить конфигурацию; cached profile
  сохраняется. Известное, но снятое подключение возвращается disabled, не исчезает
  молча. При аварийно неполном каталоге cached reserve не превращается в primary.
- Исправный вариант не скрывается из-за временной ошибки второго. Если ни одного
  варианта нельзя выдать из-за временного сбоя, ответ 503 PROFILE_UNAVAILABLE.
  Общий запрет аккаунта — 403 VPN_ACCESS_DENIED; ошибка токена — 401 AUTH_REQUIRED.
- Существующий GET /profile сохраняет VpnProfile v1 только для primary. Он не
  подменяет основное резервом. Сессии и safe refresh из A11 не меняются.
- Новый Android при 404/405 на /profiles пробует GET /profile и получает набор
  из одного primary. Fallback касается только GET профиля, не refresh-safe.
  При 5xx/сети не заменяет сохранённый набор пустым или одноэлементным.

### A12.4. Выдача на портале и во внешние клиенты

- Портал показывает импорт/QR каждого разрешённого подключения. Существующий
  /portal/qr.png без параметра означает primary; connection_id=reserve выбирает
  QR резерва. Неизвестный ID — 404, общий запрет — 403, временный сбой — 503.
- Старые подписочные URL и токены остаются. Hiddify получает обе персональные
  ссылки; Clash — ручную select группу. В управляемом наборе нет AUTO/url-test,
  fallback групп или таймерного переключения. Обходы маршрутизации сохраняются.
- Имена существующего основного прокси сохраняются для совместимости внешних
  клиентов. Отдельные названия основного/резерва для UI не меняют их идентичность.
- Сайт не меняет выбранное или активное подключение Android. Настройки выбора
  внешних клиентов принадлежат соответствующим клиентам.

### A12.5. Android: состояние, миграция и переподключение

- В encrypted AtomicFile добавляются набор и selected_connection_id. Старый
  SavedClient.profile остаётся primary для совместимости. Ключ Keystore,
  refresh token, pending refresh ID, username и auth flags сохраняются.
  Старое состояние без новых полей означает набор из primary и выбор primary.
- Выбранное подключение сохраняется по аккаунту; активное хранится отдельно
  как снимок работающего runtime. Выбор сам по себе не переключает VPN.
- Явная команда запуска/переподключения берёт снимок выбранного профиля и текущих
  bypass настроек, валидирует Libbox config до остановки старого соединения,
  затем последовательно останавливает и запускает VPN. Повторные команды
  сериализуются; UI не ждёт сетевого lock.
- Если конфигурацию подготовить нельзя, работающий VPN сохраняется. Если запуск
  ядра не удался, VPN остановлен с ошибкой, выбор сохраняется. Если ядро работает,
  но HTTPS не проходит, остаёмся на выбранном варианте и показываем ошибку.
  Автоматический возврат или выбор другого подключения запрещён.
- Синхронизация каталога не переподключает текущий runtime сама. Недоступность
  API позволяет запуск cached profile; явное disabled/общий запрет — нет.
  Повторный вход, добавление профиля и сброс настроек для переключения не нужны.
- Владелец очереди диагностики = portal origin + profile_set_id, тот же owner,
  что раньше portal origin + primary.profile_id. Выбор reserve не меняет owner.
  Аккаунт другого пользователя не получает старую очередь.
- IncidentV2 принимает необязательный connection_id с enum primary/reserve;
  отсутствие у legacy означает primary. server_id остаётся узлом. Для imported
  поля managed connection нет. Новое поле выдаётся только после обновления backend,
  который сейчас строго запрещает неизвестные поля. Старые schema 1/2 сохраняются.
- Диагностика фиксирует фактически активный снимок при создании события, а не
  последующий выбор UI. Смена runtime прерывает старое наблюдение восстановления.
  Серверные замеры различают 443/2443; ни локальный TCP, ни профильный запрос
  с обходом не считаются доказательством успешного Reality-соединения.
- Произвольный локальный import остаётся прежним и не получает управляемый резерв.

### A12.6. Обязательная приёмка и эксплуатационные границы

Проверяются один клиент/две привязки; одна дата продления; отказ обоих при
expiry/disable/квоте; отсутствие удвоения общего счётчика; отсутствие reset при
привязке/переключении; concurrent/idempotent payment и partial failure.
Для API: изоляция аккаунтов, legacy GET /profile, частичная недоступность,
старый backend, неизменные подписочные URL и только ручной Clash select.
Для Android: миграция без потери pending/настроек/очереди; process restart;
разные selected/active; повторные команды; неверная конфигурация; отказ ядра;
таймаут резерва без автоматического возврата; owner isolation и imported profile.

Перед пилотом отдельно утверждаются target/SNI, тестовый клиент, пакет VPS
операций и окно обслуживания. Новый backup кода/config/обеих SQLite обязателен
перед соответствующим изменением. Старые backups не удаляются. Откат сначала
отключает резерв/его выдачу, сохраняет основное и новые оплаты/трафик; полный
restore БД поверх новых данных требует отдельного решения. Firewall, привязки,
runtime apply/restart и deploy выполняются только по отдельному разрешению.
Панель остаётся localhost; limitIp и версии Xray/3X-UI не меняются.

### A12.7. Локальные интерфейсы этапа 2

- AppConfig.connections — необязательный tuple ManagedConnection с
  connection_id, node_id и inbound_remark. Пустой каталог означает legacy primary;
  текущая реализация допускает только локальный node_id=primary.
- ConnectionService.access возвращает общий AccountAccess; отсутствие достоверного
  traffic state — ошибка чтения. ConnectionService.states возвращает независимые
  состояния available/disabled/unavailable для настроенных ролей без credentials.
- ExtendResult дополняется enable=True по умолчанию, сохраняя совместимость
  существующих трёх аргументов. XuiApplyError.result содержит уже записанный срок
  и enable после успешного SQLite commit, если runtime apply не подтверждён.
- TelegramStore.fail_admin_action получает необязательный result_json для снимка
  частично выполненной операции. Такой снимок не является успешным результатом
  AdminActionResult; повтор failed action возвращает сохранённый код ошибки.
- Эти интерфейсы пока не меняют HTTP API или Android; интеграция — этапы 3 и 4.

### A12.8. Локальная интеграция этапа 3

Реализованы GET /profiles, общий доступ для API/портала/QR/подписок и manual
Clash select. Действующие подписочные URL, primary profile_id и имя основного
Clash прокси сохранены. QR без connection_id означает primary. Резервный
Clash прокси именуется vpn-<client_email>-reserve независимо от доступности primary.
Состояния и credentials персональные; доступный вариант не скрывается из-за
ошибки второго. Снятие всех client_inbounds у существующего canonical client
даёт disabled, не временную ошибку. Ошибка общего состояния даёт 503.

IncidentV2 принимает необязательный connection_id; null/отсутствие не добавляются
в canonical payload старого отчёта при повторной доставке. Imported/unknown
не получают managed connection_id. Серверная история содержит connection_id и
port у проверок inbound; отчёт получает общие проверки и проверки своей роли.
connection_history_status=NO_HISTORY означает отсутствие соответствующих замеров,
даже если общая история VPS есть. Старые Reality :443 проверки относятся к primary.

Статус реализации локальный; deploy и проверки внешних клиентов ещё не выполнены.
Android переключение — отдельный этап 4, VPS-пилот — отдельно утверждаемый этап 5.

### A12.9. Локальная реализация Android этапа 4

Утверждён UI: строка выбора, отдельная кнопка «Переподключить» и активный вариант.
SavedClient дополнен profileSet, selectedConnectionId=primary и accessDenied=false;
encrypted AtomicFile/Keystore остаются прежними. Локальный cached_profile хранится
отдельно от server status/profile; он не является полем HTTP VpnProfileSet.
Снятая роль и общий запрет не используют кеш. Отсутствие reserve в legacy или
неполном ответе не означает отзыв известного кеша; он сохраняется как unavailable.

ConnectionSnapshot фиксирует source/config, owner, connectionId, serverId,
displayName и уникальный runtimeId. RuntimeId не отправляется серверу.
ACTION_RECONNECT применяет выбранный снимок; ACTION_APPLY_SETTINGS применяет
настройки к активному снимку. Оба проходят Libbox.checkConfig до cleanup.
При failure старта после cleanup автоматический fallback не выполняется.

Ротация токена обновляет token/pending в свежем SavedClient под storage lock,
сохраняя выбор и каталог, изменённые во время запроса. Повторный login того же
аккаунта при временном сбое каталога восстанавливает сессию с прежним кешем;
при VPN_ACCESS_DENIED восстанавливается сессия диагностики с accessDenied=true.
Сессия доставки не является разрешением запуска VPN.

Диагностика использует снимок фактически работавшего runtime. Старое наблюдение
закрывается с observation_interrupted при смене runtime. Поддержка connection_id
считается известной после успешного /profiles; при legacy fallback поле не
отправляется. Cached reserve на legacy backend помечается server_id=unknown,
чтобы не получить ложную корреляцию с основным портом. Owner очереди остаётся
portal + profile_set_id; выбор reserve его не меняет.

Реализация и QA локальные. Новый релиз с переключением, deploy и реальные inbounds ещё
не подготовлены к публикации; этап 5 требует отдельного согласования операций.

### A12.10. Поэтапное подключение общего quota ledger

Эти правила уточняют A12.2/A12.7 только для явно выбранного ledger режима.
Legacy режим сохраняет native up+down и прежний лимит. Наличие quota.db или
записи аккаунта само по себе режим не включает. Обе локальные роли аккаунта
используют один режим; production миграция требует отдельного утверждения.

- Ledger used_bytes = legacy_base + delta_bytes одного аккаунта. Native
  up/down не прибавляются и не подменяются общим ledger расходом.
  AccountAccess.quota содержит отдельный QuotaView; traffic остаётся native
  для срока, online и диагностики. Account идентифицируется username;
  соответствие username/email проверяется при будущей миграции.
- Оплата, продление и переключение не снимают quota/manual latch. Native
  enable и expiry остаются дополнительными ограничениями; платный режим
  требует положительного срока. Сам read view ничего не включает/отключает.
- Ошибка чтения, отсутствующая ledger запись и apply_pending без известного
  запрета дают временную 503 PROFILE_UNAVAILABLE, без fallback к native,
  401/403, удаления профиля или отзыва сессии. ConnectionService.access
  поднимает AccountStateUnavailable (LookupError), а не возвращает denial.
- Известный запрет даёт общий 403 VPN_ACCESS_DENIED и сохраняется при pending.
  Для конечной квоты возраст valid_at >15000 ms является stale запретом;
  неуспешный опрос не обновляет valid_at. Безлимит limit=0 только из-за
  возраста наблюдения не запрещается. Degraded история видна в QuotaView,
  сама по себе доступ не запрещает и не объявляется полной.
- Внутренний приоритет причин: disabled/manual, quota, expiry, billing, stale.
  Отображение в AccountAccess.reason: disabled, quota_exhausted, expired,
  unpaid, accounting_stale соответственно. Нового HTTP enum не вводится.
- 403 ограничивает выдачу конфигурации; он не подтверждает завершение уже
  открытых VPN сессий. Один stale не разрешает общий restart Xray.
- VpnProfile/VpnProfileSet v1, IDs, session refresh и сохранённый выбор
  неизменны. Нового endpoint статистики в этом пакете нет.

Локально QuotaService внедряется явно в ConnectionService; production callers
без внедрения остаются legacy. Это не production активация. Перед ней нужны
worker, сверка runtime, guard всех enable путей, единое отображение расхода
и отдельное утверждение установки. Административные операции пока не
обеспечивают ledger guard; включать ledger для семьи на этом этапе нельзя.

### A12.11. Локальный журнал административных target

QuotaCommands — локальная подготовка команд, без подключения к production
callers, XuiAdmin, оплате, cron или VPS. Использует явно переданную существующую
quota.db в mode=rw; отсутствующая/повреждённая БД не заменяется новой.
Создаёт только таблицу commands. Подготовка BEGIN IMMEDIATE читает ledger
и сохраняет target одной транзакцией, не меняя counters/blocks/intents.

- Действия: extend, require_payment, set_free, disable. Extend может содержать
  payment_request_id; claim/finalize заявки здесь не выполняются.
- Retry identity содержит account=username, доверенный email mapping, action,
  days, payment_request_id. Один command_id с другим payload отклоняется.
  Исходное состояние и время сохраняются только при первой подготовке;
  повтор возвращает тот же target без нового расчёта срока.
- Один prepared command на аккаунт. Следующая команда отклоняется как busy,
  пока будущий executor не выполнит сверку и завершение. Автоматического
  снятия busy по таймауту и API подтверждения в этом пакете нет.
- Extend expiry=max(now,current_expiry)+days*86400000, paid=True; дни 1..36500.
  Quota/manual/stale, pending, native depleted или исходный native disable
  запрещают target enable. Неизвестную причину disable нельзя угадывать.
  Сам target не очищает billing/expiry; это задача будущего executor после
  проверки применения. Оплаченный срок можно подготовить с enable=False.
- Require_payment expiry=now-1000 при now>=1000, paid=True, enable=False.
  Set_free expiry=0, paid=False, сохраняет отключение; disable сохраняет
  срок/paid, enable=False. Ни одна подготовка не снимает quota/manual latch.
- Статус prepared не подтверждает доступ или runtime. Перепроверка текущего
  периода/revision/причин и сериализация observations/enable обязательны
  перед будущим исполнением. Native panel остаётся независимым writer.

Журнал хранит исходные expiry/enable/paid, период/revision, время и target;
credentials в нём нет. Реальный restart, новая политика privileged access,
executor, миграция callers и production активация требуют отдельных этапов.

### A12.12. Локальный executor и абсолютный target

Этот пакет продолжает A12.11 локально. Production callers, оплата, cron,
конфигурация и VPS не подключены; runtime/policy adapters пока тестовые.

- Журнал commands schema v2 мигрируется одной транзакцией, сохраняя IDs,
  payload и prepared target. Неизвестная версия отклоняется. Prepared target
  неизменяем; execution target хранится отдельно. Состояния: prepared,
  applying, awaiting_runtime, awaiting_policy, confirmed, blocked.
  Только confirmed освобождает account для новой команды. Replay завершённой
  команды сохраняется; blocked сохраняет busy до отдельной ручной сверки.
- Общий WorkerGate использует системный lock без TTL/PID эвристик. Один gate
  обязателен для executor, journal и quota store, включая observation,
  tick/reason/reconcile/prepare. Lock удерживается на исполнение, SQLite
  транзакции не удерживаются на runtime/policy вызовы. Гарантия относится
  только к сотрудничающим project writers; внешняя панель не участвует.
- Подготовка исполняемой команды сохраняет доверенный source fingerprint
  из XuiAdmin.capture_target_state. Старые команды без него сохраняются,
  но исполнение blocked/SOURCE_FINGERPRINT_REQUIRED до отдельной сверки.
  Новое состояние не принимается молча как исходное. Fingerprint содержит
  digest состава привязок, UUID, настроек и транспортных параметров; secrets
  в журнал и ответы не выводятся. До применения проверяются срок/enable
  canonical, traffic и всех связанных локальных inbound.
- Период проверяется заново. Изменение revision от опроса допустимо;
  новые причины/finite stale/pending/native depletion только уменьшают enable.
  Execution target никогда не повышает prepared enable. Runtime generation
  change, drift или unknown не дают подтверждения доступа.
- XuiAdmin.apply_absolute_target использует compare-and-apply в одной
  x-ui транзакции, без расчёта days/restart. Drift откатывает запись;
  depletion при enable требует нового durable выключенного target.
  Счётчики, UUID, Reality и limitIp не меняются. Durable applying и допустимый
  execution target сохраняются до внешней записи; retry сверяет их и
  не прибавляет дни после crash между x-ui commit и записью результата.
- RuntimeVerifier должен подтвердить конкретный fingerprint/expiry/enable
  и непустой актуальный generation; is-active сам по себе недостаточен.
  Перед confirmed proof повторяется после policy, generation должен совпасть,
  SQLite состояние и свежесть проверяются снова. Ошибка оставляет pending.
- PolicyFinalizer обязан идемпотентно проверить/применить paid и заявку
  конкретного command_id/payment_request_id. Его verified proof проверяется
  executor, но реальный TelegramStore adapter ещё отсутствует. Тестовый proof
  не является production подтверждением оплаты.
- Pending команд входит в общий apply_pending snapshot. Executor исключает
  только собственную сверяемую команду; intents/прочие pending не исключаются.
  Confirmed target с enable=False не разрешает VPN. Quota/manual и старые
  billing/expiry/intent автоматически не очищаются.

Worker service, collector, production runtime verifier/policy finalizer,
подключение админских callers и любые серверные restart требуют следующих
отдельно согласованных этапов. Этот локальный пакет не запускает службы.

### A12.13. Локальная SQLite финализация policy и payment

Продолжает A12.11/A12.12 без подключения рабочих callers/VPS.
QuotaPolicyFinalizer использует настоящий TelegramStore; runtime verifier
в локальных интеграционных тестах остаётся подставным, не production proof.

- В отличие от обычного extend (paid=True), отдельный approve_payment
  сохраняет source paid и требует payment_request_id. Extend с заявкой
  не создаёт новую команду: требуется approve_payment. Старые extend команды
  с заявкой остаются читаемыми/replay, но финализатор их не принимает.
  Срок для обоих продлений вычисляется один раз по прежней формуле.
- actor_id входит в immutable retry identity. Он передаётся доверенным
  entry adapter после авторизации администратора; finalizer не является
  публичным endpoint или самостоятельной авторизацией. Старый retry payload
  без actor_id совместим с actor_id=None, но без доверенного actor оплату
  финализировать нельзя. Actor не угадывается и не дописывается в старый target.
- Adapter проверяет доверенный username/email/actor mapping, состояние
  awaiting_policy и точное совпадение prepared команды с журналом.
  Execution expiry/paid должны совпасть с prepared, enable может только
  уменьшаться. Применённое состояние должно совпасть с сохранённым execution.
- TelegramStore.finalize_quota_policy делает BEGIN IMMEDIATE: проверяет
  исходный paid, заявку processing и владельца actor; записывает paid,
  approved заявку и quota_policy_receipts одной транзакцией.
  Receipt связывает command_id и полный immutable prepared payload;
  payment_request_id уникален между receipts. Без commit нет verified=True.
- Claim заявки выполняет будущий entry adapter до изменения VPN;
  finalizer не захватывает pending заявку задним числом. Чужая/отклонённая/
  уже approved другой командой заявка не принимается.
- Повтор receipt возвращает тот же финансовый proof только при совпадении
  payload и текущего policy/payment состояния. Поздняя ручная правка
  считается drift, не перезаписывается и не игнорируется. При отсутствии
  receipt совпадение paid с target вместо ожидаемого source также не
  считается доказательством применения именно этой команды.
- Receipt использует prepared target, не изменяемый safety execution enable:
  последующее выключение по quota/manual/stale не создаёт новую оплату.
  Quota/manual/billing/expiry blocks и intents не очищаются автоматически.
- Crash до policy commit не оставляет частичной оплаты. Crash после него,
  но до quota confirmed сверяется по receipt; дни не добавляются повторно.
  Ошибка SQLite/конфликт оставляют awaiting_policy и busy для retry/ручного
  разбора, без автоматического подтверждения или восстановления доступа.

Административные HTTP/Telegram пути и cron пока сохраняют legacy режим.
Их маршрутизация, recovery и настоящий RuntimeVerifier — отдельные этапы.
Локальный confirmed с fake runtime не подтверждает работу VPN на VPS.

### A12.14. Read-only inventory перед проектом RuntimeVerifier

scripts/13s-runtime-audit.py подготовлен локально, на VPS ещё не запускался.
Он не является RuntimeVerifier и никогда не возвращает verified=True.

- Требует явно заданные доверенные PID, абсолютный binary и config path.
  Читает boot_id/PID/start_ticks и сравнивает inode/device exe с указанным
  binary. Проверяет generation до, вокруг CLI команд и после сбора.
  Наблюдённое изменение не скрывается последующим совпадением generation.
- Новые CLI процессы запускаются только как binary version и binary api
  --help. API RPC, run/restart/update/systemctl и запись конфигурации запрещены.
  PID работающего ядра не останавливается; timeout/overflow завершают только
  запущенный вспомогательный CLI процесс (на Linux его отдельную группу).
- Чтение config ограничено 4 MiB, вывод CLI — 128 KiB, каждый вызов — 4 s
  плюс ограниченное завершение/сбор pipe. Config duplicate keys и неверная
  структура отклоняются. API должен быть единственным числовым loopback
  inbound с корректным портом; наружный/неоднозначный API не используется.
- JSON schema_version=1 содержит inventory_complete, generation_stable,
  evidence_time_ms, xray_version, panel_version=null, read_cli_commands,
  безопасные counts/flags и unavailable_reasons. UUID/email/config/private
  keys/командная строка/сырой CLI вывод/исключения/пути не выводятся.
- read_cli_commands содержит лишь точные известные имена, замеченные в help.
  Это не проверка RPC, его семантики или доступности активных клиентов.
  active_users_rpc_support остаётся unknown. Panel version не проверяется
  через произвольные команды панели или pilot cookies.
- inventory_complete означает успешный сбор предусмотренных сведений,
  не пригодность для подтверждения runtime. ACTIVE_STATE_NOT_VERIFIED и
  PANEL_VERSION_NOT_AUDITED остаются явными ограничениями даже при полном
  inventory. Данные файла не объявляются загруженной конфигурацией процесса.
- Ошибка аргументов, доступа, timeout, output cap или generation дают
  санитарную ошибку без обхода прав. Ни collector, ни privileged helper,
  ни открытие firewall, ни production активация не входят в этот пакет.

Запуск/копирование на VPS согласовать отдельно с конкретными путями и правами.
По результату выбрать способ настоящего proof; пока RuntimeVerifier unavailable.

### A12.15. Локальная проверка runtime membership

Quota RuntimeVerifier получает явно внедрённые generation/policy readers и
read API adapter. Production resolver, CLI parser и запуск на VPS в этот
пакет не входят. Adapter обязан ограничивать время/вывод транспорта и
возвращать полный список inbound users; ошибки/усечённые ответы не являются
доказательством отсутствия клиента. Verifier дополнительно проверяет общий
monotonic deadline и максимальное число записей.

- Доверенные роли содержат inbound ID, точный tag, email, UUID и состояние
  inbound. Неоднозначные/неполные роли, duplicate tags/users, wrong UUID или
  account type дают verified=False без сохранения текста исключений.
  Нормализованный account type — vless; реальную CLI schema ещё подтвердить.
- Policy fingerprint/expiry/enable сверяются с applied до и после RPC.
  Generation reader обязан связывать boot_id/PID/start_ticks/exe identity;
  разные значения до/после означают unknown. Источники не угадываются.
- При enable=True клиент присутствует в каждой включённой роли. Выключенный
  inbound допускается как inactive; при enable=False клиент отсутствует во
  всех ролях. Отсутствующий tag включённого inbound не считается proof.
- Внутренний proof schema_version=2 содержит policy, generation, checked_at,
  полный roles_checked, new_connections_state_verified=True и
  existing_sessions_terminated=False. UUID/email/tag в proof не попадают.
- Executor требует явно заданные expected_roles, schema 2, полный набор ролей,
  совпадение policy и свежесть до 5000 ms без будущего timestamp. После policy
  требует повторный proof того же generation и повторяет проверку свежести
  после последних чтений. Старый единый expiry/enable proof отклоняется.
- Confirmed подтверждает policy и состояние допуска новых соединений;
  завершение прежних сессий не подтверждается. Unknown сохраняет pending/busy,
  blocks/intents не снимаются. Публичные HTTP схемы и legacy callers неизменны.

Локальные тесты используют синтетические read API readers, включая интеграцию
с настоящими временными SQLite и QuotaPolicyFinalizer. Рабочие права, resolver,
CLI transport/parser, enforcement и запуск служб согласуются отдельно.

### A12.16. Подготовка реальных read adapters

scripts/13v-runtime-shape.py — отдельный read-only probe, не runtime proof.
Получает явные PID/binary/config, проверяет generation вокруг RPC и допускает
только lsi (tags only) и полный inbounduser без email фильтра на единственном
числовом loopback API. Требует один VLESS inbound с configured clients;
не выбирает произвольный inbound при неоднозначности. Конфигурация до 4 MiB,
вывод каждого CLI до 128 KiB, вызов до 4 s, общий deadline 12 s; cleanup
вспомогательных процессов ограничен отдельно. Рабочий Xray не останавливает.

Результат verified=False содержит только allowlisted field names, JSON types,
counts, flags сравнения клиентов и распознавания account type. Неизвестные
имена полей/значения, UUID/email/tags, raw CLI, config и текст exceptions не
публикуются. Проверка пустого списка отдельно остаётся ограничением, пока
не наблюдалась; ошибка CLI никогда не означает пустой список клиентов.
Generated config не объявляется загруженным runtime или role mapping.

XuiAdmin.capture_runtime_snapshot читает policy/fingerprint и все bindings
в одной read-only SQLite transaction существующей БД (mode=ro). Возвращаемые
bindings являются внутренними чувствительными данными; не предназначены
для логов, HTTP или proof. Метод не угадывает tags и не меняет legacy writers.

Production CLI parser, role resolver и подключение adapters пока отсутствуют.
Их реализация продолжается после отдельно согласованного server probe.

Продолжение A12.16: по фактическому read RPC подтверждён account
_TypedMessage_=xray.proxy.vless.Account. XrayReadApi нормализует только этот
тип с id string; optional flow string допустим. Требует root inbounds array
с tag string и root users array с email/account. Unknown fields/types,
duplicate JSON/tags/emails, cap/timeout/nonzero exit — unknown. Пустой {}
не считается пустым списком. Транспорт допускает лишь lsi/inbounduser,
без shell/email-filter/reset; endpoint numeric loopback. LinuxReader связывает
boot/PID/ticks с exe device/inode и сверяет binary. RuntimePolicyReader
получает явные доверенные role/id/remark/tag и account/email; проверяет полный
набор локальных bindings в одном read-only snapshot. Теги не угадываются.
Права, рабочий mapping и подключение к production callers ещё не установлены.

### A12.17. Локальная композиция сборщика и административного входа

QuotaCollector выполняет один poll под тем же WorkerGate, что commands/store.
Один account/email → один uplink/downlink counter независимо от roles.
StatsReader вызывает только statsquery с reset=false на проверенном loopback;
bounded output/deadline, exact prefix, две обязательные directions, int64,
unknown/duplicate/partial counters отвергаются. Generation до/после различается
или API недоступен — rejected observation, valid_at не обновляется. Native
counter и quota latch не сбрасываются. Daemon/cutover/enforcement ещё не включены.

QuotaEntry — внутренний доверенный вход, требует configured admin actor и
явное migrated account/email/remark mapping. Claim payment до prepare/runtime,
не забирает чужую/закрытую заявку. Existing command сверяет immutable identity
и продолжает executor; срок не вычисляет снова. Ошибка до durable prepare
освобождает только новый собственный claim. Потерянный ответ после commit
не освобождает claim и требует replay журналируемой команды. Public callers
ещё legacy; включать новый read режим без маршрутизации всех writers нельзя.

### A12.18. Локальное применение runtime и административная маршрутизация

Verifier выдаёт RUNTIME_STATE_NOT_APPLIED только после стабильных policy и
generation readings при известном несовпадении membership. Wrong UUID/type,
schema/transport ошибки остаются unknown. Executor может вызвать explicitly
injected RuntimeApply лишь в awaiting_runtime для такого результата.
RuntimeApply проверяет journal/target/generation/freshness и сохраняет marker
до действия. Повтор command/target не вызывает действие повторно даже после
потерянного ответа. Crash между marker и действием оставляет ручную сверку;
никаких слепых повторных общих restart. Независимый verifier остаётся обязателен.
Marker/action return не доказывают прекращение старых сессий и не снимают intents.
Привилегированный helper не установлен.

Optional AdminService quota routing работает только для explicit migrated
accounts. Require/free/extend/approve не используют legacy enable/payment
writers. Полный confirmed command обязателен для completed admin result.
Processing retry проверяет quota journal, financial receipt не создаётся снова.
Ledger used отображается отдельно от native up/down. Прежние TelegramStore
busy/recovery defaults сохраняются; специальные allow_processing/recover_failed
используются лишь новым доверенным маршрутом после проверки идентичности.
Production composition портал/бот/cron пока не включена.

### A12.19. user02 shadow composition

Отдельный shadow worker не меняет рабочие профили/доступ и не является
production quota authority. Его private config допускает только user02,
current-vps и фиксированные пути binary/DB/directory. Штатный x-ui читается
read-only; primary runtime не перезапускается. Bootstrap сохраняет native L
и raw R одного стабильного generation, начисляет только последующие delta,
помечает legacy_partial; restart не пересоздаёт baseline.

Новый unit работает с root /proc read privileges и ограниченным filesystem/
loopback доступом; все code/config paths root owned. Installer проверяет
строгий архив manifest/SHA, создаёт только отсутствующие paths, не извлекает
произвольные tar paths. Enable допускается после трёх свежих samples; failure
останавливает и выключает лишь новый shadow service, сохраняя evidence.
Рабочая активация и полноценное enforcement ещё не выполнены.

### A12.20. Read-only ledger и выборочный пилот

QuotaSnapshotReader открывает только существующую SQLite через mode=ro,
query_only и единую read transaction. Не создаёт БД/таблицы, не запускает
migration или запись событий. Snapshot использует ту же выборку, что writer;
отсутствующий account/period/schema и read error остаются unknown, без native
fallback. Даже при параллельной WAL записи все поля относятся к одной версии.

ConnectionService принимает optional explicit quota_accounts: только выбранные
логины используют injected quota_service; остальные сохраняют legacy policy.
Выбранный аккаунт при unknown ledger получает прежнюю временную 503 и не
переводится на legacy. Без quota_accounts прежняя explicit injection применяется
ко всем аккаунтам. Список нельзя задать без quota_service. Production factories
пока не включены; shadow ledger не становится authority от этих локальных правок.

### A12.21. Ограниченное чтение core generation

Root-owned family-quota-generation принимает ноль аргументов, читает только
фиксированные x-ui MainPID, approved binary identity и /proc metadata.
Изолированный системный Python не импортирует portal code. Generation содержит
boot UUID/PID/starttime/dev/inode; неоднозначность и изменение starttime
дают unavailable. Отдельная sudoers запись допускает только этот helper с
пустыми аргументами. Она не даёт запуска Python/произвольных команд от root.

PrivilegedGenerationReader применяет bounded transport и строгую schema,
не раскрывает raw ошибки. Installer проверяет SHA/visudo и вызов от family-portal,
создаёт только новые helper/rule. Working VPN/config/DB не меняются.

### A12.22. Production composition: worker, транспорт и intents

11.10.2026 тимлид утвердил следующий локальный этап, отдельный UID worker
и проект restart-пути для termination. Этот раздел фиксирует архитектуру;
реализация, установка, cutover и runtime capabilities им не подтверждаются.
Архитектор не пишет production-код и не запускает субагентов.
Подробный пакет реализации: docs/stages/13y-worker-composition.md.

#### Владение и границы доступа

- Worker работает от отдельного непривилегированного family-quota, из
  root-owned immutable code directory; только он пишет production quota.db,
  inbox, command journal, checkpoints и intents. Портал не создаёт writer
  objects, не мигрирует ledger и не вызывает локальный QuotaEntry.submit.
- family-portal получает только существующий read snapshot и командный
  Unix socket. Путь/список migrated accounts и account/email/role mapping
  задаёт root-owned конфигурация; наличие shadow.db не активирует authority.
  Производственный ledger не открывает и не переименовывает shadow.db.
- Отдельный UID защищает ledger, но SQLite не предоставляет ACL по строкам
  x-ui.db/bot.db. До завершения legacy миграции их writers остаются
  доверенными project callers. Для migrated accounts они обязаны маршрутизировать
  policy/access writes в worker; запрещён fallback при его недоступности.
  Legacy x-ui mutations и restart также используют один project gate.
  Панель 3X-UI остаётся внешним writer: её drift обнаруживается, не затирается.
- Общий lock имеет один заранее созданный inode/path и права для участвующих
  процессов. Lock не удаляют/не заменяют для снятия busy. Root-owned parent
  directory предотвращает подмену lock и socket. Command socket создаётся
  systemd socket unit и передаётся worker как inherited listener; worker
  не получает право создавать/unlink entries в этом каталоге. SQLite transactions не
  удерживаются на RPC/restart. Runtime операции имеют отдельную сериализацию
  ограниченного broker; порядок locks указан в пакете реализации.

#### Командный вход и trusted principal

- Протокол AF_UNIX SOCK_STREAM: один uint32 big-endian length и строгий UTF-8
  JSON, schema_version=1; cap 16 KiB request/response, frame deadline 2 s.
  Duplicate keys, неизвестные поля, неверные типы и bool вместо int отвергаются.
  Нет TCP listener, shell, пользовательских filesystem paths или credentials.
- Peer credentials сверяются с разрешённым UID. Портал является доверенной
  границей HTTP/Telegram auth; socket ACL не аутентифицирует конечного человека.
  Worker повторно проверяет actor allowlist, account/action permissions и mapping.
  Компрометация доверенного portal process не покрывается этой границей.
- Operations: submit, get, snapshot. Immutable submit содержит command_id,
  account, action, principal(kind,subject), days и payment_request_id.
  Email/UUID/role/target/time берутся worker из доверенного состояния.
  Target вычисляется один раз при prepare, не на основании клиентского expiry.
- Principal kinds: telegram_admin, portal_admin, system. Telegram subject —
  проверенный положительный user.id; portal subject — прошедший cookie auth
  admin username; system subject — фиксированный billing_cron.
  Человеческие principals разрешаются root-owned allowlists. System может
  запросить только expiry reconciliation; срок/paid/enable определяется
  worker, system не подтверждает оплату и не получает полномочий админа.
  Telegram ID не угадывают и не подставляют для HTML/cron.
- HTML формы сохраняют один operation id на жест и защищены проверкой
  origin/CSRF. Бот использует стабильный ID update/callback + action/target;
  Mini App сохраняет прежний Idempotency-Key. Cron ключует действие по
  account + проверенному expiry + policy revision, без нового ID на retry.
- Inbox durable commit предшествует accepted. Replay того же ID с тем же
  immutable payload возвращает прежний статус; другой payload даёт conflict.
  При потере ответа клиент сохраняет ID и выполняет get/повтор submit;
  transport timeout не создаёт новую операцию и не означает failed/успех.
  Состояние accepted не завершает admin_actions и не обещает VPN-доступ.
- Prepared/execution states A12.12 сохраняются. Inbox accepted/preparing
  отделён от них: pending inbox также запрещает подтверждение нового доступа.
  При crash между claim и prepare worker сверяет durable inbox и claim owner;
  финансовый target не пересчитывает после durable prepare.
- Новые записи содержат typed principal. Старый actor_id не переписывается:
  он интерпретируется как telegram_admin при доверенном allowlist mapping.
  Полный старый receipt payload и hash сохраняются для replay; неизвестного
  actor не повышают до admin. Approve_payment по-прежнему только для реального
  Telegram admin и сохраняет source paid. HTML approval сейчас не добавляется.

#### Intent, runtime action и proof

- Новые intent states: pending, applying, awaiting_new_connections,
  awaiting_termination, done, superseded, blocked. Миграция сохраняет все
  старые intent IDs, причины/периоды и pending. Старый snapshot применяет
  новый shared pending predicate: все states кроме done/superseded pending.
  Наличие нераспознаваемой схемы даёт unknown, не allowed.
- Worker перечитывает period/reasons/native policy/fingerprint перед действием.
  Revision от нового poll сама по себе не отменяет intent. Intent никогда не
  включает клиента. Изменившийся период/удалённая причина требуют durable
  supersession с обоснованием, не исполнения старого выключения.
  Нельзя supersede уже начатый termination без сверки его action receipt.
- XuiAdmin остаётся единственным project DB-write adapter. Safety disable
  сохраняет expiry/paid/counters/credentials и получает отдельный durable
  абсолютный target. Financial command и safety action не отождествляются.
  Disable reason фиксируется вместе с intent; неизвестный enable=False
  не превращается автоматически в billing/expiry disable.
- New-connections proof schema 2 из A12.15 остаётся прежним. Command confirmed
  подтверждает financial/policy target; intent done дополнительно требует
  proof соответствующего действия. Confirmed command с незавершённым intent
  не даёт read allowed и не означает завершение старых sessions.
- Termination proof имеет отдельную schema: action identity, target hash,
  покрытые intent IDs/roles, old/new generation, checked_at и факт прекращения
  старого Xray process identity. PID повторного использования проверяется
  по boot/starttime/exe. Дополнительно нужны стабильный disabled membership
  и policy proof для всех ролей. Успех restart, marker, TCP listener или
  отсутствие пользователя по RPC по отдельности proof не заменяют.
- Общий restart допускается в проекте для disable_and_terminate с причинами
  quota/manual/billing/expiry, при enable=False и отдельно утверждённом VPS
  пакете. Он прерывает также прочие семейные сессии. Несколько уже сохранённых
  disable intents могут покрываться одним restart batch; список/targets
  замораживаются до действия, пришедший позже intent не получает чужой proof.
- Для stale разрешён только disable_new: адресное runtime removal, без общего
  restart и без объявления termination. Поддержка/схема mutating RPC должна
  быть доказана на изолированном Linux-стенде установленной версии и затем
  согласованным synthetic VPS probe. До этого adapter unavailable и finite
  production activation закрыта. Пустой {} read RPC также остаётся unknown.
- Восстановление после billing/expiry/stale — отдельная reconcile_access
  команда с durable причиной прошлого disable, fresh observation, актуальным
  сроком/paid, отсутствием quota/manual/native depletion и settled intents.
  Снимается только подтверждённая устранимая причина. Новый enable target
  сохраняется и проверяется независимо от оплаченного срока. Unknown/drift
  оставляют deny/unknown; автоматического включения после первого poll нет.
  Manual/quota recovery/reset/изменение лимита этим контрактом не разрешаются.

#### Привилегии, остановка worker и recovery

- Root broker использует только отдельный root-owned stdlib код, фиксированные
  paths/service/binary и bounded socket operations; не импортирует writable
  portal code, не исполняет клиентские argv и не пишет x-ui.db.
  Worker не работает от root и не получает произвольный sudo/systemctl.
- Runtime disable и восстановление stale включают прочитанные broker
  authoritative fences в общий access snapshot. Недоступный/несверенный
  broker status для migrated account даёт unknown, если нет known denial;
  старый ledger allowed не перекрывает independently установленный fence.
- Broker хранит собственный durable action journal до restart. Worker marker
  дополняется broker receipt: после crash/потери ответа сначала get/reconcile.
  Разрыв между reservation и side effect не разрешает второй restart.
  Успешный ответ не является proof; неизвестность требует ручной сверки.
- Broker сериализует runtime actions и независимую проверку finite freshness.
  Только полное стабильное observation может обновить lease; command activity,
  PID/heartbeat и попытка RPC valid_at не обновляют. К valid_at+15000 ms новые
  подключения finite account должны быть запрещены без общего restart, даже
  при смерти или зависании worker. Утверждено тимлидом: блокировку начинать
  заранее, сохраняя строгие 15 секунд. Guard lease_expiring допускает ранний
  запрет; запас учитывает полный обход, lock, завершение команд и scheduling.
  Deadline допущенного runtime action ограничивается началом guard, включая
  ожидание lock; command/replay не продлевают этот срок. Ранняя блокировка
  снимается только по reconciled proof нового полного свежего observation,
  native disabled policy и отсутствующих runtime memberships; publish сам
  fence не снимает. Безлимит только по stale/lease_expiring не блокируется.
  Broker пишет свою stale action/receipt, worker позже импортирует их
  идемпотентно в quota ledger; broker не становится вторым quota.db writer.
- Worker не может обходить broker для runtime enable. Пока stale fence broker
  не снят по reconciled proof, enable отвергается независимо от позднего
  callback worker. При потере broker/capabilities recovery не даёт enable;
  устойчивость к совместному отказу контроллеров не объявляется гарантированной.
- У broker нет зависимости от worker gate при аварийном stale; worker,
  удерживающий gate, не может заблокировать независимый runtime fence.
  Возможный x-ui DB enable в это время не считается runtime разрешением.
  Смена поколения и внешняя панель требуют повторного наблюдения/сверки fence.
- При socket broker используется NoNewPrivileges=true для worker. Вызывать
  sudo-generation из такого unit запрещено: установленный generation helper
  вызывается broker напрямую фиксированной командой либо его чтение повторно
  используется из root-owned code. Старое разрешение family-portal не расширяется
  автоматически. Конкретные units/ACL устанавливаются отдельным VPS пакетом.

Public client profile/session schemas и HTTP 403/503 семантика A12.10
сохраняются. Legacy аккаунты не мигрируются от добавления transport; read flag
для user02 включается только после routing всех его writers, settled intents,
stable L/R boundary и отдельного cutover. Shadow PASS этого не разрешает.

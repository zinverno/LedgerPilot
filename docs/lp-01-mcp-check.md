# LP-01. Проверка MCP ЮKassa

5 декабря 2026 года новая сессия Codex в T3 получила от сервера `yookassa` схемы девяти инструментов. Ниже приведены имена аргументов верхнего уровня из этих схем.

| Метод | Обязательные аргументы | Необязательные аргументы |
|---|---|---|
| `get_payments` | — | `created_at_gte`, `created_at_lte`, `cursor`, `limit`, `payment_method`, `status` |
| `get_payment` | `id` | — |
| `get_invoice` | `id` | — |
| `get_refunds` | — | `created_at_gte`, `created_at_lte`, `cursor`, `limit`, `payment_id`, `status` |
| `get_refund` | `id` | — |
| `get_receipts` | — | `created_at_gte`, `created_at_lte`, `cursor`, `limit`, `payment_id`, `refund_id`, `status` |
| `create_payment` | `amount` | `description`, `gateway_id`, `payment_method_id`, `receipt`, `save_payment_method` |
| `create_invoice` | `amount`, `cart`, `expires_at` | `description`, `gateway_id`, `receipt` |
| `create_refund` | `amount`, `payment_id` | `description`, `receipt` |

## Запросы к серверу

| Вызванный метод | Переданные аргументы | Результат |
|---|---|---|
| `get_payments` | `{"limit":1}` | `{"items":[]}` |
| `get_refunds` | `{"limit":1}` | `{"items":[]}` |
| `get_receipts` | `{"limit":1}` | `{"items":[]}` |

Все три вызова завершились успешно. Сервер не вернул идентификаторов объектов или курсоров продолжения. Для поштучного чтения платежа, возврата или счёта требуется существующий идентификатор соответствующего типа. Эти методы и операции создания не вызывались.

В схемах ответов трёх списочных методов отсутствует идентификатор магазина. Проверка подтверждает доступ на чтение через настроенное подключение. Номер магазина известен со слов владельца.

## Python-клиент LedgerPilot

5 декабря 2026 года CLI приложения самостоятельно выполнил MCP initialize, tools/list и три чтения по HTTPS. Секрет поступил из системной связки ключей в окружение дочернего процесса. Приложение использовало собственный экземпляр Python MCP SDK без посредничества Codex. Все три списка оказались пустыми. Полные объявления девяти инструментов, включая вложенные поля, описания и обязательность параметров, сохранены в [снимке tools/list](schemas/yookassa.json). При повторном запросе содержимое совпало. Проверены все 18 входных и выходных JSON Schema. SHA-256 файла — `9f951f0568849395643a7fb5cccc387ae68268010f89222907ec4acf389489b8`.

Запущенный Uvicorn вернул HTTP 200 для `/`, CSS, JavaScript и `/health`. Версия SQLite-схемы в ответе — 1. Вызов `/integrations/yookassa/status` из этого экземпляра прошёл до провайдера и вернул HTTP 200 с `{"status":"ok","tools":9}`. Для запуска использовалась временная пустая база.

## RouterAI

Публичный `GET https://routerai.ru/api/v1/models` из приложения вернул HTTP 200 и 627 моделей. Для `https://routerai.ru/api/v1/mcp` SDK получил HTTP 401 при инициализации без учётных данных. Успешный доступ к каталогу REST не подтверждает доступ к MCP или балансу аккаунта. Информация об авторизации — в [документации RouterAI](https://routerai.ru/docs/guides/mcp/overview).

Платные методы RouterAI не вызывались. Расход LP-01 — 0 ₽. Баланс аккаунта не запрашивался.

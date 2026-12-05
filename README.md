# LedgerPilot

Локальная платформа финансового управления для цифрового бизнеса и AI-SaaS. LP-01 закладывает основу трёх направлений — Payment Integrity, AI Economics и Benchmark Engine. Проект участвует в треке № 2 «Интегратор» MCP-хакатона ЮKassa.

Платёжная консоль LP-02 доступна по адресу `/payments`. [Проверка магазина, платёжный API, сверка и восстановление](docs/lp-02.md).

Экран расследований LP-03 доступен по адресу `/integrity`. [Сверка и действия оператора](docs/lp-03.md) · [Результаты пилота](docs/lp-03-report.md).

AI Economics доступен по адресу `/economics`. [Учёт, маршрутизация и пополнение](docs/lp-04.md) · [Результаты LP-04](docs/lp-04-report.md).

## Запуск

Из корня репозитория, с Python 3.12+, SQLite 3.37+ и uv:

```sh
uv sync --locked
uv run --locked uvicorn ledgerpilot.web.app:create_app --factory --host 127.0.0.1 --port 8000
```

Откройте <http://127.0.0.1:8000/>. Приложение само создаст базу с пустой схемой в `var/ledgerpilot.sqlite3`. Адрес `/health` проверяет SQLite и версию схемы. Готовая база даёт HTTP 200, недоступная или несовместимая — HTTP 503. Внешние провайдеры не требуются для запуска. Стартовая страница открывается в светлой теме, кнопку тёмной темы можно переключить с клавиатуры.

## Подключения

Приложение использует Python MCP SDK и Streamable HTTP. Настройки читаются из окружения процесса или локального `.env`, затем из системной связки ключей. Имена приведены в [.env.example](.env.example). Передавайте секреты из системной связки ключей или секрет-хранилища. Не передавайте их в аргументах CLI. `LEDGERPILOT_DB` задаёт путь базы.

| Сервис | Учётные данные | Доступ в приложении |
|---|---|---|
| ЮKassa MCP хакатона | `YOOKASSA_MCP_TOKEN` | Инициализация, все страницы `tools/list` и три чтения с `limit=1` |
| RouterAI REST | Для публичного каталога ключ необязателен. Для авторизации используется `ROUTERAI_API_KEY` | Каталог и тарифы. В разрешённом пилоте LP-03 — чат с выбором функций и учётом стоимости |
| RouterAI MCP | `ROUTERAI_MCP_TOKEN` или обычный ключ `ROUTERAI_API_KEY` с доступом на чтение | Схемы, баланс, модели с тарифами и выписка с MCP-токеном |

```sh
uv run --locked python -m ledgerpilot.integrations yookassa
uv run --locked python -m ledgerpilot.integrations routerai-rest
uv run --locked python -m ledgerpilot.integrations routerai-mcp
uv run --locked python -m ledgerpilot.integrations routerai-account
```

Для обновления снимка добавьте `--schemas docs/schemas/yookassa.json` или `--schemas docs/schemas/routerai.json` к соответствующей MCP-команде. Снимок записывается только после успешной проверки. Код возврата 0 означает успех. CLI выводит имена инструментов и агрегаты, ошибка даёт ненулевой код. В работающем FastAPI `GET /integrations/yookassa/status` делает те же реальные чтения и возвращает только статус и число инструментов. Публичный запуск и пользовательская авторизация находятся за рамками локального этапа.

## Проверки и проектные соглашения

```sh
uv run --locked pytest -q
```

Тесты работают на временных SQLite-базах без внешних запросов и ключей. [Отчёт LP-01 и список файлов](docs/lp-01-report.md) · [Устройство и финансовые инварианты](docs/foundation.md) · [Результаты живых проверок](docs/lp-01-mcp-check.md) · [Фактические схемы ЮKassa](docs/schemas/yookassa.json) · [Правила для следующих этапов](AGENTS.md).

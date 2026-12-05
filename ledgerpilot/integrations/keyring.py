"""Доступ к пользовательской системной связке Secret Service, без вывода секретов."""

import json
import os
import subprocess
from pathlib import Path

from pydantic import SecretStr

from ledgerpilot.config import PROJECT_BOOK, Settings

ROUTER_KEYS = {"routerai_mcp_token", "routerai_api_key"}
YOO_ENDPOINT = "https://mcp.yookassa.ru/hackathon"


def _secret_tool(args, value=None):
    env = os.environ.copy()
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus")
    return subprocess.run(
        ["secret-tool", *args],
        input=value,
        capture_output=True,
        timeout=8,
        env=env,
        check=False,
    )


def store_router_key(name: str, source: Path):
    if name not in ROUTER_KEYS:
        raise ValueError("Неизвестный тип секрета")
    value = source.read_bytes().strip()
    if not value or any(chr(b).isspace() for b in value):
        raise ValueError("Некорректный формат секрета")
    attributes = ["service", "ledgerpilot", "credential", name]
    result = _secret_tool(["store", f"--label=LedgerPilot {name}", *attributes], value)
    if (
        result.returncode
        or _secret_tool(["lookup", *attributes]).stdout.strip() != value
    ):
        raise RuntimeError("Не удалось проверить сохранение в системной связке")


def application_settings() -> Settings:
    settings = Settings()
    if (
        settings.ledgerpilot_investigator_budget_db.resolve() != PROJECT_BOOK.resolve()
        or settings.ledgerpilot_db.resolve() == PROJECT_BOOK.resolve()
    ):
        raise ValueError(
            "Для приложения требуется единый отдельный журнал бюджета проекта"
        )
    for name in ("yookassa_mcp_token", "yookassa_api_key", *sorted(ROUTER_KEYS)):
        if getattr(settings, name).get_secret_value():
            continue
        yoo = name == "yookassa_mcp_token"
        attrs = (
            ["service", "t3-code-yookassa-mcp", "endpoint", YOO_ENDPOINT]
            if yoo
            else ["service", "ledgerpilot", "credential", name]
        )
        try:
            result = _secret_tool(["lookup", *attrs])
            if result.returncode or not result.stdout.strip():
                continue
            value = result.stdout.decode().strip()
            if yoo:
                value = json.loads(value)["Authorization"]
                if not value.startswith("Bearer "):
                    continue
                value = value.removeprefix("Bearer ")
            setattr(settings, name, SecretStr(value))
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError):
            continue
    return settings

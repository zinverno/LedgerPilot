"""Операторские сценарии LP-01. Модель для проверки подключений не требуется."""

from ledgerpilot.config import Settings
from ledgerpilot.integrations.providers import check_routerai_mcp, check_routerai_rest, check_yookassa


async def inspect_provider(provider: str, settings: Settings):
    if provider == "routerai-rest":
        return await check_routerai_rest(settings), None
    if provider == "yookassa":
        tools, counts = await check_yookassa(settings)
    elif provider == "routerai-mcp":
        tools, counts = await check_routerai_mcp(settings), {}
    else:
        raise ValueError("Неизвестный провайдер")
    return {"tools": sorted(t["name"] for t in tools), **counts}, tools

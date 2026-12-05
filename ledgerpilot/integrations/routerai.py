"""Явный allowlist трёх бесплатных чтений. Содержимое строк выписки не выводится."""

import asyncio
from datetime import UTC, datetime, timedelta

from .providers import ROUTERAI_MCP, _session, causes
from .yookassa import response_data


async def metadata(settings, name):
    args = {
        "get_balance": {},
        "list_models": {"limit": 10},
        "get_statement": {
            "limit": 10,
            "from": (datetime.now(UTC) - timedelta(days=7)).date().isoformat(),
        },
    }
    if name not in args:
        raise PermissionError("Разрешены только метаданные RouterAI")
    token = settings.routerai_mcp_token
    if not token.get_secret_value():
        raise ValueError("Нужен отдельный MCP-токен RouterAI")
    async with _session(ROUTERAI_MCP, token) as session:
        data = response_data(await session.call_tool(name, args[name]))
    if name == "get_balance":
        return {
            "balance_rub": data["balance_rub"],
            "usage_rub": (data.get("key") or {}).get("usage_rub"),
        }
    if name == "get_statement":
        return {
            "transactions_on_page": len(data.get("transactions") or []),
            "more_available": bool(data.get("next_cursor")),
            "period": data.get("period"),
            "period_spend_rub": (data.get("usage_summary") or {}).get("total_spent"),
        }
    models = data.get("models") or []
    rates = [
        {
            k: m[k]
            for k in ("id", "prompt_price_per_million", "completion_price_per_million")
        }
        for m in models
        if m.get("prompt_price_per_million") is not None
    ]
    return {"matched": data["matched"], "rates_rub_per_million": rates}


async def account(settings):
    result = {}
    for name in ("get_balance", "list_models", "get_statement"):
        try:
            async with asyncio.timeout(30):
                result[name] = await metadata(settings, name)
        except Exception as exc:
            result[name] = {"error": causes(exc)}
    return result

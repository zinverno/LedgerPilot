"""RouterAI discovery, explicit text-only routes and read-only billing lookups."""

import asyncio
from decimal import Decimal
from urllib.parse import urlparse

import httpx

from ledgerpilot.integrations.providers import ROUTERAI_MCP, _session, headers
from ledgerpilot.integrations.yookassa import response_data

BASE = "https://routerai.ru/api/v1"
TIERS = {
    "openai/gpt-4o-mini": "Economy",
    "openai/gpt-4.1-mini": "Balanced",
    "openai/gpt-4.1": "Premium",
}


async def free_get(http, url, **kwargs):
    for attempt in range(3):
        try:
            reply = await http.get(url, **kwargs)
            reply.raise_for_status()
            return reply.json(parse_float=Decimal)["data"]
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout):
            if attempt == 2:
                raise


async def generation_cost(http, gen, model):
    data = await free_get(http, BASE + "/generation", params={"id": gen})
    if data["id"] != gen or data["model"] != model:
        raise ValueError("Метаданные относятся к другой генерации")
    cost = Decimal(str(data["total_cost"]))
    if not cost.is_finite() or cost < 0:
        raise ValueError("Недопустимая стоимость генерации")
    return cost


def endpoint(data, model):
    arch = data["architecture"]
    if (
        data["id"] != model
        or "text" not in arch["input_modalities"]
        or "text" not in arch["output_modalities"]
    ):
        return None
    vendors = [e for e in data["endpoints"] if e["tag"] == "openai"]
    if len(vendors) != 1:
        return None
    e = vendors[0]
    p = e["pricing"]
    units = e["pricing_units"]
    if (
        e["status"] != 0
        or e.get("variable_pricings")
        or set(p) - {"prompt", "completion", "input_cache_read", "web_search"}
        or any(
            units.get(k) != ("request" if k == "web_search" else "token")
            or not Decimal(str(v)).is_finite()
            or Decimal(str(v)) < 0
            for k, v in p.items()
        )
    ):
        return None
    return {
        "model": model,
        "tier": TIERS[model],
        "provider": "openai",
        "context": e["context_length"],
        "max_input": e.get("max_prompt_tokens") or e["context_length"],
        "max_output": e.get("max_completion_tokens") or e["context_length"],
        "tools": "tools" in e["supported_parameters"],
        "prompt": str(
            max(Decimal(str(p["prompt"])), Decimal(str(p.get("input_cache_read", 0))))
        ),
        "completion": str(p["completion"]),
    }


class Router:
    def __init__(self, settings):
        self.settings = settings

    def http(self):
        return httpx.AsyncClient(
            headers=headers(self.settings.routerai_api_key),
            timeout=httpx.Timeout(35, connect=7),
        )

    async def mcp(self, name, args):
        if (
            name not in ("list_models", "get_balance", "get_top_up_link")
            or not self.settings.routerai_mcp_token.get_secret_value()
        ):
            raise PermissionError("Требуется доступ RouterAI MCP к чтению")
        async with asyncio.timeout(35):
            async with _session(ROUTERAI_MCP, self.settings.routerai_mcp_token) as c:
                return response_data(await c.call_tool(name, args))

    async def catalog(self):
        models = await self.mcp(
            "list_models",
            {
                "author": "openai",
                "query": "gpt-4",
                "input_modality": "text",
                "output_modality": "text",
                "limit": 100,
            },
        )
        known = {m["id"] for m in models["models"]}
        async with self.http() as h:
            public = {m["id"] for m in await free_get(h, BASE + "/models")}
            eligible = [m for m in TIERS if m in known & public]
            records = await asyncio.gather(
                *(free_get(h, BASE + "/models/" + m + "/endpoints") for m in eligible),
                return_exceptions=True,
            )
            return [
                r
                for m, d in zip(eligible, records, strict=True)
                if isinstance(d, dict) and (r := endpoint(d, m))
            ]

    async def balance(self):
        data = await self.mcp("get_balance", {})
        if (data.get("key") or {}).get("disabled"):
            raise PermissionError("Ключ отключён")
        return Decimal(str(data["balance_rub"]))

    async def top_up_link(self):
        data = await self.mcp("get_top_up_link", {})
        url = urlparse(data["url"])
        if (
            url.scheme != "https"
            or url.hostname != "routerai.ru"
            or url.username
            or url.password
        ):
            raise ValueError("Некорректная ссылка RouterAI")
        return data["url"]


async def spendable(http):
    credit = await free_get(http, BASE + "/credits")
    key = await free_get(http, BASE + "/key")
    if key["disabled"]:
        raise PermissionError("Ключ RouterAI отключён")
    balance = Decimal(str(credit["credits"]))
    if key["limit_remaining"] is not None:
        balance = min(balance, Decimal(str(key["limit_remaining"])))
    if not balance.is_finite():
        raise ValueError("Баланс RouterAI недоступен")
    return int(max(Decimal(0), balance) * 10**9)

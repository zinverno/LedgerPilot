"""One fixed text model and one priced endpoint. No retries of paid POST requests."""

import json
from decimal import Decimal
from time import monotonic
from uuid import uuid4

import httpx

from ledgerpilot.ai_economics import finish, reserve
from ledgerpilot.integrations.providers import headers
from ledgerpilot.ledger.db import migrate, transaction

MODEL = "openai/gpt-4o-mini"
BASE = "https://routerai.ru/api/v1"
MAX_OUTPUT = 640
# Full 128k context at the admission rates plus bounded output fits in 3 RUB.
CALL_RESERVE = "3"
STAGE_NANORUB = 100_000_000_000


def cost_nanorub(value):
    cost = Decimal(str(value))
    if not cost.is_finite() or cost < 0 or cost > 3:
        raise ValueError("Стоимость вне резерва")
    # Round upwards only for budget accounting; keep the exact provider value as well.
    return int((cost * 10**9).to_integral_value(rounding="ROUND_CEILING"))


class RouterModel:
    name = MODEL

    def __init__(self, settings):
        self.settings = settings
        self.budget = settings.ledgerpilot_investigator_budget_db

    def require_approval(self):
        if (
            not self.settings.ledgerpilot_lp03_approved
            or not self.settings.routerai_api_key.get_secret_value()
        ):
            raise PermissionError(
                "Не настроено операторское разрешение на бюджет LP-03"
            )

    async def preflight(self):
        self.require_approval()
        async with httpx.AsyncClient(
            timeout=10, transport=httpx.AsyncHTTPTransport(retries=2)
        ) as http:
            await self.verify_prices(http)
        migrate(self.budget)
        with transaction(self.budget) as db:
            db.execute(
                "INSERT INTO shops VALUES ('lp03','RouterAI LP-03',0) ON CONFLICT DO NOTHING"
            )
            db.execute(
                "INSERT INTO budgets VALUES ('lp03',?) ON CONFLICT DO NOTHING",
                (STAGE_NANORUB,),
            )
            if (
                db.execute(
                    "SELECT limit_nanorub FROM budgets WHERE shop_id='lp03'"
                ).fetchone()[0]
                != STAGE_NANORUB
            ):
                raise ValueError("Неверный предел LP-03")

    async def verify_prices(self, http):
        r = await http.get(f"{BASE}/models/{MODEL}/endpoints")
        r.raise_for_status()
        data = r.json(parse_float=Decimal)["data"]
        endpoints = [e for e in data["endpoints"] if e["tag"] == "openai"]
        if not endpoints:
            raise ValueError("Нет разрешённого маршрута")
        for e in endpoints:
            prices = e["pricing"]
            units = e["pricing_units"]
            if (
                e["status"] != 0
                or "tools" not in e["supported_parameters"]
                or not 0 < e["context_length"] <= 128000
                or e.get("variable_pricings")
                or set(prices) - {"prompt", "completion", "input_cache_read"}
                or any(
                    units[k] != "token" or Decimal(str(v)) < 0
                    for k, v in prices.items()
                )
                or Decimal(str(prices["prompt"])) > Decimal(".000020")
                or Decimal(str(prices.get("input_cache_read", 0))) > Decimal(".000020")
                or Decimal(str(prices["completion"])) > Decimal(".000080")
            ):
                raise ValueError("Маршрут или тариф не соответствует лимиту LP-03")

    async def complete(self, path, run, messages, tools):
        self.require_approval()
        payload = {
            "model": MODEL,
            "provider": {"only": ["openai"], "allow_fallbacks": False},
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "max_tokens": MAX_OUTPUT,
            "temperature": 0,
            "stream": False,
        }
        if len(json.dumps(payload, ensure_ascii=False).encode()) > 24000:
            raise ValueError("Контекст превышает лимит")
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(45, connect=7),
            headers=headers(self.settings.routerai_api_key),
        ) as http:
            # Warm the connection and enforce the current tariff before reserving or sending.
            for attempt in range(3):
                try:
                    await self.verify_prices(http)
                    break
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    if attempt == 2:
                        raise
            key = uuid4().hex
            reserve(self.budget, "lp03", key, CALL_RESERVE)
            with transaction(path) as db:
                call = db.execute(
                    """INSERT INTO model_calls(run_id,model,reserved_nanorub,status,budget_key)
                             VALUES (?,?,3000000000,'unknown',?)""",
                    (run, MODEL, key),
                ).lastrowid
            started = monotonic()
            gen = None
            try:
                r = await http.post(BASE + "/chat/completions", json=payload)
                r.raise_for_status()
                result = r.json(parse_float=Decimal)
                gen = result["id"]
                usage = result["usage"]
                cost = usage.get("cost")
                if cost is None:
                    lookup = await http.get(BASE + "/generation", params={"id": gen})
                    lookup.raise_for_status()
                    meta = lookup.json(parse_float=Decimal)["data"]
                    if meta["id"] != gen:
                        raise ValueError("Несовпадение ID генерации")
                    cost = meta["total_cost"]
                nano = cost_nanorub(cost)
                finish(
                    self.budget,
                    "lp03",
                    key,
                    actual_rubles=f"{nano // 10**9}.{nano % 10**9:09d}",
                )
                with transaction(path) as db:
                    db.execute(
                        """UPDATE model_calls SET generation_id=?,prompt_tokens=?,completion_tokens=?,cost_nanorub=?,
                       exact_cost_rub=?,latency_ms=?,status='billed' WHERE id=?""",
                        (
                            gen,
                            usage["prompt_tokens"],
                            usage["completion_tokens"],
                            nano,
                            str(cost),
                            round((monotonic() - started) * 1000),
                            call,
                        ),
                    )
                return result["choices"][0]["message"]
            except Exception:
                with transaction(path) as db:
                    db.execute(
                        "UPDATE model_calls SET generation_id=coalesce(generation_id,?),latency_ms=? WHERE id=?",
                        (gen, round((monotonic() - started) * 1000), call),
                    )
                # Unknown POST outcome keeps its reservation and is never automatically replayed.
                raise

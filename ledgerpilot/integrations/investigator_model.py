"""One fixed text model and one priced endpoint. No retries of paid POST requests."""

import hashlib
import json
from decimal import Decimal
from time import monotonic

import httpx

from ledgerpilot.ai_economics import book
from ledgerpilot.integrations.economics import generation_cost, spendable
from ledgerpilot.integrations.providers import headers
from ledgerpilot.integrations.yookassa import YooKassa
from ledgerpilot.ledger.db import connection, transaction

MODEL = "openai/gpt-4o-mini"
BASE = "https://routerai.ru/api/v1"
MAX_OUTPUT = 640
# Full 128k context at the admission rates plus bounded output fits in 3 RUB.
CALL_RESERVE = "3"
STAGE_NANORUB = 100_000_000_000


class RouterModel:
    name = MODEL

    def __init__(self, settings, gateway=None):
        self.gateway = gateway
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
        book.initialize(self.budget)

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
            provider = await spendable(http)
            with connection(path, readonly=True) as db:
                owner = db.execute(
                    """SELECT r.shop_id,o.customer_id,o.id AS order_id,c.kind,c.digest,r.revision FROM investigation_runs r JOIN integrity_cases c
                    ON (r.shop_id,r.case_id)=(c.shop_id,c.id) JOIN orders o ON (c.shop_id,c.order_id)=(o.shop_id,o.id)
                    WHERE r.id=?""",
                    (run,),
                ).fetchone()
            gateway = self.gateway or YooKassa(
                self.settings.model_copy(update={"ledgerpilot_db": path})
            )
            if not owner or gateway.shop != owner["shop_id"]:
                raise PermissionError("Не определён клиент расследования")
            key = hashlib.sha256(
                json.dumps([list(owner), payload], sort_keys=True).encode()
            ).hexdigest()
            with connection(self.budget, readonly=True) as db:
                prior = db.execute(
                    "SELECT * FROM econ_calls WHERE id=? AND stage='lp03'", (key,)
                ).fetchone()
            if prior:
                with connection(path, readonly=True) as db:
                    from ledgerpilot.payment_integrity.operations import bound

                    bound(db, gateway)
                if prior["state"] != "settled":
                    if not prior["gen"] or not prior["result"]:
                        raise ValueError("Исход запроса требует сверки")
                    exact = await generation_cost(http, prior["gen"], MODEL)
                    with transaction(self.budget) as db:
                        book.settle(db, key, exact)
                    with transaction(path) as db:
                        db.execute(
                            """UPDATE model_calls SET generation_id=?,prompt_tokens=?,completion_tokens=?,cost_nanorub=?,
                          exact_cost_rub=?,latency_ms=?,status='billed' WHERE budget_key=? AND status='unknown'""",
                            (
                                prior["gen"],
                                prior["input_tokens"],
                                prior["output_tokens"],
                                book.nano(exact),
                                str(exact),
                                prior["elapsed_ms"],
                                key,
                            ),
                        )
                return json.loads(prior["result"])
            with transaction(self.budget) as db:
                wallet = book.account(db, path, gateway, owner["customer_id"])
                reserve = book.nano(CALL_RESERVE)
                book.claim(
                    db,
                    stage="lp03",
                    key=key,
                    shop=gateway.shop,
                    customer=owner["customer_id"],
                    model=MODEL,
                    estimate=reserve,
                    provider=provider,
                    available=wallet["available"],
                    client_hold=reserve,
                    reason="AI Investigator",
                )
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
                elapsed = round((monotonic() - started) * 1000)
                with transaction(self.budget) as db:
                    db.execute(
                        "UPDATE econ_calls SET gen=?,state='metadata',valid=1,input_tokens=?,output_tokens=?,elapsed_ms=?,result=? WHERE id=?",
                        (
                            gen,
                            usage["prompt_tokens"],
                            usage["completion_tokens"],
                            elapsed,
                            json.dumps(result["choices"][0]["message"]),
                            key,
                        ),
                    )
                cost = await generation_cost(http, gen, MODEL)
                with transaction(self.budget) as db:
                    book.settle(db, key, cost)
                nano = book.nano(cost)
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
                with transaction(self.budget) as db:
                    db.execute(
                        "UPDATE econ_calls SET state='unknown' WHERE id=? AND state='sending'",
                        (key,),
                    )
                with transaction(path) as db:
                    db.execute(
                        "UPDATE model_calls SET generation_id=coalesce(generation_id,?),latency_ms=? WHERE id=?",
                        (gen, round((monotonic() - started) * 1000), call),
                    )
                # Unknown POST outcome keeps its reservation and is never automatically replayed.
                raise

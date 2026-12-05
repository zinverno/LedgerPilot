"""One research attempt per paid POST. Never bind a research cost to a client wallet."""

import json
from decimal import Decimal
from time import monotonic
from uuid import uuid4

from ledgerpilot.ai_economics import book
from ledgerpilot.benchmark.protocol import CONFIG
from ledgerpilot.config import PROJECT_BOOK
from ledgerpilot.integrations.economics import (
    BASE,
    endpoint,
    free_get,
    generation_cost,
    spendable,
)
from ledgerpilot.ledger.db import connection, transaction


class BudgetStop(ValueError):
    pass


class Uncertain(RuntimeError):
    pass


class ProviderUnavailable(RuntimeError):
    pass


def used(db, predicate, arg):
    return db.execute(
        f"""SELECT coalesce(sum(CASE WHEN c.state='settled' THEN r.cost_nanorub ELSE c.estimate END),0)
       FROM bench_attempts a JOIN econ_calls c ON c.id=a.id JOIN reservations r ON (r.shop_id,r.id)=(c.stage,c.id)
       JOIN bench_runs b ON b.id=a.run JOIN bench_series s ON s.id=b.series WHERE {predicate}=?""",
        (arg,),
    ).fetchone()[0]


def estimate(request, rate):
    upper = len(json.dumps(request, ensure_ascii=False).encode()) + 512
    limit = request["max_tokens"]
    if (
        upper > rate["max_input"]
        or upper + limit > rate["context"]
        or limit > rate["max_output"]
    ):
        raise BudgetStop("context_limit")
    return max(
        1,
        book.nano(
            upper * Decimal(rate["prompt"]) + limit * Decimal(rate["completion"])
        ),
    )


class Paid:
    def __init__(self, path, router, run, *, approved):
        if not approved or path.resolve() != PROJECT_BOOK.resolve():
            raise PermissionError(
                "Требуется подтверждение и канонический журнал проекта"
            )
        self.path, self.router, self.run = path, router, run
        self.error = None

    def investigator(self, choices):
        return Investigator(self, choices)

    async def generate(self, request, rate, *, escalation=False):
        if (
            request["model"] != rate["model"]
            or not rate["tools"]
            or request["provider"]["allow_fallbacks"]
        ):
            raise BudgetStop("route_contract")
        key = uuid4().hex
        async with self.router.http() as http:
            fresh = endpoint(
                await free_get(http, BASE + "/models/" + rate["model"] + "/endpoints"),
                rate["model"],
            )
            # The product route adds a local estimate and explanation to the endpoint.
            quoted_endpoint = {
                k: v
                for k, v in rate.items()
                if k not in ("estimate", "charge_cap", "input_bound", "reason")
            }
            if fresh != quoted_endpoint:
                raise BudgetStop("tariff_changed")
            room = await spendable(http)
            reserve = estimate(request, rate)
            with transaction(self.path) as db:
                row = db.execute(
                    """SELECT s.*,b.status FROM bench_series s JOIN bench_runs b ON s.id=b.series WHERE b.id=?""",
                    (self.run,),
                ).fetchone()
                if (
                    not row
                    or row["stop"]
                    or row["status"] != "RUNNING"
                    or row["phase"] not in ("pilot", "live")
                ):
                    raise BudgetStop("stopped_or_unapproved")
                if db.execute(
                    "SELECT 1 FROM econ_calls WHERE stage='lp07' AND state!='settled'"
                ).fetchone():
                    raise BudgetStop("prior_unresolved")
                if (
                    used(db, "s.id", row["id"]) + reserve > row["cap"]
                    or row["phase"] == "pilot"
                    and used(db, "s.phase", "pilot") + reserve
                    > book.nano(CONFIG["pilot_rubles"])
                ):
                    raise BudgetStop("series_or_pilot_limit")
                num = db.execute(
                    "SELECT count(*)+1 FROM bench_attempts WHERE run=?", (self.run,)
                ).fetchone()[0]
                try:
                    book.claim(
                        db,
                        stage="lp07",
                        key=key,
                        model=rate["model"],
                        estimate=reserve,
                        provider=room,
                        shop=None,
                        customer=None,
                        available=0,
                        reason="Research",
                        ordinal=num,
                    )
                except (ValueError, PermissionError) as exc:
                    raise BudgetStop("project_reservation_denied") from exc
                db.execute(
                    "INSERT INTO bench_attempts VALUES (?,?,?,?)",
                    (key, self.run, num, int(escalation)),
                )
            start = monotonic()
            try:
                reply = await http.post(BASE + "/chat/completions", json=request)
                reply.raise_for_status()
                result = reply.json()
                gen = result["id"]
                if not isinstance(gen, str) or not gen:
                    raise ValueError("generation_id")
                usage = result.get("usage") or {}
                with transaction(self.path) as db:
                    db.execute(
                        "UPDATE econ_calls SET gen=?,state='metadata',elapsed_ms=?,input_tokens=?,output_tokens=? WHERE id=?",
                        (
                            gen,
                            round(1000 * (monotonic() - start)),
                            usage.get("prompt_tokens"),
                            usage.get("completion_tokens"),
                            key,
                        ),
                    )
                cost = await generation_cost(http, gen, rate["model"])
                with transaction(self.path) as db:
                    book.settle(db, key, cost)
            except Exception:
                with transaction(self.path) as db:
                    db.execute(
                        "UPDATE econ_calls SET state='unknown',elapsed_ms=? WHERE id=? AND state='sending'",
                        (round(1000 * (monotonic() - start)), key),
                    )
                self.error = Uncertain("provider_cost_unconfirmed")
                raise self.error from None
            return result["choices"][0]["message"]


class Investigator:
    def __init__(self, paid, choices):
        self.paid, self.choices = paid, choices
        self.name = choices[0]["model"]
        self.round = 0
        self.index = 0

    async def preflight(self):
        pass

    async def complete(self, path, run, messages, tools):
        self.round += 1
        if self.round > CONFIG["investigator_rounds"]:
            raise ValueError("round_limit")
        # Escalate only after a rejected tool response, never from evaluator feedback.
        previous = self.index
        latest = next((m for m in reversed(messages) if m["role"] == "assistant"), None)
        if latest and any(
            m["role"] == "tool" and "error" in json.loads(m["content"])
            for m in messages[messages.index(latest) + 1 :]
        ):
            self.index = min(1, len(self.choices) - 1)
        route = self.choices[self.index]
        request = {
            "model": route["model"],
            "provider": {"only": ["openai"], "allow_fallbacks": False},
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0,
            "max_tokens": CONFIG["completion_tokens"],
            "stream": False,
        }
        try:
            return await self.paid.generate(
                request, route, escalation=self.index > previous
            )
        except Exception as exc:
            self.paid.error = exc
            raise


async def reconcile_costs(path, router):
    if path.resolve() != PROJECT_BOOK.resolve():
        raise PermissionError("Канонический журнал")
    with connection(path, readonly=True) as db:
        rows = db.execute(
            "SELECT id,gen,model FROM econ_calls WHERE stage='lp07' AND state='metadata' AND gen IS NOT NULL"
        ).fetchall()
    async with router.http() as http:
        for r in rows:
            cost = await generation_cost(http, r["gen"], r["model"])
            with transaction(path) as db:
                book.settle(db, r["id"], cost)
    return len(rows)

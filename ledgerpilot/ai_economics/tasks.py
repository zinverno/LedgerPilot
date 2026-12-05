import json
from time import monotonic
from uuid import uuid4

from ledgerpilot.ai_economics import book
from ledgerpilot.ai_economics.routing import TaskSpec, payload, routes, validate_result
from ledgerpilot.integrations.economics import (
    BASE,
    endpoint,
    free_get,
    generation_cost,
    spendable,
)
from ledgerpilot.ledger.db import connection, transaction
from ledgerpilot.payment_integrity.operations import bound


class Tasks:
    def __init__(self, settings, gateway, router):
        self.settings = settings
        self.db = settings.ledgerpilot_investigator_budget_db
        self.source = settings.ledgerpilot_db
        self.gateway = gateway
        self.router = router

    def initialize(self):
        with connection(self.source, readonly=True) as db:
            bound(db, self.gateway)
        book.initialize(self.db)

    def get(self, db, tid):
        with connection(self.source, readonly=True) as src:
            bound(src, self.gateway)
        return book.task(db, self.gateway.shop, tid)

    def create(self, customer, spec, tid):
        self.initialize()
        with transaction(self.db) as db:
            book.account(db, self.source, self.gateway, customer)
            db.execute(
                "INSERT INTO econ_tasks(id,shop,customer,spec) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                (tid, self.gateway.shop, customer, spec.model_dump_json()),
            )
            old = self.get(db, tid)
            if (
                old["customer"] != customer
                or TaskSpec.model_validate_json(old["spec"]) != spec
            ):
                raise ValueError("Ключ задачи уже занят")
        return tid

    async def quote(self, tid):
        with connection(self.db, readonly=True) as db:
            t = self.get(db, tid)
        spec = TaskSpec.model_validate_json(t["spec"])
        catalog = await self.router.catalog()
        with transaction(self.db) as db:
            t = self.get(db, tid)
            if t["state"] not in ("ready", "funding", "quoted", "escalate"):
                raise ValueError("Задача уже выполняется или завершена")
            wallet = book.account(db, self.source, self.gateway, t["customer"])
            total = book.project_totals(db)
            stage_room = db.execute(
                "SELECT limit_nanorub-used_nanorub FROM budget_usage WHERE shop_id='lp04'"
            ).fetchone()[0]
            spent = db.execute(
                "SELECT coalesce(sum(r.cost_nanorub),0) FROM econ_calls c JOIN reservations r ON (c.stage,c.id)=(r.shop_id,r.id) WHERE c.task=?",
                (tid,),
            ).fetchone()[0]
            prev = db.execute(
                "SELECT model FROM econ_calls WHERE task=? ORDER BY ordinal DESC LIMIT 1",
                (tid,),
            ).fetchone()
            if prev:
                from ledgerpilot.ai_economics.routing import RANK, TIERS

                catalog = [r for r in catalog if RANK[r["tier"]] > RANK[TIERS[prev[0]]]]
            choices = routes(
                spec,
                catalog,
                available=wallet["available"],
                project_room=min(stage_room, total["limit"] - total["used"]),
            )
            choices = [
                r for r in choices if r["estimate"] + spent <= book.nano(spec.cap_rub)
            ]
            if not choices:
                raise ValueError("Лимит задачи не допускает следующий маршрут")
            need = max(0, choices[0]["charge_cap"] - wallet["available"])
            db.execute(
                "UPDATE econ_tasks SET state=?,needed=?,last_quote=? WHERE id=?",
                ("funding" if need else "quoted", need, json.dumps(choices), tid),
            )
            from ledgerpilot.ai_economics.funding import propose

            propose(db, self.get(db, tid), "payment", wallet["available"])
            return {
                "routes": choices,
                "state": "funding" if need else "quoted",
                "needed": need,
            }

    async def run(self, tid):
        # Only a persisted, operator-selected quote can start (or resume) paid work.
        if (
            not self.settings.ledgerpilot_lp04_approved
            or not self.settings.routerai_api_key.get_secret_value()
        ):
            raise PermissionError("Требуется разрешение на бюджет этапа")
        with connection(self.db, readonly=True) as db:
            t = self.get(db, tid)
            if t["state"] != "quoted":
                return {"state": t["state"]}
            choices = json.loads(t["last_quote"])
        spec = TaskSpec.model_validate_json(t["spec"])
        for route in choices:
            async with self.router.http() as http:
                model = route["model"]
                fresh = endpoint(
                    await free_get(http, BASE + "/models/" + model + "/endpoints"),
                    model,
                )
                if not fresh or routes(spec, [fresh])[0] != route:
                    raise ValueError("Маршрут или тариф изменился. Обновите оценку")
                provider = await spendable(http)
                with transaction(self.db) as db:
                    current = self.get(db, tid)
                    if (
                        current["state"] not in ("quoted", "escalate")
                        or current["last_quote"] != t["last_quote"]
                    ):
                        return {"state": current["state"]}
                    old = db.execute(
                        """SELECT c.model,r.cost_nanorub FROM econ_calls c JOIN reservations r ON (c.stage,c.id)=(r.shop_id,r.id)
                                      WHERE c.task=? ORDER BY c.ordinal""",
                        (tid,),
                    ).fetchall()
                    if any(r["model"] == model for r in old) or len(old) >= 2:
                        return {"state": current["state"]}
                    if sum(r["cost_nanorub"] for r in old) + route[
                        "estimate"
                    ] > book.nano(spec.cap_rub):
                        db.execute(
                            "UPDATE econ_tasks SET state='cost_limit' WHERE id=?",
                            (tid,),
                        )
                        return {"state": "cost_limit"}
                    wallet = book.account(db, self.source, self.gateway, t["customer"])
                    needed = route["charge_cap"] - wallet["available"]
                    if needed > 0:
                        db.execute(
                            "UPDATE econ_tasks SET state='funding',needed=?,last_quote=? WHERE id=?",
                            (needed, json.dumps(choices[choices.index(route) :]), tid),
                        )
                        from ledgerpilot.ai_economics.funding import propose

                        propose(db, self.get(db, tid), "payment")
                        return {"state": "funding"}
                    key = uuid4().hex
                    book.claim(
                        db,
                        stage="lp04",
                        shop=t["shop"],
                        customer=t["customer"],
                        key=key,
                        tid=tid,
                        ordinal=len(old) + 1,
                        model=model,
                        estimate=route["estimate"],
                        client_hold=route["charge_cap"],
                        provider=provider,
                        available=wallet["available"],
                        reason=route["reason"],
                    )
                    db.execute(
                        "UPDATE econ_tasks SET state='sending' WHERE id=?", (tid,)
                    )
                start = monotonic()
                recovery_id = None
                try:
                    reply = await http.post(
                        BASE + "/chat/completions", json=payload(spec, model)
                    )
                    reply.raise_for_status()
                    recovery_id = reply.headers.get("x-generation-id")
                    result = reply.json()
                    gen = result["id"]
                    if not isinstance(gen, str) or not gen.strip():
                        raise ValueError("Отсутствует идентификатор генерации")
                    if recovery_id and recovery_id != gen:
                        recovery_id = None
                        raise ValueError("Конфликт идентификаторов генерации")
                    recovery_id = gen
                    message = (result.get("choices") or [{}])[0].get("message") or {}
                    valid = validate_result(spec, message)
                    usage = result.get("usage") or {}
                    # Store identity and quality together before another process can reconcile.
                    with transaction(self.db) as db:
                        db.execute(
                            """UPDATE econ_calls SET gen=?,state='metadata',elapsed_ms=?,result=?,valid=?,
                                    input_tokens=?,output_tokens=? WHERE id=?""",
                            (
                                gen,
                                round(1000 * (monotonic() - start)),
                                json.dumps(valid, ensure_ascii=False)
                                if valid
                                else None,
                                int(valid is not None),
                                usage.get("prompt_tokens"),
                                usage.get("completion_tokens"),
                                key,
                            ),
                        )
                        db.execute(
                            "UPDATE econ_tasks SET state='metadata' WHERE id=?", (tid,)
                        )
                    exact = await generation_cost(http, gen, model)
                    with transaction(self.db) as db:
                        book.settle(db, key, exact)
                except Exception:
                    with transaction(self.db) as db:
                        db.execute(
                            """UPDATE econ_calls SET state='unknown',
                               gen=CASE WHEN NOT EXISTS (SELECT 1 FROM econ_calls WHERE gen=?) THEN ? END,
                               elapsed_ms=? WHERE id=? AND state='sending'""",
                            (
                                recovery_id,
                                recovery_id,
                                round(1000 * (monotonic() - start)),
                                key,
                            ),
                        )
                        db.execute(
                            "UPDATE econ_tasks SET state='unknown' WHERE id=? AND state='sending'",
                            (tid,),
                        )
                    raise
            with connection(self.db, readonly=True) as db:
                state = self.get(db, tid)["state"]
            if state != "escalate":
                return {"state": state}
        with transaction(self.db) as db:
            db.execute(
                "UPDATE econ_tasks SET state='quality_failed' WHERE id=? AND state='escalate'",
                (tid,),
            )
            return {"state": self.get(db, tid)["state"]}

    async def recheck(self, tid):
        with connection(self.db, readonly=True) as db:
            t = self.get(db, tid)
            r = db.execute(
                "SELECT * FROM econ_calls WHERE task=? ORDER BY ordinal DESC LIMIT 1",
                (tid,),
            ).fetchone()
            if not r or r["state"] == "settled":
                return {"state": t["state"]}
            if not r["gen"]:
                return {"state": "unknown", "operator_review": True}
        async with self.router.http() as h:
            exact = await generation_cost(h, r["gen"], r["model"])
        with transaction(self.db) as db:
            book.settle(db, r["id"], exact)
            return {"state": self.get(db, tid)["state"]}

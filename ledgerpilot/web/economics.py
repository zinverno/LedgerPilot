import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from ledgerpilot.ai_economics import book, funding
from ledgerpilot.ai_economics.routing import TaskSpec
from ledgerpilot.ai_economics.tasks import Tasks
from ledgerpilot.integrations.economics import TIERS, Router
from ledgerpilot.ledger.db import connection, transaction
from ledgerpilot.payment_integrity.operations import bound


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NewTask(Body):
    customer: str
    id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    spec: TaskSpec


class Limits(Body):
    threshold_k: int
    single_k: int
    total_k: int
    autopay: bool
    source: str | None = None


class Method(Body):
    kind: Literal["payment", "invoice", "autopay"]


class Approval(Method):
    version: int
    amount_k: int
    email: str
    confirmed: bool


def display(value, places=9):
    number = Decimal(str(value))
    whole = f"{number:,.{places}f}".replace(",", " ").replace(".", ",")
    if places > 2:
        whole = whole.rstrip("0").rstrip(",")
    return whole


def install_economics(app, settings, gateway, templates):
    router = Router(settings)
    s = Tasks(settings, gateway, router)
    api = APIRouter(prefix="/api/economics")
    last = {}

    def allowed():
        with connection(s.source, readonly=True) as db:
            bound(db, gateway)

    @app.get("/economics")
    def page(request: Request, customer: str = "", selected: str = ""):
        s.initialize()
        with connection(s.source, readonly=True) as src:
            customers = [
                r[0]
                for r in src.execute(
                    "SELECT id FROM customers WHERE shop_id=? ORDER BY id",
                    (gateway.shop,),
                )
            ]
        customer = customer or (customers[0] if customers else "")
        with transaction(s.db) as db:
            total = book.project_totals(db)
            wallet = limits = None
            tasks = []
            calls = []
            proposals = []
            current = None
            quote = []
            spec = {}
            if customer:
                wallet = book.account(db, s.source, gateway, customer)
                limits = funding.settings_row(db, gateway.shop, customer)
                tasks = db.execute(
                    "SELECT * FROM econ_tasks WHERE shop=? AND customer=? ORDER BY rowid DESC",
                    (gateway.shop, customer),
                ).fetchall()
                current = (
                    s.get(db, selected) if selected else (tasks[0] if tasks else None)
                )
                if current and current["customer"] != customer:
                    raise KeyError("Другой клиент")
                if current:
                    spec = json.loads(current["spec"])
                    quote = json.loads(current["last_quote"] or "[]")
                    proposals = [
                        dict(r)
                        for r in db.execute(
                            "SELECT * FROM econ_funding WHERE task=? AND state NOT IN ('stale','canceled') ORDER BY rowid DESC",
                            (current["id"],),
                        )
                    ]
                    with connection(s.source, readonly=True) as src:
                        for f in proposals:
                            op = src.execute(
                                "SELECT payment_url FROM payment_operations WHERE shop_id=? AND request_id=?",
                                (gateway.shop, f["id"]),
                            ).fetchone()
                            f["payment_url"] = op[0] if op else None
                calls = db.execute(
                    "SELECT * FROM econ_calls WHERE shop=? AND customer=? ORDER BY rowid DESC LIMIT 100",
                    (gateway.shop, customer),
                ).fetchall()
        return templates.TemplateResponse(
            request,
            "economics.html",
            {
                "customers": customers,
                "customer": customer,
                "w": wallet,
                "limits": limits,
                "total": total,
                "tasks": tasks,
                "calls": calls,
                "funds": proposals,
                "t": current,
                "spec": spec,
                "quote": quote,
                "prices": last,
                "models": TIERS,
                "display": display,
                "rub": lambda n, d=9: display(Decimal(n) / book.NANO, d),
                "request_key": uuid4().hex,
            },
        )

    @api.post("/refresh")
    async def refresh():
        allowed()
        catalog, balance = await asyncio.gather(router.catalog(), router.balance())
        last.update(
            catalog=catalog,
            balance=str(balance),
            when=datetime.now(UTC).strftime("%H:%M UTC"),
        )
        return last

    @api.post("/provider-link")
    async def link():
        allowed()
        return {"url": await router.top_up_link()}

    @api.post("/tasks")
    def create(body: NewTask):
        return {"task": s.create(body.customer, body.spec, body.id)}

    @api.post("/tasks/{tid}/quote")
    async def quote_task(tid: str):
        return await s.quote(tid)

    @api.post("/tasks/{tid}/run")
    async def run(tid: str):
        return await s.run(tid)

    @api.post("/tasks/{tid}/recheck")
    async def recheck(tid: str):
        return await s.recheck(tid)

    @api.post("/customers/{customer}/limits")
    def limits(customer: str, body: Limits):
        s.initialize()
        funding.configure(s, customer, **body.model_dump())
        return {"saved": True}

    @api.post("/tasks/{tid}/funding")
    def offer(tid: str, body: Method):
        with transaction(s.db) as db:
            t = s.get(db, tid)
            wallet = book.account(db, s.source, gateway, t["customer"])
            proposal = funding.propose(db, t, body.kind, wallet["available"])
        if not proposal:
            raise ValueError("Превышен лимит пополнения")
        return {"proposal": proposal["id"]}

    @api.post("/tasks/{tid}/funding/{fid}/authorize")
    async def authorize(tid: str, fid: str, body: Approval):
        return await funding.authorize(s, tid, fid, **body.model_dump())

    @api.post("/tasks/{tid}/funding/{fid}/verify")
    async def verify(tid: str, fid: str, candidate: str | None = None):
        return await funding.verify(s, tid, fid, candidate)

    app.include_router(api)

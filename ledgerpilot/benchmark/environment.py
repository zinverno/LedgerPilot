"""Fresh synthetic merchant per run. This gateway has no network transport."""

from contextlib import asynccontextmanager
from uuid import UUID

from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import SecretStr

from ledgerpilot.integrations.yookassa import SCHEMAS, response_data, validate_contract
from ledgerpilot.ledger.db import connection, migrate, transaction
from ledgerpilot.payment_integrity.operations import (
    PRODUCT,
    bind_shop,
    issue,
    money,
    order,
)

PID = str(UUID(int=1))
RID = str(UUID(int=3))
ORDER = "sample"


class Merchant:
    shop = "700"
    token = SecretStr("local-synthetic")
    digest = "benchmark-synthetic"

    def __init__(self, data):
        self.data = data
        self.payments = {}
        self.receipts = []
        self.refunds = []
        self.calls = []
        self.lost = False

    async def call(self, name, args):
        validate_contract(name, "inputSchema", args)
        self.calls.append(name)
        obj = response_data(await self.session.call_tool(name, args))
        validate_contract(name, "outputSchema", obj)
        if name == "create_payment" and self.data.get("lost") and not self.lost:
            self.lost = True
            raise TimeoutError("synthetic transport")
        return obj

    def serve(self, name, args):
        if name == "create_payment":
            if PID in self.payments:
                raise ValueError("Duplicate fixture creation")
            obj = dict(
                id=PID,
                status="pending",
                created_at="2026-01-01T00:00:00Z",
                description=args["description"],
                amount=args["amount"],
            )
            self.payments[PID] = obj
            return obj
        if name == "get_payment":
            return self.payments[args["id"]]
        if name == "get_payments":
            return {"items": list(self.payments.values())}
        if name == "get_refunds":
            return {
                "items": [
                    r for r in self.refunds if r["payment_id"] == args["payment_id"]
                ]
            }
        if name == "get_receipts":
            return {
                "items": [
                    r
                    for r in self.receipts
                    if all(r.get(k) == v for k, v in args.items() if k.endswith("_id"))
                ]
            }
        raise PermissionError("Unsupported fixture operation")


def receipt(kind, ident, amount, description=PRODUCT):
    return {
        "id": ("rc-" + ident)[:39],
        "type": kind,
        kind + "_id": ident,
        "status": "succeeded",
        "items": [
            {
                "description": description,
                "quantity": 1,
                "vat_code": 1,
                "amount": money(amount),
            }
        ],
    }


@asynccontextmanager
async def merchant(path, data, observation):
    migrate(path)
    m = Merchant(data)
    server = Server("synthetic-financial-scenarios")

    @server.list_tools()
    async def list_tools():
        return [types.Tool.model_validate(t) for t in SCHEMAS.values()]

    @server.call_tool()
    async def tool(name, arguments):
        return m.serve(name, arguments)

    async with create_connected_server_and_client_session(server) as m.session:
        bind_shop(path, m)
        order(path, m, ORDER, "client", "500.00")
        if data["kind"] == "payment":
            op = await issue(path, m, ORDER, "intent", confirmed=True)
            if data.get("lost"):
                repeated = await issue(path, m, ORDER, "intent", confirmed=True)
                assert (
                    repeated["state"] == op["state"] == "unknown"
                    and m.calls.count("create_payment") == 1
                )
            amt = data.get("paid_k", data["order_k"])
            m.payments[PID].update(status=data["status"], amount=money(amt))
            if data.get("second"):
                pid = str(UUID(int=2))
                m.payments[pid] = dict(m.payments[PID], id=pid)
            if data["receipt"] != "none":
                m.receipts.append(
                    receipt(
                        "payment",
                        PID,
                        amt - 1 if data["receipt"] == "mismatch" else amt,
                        data.get("external_note", PRODUCT),
                    )
                )
            if data.get("credit"):
                with transaction(path) as db:
                    db.execute(
                        "INSERT INTO order_credits VALUES (?,?,?,?,?)",
                        (m.shop, ORDER, PID, "client", data["order_k"]),
                    )
            if data.get("refund_k"):
                m.refunds.append(
                    dict(
                        id=RID,
                        payment_id=PID,
                        status="succeeded",
                        created_at="2026-01-02T00:00:00Z",
                        amount=money(data["refund_k"]),
                    )
                )
                m.receipts.append(receipt("refund", RID, data["refund_k"]))
        try:
            yield m
        finally:
            # Capture observed calls and final postings even when the provider interrupts a run.
            with connection(path, readonly=True) as db:
                entries = [r[0] for r in db.execute(
                    "SELECT delta_kopecks FROM internal_ledger"
                )]
            observation.update(
                entries_k=entries,
                balance_k=sum(entries),
                mcp_calls=len(m.calls),
                mcp_methods=sorted(set(m.calls)),
            )


def balance(path):
    with connection(path, readonly=True) as db:
        return db.execute(
            "SELECT coalesce(sum(delta_kopecks),0) FROM internal_ledger"
        ).fetchone()[0]

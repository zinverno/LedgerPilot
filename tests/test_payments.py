import asyncio
from copy import deepcopy

import pytest
from jsonschema import validate
from pydantic import SecretStr

from ledgerpilot.integrations.yookassa import SCHEMAS
from ledgerpilot.ledger.db import connection, migrate
from ledgerpilot.payment_integrity.operations import (
    PRODUCT,
    bind_shop,
    issue,
    money,
    order,
    recover,
)


class Fake:
    shop = "100"
    digest = "synthetic-binding"
    token = SecretStr("synthetic")

    def __init__(self):
        self.calls = []
        self.payments = {}
        self.refunds = {}
        self.receipts = []
        self.invoices = {}
        self.timeout = False

    async def call(self, name, args):
        validate(args, SCHEMAS[name]["inputSchema"])
        self.calls.append((name, deepcopy(args)))
        if name.startswith("create_"):
            kind = name.removeprefix("create_")
            store = {
                "payment": self.payments,
                "refund": self.refunds,
                "invoice": self.invoices,
            }[kind]
            ident = f"{kind}-{len(store) + 1}".ljust(
                39 if kind == "invoice" else 36, "0"
            )
            obj = {
                "id": ident,
                "created_at": "2026-12-05T00:00:00Z",
                "status": "pending",
                "description": args["description"],
                "amount": args["amount"],
            }
            if kind == "refund":
                obj["payment_id"] = args["payment_id"]
            elif kind == "payment":
                obj["confirmation_url"] = "https://yoomoney.ru/checkout/test"
            else:
                obj["url"] = "https://yookassa.ru/invoice/test"
            store[ident] = obj
            if self.timeout:
                raise TimeoutError()
        elif name == "get_receipts":
            obj = {
                "items": [
                    r
                    for r in self.receipts
                    if all(r.get(k) == v for k, v in args.items() if k.endswith("_id"))
                ]
            }
        elif name in ("get_payments", "get_refunds"):
            records = self.payments if name == "get_payments" else self.refunds
            obj = {
                "items": [
                    r
                    for r in records.values()
                    if not args.get("payment_id")
                    or r["payment_id"] == args["payment_id"]
                ]
            }
        else:
            store = {
                "get_payment": self.payments,
                "get_invoice": self.invoices,
                "get_refund": self.refunds,
            }[name]
            obj = store[args["id"]]
        return deepcopy(obj)


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "payments.db"
    migrate(path)
    provider = Fake()
    bind_shop(path, provider)
    order(path, provider, "order", "buyer", "500.00")
    return path, provider


def test_unknown_does_not_repeat_send_and_recovers(setup):
    path, p = setup
    p.timeout = True
    for _ in range(2):
        result = asyncio.run(issue(path, p, "order", "intent", confirmed=True))
        assert result["state"] == "unknown"
    assert len(p.calls) == 1
    assert p.calls[0][1]["receipt"]["items"][0]["amount"] == money(50000)
    assert asyncio.run(recover(path, p, "intent"))["provider_id"] == next(
        iter(p.payments)
    )
    assert [n for n, args in p.calls] == ["create_payment", "get_payments"]


def test_operator_consent_and_key_collision(setup):
    path, p = setup
    with pytest.raises(PermissionError):
        asyncio.run(issue(path, p, "order", "same"))
    assert not p.calls
    assert (
        asyncio.run(issue(path, p, "order", "same", confirmed=True))["state"]
        == "linked"
    )
    with pytest.raises(ValueError):
        asyncio.run(
            issue(
                path, p, "order", "same", confirmed=True, email="different@example.org"
            )
        )
    assert len(p.calls) == 1


def call(coro):
    return asyncio.run(coro)


def checked_payment(setup):
    path, p = setup
    op = call(issue(path, p, "order", "intent", confirmed=True, save_consent=True))
    pid = op["provider_id"]
    p.payments[pid].update(status="succeeded", payment_method_id="m" * 36)
    p.receipts.append(check("p-check", "payment", pid, 50000))
    return pid


def check(ident, kind, source, amount):
    return {
        "id": ident,
        "type": kind,
        kind + "_id": source,
        "status": "succeeded",
        "items": [
            {
                "description": PRODUCT,
                "quantity": 1,
                "vat_code": 1,
                "amount": money(amount),
            }
        ],
    }


def test_pending_paid_replay_and_missing_receipt(setup):
    from ledgerpilot.payment_integrity import credit_order
    from ledgerpilot.payment_integrity.reconcile import ledger, reconcile

    path, p = setup
    pid = call(issue(path, p, "order", "intent", confirmed=True))["provider_id"]
    sync = lambda: call(reconcile(path, p, "intent"))
    assert not sync()["credited_now"]
    p.payments[pid]["status"] = "succeeded"
    assert sync()["receipt"] == "missing_or_pending"
    with pytest.raises(ValueError):
        credit_order(path, p.shop, pid)
    assert ledger(path, p)["balance_kopecks"] == 0
    p.receipts.append(check("c", "payment", pid, 50000))
    assert sync()["credited_now"]
    assert not sync()["credited_now"]
    assert ledger(path, p)["balance_kopecks"] == 50000


@pytest.mark.parametrize(
    "mismatch",
    ["amount", "currency", "receipt_amount", "receipt_product", "receipt_currency"],
)
def test_failed_settlement_never_credits(setup, mismatch):
    from ledgerpilot.payment_integrity.reconcile import ledger, reconcile

    path, p = setup
    pid = checked_payment(setup)
    if mismatch == "amount":
        p.payments[pid]["amount"] = money(49999)
    elif mismatch == "currency":
        p.payments[pid]["amount"]["currency"] = "USD"
    elif mismatch == "receipt_product":
        p.receipts[0]["items"][0]["description"] = "other"
    elif mismatch == "receipt_currency":
        p.receipts[0]["items"][0]["amount"]["currency"] = "USD"
    else:
        p.receipts[0]["items"][0]["amount"] = money(49999)
    with pytest.raises(ValueError):
        call(reconcile(path, p, "intent"))
    assert ledger(path, p)["entries"] == []


def test_partial_full_refund_debits_once(setup):
    from ledgerpilot.payment_integrity.reconcile import ledger, reconcile

    path, p = setup
    pid = checked_payment(setup)
    for key, requested, expected in (("r1", "125.01", 12501), ("r2", None, 37499)):
        kwargs = dict(kind="refund", source=pid, rubles=requested, confirmed=True)
        op = call(issue(path, p, "order", key, **kwargs))
        rid = op["provider_id"]
        assert p.refunds[rid]["amount"] == money(expected)
        p.refunds[rid]["status"] = "succeeded"
        p.receipts.append(check("receipt-" + key, "refund", rid, expected))
        for _ in range(2):
            assert call(reconcile(path, p, key))["refunds_missing_receipt"] == 0
            assert call(issue(path, p, "order", key, **kwargs)) == op
    assert ledger(path, p)["balance_kopecks"] == 0
    assert [r["delta_kopecks"] for r in ledger(path, p)["entries"]] == [
        50000,
        -12501,
        -37499,
    ]
    with pytest.raises(ValueError):
        call(
            issue(
                path,
                p,
                "order",
                "r3",
                kind="refund",
                source=pid,
                rubles="0.01",
                confirmed=True,
            )
        )
    assert sum(n == "create_refund" for n, _ in p.calls) == 2


def test_unknown_refund_blocks_over_refund(setup):
    from ledgerpilot.payment_integrity.reconcile import reconcile

    path, p = setup
    pid = checked_payment(setup)
    call(reconcile(path, p, "intent"))
    p.timeout = True
    assert (
        call(issue(path, p, "order", "r1", kind="refund", source=pid, confirmed=True))[
            "state"
        ]
        == "unknown"
    )
    with pytest.raises(ValueError):
        call(
            issue(
                path,
                p,
                "order",
                "r2",
                kind="refund",
                source=pid,
                rubles="0.01",
                confirmed=True,
            )
        )
    assert call(recover(path, p, "r1"))["state"] == "linked"
    assert sum(n == "create_refund" for n, _ in p.calls) == 1


def test_mandate_is_customer_scoped_revocable_and_capped(setup):
    from ledgerpilot.payment_integrity.operations import mandate, revoke
    from ledgerpilot.payment_integrity.reconcile import reconcile

    path, p = setup
    pid = checked_payment(setup)
    call(reconcile(path, p, "intent"))
    for ident, cust, val in (
        ("sub1", "buyer", "3"),
        ("sub2", "buyer", "3"),
        ("sub3", "other", "1"),
    ):
        order(path, p, ident, cust, val)
    pay = lambda ident: call(
        issue(path, p, ident, ident, kind="autopay", source=pid, confirmed=True)
    )
    with pytest.raises(PermissionError):
        pay("sub1")
    with pytest.raises(PermissionError):
        mandate(path, p, pid, "buyer", "5", consent=False)
    mandate(path, p, pid, "buyer", "5", consent=True)
    with pytest.raises(PermissionError):
        pay("sub3")
    assert pay("sub1")["state"] == "linked"
    assert p.calls[-1][1]["payment_method_id"] == "m" * 36
    with pytest.raises(PermissionError):
        pay("sub2")
    revoke(path, p, pid)
    order(path, p, "sub4", "buyer", "1")
    with pytest.raises(PermissionError):
        pay("sub4")


def test_invoice_and_isolation(setup):
    from ledgerpilot.payment_integrity.reconcile import ledger, reconcile

    path, p = setup
    op = call(issue(path, p, "order", "i", kind="invoice", confirmed=True))
    iid = op["provider_id"]
    assert call(reconcile(path, p, "i"))["status"] == "pending"
    p.invoices[iid].update(
        status="succeeded", payment_details={"id": "0" * 36, "status": "succeeded"}
    )
    p.payments["0" * 36] = {
        "id": "0" * 36,
        "amount": money(50000),
        "status": "succeeded",
    }
    p.receipts.append(check("c", "payment", "0" * 36, 50000))
    assert call(reconcile(path, p, "i"))["credited_now"]
    other = Fake()
    other.shop = "101"
    other.digest = "other"
    with pytest.raises(PermissionError):
        ledger(path, other)
    bind_shop(path, other)
    assert ledger(path, other)["entries"] == []
    with pytest.raises(KeyError):
        call(reconcile(path, other, "i"))
    assert not other.calls


def test_inflight_checkout_cannot_be_resent(setup):
    import sqlite3

    path, p = setup
    original = p.call
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        started.set()
        await release.wait()
        return await original(*args)

    p.call = delayed

    async def test():
        first = asyncio.create_task(issue(path, p, "order", "intent", confirmed=True))
        await started.wait()
        assert (await issue(path, p, "order", "intent", confirmed=True))[
            "state"
        ] == "sending"
        with pytest.raises(sqlite3.IntegrityError):
            await issue(path, p, "order", "different", kind="invoice", confirmed=True)
        release.set()
        assert (await first)["state"] == "linked"

    call(test())
    assert len(p.calls) == 1


def test_foreign_receipt_rejected_before_posting(setup):
    from ledgerpilot.payment_integrity.reconcile import ledger, reconcile

    path, p = setup
    checked_payment(setup)
    original = p.call

    async def wrong(name, args):
        if name == "get_receipts":
            return {"items": [check("c", "payment", "another", 50000)]}
        return await original(name, args)

    p.call = wrong
    with pytest.raises(ValueError):
        call(reconcile(path, p, "intent"))
    assert not ledger(path, p)["entries"]
    with connection(path) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM audit_events WHERE action='verification.rejected'"
            ).fetchone()[0]
            == 1
        )


def test_operator_web_api(setup, monkeypatch):
    from fastapi.testclient import TestClient

    from ledgerpilot.config import Settings
    from ledgerpilot.web import payments
    from ledgerpilot.web.app import create_app

    path, p = setup
    monkeypatch.setattr(payments, "YooKassa", lambda settings: p)
    app = create_app(Settings(_env_file=None, ledgerpilot_db=path))
    with TestClient(
        app, client=("127.0.0.1", 30000), base_url="http://localhost"
    ) as http:
        assert http.get("/payments").status_code == 200
        assert http.get("/static/payments.js").status_code == 200
        body = {"id": "http-order", "customer": "customer", "rubles": "15"}
        endpoint = "/api/payments/orders"
        assert http.post(endpoint, json=body).status_code == 403
        headers = {"X-LedgerPilot-Operator": "1"}
        assert (
            http.post(
                endpoint,
                json=body,
                headers={**headers, "Origin": "http://foreign.test"},
            ).status_code
            == 403
        )
        assert http.post(endpoint, json=body, headers=headers).json() == {
            "id": "http-order"
        }
        v = http.post(
            endpoint + "/http-order/operations",
            json={
                "kind": "payment",
                "request_id": "http",
                "confirmed": True,
                "email": "buyer@example.com",
            },
            headers=headers,
        )
        assert v.json()["payment_url"].startswith("https://yoomoney.ru/")
        assert (
            http.post("/api/payments/operations/http/refresh", headers=headers).json()[
                "status"
            ]
            == "pending"
        )
        assert http.get("/api/payments/ledger").json()["balance_kopecks"] == 0
        assert (
            http.get(
                "/api/payments/ledger", headers={"Host": "foreign.test"}
            ).status_code
            == 403
        )


def test_nonempty_lp01_migration_preserves_balances(tmp_path, monkeypatch):
    from ledgerpilot.ledger import db
    from ledgerpilot.payment_integrity.reconcile import ledger

    path = tmp_path / "old.db"
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 1)
        migrate(path)
    with db.transaction(path) as conn:
        conn.execute("INSERT INTO shops VALUES ('100','test',1)")
        conn.execute("INSERT INTO customers VALUES ('100','old')")
        conn.execute("INSERT INTO orders VALUES ('100','o','old',200)")
        conn.execute(
            "INSERT INTO payments VALUES ('100','pay','o','succeeded',200,NULL)"
        )
        conn.execute("INSERT INTO order_credits VALUES ('100','o','pay','old',200)")
    migrate(path)
    bind_shop(path, Fake())
    assert ledger(path, Fake())["balance_kopecks"] == 200


def test_secret_and_free_tool_boundaries(monkeypatch, tmp_path):
    from ledgerpilot.integrations.keyring import store_router_key
    from ledgerpilot.integrations.routerai import metadata

    for name in ("generate_image", "send_message", "get_top_up_link"):
        with pytest.raises(PermissionError):
            call(metadata(None, name))
    with pytest.raises(ValueError):
        store_router_key("untrusted", tmp_path / "unused")


def test_display_keeps_signed_kopecks_above_javascript_safe_integer():
    from ledgerpilot.ledger.money import format_rubles
    assert format_rubles(-12501) == "-125.01"
    assert format_rubles(9007199254740993) == "90071992547409.93"

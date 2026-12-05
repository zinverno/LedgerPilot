import asyncio
import json

import pytest
from test_payments import Fake, checked_payment

from ledgerpilot.agent.investigator import investigate
from ledgerpilot.ledger.db import connection, migrate, transaction
from ledgerpilot.payment_integrity.cases import scan_order
from ledgerpilot.payment_integrity.detection import classify, observed
from ledgerpilot.payment_integrity.operations import bind_shop, order
from ledgerpilot.policy.investigations import decide, execute


@pytest.fixture
def scenario(tmp_path):
    p = Fake()
    path = tmp_path / "integrity.db"
    migrate(path)
    bind_shop(path, p)
    order(path, p, "order", "buyer", "500.00")
    checked_payment((path, p))
    return path, p


@pytest.fixture
def snapshot(scenario):
    return asyncio.run(observed(*scenario, "order"))


@pytest.mark.parametrize(
    "kind",
    [
        "missing_credit",
        "unbacked_credit",
        "duplicate_payment",
        "amount_currency",
        "missing_refund",
        "partial_balance",
        "receipt",
        "lost_response",
        "invoice_state",
        "autopay",
    ],
)
def test_rules(snapshot, kind):
    s = snapshot
    p = s["remote"][0]
    l = s["local"]
    credit = {
        "kind": "credit",
        "object_id": p["id"],
        "payment_id": p["id"],
        "delta_kopecks": 50000,
        "customer_id": "buyer",
    }
    if kind == "unbacked_credit":
        l["ledger"] = [credit]
        p["status"] = "canceled"
    if kind == "duplicate_payment":
        s["remote"].append(dict(p, id="other"))
    if kind == "amount_currency":
        p["currency"] = "USD"
    if kind in ("missing_refund", "partial_balance"):
        l["ledger"] = [credit]
        p["refunds"] = [
            {
                "id": "r",
                "status": "succeeded",
                "amount": 13000,
                "currency": "RUB",
                "receipt": "verified",
            }
        ]
    if kind == "receipt":
        p["receipt"] = "mismatch"
    if kind == "lost_response":
        l["ops"][0]["state"] = "unknown"
    if kind == "invoice_state":
        s["invoices"] = [
            {
                "status": "succeeded",
                "payment": None,
                "payment_status": None,
                "amount": 50000,
                "currency": "RUB",
            }
        ]
    if kind == "autopay":
        l["consent"] = ["invalid"]
    assert classify(s)[kind]["impact"] > 0


def test_receipt_grace(snapshot):
    p = snapshot["remote"][0]
    p["receipt"] = "waiting"
    assert classify(snapshot) == {}
    p["overdue"] = True
    assert classify(snapshot)["receipt"]["certainty"] == "suspected"
    p["receipt"] = "failed"
    assert classify(snapshot)["receipt"]["certainty"] == "confirmed"


class LocalModel:
    name = "offline-fixture"

    async def preflight(self):
        pass

    async def complete(self, path, run, messages, tools):
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]

        def tool(n, args=None):
            if args is None:
                args = {}
            return {
                "id": "call-" + n,
                "function": {"name": n, "arguments": json.dumps(args)},
                "type": "function",
            }

        if not results:
            calls = [
                tool(n)
                for n in (
                    "get_order",
                    "check_payment",
                    "check_receipts",
                    "check_refunds",
                    "read_ledger",
                )
            ]
        elif len(results) == 5:
            calls = [
                tool(
                    "propose_action",
                    {
                        "action": "post_credit",
                        "cause": "missing_credit",
                        "evidence_ids": [r["evidence_id"] for r in results],
                    },
                )
            ]
        else:
            calls = [tool("request_approval", {"action_id": results[-1]["action_id"]})]
        return {"role": "assistant", "tool_calls": calls}


def prepared(scenario):
    path, p = scenario
    (cid,) = asyncio.run(scan_order(path, p, "order"))
    assert asyncio.run(scan_order(path, p, "order")) == [cid]
    result = asyncio.run(investigate(path, p, cid, LocalModel()))
    assert result["status"] == "awaiting_operator"
    with connection(path) as db:
        return dict(
            db.execute(
                "SELECT * FROM proposed_actions WHERE id=?", (result["action"],)
            ).fetchone()
        )


def test_approval_scope_execution_reverification_reopen(scenario):
    path, p = scenario
    a = prepared(scenario)
    with pytest.raises(PermissionError):
        asyncio.run(execute(path, p, a["id"]))
    with pytest.raises(ValueError):
        decide(path, p, a["id"], a["revision"], "wrong", True)
    decide(path, p, a["id"], a["revision"], a["digest"], True)
    assert asyncio.run(execute(path, p, a["id"])) == {"result": "verified"}
    with pytest.raises(PermissionError):
        asyncio.run(execute(path, p, a["id"]))
    with transaction(path) as db:
        assert db.execute(
            "SELECT count(*),sum(delta_kopecks) FROM internal_ledger"
        ).fetchone()[:] == (1, 50000)
        assert (
            db.execute("SELECT status FROM integrity_cases").fetchone()[0] == "closed"
        )
        db.execute("DELETE FROM order_credits")
    assert asyncio.run(scan_order(path, p, "order")) == [a["case_id"]]
    with connection(path) as db:
        assert db.execute("SELECT status,revision FROM integrity_cases").fetchone()[
            :
        ] == ("open", 3)


def test_changes_or_other_shop_invalidate_approval(scenario):
    path, p = scenario
    a = prepared(scenario)
    other = Fake()
    other.shop = "101"
    other.digest = "foreign"
    bind_shop(path, other)
    with pytest.raises(KeyError):
        decide(path, other, a["id"], a["revision"], a["digest"], True)
    decide(path, p, a["id"], a["revision"], a["digest"], True)
    p.receipts[0]["status"] = "canceled"
    with pytest.raises(ValueError):
        asyncio.run(execute(path, p, a["id"]))
    with connection(path) as db:
        assert not db.execute("SELECT 1 FROM internal_ledger").fetchone()


def test_timeout_and_hostile_model_cannot_post(scenario):
    path, p = scenario
    (cid,) = asyncio.run(scan_order(path, p, "order"))

    class Bad(LocalModel):
        async def complete(self, path, run, messages, tools):
            if len(messages) > 2:
                raise TimeoutError()
            return {
                "tool_calls": [
                    {
                        "id": "x",
                        "function": {"name": "create_refund", "arguments": "{}"},
                    }
                ]
            }

    result = asyncio.run(investigate(path, p, cid, Bad()))
    assert result["status"] == "error"
    with connection(path) as db:
        assert not db.execute("SELECT 1 FROM proposed_actions").fetchone()
        assert not db.execute("SELECT 1 FROM order_credits").fetchone()


def test_rejection(scenario):
    path, p = scenario
    a = prepared(scenario)
    decide(path, p, a["id"], a["revision"], a["digest"], False)
    with pytest.raises(PermissionError):
        asyncio.run(execute(path, p, a["id"]))


def test_time_window_and_provider_binding(scenario, snapshot):
    from ledgerpilot.payment_integrity.cases import scan_order

    path, p = scenario
    op = snapshot["local"]["ops"][0]
    op.update(state="sending", overdue=False)
    assert "lost_response" not in classify(snapshot)
    op["overdue"] = True
    assert classify(snapshot)["lost_response"]["certainty"] == "suspected"
    p.payments[next(iter(p.payments))]["description"] = "another order"
    asyncio.run(scan_order(path, p, "order"))
    with connection(path) as db:
        assert (
            db.execute(
                "SELECT certainty FROM integrity_cases WHERE kind='payment_link'"
            ).fetchone()[0]
            == "confirmed"
        )


def test_replaced_receipt_invalidates_exact_decision(scenario):
    path, p = scenario
    a = prepared(scenario)
    decide(path, p, a["id"], a["revision"], a["digest"], True)
    p.receipts[0]["id"] = "new-registered-receipt"
    with pytest.raises(ValueError):
        asyncio.run(execute(path, p, a["id"]))
    with connection(path) as db:
        assert db.execute("SELECT state FROM proposed_actions").fetchone()[0] == "stale"
        assert not db.execute("SELECT 1 FROM internal_ledger").fetchone()


def test_refund_repair_uses_registered_refund_receipt(scenario):
    from test_payments import check

    from ledgerpilot.payment_integrity.operations import issue
    from ledgerpilot.payment_integrity.reconcile import reconcile

    path, p = scenario
    pid = next(iter(p.payments))
    asyncio.run(reconcile(path, p, "intent"))
    rid = asyncio.run(
        issue(
            path,
            p,
            "order",
            "r",
            kind="refund",
            rubles="125.01",
            source=pid,
            confirmed=True,
        )
    )["provider_id"]
    p.refunds[rid]["status"] = "succeeded"
    p.receipts.append(check("refund-check", "refund", rid, 12501))

    class RefundModel(LocalModel):
        async def complete(self, *args):
            msg = await super().complete(*args)
            for call in msg["tool_calls"]:
                if call["function"]["name"] == "propose_action":
                    params = json.loads(call["function"]["arguments"])
                    params.update(cause="missing_refund", action="post_refund_debit")
                    call["function"]["arguments"] = json.dumps(params)
            return msg

    asyncio.run(scan_order(path, p, "order"))
    with connection(path) as db:
        cid = db.execute(
            "SELECT id FROM integrity_cases WHERE kind='missing_refund'"
        ).fetchone()[0]
    run = asyncio.run(investigate(path, p, cid, RefundModel()))
    with connection(path) as db:
        a = db.execute(
            "SELECT * FROM proposed_actions WHERE id=?", (run["action"],)
        ).fetchone()
    decide(path, p, a["id"], a["revision"], a["digest"], True)
    assert asyncio.run(execute(path, p, a["id"])) == {"result": "verified"}
    with connection(path) as db:
        assert (
            db.execute("SELECT sum(delta_kopecks) FROM internal_ledger").fetchone()[0]
            == 37499
        )
    with pytest.raises(PermissionError):
        asyncio.run(execute(path, p, a["id"]))


def test_paid_error_retains_shared_reserve_without_replay(
    scenario, tmp_path, monkeypatch
):
    import httpx
    from pydantic import SecretStr

    from ledgerpilot.ai_economics import reserve
    from ledgerpilot.config import Settings
    from ledgerpilot.integrations.investigator_model import RouterModel

    path, p = scenario
    budget = tmp_path / "shared.db"
    s = Settings(
        _env_file=None,
        routerai_api_key=SecretStr("offline"),
        ledgerpilot_investigator_budget_db=budget,
    )
    from ledgerpilot.payment_integrity.operations import order, issue
    from ledgerpilot.payment_integrity.reconcile import reconcile
    from test_payments import check

    order(path, p, "allowance", "buyer", "5.00")
    pid = asyncio.run(issue(path, p, "allowance", "allowance", confirmed=True))[
        "provider_id"
    ]
    p.payments[pid]["status"] = "succeeded"
    p.receipts.append(check("allowance-receipt", "payment", pid, 500))
    asyncio.run(reconcile(path, p, "allowance"))
    model = RouterModel(s, p)
    with pytest.raises(PermissionError):
        asyncio.run(model.preflight())
    s.ledgerpilot_lp03_approved = True
    sent = []

    def respond(request):
        if request.url.path.endswith("/credits"):
            return httpx.Response(200, json={"data": {"credits": 3000}})
        if request.url.path.endswith("/key"):
            return httpx.Response(
                200, json={"data": {"disabled": False, "limit_remaining": 3000}}
            )
        if request.method == "POST":
            sent.append(request.method)
            raise httpx.ReadTimeout("offline")
        e = {
            "tag": "openai",
            "status": 0,
            "supported_parameters": ["tools"],
            "context_length": 128000,
            "pricing": {"prompt": "0.000016", "completion": "0.000065"},
            "pricing_units": {"prompt": "token", "completion": "token"},
        }
        return httpx.Response(200, json={"data": {"endpoints": [e]}})

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: factory(
            **dict(kwargs, transport=httpx.MockTransport(respond))
        ),
    )
    (cid,) = asyncio.run(scan_order(path, p, "order"))
    assert asyncio.run(investigate(path, p, cid, model))["status"] == "error"
    with connection(path) as db:
        assert db.execute("SELECT count(*),status FROM model_calls").fetchone()[:] == (
            1,
            "unknown",
        )
    with connection(budget) as db:
        assert (
            db.execute("SELECT used_nanorub FROM budget_usage").fetchone()[0]
            == 3_000_000_000
        )
    with pytest.raises(ValueError):
        reserve(budget, "lp03", "next", "98")
    assert sent == ["POST"]


def test_read_allowlist_and_transient_retry(scenario):
    import httpx

    from ledgerpilot.payment_integrity.reader import IntegrityReader

    _, gateway = scenario
    calls = []

    async def flaky(name, args):
        calls.append(name)
        if len(calls) == 1:
            raise ExceptionGroup("transport", [httpx.ConnectTimeout("offline")])
        return {"items": []}

    gateway.call = flaky
    reader = IntegrityReader(gateway)
    with pytest.raises(PermissionError):
        asyncio.run(reader.call("create_payment", {}))
    assert asyncio.run(reader.call("get_payments", {})) == {"items": []}
    assert calls == ["get_payments", "get_payments"]


def test_mandate_audit_as_of_the_send(scenario):
    from ledgerpilot.payment_integrity.operations import audit, issue, mandate, revoke
    from ledgerpilot.payment_integrity.reconcile import reconcile

    path, p = scenario
    pid = next(iter(p.payments))
    asyncio.run(reconcile(path, p, "intent"))
    mandate(path, p, pid, "buyer", "5", consent=True)
    order(path, p, "subscription", "buyer", "3")
    asyncio.run(
        issue(
            path,
            p,
            "subscription",
            "renewal",
            kind="autopay",
            source=pid,
            confirmed=True,
        )
    )
    revoke(path, p, pid)
    assert "autopay" not in classify(asyncio.run(observed(path, p, "subscription")))
    order(path, p, "extra", "buyer", "3")
    with transaction(path) as db:
        db.execute(
            """INSERT INTO payment_operations(shop_id,request_id,order_id,kind,amount_kopecks,
            fingerprint,marker,state,source_payment,save_method) VALUES (?,'extra','extra','autopay',300,
            'synthetic','test-corrupt','unknown',?,0)""",
            (p.shop, pid),
        )
        audit(db, p.shop, "autopay.sending", "extra")
    assert (
        classify(asyncio.run(observed(path, p, "extra")))["autopay"]["certainty"]
        == "confirmed"
    )


def test_late_price_or_unknown_route_denies_send(monkeypatch, scenario, tmp_path):
    import httpx
    from pydantic import SecretStr

    from ledgerpilot.config import Settings
    from ledgerpilot.integrations.investigator_model import RouterModel

    p = tmp_path / "budget.db"
    s = Settings(
        _env_file=None,
        routerai_api_key=SecretStr("offline"),
        ledgerpilot_lp03_approved=True,
        ledgerpilot_investigator_budget_db=p,
    )
    calls = []

    def changed(request):
        calls.append(request.method)
        return httpx.Response(
            200,
            json={
                "data": {
                    "endpoints": [
                        {
                            "tag": "openai",
                            "status": 0,
                            "supported_parameters": ["tools"],
                            "context_length": 128000,
                            "pricing": {"prompt": "0.05", "completion": "0.07"},
                            "pricing_units": {"prompt": "token", "completion": "token"},
                        }
                    ]
                }
            },
        )

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: factory(
            **dict(kwargs, transport=httpx.MockTransport(changed))
        ),
    )
    with pytest.raises(ValueError):
        asyncio.run(RouterModel(s).complete(scenario[0], 1, [], []))
    assert calls == ["GET"] and not p.exists()


def test_iteration_limit_preserves_empty_register(scenario):
    path, p = scenario
    (cid,) = asyncio.run(scan_order(path, p, "order"))

    class Repeats(LocalModel):
        async def complete(self, path, run, messages, tools):
            assert p.digest not in str(messages)
            return {
                "tool_calls": [
                    {"id": "read", "function": {"name": "get_order", "arguments": "{}"}}
                ]
            }

    result = asyncio.run(investigate(path, p, cid, Repeats()))
    assert result["status"] == "iteration_limit"
    with connection(path) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM case_evidence WHERE source='tool_call'"
            ).fetchone()[0]
            == 8
        )
        assert not db.execute("SELECT 1 FROM internal_ledger").fetchone()


def test_remote_text_stays_out_of_prompts_and_evidence(scenario):
    path, p = scenario
    private = "private external instruction"
    next(iter(p.payments.values()))["description"] = private
    asyncio.run(scan_order(path, p, "order"))
    with connection(path) as db:
        cid = db.execute(
            "SELECT id FROM integrity_cases WHERE kind='payment_link'"
        ).fetchone()[0]

    class Reads(LocalModel):
        async def complete(self, path, run, messages, tools):
            assert private not in str(messages) and "buyer" not in str(messages)
            if len(messages) > 2:
                return {}
            return {
                "tool_calls": [
                    {
                        "id": "p",
                        "function": {"name": "check_payment", "arguments": "{}"},
                    }
                ]
            }

    assert asyncio.run(investigate(path, p, cid, Reads()))["status"] == "no_proposal"
    with connection(path) as db:
        assert all(
            private not in r[0] for r in db.execute("SELECT data FROM case_evidence")
        )

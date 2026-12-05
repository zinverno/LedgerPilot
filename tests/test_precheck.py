"""LP-06 system acceptance. Every payment and model reply here is synthetic."""

import asyncio
import json
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from test_economics import make, svc
from test_payments import check
from ui_fixture import offline_app

from ledgerpilot.ai_economics import book, funding
from ledgerpilot.ai_economics.tasks import Tasks
from ledgerpilot.ledger.checkpoint import RestoreMismatch
from ledgerpilot.ledger.db import connection, transaction
from ledgerpilot.payment_integrity.operations import issue
from ledgerpilot.payment_integrity.reconcile import reconcile


def backup(source, target):
    with connection(source, readonly=True) as src, connection(target) as dst:
        src.backup(dst)


def test_refund_survives_copy_and_one_sided_restore(svc, tmp_path):
    tid, _ = make(svc)
    stale = tmp_path / "before-refund.db"
    current = tmp_path / "after-refund.db"
    old_book, new_book = tmp_path / "old-book.db", tmp_path / "new-book.db"
    backup(svc.db, old_book)
    backup(svc.source, stale)
    with connection(svc.source) as db:
        pid = db.execute("SELECT id FROM payments").fetchone()[0]
    op = asyncio.run(
        issue(
            svc.source,
            svc.gateway,
            "order",
            "partial",
            kind="refund",
            source=pid,
            rubles="125.00",
            confirmed=True,
        )
    )
    rid = op["provider_id"]
    svc.gateway.refunds[rid]["status"] = "succeeded"
    svc.gateway.receipts.append(check("receipt", "refund", rid, 12500))
    asyncio.run(reconcile(svc.source, svc.gateway, "partial"))
    backup(svc.source, current)
    backup(svc.db, new_book)
    with transaction(svc.db) as db:
        assert (
            book.account(db, stale, svc.gateway, "buyer")["available"]
            == 375 * book.NANO
        )

    # Restore the old source at the pinned filename, before any wallet read there.
    backup(stale, svc.source)
    restarted = Tasks(svc.settings, svc.gateway, svc.router)
    with pytest.raises(RestoreMismatch):
        asyncio.run(restarted.run(tid))
    assert svc.router.posts == []
    # Even a matching old pair is stale against the separate project checkpoint.
    backup(old_book, svc.db)
    with pytest.raises(RestoreMismatch):
        asyncio.run(restarted.run(tid))
    assert svc.router.posts == []
    backup(new_book, svc.db)
    backup(current, svc.source)
    assert asyncio.run(restarted.run(tid)) == {"state": "done"}
    assert asyncio.run(restarted.run(tid)) == {"state": "done"}
    assert len(svc.router.posts) == 1


def test_project_book_restore_before_reservation_requires_reconciliation(svc, tmp_path):
    tid, _ = make(svc)
    saved = tmp_path / "before-call.db"
    backup(svc.db, saved)
    assert asyncio.run(svc.run(tid)) == {"state": "done"}
    backup(saved, svc.db)
    with pytest.raises(RestoreMismatch):
        book.initialize(svc.db)
    with pytest.raises(RestoreMismatch):
        asyncio.run(svc.run(tid))
    assert len(svc.router.posts) == 1


def test_precheck_from_order_to_ai_cost(tmp_path, monkeypatch):
    source, budget = tmp_path / "shop.db", tmp_path / "budget.db"
    observed_calls = []
    handle = httpx.MockTransport.handle_async_request

    async def observe(self, request):
        if request.method == "POST" and request.url.path.endswith("/chat/completions"):
            with connection(budget, readonly=True) as db:
                row = db.execute(
                    "SELECT state,estimate,client_hold FROM econ_calls"
                ).fetchone()
                assert (
                    row["state"] == "sending"
                    and row["client_hold"] >= row["estimate"] > 0
                )
                assert book.project_totals(db)["held"] == row["estimate"]
                observed_calls.append(row["estimate"])
        return await handle(self, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", observe)
    with (
        offline_app(tmp_path, demo=True, preload=False) as (app, provider, router),
        TestClient(
            app,
            base_url="http://localhost",
            client=("127.0.0.1", 12345),
            headers={"x-ledgerpilot-operator": "1"},
        ) as ui,
    ):

        def post(path, **body):
            r = ui.post("/api/" + path, json=body)
            assert r.status_code == 200, (path, r.text)
            return r.json()

        assert ui.get("/integrations/yookassa/status").json() == {
            "status": "ok",
            "tools": 9,
        }
        post(
            "payments/orders", id="demo-order", customer="demo-client", rubles="500.00"
        )
        op = post(
            "payments/orders/demo-order/operations",
            request_id="demo-intent",
            kind="payment",
            email="buyer@example.invalid",
            confirmed=True,
        )
        assert op["state"] == "linked"
        scan = post("integrity/scan")
        assert scan["incomplete_orders"] == 0
        (cid,) = scan["cases"]
        result = post(f"integrity/cases/{cid}/run")
        assert result["status"] == "awaiting_operator"
        aid = result["action"]
        with connection(source) as db:
            assert db.execute("SELECT COUNT(*) FROM internal_ledger").fetchone()[0] == 0
            action = db.execute(
                "SELECT * FROM proposed_actions WHERE id=?", (aid,)
            ).fetchone()
            assert action["kind"] == "post_credit" and action["amount"] == 50000
            evidence = db.execute(
                "SELECT id,source,data FROM case_evidence WHERE case_id=? AND run_id IS NOT NULL",
                (cid,),
            ).fetchall()
            invoked = [
                json.loads(e["data"]) for e in evidence if e["source"] == "tool_call"
            ]
            reads = {
                "get_order",
                "check_payment",
                "check_receipts",
                "check_refunds",
                "read_ledger",
            }
            assert {r["name"] for r in invoked if r["ok"]} == reads | {
                "propose_action",
                "request_approval",
            }
            cited = set(json.loads(action["citations"]))
            assert {e["source"] for e in evidence if e["id"] in cited} == reads
        assert ui.post(f"/api/integrity/actions/{aid}/execute").status_code == 403
        post(
            f"integrity/actions/{aid}/decision",
            revision=action["revision"],
            digest=action["digest"],
            approve=True,
        )
        assert post(f"integrity/actions/{aid}/execute") == {"result": "verified"}
        assert ui.post(f"/api/integrity/actions/{aid}/execute").status_code == 403
        assert post("payments/operations/demo-intent/refresh")["receipt"] == "verified"
        with connection(source) as db:
            assert db.execute(
                "SELECT count(*),sum(delta_kopecks) FROM internal_ledger"
            ).fetchone()[:] == (1, 50000)
            assert (
                db.execute(
                    "SELECT status FROM integrity_cases WHERE id=?", (cid,)
                ).fetchone()[0]
                == "closed"
            )
        methods = [n for n, _ in provider.calls]
        assert methods.count("create_payment") == 1 and {
            "get_payment",
            "get_receipts",
            "get_refunds",
        } <= set(methods)

        tid = "precheck-task"
        post(
            "economics/tasks",
            id=tid,
            customer="demo-client",
            spec={
                "kind": "classify",
                "text": "Customer requested a refund",
                "strategy": "adaptive",
                "allowed": ["openai/gpt-4o-mini", "openai/gpt-4.1-mini"],
            },
        )
        quote = post(f"economics/tasks/{tid}/quote")["routes"][0]
        assert quote["tier"] == "Economy"
        assert (
            post(f"economics/tasks/{tid}/run")
            == post(f"economics/tasks/{tid}/run")
            == {"state": "done"}
        )
        assert observed_calls == [quote["estimate"]] and router.posts == [
            quote["model"]
        ]
        with connection(budget) as db:
            totals = book.project_totals(db)
            assert (
                totals["exact"] == router.cost
                and totals["held"] == totals["unknown"] == 0
            )
            cost, charge = db.execute(
                "SELECT exact_rub,client_charge FROM econ_calls"
            ).fetchone()
            assert Decimal(cost) == Decimal("0.0012345678905") and charge == 1481482
        home = ui.get("/").text
        journal = ui.get("/journal").text
        assert "500,00 ₽" in home and "0,001235 ₽" in home
        assert (
            "demo-order" in journal
            and tid in journal
            and "0,0012345678905 ₽" in journal
        )
        detail = ui.get(
            "/economics", params={"customer": "demo-client", "selected": tid}
        )
        assert detail.status_code == 200 and tid in detail.text and cost in detail.text


def test_subnanoruble_tail_is_rounded_up():
    assert book.nano("1.0000000000000000000000000000001") == 1000000001


def test_restoring_funding_permissions_is_detected_before_new_spending(svc, tmp_path):
    saved = tmp_path / "before-limits-change.db"
    tid, _ = make(svc)
    backup(svc.db, saved)
    funding.configure(
        svc, "buyer", threshold_k=0, single_k=0, total_k=0, autopay=False, source=None
    )
    backup(saved, svc.db)
    with pytest.raises(RestoreMismatch):
        asyncio.run(svc.run(tid))
    assert svc.router.posts == []

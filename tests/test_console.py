import asyncio
import json
from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_economics import make

from ledgerpilot.ai_economics.book import nano, service_price
from ledgerpilot.ai_economics.routing import TaskSpec
from ledgerpilot.ledger.db import connection, transaction
from ledgerpilot.web.app import create_app
from ledgerpilot.web.console import journal, overview

pytest_plugins = ("test_economics",)


def test_task_markup_is_frozen_per_task_and_legacy_receipt_stays_unchanged(svc):
    tid, q = make(svc, markup_pct=0)
    assert q["routes"][0]["estimate"] == q["routes"][0]["charge_cap"]
    asyncio.run(svc.run(tid))
    other, _ = make(svc, markup_pct=35)
    asyncio.run(svc.run(other))

    def charges():
        with connection(svc.db) as db:
            return [
                (r["task"], r["client_charge"])
                for r in db.execute("SELECT * FROM econ_calls ORDER BY rowid")
            ]

    cost = nano(svc.router.cost)
    assert charges() == [(tid, cost), (other, service_price(cost, 35))]
    assert asyncio.run(svc.run(tid)) == {"state": "done"}
    assert charges()[0][1] == cost
    legacy, _ = make(svc)
    with transaction(svc.db) as db:
        db.execute(
            "UPDATE econ_tasks SET spec=json_remove(spec,'$.markup_pct') WHERE id=?",
            (legacy,),
        )
    with connection(svc.db) as db:
        raw = json.loads(svc.get(db, legacy)["spec"])
    assert svc.create("buyer", TaskSpec(**raw), legacy) == legacy
    asyncio.run(svc.run(legacy))
    assert charges()[-1] == (legacy, service_price(cost, 20))
    with pytest.raises(ValidationError):
        TaskSpec(**raw, markup_pct=-1)


def test_overview_counts_payment_once_and_excludes_an_undated_payment(svc):
    with transaction(svc.source) as db:
        pid = db.execute("SELECT id FROM payments").fetchone()[0]
        for _ in range(2):
            db.execute(
                "INSERT INTO audit_events(shop_id,action,object_id) VALUES (?,'payments.pending.succeeded',?)",
                (svc.gateway.shop, pid),
            )
        db.execute(
            "INSERT INTO payments VALUES (?,'no-date',NULL,'succeeded',12345,NULL)",
            (svc.gateway.shop,),
        )
    tid, _ = make(svc)
    asyncio.run(svc.run(tid))
    report = overview(svc, 7, "buyer")
    assert (
        report["paid"] == 50000 and report["unplaced"] == 1 and report["points"] == []
    )
    assert report["ai_cost"] == Decimal(svc.router.cost)
    assert report["usage"][0]["task"] == tid


def test_pages_protect_private_data_and_probes_only_emit_safe_results(svc):
    with patch("ledgerpilot.web.payments.YooKassa", return_value=svc.gateway):
        app = create_app(svc.settings)
    headers = {"X-LedgerPilot-Operator": "1"}
    with TestClient(
        app, client=("127.0.0.1", 31000), base_url="http://localhost"
    ) as local:
        assert local.get("/journal").status_code == 200
        assert local.get("/integrations").status_code == 200
        assert local.post("/api/integrations/router-rest/check").status_code == 403
        assert (
            local.post("/api/integrations/yoo-rest/check", headers=headers).json()[
                "state"
            ]
            == "unconfigured"
        )
        with patch(
            "ledgerpilot.web.console.probe",
            side_effect=RuntimeError("private-provider-diagnostic"),
        ):
            reply = local.post("/api/integrations/router-rest/check", headers=headers)
            assert (
                reply.json()["state"] == "unavailable"
                and "private-provider-diagnostic" not in reply.text
            )
        assert local.get("/api/economics/tasks/missing/recheck").status_code == 405
    with TestClient(
        app, client=("192.0.2.1", 31000), base_url="http://localhost"
    ) as remote:
        for path in (
            "/",
            "/journal",
            "/integrations",
            "/economics",
            "/payments",
            "/integrity",
            "/api/payments/ledger",
        ):
            assert remote.get(path).status_code == 403


def test_journal_does_not_render_provider_payload(svc):
    from ledgerpilot.payment_integrity.cases import evidence

    with transaction(svc.source) as db:
        db.execute(
            """INSERT INTO integrity_cases(shop_id,order_id,kind,severity,certainty,impact,status,revision,digest)
                      VALUES (?,'order','missing_credit','high','confirmed',50000,'open',1,'local')""",
            (svc.gateway.shop,),
        )
        c = db.execute("SELECT * FROM integrity_cases").fetchone()
        rid = db.execute(
            "INSERT INTO investigation_runs(shop_id,case_id,revision,model,status) VALUES (?,?,1,'offline','error')",
            (svc.gateway.shop, c["id"]),
        ).lastrowid
        evidence(db, c, "check_refunds", [], rid)
        evidence(
            db,
            c,
            "tool_call",
            {
                "name": "untrusted-provider-content",
                "ok": False,
                "raw": "private-reply",
                "latency_ms": 18,
            },
            rid,
        )
        evidence(
            db,
            c,
            "run_error",
            {"category": ["HTTP 503"], "reply": "private-reply"},
            rid,
        )
        view = journal(db, svc.gateway.shop, rid)
        assert "private-reply" not in str(
            view
        ) and "untrusted-provider-content" not in str(view)
        assert view["events"][-1]["error"] == "HTTP 503"
        with pytest.raises(KeyError):
            journal(db, "another-shop", rid)


def test_legacy_payment_without_intention_cannot_create_another_checkout(svc):
    from ledgerpilot.payment_integrity.operations import issue, order

    order(svc.source, svc.gateway, "legacy", "buyer", "1")
    with transaction(svc.source) as db:
        db.execute(
            "INSERT INTO payments VALUES (?,'past-payment','legacy','succeeded',100,NULL)",
            (svc.gateway.shop,),
        )
    before = len(svc.gateway.calls)
    with pytest.raises(ValueError, match="уже зарегистрирован"):
        asyncio.run(issue(svc.source, svc.gateway, "legacy", "again", confirmed=True))
    assert len(svc.gateway.calls) == before
    with patch("ledgerpilot.web.payments.YooKassa", return_value=svc.gateway):
        app = create_app(svc.settings)
    with TestClient(
        app, client=("127.0.0.1", 31000), base_url="http://localhost"
    ) as local:
        page = local.get("/payments?order=legacy")
        assert "Платёж · Оплачено" in page.text and 'id="checkout"' not in page.text


def test_console_lists_wallets_from_registered_source_when_opening_other_database(
    svc, tmp_path
):
    from ledgerpilot.ai_economics.tasks import Tasks
    from ledgerpilot.ledger.db import migrate
    from ledgerpilot.payment_integrity.operations import bind_shop, order

    make(svc)
    other = tmp_path / "other.db"
    migrate(other)
    bind_shop(other, svc.gateway)
    order(other, svc.gateway, "new-order", "unregistered", "1")
    cfg = svc.settings.model_copy(update={"ledgerpilot_db": other})
    service = Tasks(cfg, svc.gateway, svc.router)
    report = overview(service, 14, "")
    assert (
        report["customer"] == "buyer"
        and report["w"]["paid_k"] == 50000
        and "unregistered" not in report["clients"]
    )
    with patch("ledgerpilot.web.payments.YooKassa", return_value=svc.gateway):
        app = create_app(cfg)
    with TestClient(
        app, client=("127.0.0.1", 31000), base_url="http://localhost"
    ) as local:
        assert local.get("/").status_code == 200
        assert 'data-customer="buyer"' in local.get("/economics").text
        unregistered = local.get("/economics?customer=unregistered")
        assert (
            "Клиента нет в закреплённом реестре" in unregistered.text
            and 'id="create"' not in unregistered.text
        )

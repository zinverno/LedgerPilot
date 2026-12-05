import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from test_payments import Fake, check, checked_payment

from ledgerpilot.ai_economics import book, funding
from ledgerpilot.ai_economics.routing import TaskSpec, routes
from ledgerpilot.ai_economics.tasks import Tasks
from ledgerpilot.config import Settings
from ledgerpilot.integrations.economics import TIERS, endpoint
from ledgerpilot.ledger.db import connection, migrate, transaction
from ledgerpilot.payment_integrity.operations import bind_shop, order
from ledgerpilot.payment_integrity.reconcile import reconcile

run = asyncio.run
MODELS = list(TIERS)


class OfflineRouter:
    def __init__(self):
        self.posts = []
        self.results = {}
        self.timeout = False
        self.bad = False
        self.cost = "0.0012345678905"
        self.rate = "0.00002"
        self.balance_value = 3000
        self.missing = False
        self.reply_headers = {}

    def data(self, model):
        return {
            "id": model,
            "architecture": {
                "input_modalities": ["text"],
                "output_modalities": ["text"],
            },
            "endpoints": [
                {
                    "tag": "openai",
                    "status": 0,
                    "supported_parameters": ["tools"],
                    "context_length": 128000,
                    "max_completion_tokens": 4096,
                    "pricing": {"prompt": self.rate, "completion": "0.00008"},
                    "pricing_units": {"prompt": "token", "completion": "token"},
                }
            ],
        }

    async def catalog(self):
        return [endpoint(self.data(m), m) for m in MODELS]

    async def balance(self):
        return Decimal(self.balance_value)

    async def top_up_link(self):
        return "https://routerai.ru/"

    @asynccontextmanager
    async def http(self):
        def handle(req):
            path = req.url.path
            if path.endswith("/endpoints"):
                model = path.split("/models/")[1].removesuffix("/endpoints")
                d = self.data(model)
            elif path.endswith("/credits"):
                d = {"credits": self.balance_value}
            elif path.endswith("/key"):
                d = {"disabled": False, "limit_remaining": 3000}
            elif path.endswith("/generation"):
                if self.missing:
                    return httpx.Response(503)
                gen = req.url.params["id"]
                d = {"id": gen, "model": self.results[gen], "total_cost": self.cost}
            else:
                body = json.loads(req.content)
                self.posts.append(body["model"])
                if self.timeout:
                    raise httpx.ReadTimeout("offline")
                gen = uuid4().hex
                self.results[gen] = body["model"]
                msg = {
                    "content": json.dumps({"evidence": "refund", "label": "refund"})
                    if not self.bad or len(self.posts) > 1
                    else "{}"
                }
                return httpx.Response(
                    200,
                    headers=self.reply_headers,
                    json={
                        "id": gen,
                        "usage": {
                            "cost": "0",
                            "prompt_tokens": 12,
                            "completion_tokens": 9,
                        },
                        "choices": [{"message": msg}],
                    },
                )
            return httpx.Response(200, json={"data": d})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as h:
            yield h


@pytest.fixture
def svc(tmp_path):
    p = Fake()
    src = tmp_path / "shop.db"
    migrate(src)
    bind_shop(src, p)
    order(src, p, "order", "buyer", "500.00")
    checked_payment((src, p))
    run(reconcile(src, p, "intent"))
    order(src, p, "empty", "empty", "1.00")
    s = Settings(
        _env_file=None,
        ledgerpilot_db=src,
        ledgerpilot_investigator_budget_db=tmp_path / "global.db",
        ledgerpilot_lp04_approved=True,
        routerai_api_key=SecretStr("offline"),
    )
    service = Tasks(s, p, OfflineRouter())
    service.initialize()
    return service


def make(s, customer="buyer", **overrides):
    args = {"kind": "classify", "text": "refund", "allowed": MODELS[:2]}
    args.update(overrides)
    tid = s.create(customer, TaskSpec(**args), uuid4().hex)
    return tid, run(s.quote(tid))


def test_quote_confirmed_cost_replay(svc):
    tid, q = make(svc)
    assert q["routes"][0]["model"] == MODELS[0]
    assert run(svc.run(tid)) == run(svc.run(tid)) == {"state": "done"}
    with transaction(svc.db) as db:
        w = book.account(db, svc.source, svc.gateway, "buyer")
        assert (
            w["paid_k"] == 50000
            and w["held"] == 0
            and w["revenue"] == 1481482
            and w["available"] == 500 * 10**9 - 1481482
        )
        assert book.project_totals(db)["exact"] == svc.router.cost
    assert len(svc.router.posts) == 1


def test_adaptive_escalates_on_contract_failure(svc):
    svc.router.bad = True
    tid, _ = make(svc)
    assert run(svc.run(tid))["state"] == "done"
    assert svc.router.posts == MODELS[:2]
    with connection(svc.db) as db:
        assert [
            r[0] for r in db.execute("SELECT valid FROM econ_calls ORDER BY ordinal")
        ] == [0, 1]


def test_timeout_and_metadata_retry(svc):
    tid, _ = make(svc)
    svc.router.timeout = True
    with pytest.raises(httpx.ReadTimeout):
        run(svc.run(tid))
    assert run(svc.recheck(tid))["state"] == "unknown"
    assert run(svc.run(tid))["state"] == "unknown"
    with connection(svc.db) as db:
        assert book.project_totals(db)["held"] > 0
    svc.router.timeout = False
    svc.router.missing = True
    other, _ = make(svc)
    with pytest.raises(httpx.HTTPStatusError):
        run(svc.run(other))
    svc.router.missing = False
    assert run(svc.recheck(other)) == {"state": "done"}
    assert len(svc.router.posts) == 2


def test_conflicting_generation_ids_keep_reserve_for_operator_review(svc):
    tid, _ = make(svc)
    svc.router.reply_headers = {"x-generation-id": "different-generation"}
    with pytest.raises(ValueError, match="Конфликт идентификаторов"):
        run(svc.run(tid))
    assert run(svc.recheck(tid)) == {"state": "unknown", "operator_review": True}
    assert run(svc.run(tid)) == {"state": "unknown"}
    with connection(svc.db) as db:
        assert book.project_totals(db)["held"] > 0
    assert len(svc.router.posts) == 1


def test_tariff_balance_overrun(svc):
    tid, _ = make(svc)
    svc.router.rate = "0.00003"
    with pytest.raises(ValueError):
        run(svc.run(tid))
    run(svc.quote(tid))
    svc.router.balance_value = 0
    with pytest.raises(ValueError):
        run(svc.run(tid))
    assert not svc.router.posts
    svc.router.balance_value = 10
    svc.router.cost = "2.100000000010"
    assert run(svc.run(tid))["state"] == "done"
    other, _ = make(svc)
    with pytest.raises(PermissionError):
        run(svc.run(other))
    with connection(svc.db) as db:
        assert book.project_totals(db)["exact"] == "2.100000000010"
        assert book.project_totals(db)["held"] == 0


def test_concurrent_same_task_and_limits(svc):
    tid, _ = make(svc)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: run(svc.run(tid)), range(4)))
    assert len(svc.router.posts) == 1
    with transaction(svc.db) as db:
        db.execute(
            "UPDATE budgets SET limit_nanorub=used.used_nanorub FROM budget_usage used WHERE budgets.shop_id=used.shop_id AND budgets.shop_id='lp04'"
        )
    with pytest.raises(ValueError):
        make(svc)
    assert len(svc.router.posts) == 1


def test_shortfall_and_confirmed_funding(svc):
    tid, q = make(svc, "empty")
    assert (
        q["state"] == "funding"
        and run(svc.run(tid))["state"] == "funding"
        and not svc.router.posts
    )
    with transaction(svc.db) as db:
        t = svc.get(db, tid)
        f = funding.propose(db, t, "payment")
        assert f["amount_k"] == (q["needed"] + 10**7 - 1) // 10**7
        with pytest.raises(PermissionError):
            funding.propose(db, t, "autopay")
    auth = {
        "amount_k": f["amount_k"],
        "version": f["version"],
        "kind": "payment",
        "email": "example@example.org",
        "confirmed": True,
    }
    with pytest.raises(PermissionError):
        run(funding.authorize(svc, tid, f["id"], **dict(auth, amount_k=9000)))
    op = run(funding.authorize(svc, tid, f["id"], **auth))
    assert op["state"] == "linked"
    assert run(funding.verify(svc, tid, f["id"]))["state"] == "waiting"
    pid = list(svc.gateway.payments)[-1]
    svc.gateway.payments[pid]["status"] = "succeeded"
    svc.gateway.receipts.append(check("fresh", "payment", pid, f["amount_k"]))
    assert (
        run(funding.verify(svc, tid, f["id"]))
        == run(funding.verify(svc, tid, f["id"]))
        == {"state": "paid"}
    )
    run(svc.quote(tid))
    assert run(svc.run(tid))["state"] == "done"
    assert len(svc.router.posts) == 1


def test_copy_stale_wallet_and_revocation(svc, tmp_path):
    tid, _ = make(svc, "empty")
    with transaction(svc.db) as db:
        f = funding.propose(db, svc.get(db, tid), "invoice")
    funding.configure(
        svc, "empty", threshold_k=0, single_k=0, total_k=0, autopay=False, source=None
    )
    with pytest.raises(PermissionError):
        run(
            funding.authorize(
                svc,
                tid,
                f["id"],
                amount_k=f["amount_k"],
                version=f["version"],
                kind="invoice",
                email="e@x.org",
                confirmed=True,
            )
        )
    copy = tmp_path / "copy.db"
    with connection(svc.source, readonly=True) as src, connection(copy) as dst:
        src.backup(dst)
    with transaction(copy) as db:
        db.execute("UPDATE order_credits SET amount_kopecks=100000")
    with transaction(svc.db) as db:
        assert book.account(db, copy, svc.gateway, "buyer")["paid_k"] == 50000


def test_threshold_proposal_and_cap_revocation(svc):
    funding.configure(
        svc,
        "buyer",
        threshold_k=50001,
        single_k=100,
        total_k=100,
        autopay=False,
        source=None,
    )
    tid, q = make(svc)
    assert q["state"] == "quoted"
    with connection(svc.db) as db:
        offer = db.execute(
            "SELECT amount_k,state FROM econ_funding WHERE task=?", (tid,)
        ).fetchone()
        assert 1 < offer[0] < 100 and offer[1] == "proposed"
    funding.configure(
        svc,
        "buyer",
        threshold_k=0,
        single_k=100,
        total_k=100,
        autopay=False,
        source=None,
    )
    with connection(svc.db) as db:
        assert (
            db.execute(
                "SELECT state FROM econ_funding WHERE task=?", (tid,)
            ).fetchone()[0]
            == "stale"
        )


def test_reconcile_same_generation_concurrently(svc):
    t, _ = make(svc)
    svc.router.missing = True
    with pytest.raises(httpx.HTTPStatusError):
        run(svc.run(t))
    svc.router.missing = False
    with ThreadPoolExecutor(4) as pool:
        states = list(pool.map(lambda _: run(svc.recheck(t))["state"], range(4)))
    assert states == ["done"] * 4 and len(svc.router.posts) == 1
    with connection(svc.db) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM audit_events WHERE action='budget.settled'"
            ).fetchone()[0]
            == 1
        )


def test_filtering_quality_and_global_cross_stage(svc):
    from ledgerpilot.ai_economics.routing import validate_result

    spec = TaskSpec(
        kind="extract", text="invoice 20.25 RUB", allowed=MODELS[:2], tools=True
    )
    cards = run(svc.router.catalog())
    cards[1]["context"] = 4
    cards[0]["tools"] = False
    with pytest.raises(ValueError):
        routes(spec, cards)
    msg = {
        "tool_calls": [
            {
                "function": {
                    "name": "submit_result",
                    "arguments": json.dumps(
                        {"evidence": "20.25 RUB", "amount": "0.25", "currency": "RUB"}
                    ),
                }
            }
        ]
    }
    assert validate_result(spec, msg) is None
    tid, _ = make(svc)
    # Concurrent workers in another stage already reserved its full allowance.
    with transaction(svc.db) as db:
        from ledgerpilot.ai_economics import reserve_in

        reserve_in(db, "lp03", "pending", book.STAGES["lp03"])
    svc.router.balance_value = 100
    with pytest.raises(ValueError):
        run(svc.run(tid))
    assert not svc.router.posts
    with connection(svc.db) as db:
        assert book.project_totals(db)["held"] == book.STAGES["lp03"]


def test_refund_reduces_client_wallet_without_provider_transfer(svc):
    from ledgerpilot.payment_integrity.operations import issue

    t, _ = make(svc)
    run(svc.run(t))
    pid = next(iter(svc.gateway.payments))
    op = run(
        issue(
            svc.source,
            svc.gateway,
            "order",
            "refund",
            kind="refund",
            source=pid,
            rubles="125.00",
            confirmed=True,
        )
    )
    rid = op["provider_id"]
    svc.gateway.refunds[rid]["status"] = "succeeded"
    svc.gateway.receipts.append(check("refund", "refund", rid, 12500))
    run(reconcile(svc.source, svc.gateway, "refund"))
    with transaction(svc.db) as db:
        w = book.account(db, svc.source, svc.gateway, "buyer")
        assert (
            w["refund_k"] == 12500 and w["liability"] == 375 * book.NANO - w["revenue"]
        )
        assert book.project_totals(db)["exact"] == svc.router.cost


def test_escalation_waits_for_funding_then_resumes(svc):
    # Enough for attempt one, short of the higher second route after a bad result.
    with transaction(svc.source) as db:
        db.execute(
            "UPDATE order_credits SET amount_kopecks=6 WHERE customer_id='buyer'"
        )
    svc.router.bad = True
    svc.router.data_original = svc.router.data

    def higher_price(model):
        data = svc.router.data_original(model)
        if model == MODELS[1]:
            data["endpoints"][0]["pricing"]["prompt"] = "0.00006"
        return data

    svc.router.data = higher_price
    tid, q = make(svc)
    assert q["state"] == "quoted" and run(svc.run(tid))["state"] == "funding"
    with connection(svc.db) as db:
        f = db.execute("SELECT * FROM econ_funding WHERE task=?", (tid,)).fetchone()
    run(
        funding.authorize(
            svc,
            tid,
            f["id"],
            amount_k=f["amount_k"],
            version=f["version"],
            kind=f["kind"],
            email="test@example.org",
            confirmed=True,
        )
    )
    pid = list(svc.gateway.payments)[-1]
    svc.gateway.payments[pid]["status"] = "succeeded"
    svc.gateway.receipts.append(check("resume-check", "payment", pid, f["amount_k"]))
    assert run(funding.verify(svc, tid, f["id"]))["state"] == "paid"
    assert run(svc.quote(tid))["routes"][0]["model"] == MODELS[1]
    assert run(svc.run(tid))["state"] == "done"
    assert svc.router.posts == MODELS[:2]


def test_interrupted_funding_handoff_requires_same_confirmation(svc, monkeypatch):
    tid, _ = make(svc, "empty")
    with connection(svc.db) as db:
        f = dict(
            db.execute("SELECT * FROM econ_funding WHERE task=?", (tid,)).fetchone()
        )
    params = {
        "amount_k": f["amount_k"],
        "version": f["version"],
        "kind": f["kind"],
        "email": "test@example.org",
        "confirmed": True,
    }
    original = funding.issue

    async def crash(*args, **kwargs):
        raise RuntimeError("interrupted before intent")

    monkeypatch.setattr(funding, "issue", crash)
    with pytest.raises(RuntimeError):
        run(funding.authorize(svc, tid, f["id"], **params))
    assert run(funding.verify(svc, tid, f["id"]))["operator_review"]
    monkeypatch.setattr(funding, "issue", original)
    with pytest.raises(PermissionError):
        run(
            funding.authorize(
                svc, tid, f["id"], **dict(params, email="other@example.org")
            )
        )
    before = len(svc.gateway.payments)
    assert run(funding.authorize(svc, tid, f["id"], **params))["state"] == "linked"
    assert len(svc.gateway.payments) == before + 1
    with pytest.raises(PermissionError):
        run(funding.authorize(svc, tid, f["id"], **params))


def test_global_limit_is_shared_across_stage_and_process(svc):
    from ledgerpilot.ai_economics import reserve_in

    with transaction(svc.db) as db:
        db.execute("INSERT INTO shops VALUES ('other','Existing allocation',0)")
        db.execute("INSERT INTO budgets VALUES ('other',?)", (2500 * book.NANO,))
        reserve_in(db, "other", "outside", 2500 * book.NANO)
        reserve_in(db, "lp03", "operator", 100 * book.NANO)
        reserve_in(db, "lp04", "pilot", 400 * book.NANO - 1)
    tid, _ = make(svc)
    with pytest.raises(ValueError):
        run(svc.run(tid))
    assert not svc.router.posts
    with connection(svc.db) as db:
        assert book.project_totals(db)["used"] == book.PROJECT - 1


def test_funding_cumulative_and_autopay_mandate(svc):
    from ledgerpilot.payment_integrity.operations import mandate

    pid = next(iter(svc.gateway.payments))
    mandate(svc.source, svc.gateway, pid, "buyer", "5", consent=True)
    # A large buffer creates an optional funding offer for a currently funded client.
    funding.configure(
        svc,
        "buyer",
        threshold_k=50001,
        single_k=10,
        total_k=10,
        autopay=True,
        source=pid,
    )
    tid, _ = make(svc)
    with transaction(svc.db) as db:
        w = book.account(db, svc.source, svc.gateway, "buyer")
        f = funding.propose(db, svc.get(db, tid), "autopay", w["available"])
    assert f["source"] == pid and f["kind"] == "autopay"
    run(
        funding.authorize(
            svc,
            tid,
            f["id"],
            amount_k=f["amount_k"],
            version=f["version"],
            kind="autopay",
            email="a@b.org",
            confirmed=True,
        )
    )
    other, _ = make(svc)
    with transaction(svc.db) as db:
        assert (
            funding.propose(db, svc.get(db, other), "invoice", w["available"]) is None
        )
    funding.configure(
        svc,
        "buyer",
        threshold_k=50001,
        single_k=10,
        total_k=10,
        autopay=False,
        source=None,
    )
    with transaction(svc.db) as db, pytest.raises(PermissionError):
        funding.propose(db, svc.get(db, other), "autopay", w["available"])


def test_adaptive_complex_preference_respects_wallet(svc):
    spec = TaskSpec(kind="extract", text="42 RUB", allowed=MODELS[:2])
    cards = run(svc.router.catalog())
    cards[1]["prompt"] = "0.00012"
    assert routes(spec, cards)[0]["model"] == MODELS[1]
    econ = routes(spec, [cards[0]])[0]
    assert routes(spec, cards, available=econ["charge_cap"])[0]["model"] == MODELS[0]


def process_claim(args):
    path, shop, client = args
    try:
        with transaction(Path(path)) as db:
            book.claim(
                db,
                stage="lp04",
                key="shared-request",
                shop=shop,
                customer=client,
                model=MODELS[0],
                estimate=50,
                provider=book.PROJECT,
                available=0,
            )
        return True
    except ValueError:
        return False


def test_processes_share_single_claim(svc):
    from concurrent.futures import ProcessPoolExecutor

    make(svc)
    with ProcessPoolExecutor(3) as pool:
        successes = list(
            pool.map(process_claim, [(str(svc.db), svc.gateway.shop, "buyer")] * 3)
        )
    assert successes.count(True) == 1
    with connection(svc.db) as db:
        assert book.project_totals(db)["held"] == 50


def test_investigator_reads_metadata_and_reuses_paid_round_across_copy(
    svc, tmp_path, monkeypatch
):
    from ledgerpilot.integrations.investigator_model import RouterModel

    with transaction(svc.source) as db:
        cid = db.execute(
            """INSERT INTO integrity_cases(shop_id,order_id,kind,severity,certainty,impact,status,revision,digest)
          VALUES (?,'order','receipt','medium','suspected',50000,'open',1,'local-fixture')""",
            (svc.gateway.shop,),
        ).lastrowid
        rid = db.execute(
            "INSERT INTO investigation_runs(shop_id,case_id,revision,model,status) VALUES (?,?,1,?,'running')",
            (svc.gateway.shop, cid, MODELS[0]),
        ).lastrowid
    other = tmp_path / "replay.db"
    with connection(svc.source, readonly=True) as src, connection(other) as dest:
        src.backup(dest)
    base = httpx.AsyncClient
    sent = []

    def answer(req):
        if req.method == "POST":
            sent.append("paid")
            return httpx.Response(
                200,
                json={
                    "id": "local-gen",
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "cost": 0},
                },
            )
        if req.url.path.endswith("/credits"):
            data = {"credits": 100}
        elif req.url.path.endswith("/key"):
            data = {"disabled": False, "limit_remaining": 100}
        elif req.url.path.endswith("/generation"):
            data = {
                "id": "local-gen",
                "model": MODELS[0],
                "total_cost": "0.123456789012",
            }
        else:
            data = svc.router.data(MODELS[0])
        return httpx.Response(200, json={"data": data})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: base(**dict(kwargs, transport=httpx.MockTransport(answer))),
    )
    svc.settings.ledgerpilot_lp03_approved = True
    model = RouterModel(svc.settings, svc.gateway)
    run(model.preflight())
    assert (
        run(model.complete(svc.source, rid, [], []))
        == run(model.complete(other, rid, [], []))
        == {"content": "ok"}
    )
    with transaction(svc.db) as db:
        assert book.project_totals(db)["exact"] == "0.123456789012"
        assert (
            book.account(db, svc.source, svc.gateway, "buyer")["available"]
            == 500 * book.NANO - 123456790
        )
    # Restart between the budget commit and the shop journal update.
    with transaction(svc.source) as db:
        db.execute("UPDATE model_calls SET status='unknown',exact_cost_rub=NULL WHERE run_id=?", (rid,))
    assert run(model.complete(svc.source, rid, [], [])) == {"content": "ok"}
    with connection(svc.source, readonly=True) as db:
        assert db.execute("SELECT status,exact_cost_rub FROM model_calls WHERE run_id=?", (rid,)).fetchone()[:] == (
            "billed", "0.123456789012"
        )
    assert sent == ["paid"]


def test_invoice_proposal_runs_through_lp02(svc):
    tid, _ = make(svc, "empty")
    with transaction(svc.db) as db:
        f = funding.propose(db, svc.get(db, tid), "invoice")
    created = run(
        funding.authorize(
            svc,
            tid,
            f["id"],
            amount_k=f["amount_k"],
            version=f["version"],
            kind="invoice",
            email="a@b.org",
            confirmed=True,
        )
    )
    assert created["state"] == "linked" and len(svc.gateway.invoices) == 1
    assert run(funding.verify(svc, tid, f["id"]))["state"] == "waiting"


def test_database_rejects_reserve_for_another_client(svc):
    import sqlite3

    tid, _ = make(svc)
    with pytest.raises(sqlite3.IntegrityError), transaction(svc.db) as db:
        book.account(db, svc.source, svc.gateway, "empty")
        book.claim(
            db,
            stage="lp04",
            key="wrong-wallet",
            shop=svc.gateway.shop,
            customer="empty",
            available=0,
            model=MODELS[0],
            estimate=5,
            provider=book.PROJECT,
            tid=tid,
        )
    with connection(svc.db) as db:
        assert not db.execute(
            "SELECT 1 FROM reservations WHERE id='wrong-wallet'"
        ).fetchone()

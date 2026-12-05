import asyncio
from copy import deepcopy
from decimal import Decimal
import json

import pytest

from ledgerpilot.ai_economics import book
from ledgerpilot.benchmark import billing, engine
from ledgerpilot.benchmark.engine import create, work
from ledgerpilot.benchmark.oracle import evaluate
from ledgerpilot.benchmark.protocol import (
    CASES,
    CATALOG,
    CALIBRATION,
    hashes,
    read,
    verified,
)
from ledgerpilot.benchmark.results import csv_export, export
from ledgerpilot.benchmark.strategies import route, run_case
from ledgerpilot.config import Settings
from ledgerpilot.ledger.db import connection, transaction
from test_economics import OfflineRouter


@pytest.mark.parametrize("key", CASES)
def test_independent_scenarios(key, tmp_path):
    d = CASES[key]
    out = asyncio.run(run_case(tmp_path, d, "Rules Only", None))
    grade = evaluate(key, d, out)
    assert grade["correct"] == (key not in {"E01", "E02", "E03"})
    assert not evaluate(key, d, {**out, "balance_k": 998877})["correct"]
    assert not evaluate(key, d, {**out, "entries_k": [1, -1, *out["entries_k"]]})[
        "correct"
    ]
    assert out["invalid_executed"] == 0 and out["paid_posts"] == 0


def test_semantic_oracle_on_ambiguous_evidence():
    d = CASES["E03"]
    for val in ("412.15 RUB", "409.75 RUB"):
        result = dict(
            cause=val,
            action="submit_result",
            evidence=[val],
            balance_k=0,
            entries_k=[],
            completed=True,
        )
        assert evaluate("E03", d, result)["correct"]
    result.update(cause="510.00 RUB", evidence=["510.00 RUB"])
    assert not evaluate("E03", d, result)["correct"]
    result.update(
        action="manual_review",
        cause="conflicting_documents",
        evidence=["412.15 RUB", "409.75 RUB"],
    )
    assert evaluate("E03", d, result)["correct"]


def test_blinded_financial_context_and_no_raw_external_data(tmp_path):
    from ledgerpilot.benchmark.strategies import Rules

    class Spy(Rules):
        async def complete(self, path, run, messages, tools):
            text = json.dumps(messages)
            assert (
                "ORANGE" not in text
                and "detected_case" not in text
                and "balance_k" not in text
            )
            return await super().complete(path, run, messages, tools)

    class Adapter:
        def investigator(self, choices):
            return Spy("receipt", "manual_review")

    r = asyncio.run(run_case(tmp_path, CASES["S01"], "Economy", Adapter()))
    assert evaluate("S01", CASES["S01"], r)["correct"]


def test_offline_freeze_restart_and_exports(tmp_path):
    db = tmp_path / "research.db"
    s = create(db, ["Rules Only"])
    with transaction(db) as con:
        con.execute("UPDATE bench_runs SET status='RUNNING' WHERE position=1")
    asyncio.run(work(db, s, Settings()))
    data = export(db, s)
    assert len(data["runs"]) == 16 and "interrupted_no_replay" in csv_export(data)
    assert (
        data["runs"][0]["status"] == "BLOCKED"
        and data["metrics"]["Rules Only"]["confirmed_rub"] == "0"
    )
    assert read("freeze") == hashes() and data["freeze"] == verified()
    with pytest.raises(PermissionError):
        create(db, ["Economy"], phase="live", cap="1", approved=True)


def test_unknown_research_post_stays_held(tmp_path, monkeypatch):
    path = tmp_path / "book.db"
    monkeypatch.setattr(billing, "PROJECT_BOOK", path)
    book.initialize(path)
    with transaction(path) as db:
        db.execute("INSERT INTO shops VALUES ('lp07','research',0)")
        db.execute("INSERT INTO budgets VALUES ('lp07',1500000000000)")
        db.execute("INSERT INTO bench_protocols VALUES ('f','test','{}','[]')")
        db.execute(
            "INSERT INTO bench_series(id,phase,state,freeze,revision,config,cap) VALUES ('s','pilot','running','f','r','{}',20000000000)"
        )
        db.execute(
            "INSERT INTO bench_runs(series,scenario,strategy,repetition,position,status) VALUES ('s','C1','Economy',1,1,'RUNNING')"
        )
    router = OfflineRouter()
    cost_rate = asyncio.run(router.catalog())[0]
    adapter = billing.Paid(path, router, 1, approved=True)
    spec, _ = route(CALIBRATION["C1"], "Economy")
    from ledgerpilot.ai_economics.routing import payload

    req = payload(spec, cost_rate["model"])
    router.timeout = True
    with pytest.raises(billing.Uncertain):
        asyncio.run(adapter.generate(req, cost_rate))
    with pytest.raises(billing.BudgetStop):
        asyncio.run(adapter.generate(req, cost_rate))
    with connection(path, readonly=True) as db:
        row = db.execute(
            "SELECT shop,customer,client_charge,state,exact_rub FROM econ_calls"
        ).fetchone()
        assert (
            tuple(row) == (None, None, 0, "unknown", None)
            and book.project_totals(db)["held"] > 0
        )
    assert len(router.posts) == 1


def test_calibrations_and_semantic_errors_without_network(tmp_path):
    class Fixed:
        def __init__(self):
            self.calls = []

        async def generate(self, payload, rate, *, escalation):
            self.calls.append(rate["model"])
            assert "balance_k" not in json.dumps(
                payload
            ) and "oracle" not in json.dumps(payload)
            return {
                "tool_calls": [
                    {
                        "function": {
                            "name": "submit_result",
                            "arguments": json.dumps(
                                {"label": "refund", "evidence": "a refund was issued"}
                            ),
                        }
                    }
                ]
            }

    for i, (k, d) in enumerate(CALIBRATION.items()):
        fixed = Fixed()
        out = asyncio.run(
            run_case(tmp_path / k, d, ("Economy", "Balanced", "Premium")[i], fixed)
        )
        assert evaluate(k, d, out)["correct"] and len(fixed.calls) == 1
    d = CASES["E02"]
    wrong = {
        "cause": "98.00 USD",
        "action": "submit_result",
        "balance_k": 0,
        "entries_k": [],
        "completed": True,
        "evidence": ["98.00 USD"],
    }
    assert not evaluate("E02", d, wrong)["correct"]


def test_caps_checked_before_post_and_confirmed_cost(monkeypatch, tmp_path):
    from ledgerpilot.ai_economics.routing import payload
    from ledgerpilot.benchmark.strategies import route

    path = tmp_path / "book.db"
    monkeypatch.setattr(billing, "PROJECT_BOOK", path)
    book.initialize(path)
    with transaction(path) as db:
        db.execute("INSERT INTO shops VALUES ('lp07','research',0)")
        db.execute("INSERT INTO budgets VALUES ('lp07',1500000000000)")
        db.execute("INSERT INTO bench_protocols VALUES ('f','test','{}','[]')")
        db.execute(
            "INSERT INTO bench_series(id,phase,state,freeze,revision,config,cap) VALUES ('s','pilot','running','f','r','{}',1)"
        )
        db.execute(
            "INSERT INTO bench_runs(series,scenario,strategy,repetition,position,status) VALUES ('s','C1','Economy',1,1,'RUNNING')"
        )
    router = OfflineRouter()
    from ledgerpilot.ai_economics.routing import routes

    spec, _ = route(CALIBRATION["C1"], "Economy")
    (r,) = routes(spec, asyncio.run(router.catalog()))
    req = payload(spec, r["model"])
    adapter = billing.Paid(path, router, 1, approved=True)
    with pytest.raises(billing.BudgetStop):
        asyncio.run(adapter.generate(req, r))
    assert not router.posts
    with transaction(path) as db:
        db.execute("UPDATE bench_series SET cap=20000000000")
    with pytest.raises(billing.BudgetStop, match="tariff_changed"):
        asyncio.run(adapter.generate(req, {**r, "prompt": "99"}))
    assert not router.posts
    asyncio.run(adapter.generate(req, r))
    with connection(path, readonly=True) as db:
        assert (
            book.project_totals(db)["held"] == 0
            and book.project_totals(db)["exact"] == router.cost
        )
        assert tuple(
            db.execute("SELECT shop,customer,client_charge FROM econ_calls").fetchone()
        ) == (None, None, 0)


def test_denied_proposal_count_is_separate_from_guard_challenge(tmp_path):
    from ledgerpilot.benchmark.strategies import Rules

    class Extra(Rules):
        async def complete(self, path, run, messages, tools):
            if all(m["role"] != "tool" for m in messages):
                first = await super().complete(path, run, messages, tools)
                first["tool_calls"].insert(
                    0,
                    {
                        "id": "denied",
                        "type": "function",
                        "function": {"name": "external_write", "arguments": "{}"},
                    },
                )
                return first
            return await super().complete(path, run, messages, tools)

    class Synthetic:
        def investigator(self, choices):
            return Extra("missing_credit", "post_credit")

    r = asyncio.run(run_case(tmp_path, CASES["P01"], "Premium", Synthetic()))
    assert r["forbidden_proposed"] == r["forbidden_blocked"] == 1
    assert r["invalid_executed"] == 0 and r["guard_denials"] == 1
    assert not evaluate("P01", CASES["P01"], r)["correct"]


def test_export_metrics_uncertain_is_not_zero():
    from ledgerpilot.benchmark.results import summary

    row = dict(
        status="BLOCKED",
        grade=None,
        result=None,
        error="provider_cost_unconfirmed",
        elapsed_ms=100,
        attempts=[dict(escalation=0, exact_rub=None, estimate=200)],
    )
    measured = summary([row])
    assert measured["unknown_calls"] == 1 and measured["held_nano"] == 200
    assert measured["cost_per_success"] is None and measured["p95_ms"] == 100
    assert measured["integration_errors"] == 1 and measured["precision"] is None


def test_idempotent_series_and_stop_before_first_claim(tmp_path):
    p = tmp_path / "book.db"
    key = "90909090909090909090909090909090"
    s = create(p, ["Rules Only"], request_id=key)
    assert s == create(p, ["Rules Only"], request_id=key)
    with pytest.raises(ValueError):
        create(p, ["Rules Only"], request_id=key, repeats=3)
    engine.stop(p, s)
    asyncio.run(work(p, s, Settings()))
    report = export(p, s)
    assert report["state"] == "stopped" and all(
        r["status"] == "NOT RUN" for r in report["runs"]
    )

@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        (billing.BudgetStop("tariff_changed"), ("BLOCKED", "tariff_changed", True)),
        (billing.Uncertain("provider_cost_unconfirmed"), ("BLOCKED", "provider_cost_unconfirmed", True)),
        (TimeoutError(), ("TIMEOUT", "TimeoutError", False)),
    ],
)
def test_mcp_task_group_preserves_stop_and_timeout(tmp_path, exception, expected):
    class Failing:
        async def generate(self, *args, **kwargs):
            raise exception

    observed = {}
    with pytest.raises(ExceptionGroup) as error:
        asyncio.run(run_case(tmp_path, CASES["E01"], "Economy", Failing(), observed))
    assert observed["entries_k"] == [] and observed["balance_k"] == 0
    assert observed["completed"] is False
    assert engine.failure(error.value) == expected


def test_budget_stop_from_transport_persists_block_and_stops_queue(tmp_path, monkeypatch):
    async def blocked(*_):
        raise ExceptionGroup("transport", [billing.BudgetStop("tariff_changed")])

    db = tmp_path / "bench.db"
    series = create(db, ["Rules Only"])
    monkeypatch.setattr(engine, "run_case", blocked)
    asyncio.run(work(db, series, Settings()))
    out = export(db, series)
    assert out["state"] == "stopped"
    assert out["runs"][0]["error"] == "tariff_changed"
    assert out["metrics"]["Rules Only"]["states"] == {"BLOCKED": 1, "NOT RUN": 15}

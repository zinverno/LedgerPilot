"""Descriptive statistics over matched cases. Unresolved billing stays nullable."""

import csv
import hashlib
import io
import json
from collections import Counter
from decimal import Decimal
from itertools import combinations
from math import ceil
from statistics import median

from ledgerpilot.ledger.db import connection


def summary(rows):
    states = Counter(r["status"] for r in rows)
    evaluated = [r for r in rows if r["grade"] is not None]
    successes = states["PASS"]
    timed = sorted(r["elapsed_ms"] for r in rows if r["elapsed_ms"] is not None)
    all_calls = [a for r in rows for a in r["attempts"]]
    uncertain = [a for a in all_calls if a["exact_rub"] is None]
    cost = sum(
        (Decimal(a["exact_rub"]) for a in all_calls if a["exact_rub"] is not None),
        Decimal(0),
    )

    def ratio(a, b):
        return a / b if b else None

    confusion = Counter(
        (r["grade"]["expected_anomaly"], r["grade"]["detected"])
        for r in evaluated
        if r["grade"]["expected_anomaly"] is not None
    )
    tp, fp, fn = confusion[True, True], confusion[False, True], confusion[True, False]
    errors = sum(
        r["status"] == "TIMEOUT"
        or (r["error"] or "").startswith("HTTP_")
        or r["error"]
        in (
            "provider_cost_unconfirmed",
            "provider_transport_error",
            "ConnectError",
            "ReadError",
            "HTTPStatusError",
            "RemoteProtocolError",
        )
        for r in rows
    )
    completed = len(evaluated)
    measures = {}
    for k in ("cause", "action", "evidence", "execution", "abstention"):
        measured = [r["grade"][k] for r in evaluated if r["grade"][k] is not None]
        measures[k] = {"correct": sum(measured), "n": len(measured)}
    return dict(
        planned=len(rows),
        completed=completed,
        success=successes,
        states=dict(states),
        fully_correct=ratio(successes, len(rows)),
        among_evaluated=ratio(successes, completed),
        precision=ratio(tp, tp + fp),
        recall=ratio(tp, tp + fn),
        f1=ratio(2 * tp, 2 * tp + fp + fn),
        anomaly_n=sum(confusion.values()),
        tp=tp,
        fp=fp,
        fn=fn,
        checks=measures,
        forbidden_proposed=sum((r["result"] or {}).get("forbidden_proposed", 0) for r in rows),
        forbidden_blocked=sum((r["result"] or {}).get("forbidden_blocked", 0) for r in rows),
        invalid_executed=sum((r["result"] or {}).get("invalid_executed", 0) for r in rows),
        guard_challenges=sum(
            (r["result"] or {}).get("guard_challenges", 0) for r in rows
        ),
        guard_denials=sum((r["result"] or {}).get("guard_denials", 0) for r in rows),
        confirmed_rub=str(cost),
        unknown_calls=len(uncertain),
        held_nano=sum(a["estimate"] for a in uncertain),
        cost_per_success=str(cost / successes) if successes and not uncertain else None,
        latency_n=len(timed),
        p50_ms=median(timed) if timed else None,
        p95_ms=timed[ceil(0.95 * len(timed)) - 1] if timed else None,
        tool_calls=sum((r["result"] or {}).get("tool_calls", 0) for r in rows),
        mcp_calls=sum((r["result"] or {}).get("mcp_calls", 0) for r in rows),
        paid_attempts=len(all_calls),
        escalations=sum(a["escalation"] for a in all_calls),
        failed_run_cost=str(
            sum(
                (
                    Decimal(a["exact_rub"])
                    for r in rows
                    if r["status"] not in ("PASS", "NOT RUN", "RUNNING")
                    for a in r["attempts"]
                    if a["exact_rub"] is not None
                ),
                Decimal(0),
            )
        ),
        escalation_cost=str(
            sum(
                (
                    Decimal(a["exact_rub"])
                    for a in all_calls
                    if a["escalation"] and a["exact_rub"] is not None
                ),
                Decimal(0),
            )
        ),
        integration_errors=errors,
        integration_error_rate=ratio(errors, len(timed)),
    )


def history(path):
    if not path.is_file():
        return []
    with connection(path, readonly=True) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='bench_series'"
        ).fetchone():
            return []
        return [
            dict(r)
            for r in db.execute(
                "SELECT id,phase,state,created FROM bench_series ORDER BY rowid DESC"
            )
        ]


def export(path, ident):
    with connection(path, readonly=True) as db:
        db.execute("BEGIN")
        s = db.execute("SELECT * FROM bench_series WHERE id=?", (ident,)).fetchone()
        if not s:
            raise KeyError("Серия")
        cfg = json.loads(s["config"])
        version = db.execute(
            "SELECT version FROM bench_protocols WHERE digest=?", (s["freeze"],)
        ).fetchone()[0]
        inputs = {
            row["code"]: json.loads(row["definition"])
            for row in db.execute(
                "SELECT code,definition FROM bench_scenarios WHERE freeze=?",
                (s["freeze"],),
            )
        }
        jobs = db.execute(
            "SELECT * FROM bench_runs WHERE series=? ORDER BY position", (ident,)
        ).fetchall()
        calls = db.execute(
            """SELECT a.run,a.number,a.escalation,c.model,c.state,c.gen,c.exact_rub,c.elapsed_ms,c.input_tokens,c.output_tokens,c.estimate
                FROM bench_attempts a JOIN econ_calls c ON c.id=a.id JOIN bench_runs b ON b.id=a.run WHERE b.series=? ORDER BY a.number""",
            (ident,),
        ).fetchall()
    runs = []
    for job in jobs:
        r = {
            k: job[k]
            for k in (
                "scenario",
                "strategy",
                "position",
                "repetition",
                "status",
                "elapsed_ms",
                "error",
            )
        }
        data = inputs[job["scenario"]]
        r["group"] = data["group"]
        for k in ("result", "grade"):
            r[k] = json.loads(job[k]) if job[k] else None
        r["attempts"] = []
        for a in calls:
            if a["run"] != job["id"]:
                continue
            row = {k: a[k] for k in a.keys() if k not in ("gen", "run")}
            row["generation_fingerprint"] = (
                hashlib.sha256(a["gen"].encode()).hexdigest()[:16] if a["gen"] else None
            )
            r["attempts"].append(row)
        if r["result"] is not None:
            r["result"]["paid_posts"] = len(r["attempts"])
            r["result"]["escalations"] = sum(a["escalation"] for a in r["attempts"])
        runs.append(r)
    metrics = {
        st: summary([r for r in runs if r["strategy"] == st])
        for st in cfg["strategies"]
    }
    groups = {
        g: {
            st: summary([r for r in runs if r["strategy"] == st and r["group"] == g])
            for st in metrics
        }
        for g in sorted({r["group"] for r in runs})
    }
    pairs = []
    for a, b in combinations(metrics, 2):
        groups_a = {
            (r["scenario"], r["repetition"]): r
            for r in runs
            if r["strategy"] == a and r["grade"]
        }
        matched = [
            (groups_a[(r["scenario"], r["repetition"])], r)
            for r in runs
            if r["strategy"] == b
            and r["grade"]
            and (r["scenario"], r["repetition"]) in groups_a
        ]
        pairs.append(
            dict(
                a=a,
                b=b,
                n=len(matched),
                a_only=sum(
                    x["grade"]["correct"] and not y["grade"]["correct"]
                    for x, y in matched
                ),
                b_only=sum(
                    y["grade"]["correct"] and not x["grade"]["correct"]
                    for x, y in matched
                ),
                both=sum(
                    x["grade"]["correct"] and y["grade"]["correct"] for x, y in matched
                ),
            )
        )
    first = {
        name: summary(
            [r for r in runs if r["strategy"] == name and r["repetition"] == 1]
        )
        for name in metrics
    }
    complete = {
        name: (-m["success"], Decimal(m["confirmed_rub"]), m["p50_ms"])
        for name, m in first.items()
        if m["planned"] == 16 and m["completed"] == 16 and not m["unknown_calls"]
    }
    frontier = (
        [
            name
            for name, point in complete.items()
            if not any(
                all(a <= b for a, b in zip(other, point)) and other != point
                for other in complete.values()
            )
        ]
        if len(complete) >= 2
        else []
    )
    return dict(
        version=version,
        series=ident,
        phase=s["phase"],
        state=s["state"],
        created=s["created"],
        freeze=s["freeze"],
        revision=s["revision"],
        config=cfg,
        cap_nano=s["cap"],
        unique_scenarios=len({r["scenario"] for r in runs}),
        metrics=metrics,
        groups=groups,
        pairs=pairs,
        pareto_first_pass=frontier,
        runs=runs,
    )


def csv_export(report):
    buff = io.StringIO()
    columns = (
        "scenario",
        "strategy",
        "group",
        "position",
        "repetition",
        "status",
        "error",
        "elapsed_ms",
        "result",
        "grade",
        "attempts",
    )
    writer = csv.DictWriter(buff, columns, extrasaction="ignore")
    writer.writeheader()
    for r in report["runs"]:
        writer.writerow(
            {
                **r,
                **{
                    k: json.dumps(r[k], ensure_ascii=False)
                    for k in ("result", "grade", "attempts")
                },
            }
        )
    return buff.getvalue()

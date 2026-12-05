"""Serial, interruptible, cross-process benchmark runner. Isolated scenarios never call YooKassa."""

import fcntl
import json
import random
import subprocess
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import UUID, uuid4

import httpx
from ledgerpilot.ai_economics import book
from ledgerpilot.config import PROJECT_BOOK
from ledgerpilot.integrations.economics import Router
from ledgerpilot.ledger.db import connection, migrate, transaction
from .billing import BudgetStop, Paid, Uncertain
from .oracle import evaluate
from .protocol import CASES, CALIBRATION, CATALOG, CONFIG, MODELS, ROOT, verified
from .strategies import run_case


def revision():
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()


def forecast(strategies, repeats=1, calibration=False):
    # Planning envelope for max rounds; each real claim recomputes from the serialized request.
    total = Decimal(0)
    for name in strategies:
        if name == "Rules Only":
            continue
        prices = [
            r for r in CATALOG if name == "Adaptive" or r["model"] == MODELS[name]
        ]
        rate = max(prices, key=lambda r: Decimal(r["prompt"]))
        upper = 18000 * Decimal(rate["prompt"]) + CONFIG["completion_tokens"] * Decimal(
            rate["completion"]
        )
        total += upper * (
            1
            if calibration
            else repeats
            * (CONFIG["investigator_rounds"] * 9 + 3 * (2 if name == "Adaptive" else 1))
        )
    return str(total)


def check_history(path):
    if path.resolve() != PROJECT_BOOK.resolve() or not path.is_file():
        raise BudgetStop("Каноническая история проекта отсутствует")
    with connection(path, readonly=True) as db:
        past = [
            Decimal(r[0])
            for r in db.execute(
                "SELECT exact_rub FROM econ_calls WHERE stage IN ('lp03','lp04') AND state='settled'"
            )
        ]
    if len(past) < 6 or sum(past) < Decimal("0.061306322896"):
        raise BudgetStop("История подтверждённых расходов неполна")


def worker_busy(path):
    lockpath = path.with_name(path.name + ".benchmark.lock")
    if not lockpath.is_file():
        return False
    with lockpath.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def create(
    path,
    strategies,
    *,
    phase="offline",
    repeats=1,
    cap="0",
    approved=False,
    request_id=None,
):
    freeze = verified()
    if (
        not strategies
        or len(set(strategies)) != len(strategies)
        or set(strategies) - MODELS.keys()
        or repeats not in (1, 2, 3)
    ):
        raise ValueError("Конфигурация серии")
    if (
        phase not in ("offline", "pilot", "live")
        or phase == "offline"
        and strategies != ["Rules Only"]
    ):
        raise ValueError("Автономная серия поддерживает Rules Only")
    live = phase != "offline"
    limit = book.nano(cap)
    if live and (
        path.resolve() != PROJECT_BOOK.resolve()
        or not approved
        or not 0 < limit <= book.nano(20 if phase == "pilot" else 1500)
    ):
        raise PermissionError("Требуется подтверждение бюджета")
    if live:
        check_history(path)
        book.initialize(path)
    else:
        migrate(path)
    ident = UUID(request_id).hex if request_id else uuid4().hex
    schedule = []
    if phase == "pilot":
        if set(strategies) != {"Economy", "Balanced", "Premium"} or repeats != 1:
            raise ValueError("Калибровка требует три модели")
        schedule = [
            (k, s, 1)
            for k, s in zip(
                CALIBRATION, ("Economy", "Balanced", "Premium"), strict=True
            )
        ]
    else:
        for rep in range(1, repeats + 1):
            block = [
                (k, s, rep)
                for k in CASES
                for s in strategies
                if rep == 1 or s != "Rules Only"
            ]
            random.Random(CONFIG["seed"] + rep).shuffle(block)
            schedule.extend(block)
    with transaction(path) as db:
        db.execute(
            "INSERT INTO bench_protocols VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
            (freeze, CONFIG["version"], json.dumps(CONFIG), json.dumps(CATALOG)),
        )
        db.executemany(
            "INSERT INTO bench_scenarios VALUES (?,?,?) ON CONFLICT DO NOTHING",
            [(freeze, k, json.dumps(d)) for k, d in (CASES | CALIBRATION).items()],
        )
        db.executemany(
            "INSERT INTO bench_strategies VALUES (?,?,?) ON CONFLICT DO NOTHING",
            [(freeze, k, model) for k, model in MODELS.items()],
        )
        if live:
            db.execute(
                "INSERT INTO shops VALUES ('lp07','Research',0) ON CONFLICT DO NOTHING"
            )
            db.execute(
                "INSERT INTO budgets VALUES ('lp07',?) ON CONFLICT DO NOTHING",
                (book.nano(1500),),
            )
            if db.execute(
                "SELECT limit_nanorub FROM budgets WHERE shop_id='lp07'"
            ).fetchone()[0] != book.nano(1500):
                raise BudgetStop("stage_limit")
            if (
                phase == "live"
                and not db.execute(
                    """SELECT 1 FROM bench_series s WHERE phase='pilot' AND state='finished' AND freeze=?
                       AND (SELECT count(*) FROM bench_runs b WHERE b.series=s.id AND b.status='PASS')=3""",
                    (freeze,),
                ).fetchone()
            ):
                raise BudgetStop("Успешная отдельная калибровка обязательна")
        cfg = dict(
            strategies=strategies,
            repeats=repeats,
            seed=CONFIG["seed"],
            catalog=CATALOG,
            estimate=forecast(strategies, repeats, phase == "pilot"),
        )
        previous = db.execute(
            "SELECT phase,freeze,config,cap FROM bench_series WHERE id=?", (ident,)
        ).fetchone()
        if previous:
            if tuple(previous) != (phase, freeze, json.dumps(cfg), limit):
                raise ValueError("Ключ серии уже подтверждён с другими параметрами")
            return ident
        db.execute(
            "INSERT INTO bench_series(id,phase,state,freeze,revision,config,cap) VALUES (?,?,'ready',?,?,?,?)",
            (ident, phase, freeze, revision(), json.dumps(cfg), limit),
        )
        db.executemany(
            "INSERT INTO bench_runs(series,scenario,strategy,repetition,position) VALUES (?,?,?,?,?)",
            [(ident, *row, i) for i, row in enumerate(schedule, 1)],
        )
    return ident


def stop(path, ident):
    with transaction(path) as db:
        db.execute(
            "UPDATE bench_series SET stop=1 WHERE id=? AND state!='finished'", (ident,)
        )


def failure(exc):
    """Task groups in the in-memory MCP transport can wrap the original stop signal."""
    if isinstance(exc, ExceptionGroup):
        children = [failure(child) for child in exc.exceptions]
        for priority in ("BLOCKED", "TIMEOUT"):
            for child in children:
                if child[0] == priority:
                    return child
        return children[0]
    if isinstance(exc, (BudgetStop, Uncertain)):
        return "BLOCKED", str(exc), True
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "TIMEOUT", type(exc).__name__, False
    if isinstance(exc, httpx.HTTPStatusError):
        return "ERROR", f"HTTP_{exc.response.status_code}", False
    if isinstance(exc, httpx.TransportError):
        return "ERROR", "provider_transport_error", False
    return "ERROR", type(exc).__name__, False


async def work(path, ident, settings, *, approved=False, resume=False):
    with open(path.with_name(path.name + ".benchmark.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Другой процесс ведёт серию") from None
        with transaction(path) as db:
            s = db.execute("SELECT * FROM bench_series WHERE id=?", (ident,)).fetchone()
            if not s or verified() != s["freeze"]:
                raise ValueError("Серия или версия")
            if s["phase"] != "offline" and (
                not approved or path.resolve() != PROJECT_BOOK.resolve()
            ):
                raise PermissionError("Нет разрешения")
            if s["state"] == "finished":
                return
            if s["stop"] and not resume:
                db.execute(
                    "UPDATE bench_series SET state='stopped' WHERE id=?", (ident,)
                )
                return
            db.execute(
                "UPDATE bench_runs SET status='BLOCKED',error='interrupted_no_replay' WHERE series=? AND status='RUNNING'",
                (ident,),
            )
            db.execute(
                "UPDATE bench_series SET stop=0,state='running' WHERE id=?", (ident,)
            )
        while True:
            with transaction(path) as db:
                paused = db.execute(
                    "SELECT stop FROM bench_series WHERE id=?", (ident,)
                ).fetchone()[0]
                unresolved = db.execute(
                    "SELECT 1 FROM econ_calls WHERE stage='lp07' AND state!='settled'"
                ).fetchone()
                job = db.execute(
                    "SELECT * FROM bench_runs WHERE series=? AND status='NOT RUN' ORDER BY position LIMIT 1",
                    (ident,),
                ).fetchone()
                if paused or unresolved or not job:
                    db.execute(
                        "UPDATE bench_series SET state=? WHERE id=?",
                        ("stopped" if paused or unresolved else "finished", ident),
                    )
                    return
                db.execute(
                    "UPDATE bench_runs SET status='RUNNING' WHERE id=?", (job["id"],)
                )
            data = (CALIBRATION if s["phase"] == "pilot" else CASES)[job["scenario"]]
            adapter = (
                Paid(path, Router(settings), job["id"], approved=approved)
                if job["strategy"] != "Rules Only"
                else None
            )
            start = monotonic()
            result, grade, error = {}, None, None
            halt = False
            try:
                with TemporaryDirectory(prefix="ledgerpilot-benchmark-") as d:
                    await run_case(Path(d), data, job["strategy"], adapter, result)
                grade = evaluate(job["scenario"], data, result)
                status = "PASS" if grade["correct"] else "FAIL"
            except Exception as exc:
                status, error, halt = failure(exc)
            with transaction(path) as db:
                db.execute(
                    "UPDATE bench_runs SET status=?,result=?,grade=?,error=?,elapsed_ms=? WHERE id=?",
                    (
                        status,
                        json.dumps(result) if result else None,
                        json.dumps(grade) if grade is not None else None,
                        error,
                        round((monotonic() - start) * 1000),
                        job["id"],
                    ),
                )
                if halt:
                    db.execute("UPDATE bench_series SET stop=1 WHERE id=?", (ident,))

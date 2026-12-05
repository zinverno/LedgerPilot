"""One trusted project book for all provider spending; payment balances remain shop scoped."""

import json
from decimal import ROUND_CEILING, Decimal, localcontext
from pathlib import Path

from ledgerpilot.ai_economics import finish_in, reserve_in
from ledgerpilot.ledger.checkpoint import project_checkpoint, verify_wallet
from ledgerpilot.ledger.db import connection, migrate, transaction
from ledgerpilot.payment_integrity.operations import bound

NANO = 10**9
KOPECK = 10**7
PROJECT = 3000 * NANO
STAGES = {"lp03": 100 * NANO, "lp04": 400 * NANO}


def nano(value):
    value = Decimal(str(value))
    if not value.is_finite() or not 0 <= value <= Decimal(2**63 - 1) / NANO:
        raise ValueError("Недопустимая стоимость")
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, len(value.as_tuple().digits))
        return int((value * NANO).to_integral_value(rounding=ROUND_CEILING))


def initialize(path):
    migrate(path)
    with transaction(path) as db:
        project_checkpoint(db, initialize=True)
        for stage, cap in STAGES.items():
            db.execute(
                "INSERT INTO shops VALUES (?,?,0) ON CONFLICT DO NOTHING",
                (stage, stage),
            )
            db.execute(
                "INSERT INTO budgets VALUES (?,?) ON CONFLICT DO NOTHING", (stage, cap)
            )
            if (
                db.execute(
                    "SELECT limit_nanorub FROM budgets WHERE shop_id=?", (stage,)
                ).fetchone()[0]
                != cap
            ):
                raise ValueError("Изменена сумма бюджета этапа")


def import_history(book, pilot):
    """Enrich existing settled LP-03 reservations only, preserving exact private receipts."""
    with connection(pilot, readonly=True) as src, transaction(book) as db:
        for r in src.execute("SELECT * FROM model_calls WHERE status='billed'"):
            old = db.execute(
                "SELECT * FROM reservations WHERE shop_id='lp03' AND id=?",
                (r["budget_key"],),
            ).fetchone()
            if (
                not old
                or old["state"] != "settled"
                or old["cost_nanorub"] != nano(r["exact_cost_rub"])
            ):
                raise ValueError("Журнал LP-03 не соответствует истории генераций")
            db.execute(
                """INSERT INTO econ_calls(id,stage,ordinal,model,estimate,client_hold,state,gen,exact_rub,elapsed_ms,input_tokens,output_tokens)
                        VALUES (?,'lp03',0,?,?,0,'settled',?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                (
                    r["budget_key"],
                    r["model"],
                    old["reserved_nanorub"],
                    r["generation_id"],
                    r["exact_cost_rub"],
                    r["latency_ms"],
                    r["prompt_tokens"],
                    r["completion_tokens"],
                ),
            )
            match = db.execute(
                "SELECT gen,exact_rub FROM econ_calls WHERE id=?", (r["budget_key"],)
            ).fetchone()
            if match["gen"] != r["generation_id"] or Decimal(
                match["exact_rub"]
            ) != Decimal(r["exact_cost_rub"]):
                raise ValueError("Противоречивые метаданные исторической генерации")


def funding_source(db, shop, source):
    row = db.execute(
        "SELECT ledger_path FROM econ_sources WHERE shop=?", (shop,)
    ).fetchone()
    return Path(row[0]) if row else source.resolve()


def customers(db, source, gateway):
    path = funding_source(db, gateway.shop, source)
    with connection(path, readonly=True) as src:
        bound(src, gateway)
        return [
            r[0]
            for r in src.execute(
                "SELECT id FROM customers WHERE shop_id=? ORDER BY id", (gateway.shop,)
            )
        ]


def account(db, source, gateway, customer):
    # A copied/stale shop DB may open the console, but cannot supply a second wallet.
    with connection(source, readonly=True) as src:
        bound(src, gateway)
    db.execute(
        "INSERT INTO econ_sources VALUES (?,?) ON CONFLICT DO NOTHING",
        (gateway.shop, str(source.resolve())),
    )
    path = funding_source(db, gateway.shop, source)
    with connection(path, readonly=True) as src:
        bound(src, gateway)
        if not src.execute(
            "SELECT 1 FROM customers WHERE shop_id=? AND id=?", (gateway.shop, customer)
        ).fetchone():
            raise KeyError("Клиент не найден")
        verify_wallet(db, gateway.shop, path)
        credits, refunds = src.execute(
            """SELECT coalesce(sum(CASE WHEN kind='credit' THEN delta_kopecks END),0),
                   coalesce(sum(CASE WHEN kind='refund' THEN -delta_kopecks END),0) FROM internal_ledger
                   WHERE shop_id=? AND customer_id=?""",
            (gateway.shop, customer),
        ).fetchone()
    db.execute(
        "INSERT INTO econ_accounts(shop,customer) VALUES (?,?) ON CONFLICT DO NOTHING",
        (gateway.shop, customer),
    )
    rows = db.execute(
        """SELECT * FROM econ_calls WHERE shop=? AND customer=?""",
        (gateway.shop, customer),
    ).fetchall()
    held = sum(r["client_hold"] for r in rows if r["state"] != "settled")
    revenue = sum(r["client_charge"] for r in rows)
    costs = sum(
        (Decimal(r["exact_rub"]) for r in rows if r["exact_rub"] is not None),
        Decimal(0),
    )
    liability = (credits - refunds) * KOPECK - revenue
    income = Decimal(revenue) / NANO
    margin = income - costs
    return {
        "paid_k": credits,
        "refund_k": refunds,
        "liability": max(0, liability),
        "receivable": max(0, -liability),
        "available": liability - held,
        "held": held,
        "revenue": revenue,
        "cost": str(costs),
        "margin": str(margin),
        "margin_pct": str(100 * margin / income) if income else None,
    }


def task(db, shop, tid):
    r = db.execute(
        "SELECT * FROM econ_tasks WHERE shop=? AND id=?", (shop, tid)
    ).fetchone()
    if not r:
        raise KeyError("Задача не найдена")
    return r


def project_totals(db):
    used = db.execute(
        "SELECT coalesce(sum(used_nanorub),0) FROM budget_usage"
    ).fetchone()[0]
    held = db.execute(
        "SELECT coalesce(sum(reserved_nanorub),0) FROM reservations WHERE state='held'"
    ).fetchone()[0]
    calls = db.execute(
        "SELECT exact_rub FROM econ_calls WHERE state='settled'"
    ).fetchall()
    return {
        "used": used,
        "held": held,
        "limit": PROJECT,
        "exact": str(sum((Decimal(r[0]) for r in calls), Decimal(0))),
        "unknown": db.execute("""SELECT coalesce(sum(c.estimate),0) FROM econ_calls c JOIN audit_events e
                ON (c.stage,c.id)=(e.shop_id,e.object_id) AND e.action='budget.reserve'
                WHERE c.state IN ('unknown','metadata') OR (c.state='sending' AND unixepoch(e.created_at)<unixepoch('now')-120)""").fetchone()[
            0
        ],
        "missing_history": db.execute("""SELECT count(*) FROM reservations r LEFT JOIN econ_calls c ON (r.shop_id,r.id)=(c.stage,c.id)
                WHERE r.state='settled' AND c.exact_rub IS NULL""").fetchone()[0],
    }


def claim(
    db,
    *,
    stage,
    key,
    model,
    estimate,
    provider,
    shop,
    customer,
    available,
    tid=None,
    ordinal=1,
    client_hold=0,
    reason="",
):
    if client_hold > available:
        raise ValueError("Недостаточно внутреннего бюджета клиента")
    totals = project_totals(db)
    if db.execute("SELECT 1 FROM econ_calls WHERE overrun=1").fetchone():
        raise PermissionError("Требуется проверка превышения резерва")
    if (
        estimate + totals["used"] > PROJECT
        or provider is not None
        and estimate + totals["held"] > provider
    ):
        raise ValueError("Недостаточно бюджета проекта или средств провайдера")
    if db.execute(
        "SELECT 1 FROM reservations WHERE shop_id=? AND id=?", (stage, key)
    ).fetchone():
        raise ValueError("Повторная отправка запрещена")
    project_checkpoint(db, renew=True)
    reserve_in(db, stage, key, estimate)
    db.execute(
        """INSERT INTO econ_calls(id,stage,task,ordinal,model,estimate,client_hold,state,reason,shop,customer)
                VALUES (?,?,?,?,?,?,?,'sending',?,?,?)""",
        (
            key,
            stage,
            tid,
            ordinal,
            model,
            estimate,
            client_hold,
            reason,
            shop,
            customer,
        ),
    )


def service_price(cost, markup_pct):
    return (cost * (100 + markup_pct) + 99) // 100


def settle(db, key, exact):
    r = db.execute("SELECT * FROM econ_calls WHERE id=?", (key,)).fetchone()
    cost = nano(exact)
    if r["state"] == "settled":
        if Decimal(r["exact_rub"]) != Decimal(str(exact)):
            raise ValueError("Изменилась подтверждённая стоимость")
        return
    project_checkpoint(db, renew=True)
    overrun = cost > r["estimate"]
    if overrun:
        db.execute(
            "UPDATE reservations SET reserved_nanorub=? WHERE shop_id=? AND id=? AND state='held'",
            (cost, r["stage"], key),
        )
    finish_in(db, r["stage"], key, cost)
    spec = json.loads(task(db, r["shop"], r["task"])["spec"]) if r["task"] else {}
    charge = (
        min(
            cost
            if r["stage"] == "lp03"
            else service_price(cost, spec.get("markup_pct", 20)),
            r["client_hold"],
        )
        if r["valid"]
        else 0
    )
    db.execute(
        "UPDATE econ_calls SET state='settled',exact_rub=?,client_charge=?,overrun=? WHERE id=?",
        (str(exact), charge, int(overrun), key),
    )
    if r["task"]:
        status = (
            "needs_review"
            if r["valid"] is None
            else "done"
            if r["valid"]
            else "escalate"
            if spec["strategy"] == "adaptive" and r["ordinal"] < 2
            else "quality_failed"
        )
        db.execute(
            "UPDATE econ_tasks SET state=?,needed=0 WHERE id=?", (status, r["task"])
        )

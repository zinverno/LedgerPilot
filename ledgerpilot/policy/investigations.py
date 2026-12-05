"""Approval binds an exact revision, shop, financial effect and observed state."""

from contextlib import contextmanager

from ledgerpilot.ledger.db import connection, transaction
from ledgerpilot.payment_integrity.cases import case, evidence, scan_order
from ledgerpilot.payment_integrity.detection import (
    classify,
    digest,
    local,
    observed,
    receipt_signature,
)
from ledgerpilot.payment_integrity.operations import amount_of, bound
from ledgerpilot.payment_integrity.reader import IntegrityReader
from ledgerpilot.payment_integrity.reconcile import reconcile


def remedy(c, s):
    issues = classify(s)
    ops = [
        o
        for o in s["local"]["ops"]
        if o["kind"] == "payment" and o["state"] == "linked"
    ]
    if len(ops) != 1 or len(s["remote"]) != 1:
        return "manual_review"
    p = s["remote"][0]
    l = s["local"]
    oid = l["order"]
    if (
        ops[0]["provider_id"] != p["id"]
        or p["status"] != "succeeded"
        or p["receipt"] != "verified"
        or p["currency"] != "RUB"
        or oid["amount_kopecks"] != p["amount"]
        or ops[0]["amount_kopecks"] != p["amount"]
        or any(e["customer_id"] != oid["customer_id"] for e in l["ledger"])
    ):
        return "manual_review"
    if (
        c["kind"] == "missing_credit"
        and set(issues) == {"missing_credit"}
        and not p["refunds"]
        and not l["ledger"]
    ):
        return "post_credit"
    if (
        c["kind"] == "missing_refund"
        and set(issues) <= {"missing_refund", "partial_balance"}
        and len(p["refunds"]) == 1
        and p["refunds"][0]["receipt"] == "verified"
        and p["refunds"][0]["status"] == "succeeded"
        and p["refunds"][0]["amount"] <= p["amount"]
        and len(l["ledger"]) == 1
        and l["ledger"][0]["delta_kopecks"] == p["amount"]
    ):
        return "post_refund_debit"
    return "manual_review"


def decide(path, gateway, aid, revision, seal, approve):
    with transaction(path) as db:
        bound(db, gateway)
        a = db.execute(
            "SELECT * FROM proposed_actions WHERE shop_id=? AND id=?",
            (gateway.shop, aid),
        ).fetchone()
        if not a:
            raise KeyError("Действие не найдено")
        c = case(db, gateway.shop, a["case_id"])
        if (
            a["state"] != "pending"
            or c["status"] != "awaiting"
            or c["revision"] != revision
            or a["revision"] != revision
            or a["digest"] != seal
        ):
            raise ValueError("Предложение устарело")
        decision = "approved" if approve else "rejected"
        db.execute(
            "INSERT INTO action_approvals(shop_id,action_id,digest,decision,actor) VALUES (?,?,?,?,'local_operator')",
            (gateway.shop, aid, seal, decision),
        )
        db.execute("UPDATE proposed_actions SET state=? WHERE id=?", (decision, aid))
        evidence(db, c, decision, {"action": aid})
        if not approve:
            db.execute(
                "UPDATE integrity_cases SET status='rejected' WHERE id=?", (c["id"],)
            )


def action_digest(c, kind, amount):
    return digest(
        [c["shop_id"], c["id"], c["revision"], c["digest"], kind, amount, "RUB"]
    )


async def execute(path, gateway, aid):
    if not isinstance(gateway, IntegrityReader):
        gateway = IntegrityReader(gateway)
    shop = gateway.shop

    def authorized(db):
        bound(db, gateway)
        a = db.execute(
            """SELECT a.* FROM proposed_actions a JOIN action_approvals v ON
            (v.shop_id,v.action_id,v.digest)=(a.shop_id,a.id,a.digest) AND v.actor='local_operator' AND v.decision='approved'
            WHERE a.shop_id=? AND a.id=? AND a.state='approved'""",
            (shop, aid),
        ).fetchone()
        if not a:
            raise PermissionError("Необходимо действующее отдельное подтверждение")
        c = case(db, shop, a["case_id"])
        if (
            c["status"] != "awaiting"
            or c["revision"] != a["revision"]
            or action_digest(c, a["kind"], a["amount"]) != a["digest"]
        ):
            raise ValueError("Изменились параметры действия")
        return a, c

    with connection(path, readonly=True) as db:
        a, c = authorized(db)

    def invalidate():
        with transaction(path) as db:
            changed = db.execute(
                "UPDATE proposed_actions SET state='stale' WHERE shop_id=? AND id=? AND state='approved'",
                (shop, aid),
            ).rowcount
            if changed:
                db.execute(
                    "UPDATE integrity_cases SET status='open',revision=revision+1 WHERE id=? AND revision=?",
                    (c["id"], c["revision"]),
                )
                evidence(db, c, "approval_invalidated", {"action": aid})

    oid = c["order_id"]
    s = await observed(path, gateway, oid)
    if (
        digest(s) != c["digest"]
        or c["kind"] not in classify(s)
        or remedy(c, s) != a["kind"]
    ):
        invalidate()
        await scan_order(path, gateway, oid)
        raise ValueError("Получены новые данные: нужна новая версия предложения")
    if a["kind"] == "manual_review":
        with transaction(path) as db:
            authorized(db)
            db.execute(
                "UPDATE proposed_actions SET state='review_requested' WHERE id=?",
                (aid,),
            )
            db.execute(
                "UPDATE integrity_cases SET status='manual_review' WHERE id=?",
                (c["id"],),
            )
            evidence(db, c, "review_requested", {"action": aid})
        return {"result": "manual_review"}
    p = s["remote"][0]
    op = next(o for o in s["local"]["ops"] if o["kind"] == "payment")

    @contextmanager
    def guard(db, pay, refunds, receipts, checks):
        authorized(db)
        if (
            local(db, shop, oid) != s["local"]
            or pay["id"] != p["id"]
            or pay["status"] != "succeeded"
            or pay.get("description") != op["marker"]
            or pay["amount"]
            != {
                "value": f"{p['amount'] // 100}.{p['amount'] % 100:02d}",
                "currency": "RUB",
            }
            or receipt_signature(receipts, "payment") != p["receipt_signature"]
            or not any(r["status"] == "succeeded" for r in receipts)
            or set(refunds) != {r["id"] for r in p["refunds"]}
        ):
            raise ValueError("Изменилось состояние платежа")
        for r in p["refunds"]:
            fresh = refunds[r["id"]]
            if (
                receipt_signature(checks[r["id"]], "refund") != r["receipt_signature"]
                or fresh["status"] != r["status"]
                or amount_of(fresh) != r["amount"]
                or not any(x["status"] == "succeeded" for x in checks[r["id"]])
            ):
                raise ValueError("Изменилось состояние возврата")
        yield
        entries = local(db, shop, oid)["ledger"]
        before = s["local"]["ledger"]
        delta = sum(e["delta_kopecks"] for e in entries) - sum(
            e["delta_kopecks"] for e in before
        )
        if len(entries) != len(before) + 1 or delta != a["amount"]:
            raise ValueError("Проводка не соответствует подтверждению")
        db.execute("UPDATE proposed_actions SET state='executed' WHERE id=?", (aid,))
        evidence(db, c, "executed", {"action": aid, "delta_kopecks": delta})

    try:
        await reconcile(path, gateway, op["request_id"], guard=guard)
    except ValueError:
        invalidate()
        raise
    still_open = await scan_order(path, gateway, oid, record_check=True)
    return {
        "result": "verified" if c["id"] not in still_open else "discrepancy_persists"
    }

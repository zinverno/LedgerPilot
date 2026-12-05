"""Read-only provider observations and deterministic financial findings."""

import hashlib
import json
import time

from ledgerpilot.integrations.yookassa import pages
from ledgerpilot.ledger.db import connection, transaction
from ledgerpilot.ledger.money import kopecks
from ledgerpilot.payment_integrity.reader import IntegrityReader

from .operations import bound
from .reconcile import verified_receipts

LABELS = {
    "missing_credit": "Оплата есть, лимита нет",
    "unbacked_credit": "Начисление без подтверждённой оплаты",
    "payment_link": "Связь платежа с намерением не подтверждена",
    "duplicate_payment": "Две оплаты одного заказа",
    "amount_currency": "Сумма или валюта не совпадает",
    "missing_refund": "Возврат не отражён в реестре",
    "partial_balance": "Неверный остаток после частичного возврата",
    "receipt": "Проблема с чеком",
    "lost_response": "Не установлен результат создания",
    "invoice_state": "Счёт и платёж расходятся",
    "autopay": "Нарушение условий автоплатежа",
}
GRACE_SECONDS = 900


def digest(obj):
    return hashlib.sha256(
        json.dumps(
            obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def local(db, shop, oid):
    order = db.execute(
        "SELECT * FROM orders WHERE shop_id=? AND id=?", (shop, oid)
    ).fetchone()
    if not order:
        raise KeyError("Заказ не найден")

    def select(sql, *args):
        return [dict(r) for r in db.execute(sql, args)]

    ops = select(
        """SELECT request_id,kind,provider_id,source_payment,state,marker,amount_kopecks
          FROM payment_operations WHERE shop_id=? AND order_id=? ORDER BY request_id""",
        shop,
        oid,
    )
    for op in ops:
        if op["state"] == "sending":
            ts = db.execute(
                "SELECT unixepoch(created_at) FROM audit_events WHERE shop_id=? AND object_id=? AND action=? ORDER BY sequence LIMIT 1",
                (shop, op["request_id"], op["kind"] + ".sending"),
            ).fetchone()
            op["overdue"] = not ts or time.time() - ts[0] >= 120
    invoices = select(
        "SELECT id,status,payment_id,amount_kopecks FROM invoices WHERE shop_id=? AND order_id=? ORDER BY id",
        shop,
        oid,
    )
    pays = select(
        "SELECT id,status,amount_kopecks FROM payments WHERE shop_id=? AND order_id=? ORDER BY id",
        shop,
        oid,
    )
    entries = select(
        "SELECT payment_id,object_id,kind,delta_kopecks,customer_id FROM internal_ledger WHERE shop_id=? AND order_id=? ORDER BY kind,object_id",
        shop,
        oid,
    )
    consent = []
    for op in ops:
        if op["kind"] != "autopay":
            continue
        send = db.execute(
            """SELECT sequence FROM audit_events WHERE shop_id=? AND object_id=?
                          AND action='autopay.sending' ORDER BY sequence LIMIT 1""",
            (shop, op["request_id"]),
        ).fetchone()
        event = db.execute(
            """SELECT action FROM audit_events WHERE shop_id=? AND object_id=? AND sequence<?
                        AND action LIKE 'mandate.%' ORDER BY sequence DESC LIMIT 1""",
            (shop, op["source_payment"], send[0] if send else 0),
        ).fetchone()
        owner = db.execute(
            """SELECT o.customer_id FROM payments p JOIN orders o ON (p.shop_id,p.order_id)=(o.shop_id,o.id)
               JOIN payment_operations x ON (x.shop_id,x.provider_id)=(p.shop_id,p.id) AND x.kind='payment' AND x.save_method=1
               JOIN audit_events e ON (e.shop_id,e.object_id)=(x.shop_id,x.request_id) AND e.action='method.save_consent'
               WHERE p.shop_id=? AND p.id=? AND e.sequence<?""",
            (shop, op["source_payment"], send[0] if send else 0),
        ).fetchone()
        used = db.execute(
            """SELECT coalesce(sum(x.amount_kopecks),0) FROM payment_operations x JOIN audit_events e
                   ON (x.shop_id,x.request_id)=(e.shop_id,e.object_id) AND e.action='autopay.sending'
                   WHERE x.shop_id=? AND x.source_payment=? AND x.kind='autopay' AND e.sequence<=?""",
            (shop, op["source_payment"], send[0] if send else 0),
        ).fetchone()[0]
        limit = (
            int(event[0].split(".")[-1])
            if event and event[0].startswith("mandate.limit.")
            else 0
        )
        consent.append(
            "unverified"
            if not send
            else "valid"
            if owner and owner[0] == order["customer_id"] and limit >= used > 0
            else "invalid"
        )
    return {
        "order": dict(order),
        "ops": ops,
        "payments": pays,
        "invoices": invoices,
        "ledger": entries,
        "consent": consent,
        "synthetic": bool(
            db.execute(
                "SELECT 1 FROM pilot_orders WHERE shop_id=? AND order_id=?", (shop, oid)
            ).fetchone()
        ),
    }


def remote_amount(obj):
    return {
        "amount": kopecks(obj["amount"]["value"]),
        "currency": obj["amount"]["currency"],
    }


def receipt_state(rows, kind, ident, pid, amount):
    try:
        checks = verified_receipts(rows, kind, ident, pid, amount)
    except (ValueError, KeyError, TypeError):
        return "mismatch"
    if any(c["status"] == "succeeded" for c in checks):
        return "verified"
    return "failed" if any(c["status"] == "canceled" for c in checks) else "waiting"


async def payment_links(gateway, loc):
    ids = {p["id"] for p in loc["payments"]} | {e["payment_id"] for e in loc["ledger"]}
    markers = {
        o["marker"]
        for o in loc["ops"]
        if o["kind"] in ("payment", "autopay", "invoice")
    }
    invoices = []
    for o in loc["ops"]:
        if o["kind"] in ("payment", "autopay") and o["provider_id"]:
            ids.add(o["provider_id"])
        if o["kind"] == "invoice" and o["provider_id"]:
            obj = await gateway.call("get_invoice", {"id": o["provider_id"]})
            if obj["id"] != o["provider_id"]:
                raise ValueError("Неверный ID счёта")
            detail = obj.get("payment_details") or {}
            if detail.get("id"):
                ids.add(detail["id"])
            invoices.append(
                {
                    "id": obj["id"],
                    "status": obj["status"],
                    "payment": detail.get("id"),
                    "payment_status": detail.get("status"),
                    **remote_amount(obj),
                }
            )
    if markers:
        async for p in pages(gateway, "get_payments"):
            if p.get("description") in markers:
                ids.add(p["id"])
    return sorted(ids), invoices


def receipt_signature(rows, kind):
    return digest(sorted((r["id"], r["status"]) for r in rows if r["type"] == kind))


async def observed(path, gateway, oid):
    if not isinstance(gateway, IntegrityReader):
        gateway = IntegrityReader(gateway)
    shop = gateway.shop
    with connection(path, readonly=True) as db:
        bound(db, gateway)
        loc = local(db, shop, oid)
    ids, invoices = await payment_links(gateway, loc)
    facts = []
    for pid in sorted(ids):
        pay = await gateway.call("get_payment", {"id": pid})
        if pay["id"] != pid:
            raise ValueError("Неверный ID платежа")
        val = remote_amount(pay)
        linked = [
            o
            for o in loc["ops"]
            if o["kind"] in ("payment", "autopay") and o["provider_id"] == pid
        ]
        if linked and any(o["marker"] != pay.get("description") for o in linked):
            val["link_issue"] = "different" if pay.get("description") else "unverified"
        rs = [x async for x in pages(gateway, "get_receipts", payment_id=pid)]
        refunds = []
        async for r in pages(gateway, "get_refunds", payment_id=pid):
            if r["payment_id"] != pid:
                raise ValueError("Чужой возврат")
            rv = remote_amount(r)
            checks = [
                x async for x in pages(gateway, "get_receipts", refund_id=r["id"])
            ]
            refunds.append(
                {
                    "id": r["id"],
                    "status": r["status"],
                    **rv,
                    "receipt_signature": receipt_signature(checks, "refund"),
                    "receipt": receipt_state(
                        checks, "refund", r["id"], pid, rv["amount"]
                    ),
                }
            )
        facts.append(
            {
                "id": pid,
                "status": pay["status"],
                **val,
                "receipt": receipt_state(rs, "payment", pid, pid, val["amount"]),
                "receipt_signature": receipt_signature(rs, "payment"),
                "refunds": sorted(refunds, key=lambda x: x["id"]),
            }
        )
    now = int(time.time())
    with transaction(path) as db:
        if local(db, shop, oid) != loc:
            raise ValueError("Заказ изменился во время наблюдения")
        for p in facts:
            for key, obj in [(p["id"], p)] + [
                ("refund:" + r["id"], r) for r in p["refunds"]
            ]:
                if obj["status"] == "succeeded":
                    db.execute(
                        "INSERT INTO integrity_clock VALUES (?,?,?) ON CONFLICT DO NOTHING",
                        (shop, key, now),
                    )
                seen = db.execute(
                    "SELECT first_seen FROM integrity_clock WHERE shop_id=? AND payment_id=?",
                    (shop, key),
                ).fetchone()
                obj["overdue"] = bool(
                    obj["receipt"] == "waiting"
                    and seen
                    and now - seen[0] >= GRACE_SECONDS
                )
    return {"local": loc, "remote": facts, "invoices": invoices}


def classify(s):
    loc = s["local"]
    order = loc["order"]
    amount = order["amount_kopecks"]
    facts = s["remote"]
    issues = {}

    def add(kind, impact, certainty="confirmed"):
        prior = issues.get(kind)
        if not prior or prior["certainty"] != "confirmed":
            issues[kind] = {
                "impact": abs(impact),
                "certainty": certainty,
                "severity": "medium" if certainty == "suspected" else "high",
            }

    for row in [
        *loc["payments"],
        *loc["invoices"],
        *(op for op in loc["ops"] if op["kind"] != "refund"),
    ]:
        if row["amount_kopecks"] != amount:
            add("amount_currency", abs(row["amount_kopecks"] - amount))
    paid = [p for p in facts if p["status"] == "succeeded"]
    if len(paid) > 1:
        add(
            "duplicate_payment",
            sum(p["amount"] for p in paid) - min(p["amount"] for p in paid),
        )
    for op in loc["ops"]:
        if op["state"] == "unknown" or (op["state"] == "sending" and op.get("overdue")):
            add("lost_response", op["amount_kopecks"], "suspected")
    if "invalid" in loc["consent"]:
        add("autopay", amount)
    elif "unverified" in loc["consent"]:
        add("autopay", amount, "suspected")
    for inv in s["invoices"]:
        linked = next((p for p in facts if p["id"] == inv["payment"]), None)
        if (
            inv["status"] == "succeeded"
            and (not linked or linked["status"] != "succeeded")
            or linked
            and (
                inv["payment_status"] != linked["status"]
                or inv["status"] == "canceled"
                and linked["status"] == "succeeded"
            )
        ):
            add("invoice_state", amount)
        elif linked and linked["status"] == "succeeded" and inv["status"] == "pending":
            add("invoice_state", amount, "suspected")
        cached = next((i for i in loc["invoices"] if i["id"] == inv.get("id")), None)
        if cached and (
            cached["payment_id"] not in (None, inv["payment"])
            or cached["status"] in ("succeeded", "canceled")
            and cached["status"] != inv["status"]
        ):
            add("invoice_state", amount)
        if inv["amount"] != amount or inv["currency"] != "RUB":
            add("amount_currency", amount)
    for p in facts:
        if p.get("link_issue"):
            add(
                "payment_link",
                amount,
                "confirmed" if p["link_issue"] == "different" else "suspected",
            )
        entries = [e for e in loc["ledger"] if e["payment_id"] == p["id"]]
        gross = sum(e["delta_kopecks"] for e in entries if e["kind"] == "credit")
        if (
            p["amount"] != amount
            or p["currency"] != "RUB"
            or (gross and gross != amount)
        ):
            add(
                "amount_currency",
                abs(p["amount"] - amount) or abs(gross - amount) or amount,
            )
        if gross and p["status"] != "succeeded":
            add("unbacked_credit", gross)
        if p["status"] == "succeeded" and not gross and p["receipt"] == "verified":
            add("missing_credit", amount)
        if p["receipt"] in ("failed", "mismatch"):
            add("receipt", amount)
        elif p["overdue"]:
            add("receipt", amount, "suspected")
        refunds = [r for r in p["refunds"] if r["status"] == "succeeded"]
        debits = {
            e["object_id"]: -e["delta_kopecks"]
            for e in entries
            if e["kind"] == "refund"
        }
        total = sum(r["amount"] for r in refunds)
        gap = sum(abs(r["amount"] - debits.get(r["id"], 0)) for r in refunds)
        if gap:
            add("missing_refund", gap)
        for r in refunds:
            if r["currency"] != "RUB":
                add("amount_currency", r["amount"])
            if r["receipt"] in ("failed", "mismatch"):
                add("receipt", r["amount"])
            elif r.get("overdue"):
                add("receipt", r["amount"], "suspected")
        if (
            0 < total < p["amount"]
            and sum(e["delta_kopecks"] for e in entries) != p["amount"] - total
        ):
            add(
                "partial_balance",
                abs(p["amount"] - total - sum(e["delta_kopecks"] for e in entries)),
            )
    return issues

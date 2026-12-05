"""Авторитетные чтения MCP, затем одна транзакция локального реестра."""

from contextlib import nullcontext

from ledgerpilot.integrations.yookassa import pages
from ledgerpilot.ledger.checkpoint import advance
from ledgerpilot.ledger.db import connection, transaction

from . import post_credit
from .operations import PRODUCT, amount_of, audit, bound, operation


def transition(db, table, shop, ident, status):
    if table not in ("payments", "refunds", "invoices", "receipts"):
        raise ValueError("Неизвестный тип объекта")
    old = db.execute(
        f"SELECT status FROM {table} WHERE shop_id=? AND id=?", (shop, ident)
    ).fetchone()[0]
    if old != status:
        if old in ("succeeded", "canceled"):
            raise ValueError("Противоречивое состояние завершённой операции")
        db.execute(
            f"UPDATE {table} SET status=? WHERE shop_id=? AND id=?",
            (status, shop, ident),
        )
        audit(db, shop, f"{table}.{old}.{status}", ident)


def verified_receipts(records, kind, ident, pid, amount):
    matched = []
    for r in records:
        if kind == "payment" and r["type"] == "refund" and r.get("payment_id") == pid:
            continue
        if (
            r["type"] != kind
            or r.get(f"{kind}_id") != ident
            or (r.get("payment_id") is not None and r["payment_id"] != pid)
            or (kind == "payment" and r.get("refund_id") is not None)
        ):
            raise ValueError("Чек относится к другой операции")
        # В LP-02 создаётся одна услуга, одна штука, без НДС.
        items = r["items"]
        if (
            len(items) != 1
            or items[0]["description"] != PRODUCT
            or items[0]["quantity"] != 1
            or amount_of(items[0]) != amount
            or items[0]["vat_code"] != 1
        ):
            raise ValueError("Позиции чека не соответствуют заказу")
        matched.append(r)
    return matched


def persist_receipts(db, shop, rows):
    for r in rows:
        key = (shop, r["id"])
        previous = db.execute(
            "SELECT * FROM receipts WHERE shop_id=? AND id=?", key
        ).fetchone()
        if previous:
            if any(
                previous[k] != r.get(k) for k in ("type", "payment_id", "refund_id")
            ):
                raise ValueError("Изменена привязка чека")
            transition(db, "receipts", shop, r["id"], r["status"])
        else:
            db.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?,?)",
                (*key, r.get("payment_id"), r.get("refund_id"), r["type"], r["status"]),
            )
            audit(db, shop, "receipt." + r["status"], r["id"])


def ledger(path, gateway, customer=None):
    with connection(path, readonly=True) as db:
        bound(db, gateway)
        sql = "SELECT * FROM internal_ledger WHERE shop_id=?"
        args = [gateway.shop]
        if customer is not None:
            sql += " AND customer_id=?"
            args.append(customer)
        rows = [
            dict(r) for r in db.execute(sql + " ORDER BY order_id,kind,object_id", args)
        ]
    return {"entries": rows, "balance_kopecks": sum(r["delta_kopecks"] for r in rows)}


async def reconcile(path, gateway, key, *, guard=None):
    try:
        return await _reconcile(path, gateway, key, guard)
    except ValueError:
        with transaction(path) as db:
            bound(db, gateway)
            operation(db, gateway.shop, key)
            audit(db, gateway.shop, "verification.rejected", key)
        raise


async def _reconcile(path, gateway, key, guard):
    shop = gateway.shop
    with connection(path, readonly=True) as db:
        bound(db, gateway)
        op = operation(db, shop, key)
    if op["state"] != "linked":
        raise ValueError(
            "Сначала восстановите связь с намерением без повторной отправки"
        )
    pid = op["provider_id"]
    invoice = None
    if op["kind"] == "invoice":
        invoice = await gateway.call("get_invoice", {"id": pid})
        if invoice["id"] != pid or amount_of(invoice) != op["amount_kopecks"]:
            raise ValueError("Счёт не соответствует намерению")
        pid = (invoice.get("payment_details") or {}).get("id")
        if not pid:
            with transaction(path) as db:
                transition(db, "invoices", shop, invoice["id"], invoice["status"])
            return {
                "status": invoice["status"],
                "receipt": "awaiting_payment",
                "credited_now": False,
            }
    elif op["kind"] == "refund":
        pid = op["source_payment"]
    payment = await gateway.call("get_payment", {"id": pid})
    if payment["id"] != pid or payment["status"] not in (
        "pending",
        "waiting_for_capture",
        "succeeded",
        "canceled",
    ):
        raise ValueError("Некорректный платёж или статус")
    amount = amount_of(payment)
    pay_checks = verified_receipts(
        [r async for r in pages(gateway, "get_receipts", payment_id=pid)],
        "payment",
        pid,
        pid,
        amount,
    )
    refunds = {r["id"]: r async for r in pages(gateway, "get_refunds", payment_id=pid)}
    if op["kind"] == "refund":
        detail = await gateway.call("get_refund", {"id": op["provider_id"]})
        if (
            detail["id"] != op["provider_id"]
            or amount_of(detail) != op["amount_kopecks"]
        ):
            raise ValueError("Возврат не соответствует намерению")
        refunds[detail["id"]] = detail
    checks = {}
    for rid, r in refunds.items():
        if (
            r["payment_id"] != pid
            or r["status"] not in ("pending", "succeeded", "canceled")
            or amount_of(r) <= 0
        ):
            raise ValueError("Некорректный возврат")
        checks[rid] = verified_receipts(
            [c async for c in pages(gateway, "get_receipts", refund_id=rid)],
            "refund",
            rid,
            pid,
            amount_of(r),
        )

    with (
        transaction(path) as db,
        guard(db, payment, refunds, pay_checks, checks) if guard else nullcontext(),
    ):
        row = db.execute(
            "SELECT * FROM orders WHERE shop_id=? AND id=?", (shop, op["order_id"])
        ).fetchone()
        if amount != row["amount_kopecks"]:
            raise ValueError("Платёж не соответствует сумме заказа")
        prior = db.execute(
            "SELECT * FROM payments WHERE shop_id=? AND id=?", (shop, pid)
        ).fetchone()
        if prior and (
            prior["order_id"] != row["id"] or prior["amount_kopecks"] != amount
        ):
            raise ValueError("Платёж связан с другим заказом")
        if invoice:
            if not prior:
                db.execute(
                    "INSERT INTO payments VALUES (?,?,?,?,?,NULL)",
                    (shop, pid, row["id"], payment["status"], amount),
                )
            transition(db, "invoices", shop, invoice["id"], invoice["status"])
            old_pid = db.execute(
                "SELECT payment_id FROM invoices WHERE shop_id=? AND id=?",
                (shop, invoice["id"]),
            ).fetchone()[0]
            if old_pid not in (None, pid):
                raise ValueError("Изменён платёж счёта")
            db.execute(
                "UPDATE invoices SET payment_id=? WHERE shop_id=? AND id=?",
                (pid, shop, invoice["id"]),
            )
        transition(db, "payments", shop, pid, payment["status"])
        if (
            op["save_method"]
            and payment["status"] == "succeeded"
            and payment.get("payment_method_id")
        ):
            if prior and prior["saved_method_id"] not in (
                None,
                payment["payment_method_id"],
            ):
                raise ValueError("Изменён сохранённый способ оплаты")
            db.execute(
                "UPDATE payments SET saved_method_id=? WHERE shop_id=? AND id=?",
                (payment["payment_method_id"], shop, pid),
            )
        persist_receipts(db, shop, pay_checks)
        for rid, r in refunds.items():
            existing = db.execute(
                "SELECT * FROM refunds WHERE shop_id=? AND id=?", (shop, rid)
            ).fetchone()
            if existing:
                if existing["payment_id"] != pid or existing[
                    "amount_kopecks"
                ] != amount_of(r):
                    raise ValueError("Изменён платёж или сумма возврата")
                transition(db, "refunds", shop, rid, r["status"])
            else:
                db.execute(
                    "INSERT INTO refunds VALUES (?,?,?,?,?)",
                    (shop, rid, pid, r["status"], amount_of(r)),
                )
                audit(db, shop, "refund.observed." + r["status"], rid)
            persist_receipts(db, shop, checks[rid])
        succeeded = db.execute(
            "SELECT * FROM refunds WHERE shop_id=? AND payment_id=? AND status='succeeded'",
            (shop, pid),
        ).fetchall()
        if sum(r["amount_kopecks"] for r in succeeded) > amount:
            raise ValueError("Совокупный возврат превышает платёж")
        has_credit = db.execute(
            "SELECT 1 FROM order_credits WHERE shop_id=? AND payment_id=?", (shop, pid)
        ).fetchone()
        receipt_ok = any(r["status"] == "succeeded" for r in pay_checks)
        credited = False
        if not has_credit and payment["status"] == "succeeded" and receipt_ok:
            credited = post_credit(db, shop, pid, row)
        if has_credit or credited:
            for r in succeeded:
                if db.execute(
                    "INSERT INTO refund_debits VALUES (?,?,?,?) ON CONFLICT(shop_id,refund_id) DO NOTHING",
                    (shop, r["id"], pid, r["amount_kopecks"]),
                ).rowcount:
                    advance(db, shop)
                    audit(db, shop, "refund.debit", r["id"])
        balance = db.execute(
            "SELECT coalesce(sum(delta_kopecks),0) FROM internal_ledger WHERE shop_id=? AND customer_id=?",
            (shop, row["customer_id"]),
        ).fetchone()[0]
    return {
        "status": payment["status"],
        "receipt": "verified" if receipt_ok else "missing_or_pending",
        "credited_now": credited,
        "balance_kopecks": balance,
        "refunds_missing_receipt": sum(
            not any(c["status"] == "succeeded" for c in checks.get(r["id"], []))
            for r in succeeded
        ),
    }

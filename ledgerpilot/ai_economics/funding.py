"""Operator-scoped funding proposals. Only LP-02 can create an external operation."""

import hashlib
import json
from pathlib import Path
from uuid import uuid4

from ledgerpilot.ai_economics.book import KOPECK, account
from ledgerpilot.ledger.checkpoint import project_checkpoint
from ledgerpilot.ledger.db import connection, transaction
from ledgerpilot.ledger.money import format_rubles
from ledgerpilot.payment_integrity.operations import (
    issue,
    order,
    receipt,
    recover,
    saved_method,
)
from ledgerpilot.payment_integrity.reconcile import reconcile


def settings_row(db, shop, customer):
    return db.execute(
        "SELECT * FROM econ_accounts WHERE shop=? AND customer=?", (shop, customer)
    ).fetchone()


def configure(service, customer, *, threshold_k, single_k, total_k, autopay, source):
    if (
        any(
            type(n) is not int or not 0 <= n <= 100_000_000
            for n in (threshold_k, single_k, total_k)
        )
        or single_k > total_k
    ):
        raise ValueError("Неверные пределы пополнения")
    with transaction(service.db) as db:
        account(db, service.source, service.gateway, customer)
        shop = service.gateway.shop
        if autopay:
            path = Path(
                db.execute(
                    "SELECT ledger_path FROM econ_sources WHERE shop=?", (shop,)
                ).fetchone()[0]
            )
            with connection(path, readonly=True) as src:
                saved_method(src, shop, source, customer, 1)
        project_checkpoint(db, renew=True)
        db.execute(
            """UPDATE econ_accounts SET threshold_k=?,single_k=?,total_k=?,autopay=?,mandate_payment=?,version=version+1
                      WHERE shop=? AND customer=?""",
            (
                threshold_k,
                single_k,
                total_k,
                int(autopay),
                source if autopay else None,
                shop,
                customer,
            ),
        )
        db.execute(
            "UPDATE econ_funding SET state='stale' WHERE state='proposed' AND task IN (SELECT id FROM econ_tasks WHERE shop=? AND customer=?)",
            (shop, customer),
        )


def remaining(db, acct):
    total = db.execute(
        """SELECT coalesce(sum(f.amount_k),0) FROM econ_funding f JOIN econ_tasks t ON t.id=f.task
                      WHERE t.shop=? AND t.customer=? AND f.state IN ('authorized','linked','paid','unknown')""",
        (acct["shop"], acct["customer"]),
    ).fetchone()[0]
    return acct["total_k"] - total


def propose(db, t, kind, available=None):
    if kind not in ("payment", "invoice", "autopay"):
        raise ValueError("Вид операции")
    a = settings_row(db, t["shop"], t["customer"])
    if t["state"] not in ("funding", "quoted"):
        raise ValueError("Нет открытой оценки")
    if kind == "autopay" and (not a["autopay"] or not a["mandate_payment"]):
        raise PermissionError("Автоплатежи выключены")
    old = db.execute(
        "SELECT * FROM econ_funding WHERE task=? AND state IN ('proposed','authorized','linked','unknown')",
        (t["id"],),
    ).fetchone()
    if old and old["state"] != "proposed":
        return dict(old)
    if available is None:
        if t["state"] != "funding":
            raise ValueError("Нужна актуальная проверка остатка")
        deficit = t["needed"]
    else:
        deficit = json.loads(t["last_quote"])[0]["charge_cap"] - available
    amount = (deficit + a["threshold_k"] * KOPECK + KOPECK - 1) // KOPECK
    if amount <= 0:
        if old:
            db.execute("UPDATE econ_funding SET state='stale' WHERE id=?", (old["id"],))
        return None
    if old and (
        old["amount_k"] != amount
        or old["kind"] != kind
        or old["version"] != a["version"]
    ):
        db.execute("UPDATE econ_funding SET state='stale' WHERE id=?", (old["id"],))
        old = None
    if amount > min(a["single_k"], remaining(db, a)):
        return None
    if old:
        return dict(old)
    key = uuid4().hex
    db.execute(
        "INSERT INTO econ_funding(id,task,version,kind,amount_k,source,state) VALUES (?,?,?,?,?,?,'proposed')",
        (
            key,
            t["id"],
            a["version"],
            kind,
            amount,
            a["mandate_payment"] if kind == "autopay" else None,
        ),
    )
    return dict(db.execute("SELECT * FROM econ_funding WHERE id=?", (key,)).fetchone())


def get(db, service, tid, fid):
    t = service.get(db, tid)
    f = db.execute(
        "SELECT * FROM econ_funding WHERE task=? AND id=?", (tid, fid)
    ).fetchone()
    if not f:
        raise KeyError("Предложение не найдено")
    path = Path(
        db.execute(
            "SELECT ledger_path FROM econ_sources WHERE shop=?", (t["shop"],)
        ).fetchone()[0]
    )
    if path != service.source.resolve():
        raise PermissionError("Для пополнения откройте исходный платёжный реестр")
    return t, f, path


async def authorize(service, tid, fid, *, amount_k, kind, version, email, confirmed):
    if confirmed is not True:
        raise PermissionError("Необходимо отдельное подтверждение")
    with transaction(service.db) as db:
        t, f, path = get(db, service, tid, fid)
        a = settings_row(db, t["shop"], t["customer"])
        # The same confirmation can resume an interrupted local handoff to LP-02.
        # Its durable intention key prevents a second external creation.
        signature = hashlib.sha256(
            json.dumps(
                [
                    t["shop"],
                    t["customer"],
                    fid,
                    version,
                    kind,
                    amount_k,
                    f["source"],
                    email,
                ]
            ).encode()
        ).hexdigest()
        retry = f["state"] == "authorized"
        prior = db.execute(
            "SELECT 1 FROM audit_events WHERE shop_id='lp04' AND object_id=? AND action=?",
            (fid, "funding.confirm." + signature),
        ).fetchone()
        if (
            f["state"] not in ("proposed", "authorized")
            or t["state"] not in ("funding", "quoted")
            or (amount_k, kind, version) != (f["amount_k"], f["kind"], f["version"])
            or version != a["version"]
            or amount_k
            > min(a["single_k"], remaining(db, a) + (amount_k if retry else 0))
            or kind == "autopay"
            and not a["autopay"]
            or retry
            and not prior
        ):
            raise PermissionError("Предел или параметры предложения изменились")
        wallet = account(db, path, service.gateway, t["customer"])
        deficit = json.loads(t["last_quote"])[0]["charge_cap"] - wallet["available"]
        if (deficit + a["threshold_k"] * KOPECK + KOPECK - 1) // KOPECK != amount_k:
            raise ValueError("Изменился остаток клиента")
        receipt(amount_k, email)
        if not retry:
            project_checkpoint(db, renew=True)
            db.execute("UPDATE econ_funding SET state='authorized' WHERE id=?", (fid,))
            db.execute(
                "INSERT INTO audit_events(shop_id,action,object_id) VALUES ('lp04',?,?)",
                ("funding.confirm." + signature, fid),
            )
    order(path, service.gateway, fid, t["customer"], format_rubles(amount_k))
    op = await issue(
        path,
        service.gateway,
        fid,
        fid,
        kind=kind,
        email=email,
        source=f["source"],
        confirmed=True,
    )
    with transaction(service.db) as db:
        db.execute(
            "UPDATE econ_funding SET state=? WHERE id=? AND state='authorized'",
            ("linked" if op["state"] == "linked" else "unknown", fid),
        )
    return {"state": op["state"], "payment_url": op.get("payment_url")}


async def verify(service, tid, fid, candidate=None):
    with connection(service.db, readonly=True) as db:
        t, f, path = get(db, service, tid, fid)
    if f["state"] == "paid":
        return {"state": "paid"}
    if f["state"] not in ("linked", "unknown", "authorized"):
        raise ValueError("Платёж не подтверждён оператором")
    with connection(path, readonly=True) as src:
        op = src.execute(
            "SELECT state FROM payment_operations WHERE shop_id=? AND request_id=?",
            (t["shop"], fid),
        ).fetchone()
    if not op:
        # LP-02 persists the intention before any provider write. A fresh approval is safe.
        with transaction(service.db) as db:
            if f["state"] == "authorized":
                return {"state": "authorized", "operator_review": True}
        raise ValueError("Намерение отсутствует")
    if op[0] != "linked":
        resolution = await recover(path, service.gateway, fid, candidate)
        if resolution["state"] != "linked":
            return {"state": "unknown"}
    sync = await reconcile(path, service.gateway, fid)
    if sync["status"] == "canceled":
        with transaction(service.db) as db:
            db.execute("UPDATE econ_funding SET state='canceled' WHERE id=?", (fid,))
        return {"state": "canceled"}
    if sync["status"] != "succeeded" or sync["receipt"] != "verified":
        return {"state": "waiting"}
    with connection(path, readonly=True) as src:
        credit = src.execute(
            "SELECT amount_kopecks FROM order_credits WHERE shop_id=? AND order_id=? AND customer_id=?",
            (t["shop"], fid, t["customer"]),
        ).fetchone()
        if not credit or credit[0] != f["amount_k"]:
            raise ValueError("Пополнение не сверено")
    with transaction(service.db) as db:
        db.execute("UPDATE econ_funding SET state='paid' WHERE id=?", (fid,))
    return {"state": "paid"}

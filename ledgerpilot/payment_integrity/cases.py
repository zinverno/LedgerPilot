import json

from ledgerpilot.ledger.db import connection, transaction

from .detection import classify, digest, local, observed
from .operations import bound


def summary(s):
    l = s["local"]
    return {
        "order": {
            "amount": l["order"]["amount_kopecks"],
            "currency": "RUB",
            "source": "synthetic_order" if l["synthetic"] else "local_order",
        },
        "payments": [
            {
                **{
                    k: p[k]
                    for k in ("status", "amount", "currency", "receipt", "overdue")
                },
                "reference": digest(p["id"])[:16],
            }
            for p in s["remote"]
        ],
        "refunds": [
            {
                **{k: r[k] for k in ("status", "amount", "currency", "receipt")},
                "reference": digest(r["id"])[:16],
                "payment_reference": digest(p["id"])[:16],
            }
            for p in s["remote"]
            for r in p["refunds"]
        ],
        "ledger": [
            {"kind": r["kind"], "delta": r["delta_kopecks"]} for r in l["ledger"]
        ],
        "invoices": [
            {"status": i["status"], "payment_status": i["payment_status"]}
            for i in s["invoices"]
        ],
        "consent": l["consent"],
    }


def evidence(db, c, source, data, run=None):
    return db.execute(
        """INSERT INTO case_evidence(shop_id,case_id,revision,run_id,source,data)
                VALUES (?,?,?,?,?,?)""",
        (c["shop_id"], c["id"], c["revision"], run, source, json.dumps(data)),
    ).lastrowid


def case(db, shop, cid):
    row = db.execute(
        "SELECT * FROM integrity_cases WHERE shop_id=? AND id=?", (shop, cid)
    ).fetchone()
    if not row:
        raise KeyError("Случай не найден")
    return row


async def scan_order(path, gateway, oid, *, record_check=False):
    s = await observed(path, gateway, oid)
    findings = classify(s)
    key = digest(s)
    shop = gateway.shop
    ids = []
    with transaction(path) as db:
        bound(db, gateway)
        if local(db, shop, oid) != s["local"]:
            raise ValueError("Устаревшее наблюдение")
        existing = {
            c["kind"]: c
            for c in db.execute(
                "SELECT * FROM integrity_cases WHERE shop_id=? AND order_id=?",
                (shop, oid),
            )
        }
        for kind in sorted(set(existing) | set(findings)):
            old = existing.get(kind)
            finding = findings.get(kind)
            unchanged = (not finding and old["status"] == "closed") or (
                finding and old and old["digest"] == key and old["status"] != "closed"
            )
            if unchanged:
                if record_check:
                    evidence(
                        db,
                        old,
                        "recheck",
                        {"classification": finding or "resolved", "facts": summary(s)},
                    )
                if finding:
                    ids.append(old["id"])
                continue
            status = "open" if finding else "closed"
            if old:
                db.execute(
                    """UPDATE proposed_actions SET state='stale' WHERE shop_id=? AND case_id=?
                              AND state IN ('draft','pending','approved')""",
                    (shop, old["id"]),
                )
                db.execute(
                    """UPDATE integrity_cases SET revision=revision+1,status=?,digest=?,severity=?,certainty=?,impact=?
                            WHERE id=? AND shop_id=?""",
                    (
                        status,
                        key,
                        *(
                            [finding[k] for k in ("severity", "certainty", "impact")]
                            if finding
                            else [old["severity"], old["certainty"], old["impact"]]
                        ),
                        old["id"],
                        shop,
                    ),
                )
                cid = old["id"]
            else:
                cid = db.execute(
                    """INSERT INTO integrity_cases(shop_id,order_id,kind,severity,certainty,impact,status,revision,digest)
                      VALUES (?,?,?,?,?,?,?,1,?)""",
                    (
                        shop,
                        oid,
                        kind,
                        finding["severity"],
                        finding["certainty"],
                        finding["impact"],
                        status,
                        key,
                    ),
                ).lastrowid
            evidence(
                db,
                case(db, shop, cid),
                "verification" if not finding else "detection",
                {"classification": finding or "resolved", "facts": summary(s)},
            )
            if finding:
                ids.append(cid)
    return ids


async def scan_shop(path, gateway):
    with connection(path, readonly=True) as db:
        bound(db, gateway)
        orders = [
            r[0]
            for r in db.execute(
                "SELECT id FROM orders WHERE shop_id=? ORDER BY id", (gateway.shop,)
            )
        ]
    found = []
    failed = 0
    for oid in orders:
        try:
            found.extend(await scan_order(path, gateway, oid))
        except (ValueError, ExceptionGroup, TimeoutError):
            failed += 1
    return {"cases": found, "orders": len(orders), "incomplete_orders": failed}

"""Build an isolated missing-credit order from one verified LP-02 payment, read-only at source."""

import os
from pathlib import Path

from ledgerpilot.integrations.yookassa import YooKassa
from ledgerpilot.ledger.db import connection, migrate, transaction

from .operations import bind_shop, bound, order


def prepare(settings, target: Path, request_id: str):
    source = settings.ledgerpilot_db
    if source.resolve() == target.resolve():
        raise ValueError("Нужна новая отдельная база")
    g = YooKassa(settings)
    with connection(source, readonly=True) as db:
        bound(db, g)
        op = db.execute(
            """SELECT x.*,p.status FROM payment_operations x JOIN payments p
            ON (x.shop_id,x.provider_id,x.order_id)=(p.shop_id,p.id,p.order_id)
            JOIN order_credits c ON (p.shop_id,p.id,p.order_id)=(c.shop_id,c.payment_id,c.order_id)
            WHERE x.shop_id=? AND x.request_id=? AND x.kind='payment' AND x.state='linked'
            AND p.status='succeeded' AND x.amount_kopecks=50000 AND c.amount_kopecks=50000""",
            (g.shop, request_id),
        ).fetchone()
        if not op:
            raise ValueError("Исходный подтверждённый платёж на 500 ₽ не найден")
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    migrate(target)
    bind_shop(target, g)
    order(target, g, "pilot-order", "pilot-client", "500.00")
    with transaction(target) as db:
        db.execute("INSERT INTO pilot_orders VALUES (?,'pilot-order')", (g.shop,))
        db.execute(
            "INSERT INTO payments VALUES (?,?,'pilot-order','succeeded',50000,NULL)",
            (g.shop, op["provider_id"]),
        )
        db.execute(
            """INSERT INTO payment_operations(shop_id,request_id,order_id,kind,amount_kopecks,
            fingerprint,marker,state,provider_id,save_method) VALUES (?,'pilot-intent','pilot-order','payment',
            50000,'isolated-fixture',?,'linked',?,0)""",
            (g.shop, op["marker"], op["provider_id"]),
        )
    return target


if __name__ == "__main__":
    import argparse

    from ledgerpilot.integrations.keyring import application_settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument(
        "--request-id", required=True, help="Local LP-02 payment intent key"
    )
    args = parser.parse_args()
    prepare(application_settings(), args.target, args.request_id)
    print("Изолированный тестовый заказ готов к сверке.")

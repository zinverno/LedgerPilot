"""Локальное начисление по уже зарегистрированному платежу ЮKassa."""

from pathlib import Path

from ledgerpilot.ledger.checkpoint import advance
from ledgerpilot.ledger.db import transaction


def credit_order(path: Path, shop_id: str, payment_id: str) -> bool:
    """Начислить один раз. Точный повтор возвращает False, расхождение требует разбора."""
    with transaction(path) as db:
        if db.execute(
            "SELECT 1 FROM order_credits WHERE shop_id=? AND payment_id=?",
            (shop_id, payment_id),
        ).fetchone():
            return False
        if db.execute(
            """SELECT 1 FROM payments p JOIN payment_operations x
                         ON (p.shop_id,p.order_id)=(x.shop_id,x.order_id)
                         WHERE p.shop_id=? AND p.id=?""",
            (shop_id, payment_id),
        ).fetchone():
            raise ValueError("Для платежей MCP требуется сверка по чеку")
        order = db.execute(
            """SELECT o.id, o.customer_id, o.amount_kopecks FROM payments p
               JOIN orders o ON o.shop_id=p.shop_id AND o.id=p.order_id
               WHERE p.shop_id=? AND p.id=? AND p.status='succeeded'
                 AND o.amount_kopecks=p.amount_kopecks
                 AND NOT EXISTS (SELECT 1 FROM refunds r WHERE r.shop_id=p.shop_id
                                 AND r.payment_id=p.id AND r.status!='canceled')""",
            (shop_id, payment_id),
        ).fetchone()
        if not order:
            raise ValueError(
                "Нет подтверждённого платежа на сумму заказа без действующих возвратов"
            )
        return post_credit(db, shop_id, payment_id, order)


def post_credit(db, shop_id, payment_id, order):
    advance(db, shop_id)
    db.execute(
        """INSERT INTO order_credits(shop_id, order_id, payment_id, customer_id, amount_kopecks)
           VALUES (?, ?, ?, ?, ?)""",
        (
            shop_id,
            order["id"],
            payment_id,
            order["customer_id"],
            order["amount_kopecks"],
        ),
    )
    db.execute(
        "INSERT INTO audit_events(shop_id,action,object_id) VALUES (?,'order.credit',?)",
        (shop_id, payment_id),
    )
    return True

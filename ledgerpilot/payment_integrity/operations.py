"""Одна попытка отправки на локальный ключ, в том числе при потере ответа."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import uuid4

from ledgerpilot.integrations.yookassa import pages, validate_contract
from ledgerpilot.ledger.checkpoint import advance
from ledgerpilot.ledger.db import connection, transaction
from ledgerpilot.ledger.money import format_rubles, kopecks


def audit(db, shop, action, obj):
    db.execute(
        "INSERT INTO audit_events(shop_id,action,object_id) VALUES (?,?,?)",
        (shop, action, obj),
    )


def bind_shop(path, gateway):
    """Только локальный оператор после сверки пары ShopID/токен с выдачей бота."""
    if not gateway.token.get_secret_value() or not gateway.shop.isdecimal():
        raise ValueError("Нужны токен и ShopID")
    with transaction(path) as db:
        db.execute(
            "INSERT INTO shops VALUES (?, 'Тестовый магазин', 1) ON CONFLICT DO NOTHING",
            (gateway.shop,),
        )
        if not db.execute(
            "SELECT is_test FROM shops WHERE id=?", (gateway.shop,)
        ).fetchone()[0]:
            raise PermissionError("Реальный магазин")
        old = db.execute(
            "SELECT token_digest FROM test_connections WHERE shop_id=?", (gateway.shop,)
        ).fetchone()
        if old:
            if old[0] != gateway.digest:
                raise PermissionError("К магазину уже привязан другой токен")
            return
        db.execute(
            "INSERT INTO test_connections(shop_id,token_digest) VALUES (?,?)",
            (gateway.shop, gateway.digest),
        )
        audit(db, gateway.shop, "shop.operator_verified", gateway.shop)


def bound(db, gateway):
    if not db.execute(
        """SELECT 1 FROM test_connections b JOIN shops s ON s.id=b.shop_id
                         WHERE b.shop_id=? AND b.token_digest=? AND s.is_test=1""",
        (gateway.shop, gateway.digest),
    ).fetchone():
        raise PermissionError("Пара тестовый магазин/токен не сверена оператором")


def order(path, gateway, order_id, customer, rubles):
    amount = kopecks(rubles)
    if not amount or not all(
        re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", k) for k in (order_id, customer)
    ):
        raise ValueError("Некорректный заказ")
    shop = gateway.shop
    with transaction(path) as db:
        bound(db, gateway)
        existing = db.execute(
            "SELECT customer_id,amount_kopecks FROM orders WHERE shop_id=? AND id=?",
            (shop, order_id),
        ).fetchone()
        if existing:
            if tuple(existing) != (customer, amount):
                raise ValueError("Изменены данные существующего заказа")
            return order_id
        db.execute(
            "INSERT INTO customers VALUES (?,?) ON CONFLICT DO NOTHING",
            (shop, customer),
        )
        db.execute(
            "INSERT INTO orders VALUES (?,?,?,?)", (shop, order_id, customer, amount)
        )
        audit(db, shop, "order.created", order_id)
    return order_id


def money(amount):
    return {"value": format_rubles(amount), "currency": "RUB"}


def amount_of(obj):
    if obj["amount"]["currency"] != "RUB":
        raise ValueError("Валюта операции не RUB")
    return kopecks(obj["amount"]["value"])


PRODUCT = "Тестовый внутренний лимит LedgerPilot"


def receipt(amount, email):
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 254:
        raise ValueError("Нужен адрес тестового чека")
    item = {
        "description": PRODUCT,
        "amount": money(amount),
        "quantity": 1,
        "measure": "piece",
        "payment_mode": "full_payment",
        "payment_subject": "service",
        "vat_code": 1,
    }
    return {
        "customer": {"email": email},
        "items": [item],
        "tax_system_code": 1,
        "internet": True,
    }


def safe_url(url):
    if url is None:
        return None
    u = urlsplit(url)
    host = u.hostname or ""
    if (
        u.scheme != "https"
        or u.username
        or u.password
        or u.port not in (443, None)
        or not any(
            host == d or host.endswith("." + d) for d in ("yoomoney.ru", "yookassa.ru")
        )
    ):
        raise ValueError("Некорректный адрес подтверждения")
    return url


def mandate(path, gateway, payment_id, customer, limit, *, consent):
    if consent is not True:
        raise PermissionError("Нужно отдельное согласие владельца способа оплаты")
    cap = kopecks(limit)
    with transaction(path) as db:
        bound(db, gateway)
        row = db.execute(
            """SELECT p.saved_method_id FROM payments p JOIN orders o
              ON (o.shop_id,o.id)=(p.shop_id,p.order_id) JOIN payment_operations x
              ON (x.shop_id,x.order_id)=(o.shop_id,o.id) AND x.kind='payment' AND x.save_method=1
              WHERE p.shop_id=? AND p.id=? AND p.status='succeeded' AND o.customer_id=?""",
            (gateway.shop, payment_id, customer),
        ).fetchone()
        if not row or not row[0] or cap <= 0:
            raise ValueError("Отсутствует сохранённый способ или лимит")
        db.execute(
            """INSERT INTO mandates VALUES (?,?,?,?,1)
            ON CONFLICT(shop_id,payment_id) DO UPDATE SET limit_kopecks=excluded.limit_kopecks,active=1""",
            (gateway.shop, payment_id, customer, cap),
        )
        advance(db, gateway.shop)
        audit(db, gateway.shop, f"mandate.limit.{cap}", payment_id)


def revoke(path, gateway, payment_id):
    with transaction(path) as db:
        bound(db, gateway)
        if db.execute(
            "UPDATE mandates SET active=0 WHERE shop_id=? AND payment_id=? AND active=1",
            (gateway.shop, payment_id),
        ).rowcount:
            advance(db, gateway.shop)
            audit(db, gateway.shop, "mandate.revoked", payment_id)


def saved_method(db, shop, source, customer, amount):
    row = db.execute(
        """SELECT p.saved_method_id,m.limit_kopecks FROM mandates m JOIN payments p
        ON (p.shop_id,p.id)=(m.shop_id,m.payment_id)
        WHERE m.shop_id=? AND m.payment_id=? AND m.customer_id=? AND m.active=1""",
        (shop, source, customer),
    ).fetchone()
    used = db.execute(
        """SELECT coalesce(sum(amount_kopecks),0) FROM payment_operations
        WHERE shop_id=? AND kind='autopay' AND source_payment=?""",
        (shop, source),
    ).fetchone()[0]
    if not row or not row[0] or amount > row[1] - used:
        raise PermissionError(
            "Нет действующего согласия или исчерпан лимит автоплатежей"
        )
    return row[0]


def refund_remaining(db, shop, source, order_id):
    row = db.execute(
        """SELECT amount_kopecks FROM payments WHERE shop_id=? AND id=?
                        AND order_id=? AND status='succeeded'""",
        (shop, source, order_id),
    ).fetchone()
    # Учесть внешние возвраты и все ещё неопределённые локальные попытки ровно один раз.
    used = db.execute(
        """SELECT coalesce(sum(amount_kopecks),0) FROM (
        SELECT amount_kopecks FROM refunds WHERE shop_id=? AND payment_id=? AND status!='canceled'
        UNION ALL SELECT x.amount_kopecks FROM payment_operations x WHERE x.shop_id=?
        AND x.source_payment=? AND x.kind='refund' AND NOT EXISTS
        (SELECT 1 FROM refunds r WHERE r.shop_id=x.shop_id AND r.id=x.provider_id))""",
        (shop, source, shop, source),
    ).fetchone()[0]
    if not row:
        raise ValueError("Исходный успешный платёж отсутствует")
    return row[0] - used


def record_response(db, op, obj):
    kind, shop, order_id = op["kind"], op["shop_id"], op["order_id"]
    if not obj.get("id") or amount_of(obj) != op["amount_kopecks"]:
        raise ValueError("Сумма или идентификатор ответа не соответствует намерению")
    if kind == "refund" and obj.get("payment_id") != op["source_payment"]:
        raise ValueError("Чужой платёж возврата")
    if obj.get("description") is not None and obj["description"] != op["marker"]:
        raise ValueError("Иное назначение операции")
    url = safe_url(obj.get("url") if kind == "invoice" else obj.get("confirmation_url"))
    table = {
        "payment": "payments",
        "autopay": "payments",
        "refund": "refunds",
        "invoice": "invoices",
    }[kind]
    existing = db.execute(
        f"SELECT * FROM {table} WHERE shop_id=? AND id=?", (shop, obj["id"])
    ).fetchone()
    if existing:
        if existing["amount_kopecks"] != op["amount_kopecks"] or (
            existing["payment_id"] != op["source_payment"]
            if kind == "refund"
            else existing["order_id"] != order_id
        ):
            raise ValueError("Объект провайдера уже связан с другой операцией")
    elif kind == "refund":
        db.execute(
            "INSERT INTO refunds VALUES (?,?,?,?,?)",
            (
                shop,
                obj["id"],
                op["source_payment"],
                obj["status"],
                op["amount_kopecks"],
            ),
        )
    elif kind == "invoice":
        db.execute(
            "INSERT INTO invoices VALUES (?,?,?,NULL,?,?)",
            (shop, obj["id"], order_id, obj["status"], op["amount_kopecks"]),
        )
    else:
        db.execute(
            "INSERT INTO payments VALUES (?,?,?,?,?,NULL)",
            (shop, obj["id"], order_id, obj["status"], op["amount_kopecks"]),
        )
    db.execute(
        """UPDATE payment_operations SET state='linked',provider_id=?,payment_url=?
                  WHERE shop_id=? AND request_id=?""",
        (obj["id"], url, shop, op["request_id"]),
    )
    audit(db, shop, f"{kind}.linked.{obj['status']}", op["request_id"])


async def issue(
    path,
    gateway,
    order_id,
    request_id,
    *,
    kind="payment",
    email="buyer@example.com",
    confirmed=False,
    rubles=None,
    source=None,
    save_consent=False,
):
    if confirmed is not True or kind not in ("payment", "invoice", "refund", "autopay"):
        raise PermissionError("Нужно подтверждение конкретной операции")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", request_id):
        raise ValueError("Некорректный ключ запроса")
    if (kind in ("refund", "autopay")) != bool(source) or (
        kind != "payment" and save_consent
    ):
        raise ValueError("Некорректный источник или согласие")
    shop = gateway.shop
    if kind == "refund":
        with connection(path, readonly=True) as db:
            bound(db, gateway)
            replay = db.execute(
                "SELECT 1 FROM payment_operations WHERE shop_id=? AND request_id=?",
                (shop, request_id),
            ).fetchone()
            parent = db.execute(
                """SELECT x.request_id FROM payment_operations x JOIN payments p
                ON (x.shop_id,x.order_id)=(p.shop_id,p.order_id) WHERE x.shop_id=? AND x.order_id=?
                AND p.id=? AND x.kind!='refund' AND x.state='linked'""",
                (shop, order_id, source),
            ).fetchone()
        if not replay:
            if not parent:
                raise ValueError("Исходное платёжное намерение отсутствует")
            from .reconcile import reconcile

            await reconcile(path, gateway, parent[0])
    with transaction(path) as db:
        bound(db, gateway)
        row = db.execute(
            "SELECT * FROM orders WHERE shop_id=? AND id=?", (shop, order_id)
        ).fetchone()
        if not row:
            raise KeyError("Заказ не найден")
        amount = kopecks(rubles) if rubles is not None else row["amount_kopecks"]
        if amount <= 0 or (kind != "refund" and amount != row["amount_kopecks"]):
            raise ValueError("Некорректная сумма")
        requested = "remaining" if kind == "refund" and rubles is None else amount
        signature = hashlib.sha256(
            json.dumps(
                [order_id, kind, requested, email, source, save_consent]
            ).encode()
        ).hexdigest()
        old = db.execute(
            "SELECT * FROM payment_operations WHERE shop_id=? AND request_id=?",
            (shop, request_id),
        ).fetchone()
        if old:
            if old["fingerprint"] != signature:
                raise ValueError("Конфликт ключа операции")
            return public_op(old)
        if kind != "refund" and db.execute(
            """SELECT 1 FROM payments WHERE shop_id=? AND order_id=?
               UNION ALL SELECT 1 FROM invoices WHERE shop_id=? AND order_id=? LIMIT 1""",
            (shop, order_id, shop, order_id),
        ).fetchone():
            raise ValueError("По заказу уже зарегистрирован платёж или счёт")
        if kind == "refund":
            remaining = refund_remaining(db, shop, source, order_id)
            if rubles is None:
                amount = remaining
            if amount <= 0 or amount > remaining:
                raise ValueError("Возврат превышает доступный остаток")
        fiscal = receipt(amount, email)
        marker = f"LedgerPilot {uuid4().hex}"
        args = {"amount": money(amount), "description": marker, "receipt": fiscal}
        if kind == "invoice":
            args.update(
                cart=[{"description": PRODUCT, "price": money(amount), "quantity": 1}],
                expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(
                    timespec="seconds"
                ),
            )
        if kind == "refund":
            args["payment_id"] = source
        if kind == "autopay":
            args["payment_method_id"] = saved_method(
                db, shop, source, row["customer_id"], amount
            )
        if save_consent:
            args["save_payment_method"] = "optional"
        tool = {"invoice": "create_invoice", "refund": "create_refund"}.get(
            kind, "create_payment"
        )
        validate_contract(tool, "inputSchema", args)
        db.execute(
            """INSERT INTO payment_operations(shop_id,request_id,order_id,kind,amount_kopecks,
            fingerprint,marker,state,source_payment,save_method) VALUES (?,?,?,?,?,?,?,'sending',?,?)""",
            (
                shop,
                request_id,
                order_id,
                kind,
                amount,
                signature,
                marker,
                source,
                int(save_consent),
            ),
        )
        advance(db, shop)
        audit(db, shop, f"{kind}.sending", request_id)
        if save_consent:
            audit(db, shop, "method.save_consent", request_id)
    try:
        result = await gateway.call(tool, args)
        with transaction(path) as db:
            op = operation(db, shop, request_id)
            if op["state"] != "linked":
                record_response(db, op, result)
    except Exception:
        with transaction(path) as db:
            if db.execute(
                """UPDATE payment_operations SET state='unknown' WHERE shop_id=?
                             AND request_id=? AND state='sending'""",
                (shop, request_id),
            ).rowcount:
                audit(db, shop, f"{kind}.unknown", request_id)
        # Даже ошибка разбора ответа может последовать за фактическим созданием у провайдера.
    with connection(path, readonly=True) as db:
        return public_op(operation(db, shop, request_id))


def operation(db, shop, key):
    op = db.execute(
        "SELECT * FROM payment_operations WHERE shop_id=? AND request_id=?", (shop, key)
    ).fetchone()
    if not op:
        raise KeyError("Операция не найдена")
    return op


def public_op(op):
    return {
        k: op[k]
        for k in (
            "request_id",
            "order_id",
            "kind",
            "amount_kopecks",
            "state",
            "provider_id",
            "payment_url",
        )
    }


async def recover(path, gateway, key, candidate=None):
    """Восстановить связь чтением. Для счёта нужен ID из кабинета."""
    with connection(path, readonly=True) as db:
        bound(db, gateway)
        op = operation(db, gateway.shop, key)
    if op["state"] == "linked":
        return public_op(op)
    kind = op["kind"]
    if candidate:
        tool = {"refund": "get_refund", "invoice": "get_invoice"}.get(
            kind, "get_payment"
        )
        rows = [await gateway.call(tool, {"id": candidate})]
        if rows[0]["id"] != candidate:
            raise ValueError("Идентификатор ответа не совпал")
    elif kind == "invoice":
        raise ValueError("Для поиска счёта нужен идентификатор из кабинета")
    else:
        filters = {"payment_id": op["source_payment"]} if kind == "refund" else {}
        rows = [
            r
            async for r in pages(
                gateway,
                "get_refunds" if kind == "refund" else "get_payments",
                **filters,
            )
            if r.get("description") == op["marker"]
        ]
    if len(rows) != 1 or rows[0].get("description") != op["marker"]:
        raise ValueError("Однозначное соответствие намерению не установлено")
    with transaction(path) as db:
        current = operation(db, gateway.shop, key)
        if current["state"] != "linked":
            record_response(db, current, rows[0])
        return public_op(operation(db, gateway.shop, key))

CREATE TABLE shops (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    is_test INTEGER NOT NULL CHECK (is_test IN (0, 1))
) STRICT;

CREATE TABLE customers (
    shop_id TEXT NOT NULL REFERENCES shops(id),
    id TEXT NOT NULL,
    PRIMARY KEY (shop_id, id)
) STRICT;

CREATE TABLE orders (
    shop_id TEXT NOT NULL,
    id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK (amount_kopecks > 0),
    PRIMARY KEY (shop_id, id),
    FOREIGN KEY (shop_id, customer_id) REFERENCES customers(shop_id, id)
) STRICT;

CREATE TABLE payments (
    shop_id TEXT NOT NULL REFERENCES shops(id),
    id TEXT NOT NULL,
    order_id TEXT,
    status TEXT NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK (amount_kopecks > 0),
    saved_method_id TEXT,
    PRIMARY KEY (shop_id, id),
    FOREIGN KEY (shop_id, order_id) REFERENCES orders(shop_id, id)
) STRICT;

CREATE TABLE invoices (
    shop_id TEXT NOT NULL REFERENCES shops(id),
    id TEXT NOT NULL,
    order_id TEXT,
    payment_id TEXT,
    status TEXT NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK (amount_kopecks > 0),
    PRIMARY KEY (shop_id, id),
    FOREIGN KEY (shop_id, order_id) REFERENCES orders(shop_id, id),
    FOREIGN KEY (shop_id, payment_id) REFERENCES payments(shop_id, id)
) STRICT;

CREATE TABLE refunds (
    shop_id TEXT NOT NULL,
    id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    status TEXT NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK (amount_kopecks > 0),
    PRIMARY KEY (shop_id, id),
    UNIQUE (shop_id, id, payment_id),
    FOREIGN KEY (shop_id, payment_id) REFERENCES payments(shop_id, id)
) STRICT;

CREATE TABLE receipts (
    shop_id TEXT NOT NULL,
    id TEXT NOT NULL,
    payment_id TEXT,
    refund_id TEXT,
    type TEXT NOT NULL CHECK (type IN ('payment', 'refund')),
    status TEXT NOT NULL,
    PRIMARY KEY (shop_id, id),
    CHECK ((type = 'payment' AND payment_id IS NOT NULL AND refund_id IS NULL)
        OR (type = 'refund' AND refund_id IS NOT NULL)),
    FOREIGN KEY (shop_id, payment_id) REFERENCES payments(shop_id, id),
    FOREIGN KEY (shop_id, refund_id) REFERENCES refunds(shop_id, id),
    FOREIGN KEY (shop_id, refund_id, payment_id) REFERENCES refunds(shop_id, id, payment_id)
) STRICT;

CREATE TABLE order_credits (
    shop_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK (amount_kopecks > 0),
    PRIMARY KEY (shop_id, order_id),
    UNIQUE (shop_id, payment_id),
    FOREIGN KEY (shop_id, order_id) REFERENCES orders(shop_id, id),
    FOREIGN KEY (shop_id, payment_id) REFERENCES payments(shop_id, id),
    FOREIGN KEY (shop_id, customer_id) REFERENCES customers(shop_id, id)
) STRICT;

CREATE TABLE budgets (
    shop_id TEXT PRIMARY KEY REFERENCES shops(id),
    limit_nanorub INTEGER NOT NULL CHECK (limit_nanorub BETWEEN 0 AND 3000000000000)
) STRICT;

CREATE TRIGGER project_limit_insert AFTER INSERT ON budgets
WHEN (SELECT sum(limit_nanorub) FROM budgets) > 3000000000000
BEGIN
    SELECT RAISE(ABORT, 'RouterAI project budget exceeded');
END;

CREATE TABLE reservations (
    shop_id TEXT NOT NULL REFERENCES budgets(shop_id),
    id TEXT NOT NULL,
    reserved_nanorub INTEGER NOT NULL CHECK (reserved_nanorub > 0),
    state TEXT NOT NULL CHECK (state IN ('held', 'settled', 'released')),
    cost_nanorub INTEGER,
    PRIMARY KEY (shop_id, id),
    CHECK ((state = 'settled' AND cost_nanorub IS NOT NULL
              AND cost_nanorub BETWEEN 0 AND reserved_nanorub)
        OR (state IN ('held', 'released') AND cost_nanorub IS NULL))
) STRICT;

CREATE VIEW budget_usage AS
SELECT b.shop_id, b.limit_nanorub, coalesce(sum(CASE r.state
    WHEN 'held' THEN r.reserved_nanorub WHEN 'settled' THEN r.cost_nanorub ELSE 0 END), 0) AS used_nanorub
FROM budgets AS b LEFT JOIN reservations AS r ON b.shop_id = r.shop_id
GROUP BY b.shop_id;

CREATE TRIGGER project_limit_update AFTER UPDATE OF limit_nanorub ON budgets
WHEN (SELECT sum(limit_nanorub) FROM budgets) > 3000000000000
    OR NEW.limit_nanorub < (SELECT used_nanorub FROM budget_usage WHERE shop_id = NEW.shop_id)
BEGIN
    SELECT RAISE(ABORT, 'RouterAI budget limit invalid');
END;

CREATE TABLE audit_events (
    sequence INTEGER PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id),
    action TEXT NOT NULL,
    object_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
) STRICT;

CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'append-only audit');
END;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'append-only audit');
END;

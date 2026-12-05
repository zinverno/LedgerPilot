CREATE TABLE test_connections (
    shop_id TEXT PRIMARY KEY REFERENCES shops(id),
    token_digest TEXT NOT NULL UNIQUE,
    verified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE payment_operations (
    shop_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('payment','invoice','refund','autopay')),
    amount_kopecks INTEGER NOT NULL CHECK(amount_kopecks > 0),
    fingerprint TEXT NOT NULL,
    marker TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK(state IN ('sending','unknown','linked')),
    provider_id TEXT,
    payment_url TEXT,
    source_payment TEXT,
    save_method INTEGER NOT NULL CHECK(save_method IN (0,1)),
    PRIMARY KEY(shop_id, request_id),
    UNIQUE(shop_id, kind, provider_id),
    FOREIGN KEY(shop_id,order_id) REFERENCES orders(shop_id,id),
    FOREIGN KEY(shop_id,source_payment) REFERENCES payments(shop_id,id)
) STRICT;

CREATE UNIQUE INDEX one_checkout ON payment_operations(shop_id, order_id) WHERE kind != 'refund';

CREATE TABLE mandates (
    shop_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    limit_kopecks INTEGER NOT NULL CHECK(limit_kopecks > 0),
    active INTEGER NOT NULL CHECK(active IN (0,1)),
    PRIMARY KEY(shop_id,payment_id),
    FOREIGN KEY(shop_id,payment_id) REFERENCES payments(shop_id,id),
    FOREIGN KEY(shop_id,customer_id) REFERENCES customers(shop_id,id)
) STRICT;

CREATE TABLE refund_debits (
    shop_id TEXT NOT NULL,
    refund_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK(amount_kopecks > 0),
    PRIMARY KEY(shop_id,refund_id),
    FOREIGN KEY(shop_id,refund_id,payment_id) REFERENCES refunds(shop_id,id,payment_id),
    FOREIGN KEY(shop_id,payment_id) REFERENCES order_credits(shop_id,payment_id)
) STRICT;

CREATE VIEW internal_ledger AS
SELECT shop_id, customer_id, order_id, payment_id, payment_id AS object_id,
       'credit' AS kind, amount_kopecks AS delta_kopecks FROM order_credits
UNION ALL
SELECT c.shop_id, c.customer_id, c.order_id, c.payment_id, d.refund_id,
       'refund', -d.amount_kopecks FROM refund_debits d
JOIN order_credits c ON (d.shop_id,d.payment_id)=(c.shop_id,c.payment_id);

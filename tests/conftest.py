import pytest

from ledgerpilot.ledger.db import migrate, transaction


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "test.sqlite3"
    migrate(path)
    with transaction(path) as conn:
        for shop in ("a", "b"):
            conn.execute("INSERT INTO shops VALUES (?, ?, 1)", (shop, shop))
            conn.execute("INSERT INTO customers VALUES (?, 'client')", (shop,))
            conn.execute("INSERT INTO orders VALUES (?, 'order', 'client', 101)", (shop,))
            conn.execute("INSERT INTO payments VALUES (?, 'pay', 'order', 'succeeded', 101, NULL)", (shop,))
            conn.execute("INSERT INTO budgets VALUES (?, 1000000000)", (shop,))
    return path

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import sqlite3

import pytest

from ledgerpilot.ai_economics import finish, reserve
from ledgerpilot.ledger.db import connection, migrate, transaction
from ledgerpilot.ledger.money import kopecks, nanorubles
from ledgerpilot.payment_integrity import credit_order


def scalar(db, sql):
    with connection(db) as conn:
        return conn.execute(sql).fetchone()[0]


def race(operation, keys):
    barrier = Barrier(len(keys))

    def run(key):
        barrier.wait()
        return operation(key)

    with ThreadPoolExecutor(max_workers=len(keys)) as executor:
        return list(executor.map(run, keys))


def test_units():
    assert kopecks("1.01") == 101
    assert kopecks("0.1") == 10
    assert nanorubles("0.000000001") == 1
    assert nanorubles("9223372036.854775807") == 2**63 - 1


@pytest.mark.parametrize("convert,value", [
    (kopecks, "1.001"), (kopecks, 1.01), (kopecks, "-0.01"), (kopecks, "NaN"),
    (nanorubles, "0.0000000001"), (nanorubles, "9223372036.854775808"), (nanorubles, "1e-9"),
])
def test_invalid_money(convert, value):
    with pytest.raises(ValueError):
        convert(value)


def test_atomic_credit_and_isolation(db):
    assert sorted(race(lambda _: credit_order(db, "a", "pay"), range(5))) == [False] * 4 + [True]
    assert credit_order(db, "b", "pay")
    assert scalar(db, "SELECT sum(amount_kopecks) FROM order_credits") == 202
    assert scalar(db, "SELECT count(*) FROM audit_events") == 2
    assert scalar(db, "SELECT sum(used_nanorub) FROM budget_usage") == 0
    assert scalar(db, "SELECT sum(limit_nanorub) FROM budget_usage") == 2_000_000_000
    with transaction(db) as conn:
        conn.execute("INSERT INTO payments VALUES ('a','other','order','succeeded',101,NULL)")
    with pytest.raises(sqlite3.IntegrityError):
        credit_order(db, "a", "other")
    assert scalar(db, "SELECT count(*) FROM audit_events") == 2


@pytest.mark.parametrize("change", [
    "UPDATE payments SET status='pending' WHERE shop_id='a'",
    "UPDATE payments SET amount_kopecks=100 WHERE shop_id='a'",
    "UPDATE payments SET order_id=NULL WHERE shop_id='a'",
    "INSERT INTO refunds VALUES ('a','r','pay','succeeded',20)",
])
def test_credit_discrepancies(db, change):
    with transaction(db) as conn:
        conn.execute(change)
    with pytest.raises(ValueError):
        credit_order(db, "a", "pay")
    assert scalar(db, "SELECT count(*) FROM order_credits") == 0


def test_audit_failure_rolls_back(db):
    with transaction(db) as conn:
        conn.execute("""CREATE TRIGGER fail BEFORE INSERT ON audit_events
                        BEGIN SELECT RAISE(ABORT,'test fail'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        credit_order(db, "a", "pay")
    with pytest.raises(sqlite3.IntegrityError):
        reserve(db, "a", "request", "1")
    assert scalar(db, "SELECT count(*) FROM order_credits") == 0
    assert scalar(db, "SELECT count(*) FROM reservations") == 0


def test_racing_reserves_and_terminal_replays(db):
    def take(key):
        try:
            return reserve(db, "a", str(key), "0.7")
        except ValueError:
            return "denied"

    assert sorted(race(take, (1, 2))) == ["denied", "held"]
    held = scalar(db, "SELECT id FROM reservations")
    assert reserve(db, "a", held, "0.70") == "held"
    with pytest.raises(ValueError):
        reserve(db, "a", held, "0.8")
    with pytest.raises(ValueError):
        finish(db, "a", held, actual_rubles="0.700000001")
    with pytest.raises(KeyError):
        finish(db, "b", held, actual_rubles="0.1")
    for _ in range(2):
        assert finish(db, "a", held, actual_rubles="0.000000013") == "settled"
    assert reserve(db, "a", held, "0.7") == "settled"
    for value in (None, "0.1"):
        with pytest.raises(ValueError):
            finish(db, "a", held, actual_rubles=value)
    assert scalar(db, "SELECT used_nanorub FROM budget_usage WHERE shop_id='a'") == 13
    assert scalar(db, "SELECT count(*) FROM audit_events") == 2


def test_release_and_zero_cost(db):
    with pytest.raises(ValueError):
        reserve(db, "a", "r", "0")
    for shop in ("a", "b"):
        assert reserve(db, shop, "r", "1") == "held"
    for _ in range(2):
        assert finish(db, "a", "r", actual_rubles=None) == "released"
    assert finish(db, "b", "r", actual_rubles="0") == "settled"
    assert scalar(db, "SELECT sum(used_nanorub) FROM budget_usage") == 0
    assert scalar(db, "SELECT count(*) FROM audit_events") == 4


def test_migration_project_cap_and_references(db):
    migrate(db)
    with transaction(db) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.execute("UPDATE budgets SET limit_nanorub=2999000000000 WHERE shop_id='b'")
        conn.execute("INSERT INTO shops VALUES ('c','c',1)")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO budgets VALUES ('c',1)")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE budgets SET limit_nanorub=3000000000000 WHERE shop_id='b'")
        conn.execute("INSERT INTO customers VALUES ('a','unique')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO orders VALUES ('b','o','unique',30)")
        conn.execute("INSERT INTO payments VALUES ('a','p2',NULL,'succeeded',90,'method')")
        conn.execute("INSERT INTO invoices VALUES ('a','i','order','pay','succeeded',101)")
        for ident in ("r1", "r2"):
            conn.execute("INSERT INTO refunds VALUES ('a',?,'p2','succeeded',10)", (ident,))
        conn.execute("INSERT INTO receipts VALUES ('a','c1','p2','r1','refund','succeeded')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO receipts VALUES ('a','c2','pay','r1','refund','succeeded')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO refunds VALUES ('b','r','p2','pending',1)")
    reserve(db, "a", "s", "1")
    with transaction(db) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE budgets SET limit_nanorub=0 WHERE shop_id='a'")
        for stmt in ("DELETE FROM audit_events", "UPDATE audit_events SET action='alter'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(stmt)


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    from ledgerpilot.ledger import db as database

    path = tmp_path / "new.db"
    monkeypatch.setattr(database, "MIGRATIONS", tmp_path)
    (tmp_path / "001_broken.sql").write_text("CREATE TABLE sample(id INTEGER);\nINVALID SQL;\n")
    with pytest.raises(sqlite3.OperationalError):
        migrate(path)
    assert scalar(path, "PRAGMA user_version") == 0
    assert scalar(path, "SELECT count(*) FROM sqlite_master WHERE name='sample'") == 0
    with transaction(path) as conn:
        conn.execute("PRAGMA user_version=9")
    with pytest.raises(RuntimeError):
        migrate(path)


def test_concurrent_first_open(tmp_path):
    path = tmp_path / "first.db"
    race(lambda _: migrate(path), range(4))
    assert scalar(path, "PRAGMA user_version") == 6
    assert scalar(path, "SELECT count(*) FROM shops") == 0

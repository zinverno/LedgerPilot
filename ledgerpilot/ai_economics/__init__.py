"""Локальные резервы RouterAI. Эти функции не вызывают провайдера."""

from pathlib import Path

from ledgerpilot.ledger.db import transaction
from ledgerpilot.ledger.money import nanorubles


def reserve(path: Path, shop_id: str, request_id: str, rubles: str) -> str:
    with transaction(path) as db:
        return reserve_in(db, shop_id, request_id, nanorubles(rubles))


def reserve_in(db, shop_id, request_id, amount):
    if amount <= 0:
        raise ValueError("Резерв должен быть положительным")
    previous = db.execute(
        "SELECT state,reserved_nanorub FROM reservations WHERE shop_id=? AND id=?",
        (shop_id, request_id),
    ).fetchone()
    if previous:
        if previous["reserved_nanorub"] != amount:
            raise ValueError("Повторный ключ резерва с другой суммой")
        return previous["state"]
    budget = db.execute(
        "SELECT * FROM budget_usage WHERE shop_id=?", (shop_id,)
    ).fetchone()
    if not budget or amount > budget["limit_nanorub"] - budget["used_nanorub"]:
        raise ValueError("Недостаточно доступного бюджета")
    db.execute(
        "INSERT INTO reservations(shop_id,id,reserved_nanorub,state) VALUES (?,?,?,'held')",
        (shop_id, request_id, amount),
    )
    db.execute(
        "INSERT INTO audit_events(shop_id,action,object_id) VALUES (?,'budget.reserve',?)",
        (shop_id, request_id),
    )
    return "held"


def finish(
    path: Path, shop_id: str, request_id: str, *, actual_rubles: str | None
) -> str:
    """Фиксирует точную стоимость. None освобождает неиспользованный резерв."""
    cost = None if actual_rubles is None else nanorubles(actual_rubles)
    with transaction(path) as db:
        return finish_in(db, shop_id, request_id, cost)


def finish_in(db, shop_id, request_id, cost):
    state = "released" if cost is None else "settled"
    row = db.execute(
        "SELECT * FROM reservations WHERE shop_id=? AND id=?", (shop_id, request_id)
    ).fetchone()
    if not row:
        raise KeyError("Резерв магазина отсутствует")
    if row["state"] == state and row["cost_nanorub"] == cost:
        return state
    if row["state"] != "held" or (cost is not None and cost > row["reserved_nanorub"]):
        raise ValueError("Недопустимое завершение резерва")
    db.execute(
        "UPDATE reservations SET state=?, cost_nanorub=? WHERE shop_id=? AND id=?",
        (state, cost, shop_id, request_id),
    )
    db.execute(
        "INSERT INTO audit_events(shop_id,action,object_id) VALUES (?,?,?)",
        (shop_id, f"budget.{state}", request_id),
    )
    return state

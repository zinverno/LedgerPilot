"""Detect one-sided SQLite restores before admitting financial work."""

import os
from pathlib import Path
from uuid import uuid4


class RestoreMismatch(ValueError):
    """The operator must reconcile or restore a consistent database pair."""


def _attach(db, peer, alias):
    files = {r["name"]: Path(r["file"]) for r in db.execute("PRAGMA database_list")}
    main = files["main"]
    peer = peer.resolve()
    if not db.in_transaction or main == peer or not peer.is_file():
        raise RestoreMismatch("Недоступна пара финансовых баз")
    if alias not in files:
        db.execute(f"ATTACH DATABASE ? AS {alias}", (peer.as_uri() + "?mode=rw",))
    elif files[alias] != peer:
        raise RestoreMismatch("Конфликт путей финансовых баз")
    # SQLite's multi-file atomic commit requires on-disk rollback journals.
    for schema in ("main", alias):
        mode = db.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0]
        if mode not in ("delete", "truncate", "persist"):
            raise RestoreMismatch("Для связанного учёта требуется журнал отката SQLite")
    return main


def _pair(db, shop, peer, *, from_book):
    main = _attach(db, peer, "counterpart")
    ledger, book = (peer, main) if from_book else (main, peer)
    rows = [
        db.execute(
            f"SELECT * FROM {schema}.wallet_pair WHERE shop=?", (shop,)
        ).fetchone()
        for schema in ("main", "counterpart")
    ]
    if rows == [None, None] and from_book:
        project_checkpoint(db, renew=True)
        values = (shop, str(ledger), str(book), uuid4().hex)
        for schema in ("main", "counterpart"):
            db.execute(f"INSERT INTO {schema}.wallet_pair VALUES (?,?,?,?)", values)
    elif (
        not all(rows)
        or tuple(rows[0]) != tuple(rows[1])
        or (rows[0]["ledger_path"], rows[0]["book_path"]) != (str(ledger), str(book))
    ):
        raise RestoreMismatch(
            "Платёжная база и журнал бюджета требуют сверки после восстановления"
        )


def verify_wallet(db, shop, ledger):
    _pair(db, shop, ledger, from_book=True)


def advance(db, shop):
    row = db.execute("SELECT * FROM main.wallet_pair WHERE shop=?", (shop,)).fetchone()
    if row is None:
        return  # Standalone LP-02 ledger, before its first economics account.
    _pair(db, shop, Path(row["book_path"]), from_book=False)
    project_checkpoint(db, schema="counterpart", renew=True)
    params = (uuid4().hex, shop)
    for schema in ("main", "counterpart"):
        db.execute(f"UPDATE {schema}.wallet_pair SET stamp=? WHERE shop=?", params)


def project_checkpoint(db, *, schema="main", initialize=False, renew=False):
    """Independent project-wide witness, including spending by other shops."""
    files = {r["name"]: Path(r["file"]) for r in db.execute("PRAGMA database_list")}
    path = files[schema]
    witness = path.with_name(path.name + ".checkpoint.sqlite3")
    current = db.execute(
        f"SELECT stamp FROM {schema}.project_checkpoint WHERE id=1"
    ).fetchone()
    if initialize and current is None:
        os.close(os.open(witness, os.O_CREAT | os.O_WRONLY, 0o600))
    _attach(db, witness, "witness")
    if initialize and current is None:
        db.execute("""CREATE TABLE IF NOT EXISTS witness.project_checkpoint (
            id INTEGER PRIMARY KEY CHECK(id=1), stamp TEXT NOT NULL) STRICT""")
    other = db.execute(
        "SELECT stamp FROM witness.project_checkpoint WHERE id=1"
    ).fetchone()
    if current != other or (current is None and not initialize):
        raise RestoreMismatch(
            "Восстановленный журнал расходится с контрольной записью проекта"
        )
    if current is None or renew:
        stamp = uuid4().hex
        for target in (schema, "witness"):
            db.execute(
                f"INSERT OR REPLACE INTO {target}.project_checkpoint VALUES (1,?)",
                (stamp,),
            )

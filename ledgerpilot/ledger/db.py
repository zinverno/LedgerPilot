import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

MIGRATIONS = Path(__file__).with_name("migrations")
SCHEMA_VERSION = 6


@contextmanager
def connection(path: Path, *, readonly: bool = False):
    target = path.resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rwc")
    with closing(sqlite3.connect(target, uri=True, isolation_level=None, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        yield db


@contextmanager
def transaction(path: Path):
    with connection(path) as db:
        db.execute("BEGIN IMMEDIATE")
        with db:
            yield db


def migrate(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    with transaction(path) as db:
        current = db.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA_VERSION:
            raise RuntimeError("Версия базы новее версии приложения")
        for version in range(current + 1, SCHEMA_VERSION + 1):
            script, = MIGRATIONS.glob(f"{version:03d}_*.sql")
            # executescript делает неявный COMMIT и нарушил бы атомарность миграции.
            statement = ""
            for line in script.read_text(encoding="utf-8").splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            if statement.strip():
                raise RuntimeError(f"Незавершённый SQL в {script.name}")
            db.execute(f"PRAGMA user_version={version}")

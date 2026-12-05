-- The payment ledger and project book keep the same opaque checkpoint per shop.
CREATE TABLE wallet_pair (
    shop TEXT PRIMARY KEY,
    ledger_path TEXT NOT NULL,
    book_path TEXT NOT NULL,
    stamp TEXT NOT NULL,
    CHECK(ledger_path != book_path)
) STRICT;

CREATE TABLE project_checkpoint (
    id INTEGER PRIMARY KEY CHECK(id=1),
    stamp TEXT NOT NULL
) STRICT;

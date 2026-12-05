"""Reproduce LP-04 on a new private SQLite copy of the closed LP-03 pilot."""

import os
from pathlib import Path

from ledgerpilot.ai_economics.book import import_history, initialize
from ledgerpilot.integrations.yookassa import YooKassa
from ledgerpilot.ledger.db import connection, migrate
from ledgerpilot.payment_integrity.operations import bound, order


def prepare(settings, source, target):
    gateway = YooKassa(settings.model_copy(update={"ledgerpilot_db": source}))
    with connection(source, readonly=True) as src:
        bound(src, gateway)
        proven = src.execute(
            """SELECT 1 FROM pilot_orders x JOIN order_credits c ON (x.shop_id,x.order_id)=(c.shop_id,c.order_id)
           JOIN integrity_cases i ON (x.shop_id,x.order_id)=(i.shop_id,i.order_id)
           WHERE x.shop_id=? AND c.amount_kopecks=50000 AND i.kind='missing_credit' AND i.status='closed'""",
            (gateway.shop,),
        ).fetchone()
        if not proven:
            raise ValueError("Нужен подтверждённый пилот LP-03")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(target, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600))
        with connection(target) as dst:
            src.backup(dst)
    migrate(target)
    initialize(settings.ledgerpilot_investigator_budget_db)
    import_history(settings.ledgerpilot_investigator_budget_db, source)
    order(target, gateway, "unfunded-example", "pilot-unfunded", "1.00")


if __name__ == "__main__":
    import argparse

    from ledgerpilot.integrations.keyring import application_settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    args = parser.parse_args()
    prepare(application_settings(), args.source, args.target)

"""Локальная фиксация сверенной оператором привязки к тестовому магазину."""

import argparse

from ledgerpilot.integrations.keyring import application_settings
from ledgerpilot.integrations.yookassa import YooKassa
from ledgerpilot.ledger.db import migrate

from .operations import bind_shop


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-bot-pair", required=True, metavar="SHOP_ID")
    args = parser.parse_args()
    settings = application_settings()
    if (
        settings.ledgerpilot_shop_id
        and args.confirm_bot_pair != settings.ledgerpilot_shop_id
    ):
        parser.error("ShopID не совпадает с конфигурацией")
    settings.ledgerpilot_shop_id = args.confirm_bot_pair
    migrate(settings.ledgerpilot_db)
    bind_shop(settings.ledgerpilot_db, YooKassa(settings))
    print("Тестовая связка подтверждена оператором")


if __name__ == "__main__":
    main()

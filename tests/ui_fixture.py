"""Loopback-only LP-05 browser fixture. All provider responses are synthetic."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import uvicorn
from pydantic import SecretStr
from test_economics import OfflineRouter
from test_integrity import LocalModel
from test_payments import Fake, check

from ledgerpilot.agent.investigator import investigate
from ledgerpilot.ai_economics.routing import TaskSpec
from ledgerpilot.ai_economics.tasks import Tasks
from ledgerpilot.config import Settings
from ledgerpilot.ledger.db import migrate, transaction
from ledgerpilot.payment_integrity.cases import scan_order
from ledgerpilot.payment_integrity.operations import bind_shop, issue, order
from ledgerpilot.web.app import create_app


async def seed(path, gateway, service):
    # Dated local observations exercise the period selector across multiple days.
    for i, (age, amount) in enumerate(
        [(12, 12500), (10, 24000), (7, 18000), (5, 34500), (3, 22500), (1, 50000)]
    ):
        oid, pid = f"O-{30 + i:03}", f"fixture-pay-{i}"
        date = (datetime.now(UTC) - timedelta(days=age)).isoformat()
        order(path, gateway, oid, "C-041", f"{amount // 100}.{amount % 100:02}")
        with transaction(path) as db:
            db.execute(
                "INSERT INTO payments VALUES (?,?,?,'succeeded',?,NULL)",
                (gateway.shop, pid, oid, amount),
            )
            db.execute(
                "INSERT INTO order_credits VALUES (?,?,?,?,?)",
                (gateway.shop, oid, pid, "C-041", amount),
            )
            db.execute(
                "INSERT INTO audit_events(shop_id,action,object_id,created_at) VALUES (?,'order.credit',?,?)",
                (gateway.shop, pid, date),
            )
    order(path, gateway, "O-042", "C-041", "500.00")
    remote = await issue(path, gateway, "O-042", "fixture-intent", confirmed=True)
    pid = remote["provider_id"]
    gateway.payments[pid]["status"] = "succeeded"
    gateway.receipts.append(check("fixture-receipt", "payment", pid, 50000))
    (cid,) = await scan_order(path, gateway, "O-042")
    await investigate(path, gateway, cid, LocalModel())
    for oid, price, observed in [
        ("O-044", "150.00", "190.00"),
        ("O-045", "75.00", "90.00"),
    ]:
        order(path, gateway, oid, "C-041", price)
        issued = await issue(path, gateway, oid, "intent-" + oid, confirmed=True)
        other_pid = issued["provider_id"]
        gateway.payments[other_pid].update(
            status="succeeded", amount={"value": observed, "currency": "RUB"}
        )
        await scan_order(path, gateway, oid)
    order(path, gateway, "O-043", "C-042", "1.00")
    for tid, text in [
        ("classify-01", "Synthetic refund"),
        ("classify-02", "Check a refund"),
    ]:
        service.create(
            "C-041",
            TaskSpec(kind="classify", text=text, allowed=["openai/gpt-4o-mini"]),
            tid,
        )
        await service.quote(tid)
        await service.run(tid)
    service.create(
        "C-041",
        TaskSpec(
            kind="classify",
            text="Классифицировать обращение по возврату",
            allowed=["openai/gpt-4o-mini", "openai/gpt-4.1-mini"],
        ),
        "review-03",
    )
    await service.quote("review-03")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18505)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        path = Path(directory) / "shop.db"
        migrate(path)
        gateway = Fake()
        bind_shop(path, gateway)
        key = SecretStr("offline-fixture")
        settings = Settings(
            _env_file=None,
            ledgerpilot_db=path,
            ledgerpilot_investigator_budget_db=Path(directory) / "budget.db",
            ledgerpilot_shop_id=gateway.shop,
            yookassa_mcp_token=key,
            yookassa_api_key=SecretStr(""),
            routerai_mcp_token=key,
            routerai_api_key=key,
            ledgerpilot_lp03_approved=False,
            ledgerpilot_lp04_approved=True,
        )
        router = OfflineRouter()
        asyncio.run(seed(path, gateway, Tasks(settings, gateway, router)))
        settings.ledgerpilot_lp04_approved = False

        async def offline_check(key, *_):
            if key == "yoo-mcp":
                await gateway.call("get_payments", {"limit": 1})
            elif key == "router-mcp":
                await router.balance()
            else:
                async with router.http() as http:
                    from ledgerpilot.integrations.economics import spendable

                    await spendable(http)
            return "Проверено на фикстуре"

        with (
            patch("ledgerpilot.web.payments.YooKassa", return_value=gateway),
            patch("ledgerpilot.web.economics.Router", return_value=router),
            patch("ledgerpilot.web.integrity.RouterModel", return_value=LocalModel()),
            patch("ledgerpilot.web.console.probe", offline_check),
        ):
            app = create_app(settings)
            app.state.data_label = "Синтетическая фикстура"
            uvicorn.run(
                app,
                host="127.0.0.1",
                port=args.port,
                log_level="warning",
                access_log=False,
            )


if __name__ == "__main__":
    main()

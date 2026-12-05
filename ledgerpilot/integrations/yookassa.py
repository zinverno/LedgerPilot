"""Типизированный контракт конкурсного MCP. Вызовы записи выполняет платёжный сервис."""

import asyncio
import hashlib
import json
from pathlib import Path

from jsonschema import ValidationError, validate

from ledgerpilot.integrations.providers import YOOKASSA_MCP, _session
from ledgerpilot.ledger.db import connection

SCHEMAS = {
    t["name"]: t
    for t in json.loads(
        (Path(__file__).resolve().parents[2] / "docs/schemas/yookassa.json").read_text()
    )
}


def response_data(reply):
    if reply.isError:
        raise ValueError("Провайдер вернул ошибку MCP")
    if reply.structuredContent is not None:
        return reply.structuredContent
    if len(reply.content) == 1 and reply.content[0].type == "text":
        return json.loads(reply.content[0].text)
    raise ValueError("Ответ MCP не содержит ожидаемый объект")


def validate_contract(name, side, value):
    try:
        validate(value, SCHEMAS[name][side])
    except ValidationError:
        raise ValueError(f"{name}: данные не соответствуют {side}") from None


class YooKassa:
    def __init__(self, settings):
        self.token = settings.yookassa_mcp_token
        self.shop = settings.ledgerpilot_shop_id
        self.digest = hashlib.sha256(self.token.get_secret_value().encode()).hexdigest()

        if (
            not self.shop
            and self.token.get_secret_value()
            and settings.ledgerpilot_db.is_file()
        ):
            with connection(settings.ledgerpilot_db, readonly=True) as db:
                if db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='test_connections'"
                ).fetchone():
                    row = db.execute(
                        "SELECT shop_id FROM test_connections WHERE token_digest=?",
                        (self.digest,),
                    ).fetchone()
                    self.shop = row[0] if row else ""

    async def call(self, name, args):
        if not self.token.get_secret_value():
            raise PermissionError("Токен ЮKassa отсутствует")
        validate_contract(name, "inputSchema", args)
        async with asyncio.timeout(45):
            async with _session(YOOKASSA_MCP, self.token) as session:
                data = response_data(await session.call_tool(name, args))
        validate_contract(name, "outputSchema", data)
        return data


async def pages(provider, name, **filters):
    if name not in ("get_payments", "get_refunds", "get_receipts"):
        raise ValueError("Ожидался списочный метод")
    args = {"limit": 100, **filters}
    seen = set()
    while True:
        page = await provider.call(name, args)
        for obj in page["items"]:
            yield obj
        cursor = page.get("next_cursor")
        if not cursor:
            return
        if cursor in seen:
            raise ValueError("Повтор курсора")
        seen.add(cursor)
        args["cursor"] = cursor

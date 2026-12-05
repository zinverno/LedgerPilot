import json
import logging
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr

from ledgerpilot.config import Settings
from ledgerpilot.policy import YOOKASSA_READS, require_yookassa_read

# SDK протоколирует session ID и необработанные сообщения, в том числе при ошибках.
sdk_log = logging.getLogger("mcp")
sdk_log.addHandler(logging.NullHandler())
sdk_log.propagate = False

YOOKASSA_MCP = "https://mcp.yookassa.ru/hackathon"
ROUTERAI_MCP = "https://routerai.ru/api/v1/mcp"
ROUTERAI_MODELS = "https://routerai.ru/api/v1/models"


def headers(secret: SecretStr) -> dict[str, str]:
    token = secret.get_secret_value()
    return {"Authorization": f"Bearer {token}"} if token else {}


@asynccontextmanager
async def _session(url: str, token: SecretStr):
    # Повторяется только установка соединения для чтений RouterAI, до отправки запроса.
    transport = httpx.AsyncHTTPTransport(retries=2) if url == ROUTERAI_MCP else None
    async with httpx.AsyncClient(headers=headers(token), timeout=httpx.Timeout(20, connect=5),
                                 follow_redirects=False, transport=transport) as http:
        async with streamable_http_client(url, http_client=http) as (read, write, _):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=20)) as session:
                await session.initialize()
                yield session


async def tool_catalog(session: ClientSession) -> list[dict]:
    tools = []
    cursor = None
    seen = set()
    while True:
        page = await session.list_tools(cursor=cursor)
        tools.extend(tool.model_dump(mode="json", by_alias=True, exclude_unset=True) for tool in page.tools)
        cursor = page.nextCursor
        if not cursor:
            return tools
        if cursor in seen:
            raise ValueError("Повтор курсора tools/list")
        seen.add(cursor)


async def _read(session: ClientSession, name: str, arguments: dict):
    require_yookassa_read(name)
    reply = await session.call_tool(name, arguments)
    if reply.isError:
        raise RuntimeError(f"{name} вернул ошибку MCP")
    return reply


async def check_yookassa(settings: Settings):
    if not settings.yookassa_mcp_token.get_secret_value():
        raise ValueError("Требуется YOOKASSA_MCP_TOKEN")
    async with _session(YOOKASSA_MCP, settings.yookassa_mcp_token) as session:
        tools = await tool_catalog(session)
        expected = YOOKASSA_READS | {"create_payment", "create_invoice", "create_refund"}
        if expected.difference(tool["name"] for tool in tools):
            raise ValueError("Каталог ЮKassa не содержит все возможности хакатона")
        counts = {}
        for name in ("get_payments", "get_refunds", "get_receipts"):
            reply = await _read(session, name, {"limit": 1})
            data = reply.structuredContent
            if data is None and len(reply.content) == 1 and reply.content[0].type == "text":
                data = json.loads(reply.content[0].text)
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise ValueError(f"{name}: ожидался список items")
            counts[name] = len(data["items"])
        return tools, counts


async def check_routerai_mcp(settings: Settings):
    token = settings.routerai_mcp_token
    if not token.get_secret_value():
        token = settings.routerai_api_key
    async with _session(ROUTERAI_MCP, token) as session:
        return await tool_catalog(session)


async def check_routerai_rest(settings: Settings):
    async with httpx.AsyncClient(headers=headers(settings.routerai_api_key), timeout=15) as http:
        reply = await http.get(ROUTERAI_MODELS)
        reply.raise_for_status()
        data = reply.json()["data"]
        if not isinstance(data, list) or not all(isinstance(m, dict) and m.get("id") for m in data):
            raise ValueError("Некорректный каталог моделей")
        return {"http": reply.status_code, "models": len(data)}


def causes(exc):
    if isinstance(exc, BaseExceptionGroup):
        return sorted({cause for child in exc.exceptions for cause in causes(child)})
    if isinstance(exc, httpx.HTTPStatusError):
        return [f"HTTP {exc.response.status_code}"]
    return [type(exc).__name__]

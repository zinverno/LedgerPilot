"""In-process SDK transport for the competition contract. No provider credentials."""

from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_connected_server_and_client_session

from ledgerpilot.integrations.providers import YOOKASSA_MCP
from ledgerpilot.integrations.yookassa import SCHEMAS


def transport(backend):
    server = Server("ledgerpilot-synthetic-yookassa")
    tools = [types.Tool.model_validate(schema) for schema in SCHEMAS.values()]

    @server.list_tools()
    async def list_tools():
        return tools

    @server.call_tool()
    async def call_tool(name, arguments):
        return await backend.call(name, arguments)

    def session(url, _token):
        if url != YOOKASSA_MCP:
            raise ValueError("В деморежиме доступен только локальный MCP ЮKassa")
        return create_connected_server_and_client_session(server)

    return session

"""Restrict investigations to read-only MCP methods, including transport retries."""

from ledgerpilot.integrations.providers import causes
from ledgerpilot.policy import require_yookassa_read


class IntegrityReader:
    def __init__(self, gateway):
        self.gateway = gateway
        self.shop = gateway.shop
        self.digest = gateway.digest

    async def call(self, name, args):
        require_yookassa_read(name)
        for attempt in range(3):
            try:
                return await self.gateway.call(name, args)
            except Exception as exc:
                transient = {
                    "ConnectTimeout",
                    "ReadTimeout",
                    "WriteTimeout",
                    "ConnectError",
                    "ReadError",
                    "RemoteProtocolError",
                    "EndOfStream",
                    "TimeoutError",
                    "HTTP 502",
                    "HTTP 503",
                    "HTTP 504",
                }
                if attempt == 2 or not set(causes(exc)) <= transient:
                    raise

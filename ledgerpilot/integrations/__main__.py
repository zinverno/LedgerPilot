"""Операторская проверка подключений. Вывод содержит только агрегаты и имена схем."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import httpx

from ledgerpilot.config import Settings
from ledgerpilot.agent import inspect_provider


def save_catalog(path: Path, tools: list[dict], settings: Settings):
    data = json.dumps(tools, ensure_ascii=False, indent=2) + "\n"
    secrets = (settings.yookassa_mcp_token, settings.routerai_mcp_token, settings.routerai_api_key)
    if any(s.get_secret_value() and s.get_secret_value() in data for s in secrets):
        raise ValueError("Схемы содержат учётные данные")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(data.encode())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


async def probe(provider, schema_path):
    settings = Settings()
    result, catalog = await inspect_provider(provider, settings)
    if schema_path and catalog is not None:
        save_catalog(schema_path, catalog, settings)
    return result


def causes(exc):
    if isinstance(exc, BaseExceptionGroup):
        return sorted({cause for child in exc.exceptions for cause in causes(child)})
    if isinstance(exc, httpx.HTTPStatusError):
        return [f"HTTP {exc.response.status_code}"]
    return [type(exc).__name__]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("yookassa", "routerai-mcp", "routerai-rest"))
    parser.add_argument("--schemas", type=Path, help="Сохранить схемы из MCP tools/list")
    args = parser.parse_args()
    if args.schemas and args.provider == "routerai-rest":
        parser.error("--schemas применяется только к MCP")
    try:
        result = asyncio.run(asyncio.wait_for(probe(args.provider, args.schemas), timeout=90))
    except Exception as exc:
        print(json.dumps({"provider": args.provider, "error": causes(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

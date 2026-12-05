import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from mcp.types import ListToolsResult, Tool
from pydantic import SecretStr

from ledgerpilot.config import Settings
from ledgerpilot.integrations.__main__ import save_catalog
from ledgerpilot.integrations.providers import _read, tool_catalog
from ledgerpilot.policy import YOOKASSA_READS
from ledgerpilot.web.app import create_app


def config(path, secret=""):
    return Settings(_env_file=None, ledgerpilot_db=path, yookassa_mcp_token=SecretStr(secret))


def test_web_starts_in_light_theme_and_health_checks_storage(tmp_path):
    path = tmp_path / "web.db"
    with TestClient(create_app(config(path))) as http:
        assert http.get("/health").json() == {"status": "ok", "database": "ok", "schema_version": 5}
        assert 'data-theme="light"' in http.get("/").text
        assert http.get("/static/app.css").status_code == 200
        assert http.get("/static/theme.js").status_code == 200
        assert http.get("/integrations/yookassa/status").status_code == 503
        path.unlink()
        assert http.get("/health").status_code == 503
        assert not path.exists()


def test_web_reports_only_connector_status(tmp_path, monkeypatch):
    from ledgerpilot.web import app as web

    provider = AsyncMock(return_value=([{}, {}], {"get_payments": 1}))
    monkeypatch.setattr(web, "check_yookassa", provider)
    with TestClient(create_app(config(tmp_path / "web.db", "synthetic-only"))) as http:
        assert http.get("/integrations/yookassa/status").json() == {"status": "ok", "tools": 2}
        provider.side_effect = RuntimeError("sensitive provider response")
        response = http.get("/integrations/yookassa/status")
        assert response.status_code == 503 and response.json() == {"status": "unavailable"}
        assert http.get("/health").status_code == 200


def test_catalog_preserves_schema_extensions_and_pages():
    tool = Tool.model_validate({"name": "sample", "inputSchema": {"type": "object"},
                                "outputSchema": {"type": "object"}, "x-provider": {"a": 1}})
    page = ListToolsResult(tools=[tool], nextCursor="next")
    session = SimpleNamespace(list_tools=AsyncMock(side_effect=[page, ListToolsResult(tools=[])]))
    assert asyncio.run(tool_catalog(session)) == [tool.model_dump(by_alias=True, exclude_unset=True)]
    assert [c.kwargs for c in session.list_tools.await_args_list] == [{"cursor": None}, {"cursor": "next"}]
    session.list_tools = AsyncMock(return_value=page)
    with pytest.raises(ValueError):
        asyncio.run(tool_catalog(session))


def test_writes_are_rejected_before_transport():
    session = SimpleNamespace(call_tool=AsyncMock())
    for name in ("create_payment", "create_invoice", "create_refund", "unknown"):
        with pytest.raises(PermissionError):
            asyncio.run(_read(session, name, {}))
    session.call_tool.assert_not_awaited()


def test_schema_snapshot_excludes_credentials(tmp_path):
    snapshot = tmp_path / "schema.json"
    settings = config(tmp_path / "web.db", "synthetic-secret")
    catalog = [{"name": "sample", "inputSchema": {"type": "object"}}]
    save_catalog(snapshot, catalog, settings)
    with pytest.raises(ValueError):
        save_catalog(snapshot, [{"description": "synthetic-secret"}], settings)
    assert json.loads(snapshot.read_text()) == catalog


def test_saved_yookassa_catalog_has_all_advertised_contracts():
    from pathlib import Path

    from jsonschema.validators import validator_for

    path = Path(__file__).resolve().parents[1] / "docs/schemas/yookassa.json"
    catalog = json.loads(path.read_text())
    assert {t["name"] for t in catalog} == YOOKASSA_READS | {"create_payment", "create_invoice", "create_refund"}
    for tool in catalog:
        for field in ("inputSchema", "outputSchema"):
            schema = tool[field]
            validator_for(schema).check_schema(schema)

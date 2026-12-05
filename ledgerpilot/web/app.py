import asyncio
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ledgerpilot.integrations.providers import check_yookassa
from ledgerpilot.config import Settings
from ledgerpilot.integrations.keyring import application_settings
from ledgerpilot.ledger.db import SCHEMA_VERSION, connection, migrate
from ledgerpilot.web.payments import install

ROOT = Path(__file__).parent
templates = Jinja2Templates(directory=ROOT / "templates")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or application_settings()
    path = settings.ledgerpilot_db

    @asynccontextmanager
    async def lifespan(app):
        migrate(path)
        yield

    app = FastAPI(title="LedgerPilot", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.get("/health")
    def health():
        try:
            with connection(path, readonly=True) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                db.execute("SELECT sequence FROM audit_events LIMIT 0")
            if version == SCHEMA_VERSION:
                return {"status": "ok", "database": "ok", "schema_version": version}
        except sqlite3.Error:
            pass
        return JSONResponse({"status": "unavailable", "database": "unavailable"}, status_code=503)

    @app.get("/integrations/yookassa/status")
    async def yookassa_status():
        if not settings.yookassa_mcp_token.get_secret_value():
            return JSONResponse({"status": "unconfigured"}, status_code=503)
        try:
            async with asyncio.timeout(90):
                tools, _ = await check_yookassa(settings)
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ok", "tools": len(tools)}

    @app.get("/")
    def index(request: Request):
        return templates.TemplateResponse(request, "index.html")

    install(app, settings, templates)
    return app

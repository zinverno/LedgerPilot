"""Loopback research console. Demo can only create deterministic offline series."""

import asyncio
import json
from fastapi import Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from ledgerpilot.benchmark.engine import create, forecast, stop, work, worker_busy
from ledgerpilot.benchmark.protocol import CONFIG, MODELS
from ledgerpilot.benchmark.results import csv_export, export, history
from ledgerpilot.config import PROJECT_BOOK


class SeriesForm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str | None = Field(default=None, max_length=36)
    strategies: list[str] = Field(min_length=1, max_length=5)
    phase: str = "offline"
    cap: str = "0"
    confirmed: bool = False
    repeats: int = Field(default=1, ge=1, le=3)


def install_benchmark(app, settings, templates, labels):
    path = settings.ledgerpilot_investigator_budget_db
    tasks = set()

    def enabled():
        return (
            settings.ledgerpilot_lp07_approved
            and path.resolve() == PROJECT_BOOK.resolve()
            and not getattr(app.state, "offline_demo", False)
        )

    def launch(ident, *, resume=False):
        task = asyncio.create_task(
            work(path, ident, settings, approved=enabled(), resume=resume)
        )
        tasks.add(task)

        def done(t):
            tasks.discard(t)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(done)

    @app.get("/benchmark")
    def page(request: Request, selected: str = ""):
        rows = history(path)
        report = export(path, selected or rows[0]["id"]) if rows else None
        return templates.TemplateResponse(
            request,
            "benchmark.html",
            dict(
                protocol_version=CONFIG["version"].removeprefix("lp07-"),
                strategies=labels,
                history=rows,
                report=report,
                live_enabled=enabled(),
                busy=worker_busy(path),
            ),
        )

    @app.post("/api/benchmark/forecast")
    def quote(body: SeriesForm):
        if set(body.strategies) - MODELS.keys():
            raise ValueError("Стратегии")
        return {"rub": forecast(body.strategies, body.repeats, body.phase == "pilot")}

    @app.post("/api/benchmark/series")
    async def start(body: SeriesForm):
        if body.phase != "offline" and not (body.confirmed and enabled()):
            raise PermissionError("Требуется подтверждение")
        if tasks or worker_busy(path):
            raise ValueError("Работает серия")
        ident = create(
            path,
            body.strategies,
            phase=body.phase,
            cap=body.cap,
            approved=enabled() and body.confirmed,
            repeats=body.repeats,
            request_id=body.request_id,
        )
        launch(ident)
        return {"series": ident}

    @app.post("/api/benchmark/{ident}/stop")
    def cancel(ident: str):
        stop(path, ident)
        return {"requested": True}

    @app.post("/api/benchmark/{ident}/resume")
    async def resume(ident: str):
        data = export(path, ident)
        if tasks or worker_busy(path) or data["state"] == "finished":
            raise ValueError("Серия завершена или занята")
        if data["phase"] != "offline" and not enabled():
            raise PermissionError("Требуется подтверждение")
        launch(ident, resume=True)
        return {"series": ident}

    @app.get("/api/benchmark/{ident}/export/{fmt}")
    def download(ident: str, fmt: str):
        data = export(path, ident)
        if fmt not in ("json", "csv"):
            raise ValueError("Формат экспорта")
        return Response(
            json.dumps(data, ensure_ascii=False) if fmt == "json" else csv_export(data),
            media_type="application/json" if fmt == "json" else "text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="ledgerpilot-{ident}.{fmt}"'
            },
        )

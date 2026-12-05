"""Read models for the operator console. Provider checks never submit operations."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from fastapi import Request

from ledgerpilot.agent.investigator import READS
from ledgerpilot.ai_economics import book
from ledgerpilot.integrations.economics import spendable
from ledgerpilot.integrations.providers import check_yookassa
from ledgerpilot.ledger.db import connection, transaction
from ledgerpilot.payment_integrity.detection import LABELS
from ledgerpilot.payment_integrity.operations import bound

CONNECTORS = {
    "yoo-mcp": ("ЮKassa MCP", "Платежи, возвраты, счета и чеки", "yookassa_mcp_token"),
    "yoo-rest": (
        "ЮKassa REST API",
        "Отдельный ключ тестового магазина",
        "yookassa_api_key",
    ),
    "router-mcp": ("RouterAI MCP", "Каталог моделей и баланс", "routerai_mcp_token"),
    "router-rest": (
        "RouterAI REST API",
        "Генерации и метаданные стоимости",
        "routerai_api_key",
    ),
}
STRATEGIES = {
    "Rules Only": "Детерминированные правила",
    "Economy": "Экономичная модель",
    "Balanced": "Сбалансированная модель",
    "Premium": "Расширенная модель",
    "Adaptive": "Выбор и эскалация по задаче",
}

# First locally observed success per confirmed payment. Repeated reads and credits count once.
CONFIRMED = """
 SELECT p.id,p.order_id,p.amount_kopecks,min(a.created_at) AS observed
 FROM payments p
 LEFT JOIN payment_operations x ON (x.shop_id,x.provider_id)=(p.shop_id,p.id) AND x.kind IN ('payment','autopay')
 LEFT JOIN audit_events a ON a.shop_id=p.shop_id AND (
   (a.object_id=p.id AND (a.action GLOB 'payments.*.succeeded' OR a.action='order.credit'))
   OR (a.object_id=x.request_id AND a.action IN ('payment.linked.succeeded','autopay.linked.succeeded')))
 WHERE p.shop_id=? AND p.status='succeeded' GROUP BY p.id
"""


def overview(service, days, customer):
    today = datetime.now(UTC).date()
    since = today - timedelta(days=days - 1)
    shop = service.gateway.shop
    with connection(service.source, readonly=True) as db:
        bound(db, service.gateway)
        observed = db.execute(CONFIRMED, (shop,)).fetchall()
        cases = db.execute(
            "SELECT id,kind,impact FROM integrity_cases WHERE shop_id=? AND status!='closed' ORDER BY impact DESC,id",
            (shop,),
        ).fetchall()
        recent = [
            dict(r)
            for r in db.execute(
                """SELECT l.order_id,l.kind,l.delta_kopecks,a.created_at FROM internal_ledger l
            JOIN audit_events a ON (a.shop_id,a.object_id)=(l.shop_id,l.object_id)
            AND a.action=CASE l.kind WHEN 'credit' THEN 'order.credit' ELSE 'refund.debit' END
            WHERE l.shop_id=? ORDER BY a.sequence DESC LIMIT 6""",
                (shop,),
            )
        ]
    period = {}
    for p in observed:
        if p["observed"] and str(since) <= p["observed"][:10] <= str(today):
            day = p["observed"][:10]
            period[day] = period.get(day, 0) + p["amount_kopecks"]
    series = [period.get(str(since + timedelta(days=i)), 0) for i in range(days)]
    points = []
    if len(period) >= 2:
        points = [
            (round(690 * i / (days - 1), 2), round(116 - 105 * v / max(series), 2))
            for i, v in enumerate(series)
        ]
    service.initialize()
    with transaction(service.db) as db:
        clients = book.customers(db, service.source, service.gateway)
        customer = customer or next(iter(clients), "")
        wallet = (
            book.account(db, service.source, service.gateway, customer)
            if customer
            else None
        )
        tasks = db.execute(
            """SELECT id,customer,state FROM econ_tasks WHERE shop=? AND state IN
            ('funding','unknown','metadata','escalate','needs_review','cost_limit','quality_failed') ORDER BY rowid DESC""",
            (shop,),
        ).fetchall()
        usage = db.execute(
            """SELECT c.exact_rub,c.task,c.customer,a.created_at FROM econ_calls c JOIN audit_events a
            ON (c.stage,c.id)=(a.shop_id,a.object_id) AND a.action='budget.settled'
            WHERE c.shop=? AND date(a.created_at) BETWEEN ? AND ? ORDER BY a.sequence DESC""",
            (shop, str(since), str(today)),
        ).fetchall()
        for row in db.execute(
            """SELECT 'generation' AS kind,c.task,c.customer,c.model,c.exact_rub,a.created_at
            FROM econ_calls c JOIN audit_events a ON (c.stage,c.id)=(a.shop_id,a.object_id)
            WHERE c.shop=? AND a.action='budget.settled' ORDER BY a.sequence DESC LIMIT 6""",
            (shop,),
        ):
            recent.append(dict(row))
    recent.sort(key=lambda r: r["created_at"].replace(" ", "T"), reverse=True)
    return {
        "clients": clients,
        "customer": customer,
        "w": wallet,
        "days": days,
        "since": since,
        "today": today,
        "points": points,
        "paid": sum(series),
        "unplaced": sum(p["observed"] is None for p in observed),
        "cases": cases,
        "attention": tasks,
        "recent": recent[:6],
        "usage": usage,
        "ai_cost": sum((Decimal(r["exact_rub"]) for r in usage), Decimal(0)),
        "labels": LABELS,
    }


def stop_reason(categories):
    known = {
        "ValueError": "Ошибка проверки данных",
        "PermissionError": "Доступ отклонён",
        "TimeoutError": "Истекло время ожидания",
        "ReadTimeout": "Истекло время чтения",
        "ConnectTimeout": "Истекло время подключения",
        "ConnectError": "Ошибка соединения",
        "KeyError": "Объект не найден",
        "RuntimeError": "Ошибка выполнения",
    }
    labels = []
    for value in categories if isinstance(categories, list) else []:
        if isinstance(value, list):
            labels.append(stop_reason(value))
        elif isinstance(value, str):
            if len(value) == 8 and value.startswith("HTTP ") and value[5:].isdigit():
                labels.append(value)
            elif value in known:
                labels.append(known[value])
    return ", ".join(dict.fromkeys(labels)) or "Ошибка обработки запроса"


def journal(db, shop, selected):
    runs = db.execute(
        """SELECT r.*,c.kind,c.order_id FROM investigation_runs r JOIN integrity_cases c
        ON (c.shop_id,c.id)=(r.shop_id,r.case_id) WHERE r.shop_id=? ORDER BY r.id DESC""",
        (shop,),
    ).fetchall()
    run = next((r for r in runs if selected is None or r["id"] == selected), None)
    if selected is not None and not run:
        raise KeyError("Запуск не найден")
    calls, events, actions = [], [], []
    if run:
        calls = db.execute(
            "SELECT model,exact_cost_rub,latency_ms,status,prompt_tokens,completion_tokens FROM model_calls WHERE run_id=? ORDER BY id",
            (run["id"],),
        ).fetchall()
        for row in db.execute(
            "SELECT id,source,data,created FROM case_evidence WHERE shop_id=? AND run_id=? ORDER BY id",
            (shop, run["id"]),
        ):
            data = json.loads(row["data"])
            if not isinstance(data, dict):
                data = {}
            name = data.get("name") if row["source"] == "tool_call" else row["source"]
            tool = (
                name
                if name in (*READS, "request_approval", "propose_action", "run_error")
                else "observation"
            )
            events.append(
                {
                    "id": row["id"],
                    "name": tool,
                    "time": row["created"],
                    "source": row["source"],
                    "ok": data.get("ok"),
                    "latency": data.get("latency_ms"),
                    "error": stop_reason(data.get("category", []))
                    if row["source"] == "run_error"
                    else None,
                }
            )
        actions = db.execute(
            """SELECT p.kind,p.amount,p.state,a.decision,a.created FROM proposed_actions p
            LEFT JOIN action_approvals a ON (a.shop_id,a.action_id)=(p.shop_id,p.id)
            WHERE p.shop_id=? AND p.case_id=? AND p.revision=? AND EXISTS
            (SELECT 1 FROM case_evidence e WHERE e.shop_id=p.shop_id AND e.case_id=p.case_id
             AND e.run_id=? AND e.source IN ('propose_action','request_approval') AND json_extract(e.data,'$.action_id')=p.id)""",
            (shop, run["case_id"], run["revision"], run["id"]),
        ).fetchall()
    billed = [
        Decimal(c["exact_cost_rub"]) for c in calls if c["exact_cost_rub"] is not None
    ]
    return {
        "runs": runs,
        "run": run,
        "calls": calls,
        "events": events,
        "actions": actions,
        "labels": LABELS,
        "cost": sum(billed, Decimal(0)) if billed else None,
        "latency": sum(c["latency_ms"] or 0 for c in calls) if calls else None,
    }


async def probe(key, settings, service):
    if key == "yoo-mcp":
        catalog, _ = await check_yookassa(settings)
        return f"{len(catalog)} инструментов · чтение выполнено"
    if key == "yoo-rest":
        with connection(service.source, readonly=True) as db:
            bound(db, service.gateway)
        async with httpx.AsyncClient(timeout=10) as http:
            reply = await http.get(
                "https://api.yookassa.ru/v3/me",
                auth=(
                    service.gateway.shop,
                    settings.yookassa_api_key.get_secret_value(),
                ),
            )
            reply.raise_for_status()
            if str(reply.json().get("account_id")) != service.gateway.shop:
                raise ValueError("Другой магазин")
        return "Магазин подтверждён"
    if key == "router-mcp":
        await service.router.balance()
        return "Баланс прочитан"
    async with service.router.http() as http:
        await spendable(http)
    return "Баланс и доступность ключа подтверждены"


def install_console(app, settings, service, templates, prices):
    checks = {}

    def render(request, name, **ctx):
        return templates.TemplateResponse(request, name + ".html", ctx)

    @app.get("/")
    def home(request: Request, days: int = 14, customer: str = ""):
        if days not in (7, 14, 30):
            raise ValueError("Период")
        return render(
            request, "index", prices=prices, **overview(service, days, customer)
        )

    @app.get("/journal")
    def log(request: Request, selected: int | None = None):
        with connection(service.source, readonly=True) as db:
            bound(db, service.gateway)
            trace = journal(db, service.gateway.shop, selected)
        service.initialize()
        with connection(service.db, readonly=True) as db:
            generations = db.execute(
                """SELECT task,customer,model,state,exact_rub FROM econ_calls
                   WHERE shop=? AND task IS NOT NULL ORDER BY rowid DESC LIMIT 25""",
                (service.gateway.shop,),
            ).fetchall()
        return render(request, "journal", generations=generations, **trace)

    @app.get("/benchmark")
    def benchmark(request: Request):
        return render(request, "benchmark", strategies=STRATEGIES)

    @app.get("/integrations")
    def integrations(request: Request):
        with connection(service.source, readonly=True) as db:
            try:
                bound(db, service.gateway)
                shop = service.gateway.shop
            except PermissionError:
                shop = None
        return render(
            request,
            "integrations",
            connectors=CONNECTORS,
            checks=checks,
            shop=shop,
            configured={
                k: bool(getattr(settings, c[2]).get_secret_value())
                for k, c in CONNECTORS.items()
            },
        )

    @app.post("/api/integrations/{key}/check")
    async def check(key: str):
        if key not in CONNECTORS:
            raise KeyError(key)
        stamp = datetime.now(UTC).strftime("%H:%M UTC")
        if not getattr(settings, CONNECTORS[key][2]).get_secret_value():
            result = {"state": "unconfigured", "detail": "Ключ отсутствует"}
        else:
            try:
                async with asyncio.timeout(80):
                    detail = await probe(key, settings, service)
                result = {"state": "ok", "detail": detail}
            except Exception:  # noqa: BLE001 - expose only connection status at the provider boundary
                result = {
                    "state": "unavailable",
                    "detail": "Проверьте доступность и полномочия ключа",
                }
        checks[key] = dict(result, time=stamp)
        return checks[key]

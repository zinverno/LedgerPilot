import sqlite3
from ipaddress import ip_address
from typing import Literal

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from ledgerpilot.integrations.yookassa import YooKassa
from ledgerpilot.ledger.checkpoint import RestoreMismatch
from ledgerpilot.ledger.db import connection
from ledgerpilot.ledger.money import format_rubles
from ledgerpilot.payment_integrity.operations import (
    bound,
    issue,
    mandate,
    order,
    public_op,
    recover,
    revoke,
)
from ledgerpilot.payment_integrity.reconcile import ledger, reconcile


class Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NewOrder(Fields):
    id: str
    customer: str
    rubles: str


class NewOperation(Fields):
    request_id: str
    kind: Literal["payment", "invoice", "refund", "autopay"] = "payment"
    confirmed: bool
    email: str
    rubles: str | None = None
    source: str | None = None
    save_consent: bool = False


class Recovery(Fields):
    candidate: str | None = None


class Consent(Fields):
    customer: str
    limit: str
    consent: bool


def install(app, settings, templates):
    path = settings.ledgerpilot_db
    gateway = YooKassa(settings)
    router = APIRouter(prefix="/api/payments")

    @app.middleware("http")
    async def local_operator(request, call_next):
        if request.url.path not in (
            "/",
            "/journal",
            "/benchmark",
            "/integrations",
            "/payments",
            "/integrity",
            "/economics",
        ) and not request.url.path.startswith(
            ("/api/payments", "/api/integrity", "/api/economics", "/api/integrations", "/api/benchmark")
        ):
            return await call_next(request)
        # A fresh installation can show its public setup page without exposing financial data.
        if request.url.path == "/" and not gateway.shop:
            return templates.TemplateResponse(
                request, "setup.html", {"section": "overview"}
            )
        try:
            local = request.client and ip_address(request.client.host).is_loopback
        except ValueError:
            local = False
        host = request.url.hostname
        origin = request.headers.get("origin")
        if (
            not local
            or host not in ("127.0.0.1", "localhost", "::1")
            or request.headers.get("sec-fetch-site") == "cross-site"
            or (origin and origin != str(request.base_url).rstrip("/"))
        ):
            return JSONResponse(
                {"detail": "Требуется локальный оператор"}, status_code=403
            )
        if (
            request.method == "POST"
            and request.headers.get("x-ledgerpilot-operator") != "1"
        ):
            return JSONResponse(
                {"detail": "Отсутствует заголовок оператора"}, status_code=403
            )

        def error(detail, status):
            if request.method == "GET" and not request.url.path.startswith("/api/"):
                return templates.TemplateResponse(
                    request,
                    "error.html",
                    {
                        "detail": detail,
                        "section": request.url.path.strip("/") or "overview",
                    },
                    status_code=status,
                )
            return JSONResponse({"detail": detail}, status_code=status)

        try:
            response = await call_next(request)
        except PermissionError:
            if request.method == "GET" and not request.url.path.startswith("/api/"):
                return templates.TemplateResponse(
                    request,
                    "setup.html",
                    {"section": request.url.path.strip("/") or "overview"},
                )
            return error("Нет привязки магазина, согласия или разрешённого лимита", 403)
        except KeyError:
            return error("Объект не найден", 404)
        except RestoreMismatch:
            return error("Проводки и журнал бюджета требуют сверки после восстановления", 409)
        except sqlite3.OperationalError:
            return error("Финансовая база недоступна для операции", 503)
        except (ValueError, sqlite3.IntegrityError):
            return error(
                "Проверьте данные операции, её состояние и соответствие реестру", 409
            )
        except (ExceptionGroup, TimeoutError, httpx.HTTPError):
            return error("Чтение провайдера недоступно", 503)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/payments")
    def dashboard(request: Request, order: str = "", tab: str = "payments"):
        with connection(path, readonly=True) as db:
            bound(db, gateway)
            shop = gateway.shop
            orders = db.execute(
                """SELECT o.*,x.kind,x.request_id,x.state,x.payment_url,
                coalesce(p.status,i.status) AS provider_status,coalesce(p.id,i.payment_id) AS payment_id
                FROM orders o LEFT JOIN payment_operations x ON (x.shop_id,x.order_id)=(o.shop_id,o.id) AND x.kind!='refund'
                LEFT JOIN payments p ON (p.shop_id,p.id)=(x.shop_id,x.provider_id) AND x.kind!='invoice'
                LEFT JOIN invoices i ON (i.shop_id,i.id)=(x.shop_id,x.provider_id) AND x.kind='invoice'
                WHERE o.shop_id=? ORDER BY o.rowid DESC""",
                (shop,),
            ).fetchall()
            current = next((r for r in orders if not order or order == r["id"]), None)
            if order and not current:
                raise KeyError("Заказ не найден")
            refunds = db.execute(
                """SELECT r.*,p.order_id FROM refunds r JOIN payments p ON (p.shop_id,p.id)=(r.shop_id,r.payment_id)
                                  WHERE r.shop_id=? ORDER BY r.rowid DESC""",
                (shop,),
            ).fetchall()
            checks = cases = entries = observations = []
            if current:
                observations = db.execute(
                    """SELECT 'Платёж' AS kind,status,amount_kopecks FROM payments WHERE shop_id=? AND order_id=?
                        UNION ALL SELECT 'Счёт',status,amount_kopecks FROM invoices WHERE shop_id=? AND order_id=?""",
                    (shop, current["id"], shop, current["id"]),
                ).fetchall()
                checks = db.execute(
                    """SELECT c.type,c.status FROM receipts c LEFT JOIN refunds r ON (r.shop_id,r.id)=(c.shop_id,c.refund_id)
                        JOIN payments p ON (p.shop_id,p.id)=(c.shop_id,coalesce(c.payment_id,r.payment_id))
                        WHERE c.shop_id=? AND p.order_id=?""",
                    (shop, current["id"]),
                ).fetchall()
                cases = db.execute(
                    "SELECT id,kind FROM integrity_cases WHERE shop_id=? AND order_id=?",
                    (shop, current["id"]),
                ).fetchall()
                entries = db.execute(
                    "SELECT kind,delta_kopecks FROM internal_ledger WHERE shop_id=? AND order_id=?",
                    (shop, current["id"]),
                ).fetchall()
        return templates.TemplateResponse(
            request,
            "payments.html",
            {
                "orders": orders,
                "o": current,
                "refunds": refunds,
                "checks": checks,
                "observations": observations,
                "cases": cases,
                "entries": entries,
                "tab": "refunds" if tab == "refunds" else "payments",
            },
        )

    @router.get("/ledger")
    def overview():
        data = ledger(path, gateway)
        with connection(path, readonly=True) as db:
            data["orders"] = [
                dict(r)
                for r in db.execute(
                    "SELECT id,customer_id,amount_kopecks FROM orders WHERE shop_id=? ORDER BY rowid DESC",
                    (gateway.shop,),
                )
            ]
            data["operations"] = [
                {**public_op(r), "provider_status": r["provider_status"]}
                for r in db.execute(
                    """SELECT x.*, coalesce(p.status,i.status,r.status) AS provider_status
                       FROM payment_operations x
                       LEFT JOIN payments p ON x.kind IN ('payment','autopay')
                         AND (p.shop_id,p.id)=(x.shop_id,x.provider_id)
                       LEFT JOIN invoices i ON x.kind='invoice' AND (i.shop_id,i.id)=(x.shop_id,x.provider_id)
                       LEFT JOIN refunds r ON x.kind='refund' AND (r.shop_id,r.id)=(x.shop_id,x.provider_id)
                       WHERE x.shop_id=? ORDER BY x.rowid DESC""",
                    (gateway.shop,),
                )
            ]
            data["history"] = [
                dict(r)
                for r in db.execute(
                    "SELECT sequence,action,object_id,created_at FROM audit_events WHERE shop_id=? ORDER BY sequence DESC LIMIT 100",
                    (gateway.shop,),
                )
            ]
        data["balance_rub"] = format_rubles(data["balance_kopecks"])
        for entry in data["entries"]:
            entry["delta_rub"] = format_rubles(entry["delta_kopecks"])
        for order_row in data["orders"]:
            order_row["amount_rub"] = format_rubles(order_row["amount_kopecks"])
        return data

    @router.post("/orders")
    def new_order(body: NewOrder):
        return {"id": order(path, gateway, body.id, body.customer, body.rubles)}

    @router.post("/orders/{order_id}/operations")
    async def new_operation(order_id: str, body: NewOperation):
        return await issue(path, gateway, order_id, **body.model_dump())

    @router.post("/operations/{key}/recover")
    async def recover_request(key: str, body: Recovery):
        return await recover(path, gateway, key, body.candidate)

    @router.post("/operations/{key}/refresh")
    async def refresh(key: str):
        return await reconcile(path, gateway, key)

    @router.post("/methods/{payment_id}/consent")
    def give_consent(payment_id: str, body: Consent):
        mandate(path, gateway, payment_id, **body.model_dump())
        return {"active": True}

    @router.post("/methods/{payment_id}/revoke")
    def cancel_consent(payment_id: str):
        revoke(path, gateway, payment_id)
        return {"active": False}

    app.include_router(router)
    from ledgerpilot.web.integrity import install_integrity

    install_integrity(app, settings, gateway, templates)
    from ledgerpilot.web.economics import install_economics

    install_economics(app, settings, gateway, templates)

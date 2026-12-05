import sqlite3
import httpx
from ipaddress import ip_address
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from ledgerpilot.integrations.yookassa import YooKassa
from ledgerpilot.ledger.db import connection
from ledgerpilot.ledger.money import format_rubles
from ledgerpilot.payment_integrity.operations import (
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
            "/payments",
            "/integrity",
            "/economics",
        ) and not request.url.path.startswith(
            ("/api/payments", "/api/integrity", "/api/economics")
        ):
            return await call_next(request)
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
        try:
            response = await call_next(request)
        except PermissionError:
            return JSONResponse(
                {"detail": "Нет привязки магазина, согласия или разрешённого лимита"},
                status_code=403,
            )
        except KeyError:
            return JSONResponse({"detail": "Объект не найден"}, status_code=404)
        except (ValueError, sqlite3.IntegrityError):
            return JSONResponse(
                {
                    "detail": "Проверьте данные операции, её состояние и соответствие реестру"
                },
                status_code=409,
            )
        except (ExceptionGroup, TimeoutError, httpx.HTTPError):
            return JSONResponse(
                {"detail": "Чтение провайдера недоступно"}, status_code=503
            )
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/payments")
    def dashboard(request: Request):
        return templates.TemplateResponse(request, "payments.html")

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

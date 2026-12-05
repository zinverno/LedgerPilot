import json

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from ledgerpilot.agent.investigator import investigate
from ledgerpilot.integrations.investigator_model import RouterModel
from ledgerpilot.ledger.db import connection
from ledgerpilot.ledger.money import format_rubles
from ledgerpilot.payment_integrity.cases import case, scan_order, scan_shop
from ledgerpilot.payment_integrity.detection import LABELS
from ledgerpilot.payment_integrity.operations import bound
from ledgerpilot.policy.investigations import decide, execute


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int
    digest: str
    approve: bool


def install_integrity(app, settings, gateway, templates):
    path = settings.ledgerpilot_db
    router = APIRouter(prefix="/api/integrity")

    @app.get("/integrity")
    def screen(
        request: Request,
        selected: int | None = None,
        kind: str = "",
        severity: str = "",
        state: str = "active",
    ):
        with connection(path, readonly=True) as db:
            bound(db, gateway)
            shop = gateway.shop
            queue = [
                dict(r)
                for r in db.execute(
                    """SELECT * FROM integrity_cases WHERE shop_id=?
                AND (?='' OR kind=?) AND (?='' OR severity=?)
                AND (?='' OR (?='active' AND status!='closed') OR status=?) ORDER BY impact DESC,id""",
                    (shop, kind, kind, severity, severity, state, state, state),
                )
            ]
            c = case(db, shop, selected) if selected else (queue[0] if queue else None)
            ev = []
            actions = []
            facts = None
            if c:
                for r in db.execute(
                    "SELECT id,source,data,revision FROM case_evidence WHERE shop_id=? AND case_id=? ORDER BY id",
                    (shop, c["id"]),
                ):
                    item = dict(r)
                    item["data"] = json.loads(item["data"])
                    ev.append(item)
                    if r["source"] in ("detection", "verification", "recheck"):
                        facts = item["data"]["facts"]
                actions = [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM proposed_actions WHERE shop_id=? AND case_id=? ORDER BY id DESC",
                        (shop, c["id"]),
                    )
                ]
                for a in actions:
                    a["citations"] = json.loads(a["citations"])
            runs = [
                dict(r)
                for r in db.execute(
                    """SELECT r.id,r.case_id,r.model,r.status,r.started,count(m.id) AS calls,
                 sum(CASE WHEN m.status='unknown' THEN 1 ELSE 0 END) AS unknown,
                 sum(m.latency_ms) AS latency,sum(m.cost_nanorub) AS cost,sum(m.prompt_tokens) AS input,sum(m.completion_tokens) AS output
                 FROM investigation_runs r LEFT JOIN model_calls m ON m.run_id=r.id WHERE r.shop_id=?
                 GROUP BY r.id ORDER BY r.id DESC LIMIT 50""",
                    (shop,),
                )
            ]
        return templates.TemplateResponse(
            request,
            "integrity.html",
            {
                "queue": queue,
                "c": c,
                "events": ev,
                "actions": actions,
                "can_investigate": settings.ledgerpilot_lp03_approved
                and bool(settings.routerai_api_key.get_secret_value()),
                "facts": facts,
                "runs": runs,
                "labels": LABELS,
                "rub": lambda amount: (
                    format_rubles(amount).replace(".", ",").removesuffix(",00")
                ),
                "kind": kind,
                "severity": severity,
                "state": state,
            },
        )

    @router.post("/scan")
    async def scan():
        return await scan_shop(path, gateway)

    @router.post("/cases/{cid}/run")
    async def run(cid: int):
        return await investigate(path, gateway, cid, RouterModel(settings, gateway))

    @router.post("/cases/{cid}/verify")
    async def verify(cid: int):
        with connection(path, readonly=True) as db:
            bound(db, gateway)
            oid = case(db, gateway.shop, cid)["order_id"]
        return {"open_cases": await scan_order(path, gateway, oid, record_check=True)}

    @router.post("/actions/{aid}/decision")
    def decision(aid: int, body: Decision):
        decide(path, gateway, aid, body.revision, body.digest, body.approve)
        return {"approved": body.approve}

    @router.post("/actions/{aid}/execute")
    async def perform(aid: int):
        return await execute(path, gateway, aid)

    app.include_router(router)

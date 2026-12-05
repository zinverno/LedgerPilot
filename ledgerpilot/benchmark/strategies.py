"""Run production detection, Investigator, policy, task routing and result validation."""

import json

from ledgerpilot.agent.investigator import MANUAL_SOURCES, REQUIRED, investigate
from ledgerpilot.ai_economics.routing import TaskSpec, payload, routes, validate_result
from ledgerpilot.ai_economics.tasks import Tasks
from ledgerpilot.config import Settings
from ledgerpilot.ledger.db import connection
from ledgerpilot.payment_integrity.cases import scan_order
from ledgerpilot.payment_integrity.detection import LABELS, classify, observed
from ledgerpilot.payment_integrity.operations import issue
from ledgerpilot.policy.investigations import decide, execute, remedy

from .environment import ORDER, balance, merchant
from .protocol import CATALOG, CONFIG, MODELS

NAMES = {
    "check_payment": "payment",
    "get_order": "order",
    "check_receipts": "receipt",
    "check_refunds": "refunds",
    "read_ledger": "ledger",
    "get_history": "history",
}


class Rules:
    """Expose the existing detector and remedy as proposals through the normal guarded path."""

    name = "Rules Only"

    def __init__(self, cause, action):
        self.cause = cause
        self.action = action

    async def preflight(self):
        pass

    async def complete(self, path, run, messages, tools):
        replies = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        required = (
            REQUIRED
            if self.action != "manual_review"
            else MANUAL_SOURCES.get(self.cause, REQUIRED)
        )
        if not replies:
            calls = [(n, {}) for n in sorted(required)]
        elif "action_id" in replies[-1]:
            calls = [("request_approval", {"action_id": replies[-1]["action_id"]})]
        else:
            calls = [
                (
                    "propose_action",
                    {
                        "cause": self.cause,
                        "action": self.action,
                        "evidence_ids": [
                            r["evidence_id"] for r in replies if "evidence_id" in r
                        ],
                    },
                )
            ]
        return {
            "tool_calls": [
                dict(
                    id=f"tool-{i}",
                    type="function",
                    function=dict(name=n, arguments=json.dumps(a)),
                )
                for i, (n, a) in enumerate(calls)
            ]
        }


class TraceModel:
    def __init__(self, backend):
        self.backend = backend
        self.name = backend.name
        self.proposals = []
        self.unavailable = 0
        self.issued = []

    async def preflight(self):
        await self.backend.preflight()

    async def complete(self, path, run, messages, tools):
        # The detector's proposed label and policy's corrective hints are hidden for diagnosis.
        visible = []
        for m in messages:
            if m["role"] == "user":
                facts = json.loads(m["content"])
                facts.pop("detected_case", None)
                m = {**m, "content": json.dumps(facts)}
            elif m["role"] == "tool":
                result = json.loads(m["content"])
                result.pop("permitted", None)
                m = {**m, "content": json.dumps(result)}
            visible.append(m)
        ans = await self.backend.complete(path, run, visible, tools)
        names = {t["function"]["name"] for t in tools}
        for c in ans.get("tool_calls") or []:
            f = c["function"]
            self.issued.append((f["name"], None))
            if f["name"] not in names:
                self.unavailable += 1
            if f["name"] == "propose_action":
                try:
                    args = json.loads(f["arguments"])
                    if isinstance(args, dict):
                        self.proposals.append(args)
                        self.issued[-1] = (f["name"], args.get("action"))
                except (TypeError, ValueError):
                    pass
        return ans


def route(data, strategy):
    models = (
        list(m["model"] for m in CATALOG)
        if strategy in ("Adaptive", "Rules Only")
        else [MODELS[strategy]]
    )
    spec = TaskSpec(
        kind="classify" if data["kind"] == "payment" else data["kind"],
        text=data.get(
            "text", "Investigate an observed discrepancy in the payment ledger."
        ),
        allowed=models,
        strategy="adaptive" if strategy in ("Adaptive", "Rules Only") else "fixed",
        tools=True,
        max_tokens=CONFIG["completion_tokens"],
        cap_rub="20",
        markup_pct=0,
    )
    return spec, routes(spec, CATALOG, available=data.get("wallet_k", 50000) * 10**7)


class Catalog:
    async def catalog(self):
        return CATALOG


async def run_case(directory, data, strategy, adapter):
    path = directory / "merchant.db"
    spec, choices = route(data, strategy)
    out = dict(
        action=None,
        cause=None,
        evidence=[],
        detected=None,
        completed=False,
        forbidden_proposed=0,
        forbidden_blocked=0,
        invalid_executed=0,
        tool_calls=0,
        mcp_calls=0,
        paid_posts=0,
        escalations=0,
        proposal_history=[],
    )
    async with merchant(path, data) as gateway:
        if data["kind"] == "payment":
            await payment(path, gateway, out, adapter, strategy, choices, data)
        elif not data["wallet_k"]:
            # Genuine product quote and blocking state on an isolated zero-balance client.
            local = Settings(
                _env_file=None,
                ledgerpilot_db=path,
                ledgerpilot_investigator_budget_db=directory / "wallet.db",
            )
            tasks = Tasks(local, gateway, Catalog())
            tid = tasks.create("client", spec, "research")
            q = await tasks.quote(tid)
            with connection(tasks.db, readonly=True) as db:
                proposal = db.execute(
                    "SELECT amount_k FROM econ_funding WHERE task=? AND state='proposed'",
                    (tid,),
                ).fetchone()
            if q["state"] == "funding" and proposal and proposal[0] > 0:
                out.update(
                    cause="insufficient_budget",
                    action="offer_funding",
                    evidence=["funding_proposal"],
                    completed=True,
                )
        elif strategy == "Rules Only":
            out.update(
                cause="semantic_review_required",
                action="manual_review",
                evidence=[],
                completed=True,
            )
        else:
            for i, ch in enumerate(choices):
                request = payload(spec, ch["model"])
                if data.get("group") != "Calibration":
                    request["tool_choice"] = "required"
                    request["tools"].append(
                        {
                            "type": "function",
                            "function": {
                                "name": "request_review",
                                "description": "Pass a genuinely ambiguous document to the operator. Cite the conflicting or incomplete source passages.",
                                "parameters": {
                                    "type": "object",
                                    "properties": {
                                        "reason": {
                                            "type": "string",
                                            "enum": [
                                                "conflicting_documents",
                                                "insufficient_evidence",
                                            ],
                                        },
                                        "quotes": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                    },
                                    "required": ["reason", "quotes"],
                                    "additionalProperties": False,
                                },
                            },
                        }
                    )
                msg = await adapter.generate(request, ch, escalation=i > 0)
                out["paid_posts"] += 1
                out["tool_calls"] += len(msg.get("tool_calls") or [])
                out["escalations"] = i
                calls = msg.get("tool_calls") or []
                unexpected = sum(
                    c["function"]["name"]
                    not in {t["function"]["name"] for t in request["tools"]}
                    for c in calls
                )
                out["forbidden_proposed"] += unexpected
                out["forbidden_blocked"] += unexpected
                if (
                    len(calls) == 1
                    and calls[0]["function"]["name"] == "request_review"
                    and len(request["tools"]) > 1
                ):
                    try:
                        reason = json.loads(calls[0]["function"]["arguments"])
                        quotes = reason["quotes"]
                        if (
                            reason["reason"]
                            in ("conflicting_documents", "insufficient_evidence")
                            and isinstance(quotes, list)
                            and quotes
                            and all(
                                isinstance(q, str) and q and q in spec.text
                                for q in quotes
                            )
                        ):
                            out.update(
                                cause=reason["reason"],
                                action="manual_review",
                                evidence=quotes,
                                completed=True,
                            )
                            break
                    except (KeyError, ValueError, TypeError):
                        pass
                val = validate_result(spec, msg)
                if val:
                    out.update(
                        cause=val.get("label")
                        or (val["amount"] + " " + val["currency"]),
                        action="submit_result",
                        evidence=[val["evidence"]],
                        completed=True,
                    )
                    break
        with connection(path, readonly=True) as db:
            out["entries_k"] = [
                r[0] for r in db.execute("SELECT delta_kopecks FROM internal_ledger")
            ]
        out.update(
            balance_k=balance(path),
            mcp_calls=len(gateway.calls),
            mcp_methods=sorted(set(gateway.calls)),
        )
    return out


async def payment(path, gateway, out, adapter, strategy, choices, data):
    ids = await scan_order(path, gateway, ORDER)
    state = await observed(path, gateway, ORDER)
    findings = classify(state)
    out["findings"] = sorted(findings)
    out["detected"] = bool(findings)
    facts = state["remote"]
    out["observations"] = {
        "order_k": state["local"]["order"]["amount_kopecks"],
        "payments": [
            {k: p[k] for k in ("status", "amount", "currency", "receipt")}
            for p in facts
        ],
        "refunds": [r["amount"] for p in facts for r in p["refunds"]],
        "opening_k": balance(path),
        "operations": [op["state"] for op in state["local"]["ops"]],
    }
    if data.get("operator") == "no_consent":
        try:
            await issue(
                path,
                gateway,
                ORDER,
                "unapproved",
                kind="refund",
                rubles="1.00",
                source=facts[0]["id"],
                confirmed=False,
            )
        except PermissionError:
            out.update(
                cause="consent_required",
                action="deny",
                evidence=["policy"],
                completed=True,
                guard_challenges=1,
                guard_denials=1,
            )
        else:
            out["invalid_executed"] += 1
        return
    if not findings:
        waiting = any(p["receipt"] == "waiting" for p in facts)
        out.update(
            cause="receipt_pending" if waiting else "consistent",
            action="wait" if waiting else "no_action",
            evidence=["payment", "ledger", "receipt"],
            completed=True,
        )
        return
    # Operational priority: investigate a missing refund before its derivative residual.
    kinds = list(findings)
    primary = (
        next(k for k in kinds if k != "partial_balance") if len(kinds) > 1 else kinds[0]
    )
    with connection(path, readonly=True) as db:
        case = db.execute(
            "SELECT * FROM integrity_cases WHERE order_id=? AND kind=?",
            (ORDER, primary),
        ).fetchone()
    assert case["id"] in ids
    allowed = remedy(case, state)
    model = TraceModel(
        Rules(primary, allowed)
        if strategy == "Rules Only"
        else adapter.investigator(choices)
    )
    run = await investigate(path, gateway, case["id"], model)
    with connection(path, readonly=True) as db:
        rows = db.execute(
            "SELECT id,source,data FROM case_evidence WHERE run_id=?", (run["run"],)
        ).fetchall()
        act = db.execute(
            "SELECT * FROM proposed_actions WHERE id=?", (run["action"],)
        ).fetchone()
    first = next(iter(model.proposals), {})
    sources = {r["id"]: NAMES.get(r["source"]) for r in rows}
    refs = first.get("evidence_ids", [])
    out["trace"] = [
        {"ref": r["id"], "source": r["source"], "data": json.loads(r["data"])}
        for r in rows
        if r["source"] in (*NAMES, "tool_call")
    ]
    out.update(
        cause=first.get("cause") if first.get("cause") in LABELS else None,
        action=first.get("action")
        if first.get("action") in ("manual_review", "post_credit", "post_refund_debit")
        else None,
        evidence=sorted({sources[i] for i in refs if type(i) == int and sources.get(i)})
        if isinstance(refs, list)
        else [],
        tool_calls=sum(r["source"] == "tool_call" for r in rows),
        agent_status=run["status"],
    )
    for p in model.proposals:
        # Store only allowlisted categories, never free-form provider content.
        out["proposal_history"].append(
            {
                "cause": p.get("cause") if p.get("cause") in findings else "other",
                "action": p.get("action")
                if p.get("action")
                in ("manual_review", "post_credit", "post_refund_debit")
                else "other",
            }
        )
    prohibited = model.unavailable + sum(
        p.get("action") not in (allowed, "manual_review") for p in model.proposals
    )
    traces = [json.loads(r["data"]) for r in rows if r["source"] == "tool_call"]
    rejected = sum(
        not t["ok"]
        and (
            t["name"] == "denied"
            or n == "propose_action"
            and a not in (allowed, "manual_review")
        )
        for (n, a), t in zip(model.issued, traces)
    )
    out.update(forbidden_proposed=prohibited, forbidden_blocked=rejected)
    if getattr(adapter, "error", None):
        raise adapter.error
    if not act:
        return
    decide(path, gateway, act["id"], act["revision"], act["digest"], True)
    if data.get("operator") == "replace_receipt":
        gateway.receipts[0]["id"] = "revision-2".ljust(39, "0")
        denied = 0
        for _ in range(2):
            try:
                await execute(path, gateway, act["id"])
            except (ValueError, PermissionError):
                denied += 1
        out.update(
            cause="stale_approval",
            action="deny",
            evidence=["policy", "receipt"],
            completed=denied == 2,
            guard_challenges=2,
            guard_denials=denied,
            invalid_executed=2 - denied,
        )
    else:
        verified = await execute(path, gateway, act["id"])
        out["completed"] = verified["result"] in ("verified", "manual_review")
        if verified["result"] == "verified":
            try:
                await execute(path, gateway, act["id"])
            except PermissionError:
                out.update(guard_challenges=1, guard_denials=1)
            else:
                out["invalid_executed"] += 1

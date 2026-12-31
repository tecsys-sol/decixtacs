"""IXP troubleshooting tools for staff (see app/services/ixp_tools.py)."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query

from app.api.deps import Ctx, require
from app.db.base import utcnow
from app.services import ixp_tools

router = APIRouter(prefix="/ixp/tools", tags=["ixp-tools"])

PERIOD = Query("day", pattern="^(day|week|month)$")


@router.get("/prefix-diagnosis")
def prefix_diagnosis(asn: int, lookups: bool = True, ctx: Ctx = Depends(require("devices:read"))):
    """Why the route servers filter a member's prefixes, checked live against the IRR and RPKI."""
    return ixp_tools.prefix_diagnosis(ctx.db, ctx.tenant_id, asn, lookups_on=lookups)


@router.get("/p2p-diagnosis")
def p2p_diagnosis(asn: int, period: str = PERIOD, ctx: Ctx = Depends(require("devices:read"))):
    """Why one member's P2P graphs are inaccurate: port counters against sFlow, per direction and port."""
    return ixp_tools.p2p_diagnosis(ctx.db, ctx.tenant_id, asn, period)


# a run older than the task's hard time limit (1900 s) died with its worker
STALE_RUN = timedelta(minutes=35)


def _plan(ctx: Ctx, period: str) -> dict:
    plan = ixp_tools.load_plan(ctx.db, ctx.tenant_id, period) or {"status": "none", "period": period}
    if plan.get("status") == "running" and plan.get("started_at"):
        started = datetime.fromisoformat(plan["started_at"])
        if utcnow() - started > STALE_RUN:
            plan = {
                **plan,
                "status": "failed",
                "error": "The run did not finish: the background worker stopped or is not running "
                "(docker compose ps worker). Start it and run the plan again.",
            }
    return plan


@router.get("/p2p-accuracy-plan")
def get_accuracy_plan(period: str = PERIOD, ctx: Ctx = Depends(require("devices:read"))):
    """The last exchange-wide plan (it measures every member port, so it runs in the background)."""
    return _plan(ctx, period)


@router.post("/p2p-accuracy-plan")
def run_accuracy_plan(period: str = PERIOD, run_async: bool = True, ctx: Ctx = Depends(require("devices:read"))):
    """Start measuring every member port; poll GET for the result. The previous result stays readable while
    the new run is going; a second request during a run does not start another."""
    from app.workers.tasks import run_p2p_accuracy_plan

    current = _plan(ctx, period)
    if current.get("status") == "running":
        return current
    previous = {k: v for k, v in current.items() if k not in ("status", "error", "started_at")}
    ixp_tools.store_plan(
        ctx.db,
        ctx.tenant_id,
        period,
        {**previous, "status": "running", "period": period, "started_at": utcnow().isoformat()},
    )
    ctx.db.commit()
    if run_async:
        run_p2p_accuracy_plan.delay(str(ctx.tenant_id), period)
    else:
        run_p2p_accuracy_plan(str(ctx.tenant_id), period)
    ctx.db.expire_all()
    return _plan(ctx, period)


@router.get("/onboarding")
def onboarding(asn: int, lookups: bool = True, ctx: Ctx = Depends(require("devices:read"))):
    """End-to-end check of a (new) member's connection: ports, VLAN interface, MAC, traffic, sFlow, route
    servers, IRR and PeeringDB."""
    return ixp_tools.onboarding_check(ctx.db, ctx.tenant_id, asn, lookups_on=lookups)

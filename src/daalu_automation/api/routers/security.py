"""Security: posture, findings, fixes, detections ingest and the report.

``POST /security/ingest/falco`` is called by falcosidekick (no user session);
it is exempt from the auth gate and authenticates with the tenant's
``X-Daalu-Key`` ingest key, like ``POST /events``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from daalu_automation.api.deps import current_tenant_id, current_user, verify_ingest_key
from daalu_automation.core.events import publish
from daalu_automation.database import get_db
from daalu_automation.models import (
    ActionStatus,
    Alert,
    AlertAction,
    AlertStatus,
    SecurityFinding,
    SecurityScan,
    User,
)
from daalu_automation.modules.security import catalog, checks, falco, report, scanner

router = APIRouter(prefix="/security", tags=["security"])


class FindingOut(BaseModel):
    id: uuid.UUID
    cluster: str
    check_id: str
    severity: str
    title: str
    resource_kind: str
    namespace: str
    name: str
    detail: str
    remediation: str
    fix: dict[str, Any]
    mitre: list[str]
    cis: str
    system: bool
    status: str
    status_reason: str
    first_seen_at: datetime
    last_seen_at: datetime
    resolved_at: datetime | None
    alert_id: uuid.UUID | None

    model_config = {"from_attributes": True}


class ScanOut(BaseModel):
    id: uuid.UUID
    cluster: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    score: int
    counts: dict[str, int]
    opened: int
    resolved: int
    error: str

    model_config = {"from_attributes": True}


class AcceptIn(BaseModel):
    reason: str = Field(min_length=3, max_length=2000)


class FixOut(BaseModel):
    alert_id: uuid.UUID
    action_id: uuid.UUID | None
    mode: str
    reason: str


@router.get("/overview")
async def overview(
    db: AsyncSession = Depends(get_db), tenant_id=Depends(current_tenant_id),
) -> dict[str, Any]:
    score, counts = await scanner.open_score(db, tenant_id)
    last = (
        await db.execute(
            select(SecurityScan).where(SecurityScan.tenant_id == tenant_id)
            .order_by(SecurityScan.started_at.desc()).limit(1)
        )
    ).scalar_one_or_none()
    open_detections = (
        await db.execute(
            select(func.count()).select_from(Alert).where(
                Alert.tenant_id == tenant_id, Alert.module == "security",
                Alert.status.in_((AlertStatus.open, AlertStatus.acknowledged)),
            )
        )
    ).scalar_one()
    rep = await report.build_report(db, tenant_id, days=7)
    # Writes waiting for a person on open security alerts, oldest first.
    pending_rows = (
        await db.execute(
            select(AlertAction, Alert)
            .join(Alert, Alert.id == AlertAction.alert_id)
            .where(
                AlertAction.tenant_id == tenant_id,
                AlertAction.requires_approval.is_(True),
                AlertAction.status == ActionStatus.pending,
                Alert.module == "security",
                Alert.status.in_((AlertStatus.open, AlertStatus.acknowledged)),
            )
            .order_by(AlertAction.created_at)
            .limit(20)
        )
    ).all()
    pending = [
        {
            "action_id": str(act.id), "alert_id": str(al.id), "alert_title": al.title,
            "tool": act.tool_name,
            "input": {k: v for k, v in (act.tool_input or {}).items() if k != "reason"},
            "reason": (act.tool_input or {}).get("reason", ""),
            "policy_rule": act.policy_rule,
            "approvals_required": act.approvals_required or 1,
            "approvals_given": len(act.approvals or []),
            "created_at": act.created_at.isoformat() if act.created_at else "",
        }
        for act, al in pending_rows
    ]
    return {
        "pending": pending,
        "score": score,
        "counts": counts,
        "open_detections": open_detections,
        "last_scan": ScanOut.model_validate(last).model_dump(mode="json") if last else None,
        "metrics": rep["metrics"],
        "trend": rep["posture"]["trend"],
        "weights": checks.SEVERITY_WEIGHT,
    }


@router.get("/findings", response_model=list[FindingOut])
async def list_findings(
    status: str | None = Query(default="open"),
    severity: str | None = None,
    cluster: str | None = None,
    include_system: bool = True,
    limit: int = Query(default=500, le=2000),
    db: AsyncSession = Depends(get_db),
    tenant_id=Depends(current_tenant_id),
):
    q = select(SecurityFinding).where(SecurityFinding.tenant_id == tenant_id)
    if status and status != "all":
        q = q.where(SecurityFinding.status == status)
    if severity:
        q = q.where(SecurityFinding.severity == severity)
    if cluster is not None:
        q = q.where(SecurityFinding.cluster == cluster)
    if not include_system:
        q = q.where(SecurityFinding.system.is_(False))
    rows = (await db.execute(q.limit(limit))).scalars().all()
    rows.sort(key=lambda f: (checks.SEVERITY_ORDER.get(f.severity, 9), f.check_id, f.namespace, f.name))
    return rows


@router.get("/checks")
async def list_checks(
    db: AsyncSession = Depends(get_db), tenant_id=Depends(current_tenant_id),
) -> list[dict[str, Any]]:
    """The posture checks every scan runs: what each looks for, its exact rule, who
    fixes it, the ATT&CK technique(s) it maps to (with links), and how many of
    this tenant's findings from it are open."""
    rows = (
        await db.execute(
            select(SecurityFinding.check_id, func.count())
            .where(SecurityFinding.tenant_id == tenant_id, SecurityFinding.status == "open")
            .group_by(SecurityFinding.check_id)
        )
    ).all()
    open_by_check = {check_id: n for check_id, n in rows}
    return [{**c, "open": open_by_check.get(c["id"], 0)} for c in catalog.as_dicts()]


async def _finding(db: AsyncSession, tenant_id, finding_id: uuid.UUID) -> SecurityFinding:
    f = await db.get(SecurityFinding, finding_id)
    if f is None or f.tenant_id != tenant_id:
        raise HTTPException(404, "finding not found")
    return f


@router.post("/findings/{finding_id}/fix", response_model=FixOut)
async def fix_finding(
    finding_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    tenant_id=Depends(current_tenant_id),
    user: User = Depends(current_user),
):
    """Propose the finding's fix on a security alert. The autonomy policy
    decides: an approve card (default), an automatic run, or a denial."""
    from daalu_automation.core.agents import emit_alert
    from daalu_automation.modules.security.agent import finding_alert_body, propose_fix

    f = await _finding(db, tenant_id, finding_id)
    if f.status != "open":
        raise HTTPException(409, f"finding is {f.status}")
    if not f.fix:
        raise HTTPException(422, "this finding has no automatic fix; see its remediation")
    alert = await db.get(Alert, f.alert_id) if f.alert_id else None
    if alert is None or alert.status not in (AlertStatus.open, AlertStatus.acknowledged):
        alert_id = await emit_alert(
            module="security",
            severity="critical" if f.severity == "critical" else "warning",
            title=f"Exposure: {f.title}"[:255],
            body=finding_alert_body({
                "check_id": f.check_id, "mitre": f.mitre, "detail": f.detail,
                "remediation": f.remediation,
            }).replace("New exposure since the last scan", "Exposure (fix requested)"),
            ai_confidence=1.0,
            metadata={
                "source": "scanner", "finding_id": str(f.id), "check_id": f.check_id,
                "alert_name": f.check_id, "namespace": f.namespace, "name": f.name,
                "cluster": f.cluster, "mitre": f.mitre, "requested_by": user.email,
            },
            tenant_id=tenant_id,
        )
        f.alert_id = alert_id
        await db.commit()
        alert = await db.get(Alert, alert_id)
    proposal = await propose_fix(db, tenant_id=tenant_id, alert=alert, finding=f)
    return FixOut(alert_id=alert.id, action_id=proposal.action_id, mode=proposal.mode,
                  reason=proposal.reason)


@router.post("/findings/{finding_id}/accept", response_model=FindingOut)
async def accept_finding(
    finding_id: uuid.UUID,
    body: AcceptIn,
    db: AsyncSession = Depends(get_db),
    tenant_id=Depends(current_tenant_id),
    user: User = Depends(current_user),
):
    """Accept the risk: the finding stops counting toward the score until
    reopened. Audited with who and why."""
    from daalu_automation.core.aiops import audit

    f = await _finding(db, tenant_id, finding_id)
    f.status = "accepted"
    f.status_reason = body.reason
    await audit.record(
        db, tenant_id, "security.finding_accepted", actor=user.email, subject=str(f.id),
        data={"check_id": f.check_id, "title": f.title, "reason": body.reason},
    )
    await db.commit()
    await db.refresh(f)
    return f


@router.post("/findings/{finding_id}/reopen", response_model=FindingOut)
async def reopen_finding(
    finding_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    tenant_id=Depends(current_tenant_id),
    user: User = Depends(current_user),
):
    from daalu_automation.core.aiops import audit

    f = await _finding(db, tenant_id, finding_id)
    if f.status != "accepted":
        raise HTTPException(409, "only an accepted finding can be reopened")
    f.status, f.status_reason = "open", ""
    await audit.record(
        db, tenant_id, "security.finding_reopened", actor=user.email, subject=str(f.id),
        data={"check_id": f.check_id},
    )
    await db.commit()
    await db.refresh(f)
    return f


@router.post("/scan", response_model=list[ScanOut])
async def scan_now(tenant_id=Depends(current_tenant_id)):
    return await scanner.scan_tenant(tenant_id)


@router.get("/scans", response_model=list[ScanOut])
async def list_scans(
    limit: int = Query(default=100, le=1000),
    db: AsyncSession = Depends(get_db),
    tenant_id=Depends(current_tenant_id),
):
    rows = (
        await db.execute(
            select(SecurityScan).where(SecurityScan.tenant_id == tenant_id)
            .order_by(SecurityScan.started_at.desc()).limit(limit)
        )
    ).scalars().all()
    return rows


@router.get("/report")
async def get_report(
    days: int = Query(default=7, ge=1, le=365),
    format: str = Query(default="json", pattern="^(json|markdown)$"),
    db: AsyncSession = Depends(get_db),
    tenant_id=Depends(current_tenant_id),
):
    rep = await report.build_report(db, tenant_id, days=days)
    if format == "markdown":
        return PlainTextResponse(report.to_markdown(rep), media_type="text/markdown")
    return rep


@router.post("/ingest/falco", status_code=202)
async def ingest_falco(
    request: Request,
    cluster: str = Query(default="", max_length=128),
    tenant_id=Depends(verify_ingest_key),
) -> dict[str, Any]:
    """falcosidekick webhook output. Accepts one alert or a list. Alerts below
    Warning are dropped."""
    try:
        body = await request.json()
    except ValueError as e:
        raise HTTPException(400, "body must be JSON") from e
    items = body if isinstance(body, list) else [body]
    accepted = 0
    for item in items[:100]:
        ev = falco.normalize(item, tenant_id=str(tenant_id), cluster=cluster)
        if ev is None:
            continue
        await publish(ev)
        accepted += 1
    return {"accepted": accepted, "dropped": len(items) - accepted}

"""Posture scanner: read a cluster, run the checks, diff against last time.

One scan = one cluster (a tenant's ``kubernetes`` integration, by name, or the
default/in-cluster connection when the tenant has none). Findings are keyed by
fingerprint, so:

* a finding seen for the first time is **opened** (``security.finding.opened``),
* one that is still there just moves ``last_seen_at``,
* one that is gone is **resolved** (``security.finding.resolved``), which is how
  a fix gets verified: the next scan no longer sees it,
* an ``accepted`` finding stays accepted and doesn't count toward the score.

The first scan of a cluster is the **baseline**: its findings are opened with
``baseline=True`` so the agent doesn't page anyone for what was already there.
After that, a new critical/high finding is drift, and drift is a detection
(someone just bound a service account to cluster-admin).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import select

from daalu_automation.core.events import EventEnvelope, publish
from daalu_automation.modules.security import checks

logger = structlog.get_logger(__name__)


async def collect_inventory(tenant_id: uuid.UUID | None, cluster: str = "") -> checks.Inventory:
    """Read every object the checks need.

    Raises :class:`InventoryIncomplete` if any list fails (cluster unreachable,
    a permission missing). A partial inventory must not be scored: an empty
    list looks like "nothing wrong", so an unreachable cluster would score 100,
    become the baseline, and resolve every finding of the missing kinds."""
    from daalu_automation.core.kube_tools import _run, _tenant_kube_or_default

    core, apps, client = await _tenant_kube_or_default(tenant_id, cluster or None)
    api = core.api_client
    rbac = client.RbacAuthorizationV1Api(api_client=api)
    net = client.NetworkingV1Api(api_client=api)

    inv = checks.Inventory(cluster=cluster)
    calls: dict[str, Any] = {
        "namespaces": core.list_namespace,
        "pods": core.list_pod_for_all_namespaces,
        "services": core.list_service_for_all_namespaces,
        "deployments": apps.list_deployment_for_all_namespaces,
        "statefulsets": apps.list_stateful_set_for_all_namespaces,
        "daemonsets": apps.list_daemon_set_for_all_namespaces,
        "cluster_roles": rbac.list_cluster_role,
        "cluster_role_bindings": rbac.list_cluster_role_binding,
        "network_policies": net.list_network_policy_for_all_namespaces,
    }
    failed: dict[str, str] = {}
    for attr, fn in calls.items():
        try:
            resp = await _run(fn)
            setattr(inv, attr, api.sanitize_for_serialization(resp).get("items") or [])
        except Exception as e:  # noqa: BLE001
            failed[attr] = str(e)
            logger.warning("security.inventory_partial", kind=attr, cluster=cluster, error=str(e))
            if getattr(e, "status", None) is None and len(failed) == 1:
                # No HTTP status = no answer at all (tunnel down, timeout):
                # the remaining lists would only wait for the same timeout.
                break
    if not failed and not inv.namespaces:
        # Every cluster has namespaces; an empty answer means we can't see it.
        failed["namespaces"] = "the API returned no namespaces"
    if failed:
        raise InventoryIncomplete(failed)
    return inv


class InventoryIncomplete(Exception):
    """Some kinds couldn't be listed; the scan is recorded as an error and no
    finding is opened, resolved or scored."""

    def __init__(self, failed: dict[str, str]) -> None:
        self.failed = failed
        first = next(iter(failed.values()))
        super().__init__(
            f"could not read {', '.join(failed)} from the cluster, so nothing was scored "
            f"(first error: {first[:300]})"
        )


async def _tenant_system_namespaces(db: Any, tenant_id: uuid.UUID) -> frozenset[str]:
    """kube-system & co, the GPU Operator, plus Daalu's own namespaces: scored, never alerted."""
    return checks.DEFAULT_SYSTEM_NAMESPACES | {"daalu-edge", "daalu-system"}


async def apply_findings(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    cluster: str,
    found: list[checks.Finding],
    now: datetime | None = None,
) -> tuple[list[Any], list[Any], bool]:
    """Upsert this scan's findings. Returns ``(opened, resolved, baseline)``.
    Caller commits."""
    from daalu_automation.models import SecurityFinding, SecurityScan

    now = now or datetime.now(tz=timezone.utc)
    baseline = (
        await db.execute(
            select(SecurityScan.id).where(
                SecurityScan.tenant_id == tenant_id,
                SecurityScan.cluster == cluster,
                SecurityScan.status == "ok",
            ).limit(1)
        )
    ).scalar_one_or_none() is None

    existing = {
        f.fingerprint: f
        for f in (
            await db.execute(
                select(SecurityFinding).where(
                    SecurityFinding.tenant_id == tenant_id,
                    SecurityFinding.cluster == cluster,
                )
            )
        ).scalars()
    }
    seen: set[str] = set()
    opened: list[Any] = []
    for f in found:
        fp = f.fingerprint(cluster)
        if fp in seen:
            continue
        seen.add(fp)
        row = existing.get(fp)
        if row is None:
            row = SecurityFinding(
                tenant_id=tenant_id, cluster=cluster, fingerprint=fp,
                first_seen_at=now, last_seen_at=now, status="open",
            )
            db.add(row)
            opened.append(row)
        elif row.status == "resolved":
            row.status = "open"
            row.resolved_at = None
            row.alert_id = None
            opened.append(row)
        row.check_id = f.check_id
        row.severity = f.severity
        row.title = f.title[:255]
        row.resource_kind = f.resource_kind
        row.namespace = f.namespace
        row.name = f.name
        row.detail = f.detail
        row.remediation = f.remediation
        row.fix = f.fix
        row.mitre = f.mitre
        row.cis = f.cis
        row.system = f.system
        row.last_seen_at = now

    resolved: list[Any] = []
    for fp, row in existing.items():
        if fp not in seen and row.status == "open":
            row.status = "resolved"
            row.resolved_at = now
            resolved.append(row)
    await db.flush()
    return opened, resolved, baseline


async def open_score(db: Any, tenant_id: uuid.UUID, cluster: str | None = None) -> tuple[int, dict]:
    from daalu_automation.models import SecurityFinding

    q = select(SecurityFinding.severity).where(
        SecurityFinding.tenant_id == tenant_id, SecurityFinding.status == "open",
    )
    if cluster is not None:
        q = q.where(SecurityFinding.cluster == cluster)
    sev = [r[0] for r in (await db.execute(q)).all()]
    return checks.score(sev), checks.counts(sev)


def _finding_event(row: Any, *, tenant_id: uuid.UUID, kind: str, baseline: bool) -> EventEnvelope:
    return EventEnvelope(
        type=f"security.finding.{kind}",
        module="security",
        source="daalu-scanner",
        summary=row.title[:500],
        severity={"critical": "critical", "high": "warning"}.get(row.severity, "info"),
        tenant_id=str(tenant_id),
        payload={
            "finding_id": str(row.id), "check_id": row.check_id, "severity": row.severity,
            "cluster": row.cluster, "namespace": row.namespace, "name": row.name,
            "resource_kind": row.resource_kind, "system": row.system,
            "baseline": baseline, "mitre": list(row.mitre or []),
            "alert_id": str(row.alert_id) if row.alert_id else "",
        },
    )


async def scan_cluster(tenant_id: uuid.UUID, cluster: str = "") -> Any:
    """Run one scan end to end and return the ``SecurityScan`` row."""
    from daalu_automation.core.aiops import audit
    from daalu_automation.database import AsyncSessionLocal
    from daalu_automation.models import SecurityScan

    started = datetime.now(tz=timezone.utc)
    async with AsyncSessionLocal() as db:
        scan = SecurityScan(tenant_id=tenant_id, cluster=cluster, started_at=started, status="running")
        db.add(scan)
        await db.commit()
        await db.refresh(scan)
        scan_id = scan.id  # rollback expires the row; keep the id for the error path
        try:
            inv = await collect_inventory(tenant_id, cluster)
            inv.system_namespaces = await _tenant_system_namespaces(db, tenant_id)
            found = checks.run_checks(inv)
            opened, resolved, baseline = await apply_findings(
                db, tenant_id=tenant_id, cluster=cluster, found=found,
            )
            scan.score, scan.counts = await open_score(db, tenant_id, cluster)
            scan.opened, scan.resolved = len(opened), len(resolved)
            scan.status = "ok"
            scan.finished_at = datetime.now(tz=timezone.utc)
            await audit.record(
                db, tenant_id, "security.scan", actor="security-scanner",
                subject=cluster or "default",
                data={"scan_id": str(scan.id), "score": scan.score, "counts": scan.counts,
                      "opened": scan.opened, "resolved": scan.resolved, "baseline": baseline},
            )
            await db.commit()
        except Exception as e:  # noqa: BLE001
            await db.rollback()
            scan = await db.get(SecurityScan, scan_id)
            scan.status = "error"
            scan.error = str(e)[:2000]
            scan.finished_at = datetime.now(tz=timezone.utc)
            await db.commit()
            logger.warning("security.scan_failed", cluster=cluster, error=str(e))
            return scan

        events = [
            *(_finding_event(r, tenant_id=tenant_id, kind="opened", baseline=baseline) for r in opened),
            *(_finding_event(r, tenant_id=tenant_id, kind="resolved", baseline=baseline) for r in resolved),
        ]
        await db.refresh(scan)
    for ev in events:
        try:
            await publish(ev)
        except Exception as e:  # noqa: BLE001
            logger.warning("security.publish_failed", type=ev.type, error=str(e))
    logger.info(
        "security.scan_done", cluster=cluster, score=scan.score,
        opened=scan.opened, resolved=scan.resolved, baseline=baseline,
    )
    return scan


async def scan_targets(db: Any, tenant_id: uuid.UUID) -> list[str]:
    """Which clusters to scan for a tenant: each ``kubernetes`` integration by
    name, or the default connection ("") when it has none."""
    from daalu_automation.models import Integration

    names = [
        r[0]
        for r in (
            await db.execute(
                select(Integration.name).where(
                    Integration.tenant_id == tenant_id,
                    Integration.provider == "kubernetes",
                ).order_by(Integration.created_at)
            )
        ).all()
    ]
    return [n for n in names if n] or [""]


async def scan_tenant(tenant_id: uuid.UUID) -> list[Any]:
    from daalu_automation.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        targets = await scan_targets(db, tenant_id)
    return [await scan_cluster(tenant_id, c) for c in targets]

"""The security report: posture, detections, response, and proof.

:func:`build_report` gathers one window (default 7 days) from the tables the
module already writes; :func:`to_markdown` renders it for a human or an
auditor. Every number has a source:

* **Posture score** and counts: open findings now (``security_findings``);
  trend from ``security_scans``.
* **Time to detect (MTTD):** Falco's event time → the alert row.
* **Time to contain:** the alert → its ``isolate_pod`` action executing.
* **Audit chain:** ``audit.verify_chain`` over the tenant's log, so the
  report says whether the record it summarises has been tampered with.
"""

from __future__ import annotations

import statistics
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from daalu_automation.core.security_tools import SECURITY_WRITE_TOOLS
from daalu_automation.modules.security import checks

CONTAIN_TOOLS = frozenset({"isolate_pod", "scale_deployment"})


def _parse_ts(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _median(xs: list[float]) -> float | None:
    return round(statistics.median(xs), 1) if xs else None


def _fmt_s(v: float | None) -> str:
    if v is None:
        return "n/a"
    if v < 120:
        return f"{v:.0f} s"
    if v < 7200:
        return f"{v / 60:.1f} min"
    return f"{v / 3600:.1f} h"


async def build_report(db: Any, tenant_id: uuid.UUID, *, days: int = 7) -> dict[str, Any]:
    from daalu_automation.core.aiops import audit
    from daalu_automation.models import Alert, AlertAction, SecurityFinding, SecurityScan

    now = datetime.now(tz=timezone.utc)
    since = now - timedelta(days=days)

    findings = (
        await db.execute(select(SecurityFinding).where(SecurityFinding.tenant_id == tenant_id))
    ).scalars().all()
    open_rows = [f for f in findings if f.status == "open"]
    sev = [f.severity for f in open_rows]

    scans = (
        await db.execute(
            select(SecurityScan)
            .where(SecurityScan.tenant_id == tenant_id, SecurityScan.started_at >= since,
                   SecurityScan.status == "ok")
            .order_by(SecurityScan.started_at)
        )
    ).scalars().all()

    alerts = (
        await db.execute(
            select(Alert)
            .where(Alert.tenant_id == tenant_id, Alert.module == "security",
                   Alert.created_at >= since)
            .order_by(Alert.created_at.desc())
        )
    ).scalars().all()
    alert_ids = [a.id for a in alerts]
    actions = (
        (
            await db.execute(
                select(AlertAction).where(
                    AlertAction.tenant_id == tenant_id, AlertAction.alert_id.in_(alert_ids),
                    AlertAction.requires_approval.is_(True),
                )
            )
        ).scalars().all()
        if alert_ids else []
    )
    by_alert: dict[uuid.UUID, list[Any]] = {}
    for a in actions:
        by_alert.setdefault(a.alert_id, []).append(a)

    detect_s: list[float] = []
    contain_s: list[float] = []
    detections: list[dict[str, Any]] = []
    for al in alerts:
        md = al.metadata_json or {}
        created = _parse_ts(al.created_at)
        event_ts = _parse_ts(md.get("falco_time")) or _parse_ts(md.get("detected_at"))
        if created and event_ts and created >= event_ts:
            detect_s.append((created - event_ts).total_seconds())
        contained_at = None
        for act in by_alert.get(al.id, []):
            if act.tool_name in CONTAIN_TOOLS and act.executed_at and act.status.value == "executed":
                t = _parse_ts(act.executed_at)
                if contained_at is None or (t and t < contained_at):
                    contained_at = t
        if contained_at and created:
            contain_s.append(max(0.0, (contained_at - created).total_seconds()))
        detections.append({
            "id": str(al.id), "title": al.title, "severity": al.severity.value,
            "status": al.status.value, "created_at": created.isoformat() if created else "",
            "source": md.get("source", ""), "namespace": md.get("namespace", ""),
            "pod": md.get("pod", "") or md.get("name", ""),
            "mitre": md.get("mitre") or [],
            "contained_s": (contained_at - created).total_seconds() if contained_at and created else None,
            "occurrences": al.occurrence_count or 1,
        })

    response = [
        {
            "alert_id": str(a.alert_id), "tool": a.tool_name, "input": {
                k: v for k, v in (a.tool_input or {}).items() if k != "reason"
            },
            "reason": (a.tool_input or {}).get("reason", ""),
            "status": a.status.value, "policy_mode": a.policy_mode, "policy_rule": a.policy_rule,
            "auto": bool(a.auto_executed), "verified": a.verified_resolved,
            "executed_at": a.executed_at.isoformat() if a.executed_at else "",
        }
        for a in sorted(actions, key=lambda x: x.created_at)
        if a.tool_name in SECURITY_WRITE_TOOLS or a.tool_name in ("patch_resource", "scale_deployment", "delete_pod")
    ]

    try:
        chain = await audit.verify_chain(db, tenant_id)
    except Exception as e:  # noqa: BLE001
        chain = {"ok": None, "error": str(e)}

    open_sorted = sorted(
        open_rows, key=lambda f: (checks.SEVERITY_ORDER.get(f.severity, 9), f.check_id, f.namespace, f.name)
    )
    return {
        "generated_at": now.isoformat(),
        "window_days": days,
        "posture": {
            "score": checks.score(sev),
            "counts": checks.counts(sev),
            "open": len(open_rows),
            "accepted": sum(1 for f in findings if f.status == "accepted"),
            "resolved_in_window": sum(
                1 for f in findings if f.status == "resolved" and f.resolved_at and _parse_ts(f.resolved_at) >= since
            ),
            "trend": [
                {"at": s.started_at.isoformat(), "score": s.score, "cluster": s.cluster}
                for s in scans
            ],
            "last_scan_at": scans[-1].started_at.isoformat() if scans else "",
        },
        "top_risks": [
            {
                "id": str(f.id), "severity": f.severity, "check_id": f.check_id, "title": f.title,
                "mitre": f.mitre, "cis": f.cis, "has_fix": bool(f.fix), "cluster": f.cluster,
                "system": f.system,
            }
            for f in open_sorted[:25]
        ],
        "detections": detections,
        "metrics": {
            "detections": len(alerts),
            "mttd_s": _median(detect_s),
            "time_to_contain_s": _median(contain_s),
            "contained": len(contain_s),
            "actions": len(response),
            "auto_actions": sum(1 for r in response if r["auto"]),
        },
        "response": response,
        "audit_chain": chain,
    }


def to_markdown(r: dict[str, Any]) -> str:
    p, m = r["posture"], r["metrics"]
    c = p["counts"]
    lines = [
        f"# Security report — last {r['window_days']} days",
        "",
        f"Generated {r['generated_at'][:19].replace('T', ' ')} UTC by Daalu.",
        "",
        "## Summary",
        "",
        "| | |",
        "|---|---|",
        f"| Posture score | **{p['score']} / 100** (100 − 15·critical − 7·high − 3·medium − 1·low, open findings) |",
        f"| Open findings | {p['open']} (critical {c['critical']}, high {c['high']}, medium {c['medium']}, low {c['low']}) |",
        f"| Closed in window | {p['resolved_in_window']} · accepted risks {p['accepted']} |",
        f"| Detections | {m['detections']} · contained {m['contained']} |",
        f"| Median time to detect | {_fmt_s(m['mttd_s'])} |",
        f"| Median time to contain | {_fmt_s(m['time_to_contain_s'])} |",
        f"| Response actions | {m['actions']} ({m['auto_actions']} automatic under policy) |",
    ]
    chain = r.get("audit_chain") or {}
    ok = chain.get("ok")
    lines.append(
        "| Audit chain | "
        + ("intact ✔" if ok else ("**BROKEN** ✘" if ok is False else "not verified"))
        + (f" ({chain.get('checked')} events)" if chain.get("checked") is not None else "")
        + " |"
    )
    lines += ["", "## Top open risks", ""]
    if r["top_risks"]:
        lines += ["| Severity | Check | Finding | ATT&CK | Fix |", "|---|---|---|---|---|"]
        for f in r["top_risks"]:
            lines.append(
                f"| {f['severity']} | {f['check_id']} | {f['title']} | {', '.join(f['mitre'])} | "
                f"{'one click' if f['has_fix'] else 'manual'} |"
            )
    else:
        lines.append("No open findings.")
    lines += ["", "## Detections", ""]
    if r["detections"]:
        lines += ["| When (UTC) | Severity | Detection | Status | Contained in |", "|---|---|---|---|---|"]
        for d in r["detections"]:
            lines.append(
                f"| {d['created_at'][:19].replace('T', ' ')} | {d['severity']} | {d['title']} | "
                f"{d['status']} | {_fmt_s(d['contained_s'])} |"
            )
    else:
        lines.append("No detections in this window.")
    lines += ["", "## Response actions", ""]
    if r["response"]:
        lines += ["| Tool | Target | Decided by | Status | Verified |", "|---|---|---|---|---|"]
        for a in r["response"]:
            target = "/".join(str(a["input"].get(k)) for k in ("namespace", "pod", "name") if a["input"].get(k))
            who = f"policy `{a['policy_rule']}` (auto)" if a["auto"] else (a["policy_mode"] or "approval")
            ver = {True: "yes", False: "no", None: "—"}[a["verified"]]
            lines.append(f"| {a['tool']} | {target} | {who} | {a['status']} | {ver} |")
    else:
        lines.append("No response actions in this window.")
    lines += [
        "",
        "---",
        "Checks are CIS-Kubernetes-inspired and mapped to MITRE ATT&CK; this is not a "
        "compliance attestation. Every action above is in the tamper-evident audit log.",
    ]
    return "\n".join(lines) + "\n"

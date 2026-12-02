"""Propose a write on a security alert through the autonomy policy.

The alert-chat loop creates actions when the *model* calls a write tool. The
security playbook and the "Fix" button on a finding need the same thing
without a model in the loop: a deterministic proposal that still goes
through validation, ``policy.decide_for_tenant`` (deny / approve / auto),
the preview, the audit chain, and, when the policy says ``auto``, the same
execute-then-verify run a human approval starts.

So containment can't be talked out of by text in the attacker's logs, and
it can't skip the policy either.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class Proposal:
    action_id: uuid.UUID | None
    mode: str  # deny | approve | auto | invalid
    reason: str
    tool_call_id: str


async def propose_write(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    alert: Any,
    tool: str,
    tool_input: dict[str, Any],
    narration: str,
    reads: list[tuple[str, dict[str, Any]]] | None = None,
    actor: str = "security-playbook",
) -> Proposal:
    """Record an assistant turn on ``alert`` that runs ``reads`` (read-only,
    executed now) and proposes ``tool`` (a gated write). Returns what the
    policy decided. Caller need not commit; this commits."""
    from daalu_automation.api.routers import alert_chat
    from daalu_automation.core import kube_tools
    from daalu_automation.core.aiops import audit
    from daalu_automation.core.aiops import investigations as inv_mod
    from daalu_automation.core.aiops import policy as policy_mod
    from daalu_automation.models import ActionStatus, AlertAction, AlertChatMessage, ChatRole

    cluster = alert_chat._cluster_for_alert(alert)
    severity = alert.severity.value if alert.severity is not None else ""
    investigation = await inv_mod.ensure(db, tenant_id=tenant_id, alert_id=alert.id)

    tool_input, err = kube_tools.validate_write_input(tool, dict(tool_input))
    write_id = f"sec-{uuid.uuid4().hex[:12]}"
    read_calls = [
        {"id": f"sec-{uuid.uuid4().hex[:12]}", "name": n, "input": i} for n, i in (reads or [])
    ]
    calls = [*read_calls, {"id": write_id, "name": tool, "input": tool_input}]

    msg = AlertChatMessage(
        tenant_id=tenant_id, alert_id=alert.id, role=ChatRole.assistant,
        content=narration, tool_calls_json=calls,
    )
    db.add(msg)
    await db.flush()

    # Evidence first: read tools run now, before anything changes.
    for rc in read_calls:
        output = await kube_tools.execute_tool(
            rc["name"], rc["input"], tenant_id=tenant_id, cluster_name=cluster,
        )
        db.add(AlertAction(
            tenant_id=tenant_id, alert_id=alert.id, message_id=msg.id,
            tool_call_id=rc["id"], tool_name=rc["name"], tool_input=rc["input"],
            requires_approval=False, status=ActionStatus.executed,
            executed_at=datetime.now(tz=timezone.utc), result_output=output,
        ))
        db.add(AlertChatMessage(
            tenant_id=tenant_id, alert_id=alert.id, role=ChatRole.tool,
            content=output, tool_call_id=rc["id"],
        ))
        await audit.record(
            db, tenant_id, "tool.read", actor=actor, subject=str(alert.id),
            data={"tool": rc["name"], "input": rc["input"]},
        )

    if err:
        db.add(AlertChatMessage(
            tenant_id=tenant_id, alert_id=alert.id, role=ChatRole.tool,
            content=f"error: {err}", tool_call_id=write_id,
        ))
        await db.commit()
        return Proposal(None, "invalid", err, write_id)

    decision = await policy_mod.decide_for_tenant(
        db, tenant_id,
        policy_mod.write_request_for(tool, tool_input, cluster=cluster, severity=severity),
    )
    if decision.mode == "deny":
        db.add(AlertChatMessage(
            tenant_id=tenant_id, alert_id=alert.id, role=ChatRole.tool,
            content=f"error: denied by the autonomy policy ({decision.reason})",
            tool_call_id=write_id,
        ))
        await audit.record(
            db, tenant_id, "action.denied", actor=actor, subject=str(alert.id),
            data={"tool": tool, "input": tool_input, "decision": decision.as_dict()},
        )
        await db.commit()
        return Proposal(None, "deny", decision.reason, write_id)

    action = AlertAction(
        tenant_id=tenant_id, alert_id=alert.id, message_id=msg.id,
        tool_call_id=write_id, tool_name=tool, tool_input=tool_input,
        requires_approval=True, status=ActionStatus.pending,
        policy_mode=decision.mode, policy_rule=decision.rule_id,
        policy_reason=decision.reason, approvals_required=decision.approvers,
        approvals=[],
    )
    action.preview = await alert_chat._preview_write(
        tool, tool_input, tenant_id=tenant_id, cluster=cluster,
    )
    if decision.mode == "auto":
        action.status = ActionStatus.approved
        action.auto_executed = True
        action.approved_at = datetime.now(tz=timezone.utc)
        inv_mod.bump(investigation, "actions_auto")
    inv_mod.bump(investigation, "actions_proposed")
    db.add(action)
    await db.flush()
    await audit.record(
        db, tenant_id, "action.proposed", actor=actor, subject=str(alert.id),
        data={
            "action_id": str(action.id), "tool": tool, "input": tool_input,
            "policy_mode": action.policy_mode, "policy_rule": action.policy_rule,
            "approvals_required": action.approvals_required,
        },
    )
    await db.commit()
    if action.auto_executed:
        await alert_chat._start_auto_actions(
            db=db, tenant_id=tenant_id, alert=alert, action_ids=[action.id],
        )
    logger.info(
        "security.write_proposed", alert_id=str(alert.id), tool=tool, mode=decision.mode,
    )
    return Proposal(action.id, decision.mode, decision.reason, write_id)

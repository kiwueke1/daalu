"""Security response tools for the agent: contain, revoke, segment.

Registered into :data:`daalu_automation.core.kube_tools.TOOLS` the same way the
cloud and SoT tools are, so alert chat, the Assistant and MCP all see them, and
every write goes through approval and the autonomy policy like any other fix.

Containment keeps evidence: :func:`_isolate_pod` cuts a pod's network with a
NetworkPolicy and a label, it does not delete it. Enforcement is the CNI's job
(Cilium, Calico, k3s' controller); kindnet and flannel accept the policy and
enforce nothing, which the tool output says.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

QUARANTINE_LABEL = "daalu.io/quarantine"
DEFAULT_DENY_POLICY = "daalu-default-deny"


def quarantine_id(namespace: str, pod: str) -> str:
    """A label-safe id for one quarantined pod (label values max 63 chars)."""
    return hashlib.sha256(f"{namespace}/{pod}".encode()).hexdigest()[:12]


def quarantine_policy_name(pod: str) -> str:
    return f"daalu-quarantine-{pod}"[:63].rstrip("-.")


def quarantine_policy(namespace: str, pod: str) -> dict[str, Any]:
    """Deny all ingress and egress for the one pod carrying our label."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": quarantine_policy_name(pod),
            "namespace": namespace,
            "labels": {"app.kubernetes.io/managed-by": "daalu", "daalu.io/purpose": "quarantine"},
            "annotations": {"daalu.io/quarantined-pod": pod},
        },
        "spec": {
            "podSelector": {"matchLabels": {QUARANTINE_LABEL: quarantine_id(namespace, pod)}},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [],
            "egress": [],
        },
    }


def default_deny_policy(namespace: str) -> dict[str, Any]:
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": DEFAULT_DENY_POLICY,
            "namespace": namespace,
            "labels": {"app.kubernetes.io/managed-by": "daalu"},
        },
        "spec": {"podSelector": {}, "policyTypes": ["Ingress"], "ingress": []},
    }


async def _apis(tenant_id: uuid.UUID | None) -> tuple[Any, Any, Any]:
    from daalu_automation.core.kube_tools import _tenant_kube_or_default

    core, _apps, client = await _tenant_kube_or_default(tenant_id)
    return (
        core,
        client.NetworkingV1Api(api_client=core.api_client),
        client.RbacAuthorizationV1Api(api_client=core.api_client),
    )


def _status(exc: Exception) -> int | None:
    return getattr(exc, "status", None)


async def _upsert_network_policy(net: Any, namespace: str, body: dict[str, Any]) -> str:
    from daalu_automation.core.kube_tools import _run

    try:
        await _run(net.create_namespaced_network_policy, namespace=namespace, body=body)
        return "created"
    except Exception as e:  # noqa: BLE001
        if _status(e) != 409:
            raise
    await _run(
        net.replace_namespaced_network_policy,
        name=body["metadata"]["name"], namespace=namespace, body=body,
    )
    return "updated"


# ── handlers ────────────────────────────────────────────────────────────────


async def _isolate_pod(
    *, namespace: str, pod: str, _tenant_id: uuid.UUID | None = None
) -> str:
    from daalu_automation.core.kube_tools import _run

    core, net, _rbac = await _apis(_tenant_id)
    qid = quarantine_id(namespace, pod)
    await _run(
        core.patch_namespaced_pod, name=pod, namespace=namespace,
        body={"metadata": {"labels": {QUARANTINE_LABEL: qid}}},
    )
    verb = await _upsert_network_policy(net, namespace, quarantine_policy(namespace, pod))
    return (
        f"isolated pod {namespace}/{pod}: labelled {QUARANTINE_LABEL}={qid} and {verb} "
        f"NetworkPolicy {quarantine_policy_name(pod)} (deny all ingress + egress). The pod "
        "keeps running so its memory, files and logs stay available for forensics. "
        "Enforcement depends on the cluster's CNI (Cilium/Calico enforce it; kindnet/flannel do not). "
        "Undo with release_pod_isolation."
    )


async def _release_pod_isolation(
    *, namespace: str, pod: str, _tenant_id: uuid.UUID | None = None
) -> str:
    from daalu_automation.core.kube_tools import _run

    core, net, _rbac = await _apis(_tenant_id)
    notes: list[str] = []
    try:
        await _run(
            net.delete_namespaced_network_policy,
            name=quarantine_policy_name(pod), namespace=namespace,
        )
        notes.append(f"deleted NetworkPolicy {quarantine_policy_name(pod)}")
    except Exception as e:  # noqa: BLE001
        if _status(e) != 404:
            raise
        notes.append("no quarantine NetworkPolicy found")
    try:
        await _run(
            core.patch_namespaced_pod, name=pod, namespace=namespace,
            body={"metadata": {"labels": {QUARANTINE_LABEL: None}}},
        )
        notes.append(f"removed label {QUARANTINE_LABEL}")
    except Exception as e:  # noqa: BLE001
        if _status(e) != 404:
            raise
        notes.append("pod no longer exists")
    return f"released {namespace}/{pod}: " + "; ".join(notes)


async def _revoke_cluster_role_binding(
    *, name: str, _tenant_id: uuid.UUID | None = None
) -> str:
    from daalu_automation.core.kube_tools import _run

    if name.startswith("system:"):
        return f"error: refusing to delete built-in ClusterRoleBinding {name!r}"
    core, _net, rbac = await _apis(_tenant_id)
    obj = await _run(rbac.read_cluster_role_binding, name=name)
    backup = core.api_client.sanitize_for_serialization(obj)
    for k in ("resourceVersion", "uid", "creationTimestamp", "managedFields"):
        (backup.get("metadata") or {}).pop(k, None)
    await _run(rbac.delete_cluster_role_binding, name=name)
    return (
        f"deleted ClusterRoleBinding {name}. Backup (re-apply with kubectl apply -f to undo):\n"
        + json.dumps(backup, indent=2, sort_keys=True)
    )


async def _apply_default_deny(
    *, namespace: str, _tenant_id: uuid.UUID | None = None
) -> str:
    _core, net, _rbac = await _apis(_tenant_id)
    verb = await _upsert_network_policy(net, namespace, default_deny_policy(namespace))
    return (
        f"{verb} NetworkPolicy {namespace}/{DEFAULT_DENY_POLICY}: pods in {namespace} now "
        "accept no ingress except what another NetworkPolicy allows. Watch for clients "
        "that time out; undo with kubectl delete networkpolicy "
        f"{DEFAULT_DENY_POLICY} -n {namespace}."
    )


def _peer_text(peers: list[dict[str, Any]] | None) -> str:
    if not peers:
        return "nobody"
    out = []
    for p in peers:
        bits = []
        if "podSelector" in p:
            bits.append(f"pods {_selector_text(p['podSelector'])}")
        if "namespaceSelector" in p:
            bits.append(f"namespaces {_selector_text(p['namespaceSelector'])}")
        if "ipBlock" in p:
            bits.append(f"ip {p['ipBlock'].get('cidr', '?')}")
        out.append(" in ".join(bits) or "anyone")
    return ", ".join(out)


def _selector_text(sel: dict[str, Any] | None) -> str:
    labels = (sel or {}).get("matchLabels") or {}
    exprs = (sel or {}).get("matchExpressions") or []
    if not labels and not exprs:
        return "(all)"
    parts = [f"{k}={v}" for k, v in sorted(labels.items())]
    parts += [f"{e.get('key')} {e.get('operator')} {e.get('values', [])}" for e in exprs]
    return "{" + ", ".join(parts) + "}"


def describe_network_policy(np: dict[str, Any]) -> str:
    """One paragraph per policy: what it selects and what it lets through.
    Pure (camelCase dict in), so it is unit-testable."""
    md, spec = np.get("metadata") or {}, np.get("spec") or {}
    types = spec.get("policyTypes") or ["Ingress"]
    lines = [
        f"{md.get('namespace', '')}/{md.get('name', '')} (created {md.get('creationTimestamp', '?')})"
        f" selects pods {_selector_text(spec.get('podSelector'))}; types {','.join(types)}"
    ]
    if "Ingress" in types:
        rules = spec.get("ingress") or []
        if not rules:
            lines.append("  ingress: DENY ALL (no rule allows anything in)")
        for r in rules:
            ports = ",".join(str(p.get("port", "*")) for p in r.get("ports") or []) or "all ports"
            lines.append(f"  ingress allowed from {_peer_text(r.get('from')) if r.get('from') else 'anyone'} on {ports}")
    if "Egress" in types:
        rules = spec.get("egress") or []
        if not rules:
            lines.append("  egress: DENY ALL (no rule allows anything out, including DNS)")
        for r in rules:
            ports = ",".join(str(p.get("port", "*")) for p in r.get("ports") or []) or "all ports"
            lines.append(f"  egress allowed to {_peer_text(r.get('to')) if r.get('to') else 'anyone'} on {ports}")
    managed = (md.get("labels") or {}).get("app.kubernetes.io/managed-by")
    if managed:
        lines.append(f"  managed by: {managed}")
    return "\n".join(lines)


async def _list_network_policies(
    *, namespace: str | None = None, _tenant_id: uuid.UUID | None = None
) -> str:
    from daalu_automation.core.kube_tools import _run

    core, net, _rbac = await _apis(_tenant_id)
    if namespace:
        res = await _run(net.list_namespaced_network_policy, namespace=namespace)
    else:
        res = await _run(net.list_network_policy_for_all_namespaces)
    items = [core.api_client.sanitize_for_serialization(i) for i in res.items or []]
    if not items:
        scope = f"namespace {namespace}" if namespace else "the cluster"
        return f"no NetworkPolicies in {scope}: every pod accepts traffic from every pod"
    items.sort(key=lambda i: (i.get("metadata") or {}).get("creationTimestamp", ""), reverse=True)
    return "NetworkPolicies, newest first:\n" + "\n".join(describe_network_policy(i) for i in items[:50])


async def _delete_network_policy(
    *, namespace: str, name: str, _tenant_id: uuid.UUID | None = None
) -> str:
    from daalu_automation.core.kube_tools import _run

    if name.startswith("daalu-quarantine-"):
        return (
            f"error: {name} is a quarantine policy from isolate_pod; use release_pod_isolation "
            "so the pod's quarantine label is removed too"
        )
    core, net, _rbac = await _apis(_tenant_id)
    obj = await _run(net.read_namespaced_network_policy, name=name, namespace=namespace)
    backup = core.api_client.sanitize_for_serialization(obj)
    for k in ("resourceVersion", "uid", "creationTimestamp", "managedFields", "generation"):
        (backup.get("metadata") or {}).pop(k, None)
    await _run(net.delete_namespaced_network_policy, name=name, namespace=namespace)
    return (
        f"deleted NetworkPolicy {namespace}/{name}; traffic it blocked flows again. "
        "Backup (re-apply with kubectl apply -f to undo):\n"
        + json.dumps(backup, indent=2, sort_keys=True)
    )


async def _list_security_findings(
    *,
    namespace: str | None = None,
    severity: str | None = None,
    limit: int = 30,
    _tenant_id: uuid.UUID | None = None,
) -> str:
    from sqlalchemy import select

    from daalu_automation.config import DEFAULT_TENANT_ID
    from daalu_automation.database import AsyncSessionLocal
    from daalu_automation.models import SecurityFinding

    q = select(SecurityFinding).where(
        SecurityFinding.tenant_id == (_tenant_id or DEFAULT_TENANT_ID),
        SecurityFinding.status == "open",
    )
    if namespace:
        q = q.where(SecurityFinding.namespace == namespace)
    if severity:
        q = q.where(SecurityFinding.severity == severity)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(q.limit(max(1, min(limit, 100))))).scalars().all()
    if not rows:
        return "no open security findings match"
    return "\n".join(
        f"[{r.severity}] {r.check_id}: {r.title} — ATT&CK {','.join(r.mitre or [])}"
        + (f" — fix: {r.fix.get('tool')}" if r.fix else "")
        for r in rows
    )


def tool_specs() -> dict[str, dict[str, Any]]:
    ns_pod = {
        "type": "object",
        "properties": {
            "namespace": {"type": "string"},
            "pod": {"type": "string", "description": "The pod name (not the Deployment)."},
        },
        "required": ["namespace", "pod"],
    }
    return {
        "isolate_pod": {
            "description": (
                "Contain a compromised pod: cut all its network traffic (ingress and egress) "
                "with a NetworkPolicy, keeping it running for forensics. Use for a security "
                "detection on a pod (shell in container, miner, sensitive file read) BEFORE "
                "anything destructive. Reversible with release_pod_isolation."
            ),
            "input_schema": ns_pod,
            "handler": _isolate_pod,
            "requires_approval": True,
        },
        "release_pod_isolation": {
            "description": "Undo isolate_pod: delete the quarantine NetworkPolicy and label.",
            "input_schema": ns_pod,
            "handler": _release_pod_isolation,
            "requires_approval": True,
        },
        "revoke_cluster_role_binding": {
            "description": (
                "Delete a ClusterRoleBinding (e.g. one granting cluster-admin to a service "
                "account an attacker added). The result contains a backup to undo it. "
                "Refuses system: bindings."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            "handler": _revoke_cluster_role_binding,
            "requires_approval": True,
        },
        "apply_default_deny": {
            "description": (
                "Apply a default-deny ingress NetworkPolicy to a namespace, closing lateral "
                "movement into it. Can cut traffic that no other policy allows: check first."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"namespace": {"type": "string"}},
                "required": ["namespace"],
            },
            "handler": _apply_default_deny,
            "requires_approval": True,
        },
        "list_network_policies": {
            "description": (
                "List NetworkPolicies (newest first) with what each selects and what it "
                "allows or denies, in plain words. Use it when connections TIME OUT between "
                "healthy pods (a deny policy drops packets silently), and after any "
                "security hardening change."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"namespace": {"type": "string", "description": "Omit for all namespaces."}},
            },
            "handler": _list_network_policies,
        },
        "delete_network_policy": {
            "description": (
                "Delete one NetworkPolicy (e.g. a deny policy that cut a service off from its "
                "database). The result contains a backup to re-apply. Refuses Daalu's "
                "quarantine policies (use release_pod_isolation)."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"namespace": {"type": "string"}, "name": {"type": "string"}},
                "required": ["namespace", "name"],
            },
            "handler": _delete_network_policy,
            "requires_approval": True,
        },
        "list_security_findings": {
            "description": (
                "List open security posture findings (exposed services, privileged pods, "
                "cluster-admin bindings, missing NetworkPolicies…) with their ATT&CK "
                "technique and fix. Use it to explain how an attacker got in."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string"},
                    "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                    "limit": {"type": "integer", "default": 30},
                },
            },
            "handler": _list_security_findings,
        },
    }


SECURITY_WRITE_TOOLS = frozenset(
    name for name, raw in tool_specs().items() if raw.get("requires_approval")
)

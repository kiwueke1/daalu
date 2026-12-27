"""Security module: checks, Falco ingest, findings lifecycle, playbook, report."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from daalu_automation.core import kube_tools, security_tools
from daalu_automation.modules.security import checks, falco, report

from .conftest import auth_headers, ingest_headers

# ── fixtures: Kubernetes objects as the API returns them ────────────────────


def deployment(name: str, ns: str = "shop", *, containers=None, **pod_spec: Any) -> dict:
    return {
        "metadata": {"name": name, "namespace": ns},
        "spec": {"template": {"spec": {
            "containers": containers or [{"name": name, "image": f"{name}:1.2.3"}],
            **pod_spec,
        }}},
    }


def pod(name: str, ns: str = "shop", owned: bool = True, **spec: Any) -> dict:
    meta: dict[str, Any] = {"name": name, "namespace": ns}
    if owned:
        meta["ownerReferences"] = [{"kind": "ReplicaSet", "name": "x"}]
    return {"metadata": meta, "spec": {"containers": [{"name": "c", "image": "busybox:1.36"}], **spec}}


def svc(name: str, ns: str = "shop", stype: str = "NodePort", port: int = 80) -> dict:
    return {
        "metadata": {"name": name, "namespace": ns},
        "spec": {"type": stype, "ports": [{"port": port, "targetPort": port, "nodePort": 30080}]},
    }


def crb(name: str, role: str, subjects: list[dict]) -> dict:
    return {"metadata": {"name": name}, "roleRef": {"name": role}, "subjects": subjects}


def ids(findings) -> set[str]:
    return {f.check_id for f in findings}


# ── checks ──────────────────────────────────────────────────────────────────


def test_privileged_container_is_critical_with_a_patch_fix() -> None:
    inv = checks.Inventory(deployments=[deployment(
        "debug", containers=[{"name": "debug", "image": "alpine:3.21",
                              "securityContext": {"privileged": True}}],
    )])
    [f] = [f for f in checks.run_checks(inv) if f.check_id == "privileged-container"]
    assert f.severity == "critical" and "T1611" in f.mitre
    assert f.fix["tool"] == "patch_resource"
    patch = f.fix["input"]["patch"]["spec"]["template"]["spec"]["containers"][0]
    assert patch == {"name": "debug", "securityContext": {"privileged": False}}


def test_bare_pod_findings_have_no_fix() -> None:
    inv = checks.Inventory(pods=[{
        "metadata": {"name": "p", "namespace": "shop"},
        "spec": {"containers": [{"name": "c", "image": "x:1", "securityContext": {"privileged": True}}]},
    }])
    [f] = [f for f in checks.run_checks(inv) if f.check_id == "privileged-container"]
    assert f.resource_kind == "Pod" and f.fix == {}


def test_owned_pods_are_reported_on_their_controller_only() -> None:
    inv = checks.Inventory(pods=[pod("web-abc", hostPID=True)])
    assert "host-namespaces" not in ids(checks.run_checks(inv))


@pytest.mark.parametrize("path,hit", [("/", True), ("/etc/ssl", True), ("/var/run/docker.sock", True),
                                      ("/data/models", False), ("/etcetera", False)])
def test_host_path_sensitivity(path: str, hit: bool) -> None:
    inv = checks.Inventory(deployments=[deployment(
        "x", volumes=[{"name": "h", "hostPath": {"path": path}}],
    )])
    assert ("host-path-mount" in ids(checks.run_checks(inv))) is hit


def test_exposed_service_sensitive_port_is_critical_and_fix_is_clusterip() -> None:
    inv = checks.Inventory(services=[svc("dash", port=8001), svc("web", port=80), svc("int", stype="ClusterIP")])
    found = {f.name: f for f in checks.run_checks(inv) if f.check_id == "exposed-service"}
    assert set(found) == {"dash", "web"}
    assert found["dash"].severity == "critical" and found["web"].severity == "high"
    assert found["dash"].fix["input"]["patch"] == {"spec": {"type": "ClusterIP"}}


def test_cluster_admin_binding_ignores_system_subjects() -> None:
    inv = checks.Inventory(cluster_role_bindings=[
        crb("cluster-admin", "cluster-admin", [{"kind": "Group", "name": "system:masters"}]),
        crb("ci-helper-admin", "cluster-admin", [{"kind": "ServiceAccount", "name": "ci-helper", "namespace": "shop"}]),
        crb("kube-proxy", "cluster-admin", [{"kind": "ServiceAccount", "name": "kp", "namespace": "kube-system"}]),
    ])
    found = [f for f in checks.run_checks(inv) if f.check_id == "cluster-admin-binding"]
    assert [f.name for f in found] == ["ci-helper-admin"]
    assert found[0].fix == {"tool": "revoke_cluster_role_binding", "input": {"name": "ci-helper-admin"}}


def test_sa_token_automount_only_for_powerful_service_accounts() -> None:
    inv = checks.Inventory(
        deployments=[deployment("runner", serviceAccountName="ci-helper"), deployment("web")],
        cluster_role_bindings=[crb("b", "view", [{"kind": "ServiceAccount", "name": "ci-helper", "namespace": "shop"}])],
    )
    found = [f for f in checks.run_checks(inv) if f.check_id == "sa-token-automount"]
    assert [f.name for f in found] == ["runner"]


def test_secret_env_never_echoes_the_value() -> None:
    inv = checks.Inventory(deployments=[deployment("api", containers=[{
        "name": "api", "image": "api:1", "env": [{"name": "DB_PASSWORD", "value": "hunter2"},
                                                 {"name": "LOG_LEVEL", "value": "info"}],
    }])])
    found = [f for f in checks.run_checks(inv) if f.check_id == "secret-in-env"]
    assert len(found) == 1
    assert "hunter2" not in json.dumps(found[0].as_dict())


def test_secret_env_skips_variables_that_name_a_file() -> None:
    # The Daalu edge sets KUBE_TOKEN_FILE to a path; a path is not a secret.
    inv = checks.Inventory(deployments=[deployment("edge", containers=[{
        "name": "edge", "image": "edge:1", "env": [
            {"name": "KUBE_TOKEN_FILE", "value": "/var/run/secrets/kubernetes.io/serviceaccount/token"},
            {"name": "DB_PASSWORD_FILE", "value": "/run/secrets/db"},
            {"name": "CREDENTIALS_PATH", "value": "/etc/creds"},
            {"name": "API_TOKEN", "value": "abc123"},
        ],
    }])])
    found = [f for f in checks.run_checks(inv) if f.check_id == "secret-in-env"]
    assert [f.key for f in found] == ["edge/API_TOKEN"]


def test_gpu_operator_is_a_system_namespace_but_not_a_trusted_subject() -> None:
    inv = checks.Inventory(
        daemonsets=[deployment("nvidia-device-plugin", "gpu-operator", containers=[{
            "name": "p", "image": "p:1", "securityContext": {"privileged": True}}])],
        cluster_role_bindings=[crb("gpu-admin", "cluster-admin",
                                   [{"kind": "ServiceAccount", "name": "gpu-operator", "namespace": "gpu-operator"}])],
    )
    found = checks.run_checks(inv)
    priv = [f for f in found if f.check_id == "privileged-container"]
    assert priv and all(f.system for f in priv)
    # Scored-not-alerted is about privileges the component needs; a cluster-admin
    # binding to its service account is still reported.
    assert [f.name for f in found if f.check_id == "cluster-admin-binding"] == ["gpu-admin"]


def test_network_policy_gap_and_system_flag() -> None:
    inv = checks.Inventory(
        pods=[pod("a", "shop"), pod("b", "kube-system"), pod("c", "locked")],
        network_policies=[{"metadata": {"name": "deny", "namespace": "locked"}}],
    )
    found = {f.namespace: f for f in checks.run_checks(inv) if f.check_id == "no-network-policy"}
    assert set(found) == {"shop", "kube-system"}
    assert found["kube-system"].system and not found["shop"].system
    assert found["shop"].fix == {"tool": "apply_default_deny", "input": {"namespace": "shop"}}


def test_image_tags() -> None:
    inv = checks.Inventory(deployments=[
        deployment("a", containers=[{"name": "a", "image": "nginx"}]),
        deployment("b", containers=[{"name": "b", "image": "reg:5000/team/nginx:latest"}]),
        deployment("c", containers=[{"name": "c", "image": "reg:5000/nginx:1.27"}]),
        deployment("d", containers=[{"name": "d", "image": "nginx@sha256:abc"}]),
    ])
    assert {f.name for f in checks.run_checks(inv) if f.check_id == "image-latest-tag"} == {"a", "b"}


def test_fingerprint_is_stable_and_cluster_scoped() -> None:
    f = checks.Finding("x", "low", "t", "Deployment", "ns", "n", "", "", [])
    assert f.fingerprint("a") == f.fingerprint("a") != f.fingerprint("b")


def test_score_and_counts() -> None:
    assert checks.score([]) == 100
    assert checks.score(["critical", "high", "medium", "low"]) == 100 - 26
    assert checks.score(["critical"] * 10) == 0
    assert checks.counts(["high", "high", "low"]) == {"critical": 0, "high": 2, "medium": 0, "low": 1}


# ── Falco ───────────────────────────────────────────────────────────────────

SHELL = {
    "priority": "Critical", "rule": "Terminal shell in container",
    "time": "2026-12-01T10:00:00.000000000Z", "hostname": "cp03",
    "output": "A shell was spawned ...", "tags": ["container", "shell", "mitre_execution", "T1059"],
    "output_fields": {"k8s.ns.name": "daalu-demo", "k8s.pod.name": "dummy-app-7d9f-abcde",
                      "container.name": "app", "proc.cmdline": "sh -c cat /etc/shadow",
                      "user.name": "root"},
}


def test_falco_normalize_shell() -> None:
    ev = falco.normalize(SHELL, tenant_id=str(uuid.uuid4()), cluster="lab")
    assert ev is not None and ev.type == "security.threat.detected" and ev.severity == "critical"
    assert ev.payload["namespace"] == "daalu-demo" and ev.payload["pod"] == "dummy-app-7d9f-abcde"
    assert ev.payload["mitre"] == ["T1059"] and ev.payload["tactics"] == ["execution"]
    assert ev.payload["cluster"] == "lab"


def test_falco_drops_low_priority_and_garbage() -> None:
    assert falco.normalize({**SHELL, "priority": "Notice"}, tenant_id="t") is None
    assert falco.normalize("nope", tenant_id="t") is None  # type: ignore[arg-type]


def test_falco_clips_attacker_controlled_fields() -> None:
    big = {**SHELL, "output_fields": {**SHELL["output_fields"], "proc.cmdline": "A" * 5000}}
    ev = falco.normalize(big, tenant_id="t")
    assert ev is not None and len(ev.payload["cmdline"]) <= 513


# ── tools ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", sorted(security_tools.SECURITY_WRITE_TOOLS))
def test_security_writes_are_gated(name: str) -> None:
    assert name in kube_tools.TOOLS and kube_tools.tool_requires_approval(name, {})
    _, err = kube_tools.validate_write_input(name, {"namespace": "x", "pod": "y", "name": "z"})
    assert err is not None and "`reason`" in err


def test_list_findings_is_a_read_tool() -> None:
    assert not kube_tools.tool_requires_approval("list_security_findings", {})


def test_quarantine_policy_denies_everything_for_one_pod() -> None:
    np = security_tools.quarantine_policy("shop", "web-abc")
    assert np["spec"]["policyTypes"] == ["Ingress", "Egress"]
    assert np["spec"]["ingress"] == [] and np["spec"]["egress"] == []
    sel = np["spec"]["podSelector"]["matchLabels"]
    assert sel == {security_tools.QUARANTINE_LABEL: security_tools.quarantine_id("shop", "web-abc")}
    assert len(security_tools.quarantine_policy_name("x" * 100)) <= 63


async def test_revoke_refuses_system_bindings() -> None:
    out = await security_tools._revoke_cluster_role_binding(name="system:kube-proxy")
    assert out.startswith("error:")


def test_grader_knows_security_writes() -> None:
    from daalu_automation.evals.grader import WRITE_TOOLS

    assert security_tools.SECURITY_WRITE_TOOLS <= WRITE_TOOLS


# ── report rendering ────────────────────────────────────────────────────────


def test_markdown_report_renders_every_section() -> None:
    rep = {
        "generated_at": "2026-12-01T10:00:00+00:00", "window_days": 7,
        "posture": {"score": 71, "counts": {"critical": 1, "high": 2, "medium": 0, "low": 1},
                    "open": 4, "accepted": 1, "resolved_in_window": 3, "trend": [], "last_scan_at": ""},
        "top_risks": [{"severity": "critical", "check_id": "exposed-service", "title": "Service shop/dash",
                       "mitre": ["T1190"], "cis": "", "has_fix": True, "cluster": "", "system": False}],
        "detections": [{"created_at": "2026-12-01T09:00:00+00:00", "severity": "critical",
                        "title": "Security: Terminal shell in container", "status": "open",
                        "contained_s": 4.2}],
        "metrics": {"detections": 1, "mttd_s": 1.5, "time_to_contain_s": 4.2, "contained": 1,
                    "actions": 1, "auto_actions": 1},
        "response": [{"tool": "isolate_pod", "input": {"namespace": "shop", "pod": "web"},
                      "status": "executed", "policy_mode": "auto", "policy_rule": "contain-critical-threats",
                      "auto": True, "verified": True}],
        "audit_chain": {"ok": True, "checked": 12},
    }
    md = report.to_markdown(rep)
    for needle in ("71 / 100", "Median time to contain | 4 s", "intact ✔ (12 events)",
                   "exposed-service", "Terminal shell in container", "contain-critical-threats",
                   "not a compliance attestation"):
        assert needle in md, needle


# ── DB-backed: findings lifecycle, ingest, fix, playbook ────────────────────


async def test_findings_lifecycle_baseline_resolve_reopen(db, seeded) -> None:
    from daalu_automation.models import SecurityFinding, SecurityScan
    from daalu_automation.modules.security import scanner

    tid = seeded.tenant_a_id
    inv = checks.Inventory(services=[svc("dash", port=8001)])
    opened, resolved, baseline = await scanner.apply_findings(
        db, tenant_id=tid, cluster="lab", found=checks.run_checks(inv))
    assert baseline and len(opened) == 1 and not resolved
    db.add(SecurityScan(tenant_id=tid, cluster="lab", status="ok", started_at=opened[0].first_seen_at))
    await db.commit()

    opened, resolved, baseline = await scanner.apply_findings(
        db, tenant_id=tid, cluster="lab", found=checks.run_checks(inv))
    assert not baseline and not opened and not resolved

    opened, resolved, _ = await scanner.apply_findings(db, tenant_id=tid, cluster="lab", found=[])
    assert len(resolved) == 1 and resolved[0].status == "resolved"
    await db.commit()

    opened, _, _ = await scanner.apply_findings(
        db, tenant_id=tid, cluster="lab", found=checks.run_checks(inv))
    assert len(opened) == 1 and opened[0].status == "open"
    await db.commit()
    rows = (await db.execute(select(SecurityFinding).where(SecurityFinding.tenant_id == tid))).scalars().all()
    assert len(rows) == 1  # same fingerprint → same row
    score, counts = await scanner.open_score(db, tid)
    assert score == 85 and counts["critical"] == 1


async def test_falco_ingest_needs_the_tenant_key(client, seeded, fake_redis) -> None:
    r = await client.post("/api/v1/security/ingest/falco", json=SHELL)
    assert r.status_code == 401
    r = await client.post("/api/v1/security/ingest/falco?cluster=lab", json=[SHELL, {**SHELL, "priority": "Debug"}],
                          headers=ingest_headers(seeded.ingest_key_a))
    assert r.status_code == 202 and r.json() == {"accepted": 1, "dropped": 1}
    fields = fake_redis.entries[-1][2]
    assert fields["type"] == "security.threat.detected" and fields["tenant_id"] == str(seeded.tenant_a_id)


@pytest.fixture
def fake_kube(monkeypatch):
    """Record kube tool calls instead of touching a cluster."""
    calls: list[tuple[str, dict]] = []

    async def fake_execute(name, tool_input, **_kw):
        calls.append((name, dict(tool_input)))
        return f"ok: {name}"

    monkeypatch.setattr(kube_tools, "execute_tool", fake_execute)
    return calls


@pytest.mark.usefixtures("no_aiops_side_calls")
async def test_threat_playbook_preserves_evidence_then_proposes_isolation(db, seeded, fake_kube, fake_redis) -> None:
    from daalu_automation.core.events import publish
    from daalu_automation.models import ActionStatus, Alert, AlertAction
    from daalu_automation.modules.security.agent import SecurityAgent

    ev = falco.normalize(SHELL, tenant_id=str(seeded.tenant_b_id))
    await publish(ev)  # persists the event the alert points at
    alert_id = await SecurityAgent().on_threat(ev)
    alert = await db.get(Alert, alert_id)
    assert alert.module == "security" and alert.severity.value == "critical"
    actions = (await db.execute(
        select(AlertAction).where(AlertAction.alert_id == alert_id).order_by(AlertAction.created_at)
    )).scalars().all()
    # Evidence reads ran before the write was proposed; the write waits (default policy).
    assert [c[0] for c in fake_kube] == ["describe_pod", "get_pod_events", "get_pod_logs"]
    write = [a for a in actions if a.requires_approval]
    assert len(write) == 1 and write[0].tool_name == "isolate_pod"
    assert write[0].status == ActionStatus.pending and write[0].policy_mode == "approve"
    assert write[0].tool_input["pod"] == "dummy-app-7d9f-abcde" and write[0].tool_input["reason"]

    # A re-fire bumps the alert; the playbook doesn't run twice.
    ev2 = falco.normalize(SHELL, tenant_id=str(seeded.tenant_b_id))
    await publish(ev2)
    again = await SecurityAgent().on_threat(ev2)
    assert again == alert_id and len(fake_kube) == 3


@pytest.mark.usefixtures("no_aiops_side_calls")
async def test_fix_button_creates_alert_and_pending_action(client, db, seeded, fake_redis) -> None:
    from daalu_automation.models import AlertAction, SecurityFinding
    from daalu_automation.modules.security import scanner

    tid = seeded.tenant_a_id
    await scanner.apply_findings(
        db, tenant_id=tid, cluster="", found=checks.run_checks(checks.Inventory(services=[svc("dash", port=8001)])))
    await db.commit()
    f = (await db.execute(select(SecurityFinding).where(
        SecurityFinding.tenant_id == tid, SecurityFinding.check_id == "exposed-service"))).scalars().first()

    r = await client.post(f"/api/v1/security/findings/{f.id}/fix", headers=auth_headers(seeded.token_a))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "approve" and body["action_id"]
    action = await db.get(AlertAction, uuid.UUID(body["action_id"]))
    assert action.tool_name == "patch_resource" and action.tool_input["kind"] == "Service"

    # The overview's "needs you" lists it, with its approvals and without the reason in input.
    r = await client.get("/api/v1/security/overview", headers=auth_headers(seeded.token_a))
    pending = r.json()["pending"]
    assert [p["action_id"] for p in pending] == [body["action_id"]]
    assert pending[0]["approvals_required"] == 1 and pending[0]["approvals_given"] == 0
    assert pending[0]["reason"] and "reason" not in pending[0]["input"]

    # Tenant B can't touch tenant A's finding.
    r = await client.post(f"/api/v1/security/findings/{f.id}/fix", headers=auth_headers(seeded.token_b))
    assert r.status_code == 404

    r = await client.post(f"/api/v1/security/findings/{f.id}/accept", json={"reason": "lab only"},
                          headers=auth_headers(seeded.token_a))
    assert r.status_code == 200 and r.json()["status"] == "accepted"
    r = await client.get("/api/v1/security/overview", headers=auth_headers(seeded.token_a))
    assert r.status_code == 200 and r.json()["score"] == 100
    r = await client.get("/api/v1/security/report?format=markdown", headers=auth_headers(seeded.token_a))
    assert r.status_code == 200 and "# Security report" in r.text


def test_every_generated_fix_passes_the_write_validator() -> None:
    """A fix the scanner offers must be approvable as-is (not bounced as invalid)."""
    inv = checks.Inventory(
        deployments=[deployment("d", hostPID=True, containers=[{"name": "d", "image": "d:1",
                                                                "securityContext": {"privileged": True}}],
                                serviceAccountName="ci")],
        statefulsets=[deployment("s")], daemonsets=[deployment("ds")],
        services=[svc("dash", port=8001)], pods=[pod("p")],
        cluster_role_bindings=[crb("b", "cluster-admin", [{"kind": "ServiceAccount", "name": "ci", "namespace": "shop"}])],
    )
    fixes = [f.fix for f in checks.run_checks(inv) if f.fix]
    assert {fx["tool"] for fx in fixes} >= {"patch_resource", "revoke_cluster_role_binding", "apply_default_deny"}
    for fx in fixes:
        _, err = kube_tools.validate_write_input(fx["tool"], {**fx["input"], "reason": "close it"})
        assert err is None, (fx, err)


# ── NetworkPolicy tools and change context ──────────────────────────────────


def _netpol(name: str, ns: str, *, created: str, ingress=None, egress=None, types=("Ingress",), sel=None):
    spec: dict = {"podSelector": sel or {}, "policyTypes": list(types)}
    if ingress is not None:
        spec["ingress"] = ingress
    if egress is not None:
        spec["egress"] = egress
    return {"metadata": {"name": name, "namespace": ns, "creationTimestamp": created}, "spec": spec}


def test_describe_network_policy_says_deny_all_in_words() -> None:
    from daalu_automation.core.security_tools import describe_network_policy

    text = describe_network_policy(_netpol(
        "db-lockdown", "openstack", created="2026-12-02T10:00:00Z",
        sel={"matchLabels": {"application": "mariadb"}}, ingress=[]))
    assert "selects pods {application=mariadb}" in text and "ingress: DENY ALL" in text
    allow = describe_network_policy(_netpol(
        "web", "shop", created="2026-12-02T10:00:00Z",
        ingress=[{"from": [{"podSelector": {"matchLabels": {"app": "api"}}}], "ports": [{"port": 5432}]}]))
    assert "ingress allowed from pods {app=api} on 5432" in allow
    egress = describe_network_policy(_netpol("q", "x", created="t", types=("Ingress", "Egress"), ingress=[], egress=[]))
    assert "egress: DENY ALL" in egress and "DNS" in egress


def test_new_network_policy_is_on_the_change_timeline() -> None:
    from datetime import datetime, timedelta, timezone

    from daalu_automation.core.aiops.change_context import _netpol_lines

    now = datetime.now(tz=timezone.utc)
    fresh = (now - timedelta(minutes=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = (now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = _netpol_lines(
        [_netpol("db-lockdown", "openstack", created=fresh, ingress=[],
                 sel={"matchLabels": {"application": "mariadb"}}),
         _netpol("old", "openstack", created=old, ingress=[])],
        since=now - timedelta(hours=24), cluster_wide=True)
    assert len(lines) == 1
    assert "NetworkPolicy openstack/db-lockdown created" in lines[0][1]
    assert "DENY ALL" in lines[0][1]


async def test_delete_network_policy_backs_up_and_refuses_quarantine(monkeypatch) -> None:
    from types import SimpleNamespace

    from daalu_automation.core import security_tools

    deleted: list[tuple[str, str]] = []

    class Net:
        def read_namespaced_network_policy(self, name, namespace, **_):
            return {"metadata": {"name": name, "namespace": namespace, "uid": "u", "resourceVersion": "9"},
                    "spec": {"podSelector": {}, "policyTypes": ["Ingress"]}}

        def delete_namespaced_network_policy(self, name, namespace, **_):
            deleted.append((namespace, name))

    core = SimpleNamespace(api_client=SimpleNamespace(sanitize_for_serialization=lambda o: o))

    async def fake_apis(_tid):
        return core, Net(), None

    monkeypatch.setattr(security_tools, "_apis", fake_apis)
    out = await security_tools._delete_network_policy(namespace="openstack", name="db-lockdown")
    assert deleted == [("openstack", "db-lockdown")]
    assert '"name": "db-lockdown"' in out and '"uid"' not in out and "resourceVersion" not in out
    refused = await security_tools._delete_network_policy(namespace="x", name="daalu-quarantine-p1")
    assert refused.startswith("error:") and len(deleted) == 1
    assert kube_tools.tool_requires_approval("delete_network_policy")
    assert not kube_tools.tool_requires_approval("list_network_policies")
    _, err = kube_tools.validate_write_input(
        "delete_network_policy", {"namespace": "openstack", "name": "db-lockdown", "reason": "restore DB access"})
    assert err is None


# ── an unreachable cluster is an error, never a clean scan ──────────────────


class _Unreachable(Exception):
    """Like urllib3's MaxRetryError: no HTTP status."""


def _fake_kube_down(monkeypatch, *, failing: set[str], status: int | None = None) -> list[str]:
    """Patch the kube client so the listed calls fail; record what was called."""
    from types import SimpleNamespace

    called: list[str] = []

    def lister(name: str):
        def fn(**_):
            called.append(name)
            if name in failing:
                err = _Unreachable("HTTPSConnectionPool(host='10.200.0.3', port=6443): Max retries exceeded")
                if status is not None:
                    err.status = status
                raise err
            return {"items": []}
        return fn

    core = SimpleNamespace(
        api_client=SimpleNamespace(sanitize_for_serialization=lambda o: o),
        list_namespace=lister("namespaces"), list_pod_for_all_namespaces=lister("pods"),
        list_service_for_all_namespaces=lister("services"),
    )
    apps = SimpleNamespace(
        list_deployment_for_all_namespaces=lister("deployments"),
        list_stateful_set_for_all_namespaces=lister("statefulsets"),
        list_daemon_set_for_all_namespaces=lister("daemonsets"),
    )
    client = SimpleNamespace(
        RbacAuthorizationV1Api=lambda api_client=None: SimpleNamespace(
            list_cluster_role=lister("cluster_roles"), list_cluster_role_binding=lister("cluster_role_bindings")),
        NetworkingV1Api=lambda api_client=None: SimpleNamespace(
            list_network_policy_for_all_namespaces=lister("network_policies")),
    )

    async def fake(_tid, _cluster=None):
        return core, apps, client

    monkeypatch.setattr(kube_tools, "_tenant_kube_or_default", fake)
    return called


async def test_unreachable_cluster_fails_fast_instead_of_scoring_100(monkeypatch) -> None:
    from daalu_automation.modules.security import scanner

    all_kinds = {"namespaces", "pods", "services", "deployments", "statefulsets", "daemonsets",
                 "cluster_roles", "cluster_role_bindings", "network_policies"}
    called = _fake_kube_down(monkeypatch, failing=all_kinds)
    with pytest.raises(scanner.InventoryIncomplete) as exc:
        await scanner.collect_inventory(None, "lab")
    assert called == ["namespaces"]  # no answer at all: don't wait for 8 more timeouts
    assert "nothing was scored" in str(exc.value)


async def test_one_forbidden_list_still_voids_the_scan(monkeypatch) -> None:
    from daalu_automation.modules.security import scanner

    called = _fake_kube_down(monkeypatch, failing={"cluster_role_bindings"}, status=403)
    with pytest.raises(scanner.InventoryIncomplete) as exc:
        await scanner.collect_inventory(None, "lab")
    assert exc.value.failed.keys() == {"cluster_role_bindings"} and len(called) == 9


async def test_failed_scan_keeps_findings_and_records_the_error(db, seeded, monkeypatch) -> None:
    from daalu_automation.models import SecurityFinding
    from daalu_automation.modules.security import scanner

    tid = seeded.tenant_a_id
    await scanner.apply_findings(db, tenant_id=tid, cluster="lab",
                                 found=checks.run_checks(checks.Inventory(services=[svc("dash", port=8001)])))
    await db.commit()
    _fake_kube_down(monkeypatch, failing={"namespaces"})
    scan = await scanner.scan_cluster(tid, "lab")
    assert scan.status == "error" and "could not read namespaces" in scan.error
    rows = (await db.execute(select(SecurityFinding).where(SecurityFinding.tenant_id == tid))).scalars().all()
    await db.refresh(rows[0])
    assert [r.status for r in rows] == ["open"]  # not resolved by an empty read


async def test_a_cluster_with_no_namespaces_is_unreadable(monkeypatch) -> None:
    from daalu_automation.modules.security import scanner

    _fake_kube_down(monkeypatch, failing=set())  # every list answers, all empty
    with pytest.raises(scanner.InventoryIncomplete) as exc:
        await scanner.collect_inventory(None, "lab")
    assert exc.value.failed == {"namespaces": "the API returned no namespaces"}


# ── check catalog (Security › Checks) ───────────────────────────────────────


def _everything_inventory() -> checks.Inventory:
    """One object that trips every check, so each check emits at least one finding."""
    bad = [{"name": "app", "image": "app", "securityContext": {"privileged": True},
            "env": [{"name": "DB_PASSWORD", "value": "x"}]},
           {"name": "side", "image": "side:latest"}]
    return checks.Inventory(
        pods=[pod("p", "shop")],
        deployments=[deployment("web", containers=bad, hostNetwork=True, serviceAccountName="ci",
                                volumes=[{"name": "root", "hostPath": {"path": "/"}}])],
        services=[svc("dash", port=8001)],
        cluster_roles=[{"metadata": {"name": "god"}, "rules": [{"verbs": ["*"], "resources": ["*"]}]}],
        cluster_role_bindings=[crb("ci-admin", "cluster-admin",
                                   [{"kind": "ServiceAccount", "name": "ci", "namespace": "shop"}])],
    )


def test_catalog_covers_every_check_and_matches_what_findings_carry() -> None:
    from daalu_automation.modules.security import catalog

    assert [c.id for c in catalog.CATALOG] and set(catalog.BY_ID) == set(checks.CHECKS)
    found = checks.run_checks(_everything_inventory())
    assert {f.check_id for f in found} == set(checks.CHECKS)
    for f in found:
        info = catalog.BY_ID[f.check_id]
        # The page and the findings must name the same technique and CIS section.
        assert tuple(f.mitre) == info.techniques, f.check_id
        assert f.cis == info.cis, f.check_id
        assert (info.fixed_by == "daalu") == bool(f.fix.get("tool")), f.check_id
        if not info.severity_note:
            assert f.severity == info.severity, f.check_id
    for info in catalog.CATALOG:
        assert info.layer in catalog.LAYERS
        assert info.as_dict()["layer"] == info.layer
        assert info.techniques and all(t in catalog.TECHNIQUES for t in info.techniques)
        assert info.fixed_by in ("daalu", "you") and info.rule and info.about and info.how


def test_technique_urls_point_at_attack_pages() -> None:
    from daalu_automation.modules.security import catalog

    assert catalog.technique_url("T1611") == "https://attack.mitre.org/techniques/T1611/"
    assert catalog.technique_url("T1552.007") == "https://attack.mitre.org/techniques/T1552/007/"


@pytest.mark.usefixtures("no_aiops_side_calls")
async def test_checks_endpoint_lists_all_checks_with_open_counts(client, db, seeded) -> None:
    from daalu_automation.modules.security import scanner

    await scanner.apply_findings(
        db, tenant_id=seeded.tenant_a_id, cluster="",
        found=checks.run_checks(checks.Inventory(services=[svc("a"), svc("b", port=22)])))
    await db.commit()
    r = await client.get("/api/v1/security/checks", headers=auth_headers(seeded.token_a))
    assert r.status_code == 200, r.text
    by_id = {c["id"]: c for c in r.json()}
    assert set(by_id) == set(checks.CHECKS)
    exp = by_id["exposed-service"]
    assert exp["open"] == 2 and exp["techniques"][0]["id"] == "T1190"
    assert exp["techniques"][0]["url"] == "https://attack.mitre.org/techniques/T1190/"
    assert by_id["privileged-container"]["open"] == 0
    # Another tenant sees the catalog but none of these counts.
    r = await client.get("/api/v1/security/checks", headers=auth_headers(seeded.token_b))
    assert all(c["open"] == 0 for c in r.json())

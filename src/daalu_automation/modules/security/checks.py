"""Kubernetes attack-surface checks.

Pure functions over Kubernetes objects as plain dicts (the camelCase JSON the
API returns, i.e. ``ApiClient().sanitize_for_serialization(obj)``), so every
check is testable without a cluster. :func:`run_checks` takes an
:class:`Inventory` and returns :class:`Finding` objects; the scanner persists
them and diffs against the last scan.

Each finding names the attacker technique it enables (MITRE ATT&CK), a
CIS Kubernetes Benchmark section where one applies (the checks are
CIS-*inspired*, not a compliance result), what to do about it, and, where a
safe one exists, a machine fix: a gated write tool + input that goes through
the autonomy policy and approval like any other action.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

SYSTEM_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease"})

# Namespaces of cluster components that need node-level privileges to do their job
# (the NVIDIA GPU Operator installs drivers, the container toolkit and the device
# plugin). Their findings are scored but never alerted, like kube-system's. They are
# NOT trusted as RBAC subjects: a cluster-admin binding to one of their service
# accounts is still reported (see _is_system_subject, which uses SYSTEM_NAMESPACES).
PLATFORM_NAMESPACES = frozenset({"gpu-operator", "nvidia-gpu-operator"})
DEFAULT_SYSTEM_NAMESPACES = SYSTEM_NAMESPACES | PLATFORM_NAMESPACES

# Paths that hand the node to whoever is in the container.
SENSITIVE_HOST_PATHS = (
    "/", "/etc", "/root", "/proc", "/sys", "/var/run", "/run", "/var/run/docker.sock",
    "/run/containerd", "/var/lib/kubelet", "/var/lib/docker", "/var/lib/containerd",
    "/home", "/boot", "/dev",
)

# Ports that should never face the network directly. port → what it usually is.
SENSITIVE_PORTS = {
    22: "SSH", 2375: "Docker API (plaintext)", 2376: "Docker API", 2379: "etcd",
    6443: "Kubernetes API", 10250: "kubelet API", 8001: "Kubernetes dashboard / kubectl proxy",
    3306: "MySQL", 5432: "PostgreSQL", 6379: "Redis", 9200: "Elasticsearch/OpenSearch",
    27017: "MongoDB", 11211: "memcached", 5601: "Kibana", 8080: "admin / HTTP alt",
    9090: "Prometheus", 3000: "Grafana",
    # Ray's job API runs submitted code unauthenticated by design (ShadowRay, 2026).
    8265: "Ray dashboard / job API",
}

SECRET_ENV_RE = re.compile(
    r"(PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL)",
    re.IGNORECASE,
)
# Names that hold a *location* of a secret, not the secret: KUBE_TOKEN_FILE=/var/run/...,
# the Docker/Compose *_FILE convention, CREDENTIALS_PATH, SECRETS_DIR.
SECRET_REF_ENV_RE = re.compile(r"_(FILE|FILENAME|PATH|DIR)$", re.IGNORECASE)

SEVERITY_WEIGHT = {"critical": 15, "high": 7, "medium": 3, "low": 1}
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}

WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")


@dataclass(slots=True)
class Inventory:
    """What one scan read from one cluster."""

    cluster: str = ""
    namespaces: list[dict] = field(default_factory=list)
    pods: list[dict] = field(default_factory=list)
    deployments: list[dict] = field(default_factory=list)
    statefulsets: list[dict] = field(default_factory=list)
    daemonsets: list[dict] = field(default_factory=list)
    services: list[dict] = field(default_factory=list)
    cluster_roles: list[dict] = field(default_factory=list)
    cluster_role_bindings: list[dict] = field(default_factory=list)
    network_policies: list[dict] = field(default_factory=list)
    # Extra namespaces the tenant treats as system (scored, never alerted).
    system_namespaces: frozenset[str] = DEFAULT_SYSTEM_NAMESPACES


@dataclass(slots=True)
class Finding:
    check_id: str
    severity: str
    title: str
    resource_kind: str
    namespace: str
    name: str
    detail: str
    remediation: str
    mitre: list[str]
    cis: str = ""
    fix: dict[str, Any] = field(default_factory=dict)
    system: bool = False
    # Distinguishes two findings of one check on one object (e.g. two ports).
    key: str = ""

    def fingerprint(self, cluster: str) -> str:
        raw = "|".join(
            (cluster, self.check_id, self.resource_kind, self.namespace, self.name, self.key)
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id, "severity": self.severity, "title": self.title,
            "resource_kind": self.resource_kind, "namespace": self.namespace,
            "name": self.name, "detail": self.detail, "remediation": self.remediation,
            "mitre": list(self.mitre), "cis": self.cis, "fix": dict(self.fix),
            "system": self.system,
        }


# ── helpers ─────────────────────────────────────────────────────────────────


def _meta(obj: dict) -> dict:
    return obj.get("metadata") or {}


def _ns(obj: dict) -> str:
    return _meta(obj).get("namespace") or ""


def _name(obj: dict) -> str:
    return _meta(obj).get("name") or ""


def _is_system(ns: str, inv: Inventory) -> bool:
    return ns in inv.system_namespaces


@dataclass(slots=True)
class _Workload:
    """A pod template and who owns it: a Deployment/StatefulSet/DaemonSet, or a
    bare Pod (no controller). Findings land on the owner so the fix patches the
    template, not a pod that would be replaced."""

    kind: str
    namespace: str
    name: str
    pod_spec: dict
    patchable: bool  # bare pods have an immutable spec


def _workloads(inv: Inventory) -> list[_Workload]:
    out: list[_Workload] = []
    for kind, items in (
        ("Deployment", inv.deployments),
        ("StatefulSet", inv.statefulsets),
        ("DaemonSet", inv.daemonsets),
    ):
        for obj in items:
            spec = ((obj.get("spec") or {}).get("template") or {}).get("spec") or {}
            out.append(_Workload(kind, _ns(obj), _name(obj), spec, True))
    for pod in inv.pods:
        if _meta(pod).get("ownerReferences"):
            continue  # owned: covered by its controller above (or a Job we skip)
        out.append(_Workload("Pod", _ns(pod), _name(pod), pod.get("spec") or {}, False))
    return out


def _containers(spec: dict) -> list[dict]:
    return [*(spec.get("initContainers") or []), *(spec.get("containers") or [])]


def _container_patch(w: _Workload, container: str, security_context: dict) -> dict[str, Any]:
    """A strategic-merge patch setting one container's securityContext fields."""
    if not w.patchable:
        return {}
    return {
        "tool": "patch_resource",
        "input": {
            "namespace": w.namespace,
            "kind": w.kind,
            "name": w.name,
            "patch": {"spec": {"template": {"spec": {"containers": [
                {"name": container, "securityContext": security_context}
            ]}}}},
        },
    }


def _pod_patch(w: _Workload, pod_fields: dict) -> dict[str, Any]:
    if not w.patchable:
        return {}
    return {
        "tool": "patch_resource",
        "input": {
            "namespace": w.namespace, "kind": w.kind, "name": w.name,
            "patch": {"spec": {"template": {"spec": pod_fields}}},
        },
    }


# ── checks over workloads ───────────────────────────────────────────────────


def check_privileged(inv: Inventory) -> Iterable[Finding]:
    for w in _workloads(inv):
        for c in _containers(w.pod_spec):
            sc = c.get("securityContext") or {}
            if sc.get("privileged"):
                yield Finding(
                    check_id="privileged-container", severity="critical",
                    title=f"{w.kind} {w.namespace}/{w.name} runs a privileged container",
                    resource_kind=w.kind, namespace=w.namespace, name=w.name, key=c.get("name", ""),
                    detail=f"Container `{c.get('name')}` has securityContext.privileged=true: "
                    "it sees every host device and can load kernel modules.",
                    remediation="Anyone who gets code execution in this container owns the node. "
                    "Drop privileged and grant only the capabilities the app needs.",
                    mitre=["T1611"], cis="5.2.2",
                    fix=_container_patch(w, c.get("name", ""), {"privileged": False}),
                    system=_is_system(w.namespace, inv),
                )


def check_host_path(inv: Inventory) -> Iterable[Finding]:
    for w in _workloads(inv):
        for v in w.pod_spec.get("volumes") or []:
            hp = (v.get("hostPath") or {}).get("path")
            if not hp:
                continue
            norm = hp.rstrip("/") or "/"
            if not any(norm == p or (p != "/" and norm.startswith(p + "/")) for p in SENSITIVE_HOST_PATHS):
                continue
            yield Finding(
                check_id="host-path-mount", severity="critical",
                title=f"{w.kind} {w.namespace}/{w.name} mounts host path {norm}",
                resource_kind=w.kind, namespace=w.namespace, name=w.name, key=norm,
                detail=f"Volume `{v.get('name')}` mounts the node's `{norm}`.",
                remediation="A host mount of a system path is a container escape waiting to happen "
                "(write a cron job, read kubelet credentials, talk to the container runtime). "
                "Use a PVC, a ConfigMap or a projected volume instead.",
                mitre=["T1611"], cis="5.2.12",
                system=_is_system(w.namespace, inv),
            )


def check_host_namespaces(inv: Inventory) -> Iterable[Finding]:
    for w in _workloads(inv):
        on = [f for f in ("hostPID", "hostIPC", "hostNetwork") if w.pod_spec.get(f)]
        if not on:
            continue
        yield Finding(
            check_id="host-namespaces", severity="high",
            title=f"{w.kind} {w.namespace}/{w.name} shares the host's {', '.join(on)}",
            resource_kind=w.kind, namespace=w.namespace, name=w.name,
            detail=f"Pod spec sets {', '.join(f'{f}=true' for f in on)}.",
            remediation="Sharing host namespaces lets the container see host processes or "
            "sniff host traffic. Turn them off unless this is a node agent that needs them.",
            mitre=["T1611"], cis="5.2.3",
            fix=_pod_patch(w, {f: False for f in on}),
            system=_is_system(w.namespace, inv),
        )


def check_secret_env(inv: Inventory) -> Iterable[Finding]:
    for w in _workloads(inv):
        for c in _containers(w.pod_spec):
            for e in c.get("env") or []:
                name, value = e.get("name", ""), e.get("value")
                if value and SECRET_ENV_RE.search(name) and not SECRET_REF_ENV_RE.search(name):
                    yield Finding(
                        check_id="secret-in-env", severity="high",
                        title=f"{w.kind} {w.namespace}/{w.name} has a literal secret in env {name}",
                        resource_kind=w.kind, namespace=w.namespace, name=w.name,
                        key=f"{c.get('name')}/{name}",
                        detail=f"Container `{c.get('name')}` sets `{name}` to a literal value "
                        "(the value is not shown here).",
                        remediation="Anyone who can read the workload spec can read this credential. "
                        "Move it to a Secret (valueFrom.secretKeyRef) and rotate it.",
                        mitre=["T1552.007"], cis="5.4.1",
                        system=_is_system(w.namespace, inv),
                    )


def check_runs_as_root(inv: Inventory) -> Iterable[Finding]:
    for w in _workloads(inv):
        pod_sc = w.pod_spec.get("securityContext") or {}
        for c in w.pod_spec.get("containers") or []:
            sc = c.get("securityContext") or {}
            non_root = sc.get("runAsNonRoot", pod_sc.get("runAsNonRoot"))
            uid = sc.get("runAsUser", pod_sc.get("runAsUser"))
            if non_root or (uid is not None and uid != 0):
                continue
            yield Finding(
                check_id="runs-as-root", severity="medium",
                title=f"{w.kind} {w.namespace}/{w.name} may run as root",
                resource_kind=w.kind, namespace=w.namespace, name=w.name, key=c.get("name", ""),
                detail=f"Container `{c.get('name')}` sets neither runAsNonRoot nor a non-zero runAsUser.",
                remediation="Root in a container is one kernel bug from root on the node. "
                "Build the image with a non-root USER and set runAsNonRoot: true.",
                mitre=["T1611"], cis="5.2.6",
                system=_is_system(w.namespace, inv),
            )


def check_privilege_escalation(inv: Inventory) -> Iterable[Finding]:
    for w in _workloads(inv):
        for c in w.pod_spec.get("containers") or []:
            sc = c.get("securityContext") or {}
            if sc.get("privileged") or sc.get("allowPrivilegeEscalation") is False:
                continue  # privileged is already reported louder
            yield Finding(
                check_id="allow-privilege-escalation", severity="low",
                title=f"{w.kind} {w.namespace}/{w.name} allows privilege escalation",
                resource_kind=w.kind, namespace=w.namespace, name=w.name, key=c.get("name", ""),
                detail=f"Container `{c.get('name')}` doesn't set allowPrivilegeEscalation: false.",
                remediation="setuid binaries inside the container can gain more privileges than "
                "the process started with. Set allowPrivilegeEscalation: false.",
                mitre=["T1548"], cis="5.2.5",
                fix=_container_patch(w, c.get("name", ""), {"allowPrivilegeEscalation": False}),
                system=_is_system(w.namespace, inv),
            )


def check_resource_limits(inv: Inventory) -> Iterable[Finding]:
    for w in _workloads(inv):
        for c in w.pod_spec.get("containers") or []:
            limits = (c.get("resources") or {}).get("limits") or {}
            if limits.get("cpu") and limits.get("memory"):
                continue
            yield Finding(
                check_id="no-resource-limits", severity="low",
                title=f"{w.kind} {w.namespace}/{w.name} has no CPU/memory limits",
                resource_kind=w.kind, namespace=w.namespace, name=w.name, key=c.get("name", ""),
                detail=f"Container `{c.get('name')}` is missing "
                f"{' and '.join(k for k in ('cpu', 'memory') if not limits.get(k))} limits.",
                remediation="A compromised or runaway container can starve the node (or mine "
                "crypto on it) without limits. Set requests and limits.",
                mitre=["T1496"],
                system=_is_system(w.namespace, inv),
            )


def check_image_tags(inv: Inventory) -> Iterable[Finding]:
    for w in _workloads(inv):
        for c in _containers(w.pod_spec):
            image = c.get("image") or ""
            if "@sha256:" in image:
                continue
            tail = image.rsplit("/", 1)[-1]
            if ":" in tail and not tail.endswith(":latest"):
                continue
            yield Finding(
                check_id="image-latest-tag", severity="low",
                title=f"{w.kind} {w.namespace}/{w.name} runs an unpinned image",
                resource_kind=w.kind, namespace=w.namespace, name=w.name, key=c.get("name", ""),
                detail=f"Container `{c.get('name')}` uses `{image}` (no tag or :latest).",
                remediation="An unpinned tag runs whatever was pushed last, including a "
                "poisoned image. Pin a version or, better, a digest.",
                mitre=["T1525"],
                system=_is_system(w.namespace, inv),
            )


def check_sa_token_automount(inv: Inventory) -> Iterable[Finding]:
    """Token automounted into a workload whose service account has cluster-wide
    rights: stealing the token is stealing those rights."""
    powerful: set[tuple[str, str]] = set()
    for b in inv.cluster_role_bindings:
        for s in b.get("subjects") or []:
            if s.get("kind") == "ServiceAccount":
                powerful.add((s.get("namespace") or "", s.get("name") or ""))
    for w in _workloads(inv):
        sa = w.pod_spec.get("serviceAccountName") or w.pod_spec.get("serviceAccount") or "default"
        if (w.namespace, sa) not in powerful:
            continue
        if w.pod_spec.get("automountServiceAccountToken") is False:
            continue
        yield Finding(
            check_id="sa-token-automount", severity="medium",
            title=f"{w.kind} {w.namespace}/{w.name} mounts a cluster-wide service account token",
            resource_kind=w.kind, namespace=w.namespace, name=w.name,
            detail=f"Service account `{sa}` is bound to a ClusterRole and its token is "
            "mounted into every pod of this workload.",
            remediation="Code execution in this pod becomes cluster-wide API access. Turn off "
            "automountServiceAccountToken unless the app calls the Kubernetes API.",
            mitre=["T1528"], cis="5.1.6",
            fix=_pod_patch(w, {"automountServiceAccountToken": False}),
            system=_is_system(w.namespace, inv),
        )


# ── checks over services, RBAC and network policy ───────────────────────────


def check_exposed_services(inv: Inventory) -> Iterable[Finding]:
    for svc in inv.services:
        spec = svc.get("spec") or {}
        stype = spec.get("type") or "ClusterIP"
        if stype not in ("NodePort", "LoadBalancer"):
            continue
        ns, name = _ns(svc), _name(svc)
        ports = spec.get("ports") or []
        hot: list[tuple[Any, str]] = []
        for p in ports:
            target = p.get("targetPort")
            what = SENSITIVE_PORTS.get(p.get("port")) or (
                SENSITIVE_PORTS.get(target) if isinstance(target, int) else None
            )
            if what:
                hot.append((p.get("port"), what))
        sev = "critical" if hot else "high"
        what = "; ".join(f"{port} ({w})" for port, w in hot)
        node_ports = ", ".join(str(p.get("nodePort")) for p in ports if p.get("nodePort"))
        yield Finding(
            check_id="exposed-service", severity=sev,
            title=f"Service {ns}/{name} is exposed outside the cluster ({stype})"
            + (f": {what}" if hot else ""),
            resource_kind="Service", namespace=ns, name=name,
            detail=f"type={stype}"
            + (f", node ports {node_ports}" if node_ports else "")
            + (f"; sensitive: {what}" if hot else "")
            + ". Every node's IP now answers on these ports.",
            remediation="Exposed services are the first thing an automated scanner finds. "
            "Make it ClusterIP and reach it through an Ingress with TLS and auth, a VPN or "
            "kubectl port-forward.",
            mitre=["T1190"],
            fix={
                "tool": "patch_resource",
                "input": {"namespace": ns, "kind": "Service", "name": name,
                          "patch": {"spec": {"type": "ClusterIP"}}},
            },
            system=_is_system(ns, inv),
        )


def _is_system_subject(s: dict) -> bool:
    name = s.get("name") or ""
    if s.get("kind") == "Group" and name.startswith("system:"):
        return True
    if s.get("kind") == "User" and name.startswith("system:"):
        return True
    if s.get("kind") == "ServiceAccount" and (s.get("namespace") or "") in SYSTEM_NAMESPACES:
        return True
    return False


def check_cluster_admin_bindings(inv: Inventory) -> Iterable[Finding]:
    for b in inv.cluster_role_bindings:
        if ((b.get("roleRef") or {}).get("name")) != "cluster-admin":
            continue
        name = _name(b)
        if name.startswith("system:"):
            continue
        subjects = [s for s in (b.get("subjects") or []) if not _is_system_subject(s)]
        if not subjects:
            continue
        who = ", ".join(
            f"{s.get('kind')} {(s.get('namespace') + '/') if s.get('namespace') else ''}{s.get('name')}"
            for s in subjects
        )
        yield Finding(
            check_id="cluster-admin-binding", severity="critical",
            title=f"ClusterRoleBinding {name} grants cluster-admin to {who}",
            resource_kind="ClusterRoleBinding", namespace="", name=name,
            detail=f"roleRef cluster-admin → {who}.",
            remediation="cluster-admin is every permission on every object. A service account "
            "holding it is the classic persistence backdoor. Bind a narrow Role instead and "
            "revoke this binding.",
            mitre=["T1098", "T1078.004"], cis="5.1.1",
            fix={"tool": "revoke_cluster_role_binding", "input": {"name": name}},
        )


def check_wildcard_rbac(inv: Inventory) -> Iterable[Finding]:
    for role in inv.cluster_roles:
        name = _name(role)
        if name.startswith("system:") or name in ("cluster-admin", "admin", "edit", "view"):
            continue
        for rule in role.get("rules") or []:
            if "*" in (rule.get("verbs") or []) and "*" in (rule.get("resources") or []):
                yield Finding(
                    check_id="wildcard-rbac", severity="high",
                    title=f"ClusterRole {name} allows every verb on every resource",
                    resource_kind="ClusterRole", namespace="", name=name,
                    detail=f"A rule grants verbs=[*] on resources=[*] (apiGroups={rule.get('apiGroups')}).",
                    remediation="A wildcard role is cluster-admin under another name, and new "
                    "resource types join it silently. List the verbs and resources it needs.",
                    mitre=["T1098"], cis="5.1.3",
                )
                break


def check_network_policies(inv: Inventory) -> Iterable[Finding]:
    covered = {_ns(np) for np in inv.network_policies}
    with_pods = {_ns(p) for p in inv.pods}
    for ns in sorted(with_pods - covered):
        if not ns:
            continue
        yield Finding(
            check_id="no-network-policy", severity="medium",
            title=f"Namespace {ns} has no NetworkPolicy",
            resource_kind="Namespace", namespace=ns, name=ns,
            detail="Every pod here accepts traffic from every pod in the cluster.",
            remediation="Without a policy, one compromised pod can reach every other one "
            "(lateral movement). Start from default-deny ingress and allow what's needed. "
            "Check first: default-deny will cut traffic you haven't allowed.",
            mitre=["T1021"], cis="5.3.2",
            fix={"tool": "apply_default_deny", "input": {"namespace": ns}},
            system=_is_system(ns, inv),
        )


CHECKS: dict[str, Callable[[Inventory], Iterable[Finding]]] = {
    "privileged-container": check_privileged,
    "host-path-mount": check_host_path,
    "host-namespaces": check_host_namespaces,
    "cluster-admin-binding": check_cluster_admin_bindings,
    "wildcard-rbac": check_wildcard_rbac,
    "exposed-service": check_exposed_services,
    "sa-token-automount": check_sa_token_automount,
    "secret-in-env": check_secret_env,
    "runs-as-root": check_runs_as_root,
    "allow-privilege-escalation": check_privilege_escalation,
    "no-resource-limits": check_resource_limits,
    "image-latest-tag": check_image_tags,
    "no-network-policy": check_network_policies,
}


def run_checks(inv: Inventory, *, skip: Iterable[str] = ()) -> list[Finding]:
    skip_set = set(skip)
    out: list[Finding] = []
    for check_id, fn in CHECKS.items():
        if check_id in skip_set:
            continue
        out.extend(fn(inv))
    out.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.check_id, f.namespace, f.name))
    return out


def score(severities: Iterable[str]) -> int:
    """100 minus a weight per open finding (critical 15, high 7, medium 3, low 1),
    floored at 0. A heuristic, shown with its formula, not a compliance grade."""
    return max(0, 100 - sum(SEVERITY_WEIGHT.get(s, 0) for s in severities))


def counts(severities: Iterable[str]) -> dict[str, int]:
    out = dict.fromkeys(SEVERITY_WEIGHT, 0)
    for s in severities:
        if s in out:
            out[s] += 1
    return out

"""What each posture check is, in words a person can act on.

One entry per check in ``checks.CHECKS``: what it looks for, the exact rule it
applies, who fixes it, and the MITRE ATT&CK technique(s) the problem hands an
attacker. The Security page's Checks tab, the API (``GET /security/checks``)
and the docs all read from here, and a test keeps the ``mitre``/``cis`` a check
stamps on its findings equal to what is written here.

ATT&CK (https://attack.mitre.org) is MITRE's public catalogue of attacker
behaviour seen in real intrusions. A technique ID names one move (T1611 "Escape
to Host"); a dotted ID is a sub-technique (T1552.007). A posture finding says
the move is *possible*; a runtime detection (Falco) says it *happened*.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from daalu_automation.modules.security import checks

ATTACK_BASE = "https://attack.mitre.org"


@dataclass(frozen=True, slots=True)
class Technique:
    id: str
    name: str
    tactics: tuple[str, ...]
    # One or two plain sentences: the move, said the way you'd explain it to
    # an operator, with what it means in a Kubernetes cluster.
    summary: str

    @property
    def url(self) -> str:
        return technique_url(self.id)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "tactics": list(self.tactics),
            "summary": self.summary, "url": self.url,
        }


def technique_url(tid: str) -> str:
    """T1611 → .../techniques/T1611/ ; T1552.007 → .../techniques/T1552/007/"""
    return f"{ATTACK_BASE}/techniques/{tid.replace('.', '/')}/"


TECHNIQUES: dict[str, Technique] = {t.id: t for t in (
    Technique(
        "T1611", "Escape to Host", ("Privilege Escalation",),
        "Breaking out of a container onto the node underneath. From the node an attacker "
        "can read every pod's secrets and start containers of their own.",
    ),
    Technique(
        "T1098", "Account Manipulation", ("Persistence", "Privilege Escalation"),
        "Keeping or widening access by changing what an account may do, such as binding it "
        "to cluster-admin.",
    ),
    Technique(
        "T1078.004", "Valid Accounts: Cloud Accounts",
        ("Initial Access", "Persistence", "Privilege Escalation", "Defense Evasion"),
        "Acting through a real account instead of an exploit. Requests made with a stolen "
        "service-account token look like normal traffic.",
    ),
    Technique(
        "T1190", "Exploit Public-Facing Application", ("Initial Access",),
        "Getting in by attacking something that faces the network. Every exposed port is a "
        "way in that skips the cluster's front door.",
    ),
    Technique(
        "T1552.007", "Unsecured Credentials: Container API", ("Credential Access",),
        "Reading credentials through the Kubernetes or Docker API. Anyone who can read a "
        "Deployment can read a password written into its env.",
    ),
    Technique(
        "T1528", "Steal Application Access Token", ("Credential Access",),
        "Stealing an application's token and using its rights. Break into the pod, read the "
        "mounted token file, and you act as that service account.",
    ),
    Technique(
        "T1021", "Remote Services", ("Lateral Movement",),
        "Moving from the first machine you break into to the next. With no NetworkPolicy, "
        "every pod can reach every other.",
    ),
    Technique(
        "T1548", "Abuse Elevation Control Mechanism", ("Privilege Escalation", "Defense Evasion"),
        "Using the system's own ways of raising privileges, such as setuid programs, to "
        "become root.",
    ),
    Technique(
        "T1496", "Resource Hijacking", ("Impact",),
        "Using the victim's hardware for the attacker's work, usually cryptocurrency mining. "
        "With no limits, one container can take the whole node, GPUs included.",
    ),
    Technique(
        "T1525", "Implant Internal Image", ("Persistence",),
        "Planting a backdoor in an image the cluster already trusts. A tag can be moved, so "
        "the next pull runs whatever is there now.",
    ),
)}


# The sections of the Kubernetes docs' security checklist, in its order
# (https://kubernetes.io/docs/concepts/security/security-checklist/). The Checks
# tab groups by these and shows the ones no check covers, so the gaps are visible.
LAYERS: tuple[str, ...] = (
    "auth", "network", "pod-security", "audit", "placement", "secrets", "images", "admission",
)


@dataclass(frozen=True, slots=True)
class CheckInfo:
    id: str
    name: str
    # Which section of the checklist it belongs to: one of LAYERS.
    layer: str
    # The folded-row line: what the problem is, in a few words.
    summary: str
    severity: str
    # What it is: the setting or object, in one or two plain sentences.
    about: str
    # How Daalu checks it: what the scan reads and what it flags.
    how: str
    # The exact condition, written the way the code tests it.
    rule: str
    techniques: tuple[str, ...]
    # "daalu": a fix Daalu can run (through the autonomy policy); "you": manual.
    fixed_by: str
    fix: str
    cis: str = ""
    severity_note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "layer": self.layer, "summary": self.summary,
            "severity": self.severity, "severity_note": self.severity_note,
            "about": self.about, "how": self.how, "rule": self.rule,
            "techniques": [TECHNIQUES[t].as_dict() for t in self.techniques],
            "cis": self.cis, "fixed_by": self.fixed_by, "fix": self.fix,
        }


_PATHS = ", ".join(checks.SENSITIVE_HOST_PATHS)
_PORTS = ", ".join(f"{p} {what}" for p, what in sorted(checks.SENSITIVE_PORTS.items()))
_SECRET_WORDS = checks.SECRET_ENV_RE.pattern.strip("()")
# Every pod-level check reads the same objects.
_WORKLOADS = "Reads the pod template of every Deployment, StatefulSet and DaemonSet, and every pod without a controller"

# Worst first, the order the Checks tab shows them in.
CATALOG: tuple[CheckInfo, ...] = (
    CheckInfo(
        id="privileged-container", layer="pod-security", name="Privileged container",
        summary="A container with nearly the node's own powers", severity="critical",
        about="Privileged mode switches off almost all of a container's isolation: it sees every "
        "device on the node and can load kernel modules.",
        how=f"{_WORKLOADS}, and flags each container or init container that sets privileged: true.",
        rule="containers[*].securityContext.privileged == true",
        techniques=("T1611",), cis="5.2.2", fixed_by="daalu",
        fix="Turns privileged off for that container in its Deployment, StatefulSet or DaemonSet.",
    ),
    CheckInfo(
        id="host-path-mount", layer="pod-security", name="Host path mount",
        summary="A sensitive node directory mounted into a pod", severity="critical",
        about="A hostPath volume puts a directory of the node's own filesystem inside the pod. "
        "Mount the node's root, /etc or the container runtime's socket and the pod controls the node.",
        how=f"{_WORKLOADS}, and flags each hostPath volume on a sensitive node path. One finding "
        "per mounted path.",
        rule=f"volumes[*].hostPath.path is, or is under, one of:\n  {_PATHS}",
        techniques=("T1611",), cis="5.2.12", fixed_by="you",
        fix="The mount is usually what the component needs to work. Remove or narrow it, or "
        "accept the risk with the reason.",
    ),
    CheckInfo(
        id="cluster-admin-binding", layer="auth", name="cluster-admin binding",
        summary="A non-system account that can do everything", severity="critical",
        about="cluster-admin is the built-in role that may do anything to anything. A binding "
        "gives it to a user, group or service account.",
        how="Reads every ClusterRoleBinding and flags those that give cluster-admin to anyone "
        "other than Kubernetes' own system accounts.",
        rule="ClusterRoleBinding.roleRef.name == \"cluster-admin\"\n"
        "  and a subject is not system:* and not a service account in kube-system",
        techniques=("T1098", "T1078.004"), cis="5.1.1", fixed_by="daalu",
        fix="Deletes the binding, keeping a copy of it in the action's result so it can be put back.",
    ),
    CheckInfo(
        id="host-namespaces", layer="pod-security", name="Host namespaces",
        summary="A pod sharing the node's processes, IPC or network", severity="high",
        about="hostPID, hostIPC and hostNetwork let a pod see and use the node's processes, "
        "shared memory or network interfaces instead of its own.",
        how=f"{_WORKLOADS}, and flags any that turns on hostPID, hostIPC or hostNetwork.",
        rule="hostPID == true or hostIPC == true or hostNetwork == true",
        techniques=("T1611",), cis="5.2.3", fixed_by="daalu",
        fix="Turns the sharing off in the pod template.",
    ),
    CheckInfo(
        id="wildcard-rbac", layer="auth", name="Wildcard role",
        summary="A ClusterRole allowing every verb on every resource", severity="high",
        about="A role whose rule says * verbs on * resources is cluster-admin under another "
        "name, and every new resource type joins it automatically.",
        how="Reads every ClusterRole except the built-in ones (system:*, cluster-admin, admin, "
        "edit, view) and flags any rule with * in both verbs and resources.",
        rule="ClusterRole.rules[*].verbs contains \"*\" and .resources contains \"*\"",
        techniques=("T1098",), cis="5.1.3", fixed_by="you",
        fix="Replace the wildcard with the verbs and resources the role needs.",
    ),
    CheckInfo(
        id="exposed-service", layer="network", name="Exposed service",
        summary="A Service reachable from outside the cluster", severity="high",
        severity_note="critical when it exposes SSH, a database, the Kubernetes or kubelet API, "
        "a dashboard and similar",
        about="A NodePort or LoadBalancer Service answers on the network outside the cluster, "
        "not only to other pods.",
        how="Reads every Service, flags type NodePort or LoadBalancer, and raises it to critical "
        "when a port is a known sensitive one.",
        rule="Service.spec.type in {NodePort, LoadBalancer}\n"
        f"  critical when a port or targetPort is one of:\n  {_PORTS}",
        techniques=("T1190",), fixed_by="daalu",
        fix="Changes the Service to ClusterIP, so it only answers inside the cluster.",
    ),
    CheckInfo(
        id="secret-in-env", layer="secrets", name="Literal secret in env",
        summary="A password or key written into the pod spec", severity="high",
        about="An environment variable with a literal value is stored in the Deployment itself, "
        "readable by anyone who can read the Deployment.",
        how=f"{_WORKLOADS}, and flags env vars named like a password, token or key that have a "
        "literal value. Names ending in _FILE, _FILENAME, _PATH or _DIR are skipped: they say "
        "where a secret is. The value is never shown.",
        rule=f"env[*].name matches {_SECRET_WORDS}\n"
        "  and env[*].value is set\n"
        "  and env[*].name does not end in _FILE, _FILENAME, _PATH or _DIR",
        techniques=("T1552.007",), cis="5.4.1", fixed_by="you",
        fix="Move the value into a Secret, reference it with valueFrom.secretKeyRef, and rotate it.",
    ),
    CheckInfo(
        id="sa-token-automount", layer="secrets", name="Service-account token mounted",
        summary="A cluster-wide token in a pod that may not need it", severity="medium",
        about="By default every pod gets its service account's token as a file. If that account "
        "has cluster-wide rights, so does anyone who gets into the pod.",
        how=f"{_WORKLOADS}, and flags pods that mount the token of a service account bound to a "
        "ClusterRole.",
        rule="automountServiceAccountToken != false\n"
        "  and the pod's service account is a subject of a ClusterRoleBinding",
        techniques=("T1528",), cis="5.1.6", fixed_by="daalu",
        fix="Stops mounting the token. Only do this if the app doesn't call the Kubernetes API.",
    ),
    CheckInfo(
        id="runs-as-root", layer="pod-security", name="May run as root",
        summary="Nothing stops the container running as root", severity="medium",
        about="Unless the pod says otherwise, a container runs as whatever user its image picks, "
        "often root. Root in a container is one kernel bug away from root on the node.",
        how=f"{_WORKLOADS}, and flags containers (not init containers) where neither the container "
        "nor the pod sets runAsNonRoot or a non-zero runAsUser.",
        rule="containers[*]: runAsNonRoot != true and runAsUser in {unset, 0}\n"
        "  (the container's securityContext, else the pod's)",
        techniques=("T1611",), cis="5.2.6", fixed_by="you",
        fix="Build the image with a non-root USER and set runAsNonRoot: true.",
    ),
    CheckInfo(
        id="no-network-policy", layer="network", name="No NetworkPolicy",
        summary="A namespace where every pod can reach every other", severity="medium",
        about="Kubernetes lets every pod talk to every other pod until a NetworkPolicy says "
        "otherwise.",
        how="Reads every pod and NetworkPolicy and flags each namespace that has pods but no "
        "NetworkPolicy at all.",
        rule="namespace has pods and count(NetworkPolicy in namespace) == 0",
        techniques=("T1021",), cis="5.3.2", fixed_by="daalu",
        fix="Applies a default-deny ingress policy. Check what talks to the namespace first: it "
        "can cut a service off from its clients.",
    ),
    CheckInfo(
        id="allow-privilege-escalation", layer="pod-security", name="Privilege escalation allowed",
        summary="setuid programs can raise a process to root", severity="low",
        about="allowPrivilegeEscalation lets a process gain more privileges than it started "
        "with, for example through a setuid program. It is on unless turned off.",
        how=f"{_WORKLOADS}, and flags containers (not init containers) that don't set "
        "allowPrivilegeEscalation: false. Privileged containers are skipped: they are already "
        "reported as critical.",
        rule="containers[*].securityContext.allowPrivilegeEscalation != false\n"
        "  and containers[*].securityContext.privileged != true",
        techniques=("T1548",), cis="5.2.5", fixed_by="daalu",
        fix="Sets allowPrivilegeEscalation to false for that container.",
    ),
    CheckInfo(
        id="no-resource-limits", layer="pod-security", name="No resource limits",
        summary="No CPU or memory limit", severity="low",
        about="Without limits a container can use as much CPU and memory as the node has, so "
        "one runaway or hijacked container can starve the rest.",
        how=f"{_WORKLOADS}, and flags containers missing a CPU limit, a memory limit, or both.",
        rule="resources.limits.cpu is unset or resources.limits.memory is unset",
        techniques=("T1496",), fixed_by="you",
        fix="Set requests and limits that fit the workload.",
    ),
    CheckInfo(
        id="image-latest-tag", layer="images", name="Unpinned image",
        summary="An image with no tag, or :latest", severity="low",
        about="A tag is a pointer that whoever can push to the registry can move. :latest, or "
        "no tag, means each pull may get different code.",
        how=f"{_WORKLOADS}, and flags images with no tag or the :latest tag. Images pinned by "
        "digest (@sha256:) pass.",
        rule="image has no @sha256: digest\n  and (image has no tag or tag == \"latest\")",
        techniques=("T1525",), fixed_by="you",
        fix="Pin the image to a version, or better, to a digest (image@sha256:...).",
    ),
)

BY_ID: dict[str, CheckInfo] = {c.id: c for c in CATALOG}


def as_dicts() -> list[dict[str, Any]]:
    return [c.as_dict() for c in CATALOG]

"""Falco (via falcosidekick's webhook output) → ``security.threat.detected``.

falcosidekick posts one JSON object per Falco alert::

    {"uuid": "...", "output": "...", "priority": "Critical",
     "rule": "Terminal shell in container", "time": "2026-12-01T10:00:00.1Z",
     "source": "syscall", "hostname": "node-1",
     "tags": ["container", "mitre_execution", "shell", "T1059"],
     "output_fields": {"k8s.ns.name": "shop", "k8s.pod.name": "web-7d9…",
                       "container.name": "web", "proc.cmdline": "sh -i", …}}

Everything in it except ``priority`` and ``rule`` names comes from the
workload, so from the attacker: it is data, never instructions. The
normaliser keeps it in the payload and the agent frames it as untrusted.
"""

from __future__ import annotations

import re
from typing import Any

from daalu_automation.core.events import EventEnvelope

# Falco priority → Daalu severity. Below Warning is dropped (noise).
PRIORITY_SEVERITY = {
    "emergency": "critical",
    "alert": "critical",
    "critical": "critical",
    "error": "warning",
    "warning": "warning",
}

_MITRE_RE = re.compile(r"^T\d{4}(\.\d{3})?$")
_MAX_FIELD = 512


def _clip(v: Any) -> str:
    s = "" if v is None else str(v)
    return s if len(s) <= _MAX_FIELD else s[:_MAX_FIELD] + "…"


def severity_for(priority: str) -> str | None:
    return PRIORITY_SEVERITY.get((priority or "").strip().lower())


def normalize(body: dict[str, Any], *, tenant_id: str, cluster: str = "") -> EventEnvelope | None:
    """One falcosidekick payload → an event, or ``None`` if below Warning."""
    if not isinstance(body, dict):
        return None
    sev = severity_for(str(body.get("priority", "")))
    if sev is None:
        return None
    rule = _clip(body.get("rule") or "Falco alert")
    fields = body.get("output_fields") or {}
    if not isinstance(fields, dict):
        fields = {}
    ns = _clip(fields.get("k8s.ns.name") or "")
    pod = _clip(fields.get("k8s.pod.name") or "")
    tags = [str(t) for t in (body.get("tags") or []) if isinstance(t, (str, int))]
    mitre = sorted({t for t in tags if _MITRE_RE.match(t)})
    tactics = sorted({t[len("mitre_"):] for t in tags if t.startswith("mitre_")})
    where = f"{ns}/{pod}" if ns and pod else (_clip(body.get("hostname")) or "host")
    payload = {
        "source": "falco",
        "rule": rule,
        "priority": _clip(body.get("priority")),
        "alert_name": f"falco: {rule}",
        "namespace": ns,
        "pod": pod,
        "container": _clip(fields.get("container.name") or ""),
        "image": _clip(fields.get("container.image.repository") or ""),
        "process": _clip(fields.get("proc.name") or ""),
        "cmdline": _clip(fields.get("proc.cmdline") or ""),
        "user": _clip(fields.get("user.name") or ""),
        "file": _clip(fields.get("fd.name") or ""),
        "node": _clip(body.get("hostname") or ""),
        "cluster": cluster,
        "mitre": mitre,
        "tactics": tactics,
        "falco_time": _clip(body.get("time") or ""),
        "output": _clip(body.get("output") or ""),
    }
    return EventEnvelope(
        type="security.threat.detected",
        module="security",
        source="falco",
        summary=f"{rule} ({where})"[:500],
        severity=sev,
        tenant_id=tenant_id,
        payload=payload,
    )

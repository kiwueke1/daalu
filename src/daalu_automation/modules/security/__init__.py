"""Security module: an always-on AI that watches, hardens, contains and reports.

- ``checks``   — Kubernetes attack-surface checks (pure; ATT&CK + CIS mapped).
- ``scanner``  — reads a cluster, diffs findings, emits ``security.finding.*``.
- ``falco``    — falcosidekick webhook payload → ``security.threat.detected``.
- ``agent``    — ``SecurityAgent``: containment playbook + drift alerts.
- ``actions``  — propose a write through the autonomy policy without a model.
- ``report``   — the security report (JSON + Markdown).
- ``tasks``    — Celery beat: scan every tenant on a period.

Response tools (``isolate_pod`` …) live in ``core/security_tools.py`` so the
kube tool registry can import them. Plan: docs/plans/security (private repo).
"""

from daalu_automation.modules.security import agent  # noqa: F401  (registers the agent)

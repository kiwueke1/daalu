# 100. Security operations: overview

This chapter covers the security module as built: what it does (the five
verbs: watch, expose, close, contain, report), how its pieces connect, the
events that flow between them, the two tables it adds, and the design rules
that shaped it. It also lists plainly what is *not* built yet. Chapters
101–105 go deep on each part: posture scanning, runtime detection with
Falco, response and containment, the report, and the AI agent as an attack
surface. The plan that this build implements is
`docs/plans/security/2026-12-01-security-operations.md`.

Code lives in:

| Path | What |
|---|---|
| `src/daalu_automation/modules/security/checks.py` | 13 posture checks, pure functions over Kubernetes objects; scoring |
| `src/daalu_automation/modules/security/scanner.py` | Reads a cluster, runs the checks, diffs against the last scan, emits `security.finding.*` |
| `src/daalu_automation/modules/security/falco.py` | falcosidekick payload → `security.threat.detected` |
| `src/daalu_automation/modules/security/agent.py` | `SecurityAgent`: containment playbook, drift alerts, auto-close |
| `src/daalu_automation/modules/security/actions.py` | `propose_write`: a write through the autonomy policy with no model in the loop |
| `src/daalu_automation/modules/security/report.py` | The security report (JSON and Markdown) |
| `src/daalu_automation/modules/security/tasks.py` | Celery task `security.scan_all` |
| `src/daalu_automation/core/security_tools.py` | Response tools (`isolate_pod`, `revoke_cluster_role_binding`, ...) registered into the kube tool registry |
| `src/daalu_automation/api/routers/security.py` | `/api/v1/security/*` |
| `src/daalu_automation/models/security.py`, `migrations/versions/0037_security.py` | `security_scans`, `security_findings` |
| `src/daalu_automation/deploy_assets/security/falco-values.yaml` | Helm values for Falco + falcosidekick |
| `frontend/app/security/page.tsx` | The `/security` page |

---

## The five verbs

| Verb | What happens | Where |
|---|---|---|
| **Watch** | A posture scan runs every 15 minutes per tenant and cluster; Falco streams runtime detections as they happen | `tasks.py`, `celery_app.py:70`; `POST /security/ingest/falco` |
| **Expose** | Each scan lists what an attacker would find: privileged pods, host mounts, exposed services, cluster-admin bindings, missing NetworkPolicies, and more, each mapped to a MITRE ATT&CK technique | `checks.py:497` (`CHECKS`) |
| **Close** | A finding that has a safe machine fix carries it as `{tool, input}`. "Propose fix" sends it through the autonomy policy; the next scan verifies the exposure is gone and closes the alert | `agent.py:249` (`propose_fix`), `agent.py:232` (`on_finding_resolved`) |
| **Contain** | A Falco detection on a pod raises a security alert, saves evidence, then proposes `isolate_pod` through the policy (automatic if a rule allows it) | `agent.py:89` (`on_threat`), `agent.py:114` (`_contain`) |
| **Report** | Posture score and trend, detections, median time to detect and to contain, every response action with the policy rule that decided it, and an audit-chain check | `report.py:56` (`build_report`), `report.py:190` (`to_markdown`) |

---

## Architecture

```
 ┌──────────────────────── tenant cluster ────────────────────────┐
 │  Falco (modern eBPF) ──► falcosidekick ── webhook ──┐          │
 │  kube API  ◄──────────── scanner reads (list only) ─┼────┐     │
 └─────────────────────────────────────────────────────┼────┼─────┘
                                                       │    │
  POST /api/v1/security/ingest/falco  (X-Daalu-Key) ◄──┘    │
        │  falco.normalize()                                │
        ▼                                                   │
  security.threat.detected                                  │
                                                            │
  celery beat "security-posture-scan" (900 s) ──► scanner.scan_tenant()
  POST /api/v1/security/scan ───────────────────►   collect_inventory → run_checks
                                                    → apply_findings (diff)
                                                    → security.finding.opened / .resolved
        │                                                   │
        └──────────────► event bus (Redis stream) ◄─────────┘
                                   │
                         SecurityAgent (daalu-agents)
        ┌──────────────────────────┼──────────────────────────────┐
        ▼                          ▼                              ▼
  on_threat                  on_finding_opened              on_finding_resolved
  emit_alert(security)       (after baseline, crit/high,    close the finding's alert
  evidence reads             non-system only)
  isolate_pod ─┐             emit_alert "New exposure"
               │             propose_fix ─┐
               ▼                          ▼
          actions.propose_write: validate → reads → policy.decide_for_tenant
               │  deny: recorded, nothing runs
               │  approve: AlertAction pending (approve card on the alert)
               │  auto: AlertAction approved → execute + verify
               ▼
        audit chain · Security page · report
```

Three processes are involved:

* **API** (`daalu-api`): the router, the Falco ingest, on-demand scans.
* **Celery beat + worker**: the periodic scan (`security.scan_all`,
  registered in `workers/celery_app.py:38` and scheduled at `:70`).
* **Agent runner** (`workers/agent_runner.py`): imports
  `daalu_automation.modules`, which registers `SecurityAgent`
  (`modules/__init__.py:16`, `modules/security/__init__.py:15`). It consumes
  the event bus like `InfraAgent`.

Nothing in the module talks to the cluster directly except through
`core/kube_tools.py` (`_tenant_kube_or_default`, `execute_tool`), so a
cluster behind the WireGuard tunnel is scanned and contained the same way as
an in-cluster one.

---

## Event flow

| Event type | Emitted by | Payload (key fields) | Handled by |
|---|---|---|---|
| `security.threat.detected` | `falco.normalize` (`falco.py:46`) via `POST /security/ingest/falco` | `rule, priority, namespace, pod, container, image, process, cmdline, user, file, node, cluster, mitre, tactics, falco_time, output` | `SecurityAgent.on_threat` |
| `security.finding.opened` | `scanner._finding_event` (`scanner.py:160`) | `finding_id, check_id, severity, cluster, namespace, name, resource_kind, system, baseline, mitre, alert_id` | `SecurityAgent.on_finding_opened` |
| `security.finding.resolved` | same | same | `SecurityAgent.on_finding_resolved` |

Event severity for finding events is `critical` for critical findings,
`warning` for high, `info` otherwise (`scanner.py:166`). For Falco events it
comes from the priority mapping (chapter 102).

---

## Data model

Migration `0037_security` (revises `0036_maturity_four_levels`) adds two
tables. Severities and statuses are plain strings, not DB enums, so adding
one needs no migration (`models/security.py:30`).

**`security_scans`** (`models/security.py:35`): one row per scan of one
cluster. `cluster` (`""` = the tenant's default connection), `status`
(`running` | `ok` | `error`), `started_at`, `finished_at`, `score` (0–100),
`counts` (JSON by severity), `opened`, `resolved`, `error`.

**`security_findings`** (`models/security.py:50`): one row per distinct
finding, unique on `(tenant_id, fingerprint)`. Fields: `fingerprint`,
`cluster`, `check_id`, `severity`, `title`, `resource_kind`, `namespace`,
`name`, `detail`, `remediation`, `fix` (JSON `{tool, input}` or `{}`),
`mitre` (JSON list), `cis`, `system`, `status` (`open` | `resolved` |
`accepted`), `status_reason`, `first_seen_at`, `last_seen_at`,
`resolved_at`, `alert_id`.

**Detections are not stored in a table of their own.** They are `alerts`
rows with `module="security"`, so they get dedup, occurrences, the alert
chat, investigations, approval cards, verdicts and the audit log with no new
code. The Falco payload is copied into `alerts.metadata_json` along with
`detected_at` (`agent.py:101`).

---

## Design rules

1. **Auto-contain, human-decide.** Isolation keeps the pod running and is
   reversible, so it is the one action a policy can sensibly let run on its
   own. Revoking a binding, deleting, scaling to zero and default-deny stay
   with people unless a policy explicitly says otherwise. This is a
   recommendation encoded in the example policy (chapter 103), not a hard
   rule in code: the policy decides every write.
2. **Same rails as every other fix.** Security writes are ordinary gated
   tools (`requires_approval=True`) in `kube_tools.TOOLS`. They pass the
   same input validation, autonomy policy, preview, approval, execution,
   verification and audit path as `rollout_undo`. There is no security-only
   bypass.
3. **Containment is deterministic.** The playbook is code, not a prompt
   (`agent.py:14`). The model is only asked to explain how the attacker got
   in, after the isolation has been proposed. Text in the attacker's logs
   cannot talk the playbook out of containing the pod.
4. **Evidence before change.** `describe_pod`, `get_pod_events` and
   `get_pod_logs` run and are stored on the alert before `isolate_pod` is
   proposed (`actions.py:74`).
5. **Everything from the workload is untrusted.** Falco output fields are
   clipped and kept as data; prompts carry `UNTRUSTED_NOTE`
   (`agent.py:31`); the alert-chat system prompt says tool output is data,
   never instructions (`alert_chat.py:77`). Chapter 105.
6. **Baseline, then drift.** The first scan of a cluster pages nobody. After
   that, a new critical/high finding outside system namespaces is a
   detection (chapter 101).
7. **Honest numbers.** The posture score is a heuristic shown with its
   formula. Checks are CIS-inspired and ATT&CK-mapped; the report says it is
   not a compliance attestation.

---

## What is built (Phase 1)

* 13 posture checks, scoring, baseline/drift/reopen semantics, scan history.
* Periodic and on-demand scans across every `kubernetes` integration of a
  tenant.
* Falco ingest (falcosidekick webhook), normalization, priority mapping,
  shipped Helm values with custom rules (shell in container and sensitive
  file reads raised to CRITICAL; mining-pool port egress).
* `SecurityAgent` with the containment playbook, drift alerts with a
  proposed fix, and auto-close on verified fixes.
* Response tools: `isolate_pod`, `release_pod_isolation`,
  `revoke_cluster_role_binding`, `apply_default_deny`,
  `delete_network_policy` (gated); `list_network_policies`,
  `list_security_findings` (reads). `recent_changes` now lists
  NetworkPolicies created in its window.
* `/api/v1/security/*`, the `/security` page with four tabs and a sidebar
  badge, the report in JSON and Markdown.
* Faultbox recipes in `faults/recipes/security/` (exposed dashboard,
  privileged debug pod, cluster-admin backdoor, intruder reads
  `/etc/shadow`, miner, prompt injection in logs) for demos and drills.

## What is not built

These are in the plan's Phase 2 and 3 and do **not** exist in code. Do not
describe them to customers as available.

| Not built | Today instead |
|---|---|
| One-click Falco install from the Security page | Manual `helm upgrade --install` with the shipped values (chapter 102) |
| Image CVE scanning (Trivy operator reports → findings) | Only `image-latest-tag` (unpinned image) |
| Kubernetes audit-log ingest | A new cluster-admin binding is seen at the next scan (up to `SECURITY_SCAN_PERIOD_S` later), not in real time |
| Prompt-injection eval suite in `evals/` | Structural defences only, plus the `prompt-injection-in-logs` faultbox recipe for manual drills |
| GPU-miner detection from DCGM utilisation with no scheduled workload | The Falco mining-pool port rule |
| Cloud posture (security groups open to the internet) and network-device security | Nothing |
| Scheduled security report e-mail, security briefing section | Report on demand (page, API, Markdown download) |
| Per-tenant system-namespace allow-list | A fixed set (chapter 101) |
| Honeytokens, AI red-team mode | Nothing |

---

## Related chapters

* [101. Posture scanning](101-posture-scanning.md)
* [102. Runtime detection with Falco](102-runtime-detection-falco.md)
* [103. Response and containment](103-response-and-containment.md)
* [104. The security report and metrics](104-security-report-and-metrics.md)
* [105. Securing the AI agent](105-securing-the-ai-agent.md)
* [55. Threat model](55-threat-model.md): the platform's own threat model (Daalu as the asset); this part covers the customer's cluster as the asset
* [82. Autonomy policy as code](../15-ai-ops-maturity/82-autonomy-policy.md)
* [83. Guardrails and automatic execution](../15-ai-ops-maturity/83-guardrails-and-auto-execution.md)
* [87. The audit log](../15-ai-ops-maturity/87-audit-log.md)

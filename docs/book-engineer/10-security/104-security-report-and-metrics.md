# 104. The security report and metrics

This chapter covers the security report: every field it returns and the
table and column each one is computed from, how the two medians (time to
detect, time to contain) are measured and what skews them, the audit-chain
check the report carries, the JSON and Markdown outputs, the overview
endpoint that reuses it, and the four tabs of the Security page that display
it.

Code: `src/daalu_automation/modules/security/report.py` (`build_report`
`:56`, `to_markdown` `:190`), `src/daalu_automation/api/routers/security.py`
(`overview` `:88`, `get_report` `:289`), `src/daalu_automation/core/aiops/audit.py:119`
(`verify_chain`), `frontend/app/security/page.tsx`.

---

## Getting it

```bash
# JSON, last 7 days (default)
curl -s "https://daalu.example.com/api/v1/security/report" \
  -H "Authorization: Bearer $DAALU_TOKEN" | jq .metrics

# Markdown, last 30 days
curl -s "https://daalu.example.com/api/v1/security/report?days=30&format=markdown" \
  -H "Authorization: Bearer $DAALU_TOKEN" > security-report.md
```

`days` is 1–365 (default 7). `format` is `json` (default) or `markdown`
(served as `text/markdown`). The report is computed on request from existing
tables; nothing is stored, and there is no scheduled delivery yet.

---

## Fields and their sources

`since = now − days`. Everything is scoped to the caller's tenant.

### `posture`

| Field | Source |
|---|---|
| `score` | `checks.score` over **currently** open findings, all clusters (`security_findings.status='open'`). Not the score at the start or end of the window. |
| `counts` | Open findings by severity (`critical`, `high`, `medium`, `low`). |
| `open` | Number of open findings now. |
| `accepted` | Number of findings with `status='accepted'` now (not limited to the window). |
| `resolved_in_window` | Findings with `status='resolved'` and `resolved_at >= since`. A finding that was resolved in the window and has since reopened is not counted. |
| `trend` | One point per `security_scans` row with `status='ok'` and `started_at >= since`, oldest first: `{at, score, cluster}`. Each point is that cluster's score after that scan. |
| `last_scan_at` | `started_at` of the last point in `trend`, or `""`. |

With several clusters, `trend` interleaves their points in time order. The
page's sparkline draws them as one line, so it zigzags between clusters;
filter by `cluster` if you chart it yourself.

### `top_risks`

Up to 25 open findings, worst first (severity, then check, namespace, name):
`id, severity, check_id, title, mitre, cis, has_fix, cluster, system`.
System findings are included.

### `detections`

Every `alerts` row with `module='security'` and `created_at >= since`,
newest first: `id, title, severity, status, created_at, source, namespace,
pod, mitre, contained_s, occurrences`. `pod` falls back to the metadata
`name` for scanner alerts.

This includes **all** security alerts: Falco detections (`source=falco`),
drift alerts (`New exposure: ...`, `source=scanner`) and alerts created by
Propose fix (`Exposure: ...`). They are not separated in the metrics.

### `metrics`

| Field | Computation |
|---|---|
| `detections` | `len(detections)`. |
| `mttd_s` | Median over alerts of `alert.created_at − event time`, where event time is `metadata.falco_time` (Falco's own timestamp), else `metadata.detected_at` (the Daalu event's `occurred_at`). Only pairs where `created_at >= event time` count. Rounded to 0.1 s; `null` with no samples. |
| `time_to_contain_s` | Median over alerts of `earliest executed containment action − alert.created_at`, floored at 0. Containment tools are `isolate_pod` and `scale_deployment` (`CONTAIN_TOOLS`, `report.py:27`); the action must have `status='executed'` and `executed_at` set. |
| `contained` | Number of alerts that have such an action. |
| `actions` | `len(response)`. |
| `auto_actions` | Response actions with `auto_executed=true`. |

What skews the medians:

* **Drift alerts pull MTTD toward zero.** For a scanner alert,
  `detected_at` is when the scan published the event, seconds before the
  alert row; the real exposure may have existed for up to a scan period
  before that. Alerts from Propose fix have no `detected_at` and are left
  out.
* **Clock skew.** `falco_time` is the node's clock. A node clock ahead of
  Daalu's makes `created_at < falco_time`; those samples are dropped rather
  than counted as negative.
* **Time to contain includes human wait.** If the policy sends isolation to
  approval, the number is mostly "how long until someone clicked". The
  response table's "Decided by" column tells you which.
* **Executed is not enforced.** On a CNI that doesn't enforce
  NetworkPolicy, isolation still executes and counts (chapter 103).
* **`scale_deployment` counts as containment** on any security alert,
  whatever it scaled.

### `response`

`AlertAction` rows on the window's security alerts with
`requires_approval=true` and a tool in `SECURITY_WRITE_TOOLS`
(`isolate_pod`, `release_pod_isolation`, `revoke_cluster_role_binding`,
`apply_default_deny`, `delete_network_policy`) or `patch_resource`,
`scale_deployment`, `delete_pod`; oldest first. Fields: `alert_id, tool,
input` (without `reason`), `reason, status, policy_mode, policy_rule, auto,
verified, executed_at`.

A write the policy **denied** creates no `AlertAction` (`actions.py:105`),
so it is not in this list. It is in the audit chain as `action.denied`.
Pending, approved, rejected, executed and failed actions are listed.
`rollout_undo` and `restart_deployment` proposed on a security alert are not.

### `audit_chain`

`audit.verify_chain(db, tenant_id)` over the tenant's **whole** audit log
(not just the window): `{ok, checked, broken_at, reason}`. `ok: false` means
a sequence gap, a `prev_hash` mismatch or an event whose content no longer
matches its hash (edited). If verification itself throws, the report carries
`{ok: null, error}` and renders "not verified". Chapter 87 explains the
chain.

`generated_at` and `window_days` complete the top level.

---

## The Markdown rendering

`to_markdown` (`report.py:190`) writes:

1. `# Security report — last N days` and the generation time (UTC).
2. **Summary** table: posture score with its formula, open findings by
   severity, closed in window and accepted risks, detections and contained,
   median time to detect, median time to contain, response actions (how many
   automatic), and the audit chain (`intact ✔ (N events)`, `**BROKEN** ✘`,
   or `not verified`).
3. **Top open risks**: severity, check, finding, ATT&CK, and `one click`
   or `manual`.
4. **Detections**: when, severity, title, status, contained in.
5. **Response actions**: tool, target (`namespace/pod/name` from the
   input), decided by (`policy <rule> (auto)` for automatic actions,
   otherwise the policy mode, e.g. `approve`), status, verified
   (`yes`/`no`/`—`).
6. A footer: checks are CIS-Kubernetes-inspired and ATT&CK-mapped, *not a
   compliance attestation*; every action is in the tamper-evident audit log.

Durations use `_fmt_s`: seconds below 2 minutes, minutes below 2 hours,
then hours; `n/a` when there is no sample. An automatic action under the
policy *defaults* has an empty rule id and renders as ``policy `` (auto)``.

---

## `GET /security/overview`

The Overview tab and the sidebar badge read this (`security.py:88`):

| Field | Source |
|---|---|
| `score`, `counts` | `scanner.open_score` across all clusters |
| `open_detections` | Security alerts with status open or acknowledged |
| `last_scan` | Newest `security_scans` row of any status (so an `error` scan shows here) |
| `metrics`, `trend` | From a 7-day `build_report` |
| `weights` | `checks.SEVERITY_WEIGHT`, so the page prints the formula from code |
| `pending` | Up to 20 pending, approval-required actions on open/acknowledged security alerts, oldest first: `action_id, alert_id, alert_title, tool, input, reason, policy_rule, approvals_required, approvals_given, created_at` |

Because it calls `build_report`, every overview load also walks the full
audit chain. On a tenant with a long audit log that is the expensive part of
the page.

---

## The Security page

`/security`, sidebar group **Respond** (`frontend/components/layout/sidebar.tsx:56`).
The sidebar entry shows an accent **N to approve** badge when `pending` is
non-empty (`sidebar.tsx:148`; counts at most 20). The header has **Scan
now** ("Reads every workload, Service, role binding and NetworkPolicy now.
Changes nothing.") and the time and cluster of the last scan. Tabs are
URL-addressable (`useUrlTab`).

| Tab | Shows | Data |
|---|---|---|
| **Overview** | Posture score card with severity chips, the formula and a 7-day sparkline ("The trend appears after two scans."); **Needs you** card with the oldest pending action, its reason, approvals needed/given and **Review and approve**; "Response, last 7 days" (median time to detect, to contain, detections and contained, actions run automatically); the five latest detections | `overview`, `report?days=7` |
| **Attack surface** (badge "N open") | Findings worst first in one-open accordions; lows grouped in one item; Open / Accepted / Closed views. Each finding: resource, cluster, first/last seen, ATT&CK, CIS, "system namespace"; **Why it matters**; **What the fix does · Daalu runs it** or **What to do · You**; buttons **Propose fix** (or **Propose fix again** when it has an alert), **Open its alert**, **Accept risk…** (reason required, min 3 chars), **Show exact change** (the fix JSON); accepted findings show **Reopen** | `findings?status=...`, `fix`, `accept`, `reopen` |
| **Detections** (badge "N to approve") | Table of security alerts for 7/30/90 days: when, severity, title (links to the alert), response actions with `auto · rule X` or `n of m approvals`, and a status: Waiting for approval, Contained in N (· auto), Resolved, Action failed, Open | `report?days=` + `pending` |
| **Report** | The report as prose and a response-actions table for 7/30/90 days; **Copy Markdown** and **Download .md** (`security-report-<days>d-<date>.md`); audit chain intact/broken/not verified | `report`, `report?format=markdown` |

The "fix ready" / "manual" tag on each finding comes from whether
`fix.tool` is set. The Propose fix toast follows the returned `mode`: running
under the policy (`auto`), refused with the policy's reason (`deny`), or
waiting for approval.

---

## Related chapters

* [100. Security operations: overview](100-security-operations-overview.md)
* [101. Posture scanning](101-posture-scanning.md): where score, counts and trend come from
* [103. Response and containment](103-response-and-containment.md): the actions the report lists
* [87. The audit log](../15-ai-ops-maturity/87-audit-log.md): what the chain check proves
* [88. Metrics and maturity scoring](../15-ai-ops-maturity/88-metrics-and-maturity-scoring.md): the TRACE metrics that security actions also feed, as ordinary actions

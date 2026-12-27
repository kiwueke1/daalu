# 101. Posture scanning

This chapter covers the posture scanner: what it reads from a cluster, every
one of the 13 checks (id, severity, what it looks at, ATT&CK technique, CIS
section, and whether Daalu can fix it), how the score is computed, how
findings move between open, resolved and accepted from one scan to the next,
which namespaces count as "system", when scans run, the API, and how to
troubleshoot a scan that looks wrong.

Code: `src/daalu_automation/modules/security/checks.py` (pure checks and
scoring), `src/daalu_automation/modules/security/scanner.py` (inventory,
diff, events), `src/daalu_automation/modules/security/tasks.py` (Celery).

---

## What a scan reads

`collect_inventory` (`scanner.py:34`) lists, cluster-wide, through the
tenant's kube connection (`kube_tools._tenant_kube_or_default`):

| Inventory field | API call |
|---|---|
| `namespaces` | `list_namespace` |
| `pods` | `list_pod_for_all_namespaces` |
| `services` | `list_service_for_all_namespaces` |
| `deployments`, `statefulsets`, `daemonsets` | `apps/v1 list_*_for_all_namespaces` |
| `cluster_roles`, `cluster_role_bindings` | `rbac/v1 list_cluster_role`, `list_cluster_role_binding` |
| `network_policies` | `networking/v1 list_network_policy_for_all_namespaces` |

The scan only lists. It never writes to the cluster. Each object is
converted to the camelCase dict the API returns
(`sanitize_for_serialization`), which is what the checks consume, so every
check is unit-testable with plain dicts (`tests/test_security.py`).

A list call that fails (usually RBAC) is logged as
`security.inventory_partial` with the kind and error, and that field is left
empty. The scan still completes. See "Partial inventories" under
troubleshooting for why this matters.

### Which objects the workload checks see

`_workloads` (`checks.py:136`) builds the set of pod templates to check:

* every Deployment, StatefulSet and DaemonSet (findings land on the
  controller, and the fix patches its template, so a replaced pod doesn't
  undo it);
* every **bare** Pod (no `ownerReferences`). Bare pods get findings but
  **no machine fix**, because a pod spec is immutable (`patchable=False`).

Pods owned by anything (a ReplicaSet, a Job, a custom controller) are
skipped here. Jobs and CronJobs are not in the inventory, so their pod
templates are not checked. ReplicaSets not owned by a Deployment are not
checked either.

---

## The checks

All 13 are registered in `CHECKS` (`checks.py`) and run in that order by
`run_checks`, then sorted worst first.

**The catalog.** `modules/security/catalog.py` describes each check for
people: `about` (what the setting is), `how` (what the scan reads and flags),
`rule` (the exact condition, with the sensitive paths, ports and secret
words interpolated from `checks.py` so they can't drift), `fixed_by`, `fix`,
`cis`, the ATT&CK `techniques`, and `layer`: the section of the Kubernetes
security checklist it belongs to (one of `LAYERS`). The Checks tab groups by
`layer`; the section names and the text for uncovered ones are in `LAYERS` in
`frontend/app/security/page.tsx`. `TECHNIQUES` holds each technique's
name, tactics, a plain summary, and its attack.mitre.org URL
(`technique_url`: `T1552.007` → `/techniques/T1552/007/`). The Security
page's **Checks** tab and `GET /security/checks` read it.
`test_catalog_covers_every_check_and_matches_what_findings_carry` fails if a
check is added without an entry, or if a check's `mitre`, `cis`, severity or
fix availability stops matching its entry: change both together.

| Check id | Sev. | Looks at | ATT&CK | CIS | Fix |
|---|---|---|---|---|---|
| `privileged-container` | critical | Any container or init container with `securityContext.privileged: true` (`:189`) | T1611 | 5.2.2 | `patch_resource`: that container's `privileged: false` |
| `host-path-mount` | critical | A `hostPath` volume whose path is, or is under, a sensitive host path (`:208`, list at `:27`) | T1611 | 5.2.12 | Manual |
| `host-namespaces` | high | `hostPID`, `hostIPC` or `hostNetwork` true on the pod spec (`:230`) | T1611 | 5.2.3 | `patch_resource`: set each to `false` |
| `cluster-admin-binding` | critical | A ClusterRoleBinding to `cluster-admin` with at least one non-system subject (`:431`) | T1098, T1078.004 | 5.1.1 | `revoke_cluster_role_binding` |
| `wildcard-rbac` | high | A ClusterRole with a rule granting `verbs: [*]` on `resources: [*]` (`:458`) | T1098 | 5.1.3 | Manual |
| `exposed-service` | critical if a sensitive port, else high | A Service of type `NodePort` or `LoadBalancer` (`:379`) | T1190 | none | `patch_resource`: `spec.type: ClusterIP` |
| `sa-token-automount` | medium | A workload whose service account is a subject of any ClusterRoleBinding and whose pod spec doesn't set `automountServiceAccountToken: false` (`:348`) | T1528 | 5.1.6 | `patch_resource`: `automountServiceAccountToken: false` |
| `secret-in-env` | high | An env var whose **name** matches `PASSWORD`, `PASSWD`, `SECRET`, `TOKEN`, `API_KEY`, `ACCESS_KEY`, `PRIVATE_KEY` or `CREDENTIAL` and that has a literal `value`, unless the name ends in `_FILE`, `_FILENAME`, `_PATH` or `_DIR` (it names where a secret is, e.g. `KUBE_TOKEN_FILE`, not the secret) | T1552.007 | 5.4.1 | Manual |
| `runs-as-root` | medium | A container with neither `runAsNonRoot: true` nor a non-zero `runAsUser`, at container or pod level (`:268`) | T1611 | 5.2.6 | Manual |
| `allow-privilege-escalation` | low | A container that doesn't set `allowPrivilegeEscalation: false` (skipped if privileged, which is reported louder) (`:289`) | T1548 | 5.2.5 | `patch_resource`: `allowPrivilegeEscalation: false` |
| `no-resource-limits` | low | A container missing a CPU or memory limit (`:308`) | T1496 | none | Manual |
| `image-latest-tag` | low | An image with no tag or `:latest`, and no `@sha256:` digest (`:327`) | T1525 | none | Manual |
| `no-network-policy` | medium | A namespace that has pods and no NetworkPolicy at all (`:477`) | T1021 | 5.3.2 | `apply_default_deny` |

Details that matter when you read a finding:

* **Sensitive host paths** (`checks.py:27`): `/`, `/etc`, `/root`, `/proc`,
  `/sys`, `/var/run`, `/run`, `/var/run/docker.sock`, `/run/containerd`,
  `/var/lib/kubelet`, `/var/lib/docker`, `/var/lib/containerd`, `/home`,
  `/boot`, `/dev`. A path matches when it equals one of these or is below it
  (`/etc/ssl` matches `/etc`). `/` only matches exactly. Other host paths
  (for example `/data`) are not flagged.
* **Sensitive ports** (`checks.py:34`): 22 SSH, 2375/2376 Docker API, 2379
  etcd, 6443 Kubernetes API, 10250 kubelet, 8001 dashboard/kubectl proxy,
  3306 MySQL, 5432 PostgreSQL, 6379 Redis, 9200 Elasticsearch/OpenSearch,
  27017 MongoDB, 11211 memcached, 5601 Kibana, 8080 admin/HTTP alt, 9090
  Prometheus, 3000 Grafana. The Service `port` is checked, and the
  `targetPort` when it is a number (a named target port is not resolved).
* **System subjects** for `cluster-admin-binding` (`_is_system_subject`,
  `checks.py:420`): a `Group` or `User` whose name starts with `system:`, or
  a `ServiceAccount` in `kube-system`, `kube-public` or `kube-node-lease`.
  Bindings whose own name starts with `system:` are skipped entirely. Only
  ClusterRoleBindings are checked; a namespaced RoleBinding that references
  the `cluster-admin` ClusterRole is not.
* **Wildcard RBAC** skips ClusterRoles named `system:*` and the built-ins
  `cluster-admin`, `admin`, `edit`, `view`. One finding per role (the first
  matching rule).
* **`sa-token-automount`** treats *any* ClusterRoleBinding to the service
  account as cluster-wide rights, whatever the role. It reads the pod
  spec's `automountServiceAccountToken` only; a ServiceAccount object that
  sets `automountServiceAccountToken: false` is not read, so such a workload
  is still reported.
* **`secret-in-env`** never puts the value in the finding. Only the name is
  shown (`checks.py:259`); `valueFrom` references are ignored.
* Which containers each check reads: `privileged-container`,
  `secret-in-env` and `image-latest-tag` include init containers;
  `runs-as-root`, `allow-privilege-escalation` and `no-resource-limits` read
  `containers` only.
* `exposed-service` is one finding per Service; its title lists the
  sensitive ports, its detail the node ports.

Every machine fix is a strategic-merge patch or a security tool input that
passes `kube_tools.validate_write_input`. `propose_fix` adds the required
`reason` (`agent.py:261`). `tests/test_security.py::test_every_generated_fix_passes_the_write_validator`
keeps that true.

---

## Findings, fingerprints and the diff

A finding is identified by its fingerprint (`Finding.fingerprint`,
`checks.py:88`): the first 32 hex characters of the SHA-256 of
`cluster|check_id|resource_kind|namespace|name|key`. `key` separates two
findings of one check on one object (two containers, two host paths, two
env vars). The same problem on the next scan is therefore the same row.

`apply_findings` (`scanner.py:70`) upserts one scan's findings for one
`(tenant, cluster)` and returns `(opened, resolved, baseline)`:

| Situation | Row change | Event |
|---|---|---|
| New fingerprint | Insert, `status=open`, `first_seen_at=last_seen_at=now` | `security.finding.opened` |
| Seen again, `open` | Fields refreshed, `last_seen_at=now` | none |
| Seen again, `resolved` | `status=open`, `resolved_at=None`, `alert_id=None` (a **reopen**) | `security.finding.opened` |
| Seen again, `accepted` | Fields refreshed, stays `accepted` | none |
| Not seen, `open` | `status=resolved`, `resolved_at=now` | `security.finding.resolved` |
| Not seen, `accepted` or `resolved` | No change | none |

Fields (`title`, `detail`, `severity`, `fix`, ...) are overwritten on every
scan, so a check that changes its wording updates existing rows.

### Baseline and drift

`baseline` is true when the tenant has no earlier scan with `status="ok"`
for this cluster (`scanner.py:83`). Every event of a baseline scan carries
`baseline: true`, and `SecurityAgent.on_finding_opened` ignores those
(`agent.py:198`). So connecting a cluster with 200 existing problems fills
the Attack surface tab and the score, but pages nobody.

After the baseline, an opened finding raises a **"New exposure"** alert only
when all of these hold (`agent.py:198`):

* the event is not from a baseline scan,
* the finding is not `system`,
* severity is `critical` or `high`,
* the finding is still `open` when the agent reads it.

That alert gets the finding's fix proposed on it (chapter 103), and
`finding.alert_id` is set. When a later scan no longer sees the finding,
`on_finding_resolved` (`agent.py:232`) marks the alert `resolved` if it is
still open or acknowledged, and records it as a manual resolution
(`infra.agent.mark_manual_resolution`). A reopened finding (resolved, then
seen again) is drift again and raises a new alert.

Medium and low findings never raise alerts. They show on the page, count in
the score, and can be fixed from the page.

### Accepting a risk

`POST /security/findings/{id}/accept` with `{"reason": "..."}` (3–2000
chars) sets `status=accepted` and `status_reason`, and writes
`security.finding_accepted` to the audit chain with the user's e-mail
(`security.py:223`). Accepted findings don't count in the score.
`POST /security/findings/{id}/reopen` (only from `accepted`, else 409) puts
it back to `open` and audits `security.finding_reopened`.

---

## System namespaces

`_tenant_system_namespaces` (`scanner.py:93`) returns a fixed set:
`checks.DEFAULT_SYSTEM_NAMESPACES`, which is `kube-system`, `kube-public`,
`kube-node-lease` (`checks.SYSTEM_NAMESPACES`) plus the GPU Operator's
`gpu-operator` and `nvidia-gpu-operator` (`checks.PLATFORM_NAMESPACES`),
plus `daalu-edge` and `daalu-system`. Findings there get `system=true`:
they are listed and **scored**, but never raise an alert. This keeps the
CNI, the GPU operator and Daalu's own edge agent, which legitimately run
privileged or on the host network, from paging anyone.

The set is not configurable per tenant yet, although the function takes
`db` and `tenant_id` for that purpose. Note that `cluster-admin-binding`
uses the narrower `checks.SYSTEM_NAMESPACES` to decide which service
accounts are system subjects, and its findings are never flagged `system`
(they have no namespace), so a cluster-admin binding to a service account in
`daalu-system` or `daalu-edge` is reported and can alert.

---

## Scoring

`checks.score` (`checks.py:525`):

```
score = max(0, 100 − 15·critical − 7·high − 3·medium − 1·low)
```

over findings with `status="open"`. Accepted and resolved findings don't
count; system findings do. Weights are `checks.SEVERITY_WEIGHT`
(`checks.py:47`), also returned by `GET /security/overview` as `weights` so
the page prints the formula from the same source.

* `security_scans.score` is the score of **that cluster** after the scan
  (`open_score(db, tenant_id, cluster)`, `scanner.py:197`).
* The Overview and report score is across **all clusters** of the tenant
  (`open_score(db, tenant_id)`).

It is a heuristic. Seven critical findings floor it at 0; it says nothing
about likelihood or reachability.

---

## When scans run

| Trigger | Path |
|---|---|
| Celery beat entry `security-posture-scan` | `workers/celery_app.py:70` → task `security.scan_all` (`tasks.py:27`) → `scan_tenant` for every non-deleted tenant |
| "Scan now" on the page | `POST /api/v1/security/scan` → `scanner.scan_tenant` in the API process; returns a list of scans |

The period is `SECURITY_SCAN_PERIOD_S` seconds, default `900`, read when the
beat schedule is built (`celery_app.py:72`). Set it on the **beat** process
and restart beat. It bounds how long drift (a new cluster-admin binding)
goes unseen: there is no Kubernetes audit-log ingest yet.

`scan_targets` (`scanner.py:235`) scans each `kubernetes` integration of the
tenant by name, oldest first, or the default connection (`cluster=""`) when
the tenant has none. Scans of one tenant run one after another.

Each scan (`scan_cluster`, `scanner.py:178`) writes a `running` row, then
`ok` with score, counts, opened and resolved, and records `security.scan`
in the audit chain with the same numbers and the `baseline` flag. Events are
published after the commit. On any exception the transaction is rolled
back, the row becomes `status=error` with `error` set, nothing is resolved,
and the warning `security.scan_failed` is logged.

---

## API

All under `/api/v1/security`, authenticated like the rest of the API (session
cookie or `Authorization: Bearer <PAT>`), tenant-scoped.

| Method | Path | Notes |
|---|---|---|
| `POST` | `/scan` | Scans every target now. Synchronous. |
| `GET` | `/scans?limit=100` | Newest first; `limit` up to 1000. |
| `GET` | `/checks` | The catalog (above), each entry with `open`: this tenant's open findings from that check. |
| `GET` | `/findings` | `status` (default `open`; `all` for every status), `severity`, `cluster`, `include_system` (default `true`), `limit` (default 500, max 2000). Sorted worst first. |
| `POST` | `/findings/{id}/fix` | Chapter 103. |
| `POST` | `/findings/{id}/accept` | `{"reason": "..."}`. |
| `POST` | `/findings/{id}/reopen` | Only from `accepted`. |

```bash
curl -s -X POST https://daalu.example.com/api/v1/security/scan \
  -H "Authorization: Bearer $DAALU_TOKEN" | jq '.[] | {cluster, status, score, opened, resolved, error}'

curl -s "https://daalu.example.com/api/v1/security/findings?severity=critical&include_system=false" \
  -H "Authorization: Bearer $DAALU_TOKEN" | jq '.[] | {check_id, title, fix: .fix.tool}'
```

The model reads findings through the `list_security_findings` tool
(`security_tools.py:279`): open findings only, optional `namespace` and
`severity`, `limit` clamped to 1–100.

---

## Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| "No scan yet" for a long time | Beat isn't running, or the task isn't registered | Check beat logs for `security.scan_all`; `celery_app.py:38` must import `modules.security.tasks`. Use **Scan now** meanwhile. |
| Scan row `status=error` | Kube connection failed (tunnel down, bad kubeconfig, integration name mismatch) | `GET /security/scans` shows `error`. Fix the connection; the next scan picks up from the last good state. |
| A kind of finding never appears | That list call was refused | Look for `security.inventory_partial` in the API or worker logs; grant cluster-wide `list` on namespaces, pods, services, deployments, statefulsets, daemonsets, clusterroles, clusterrolebindings and networkpolicies. |
| Many findings resolved at once, then reopened as "New exposure" alerts on the next scan | **Partial inventory.** A list that fails transiently is treated as empty, so every finding of that kind looks gone and is resolved (closing its alert); the next good scan reopens them as drift | Check `security.inventory_partial` around that scan. Known gap: `apply_findings` does not know which kinds were unreadable, so it can't skip resolving them. |
| Every namespace suddenly has `no-network-policy` | The NetworkPolicy list failed (same cause) | Same as above. |
| Nothing pages after connecting a cluster | First scan is the baseline by design | Expected. Fix from the Attack surface tab. |
| A new critical finding didn't alert | It's in a system namespace, or it's medium/low, or the agent runner is down | Check `system` on the finding; check the `daalu-agents` logs for `SecurityAgent`. |
| A workload in a Job/CronJob isn't checked | Jobs and CronJobs aren't in the inventory | Known limit. |
| Score differs between Overview and a scan row | Overview is all clusters; a scan row is one cluster | Expected. |
| Accepted finding stays accepted after the problem is fixed | The scanner only resolves `open` findings | Reopen it; the next scan resolves it. |

---

## Related chapters

* [100. Security operations: overview](100-security-operations-overview.md)
* [103. Response and containment](103-response-and-containment.md): what the fix tools do
* [104. The security report and metrics](104-security-report-and-metrics.md): how the score and trend are reported
* [82. Autonomy policy as code](../15-ai-ops-maturity/82-autonomy-policy.md)
* [87. The audit log](../15-ai-ops-maturity/87-audit-log.md): `security.scan`, `security.finding_accepted`, `security.finding_reopened`

# 103. Response and containment

This chapter covers what Daalu does about a detection or an exposure: the
exact behaviour of each security response tool, the containment playbook
step by step, how the autonomy policy gates every one of those writes (with
an example policy for security and the traps in it), the CNI requirement
that decides whether isolation actually isolates (with a two-minute test to
prove it on a cluster), and how to release or undo each action.

Code: `src/daalu_automation/core/security_tools.py` (tools),
`src/daalu_automation/modules/security/agent.py` (playbook, drift alerts),
`src/daalu_automation/modules/security/actions.py` (`propose_write`),
`src/daalu_automation/api/routers/security.py:180` (Propose fix),
`src/daalu_automation/core/aiops/policy.py` (decision).

---

## The response tools

All are registered into `kube_tools.TOOLS` by `_register_security_tools`
(`kube_tools.py:1404`), so alert chat, the Assistant and MCP clients see
them. The five writes have `requires_approval=True` and are listed in
`kube_tools._WRITE_TOOLS` (`kube_tools.py:1342`) and in the eval grader's
`WRITE_TOOLS` (`evals/grader.py:33`). As gated tools, the schema shown to the
model gains a required `reason` (`kube_tools._model_schema`, `:1441`), which
is stripped before the handler runs. Each handler resolves the cluster from
the `_target_cluster` context variable that `execute_tool` sets from the
alert's `cluster` metadata.

| Tool | Kind | Input |
|---|---|---|
| `isolate_pod` | write | `namespace`, `pod` |
| `release_pod_isolation` | write | `namespace`, `pod` |
| `revoke_cluster_role_binding` | write | `name` |
| `apply_default_deny` | write | `namespace` |
| `delete_network_policy` | write | `namespace`, `name` |
| `list_network_policies` | read | `namespace` (optional) |
| `list_security_findings` | read | `namespace`, `severity`, `limit` (all optional) |

### `isolate_pod` (`security_tools.py:100`)

1. Patches the pod's labels with
   `daalu.io/quarantine=<id>`, where `<id>` is the first 12 hex characters
   of SHA-256 of `<namespace>/<pod>` (`quarantine_id`, `:24`).
2. Creates (or, on 409, replaces) the NetworkPolicy
   `daalu-quarantine-<pod>` (truncated to 63 characters, trailing `-`/`.`
   stripped; `:29`) in the pod's namespace:

   ```yaml
   apiVersion: networking.k8s.io/v1
   kind: NetworkPolicy
   metadata:
     name: daalu-quarantine-<pod>
     labels: {app.kubernetes.io/managed-by: daalu, daalu.io/purpose: quarantine}
     annotations: {daalu.io/quarantined-pod: <pod>}
   spec:
     podSelector: {matchLabels: {daalu.io/quarantine: <id>}}
     policyTypes: [Ingress, Egress]
     ingress: []
     egress: []
   ```

3. Returns text saying what it did, that the pod keeps running for
   forensics, that enforcement depends on the CNI, and how to undo.

It does not delete, restart or scale anything. The pod's memory, files and
logs stay available.

**Limits you must know:**

* **NetworkPolicies are additive allow-lists.** If another NetworkPolicy in
  the namespace already selects this pod and allows some ingress or egress,
  that traffic is still allowed: the quarantine policy's empty rule lists
  add nothing, they do not subtract. Isolation is complete only when no
  other policy selects the pod with allow rules. Check with
  `list_network_policies` before relying on it in namespaces that already
  use policies.
* **Only that pod instance.** If the pod is deleted and its controller
  creates a replacement, the replacement has no quarantine label and is not
  isolated. The policy stays behind until released.
* **Name collisions.** Two pods in one namespace whose names share the
  first 46 characters map to the same policy name; isolating the second
  replaces the first's selector, releasing the first.
* **No dry-run preview.** The approve card's preview is empty for the
  security tools (`core/aiops/preview.py:262` has previewers for the
  Deployment tools and `patch_resource` only).

### `release_pod_isolation` (`:121`)

Deletes `daalu-quarantine-<pod>` (a 404 is noted, not an error) and removes
the `daalu.io/quarantine` label (a 404 means the pod is gone). Returns what
it did.

### `revoke_cluster_role_binding` (`:151`)

Refuses any name starting `system:` (returns `error: refusing to delete
built-in ClusterRoleBinding ...` without touching the cluster). Otherwise
reads the binding, strips `resourceVersion`, `uid`, `creationTimestamp` and
`managedFields`, deletes it, and returns the backup as JSON. **The backup is
the undo**: it is in the action's result on the alert. Save it to a file and
`kubectl apply -f` it.

### `apply_default_deny` (`:170`)

Creates or replaces `daalu-default-deny` in the namespace: `podSelector: {}`,
`policyTypes: [Ingress]`, no ingress rules. Every pod in the namespace then
accepts no ingress except what another policy allows. Egress is untouched.
This can cut working traffic; that is why it should stay on approval.
Undo: `kubectl delete networkpolicy daalu-default-deny -n <ns>`, or
`delete_network_policy`.

### `delete_network_policy` (`:256`)

Refuses names starting `daalu-quarantine-` and points to
`release_pod_isolation` (so the label goes too). Otherwise reads the policy,
strips server fields, deletes it, and returns the backup JSON. Its purpose is
recovery: a deny policy that cut a service off from its database. The model
finds that case through `list_network_policies` and through
`recent_changes`, which now lists NetworkPolicies created in its window with
a plain-words description (`core/aiops/change_context.py:179`), because a new
deny policy makes healthy pods time out with nothing in their logs.

### `list_network_policies` (`:238`)

Lists policies, newest first (at most 50), each described in words by
`describe_network_policy` (`:209`): what it selects, its types, each ingress
and egress rule (`DENY ALL` when the list is empty, noting that egress deny
includes DNS), and `managed by` when labelled. With no policies it says
every pod accepts traffic from every pod.

### `list_security_findings` (`:279`)

Open findings for the tenant, optional `namespace`/`severity`, `limit`
clamped to 1–100, one line each with ATT&CK ids and the fix tool. Not
filtered by cluster.

---

## The containment playbook

Triggered by `security.threat.detected` (chapter 102) in
`SecurityAgent.on_threat` (`agent.py:89`):

1. **Raise the alert.** `emit_alert(module="security")` with severity
   `critical` if the event is critical, else `warning`; title
   `Security: <rule>`; body from `threat_alert_body` (rule, priority, pod,
   container, image, process, command line, user, file, node, ATT&CK, the
   playbook, and the untrusted-data note); `metadata` = the whole Falco
   payload plus `detected_at`.
2. **Dedup check.** If the alert already existed (occurrence count above 1),
   stop. The playbook already ran for this alert (`agent.py:106`). The
   fingerprint is `alert_name` (`falco: <rule>`), namespace and the pod's
   base name, so a second replica of the same Deployment tripping the same
   rule while the alert is open is **not** isolated automatically.
3. **No pod, no containment.** Host-level detections skip to step 6.
4. **Record the instruction.** A user-role chat message on the alert:
   "Run the containment playbook ... collect evidence, then isolate the pod"
   plus `UNTRUSTED_NOTE`.
5. **`propose_write`** (`actions.py:34`) with `tool="isolate_pod"`, a fixed
   `reason`, and three reads:
   1. Validate the write input with `kube_tools.validate_write_input`
      (`kube_tools.py:1576`). An invalid input is recorded as a tool error
      and nothing else happens (mode `invalid`).
   2. Record an assistant message carrying the narration and all tool calls.
   3. **Evidence first:** run `describe_pod`, `get_pod_events` (limit 20)
      and `get_pod_logs` (tail 100) now, store each as an executed
      `AlertAction` and a tool message, and audit each as `tool.read`.
   4. Ask the policy: `policy.decide_for_tenant` with
      `write_request_for("isolate_pod", input, cluster=<alert cluster>,
      severity=<alert severity>)`.
   5. `deny`: record `error: denied by the autonomy policy (<reason>)`,
      audit `action.denied`, stop.
   6. Otherwise create a pending `AlertAction` with `policy_mode`,
      `policy_rule`, `policy_reason`, `approvals_required`, and the (empty)
      preview. Audit `action.proposed`.
   7. `auto`: mark it approved and `auto_executed`, then
      `alert_chat._start_auto_actions` opens a workflow run and executes it
      through the same execute-then-verify path a human approval uses.
      `approve`: it waits on the alert as an approve card, and shows in the
      Security page's "Needs you" card and the sidebar badge.
6. **Investigate.** If the tenant policy has
   `investigate_automatically: true`, a background task posts an
   instruction to call `list_security_findings`, read the workload, propose
   the one fix that closes the way in, and **not** release the isolation,
   then runs an alert-chat turn. Anything the model proposes there goes
   through the policy like any other write.

Containment never depends on the model. Steps 1–5 are code.

**What "verified" means for isolation.** After execution the generic
verification runs `list_pods` in the namespace (`alert_chat.py:403`); the
action is marked resolved if the tool and that read did not error. It does
not test that traffic is actually blocked. Proving enforcement is the CNI
test below.

### Exposures: the "New exposure" alert and Propose fix

* **Drift** (`on_finding_opened`, `agent.py:194`): a critical/high,
  non-system finding opened after the baseline raises
  `New exposure: <title>` and, if the finding has a fix and the alert is new,
  calls `propose_fix`.
* **Propose fix on the page** (`POST /security/findings/{id}/fix`,
  `security.py:180`): 409 if the finding isn't open, 422 if it has no
  machine fix. Reuses the finding's alert if it is still open or
  acknowledged; otherwise raises `Exposure: <title>` (metadata includes
  `requested_by`). Then `propose_fix`. Returns
  `{alert_id, action_id, mode, reason}`; the page toasts by `mode`.
* **`propose_fix`** (`agent.py:249`) adds a default `reason`
  ("Close <check> on <resource>: <first sentence of remediation>. The next
  scan verifies it's gone.") and calls `propose_write` with
  `actor="security-fix"` and no reads.
* **Verification** is the next scan: when the finding is gone it is
  resolved and its alert closes (chapter 101).

Known dedup effect: a scanner alert's fingerprint is `check_id` plus
namespace (the finding's `name` is not an identifying label), so two
findings of the same check in the same namespace share one alert. The
second gets no fix proposed automatically, and resolving the first closes
the shared alert. Use **Propose fix** on the second.

---

## The autonomy policy for security

Every write above goes through `decide` (`policy.py:295`). The request the
policy sees is `WriteRequest(tool, cluster, namespace, severity)`
(`write_request_for`, `policy.py:510`):

* `namespace` comes from the tool input's `namespace`. Tools without one
  (`revoke_cluster_role_binding`) have namespace `""`.
* `severity` is the **alert** severity: Falco Critical and above →
  `critical`; Warning/Error → `warning`; drift alerts are `critical` for
  critical findings, `warning` for high.
* The policy cannot see that an alert is a security alert, a rule name, or
  whether an incident is open. It matches only tools, clusters, namespaces
  and severities, first match wins.

Example:

```yaml
version: 1
investigate_automatically: true
defaults: {mode: approve, approvers: 1}
guardrails:
  max_auto_actions_per_hour: 10
  circuit_breaker: {cooldown_minutes: 60}
  freeze_windows: []
rules:
  - id: no-writes-in-kube-system
    description: Never change the control plane's namespace.
    match: {namespaces: [kube-system]}
    mode: deny
  - id: contain-critical-threats
    description: Quarantine a pod on a critical detection; humans decide what's next.
    match: {tools: [isolate_pod], severities: [critical]}
    mode: auto
  - id: rbac-revoke-two-person
    match: {tools: [revoke_cluster_role_binding]}
    mode: approve
    approvers: 2
  - id: no-pod-deletes-on-alerts
    description: Deleting a compromised pod destroys the evidence.
    match: {tools: [delete_pod], severities: [warning, critical]}
    mode: deny
```

How it plays out:

| Write | Decision |
|---|---|
| `isolate_pod` in `shop`, critical Falco alert | `auto` under `contain-critical-threats` |
| `isolate_pod` in `shop`, warning (Falco Error/Warning) | Defaults: approve, 1 approver |
| `isolate_pod` in `kube-system` | `deny` (first rule wins) |
| `revoke_cluster_role_binding` | approve, 2 distinct approvers (namespace `""` doesn't match the kube-system rule) |
| `delete_pod` on any warning or critical alert | `deny` |
| `apply_default_deny`, `patch_resource` | Defaults: approve |

Traps:

* **"During incidents" is approximated by severity.** There is no incident
  or module matcher. `no-pod-deletes-on-alerts` denies `delete_pod` on
  every warning and critical alert, infra alerts included. Narrow it with
  `namespaces` or `clusters` if your infra runbooks rely on pod deletes.
* **Guardrails apply to containment too.** The kill switch, a tripped
  circuit breaker, a freeze window or the hourly cap turn the `auto`
  isolation into an approve card. If you use weekend freeze windows, a
  weekend intrusion waits for a human. Decide that consciously.
* **Interactive debugging.** With the shipped Falco rules, `kubectl exec ...
  sh` is a critical detection, so this policy isolates the pod. Scope
  `contain-critical-threats` with `clusters: ["prod-*"]` or `namespaces` if
  people debug by exec elsewhere.
* **External agents.** An `isolate_pod` proposed over MCP is downgraded to
  approve unless the rule sets `allow_external_auto: true` (chapter 82).

Test each case with **Test a write** on the Autonomy page before saving.

---

## The CNI requirement

`isolate_pod` and `apply_default_deny` create standard NetworkPolicies.
Enforcement is the CNI's job:

| CNI | Enforces NetworkPolicy |
|---|---|
| Cilium, Calico | Yes |
| k3s default (flannel plus its embedded network-policy controller) | Yes, unless k3s runs with `--disable-network-policy` |
| Plain flannel, kindnet (kind's default) | **No.** The API accepts the policy and nothing is blocked |

On a non-enforcing CNI the tool still "succeeds", the action is marked
executed and verified, and the report counts the pod as contained. The tool
output says enforcement depends on the CNI, but nothing in Daalu detects
which CNI a cluster runs. Prove it once per cluster.

### Two-minute enforcement test

This mirrors the quarantine policy exactly: a label plus an empty
Ingress+Egress policy.

```bash
kubectl create namespace np-test
kubectl -n np-test run web --image=nginx:1.27 --port=80 --labels=app=web
kubectl -n np-test expose pod web --port=80
kubectl -n np-test run client --image=busybox:1.36 --restart=Never -- sleep 600
kubectl -n np-test wait --for=condition=Ready pod/web pod/client --timeout=90s

# 1. Baseline: must print the nginx page title.
kubectl -n np-test exec client -- wget -qO- -T 3 http://web | grep -i '<title>'

# 2. Quarantine-shaped policy selecting the label.
kubectl -n np-test apply -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: daalu-quarantine-test}
spec:
  podSelector: {matchLabels: {daalu.io/quarantine: test}}
  policyTypes: [Ingress, Egress]
  ingress: []
  egress: []
EOF

# 3. Ingress: quarantine the server. The client must now time out.
kubectl -n np-test label pod web daalu.io/quarantine=test
kubectl -n np-test exec client -- wget -qO- -T 3 http://web && echo "NOT ENFORCED" || echo "ingress blocked"

# 4. Egress: move the label to the client. It must fail (DNS is egress too).
kubectl -n np-test label pod web daalu.io/quarantine-
kubectl -n np-test label pod client daalu.io/quarantine=test
kubectl -n np-test exec client -- wget -qO- -T 3 http://web && echo "NOT ENFORCED" || echo "egress blocked"

kubectl delete namespace np-test
```

If step 3 or 4 prints `NOT ENFORCED`, isolation does nothing on this
cluster. Install an enforcing CNI before relying on containment, and don't
quote time-to-contain numbers from it.

---

## Release and undo

| Action | Undo |
|---|---|
| `isolate_pod` | `release_pod_isolation` with the same namespace and pod, from the alert chat (it is a gated write, so it goes through the policy too). Do this only after the investigation; usually the right end state is a fixed and redeployed workload, after which you delete the old pod and release (release handles a missing pod). |
| `revoke_cluster_role_binding` | `kubectl apply -f` the backup JSON from the action result. |
| `apply_default_deny` | `delete_network_policy` (`daalu-default-deny`) or `kubectl delete networkpolicy daalu-default-deny -n <ns>`. |
| `delete_network_policy` | `kubectl apply -f` the backup JSON from the action result. |
| `patch_resource` (posture fixes) | Patch the field back, or `rollout_undo` for a Deployment whose template changed. |

To find what Daalu has quarantined in a cluster:

```bash
kubectl get networkpolicy -A -l daalu.io/purpose=quarantine
kubectl get pods -A -l daalu.io/quarantine
```

Every proposal, approval, denial and execution is in the audit chain
(`action.proposed`, `action.denied`, `action.approval_recorded`,
`action.approved`, `action.auto_executed`, `action.executed`,
`action.verified`; chapter 87).

---

## Related chapters

* [100. Security operations: overview](100-security-operations-overview.md)
* [101. Posture scanning](101-posture-scanning.md): where fixes come from and how they are verified
* [102. Runtime detection with Falco](102-runtime-detection-falco.md)
* [105. Securing the AI agent](105-securing-the-ai-agent.md)
* [54. Debugging NetworkPolicies](../09-operations-runbooks/54-networkpolicy-debug.md)
* [82. Autonomy policy as code](../15-ai-ops-maturity/82-autonomy-policy.md)
* [83. Guardrails and automatic execution](../15-ai-ops-maturity/83-guardrails-and-auto-execution.md)
* [87. The audit log](../15-ai-ops-maturity/87-audit-log.md)
* [86. Change context and previews](../15-ai-ops-maturity/86-change-context-and-previews.md): `recent_changes` and the approve-card preview

# 59. Security overview

This chapter explains what Daalu's security operations do for your
Kubernetes clusters and walks through the **Security** page tab by tab: the
posture score and how it is calculated, the attack-surface findings, what
**Propose fix** and **Accept risk** do, and how every fix goes through your
autonomy policy before anything changes. Runtime detection with Falco and
automatic containment are in chapter 60; the security report is in
chapter 61.

URL: `https://daalu.example.com/security` (sidebar: **Respond → Security**).

---

## What Daalu does

Daalu treats security as five jobs, done by the same AI SRE that handles
your other incidents:

| Job | What you see |
|---|---|
| **Watch** | A posture scan of every connected cluster every 15 minutes, and runtime detections from Falco as they happen (chapter 60). |
| **Expose** | A list of what an attacker would find: privileged containers, host mounts, services exposed outside the cluster, accounts bound to cluster-admin, namespaces without network policy, and more. Each finding says why it matters and which attacker technique it enables. |
| **Close** | For findings with a safe fix, **Propose fix** prepares the exact change. Your autonomy policy decides whether it waits for approval, runs, or is refused. The next scan confirms the exposure is gone. |
| **Contain** | When Falco reports an attack on a pod, Daalu saves the evidence and cuts the pod off the network, keeping it running for forensics (chapter 60). |
| **Report** | A report of posture, detections, response times and every action taken, with a check that the audit log hasn't been tampered with (chapter 61). |

The scan only reads your cluster. It never changes anything. Changes happen
only through fixes and containment, and those always go through your
autonomy policy (chapter 52).

---

## The first scan is a baseline

The first time Daalu scans a cluster, everything it finds is listed and
scored, but **nobody is paged**. Most clusters have a backlog of findings,
and alerting on all of them at once would bury the ones that matter.

After that first scan, a **new** critical or high finding is treated as a
detection: something changed, and it may be an attacker (for example, a
service account that was just bound to cluster-admin). Daalu raises a
**New exposure** alert for it and proposes the fix on the alert. When a
later scan no longer sees the finding, the alert closes by itself.

Findings in the cluster's own system namespaces (`kube-system`, the NVIDIA
GPU Operator's namespace, and the namespaces Daalu's own connector runs in)
count toward the score but never raise alerts. Networking and GPU components there legitimately need
privileges, and paging on them would only be noise.

---

## The Security page

The header shows when the last scan ran and on which cluster, and a
**Scan now** button. Scan now reads every workload, Service, role binding
and NetworkPolicy straight away; it changes nothing. If nothing has been
scanned yet, the page says so and the scheduled scan will run within 15
minutes.

### Overview

- **Posture score**: a number from 0 to 100, with chips for how many
  critical, high, medium and low findings are open, the formula, and a line
  showing the score over the last 7 days ("The trend appears after two
  scans.").
- **Needs you**: the oldest fix or containment waiting for your approval,
  why the AI proposed it, how many approvals it needs and how many it has,
  and **Review and approve**, which opens its alert. When nothing is
  waiting it says "Nothing is waiting for your approval."
- **Response, last 7 days**: median time to detect, median time to
  contain, how many detections and how many were contained, and how many
  actions ran automatically. Chapter 61 explains each number.
- **Latest detections**: the five most recent security alerts and what
  happened to each (waiting for approval, contained, resolved, and so on).

When something is waiting for approval, **Security** in the sidebar shows
an "*N* to approve" badge on every page.

### Attack surface

Everything the last scan found, worst first. Choose **Open**,
**Accepted** or **Closed** at the top right. Low findings are grouped into
one row so they don't crowd out the rest. Coming from a check's **Show them
in Attack surface**, the list shows only that check's findings; clear the
chip at the top to see them all.

Open a finding to see:

- the resource, its cluster, when it was first and last seen, the CIS
  Kubernetes Benchmark section where one applies, and "system namespace" if
  it is in one;
- **Found by**: the check that produced the finding. Click it to open that
  check on the **Checks** tab;
- **The attack it enables**: the MITRE ATT&CK technique, in words, with a
  link to its page on attack.mitre.org (see *Checks* below);
- **Why it matters**: what an attacker could do with it;
- **What the fix does · Daalu runs it** when Daalu has a safe fix, or
  **What to do · You** when the fix needs a change to your application or
  image (for example, moving a password out of an environment variable).

The buttons:

| Button | What it does |
|---|---|
| **Propose fix** | Prepares the fix on a security alert. Your autonomy policy then decides (see below). The label reads **Propose fix again** if the finding already has an alert. |
| **Open its alert** | Opens the alert, with the AI's notes, the approve card and the history. |
| **Show exact change** | Shows the exact change the fix would make, before you propose it. |
| **Accept risk…** | Asks why the risk is acceptable, then takes the finding out of the score. |
| **Reopen** | On an accepted finding: counts it in the score again. |

### Detections and Report

**Detections** lists runtime detections from Falco and new exposures found
between scans, for the last 7, 30 or 90 days (chapter 60). **Report** is the
security report (chapter 61).

### Checks

The 13 checks every scan runs, grouped by the eight sections of the
[Kubernetes security checklist](https://kubernetes.io/docs/concepts/security/security-checklist/),
worst first in each. Three sections have no check yet (logs and auditing, pod
placement, admission controllers); the tab says so and what to review
yourself. Runtime isn't part of the checklist: what Falco catches is on
**Detections**.

Each row shows the check's name, what it catches, its ATT&CK technique and how many of its findings are
open. Open one to see:

- **What it is**: the Kubernetes setting or object, in plain words;
- **How Daalu checks it**: what the scan reads and what it flags;
- **The rule**: the exact condition the scanner tests;
- **What the fix does · Daalu runs it** or **What to do · You**;
- **The attack it enables**: the technique's ID, name and tactic, what it
  means in a cluster, and **Read T… on attack.mitre.org**;
- the CIS section, and **Show them in Attack surface** to list the check's
  open findings.

**ATT&CK** is MITRE's public catalogue of how real attackers behave. A
technique ID names one attacker move: T1611 is "Escape to Host", breaking out
of a container onto the node. A finding tagged T1611 doesn't mean an attack
happened; it means the problem makes that move possible. A runtime detection
from Falco carries technique IDs too, and there they describe something that
did happen (chapter 60).

---

## The posture score

```
score = 100 − 15 × critical − 7 × high − 3 × medium − 1 × low
```

counted over open findings, and never below 0. Accepted risks don't count.
Findings in system namespaces do. The Overview score covers all your
connected clusters together.

The score is a simple, visible heuristic for tracking direction over time.
It is not a compliance grade and it doesn't weigh how reachable a problem
is. Seven critical findings are enough to bring it to 0.

**How it adds up.** Each open finding takes its weight off 100: 15 for a
critical, 7 for a high, 3 for a medium, 1 for a low. A cluster with 2
critical, 3 high and 4 medium findings scores
100 − (2 × 15 + 3 × 7 + 4 × 3) = 100 − 63 = **37**.

Each finding counts separately, so one workload can cost a lot: a DaemonSet
that mounts five sensitive host paths is five critical findings. A cluster
that runs virtual machines or GPUs usually has many of these, because
components like the hypervisor, the virtual switch and the GPU driver need
node access to work. Such a cluster with 108 critical, 19 high, 53 medium
and 79 low findings loses 15 × 108 + 7 × 19 + 3 × 53 + 1 × 79 = 1,991
points, so its score is 0, far below the floor. To move the score, fix
what you can and **Accept risk** on the privileges a component really
needs, with the reason. Findings in system namespaces still count: only
closing or accepting a finding takes its points back.

### What Daalu checks

| Finding | Severity | Daalu can fix it |
|---|---|---|
| Privileged container | critical | Yes: turns privileged off for that container |
| Host path mount of a sensitive node path (`/`, `/etc`, the container runtime socket, kubelet files, and so on) | critical | No |
| Shares the host's process, IPC or network namespace | high | Yes: turns the sharing off |
| ClusterRoleBinding granting cluster-admin to a non-system account | critical | Yes: revokes the binding (keeps a backup) |
| ClusterRole allowing every verb on every resource | high | No |
| Service exposed outside the cluster (NodePort or LoadBalancer); critical if it exposes SSH, a database, the Kubernetes or kubelet API, a dashboard and similar | high or critical | Yes: makes it cluster-internal |
| Cluster-wide service-account token mounted into pods that may not need it | medium | Yes: stops mounting the token |
| A literal secret in an environment variable (the value is never shown) | high | No |
| May run as root | medium | No |
| Allows privilege escalation | low | Yes |
| No CPU or memory limits | low | No |
| Unpinned image (no tag, or `:latest`) | low | No |
| Namespace with no NetworkPolicy | medium | Yes: applies a default-deny ingress policy |

Daalu checks Deployments, StatefulSets, DaemonSets and pods created without
a controller. Fixes change the Deployment, StatefulSet or DaemonSet, so a
replaced pod doesn't undo them. Pods created without a controller can't be
patched, so their findings are always manual.

---

## How fixes go through your autonomy policy

**Propose fix** never changes your cluster directly. It creates the change
as an action on a security alert, and your autonomy policy decides what
happens next, exactly as it does for any other fix the AI proposes:

| Policy decision | What you see |
|---|---|
| `approve` (the default) | "Fix proposed. It's waiting for approval on its alert." An approve card appears on the alert and in **Needs you**. |
| `auto` | "Fix is running under your autonomy policy." It runs and is checked, like an approved fix. |
| `deny` | "Your autonomy policy refused this fix:" followed by the policy's reason. Nothing is created. |

The security fixes use these tool names in your policy: `patch_resource`
(most posture fixes), `revoke_cluster_role_binding`, `apply_default_deny`,
and, for containment, `isolate_pod` and `release_pod_isolation`. A rule
that matches them works like any other rule (chapter 52). Two changes need
particular care:

- **`apply_default_deny`** blocks all incoming traffic to a namespace that
  another NetworkPolicy doesn't allow. It closes lateral movement, and it can
  also cut a service off from its clients. Keep it on approval and check
  what talks to the namespace first.
- **`revoke_cluster_role_binding`** removes access. Daalu keeps a copy of
  the binding in the action's result so it can be put back, but an
  application that relied on it will fail until then. A two-approver rule is
  a good fit.

**Verification.** After a fix runs, the next scan checks the finding. If it
is gone the finding moves to **Closed** and its alert closes. If it is still
there, it stays open.

---

## Accepting a risk

Some findings are deliberate: a monitoring agent that must run privileged,
or a load balancer you meant to expose. **Accept risk…** asks "Why is this
acceptable? Recorded with your name in the audit log." Write a reason (at
least three characters) and click **Accept: stop counting it in the
score**.

The finding moves to **Accepted**, stops counting toward the score, and the
acceptance (who, when, why) is recorded in the audit log (chapter 56). It
stays accepted on later scans. **Reopen** puts it back in the score.

Accept a risk only when you have decided to live with it. To silence a
finding you plan to fix later, leave it open: the score is meant to show it.

---

## Related chapters

- [60. Runtime detection and response](60-runtime-detection-and-response.md)
- [61. Security reports](61-security-reports.md)
- [52. Setting your autonomy policy](../09-ai-operations-maturity/52-setting-your-autonomy-policy.md)
- [56. The audit log](../09-ai-operations-maturity/56-audit-log.md)
- [20. Alerts and incident response](../04-feature-walkthroughs/20-alerts-and-incidents.md)
- [14. Cluster federation](../03-core-concepts/14-cluster-federation.md): connecting the clusters Daalu scans

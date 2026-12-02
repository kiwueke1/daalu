# 61. Security reports

This chapter covers the security report: where to find it, what each number
means and where it comes from, how to share it, what the audit-chain line
tells you, and what the report is not. The same numbers appear on the
Security page's Overview tab (chapter 59).

Find it on the **Security** page, **Report** tab (sidebar: **Respond →
Security**).

---

## The Report tab

Choose a window of **7 days**, **30 days** or **90 days**. The tab shows the
report as a short paragraph followed by a table of response actions:

> Posture **72 / 100**, from 58 at the start of the window. 9 open findings
> (1 critical, 2 high), 6 closed, 2 risks accepted. 3 detections, 2
> contained; median time to detect 4 s, to contain 21 s. 5 response
> actions, 2 automatic under policy. Audit chain **intact (1,204 events)**.

(Example figures.) The report is built when you open it, from what Daalu has
recorded; nothing is cached.

---

## What each number means

### Posture

| Item | Meaning |
|---|---|
| **Posture** *N* / 100 | The score **now**, across all your clusters: 100 minus 15 per critical, 7 per high, 3 per medium and 1 per low open finding, never below 0. Accepted risks don't count. |
| **from** *N* **at the start of the window** | The score after the first scan in the window. With several clusters, each scan scores its own cluster, so this is the first cluster scanned. |
| **open findings** | Findings the last scans still see, with how many are critical and high. |
| **closed** | Findings that a scan in this window no longer saw: fixed, by Daalu or by anyone else. |
| **risks accepted** | Findings someone has accepted, with a reason, at any time (not only in this window). |

### Detections and response

| Item | Meaning |
|---|---|
| **detections** | Security alerts raised in the window. This includes Falco runtime detections, **New exposure** alerts from scans, and alerts created when someone used **Propose fix**. |
| **contained** | Detections where Daalu isolated the pod or scaled the workload down. |
| **median time to detect** | For each detection: how long from the moment the event happened (Falco's own timestamp for runtime detections, or the moment the scan reported it) to the alert being raised in Daalu. Half of detections were faster than this. |
| **median time to contain** | For each contained detection: how long from the alert to the isolation (or scale-down) actually running. If isolation waited for approval, this includes the time it took someone to approve. |
| **response actions** | Security changes proposed on these alerts, and how many ran automatically under your policy. A change your policy refused isn't counted here; it is in the audit log. |

How to read the two medians:

- **Time to detect** for scan-based alerts is close to zero, because the
  scan reports the problem the moment it finds it. It doesn't include the
  time the exposure existed before that scan (up to 15 minutes). Runtime
  detections give the meaningful number.
- **Time to contain** is your team's response time when isolation needs
  approval, and Daalu's when your policy lets it run on its own. The
  response actions table tells you which.
- Both show **n/a** when there's nothing to measure in the window.

### The response actions table

One row per action, oldest first:

| Column | Meaning |
|---|---|
| **Tool** | The change, such as `isolate_pod`, `patch_resource` or `revoke_cluster_role_binding`. |
| **Target** | The namespace, pod or resource it acts on. |
| **Decided by** | `policy <rule> (auto)` when it ran automatically under that policy rule; otherwise the policy decision, such as `approve`. |
| **Status** | pending, approved, executed, rejected or failed. |
| **Verified** | Whether the check after it ran passed: yes, no, or — if it hasn't run. |

"Executed" means the change was applied. For isolation, it doesn't prove
your network plugin enforces it; see chapter 60.

---

## The audit-chain line

Everything Daalu's AI reads, proposes and runs, every approval, every
accepted risk and every scan is written to a tamper-evident audit log
(chapter 56): each entry carries a fingerprint of the one before it. Each
time the report is built, Daalu checks the **whole** log, not just the
window:

| Report says | Meaning |
|---|---|
| **intact** (*N* events) | Every entry is in sequence and unchanged since it was written. |
| **broken** at event *N* | An entry is missing or was changed after it was written. Treat the record from that point as unreliable and contact Daalu support. |
| **not verified** | The check couldn't run. Try again; if it persists, contact support. |

This is what lets you hand the report to someone else: every action it
lists can be traced, entry by entry, in the audit log, and the report tells
them whether that log is intact.

---

## Sharing the report

- **Copy Markdown** copies the report to your clipboard as Markdown: a
  summary table, the top open risks (with ATT&CK technique and whether the
  fix is one click or manual), the detections, the response actions, and the
  audit-chain result. Paste it into a ticket, a wiki page or a chat channel.
- **Download .md** saves the same text as
  `security-report-<days>d-<date>.md`.

Both use the window you selected.

There is no scheduled e-mail of the security report yet. To share it
regularly, download it on a schedule that suits your review cycle, or ask
Daalu support about automating it with an access token (chapter 37).

---

## What the report is not

- **Not a compliance attestation.** The checks are inspired by the CIS
  Kubernetes Benchmark and mapped to MITRE ATT&CK, and the report says so in
  its footer. It doesn't run the full benchmark and doesn't certify
  anything. Use it as evidence of practice alongside your compliance
  process, not instead of it.
- **Not a vulnerability scan of your images.** It doesn't look for known
  CVEs in your container images.
- **Not complete runtime coverage.** Runtime detections depend on Falco
  running on your nodes and the rules it has; without Falco, the report only
  covers posture.
- **Not proof that an attack was stopped.** It shows what was detected, how
  fast, and what was done. "Contained" means the isolation was applied.

---

## Related chapters

- [59. Security overview](59-security-overview.md)
- [60. Runtime detection and response](60-runtime-detection-and-response.md)
- [56. The audit log](../09-ai-operations-maturity/56-audit-log.md)
- [23. Reports](../04-feature-walkthroughs/23-reports.md)
- [37. Personal access tokens](../06-advanced-topics/37-personal-access-tokens.md)

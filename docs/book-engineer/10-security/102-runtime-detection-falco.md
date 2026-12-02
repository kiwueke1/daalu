# 102. Runtime detection with Falco

This chapter covers how runtime detections reach Daalu: installing Falco and
falcosidekick with the shipped Helm values, the ingest endpoint and how it
authenticates, how a falcosidekick payload is normalized into a
`security.threat.detected` event, the priority mapping, the custom rules
Daalu ships, how to verify the path end to end, the kernel requirements for
the eBPF probe, and troubleshooting. What happens *after* the event (the
alert and the containment playbook) is chapter 103.

Code: `src/daalu_automation/deploy_assets/security/falco-values.yaml`,
`src/daalu_automation/api/routers/security.py:302` (`ingest_falco`),
`src/daalu_automation/modules/security/falco.py`,
`src/daalu_automation/api/main.py:132` (auth-gate exemption),
`src/daalu_automation/api/deps.py:151` (`verify_ingest_key`).

---

## The path

```
syscall ─► Falco rule match ─► falcosidekick (minimumpriority: warning)
        ─► POST https://<daalu>/api/v1/security/ingest/falco?cluster=<name>
           header X-Daalu-Key: <tenant ingest key>
        ─► verify_ingest_key → tenant
        ─► falco.normalize()  (drop below Warning, clip fields, MITRE tags)
        ─► publish(security.threat.detected)  → SecurityAgent.on_threat
```

Falco runs in the customer's cluster as a DaemonSet. falcosidekick is the
forwarder; Daalu uses its generic `webhook` output, so no Daalu component is
needed in the cluster for detections. Clusters connected over the tunnel post
to the hub's public URL. A self-hosted Daalu in the same cluster can post to
the in-cluster API Service.

---

## Installing Falco

The values file is `src/daalu_automation/deploy_assets/security/falco-values.yaml`.
It sets:

| Key | Value | Why |
|---|---|---|
| `driver.kind` | `modern_ebpf` | CO-RE eBPF probe, no kernel module or headers to build |
| `tty` | `true` | Unbuffered output so alerts aren't held in a buffer |
| `falcosidekick.enabled` | `true` | Deploys the forwarder |
| `falcosidekick.config.webhook.address` | `""` | Set at install time |
| `falcosidekick.config.webhook.customheaders` | `""` | Set at install time: `X-Daalu-Key:<key>` |
| `falcosidekick.config.webhook.minimumpriority` | `warning` | Same floor as Daalu's normalizer |
| `customRules.daalu-rules.yaml` | see below | Raises two stock rules to CRITICAL, adds the mining-pool rule |

Install:

```bash
helm repo add falcosecurity https://falcosecurity.github.io/charts
helm repo update

helm upgrade --install falco falcosecurity/falco -n falco --create-namespace \
  -f src/daalu_automation/deploy_assets/security/falco-values.yaml \
  --set falcosidekick.config.webhook.address="https://daalu.example.com/api/v1/security/ingest/falco?cluster=<integration-name>" \
  --set falcosidekick.config.webhook.customheaders="X-Daalu-Key:<tenant ingest key>"
```

* `<integration-name>` must equal the name of the cluster's `kubernetes`
  integration in Daalu. It is copied into the event payload and the alert
  metadata as `cluster`, and `alert_chat._cluster_for_alert`
  (`alert_chat.py:380`) uses it to point the evidence reads and
  `isolate_pod` at the right cluster. Leave `?cluster=` off only for a
  tenant with a single cluster: an empty cluster means "the tenant's
  sole/first cluster".
* Self-hosted Daalu in the same cluster:
  `http://daalu-api.<namespace>.svc:8000/api/v1/security/ingest/falco?cluster=<name>`.
* `--set` splits on commas, so the values must not contain any. If you add
  more headers, use a values file instead of `--set`.

### The ingest key

The key is the tenant's ingest key, the same one `POST /api/v1/events` uses.
Only its SHA-256 is stored (`tenants.ingest_api_key_hash`). It is issued when
a tenant is created and can be rotated by a superuser with
`POST /api/v1/tenants/{tenant_id}/rotate-ingest-key`, which returns the new
cleartext key once. **Rotation invalidates the old key immediately** for
every sender of that tenant (event shims and Falco alike), so update the
`falco-falcosidekick` configuration in the same change window:

```bash
helm upgrade falco falcosecurity/falco -n falco --reuse-values \
  --set falcosidekick.config.webhook.customheaders="X-Daalu-Key:<new key>"
```

There is no customer-facing page for the key; customers get it from support.

---

## The ingest endpoint

`POST /api/v1/security/ingest/falco` (`security.py:302`):

* **Auth.** The path is exempt from the session/Bearer auth gate for `POST`
  only (`main.py:132`, `:161`), exactly like `POST /events`. The route
  depends on `verify_ingest_key`, which hashes `X-Daalu-Key` and looks up a
  non-deleted tenant. Missing key: 401 `missing X-Daalu-Key`. Unknown key:
  401. It never falls open. Any tenant id in the body is ignored.
* **Query.** `cluster` (default `""`, max 128 chars).
* **Body.** One falcosidekick object, or a JSON list of them. Non-JSON is
  400 `body must be JSON`. At most the first **100** items of a list are
  processed.
* **Response.** `202 {"accepted": n, "dropped": m}`. `dropped` is
  everything not published: items below Warning, items that aren't objects,
  and items past the first 100.

Each accepted item is published to the event bus immediately; nothing about a
dropped item is stored or logged.

---

## Normalization

`falco.normalize` (`falco.py:46`) turns one payload into an
`EventEnvelope` with `type="security.threat.detected"`, `module="security"`,
`source="falco"`, or returns `None`.

### Priority mapping

`PRIORITY_SEVERITY` (`falco.py:25`), case-insensitive:

| Falco priority | Daalu severity |
|---|---|
| Emergency, Alert, Critical | `critical` |
| Error, Warning | `warning` |
| Notice, Informational, Debug, anything else | dropped |

The event severity becomes the alert severity (`agent.py:96`), which is what
`match.severities` in the autonomy policy sees. A policy rule that
auto-isolates on `severities: [critical]` therefore acts on Emergency, Alert
and Critical Falco rules only.

### Payload

| Field | From |
|---|---|
| `rule` | `rule` (default `Falco alert`) |
| `priority` | `priority` as sent |
| `alert_name` | `falco: <rule>` (used by alert dedup) |
| `namespace`, `pod` | `output_fields["k8s.ns.name"]`, `["k8s.pod.name"]` |
| `container` | `container.name` |
| `image` | `container.image.repository` |
| `process`, `cmdline` | `proc.name`, `proc.cmdline` |
| `user` | `user.name` |
| `file` | `fd.name` |
| `node` | top-level `hostname` |
| `cluster` | the `?cluster=` query |
| `mitre` | tags matching `^T\d{4}(\.\d{3})?$`, sorted, de-duplicated |
| `tactics` | tags starting `mitre_`, with the prefix removed |
| `falco_time` | top-level `time` (used for time-to-detect, chapter 104) |
| `output` | top-level `output` |

Every string is clipped to 512 characters plus an ellipsis (`_clip`,
`falco.py:37`). Every field except `priority` and `rule` comes from the
workload, which means from the attacker. It stays data in the payload; the
agent frames it as untrusted (chapter 105).

The summary is `<rule> (<namespace>/<pod>)`, or `<rule> (<hostname>)` for a
host-level event with no pod. A detection without a pod raises an alert but
skips containment, since there is nothing to isolate.

---

## Custom rules

`customRules.daalu-rules.yaml` in the values file:

| Rule | Change | Why |
|---|---|---|
| `Terminal shell in container` | Priority replaced with `CRITICAL` (stock: NOTICE, which Daalu would drop) | A shell in a production container is usually the first thing an intruder gets |
| `Read sensitive file untrusted` | Priority replaced with `CRITICAL` | Reading `/etc/shadow` and similar is credential theft |
| `Contact K8S API Server From Container` | Priority replaced with `CRITICAL` (stock: NOTICE) | A pod calling the API server with its mounted service-account token is how an intruder reads Secrets and spreads. Operators and controllers that call the API legitimately will also trip it: add them to Falco's `user_known_contact_k8s_api_server_activities` macro |
| `Outbound connection to crypto mining pool port` (new) | `connect` syscall returning, in a container, IP socket, remote port in `daalu_miner_ports`; CRITICAL; tags `container, network, mitre_impact, T1496` | Miners pay for most cluster compromises, and GPU nodes are the prize |

`daalu_miner_ports`: 3333, 3334, 3335, 3336, 3357, 4444, 5555, 5556, 5588,
5730, 6099, 6666, 7777, 7778, 8333, 8888, 8899, 9332, 9999, 14433, 14444,
45560, 45700. Some of these (8888, 9999, 5555) are also common for ordinary
services; expect false positives if your workloads dial them, and add an
exception in your own rules file rather than editing the shipped list.

The two `override: priority: replace` blocks need a Falco version that
supports rule overrides (0.36 or later). On an older Falco the rules file
fails to load; check the Falco pod logs.

Because the shell and sensitive-file rules are CRITICAL, a policy that
auto-isolates critical detections will isolate a pod the moment someone runs
`kubectl exec -it ... sh` in it. That is intended for production. For
namespaces where people debug interactively, either scope the auto rule by
`namespaces`/`clusters` (chapter 103) or add Falco exceptions.

---

## Verifying end to end

1. **Ingest alone.** Post a synthetic detection with the tenant key. Use a
   pod that exists, or the evidence reads will fail (harmlessly).

   ```bash
   curl -s -X POST "https://daalu.example.com/api/v1/security/ingest/falco?cluster=<name>" \
     -H "X-Daalu-Key: $DAALU_INGEST_KEY" -H 'Content-Type: application/json' \
     -d '{"priority":"Critical","rule":"Terminal shell in container",
          "time":"2026-12-02T10:00:00.000Z","hostname":"node-1",
          "tags":["container","mitre_execution","shell","T1059"],
          "output_fields":{"k8s.ns.name":"shop","k8s.pod.name":"web-7d9f8-abcde",
                           "container.name":"web","proc.name":"sh","proc.cmdline":"sh -i"}}'
   # {"accepted":1,"dropped":0}
   ```

   A `Notice` priority returns `{"accepted":0,"dropped":1}`. falcosidekick's
   own test event (`POST /test` on the sidekick service) is Debug priority,
   so it is dropped too and is not a useful test of this path.

2. **Real detection.** Exec into a test pod:

   ```bash
   kubectl -n <ns> exec -it <pod> -- sh -c 'cat /etc/shadow; exit'
   ```

   Within seconds you should see, in order: a Falco log line, a
   falcosidekick log line reporting a successful webhook post (HTTP 202), an alert titled
   `Security: Terminal shell in container` on the Security page's
   Detections tab, and on the alert the evidence reads and an `isolate_pod`
   card or automatic run.

3. **Faultbox.** `faults/recipes/security/intruder-reads-shadow.yaml` and
   `miner-in-demo.yaml` do steps 2 and the miner case reproducibly;
   `stolen-sa-token.yaml` (a pod calling the API server with its mounted token) and
   `exposed-job-api-miner.yaml` (an exposed job API whose job dials a pool port) cover
   the other two runtime rules.

---

## Kernel and BTF requirements

The `modern_ebpf` driver is CO-RE: it needs a kernel with BTF type
information exposed at `/sys/kernel/btf/vmlinux` and recent enough eBPF
support (Falco documents 5.8 or later). Most distribution kernels since 2021
qualify. Check a node with:

```bash
ls -l /sys/kernel/btf/vmlinux && uname -r
```

If it is missing, Falco's pods crash-loop with a driver error. Options are
the classic `ebpf` probe or the kernel module (`driver.kind`), both of which
need matching kernel headers or a prebuilt driver; that is outside what the
shipped values cover. Falco also needs privileges to load eBPF programs; on
clusters with strict Pod Security admission, the `falco` namespace must allow
privileged pods. Note that Daalu's own posture scan will then report
Falco's DaemonSet (privileged, host mounts) unless the `falco` namespace is
treated as system, which it is not today: accept those findings with a
reason.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| falcosidekick logs a 401 from the webhook | Wrong or rotated key, or the header string is malformed | The header must be exactly `X-Daalu-Key:<key>` in `customheaders`. Re-run `helm upgrade` with the current key. |
| `202` but no alert appears | The event was dropped (`accepted: 0`), or the agent runner is down | Check the response body; check `daalu-agents` logs for `security.threat.detected`. |
| Shell detections never arrive | The custom rules file didn't load (override unsupported), so the shell rule is still NOTICE and is filtered out by `minimumpriority: warning` | Falco pod logs at startup; upgrade Falco. |
| Alert arrives but evidence reads say pod not found, or isolation hits the wrong cluster | `?cluster=` missing or not equal to the integration name | Fix the webhook address. |
| A second replica of the same Deployment triggering the same rule is not isolated | Alert dedup: the fingerprint uses `alert_name`, namespace and the pod's base name, so the second pod's event is a re-fire of the open alert, and the playbook only runs on the first occurrence (`agent.py:106`) | Isolate the other pod from the alert chat (`isolate_pod` on that pod name), or resolve the first alert first. Known gap. |
| Falco pods crash-loop | No BTF, or privileges refused | See the kernel section. |
| Burst of identical alerts | Not expected: re-fires of an open alert increase its occurrence count instead | Check the alert's occurrences. |

---

## Related chapters

* [100. Security operations: overview](100-security-operations-overview.md)
* [103. Response and containment](103-response-and-containment.md): what the agent does with the event
* [104. The security report and metrics](104-security-report-and-metrics.md): how `falco_time` becomes time to detect
* [105. Securing the AI agent](105-securing-the-ai-agent.md): why every payload field is untrusted
* [56. Auth flows in depth](56-auth-flows.md)

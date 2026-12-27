"use client";

import { Suspense, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, Copy, Download, ExternalLink, RefreshCw, ShieldAlert, X } from "lucide-react";
import {
  api,
  type SecurityCheck,
  type SecurityDetection,
  type SecurityFinding,
  type SecurityOverview,
  type SecurityPending,
  type SecurityReport,
  type SecurityResponseAction,
  type SecurityTechnique,
} from "@/lib/api";
import { errorText } from "@/lib/errors";
import { LoadState } from "@/components/ui/load-state";
import { Accordion, AccordionItem } from "@/components/ui/accordion";
import { Button } from "@/components/ui/button";
import { TabBar, TabPanel, useUrlTab } from "@/components/ui/tabs";
import { useToast } from "@/components/ui/toast";
import {
  Chip,
  ErrorNote,
  PageHeader,
  Segmented,
  WINDOW_OPTIONS,
  fmtDateTime,
  type Tone,
} from "@/components/aiops/ui";

/**
 * /security — what an attacker would find (posture), what's attacking now
 * (detections), what the AI did about it, and the report. Plan:
 * docs/plans/security. Every fix goes through the autonomy policy; the page
 * only proposes.
 */

const TAB_IDS = ["overview", "surface", "detections", "report", "checks"] as const;
type Tab = (typeof TAB_IDS)[number];

// Same key as the sidebar badge, so they share one fetch.
const SECURITY_OVERVIEW_KEY = ["security-overview"] as const;

const SEV_TONE: Record<string, Tone> = {
  critical: "critical",
  high: "warning",
  warning: "warning",
  medium: "muted",
  low: "muted",
  info: "muted",
};

/** One sentence per write tool: what happens when it runs. */
const FIX_SAYS: Record<string, (i: Record<string, unknown>) => string> = {
  patch_resource: (i) => {
    const patch = JSON.stringify(i.patch ?? {});
    if (i.kind === "Service" && patch.includes("ClusterIP"))
      return `Changes Service ${i.namespace}/${i.name} to ClusterIP, so it stops answering outside the cluster. Reach it through an Ingress with TLS and login, or kubectl port-forward.`;
    return `Patches ${i.kind} ${i.namespace}/${i.name} so its pods restart without the risky setting. A rolling restart follows.`;
  },
  revoke_cluster_role_binding: (i) =>
    `Deletes ClusterRoleBinding ${i.name}. The full object is saved in the result first, so undo is one kubectl apply.`,
  apply_default_deny: (i) =>
    `Adds a default-deny NetworkPolicy to namespace ${i.namespace}: pods only talk where another policy allows it. Needs an enforcing CNI (Cilium, Calico).`,
  isolate_pod: (i) =>
    `Cuts pod ${i.namespace}/${i.pod} off the network (in and out) with a NetworkPolicy. The pod keeps running for forensics; release reverses it.`,
  scale_deployment: (i) => `Scales ${i.namespace}/${i.name} to ${i.replicas} replicas.`,
  delete_pod: (i) => `Deletes pod ${i.namespace}/${i.name}.`,
};

/** Short headline for a pending write: the verb and its target. */
const FIX_TITLE: Record<string, (i: Record<string, unknown>) => string> = {
  patch_resource: (i) => `Patch ${i.kind} ${i.namespace}/${i.name}`,
  revoke_cluster_role_binding: (i) => `Revoke ClusterRoleBinding ${i.name}`,
  apply_default_deny: (i) => `Default-deny namespace ${i.namespace}`,
  isolate_pod: (i) => `Isolate pod ${i.namespace}/${i.pod}`,
  scale_deployment: (i) => `Scale ${i.namespace}/${i.name} to ${i.replicas}`,
  delete_pod: (i) => `Delete pod ${i.namespace}/${i.name}`,
};

function fixSentence(tool?: string, input?: Record<string, unknown>): string {
  if (!tool) return "";
  const f = FIX_SAYS[tool];
  return f ? f(input ?? {}) : `Runs ${tool}.`;
}

function ago(iso: string | null | undefined): string {
  if (!iso) return "never";
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}

function secs(v: number | null | undefined): string {
  if (v === null || v === undefined) return "—";
  if (v < 120) return `${v < 10 ? v.toFixed(1).replace(/\.0$/, "") : Math.round(v)} s`;
  if (v < 7200) return `${(v / 60).toFixed(1)} min`;
  return `${(v / 3600).toFixed(1)} h`;
}

function target(input: Record<string, unknown>): string {
  return ["namespace", "pod", "name"]
    .map((k) => input[k])
    .filter(Boolean)
    .join("/");
}

export default function SecurityPage() {
  return (
    <Suspense fallback={null}>
      <SecurityInner />
    </Suspense>
  );
}

function SecurityInner() {
  const [tab] = useUrlTab<Tab>(TAB_IDS, "overview");
  const router = useRouter();
  const pathname = usePathname();
  const sp = useSearchParams();
  // ?check= opens one check on the Checks tab, or filters Attack surface to the
  // findings it produced. Switching tabs by hand clears it.
  const check = sp.get("check");
  const go = (t: Tab, checkId?: string | null) => {
    const params = new URLSearchParams(Array.from(sp.entries()));
    params.set("tab", t);
    if (checkId) params.set("check", checkId);
    else params.delete("check");
    router.replace(`${pathname}?${params.toString()}`, { scroll: false });
  };
  const qc = useQueryClient();
  const toast = useToast();
  const checks = useQuery({
    queryKey: ["security-checks"],
    queryFn: () => api.security.checks(),
    staleTime: 60_000,
  });

  const overview = useQuery({
    queryKey: SECURITY_OVERVIEW_KEY,
    queryFn: () => api.security.overview(),
    refetchInterval: 30_000,
  });
  const findings = useQuery({
    queryKey: ["security-findings", "open"],
    queryFn: () => api.security.findings({ status: "open" }),
  });

  const scan = useMutation({
    mutationFn: () => api.security.scan(),
    onSuccess: (scans) => {
      const opened = scans.reduce((n, s) => n + s.opened, 0);
      const resolved = scans.reduce((n, s) => n + s.resolved, 0);
      const failed = scans.filter((s) => s.status !== "ok");
      if (failed.length) toast.error(`Scan failed on ${failed.map((s) => s.cluster || "the default cluster").join(", ")}.`);
      else toast.success(`Scan done: ${opened} new, ${resolved} closed.`);
      qc.invalidateQueries({ queryKey: ["security-findings"] });
      qc.invalidateQueries({ queryKey: SECURITY_OVERVIEW_KEY });
      qc.invalidateQueries({ queryKey: ["security-report"] });
    },
    onError: (e) => toast.error(errorText(e)),
  });

  const o = overview.data;
  const pending = o?.pending?.length ?? 0;
  const openCount = findings.data?.length;

  return (
    <div className="space-y-6 max-w-[1200px]">
      <PageHeader
        icon={ShieldAlert}
        title="Security"
        actions={
          <div className="flex flex-col items-start sm:items-end gap-1 max-w-xs">
            <span className="text-xs text-muted sm:text-right">
              Reads every workload, Service, role binding and NetworkPolicy now. Changes nothing.
            </span>
            <Button
              size="sm"
              icon={<RefreshCw className="h-3.5 w-3.5" aria-hidden />}
              pending={scan.isPending}
              onClick={() => scan.mutate()}
            >
              Scan now
            </Button>
          </div>
        }
      >
        {o
          ? o.last_scan
            ? `Last scan ${ago(o.last_scan.finished_at ?? o.last_scan.started_at)}${
                o.last_scan.cluster ? ` on ${o.last_scan.cluster}` : ""
              }. Runtime detections arrive from Falco as they happen.`
            : "No scan yet. Scan now, or wait for the scheduled scan (every 15 minutes)."
          : "What an attacker would find, what's attacking now, and what was done about it."}
      </PageHeader>

      <TabBar<Tab>
        ariaLabel="Security sections"
        active={tab}
        onChange={(t) => go(t)}
        tabs={[
          { id: "overview", label: "Overview" },
          {
            id: "surface",
            label: "Attack surface",
            shortLabel: "Surface",
            badge: openCount ? `${openCount} open` : undefined,
          },
          {
            id: "detections",
            label: "Detections",
            badge: pending ? `${pending} to approve` : undefined,
            badgeTone: "accent",
          },
          { id: "report", label: "Report" },
          { id: "checks", label: "Checks", badge: checks.data ? String(checks.data.length) : undefined },
        ]}
      />

      <TabPanel id={tab}>
        {tab === "overview" && <OverviewTab q={overview} />}
        {tab === "surface" && (
          <SurfaceTab
            q={findings}
            checks={checks.data}
            checkFilter={check}
            onClearCheck={() => go("surface")}
            openCheck={(id) => go("checks", id)}
          />
        )}
        {tab === "detections" && <DetectionsTab pending={o?.pending ?? []} />}
        {tab === "report" && <ReportTab />}
        {tab === "checks" && (
          <ChecksTab q={checks} openId={check} showFindings={(id) => go("surface", id)} showDetections={() => go("detections")} />
        )}
      </TabPanel>
    </div>
  );
}

// ── Overview ───────────────────────────────────────────────────────────

function OverviewTab({ q }: { q: ReturnType<typeof useQuery<SecurityOverview>> }) {
  const report = useQuery({
    queryKey: ["security-report", 7],
    queryFn: () => api.security.report(7),
  });
  const o = q.data;
  return (
    <LoadState query={q} loadingText="Reading your security posture…">
      {o && (
        <div className="space-y-6">
          <div className="grid gap-4 grid-cols-1 md:grid-cols-2 lg:grid-cols-3">
            <ScoreCard o={o} />
            <NeedsYouCard pending={o.pending} />
            <div className="rounded-2xl border border-line bg-bg-card p-5">
              <div className="text-[11px] uppercase tracking-wider text-muted">Response, last 7 days</div>
              <dl className="mt-2 divide-y divide-line text-sm">
                <Row k="Median time to detect" v={secs(o.metrics.mttd_s)} />
                <Row k="Median time to contain" v={secs(o.metrics.time_to_contain_s)} />
                <Row k="Detections" v={`${o.metrics.detections} · ${o.metrics.contained} contained`} />
                <Row
                  k="Actions run automatically"
                  v={o.metrics.actions ? `${o.metrics.auto_actions} of ${o.metrics.actions}` : "—"}
                />
              </dl>
            </div>
          </div>

          <section aria-labelledby="latest-detections">
            <h2 id="latest-detections" className="text-sm font-semibold text-muted mb-2">
              Latest detections
            </h2>
            <LoadState
              query={report}
              empty={!report.data?.detections.length}
              emptyTitle="No detections in the last 7 days"
              emptyHint="Falco runtime alerts and new critical exposures between scans show up here."
            >
              {report.data && (
                <div className="rounded-2xl border border-line bg-bg-card divide-y divide-line">
                  {report.data.detections.slice(0, 5).map((d) => (
                    <DetectionRow key={d.id} d={d} actions={actionsFor(report.data!, d.id)} />
                  ))}
                </div>
              )}
            </LoadState>
          </section>
        </div>
      )}
    </LoadState>
  );
}

function Row({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex items-center justify-between gap-3 py-2">
      <dt className="text-fg/80">{k}</dt>
      <dd className="font-semibold tabular-nums">{v}</dd>
    </div>
  );
}

function ScoreCard({ o }: { o: SecurityOverview }) {
  const w = o.weights;
  const tone: Tone = o.counts.critical ? "critical" : o.counts.high ? "warning" : "accent";
  return (
    <div className="rounded-2xl border border-line bg-bg-card p-5 min-w-0">
      <div className="text-[11px] uppercase tracking-wider text-muted">Posture score</div>
      <div className="mt-1 flex items-baseline gap-1">
        <span className="text-4xl font-bold tabular-nums">{o.score}</span>
        <span className="text-muted font-semibold">/ 100</span>
      </div>
      <div className="mt-2 flex flex-wrap gap-1.5">
        {(["critical", "high", "medium", "low"] as const).map((s) => (
          <Chip key={s} tone={o.counts[s] ? SEV_TONE[s] : "muted"}>
            {o.counts[s]} {s}
          </Chip>
        ))}
      </div>
      <p className="text-xs text-muted mt-2">
        100 − {w.critical} per critical − {w.high} per high − {w.medium} per medium − {w.low} per low,
        over open findings. Accepted risks don&apos;t count.
      </p>
      <Sparkline points={o.trend} tone={tone} />
    </div>
  );
}

function Sparkline({ points, tone }: { points: { at: string; score: number }[]; tone: Tone }) {
  if (points.length < 2) {
    return <p className="text-xs text-muted mt-3">The trend appears after two scans.</p>;
  }
  const W = 300;
  const H = 56;
  const step = W / (points.length - 1);
  const y = (s: number) => H - 4 - (s / 100) * (H - 8);
  const line = points.map((p, i) => `${(i * step).toFixed(1)},${y(p.score).toFixed(1)}`).join(" ");
  const first = points[0];
  const last = points[points.length - 1];
  const c = tone === "critical" ? "var(--critical)" : tone === "warning" ? "var(--warning)" : "var(--accent)";
  return (
    <figure className="mt-3">
      <svg
        viewBox={`0 0 ${W} ${H}`}
        className="w-full h-14"
        role="img"
        aria-label={`Score over the last 7 days, from ${first.score} to ${last.score}`}
        preserveAspectRatio="none"
      >
        <polygon points={`0,${H} ${line} ${W},${H}`} style={{ fill: `color-mix(in srgb, ${c} 12%, transparent)` }} />
        <polyline points={line} fill="none" style={{ stroke: c }} strokeWidth={2} vectorEffect="non-scaling-stroke" />
      </svg>
      <figcaption className="flex justify-between text-xs text-muted mt-1">
        <span>
          {first.score} · {fmtDateTime(first.at)}
        </span>
        <span>{last.score} · latest</span>
      </figcaption>
    </figure>
  );
}

function NeedsYouCard({ pending }: { pending: SecurityPending[] }) {
  const first = pending[0];
  if (!first) {
    return (
      <div className="rounded-2xl border border-line bg-bg-card p-5">
        <div className="text-[11px] uppercase tracking-wider text-muted">Needs you</div>
        <p className="text-sm mt-2">Nothing is waiting for your approval.</p>
        <p className="text-xs text-muted mt-1">
          Fixes and containment that your autonomy policy sends for approval appear here.
        </p>
      </div>
    );
  }
  return (
    <div
      className="rounded-2xl p-5"
      style={{
        background: "color-mix(in srgb, var(--accent) 6%, var(--bg-card))",
        border: "1px solid color-mix(in srgb, var(--accent) 45%, var(--line))",
      }}
    >
      <div className="text-[11px] uppercase tracking-wider text-accent">
        Needs you{pending.length > 1 ? ` · ${pending.length} waiting` : ""}
      </div>
      <p className="text-sm font-semibold mt-2 break-words">
        {FIX_TITLE[first.tool]?.(first.input) ?? first.tool}
      </p>
      {first.reason && <p className="text-sm mt-1">{first.reason}</p>}
      <p className="text-xs text-muted mt-1">{fixSentence(first.tool, first.input)}</p>
      <p className="text-xs font-semibold mt-2">
        {first.approvals_required > 1
          ? `${first.approvals_required} approvals required${
              first.policy_rule ? ` by rule ${first.policy_rule}` : ""
            }; ${first.approvals_given} of ${first.approvals_required} given.`
          : "One approval runs it."}
      </p>
      <Link
        href={`/alerts/${first.alert_id}`}
        className="mt-3 inline-flex items-center gap-1.5 h-8 px-3 rounded-lg bg-accent text-bg-base text-xs font-semibold motion-press"
      >
        Review and approve <ArrowRight className="h-3.5 w-3.5" aria-hidden />
      </Link>
    </div>
  );
}

function actionsFor(r: SecurityReport, alertId: string): SecurityResponseAction[] {
  return r.response.filter((a) => a.alert_id === alertId);
}

function responseSummary(d: SecurityDetection, acts: SecurityResponseAction[]): { text: string; tone: Tone } {
  if (acts.some((a) => a.status === "pending")) return { text: "Waiting for approval", tone: "warning" };
  if (d.contained_s !== null) {
    const auto = acts.some((a) => a.auto && a.tool === "isolate_pod");
    return { text: `Contained in ${secs(d.contained_s)}${auto ? " · auto" : ""}`, tone: "accent" };
  }
  if (d.status === "resolved") return { text: "Resolved", tone: "accent" };
  if (acts.some((a) => a.status === "failed")) return { text: "Action failed", tone: "critical" };
  return { text: d.status === "open" ? "Open" : d.status, tone: "muted" };
}

function DetectionRow({ d, actions }: { d: SecurityDetection; actions: SecurityResponseAction[] }) {
  const r = responseSummary(d, actions);
  const where = [d.namespace, d.pod].filter(Boolean).join("/");
  return (
    <div className="flex flex-wrap items-start gap-3 px-4 py-3">
      <Chip tone={SEV_TONE[d.severity] ?? "muted"}>{d.severity}</Chip>
      <div className="flex-1 min-w-[12rem]">
        <Link href={`/alerts/${d.id}`} className="text-sm font-semibold hover:underline underline-offset-2">
          {d.title}
        </Link>
        <div className="text-xs text-muted mt-0.5 break-words">
          {fmtDateTime(d.created_at)}
          {where && <> · <span className="font-mono">{where}</span></>}
          {d.mitre.length > 0 && <> · ATT&amp;CK {d.mitre.join(", ")}</>}
          {d.occurrences > 1 && <> · {d.occurrences} times</>}
        </div>
      </div>
      <span className="text-xs font-semibold" style={{ color: `var(--${r.tone === "accent" ? "accent" : r.tone === "muted" ? "text-muted" : r.tone})` }}>
        {r.text}
      </span>
    </div>
  );
}

// ── Attack surface ─────────────────────────────────────────────────────

type SurfaceView = "open" | "accepted" | "resolved";

type CheckLinks = {
  byId: Record<string, SecurityCheck>;
  openCheck: (id: string) => void;
};

function SurfaceTab({
  q,
  checks,
  checkFilter,
  onClearCheck,
  openCheck,
}: {
  q: ReturnType<typeof useQuery<SecurityFinding[]>>;
  checks: SecurityCheck[] | undefined;
  checkFilter: string | null;
  onClearCheck: () => void;
  openCheck: (id: string) => void;
}) {
  const [view, setView] = useState<SurfaceView>("open");
  const byId = useMemo(() => Object.fromEntries((checks ?? []).map((c) => [c.id, c])), [checks]);
  const links: CheckLinks = { byId, openCheck };
  const filtered = checkFilter ? byId[checkFilter] : undefined;
  const other = useQuery({
    queryKey: ["security-findings", view],
    queryFn: () => api.security.findings({ status: view }),
    enabled: view !== "open",
  });
  const active = view === "open" ? q : other;
  const all = active.data ?? [];
  const rows = checkFilter ? all.filter((f) => f.check_id === checkFilter) : all;
  // Low findings fold into one row, unless the list is already narrowed to one check.
  const groupLows = view === "open" && !checkFilter;
  const lows = groupLows ? rows.filter((f) => f.severity === "low") : [];
  const main = groupLows ? rows.filter((f) => f.severity !== "low") : rows;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-muted max-w-3xl">
          What an attacker scanning this cluster would find, worst first. Each fix goes through your autonomy
          policy, and the next scan confirms it&apos;s closed. Findings in system namespaces (kube-system, the GPU
          Operator, Daalu&apos;s own) count toward the score but never raise alerts.
        </p>
        <Segmented<SurfaceView>
          ariaLabel="Findings to show"
          value={view}
          onChange={setView}
          options={[
            { value: "open", label: "Open" },
            { value: "accepted", label: "Accepted" },
            { value: "resolved", label: "Closed" },
          ]}
        />
      </div>
      {checkFilter && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm">
          <span className="text-muted">Showing findings from</span>
          <span className="inline-flex items-center gap-1 rounded-full border border-accent bg-accent/10 pl-3 pr-1 py-0.5 font-medium">
            {filtered?.name ?? checkFilter} · {rows.length}
            <Button variant="icon" aria-label="Show findings from every check" onClick={onClearCheck}>
              <X className="h-3.5 w-3.5" aria-hidden />
            </Button>
          </span>
          <button type="button" className="text-accent hover:underline" onClick={() => openCheck(checkFilter)}>
            About this check
          </button>
        </div>
      )}
      <LoadState
        query={active}
        empty={rows.length === 0}
        emptyTitle={
          checkFilter
            ? `No ${view === "resolved" ? "closed" : view} findings from this check`
            : view === "open"
              ? "No open findings"
              : view === "accepted"
                ? "No accepted risks"
                : "Nothing closed yet"
        }
        emptyHint={
          view === "open"
            ? "The last scan found nothing to fix. If you haven't scanned yet, use Scan now."
            : view === "accepted"
              ? "Accepting a risk records who and why, and takes it out of the score until reopened."
              : "Findings move here when a scan no longer sees them."
        }
      >
        <Accordion defaultOpen={main[0]?.id ?? null}>
          {main.map((f) => (
            <AccordionItem
              key={f.id}
              id={f.id}
              tone={f.severity === "critical" ? "var(--critical)" : f.severity === "high" ? "var(--warning)" : undefined}
              leading={<Chip tone={SEV_TONE[f.severity]}>{f.severity}</Chip>}
              title={f.title}
              meta={
                <>
                  {/* The technique needs the room on a phone; it's in the opened card anyway. */}
                  {techniqueLabel(f, byId) && <span className="hidden sm:inline">{techniqueLabel(f, byId)} · </span>}
                  {f.fix?.tool ? "fix ready" : "manual"}
                </>
              }
            >
              <FindingBody f={f} links={links} />
            </AccordionItem>
          ))}
          {lows.length > 0 && (
            <AccordionItem
              id="lows"
              leading={<Chip tone="muted">low</Chip>}
              title={`${lows.length} low findings: ${Array.from(new Set(lows.map((f) => f.check_id.replace(/-/g, " ")))).slice(0, 3).join(", ")}`}
              meta={String(lows.length)}
            >
              <ul className="divide-y divide-line">
                {lows.map((f) => (
                  <li key={f.id} className="py-3 space-y-1">
                    <div className="text-sm font-medium">{f.title}</div>
                    <div className="text-xs text-muted">{f.remediation}</div>
                    <div className="text-xs text-muted">
                      Found by the{" "}
                      <button
                        type="button"
                        className="text-accent hover:underline"
                        onClick={() => openCheck(f.check_id)}
                      >
                        {byId[f.check_id]?.name ?? f.check_id} check
                      </button>
                      {techniqueLabel(f, byId) && <> · ATT&amp;CK {techniqueLabel(f, byId)}</>}
                    </div>
                    <FindingActions f={f} compact />
                  </li>
                ))}
              </ul>
            </AccordionItem>
          )}
        </Accordion>
      </LoadState>
    </div>
  );
}

/** "T1611 Escape to Host": the first technique, by name when the catalog has it. */
function techniqueLabel(f: SecurityFinding, byId: Record<string, SecurityCheck>): string {
  const id = f.mitre[0];
  if (!id) return "";
  const t = byId[f.check_id]?.techniques.find((x) => x.id === id);
  return t ? `${t.id} ${t.name}` : id;
}

function FindingBody({ f, links }: { f: SecurityFinding; links: CheckLinks }) {
  const check = links.byId[f.check_id];
  const techniques: SecurityTechnique[] = f.mitre.map(
    (id) => check?.techniques.find((t) => t.id === id) ?? { id, name: "", tactics: [], summary: "", url: attackUrl(id) },
  );
  const where = [f.resource_kind, [f.namespace, f.name].filter(Boolean).join("/")].filter(Boolean).join(" ");
  return (
    <div className="space-y-3 text-sm">
      <p className="text-xs text-muted">
        {where}
        {f.cluster && <> · cluster {f.cluster}</>} · found {ago(f.first_seen_at)}, last seen {ago(f.last_seen_at)}
        {f.cis && <> · CIS {f.cis}</>}
        {f.system && <> · system namespace</>}
      </p>
      <div className="grid gap-3 md:grid-cols-2">
        <div className="rounded-xl bg-bg-elevated/60 px-3.5 py-3">
          <div className="text-xs font-semibold mb-0.5">Found by</div>
          <button
            type="button"
            className="inline-flex items-center gap-1 font-medium text-accent hover:underline"
            onClick={() => links.openCheck(f.check_id)}
          >
            {check?.name ?? f.check_id} check <ArrowRight className="h-3.5 w-3.5" aria-hidden />
          </button>
          <div className="text-xs text-muted mt-0.5">What it is, how Daalu checks it, the exact rule, and every finding it produced.</div>
        </div>
        {techniques.length > 0 && <TechniqueCard techniques={techniques} compact />}
      </div>
      {f.status === "accepted" && f.status_reason && (
        <Why title="Accepted because">{f.status_reason}</Why>
      )}
      <Why title="Why it matters">{f.detail}</Why>
      {f.fix?.tool ? (
        <Why title="What the fix does · Daalu runs it">
          {fixSentence(f.fix.tool, f.fix.input)} Your autonomy policy decides whether it waits for approval, runs,
          or is refused.
        </Why>
      ) : (
        <Why title="What to do · You">{f.remediation}</Why>
      )}
      <FindingActions f={f} />
    </div>
  );
}

/** T1611 → attack.mitre.org/techniques/T1611/ ; T1552.007 → .../T1552/007/ (same rule as the API). */
function attackUrl(id: string): string {
  return `https://attack.mitre.org/techniques/${id.replace(".", "/")}/`;
}

/** The attacker move(s) a check's findings make possible, each linked to its ATT&CK page. */
function TechniqueCard({ techniques, compact = false }: { techniques: SecurityTechnique[]; compact?: boolean }) {
  return (
    <div className="rounded-xl border border-accent/60 bg-accent/10 px-3.5 py-3 space-y-3">
      <div className="text-xs font-semibold text-muted">The attack it enables · ATT&amp;CK</div>
      {techniques.map((t) => (
        <div key={t.id} className="space-y-1">
          <div className="flex flex-wrap items-baseline gap-x-2">
            <span className="font-mono text-[13px] font-medium text-accent">{t.id}</span>
            {t.name && <span className={compact ? "font-semibold" : "text-base font-semibold"}>{t.name}</span>}
          </div>
          {!compact && t.tactics.length > 0 && (
            <div className="text-xs text-muted">
              {t.tactics.length > 1 ? "Tactics" : "Tactic"}: {t.tactics.join(", ")}
            </div>
          )}
          {t.summary && <div className={compact ? "text-xs text-muted" : "text-sm text-fg/90"}>{t.summary}</div>}
          <a
            href={t.url}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 text-sm font-medium text-accent hover:underline"
          >
            Read {t.id} on attack.mitre.org <ExternalLink className="h-3.5 w-3.5" aria-hidden />
            <span className="sr-only">(opens in a new tab)</span>
          </a>
        </div>
      ))}
    </div>
  );
}

// ── Checks ─────────────────────────────────────────────────────────────

/** The Kubernetes docs' security checklist, section by section and in its order. `gap`: said when no check covers it. */
const LAYERS: { id: string; name: string; question: string; gap?: string }[] = [
  { id: "auth", name: "Authentication & Authorization", question: "Who are you, and what may you do?" },
  { id: "network", name: "Network security", question: "Who can talk to whom?" },
  { id: "pod-security", name: "Pod security", question: "Is this pod allowed to run like this?" },
  {
    id: "audit",
    name: "Logs and auditing",
    question: "Who did what, and when?",
    gap: "Daalu doesn't read whether the API server keeps an audit log. Check its audit policy yourself.",
  },
  {
    id: "placement",
    name: "Pod placement",
    question: "Which pods share a node?",
    gap: "Daalu doesn't look at taints or at which pods share a node. Keep sensitive workloads on their own nodes.",
  },
  { id: "secrets", name: "Secrets", question: "Who can read passwords, keys and tokens?" },
  { id: "images", name: "Images", question: "Is this the image you think it is?" },
  {
    id: "admission",
    name: "Admission controllers",
    question: "What checks an object before it's saved?",
    gap: "Daalu doesn't look at Pod Security labels, admission policies or webhooks. Review those yourself.",
  },
];

function ChecksTab({
  q,
  openId,
  showFindings,
  showDetections,
}: {
  q: ReturnType<typeof useQuery<SecurityCheck[]>>;
  openId: string | null;
  showFindings: (id: string) => void;
  showDetections: () => void;
}) {
  const rows = q.data ?? [];
  // Folded until you pick one, so all the layers can be read at a glance.
  const first = openId && rows.some((c) => c.id === openId) ? openId : null;
  const known = new Set(LAYERS.map((l) => l.id));
  const other = rows.filter((c) => !c.layer || !known.has(c.layer));
  const covered = LAYERS.filter((l) => rows.some((c) => c.layer === l.id)).length;
  // Arriving from a finding's "Found by" link: bring that check into view.
  useEffect(() => {
    if (openId && rows.length) document.getElementById(`check-${openId}`)?.scrollIntoView({ block: "start" });
  }, [openId, rows.length]);

  return (
    <div className="space-y-4">
      <p className="text-sm text-muted max-w-3xl">
        Every scan runs these {rows.length || ""} checks, grouped by the eight sections of the{" "}
        <a
          href="https://kubernetes.io/docs/concepts/security/security-checklist/"
          target="_blank"
          rel="noreferrer"
          className="inline-flex items-center gap-1 text-accent hover:underline"
        >
          Kubernetes security checklist <ExternalLink className="h-3.5 w-3.5" aria-hidden />
          <span className="sr-only">(opens in a new tab)</span>
        </a>
        {covered > 0 && <>. They cover {covered} of the {LAYERS.length}</>}. Each check is tied to an{" "}
        <span className="text-fg font-medium">ATT&amp;CK technique</span>: the attacker move the problem makes
        possible, from MITRE&apos;s public catalogue of real-world attacks. A finding says the door is open; the
        technique says what can walk through it.{" "}
        <a
          href="https://attack.mitre.org/matrices/enterprise/containers/"
          target="_blank"
          rel="noreferrer"
          className="inline-flex items-center gap-1 text-accent hover:underline"
        >
          The ATT&amp;CK containers matrix <ExternalLink className="h-3.5 w-3.5" aria-hidden />
          <span className="sr-only">(opens in a new tab)</span>
        </a>
      </p>
      <LoadState query={q} empty={rows.length === 0} emptyTitle="No checks" emptyHint="The scanner has no checks.">
        {/* key: opening a check from a link replaces whichever one was open. */}
        <Accordion key={first ?? "none"} defaultOpen={first} className="space-y-6">
          {LAYERS.map((l, i) => {
            const mine = rows.filter((c) => c.layer === l.id);
            return (
              <LayerSection key={l.id} id={l.id} title={`${i + 1}. ${l.name}`} question={l.question} checks={mine} showFindings={showFindings}>
                {mine.length === 0 && (
                  <p className="rounded-xl border border-dashed border-line px-3.5 py-3 text-sm text-muted">
                    <span className="font-medium text-fg">No check yet.</span> {l.gap}
                  </p>
                )}
              </LayerSection>
            );
          })}
          {other.length > 0 && (
            <LayerSection id="other" title="Other checks" question="Not in the checklist" checks={other} showFindings={showFindings} />
          )}
          <section aria-labelledby="layer-runtime" className="space-y-2">
            <LayerHeading id="runtime" title="+ Runtime" question="What is actually happening right now?" meta="Not in the checklist" />
            <p className="rounded-xl border border-dashed border-line px-3.5 py-3 text-sm text-muted">
              Scans read settings, not behaviour. Falco watches what containers do, and what it catches is on the{" "}
              <button type="button" className="font-medium text-accent hover:underline" onClick={showDetections}>
                Detections tab
              </button>
              .
            </p>
          </section>
        </Accordion>
      </LoadState>
    </div>
  );
}

function LayerHeading({ id, title, question, meta }: { id: string; title: string; question: string; meta: string }) {
  return (
    <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-0.5">
      <h2 id={`layer-${id}`} className="text-sm font-semibold">
        {title} <span className="font-normal text-muted">· {question}</span>
      </h2>
      <span className="text-xs text-muted">{meta}</span>
    </div>
  );
}

/** One checklist section: its heading, then its checks (rows of the tab's accordion) or why there are none. */
function LayerSection({
  id,
  title,
  question,
  checks,
  showFindings,
  children,
}: {
  id: string;
  title: string;
  question: string;
  checks: SecurityCheck[];
  showFindings: (id: string) => void;
  children?: React.ReactNode;
}) {
  const open = checks.reduce((n, c) => n + c.open, 0);
  const meta = checks.length
    ? `${checks.length} ${checks.length === 1 ? "check" : "checks"} · ${open ? `${open} open` : "none open"}`
    : "Not covered";
  return (
    <section aria-labelledby={`layer-${id}`} className="space-y-2">
      <LayerHeading id={id} title={title} question={question} meta={meta} />
      {checks.map((c) => (
        <div key={c.id} id={`check-${c.id}`} className="scroll-mt-20">
          <AccordionItem
            id={c.id}
            tone={c.severity === "critical" ? "var(--critical)" : c.severity === "high" ? "var(--warning)" : undefined}
            leading={<Chip tone={SEV_TONE[c.severity]}>{c.severity}</Chip>}
            title={
              <>
                <span className="font-medium">{c.name}</span>
                <span className="text-muted"> · {c.summary}</span>
              </>
            }
            meta={
              <span className="whitespace-nowrap">
                <span className="hidden sm:inline font-mono">{c.techniques.map((t) => t.id).join(" · ")} · </span>
                {c.open ? `${c.open} open` : "none open"}
              </span>
            }
          >
            <CheckBody c={c} showFindings={showFindings} />
          </AccordionItem>
        </div>
      ))}
      {children}
    </section>
  );
}

function CheckBody({ c, showFindings }: { c: SecurityCheck; showFindings: (id: string) => void }) {
  return (
    <div className="grid gap-3 text-sm md:grid-cols-2">
      <div className="space-y-3 min-w-0">
        <Why title="What it is">{c.about}</Why>
        <Why title="How Daalu checks it">{c.how}</Why>
        <div className="rounded-xl bg-bg-elevated/60 px-3.5 py-3">
          <div className="text-xs font-semibold mb-1.5">The rule</div>
          <pre className="font-mono text-xs whitespace-pre-wrap break-words text-fg/90">{c.rule}</pre>
        </div>
        <Why title={c.fixed_by === "daalu" ? "What the fix does · Daalu runs it" : "What to do · You"}>
          {c.fix}
          {c.fixed_by === "daalu" && " Your autonomy policy decides whether it waits for approval, runs, or is refused."}
        </Why>
      </div>
      <div className="space-y-3 min-w-0">
        <TechniqueCard techniques={c.techniques} />
        <p className="text-xs text-muted">
          Severity {c.severity}
          {c.severity_note && <> ({c.severity_note})</>}
          {c.cis && <> · CIS Kubernetes Benchmark {c.cis}</>}
        </p>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-line pt-3">
          <span>
            {c.open ? (
              <>
                <span className="font-semibold">{c.open}</span> open {c.open === 1 ? "finding" : "findings"} from this
                check
              </>
            ) : (
              "No open findings from this check."
            )}
          </span>
          {c.open > 0 && (
            <button
              type="button"
              className="inline-flex items-center gap-1 font-medium text-accent hover:underline"
              onClick={() => showFindings(c.id)}
            >
              Show them in Attack surface <ArrowRight className="h-3.5 w-3.5" aria-hidden />
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

function Why({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="rounded-xl bg-bg-elevated/60 px-3.5 py-3">
      <div className="text-xs font-semibold mb-0.5">{title}</div>
      <div className="text-sm text-fg/90">{children}</div>
    </div>
  );
}

function FindingActions({ f, compact = false }: { f: SecurityFinding; compact?: boolean }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [accepting, setAccepting] = useState(false);
  const [reason, setReason] = useState("");
  const [showChange, setShowChange] = useState(false);
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["security-findings"] });
    qc.invalidateQueries({ queryKey: SECURITY_OVERVIEW_KEY });
    qc.invalidateQueries({ queryKey: ["security-report"] });
  };
  const fix = useMutation({
    mutationFn: () => api.security.fix(f.id),
    onSuccess: (r) => {
      const go = { label: "Open alert", onClick: () => (window.location.href = `/alerts/${r.alert_id}`) };
      if (r.mode === "auto") toast.success("Fix is running under your autonomy policy.", { action: go });
      else if (r.mode === "deny") toast.error(`Your autonomy policy refused this fix: ${r.reason}`);
      else toast.success("Fix proposed. It's waiting for approval on its alert.", { action: go });
      refresh();
    },
    onError: (e) => toast.error(errorText(e)),
  });
  const accept = useMutation({
    mutationFn: () => api.security.accept(f.id, reason.trim()),
    onSuccess: () => {
      toast.success("Risk accepted and recorded in the audit log.");
      setAccepting(false);
      refresh();
    },
  });
  const reopen = useMutation({
    mutationFn: () => api.security.reopen(f.id),
    onSuccess: () => {
      toast.success("Finding reopened.");
      refresh();
    },
    onError: (e) => toast.error(errorText(e)),
  });

  if (f.status === "accepted") {
    return (
      <Button size="sm" pending={reopen.isPending} onClick={() => reopen.mutate()}>
        Reopen: count it in the score again
      </Button>
    );
  }
  if (f.status !== "open") return null;

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        {f.fix?.tool && (
          <Button
            size="sm"
            variant={compact ? "secondary" : "primary"}
            pending={fix.isPending}
            onClick={() => fix.mutate()}
          >
            {f.alert_id ? "Propose fix again" : "Propose fix"}
          </Button>
        )}
        {f.alert_id && (
          <Link href={`/alerts/${f.alert_id}`} className="text-xs text-accent underline underline-offset-2">
            Open its alert
          </Link>
        )}
        <Button size="sm" variant="ghost" onClick={() => setAccepting((v) => !v)} aria-expanded={accepting}>
          Accept risk…
        </Button>
        {f.fix?.tool && !compact && (
          <Button size="sm" variant="ghost" onClick={() => setShowChange((v) => !v)} aria-expanded={showChange}>
            {showChange ? "Hide exact change" : "Show exact change"}
          </Button>
        )}
      </div>
      {showChange && (
        <pre className="rounded-lg bg-bg-elevated/60 border border-line p-3 text-xs font-mono overflow-x-auto">
          {JSON.stringify(f.fix, null, 2)}
        </pre>
      )}
      {accepting && (
        <form
          className="space-y-2 rounded-xl border border-line p-3"
          onSubmit={(e) => {
            e.preventDefault();
            accept.mutate();
          }}
        >
          <label htmlFor={`reason-${f.id}`} className="block text-xs font-semibold">
            Why is this acceptable? Recorded with your name in the audit log.
          </label>
          <textarea
            id={`reason-${f.id}`}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            rows={2}
            className="w-full rounded-lg bg-bg-elevated/60 border border-line px-2.5 py-2 text-base sm:text-sm"
          />
          <ErrorNote error={accept.error} />
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              type="submit"
              pending={accept.isPending}
              disabled={reason.trim().length < 3}
              disabledReason="Write a reason first"
            >
              Accept: stop counting it in the score
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setAccepting(false)}>
              Cancel
            </Button>
          </div>
        </form>
      )}
    </div>
  );
}

// ── Detections ─────────────────────────────────────────────────────────

function DetectionsTab({ pending }: { pending: SecurityPending[] }) {
  const [days, setDays] = useState(7);
  const q = useQuery({
    queryKey: ["security-report", days],
    queryFn: () => api.security.report(days),
  });
  const pendingByAlert = useMemo(() => {
    const m = new Map<string, SecurityPending>();
    pending.forEach((p) => m.set(p.alert_id, p));
    return m;
  }, [pending]);
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-muted max-w-3xl">
          Runtime detections from Falco and new exposures between scans. Each opens its alert, where the evidence,
          the AI&apos;s investigation and the approval cards are.
        </p>
        <Segmented ariaLabel="Window" options={WINDOW_OPTIONS} value={days} onChange={setDays} />
      </div>
      <LoadState
        query={q}
        empty={!q.data?.detections.length}
        emptyTitle={`No detections in the last ${days} days`}
        emptyHint="Runtime alerts appear here once Falco sends them to Daalu. See the Security chapters in the User Guide to connect it."
      >
        {q.data && (
          <div className="relative overflow-x-auto rounded-2xl border border-line bg-bg-card">
            <table className="w-full min-w-[720px] text-sm">
              <thead>
                <tr className="text-left text-[11px] uppercase tracking-wider text-muted border-b border-line">
                  <th className="px-4 py-2.5 font-semibold">When</th>
                  <th className="px-4 py-2.5 font-semibold">Severity</th>
                  <th className="px-4 py-2.5 font-semibold">Detection</th>
                  <th className="px-4 py-2.5 font-semibold">Response</th>
                  <th className="px-4 py-2.5 font-semibold">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line">
                {q.data.detections.map((d) => {
                  const acts = actionsFor(q.data!, d.id);
                  const r = responseSummary(d, acts);
                  const p = pendingByAlert.get(d.id);
                  return (
                    <tr key={d.id} className="align-top">
                      <td className="px-4 py-3 whitespace-nowrap text-muted">{fmtDateTime(d.created_at)}</td>
                      <td className="px-4 py-3">
                        <Chip tone={SEV_TONE[d.severity] ?? "muted"}>{d.severity}</Chip>
                      </td>
                      <td className="px-4 py-3">
                        <Link href={`/alerts/${d.id}`} className="font-semibold hover:underline underline-offset-2">
                          {d.title}
                        </Link>
                        <div className="text-xs text-muted font-mono break-all">
                          {[d.namespace, d.pod].filter(Boolean).join("/") || d.source}
                        </div>
                      </td>
                      <td className="px-4 py-3 text-xs">
                        {acts.length === 0 && <span className="text-muted">No action yet</span>}
                        {acts.map((a, i) => (
                          <div key={i}>
                            <span className="font-semibold">{a.tool}</span>{" "}
                            <span className="text-muted">
                              {a.auto
                                ? `auto · rule ${a.policy_rule || "policy"}`
                                : a.status === "pending"
                                  ? p
                                    ? `${p.approvals_given} of ${p.approvals_required} approvals`
                                    : "waiting for approval"
                                  : a.status}
                            </span>
                          </div>
                        ))}
                      </td>
                      <td className="px-4 py-3 text-xs font-semibold whitespace-nowrap">
                        <span
                          style={{
                            color:
                              r.tone === "accent"
                                ? "var(--accent)"
                                : r.tone === "muted"
                                  ? "var(--text-muted)"
                                  : `var(--${r.tone})`,
                          }}
                        >
                          {r.text}
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </LoadState>
    </div>
  );
}

// ── Report ─────────────────────────────────────────────────────────────

function ReportTab() {
  const [days, setDays] = useState(7);
  const toast = useToast();
  const q = useQuery({
    queryKey: ["security-report", days],
    queryFn: () => api.security.report(days),
  });
  const md = useMutation({ mutationFn: () => api.security.reportMarkdown(days) });

  const copy = async () => {
    try {
      const text = await md.mutateAsync();
      await navigator.clipboard.writeText(text);
      toast.success("Report copied as Markdown.");
    } catch (e) {
      toast.error(errorText(e));
    }
  };
  const download = async () => {
    try {
      const text = await md.mutateAsync();
      const url = URL.createObjectURL(new Blob([text], { type: "text/markdown" }));
      const a = document.createElement("a");
      a.href = url;
      a.download = `security-report-${days}d-${new Date().toISOString().slice(0, 10)}.md`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      toast.error(errorText(e));
    }
  };

  const r = q.data;
  const chain = r?.audit_chain;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-muted max-w-2xl">
          The same numbers as Overview, written up for your team or an auditor. Every action in it is in the
          tamper-evident audit log, and the report checks that log.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <Segmented ariaLabel="Report window" options={WINDOW_OPTIONS} value={days} onChange={setDays} />
          <Button size="sm" icon={<Copy className="h-3.5 w-3.5" aria-hidden />} onClick={copy} disabled={!r}>
            Copy Markdown
          </Button>
          <Button size="sm" icon={<Download className="h-3.5 w-3.5" aria-hidden />} onClick={download} disabled={!r}>
            Download .md
          </Button>
        </div>
      </div>
      <LoadState query={q} loadingText="Building the report…">
        {r && chain && (
          <article className="rounded-2xl border border-line bg-bg-card p-5 space-y-4">
            <h2 className="text-lg font-semibold">Security report · last {r.window_days} days</h2>
            <p className="text-sm max-w-[72ch]">
              Posture <b>{r.posture.score} / 100</b>
              {r.posture.trend.length > 1 && <>, from {r.posture.trend[0].score} at the start of the window</>}.{" "}
              {r.posture.open} open findings ({r.posture.counts.critical} critical, {r.posture.counts.high} high),{" "}
              {r.posture.resolved_in_window} closed, {r.posture.accepted} risk{r.posture.accepted === 1 ? "" : "s"}{" "}
              accepted. {r.metrics.detections} detection{r.metrics.detections === 1 ? "" : "s"}, {r.metrics.contained}{" "}
              contained; median time to detect {secs(r.metrics.mttd_s)}, to contain {secs(r.metrics.time_to_contain_s)}
              . {r.metrics.actions} response action{r.metrics.actions === 1 ? "" : "s"}, {r.metrics.auto_actions}{" "}
              automatic under policy. Audit chain{" "}
              {chain.ok ? (
                <b className="text-accent">intact{chain.checked != null ? ` (${chain.checked} events)` : ""}</b>
              ) : chain.ok === false ? (
                <b style={{ color: "var(--critical)" }}>broken{chain.broken_at != null ? ` at event ${chain.broken_at}` : ""}</b>
              ) : (
                <b>not verified</b>
              )}
              .
            </p>
            {r.response.length > 0 && (
              <div className="relative overflow-x-auto">
                <table className="w-full min-w-[640px] text-sm">
                  <caption className="text-left text-xs font-semibold text-muted pb-2">Response actions</caption>
                  <thead>
                    <tr className="text-left text-[11px] uppercase tracking-wider text-muted border-b border-line">
                      <th className="py-2 pr-4 font-semibold">Tool</th>
                      <th className="py-2 pr-4 font-semibold">Target</th>
                      <th className="py-2 pr-4 font-semibold">Decided by</th>
                      <th className="py-2 pr-4 font-semibold">Status</th>
                      <th className="py-2 font-semibold">Verified</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line">
                    {r.response.map((a, i) => (
                      <tr key={i}>
                        <td className="py-2 pr-4 font-mono text-xs">{a.tool}</td>
                        <td className="py-2 pr-4 font-mono text-xs break-all">{target(a.input) || "—"}</td>
                        <td className="py-2 pr-4 text-xs">
                          {a.auto ? `policy ${a.policy_rule || ""} (auto)` : a.policy_mode || "approval"}
                        </td>
                        <td className="py-2 pr-4 text-xs">{a.status}</td>
                        <td className="py-2 text-xs">{a.verified === null ? "—" : a.verified ? "yes" : "no"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <p className="text-xs text-muted">
              Checks are CIS-Kubernetes-inspired and mapped to MITRE ATT&amp;CK; this is not a compliance attestation.
              Generated {fmtDateTime(r.generated_at)}.
            </p>
          </article>
        )}
      </LoadState>
    </div>
  );
}

"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, CircleHelp, Info, Play, RefreshCw, XCircle } from "lucide-react";
import * as React from "react";

import { CodeViewer } from "@/components/common/code-viewer";
import { EmptyState } from "@/components/common/empty-state";
import { ErrorState } from "@/components/common/error-state";
import { RelativeTime } from "@/components/common/relative-time";
import { StatusBadge } from "@/components/common/status-badge";
import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { useOnChange } from "@/hooks/use-reset";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { api } from "@/lib/api";
import { cn, formatNumber } from "@/lib/utils";

// --- types (backend: app/services/ixp_tools.py) ---------------------------------------------------

interface Verdict {
  who: "ixp" | "member";
  text: string;
}

interface RouteCheck {
  check: string;
  ok: boolean | null;
  detail: string;
}

interface FilteredRoute {
  route_server: string;
  protocol: string;
  prefix: string;
  as_path: string[];
  origin: number | null;
  next_hop: string | null;
  codes: number[];
  reasons: string[];
  checks: RouteCheck[];
  verdict: Verdict;
}

interface PrefixDiagnosis {
  asn: number;
  member: string | null;
  as_set: string;
  sessions: { route_server: string; protocol: string; afi: string; state: string; accepted: number; filtered: number }[];
  total: number;
  routes: FilteredRoute[];
  by_reason: { code: number; reason: string; count: number; why?: string; fix?: string }[];
  actions: { who: string; title: string; steps: string[] }[];
  customer_message: string | null;
  commands: string[];
  lookups: { enabled: boolean; irr_server: string | null; as_set_members: number | null; errors: string[] } | null;
  error: string | null;
}

interface Measurement {
  switch: string | null;
  lag: string | null;
  interfaces: { ifname: string; status: string; speed: number | null }[];
  vlans: { vlan: string | null; vli_id: number | null; macs: string[] | null; ipv4: string | null; ipv6: string | null }[];
  mrtg_in: number | null;
  mrtg_out: number | null;
  sflow_in: number | null;
  sflow_out: number | null;
  ratio_in: number | null;
  ratio_out: number | null;
  verdict: { status: string; text: string };
  commands: string[];
  fixes: string[];
  errors: string[];
}

interface P2PDiagnosis {
  asn: number;
  member: string;
  connections: Measurement[];
  findings: { severity: string; where: string; text: string }[];
  explanation: string;
  error: string | null;
}

interface PlanRow {
  asn: number;
  member: string;
  lag: string | null;
  interfaces: string[];
  mrtg_in: number | null;
  sflow_in: number | null;
  ratio_in: number | null;
  missed_bps: number;
  fixes?: string[];
  switch?: string;
}

interface PlanSwitch {
  switch: string;
  hostname: string | null;
  ipv4addr: string | null;
  ports: number;
  ratio: number | null;
  missed_bps: number;
  no_sflow: PlanRow[];
  partial: PlanRow[];
  over: PlanRow[];
  no_mac: PlanRow[];
  commands: string[];
}

interface Plan {
  status: "none" | "running" | "done" | "failed";
  period: string;
  started_at?: string;
  finished_at?: string;
  ratio?: number | null;
  potential_ratio?: number | null;
  ports?: number;
  missed_bps?: number;
  counts?: Record<"no_sflow" | "partial" | "over" | "no_mac", number>;
  switches?: PlanSwitch[];
  no_mac?: PlanRow[];
  collector_steps?: string[];
  error?: string | null;
}

interface Onboarding {
  asn: number;
  member: string | null;
  checks: { area: string; status: "ok" | "warn" | "fail" | "info"; title: string; detail: string; fix: string }[];
  commands: string[];
  summary?: Record<string, number>;
  ready?: boolean;
  error: string | null;
}

// --- helpers --------------------------------------------------------------------------------------

export function rate(v: number | null | undefined): string {
  if (v === null || v === undefined) return "—";
  const units: [string, number][] = [
    ["Tb/s", 1e12],
    ["Gb/s", 1e9],
    ["Mb/s", 1e6],
    ["kb/s", 1e3],
  ];
  for (const [u, d] of units) if (v >= d) return `${(v / d).toFixed(1)} ${u}`;
  return `${Math.round(v)} b/s`;
}

export function pct(v: number | null | undefined): string {
  return v === null || v === undefined ? "—" : `${Math.round(v * 100)}%`;
}

function ratioVariant(v: number | null | undefined): BadgeVariant {
  if (v === null || v === undefined) return "muted";
  if (v > 1.15) return "warning";
  if (v >= 0.85) return "success";
  return v >= 0.5 ? "warning" : "danger";
}

const STATUS_ICON = { ok: CheckCircle2, warn: AlertTriangle, fail: XCircle, info: Info } as const;
const STATUS_TONE = { ok: "text-success", warn: "text-warning", fail: "text-danger", info: "text-info" } as const;

function Commands({ lines, title = "Commands" }: { lines: string[]; title?: string }) {
  if (!lines.length) return null;
  return (
    <div className="space-y-1.5">
      <p className="text-xs font-bold uppercase tracking-wide text-ink-3">{title}</p>
      <CodeViewer content={lines.join("\n")} maxHeight="40vh" />
    </div>
  );
}

function AsnForm({
  asn,
  onRun,
  busy,
  children,
}: {
  asn: string;
  onRun: (asn: string) => void;
  busy?: boolean;
  children?: React.ReactNode;
}) {
  const [v, setV] = React.useState(asn);
  useOnChange(asn, (a) => setV(a));
  return (
    <form
      className="flex flex-wrap items-center gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        onRun(v.trim().replace(/^as/i, ""));
      }}
    >
      <Input
        value={v}
        onChange={(e) => setV(e.target.value)}
        placeholder="Member ASN, e.g. 13335"
        className="w-56 font-mono"
        aria-label="Member ASN"
        inputMode="numeric"
      />
      <Button type="submit" disabled={!/^\d+$/.test(v.trim().replace(/^as/i, "")) || busy}>
        <Play /> Run
      </Button>
      {children}
    </form>
  );
}

function Loading() {
  return (
    <div className="space-y-3">
      <Skeleton className="h-20 w-full" />
      <Skeleton className="h-40 w-full" />
    </div>
  );
}

function Problem({ text }: { text: string }) {
  return (
    <Card className="flex gap-3 border-warning/40 bg-warning-soft/40 p-4 text-sm">
      <AlertTriangle className="mt-0.5 size-4 shrink-0 text-warning" />
      <p>{text}</p>
    </Card>
  );
}

// --- 1. prefix filtering -----------------------------------------------------------------------------

export function PrefixTool({ asn, setAsn }: { asn: string; setAsn: (v: string) => void }) {
  const [lookups, setLookups] = React.useState(true);
  const q = useQuery({
    queryKey: ["ixp-tools", "prefix", asn, lookups],
    queryFn: () => api.get<PrefixDiagnosis>("/ixp/tools/prefix-diagnosis", { asn, lookups }),
    enabled: !!asn,
    staleTime: 60_000,
  });
  const d = q.data;
  return (
    <div className="space-y-4">
      <Card className="space-y-2 p-4">
        <p className="text-sm text-ink-2">
          Every prefix the route servers filter for a member, with IXP Manager&apos;s reason, a live IRR / RPKI check and
          whose fix it is - ours (stale IRR data) or the member&apos;s.
        </p>
        <AsnForm asn={asn} onRun={setAsn} busy={q.isFetching}>
          <div className="flex h-9 items-center">
            <Checkbox label="Live IRR and RPKI lookups" checked={lookups} onCheckedChange={setLookups} />
          </div>
        </AsnForm>
      </Card>
      {!asn ? null : q.isLoading ? (
        <Loading />
      ) : q.error ? (
        <ErrorState error={q.error} onRetry={() => void q.refetch()} />
      ) : d ? (
        <PrefixResult d={d} />
      ) : null}
    </div>
  );
}

function PrefixResult({ d }: { d: PrefixDiagnosis }) {
  return (
    <div className="space-y-4">
      <Card className="flex flex-wrap items-center gap-x-6 gap-y-2 p-4 text-sm">
        <span className="font-bold">
          {d.member ?? "Unknown member"} <span className="font-mono text-ink-3">AS{d.asn}</span>
        </span>
        <span>
          AS-SET <span className="font-mono">{d.as_set}</span>
          {d.lookups?.as_set_members != null ? <span className="text-ink-3"> ({d.lookups.as_set_members} ASNs in the IRR)</span> : null}
        </span>
        <span>
          Filtered: <span className={cn("font-bold", d.total ? "text-warning" : "text-success")}>{formatNumber(d.total)}</span>
        </span>
        {d.sessions.map((s) => (
          <span key={s.protocol} className="text-xs text-ink-3">
            {s.route_server} <StatusBadge status={s.state} dot={false} /> {formatNumber(s.accepted)} accepted
          </span>
        ))}
      </Card>
      {d.error ? <Problem text={d.error} /> : null}
      {d.lookups?.errors.length ? <Problem text={`Lookups: ${d.lookups.errors.join("; ")}`} /> : null}
      {d.actions.length ? (
        <div className="grid gap-3 md:grid-cols-2">
          {d.actions.map((a) => (
            <Card key={a.who} className={cn("p-4", a.who === "ixp" ? "border-info/40" : a.who === "member" ? "border-warning/40" : "border-success/40")}>
              <div className="mb-2 flex items-center gap-2">
                <Badge variant={a.who === "ixp" ? "info" : a.who === "member" ? "warning" : "success"}>
                  {a.who === "ixp" ? "Our side" : a.who === "member" ? "Member" : "All clear"}
                </Badge>
                <span className="text-sm font-bold">{a.title}</span>
              </div>
              <ol className="list-decimal space-y-1 pl-5 text-xs text-ink-2">
                {a.steps.map((s) => (
                  <li key={s} className="font-mono">
                    {s}
                  </li>
                ))}
              </ol>
            </Card>
          ))}
        </div>
      ) : null}
      {d.by_reason.length ? (
        <Card className="p-4">
          <p className="mb-2 text-xs font-bold uppercase tracking-wide text-ink-3">By reason</p>
          <div className="space-y-2">
            {d.by_reason.map((r) => (
              <div key={r.code} className="text-sm">
                <Badge variant="outline" className="mr-2 font-mono">
                  {r.code}
                </Badge>
                <span className="font-bold">{r.reason}</span> <span className="text-ink-3">× {r.count}</span>
                {r.why ? <p className="ml-1 mt-0.5 text-xs text-ink-3">{r.why}</p> : null}
              </div>
            ))}
          </div>
        </Card>
      ) : null}
      {d.routes.length ? (
        <Card>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Prefix</TableHead>
                <TableHead>Reason</TableHead>
                <TableHead>AS path</TableHead>
                <TableHead>Checks</TableHead>
                <TableHead>Verdict</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {d.routes.map((r) => (
                <TableRow key={`${r.protocol}-${r.prefix}`}>
                  <TableCell className="whitespace-nowrap font-mono text-xs">
                    {r.prefix}
                    <p className="text-[10px] text-ink-3">{r.route_server}</p>
                  </TableCell>
                  <TableCell className="text-xs">
                    {r.reasons.map((x, k) => (
                      <p key={x}>
                        <span className="font-mono text-ink-3">{r.codes[k]}</span> {x}
                      </p>
                    ))}
                  </TableCell>
                  <TableCell className="max-w-48 truncate font-mono text-xs" title={r.as_path.join(" ")}>
                    {r.as_path.join(" ")}
                  </TableCell>
                  <TableCell className="text-xs">
                    {r.checks.map((c) => (
                      <p key={c.check} className={cn(c.ok === true ? "text-success" : c.ok === false ? "text-danger" : "text-ink-3")}>
                        {c.detail}
                      </p>
                    ))}
                  </TableCell>
                  <TableCell className="min-w-72 text-xs">
                    <Badge variant={r.verdict.who === "ixp" ? "info" : "warning"} className="mb-1">
                      {r.verdict.who === "ixp" ? "Our side" : "Member"}
                    </Badge>
                    <p className="text-ink-2">{r.verdict.text}</p>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          {d.total > d.routes.length ? <p className="p-3 text-xs text-ink-3">Showing {d.routes.length} of {d.total}.</p> : null}
        </Card>
      ) : null}
      {d.customer_message ? (
        <div className="space-y-1.5">
          <p className="text-xs font-bold uppercase tracking-wide text-ink-3">Message to the member</p>
          <CodeViewer content={d.customer_message} maxHeight="40vh" />
        </div>
      ) : null}
      <Commands lines={d.commands} title="Route server and IRR commands" />
    </div>
  );
}

// --- 2. customer P2P ------------------------------------------------------------------------------------

export function P2PTool({ asn, setAsn }: { asn: string; setAsn: (v: string) => void }) {
  const [period, setPeriod] = React.useState("day");
  const q = useQuery({
    queryKey: ["ixp-tools", "p2p", asn, period],
    queryFn: () => api.get<P2PDiagnosis>("/ixp/tools/p2p-diagnosis", { asn, period }),
    enabled: !!asn,
    staleTime: 120_000,
  });
  return (
    <div className="space-y-4">
      <Card className="space-y-2 p-4">
        <p className="text-sm text-ink-2">
          Why one member&apos;s P2P graphs are off: its port counters against what sFlow recorded, per direction. The
          member&apos;s own ports decide <b>in</b>; the senders&apos; ports decide <b>out</b>.
        </p>
        <AsnForm asn={asn} onRun={setAsn} busy={q.isFetching}>
          <PeriodPicker value={period} onChange={setPeriod} />
        </AsnForm>
      </Card>
      {!asn ? null : q.isLoading ? (
        <Loading />
      ) : q.error ? (
        <ErrorState error={q.error} onRetry={() => void q.refetch()} />
      ) : q.data?.error ? (
        <Problem text={q.data.error} />
      ) : q.data ? (
        <P2PResult d={q.data} />
      ) : null}
    </div>
  );
}

function PeriodPicker({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  return (
    <div className="flex rounded-btn border bg-card p-0.5">
      {["day", "week", "month"].map((p) => (
        <Button key={p} type="button" size="xs" variant={value === p ? "secondary" : "ghost"} onClick={() => onChange(p)}>
          {p[0].toUpperCase() + p.slice(1)}
        </Button>
      ))}
    </div>
  );
}

function P2PResult({ d }: { d: P2PDiagnosis }) {
  const sevVariant: Record<string, BadgeVariant> = { high: "danger", medium: "warning", info: "info", ok: "success" };
  return (
    <div className="space-y-4">
      <Card className="space-y-2 p-4">
        <p className="text-sm font-bold">
          {d.member} <span className="font-mono text-ink-3">AS{d.asn}</span>
        </p>
        {d.findings.map((f, k) => (
          <div key={k} className="flex gap-2 text-sm">
            <Badge variant={sevVariant[f.severity] ?? "muted"} className="mt-0.5 shrink-0">
              {f.severity}
            </Badge>
            <p>
              {f.where ? <span className="font-mono text-xs text-ink-3">{f.where}: </span> : null}
              {f.text}
            </p>
          </div>
        ))}
        <p className="pt-1 text-xs text-ink-3">{d.explanation}</p>
      </Card>
      {d.connections.map((c, k) => (
        <Card key={k} className="space-y-3 p-4">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span className="font-bold">{c.switch ?? `Connection ${k + 1}`}</span>
            {c.lag ? <Badge variant="outline">{c.lag}</Badge> : null}
            {c.interfaces.map((i) => (
              <span key={i.ifname} className="font-mono text-xs text-ink-2">
                {i.ifname}
              </span>
            ))}
            <StatusBadge status={c.verdict.status} dot={false} className="ml-auto" />
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <Direction label="In - the member sends (its ports sampled)" mrtg={c.mrtg_in} sflow={c.sflow_in} ratio={c.ratio_in} />
            <Direction label="Out - the member receives (senders' ports sampled)" mrtg={c.mrtg_out} sflow={c.sflow_out} ratio={c.ratio_out} />
          </div>
          <p className="text-sm text-ink-2">{c.verdict.text}</p>
          <div className="text-xs text-ink-3">
            {c.vlans.map((v, j) => (
              <p key={j}>
                {v.vlan ?? "VLAN"}: {[v.ipv4, v.ipv6].filter(Boolean).join(" / ")} · MAC {v.macs?.length ? v.macs.join(", ") : "none"} ·{" "}
                {v.vli_id ? `VLAN interface ${v.vli_id}` : "not in IXP Manager's sFlow MAC table"}
              </p>
            ))}
            {c.errors.map((e) => (
              <p key={e} className="text-warning">
                {e}
              </p>
            ))}
          </div>
          {c.fixes.length ? (
            <ul className="list-disc space-y-1 pl-5 text-sm">
              {c.fixes.map((f) => (
                <li key={f}>{f}</li>
              ))}
            </ul>
          ) : null}
          <Commands lines={c.commands} title="On the switch" />
        </Card>
      ))}
    </div>
  );
}

function Direction({ label, mrtg, sflow, ratio }: { label: string; mrtg: number | null; sflow: number | null; ratio: number | null }) {
  return (
    <div className="rounded-md border p-3">
      <p className="mb-1 text-xs text-ink-3">{label}</p>
      <div className="flex items-baseline justify-between gap-2 text-sm">
        <span>
          port <b>{rate(mrtg)}</b> · sFlow <b>{rate(sflow)}</b>
        </span>
        <Badge variant={ratioVariant(ratio)}>{pct(ratio)}</Badge>
      </div>
    </div>
  );
}

// --- 3. exchange-wide accuracy plan ------------------------------------------------------------------------

export function PlanTool() {
  const [period, setPeriod] = React.useState("day");
  const qc = useQueryClient();
  const q = useQuery({
    queryKey: ["ixp-tools", "plan", period],
    queryFn: () => api.get<Plan>("/ixp/tools/p2p-accuracy-plan", { period }),
    refetchInterval: (query) => (query.state.data?.status === "running" ? 5000 : false),
  });
  const run = useMutation({
    mutationFn: () => api.post<Plan>(`/ixp/tools/p2p-accuracy-plan?period=${period}`),
    onSuccess: (data) => qc.setQueryData(["ixp-tools", "plan", period], data),
  });
  const d = q.data;
  const running = d?.status === "running" || run.isPending;
  return (
    <div className="space-y-4">
      <Card className="space-y-2 p-4">
        <p className="text-sm text-ink-2">
          Measures every member port (port counters against sFlow) and lists, per switch and biggest loss first, what to
          change on the device. It takes a few minutes on a large exchange and runs in the background.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <PeriodPicker value={period} onChange={setPeriod} />
          <Button onClick={() => run.mutate()} disabled={running}>
            {running ? <RefreshCw className="animate-spin" /> : <Play />} {running ? "Measuring…" : d?.status === "done" ? "Run again" : "Run"}
          </Button>
          {d?.finished_at ? (
            <span className="text-xs text-ink-3">
              Last run <RelativeTime value={d.finished_at} />
            </span>
          ) : null}
        </div>
      </Card>
      {q.isLoading ? (
        <Loading />
      ) : q.error ? (
        <ErrorState error={q.error} onRetry={() => void q.refetch()} />
      ) : !d || d.status === "none" ? (
        <EmptyState icon={CircleHelp} title="No plan yet" description="Run it to measure every member port." />
      ) : (
        <>
          {d.status === "running" ? (
            <Card className="p-4 text-sm text-ink-2">
              Measuring every member port… this page refreshes when it is done
              {d.switches ? "; below is the previous result." : "."}
            </Card>
          ) : null}
          {d.error ? <Problem text={d.error} /> : null}
          {d.switches ? <PlanResult d={d} /> : null}
        </>
      )}
    </div>
  );
}

function PlanResult({ d }: { d: Plan }) {
  const counts = d.counts ?? { no_sflow: 0, partial: 0, over: 0, no_mac: 0 };
  return (
    <div className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Kpi label="sFlow records now" value={pct(d.ratio)} tone={ratioVariant(d.ratio)} sub={`of what ${d.ports ?? 0} member ports send`} />
        <Kpi label="After the fixes below" value={pct(d.potential_ratio)} tone="success" sub={`${rate(d.missed_bps)} not sampled today`} />
        <Kpi label="Ports without / partial sFlow" value={`${counts.no_sflow} / ${counts.partial}`} tone={counts.no_sflow ? "danger" : "success"} sub="enable sFlow on them" />
        <Kpi label="Over-counting · no MAC" value={`${counts.over} · ${counts.no_mac}`} tone={counts.over || counts.no_mac ? "warning" : "success"} sub="sampling rate · IXP Manager" />
      </div>
      {(d.switches ?? []).map((s) => (
        <Card key={s.switch} className="space-y-3 p-4">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-bold">{s.switch}</span>
            {s.hostname || s.ipv4addr ? <span className="font-mono text-xs text-ink-3">{s.hostname ?? s.ipv4addr}</span> : null}
            <Badge variant={ratioVariant(s.ratio)}>sFlow {pct(s.ratio)}</Badge>
            <span className="text-xs text-ink-3">
              {s.ports} member ports · {rate(s.missed_bps)} not sampled
            </span>
          </div>
          <PlanRows title="No sFlow" rows={s.no_sflow} />
          <PlanRows title="Partly sampled" rows={s.partial} />
          <PlanRows title="Over-counting (adaptive sampling)" rows={s.over} />
          <PlanRows title="No MAC in IXP Manager" rows={s.no_mac} />
          <Commands lines={s.commands} title="On the switch" />
        </Card>
      ))}
      {(d.no_mac ?? []).length ? (
        <Card className="space-y-2 p-4">
          <p className="text-xs font-bold uppercase tracking-wide text-ink-3">In IXP Manager: MAC addresses to add</p>
          <ul className="list-disc space-y-1 pl-5 text-sm">
            {(d.no_mac ?? []).map((r) => (
              <li key={`${r.asn}-${r.switch}`}>
                <b>{r.member}</b> AS{r.asn} on {r.switch}: {r.fixes?.join(" ")}
              </li>
            ))}
          </ul>
        </Card>
      ) : null}
      {d.collector_steps?.length ? (
        <Card className="space-y-2 p-4">
          <p className="text-xs font-bold uppercase tracking-wide text-ink-3">Then, on the collector</p>
          <ol className="list-decimal space-y-1 pl-5 text-sm">
            {d.collector_steps.map((s) => (
              <li key={s}>{s}</li>
            ))}
          </ol>
        </Card>
      ) : null}
    </div>
  );
}

function Kpi({ label, value, sub, tone }: { label: string; value: string; sub: string; tone: BadgeVariant }) {
  const color: Partial<Record<BadgeVariant, string>> = { success: "text-success", warning: "text-warning", danger: "text-danger" };
  return (
    <Card className="p-4">
      <p className="text-xs text-ink-3">{label}</p>
      <p className={cn("text-2xl font-bold tabular", color[tone])}>{value}</p>
      <p className="text-xs text-ink-3">{sub}</p>
    </Card>
  );
}

function PlanRows({ title, rows }: { title: string; rows: PlanRow[] }) {
  if (!rows.length) return null;
  return (
    <div>
      <p className="mb-1 text-xs font-bold text-ink-2">
        {title} ({rows.length})
      </p>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Member</TableHead>
            <TableHead>Ports</TableHead>
            <TableHead className="text-right">Port in</TableHead>
            <TableHead className="text-right">sFlow in</TableHead>
            <TableHead className="text-right">Recorded</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((r) => (
            <TableRow key={`${r.asn}-${r.interfaces.join(",")}`}>
              <TableCell className="text-xs">
                {r.member} <span className="font-mono text-ink-3">AS{r.asn}</span>
              </TableCell>
              <TableCell className="font-mono text-xs">{[r.lag, ...r.interfaces].filter(Boolean).join(" ") || "—"}</TableCell>
              <TableCell className="text-right text-xs tabular">{rate(r.mrtg_in)}</TableCell>
              <TableCell className="text-right text-xs tabular">{rate(r.sflow_in)}</TableCell>
              <TableCell className="text-right">
                <Badge variant={ratioVariant(r.ratio_in)}>{pct(r.ratio_in)}</Badge>
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}

// --- 4. onboarding check ------------------------------------------------------------------------------------

export function OnboardingTool({ asn, setAsn }: { asn: string; setAsn: (v: string) => void }) {
  const [lookups, setLookups] = React.useState(true);
  const q = useQuery({
    queryKey: ["ixp-tools", "onboarding", asn, lookups],
    queryFn: () => api.get<Onboarding>("/ixp/tools/onboarding", { asn, lookups }),
    enabled: !!asn,
    staleTime: 30_000,
  });
  const d = q.data;
  const areas = React.useMemo(() => {
    const m = new Map<string, Onboarding["checks"]>();
    for (const c of d?.checks ?? []) m.set(c.area, [...(m.get(c.area) ?? []), c]);
    return [...m.entries()];
  }, [d]);
  return (
    <div className="space-y-4">
      <Card className="space-y-2 p-4">
        <p className="text-sm text-ink-2">
          End-to-end check of a new member: port status, IPs and MAC in IXP Manager, traffic on the port, sFlow,
          route-server sessions, IRR and PeeringDB. Sync the IXP Manager integration first if the member was just added.
        </p>
        <AsnForm asn={asn} onRun={setAsn} busy={q.isFetching}>
          <div className="flex h-9 items-center">
            <Checkbox label="IRR and PeeringDB lookups" checked={lookups} onCheckedChange={setLookups} />
          </div>
          {asn ? (
            <Button type="button" variant="outline" onClick={() => void q.refetch()} disabled={q.isFetching}>
              <RefreshCw className={cn(q.isFetching && "animate-spin")} /> Re-check
            </Button>
          ) : null}
        </AsnForm>
      </Card>
      {!asn ? null : q.isLoading ? (
        <Loading />
      ) : q.error ? (
        <ErrorState error={q.error} onRetry={() => void q.refetch()} />
      ) : d?.error ? (
        <Problem text={d.error} />
      ) : d ? (
        <div className="space-y-4">
          <Card className="flex flex-wrap items-center gap-3 p-4">
            <span className="font-bold">
              {d.member} <span className="font-mono text-ink-3">AS{d.asn}</span>
            </span>
            <Badge variant={d.ready ? "success" : "danger"}>{d.ready ? "Ready" : "Not ready"}</Badge>
            <span className="text-xs text-ink-3">
              {d.summary?.fail ?? 0} failed · {d.summary?.warn ?? 0} warnings · {d.summary?.ok ?? 0} ok
            </span>
          </Card>
          {areas.map(([area, checks]) => (
            <Card key={area} className="p-4">
              <p className="mb-2 text-xs font-bold uppercase tracking-wide text-ink-3">{area}</p>
              <div className="space-y-2">
                {checks.map((c, k) => {
                  const Icon = STATUS_ICON[c.status];
                  return (
                    <div key={k} className="flex gap-2 text-sm">
                      <Icon className={cn("mt-0.5 size-4 shrink-0", STATUS_TONE[c.status])} />
                      <div>
                        <p className="font-bold">{c.title}</p>
                        {c.detail ? <p className="text-xs text-ink-3">{c.detail}</p> : null}
                        {c.fix ? <p className="text-xs text-ink-2">→ {c.fix}</p> : null}
                      </div>
                    </div>
                  );
                })}
              </div>
            </Card>
          ))}
          <Commands lines={d.commands} title="Check on the switch" />
        </div>
      ) : null}
    </div>
  );
}

"use client";
import { useEffect, useState } from "react";
import { AlertTriangle, Ban, CheckCircle2, CircleSlash, CircleStop, Unplug, ExternalLink, FlaskConical, Loader2, WifiOff } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { Provenance, RuntimeStatus } from "@/lib/types";
import type { ApiFailure } from "@/lib/api";
import { categoryOf } from "@/lib/errors";
import { freshnessKind } from "@/lib/firebase/runtime-state";

const RT: Record<RuntimeStatus, { label: string; cls: string; Icon: typeof CheckCircle2 }> = {
  online: { label: "Online", cls: "border-ok/40 text-ok", Icon: CheckCircle2 },
  stale: { label: "Stale", cls: "border-warn/50 text-warn", Icon: AlertTriangle },
  stopped: { label: "Stopped", cls: "border-border text-muted-foreground", Icon: CircleStop },
  disconnected: { label: "Disconnected", cls: "border-bad/50 text-bad", Icon: Unplug },
  offline: { label: "Offline", cls: "border-bad/50 text-bad", Icon: WifiOff },
  never_connected: { label: "Never connected", cls: "border-border text-muted-foreground", Icon: CircleSlash },
  disabled: { label: "Disabled", cls: "border-border text-muted-foreground", Icon: Ban },
};

/** Status is always icon + text, never colour alone. */
export function RuntimeStatusBadge({ status, className }: { status: RuntimeStatus; className?: string }) {
  const { label, cls, Icon } = RT[status];
  return <Badge variant="outline" className={cn("gap-1 font-medium", cls, className)} data-testid="runtime-status" data-status={status}><Icon aria-hidden className="size-3" />{label}</Badge>;
}

/** Example data must never pass as a measurement. */
export function MockBadge({ className }: { className?: string }) {
  return <Badge variant="outline" className={cn("gap-1 border-mock/60 text-mock", className)} data-testid="mock-badge"><FlaskConical aria-hidden className="size-3" />Synthetic · not a GPU measurement</Badge>;
}

export function ProvenanceBadge({ p }: { p: Provenance | null | undefined }) {
  if (!p || p.rows === 0) return <Badge variant="outline" className="text-muted-foreground" data-testid="provenance">No data</Badge>;
  if (p.measured_rows === 0) return <span data-testid="provenance" data-kind="mock"><MockBadge /></span>;
  if (p.mock_rows === 0) return <Badge variant="outline" className="border-ok/40 text-ok" data-testid="provenance" data-kind="measured"><CheckCircle2 aria-hidden className="size-3" />Measured</Badge>;
  return <Badge variant="outline" className="border-warn/50 text-warn" data-testid="provenance" data-kind="mixed">Mixed: measured + synthetic</Badge>;
}

export function fmtAge(s: number | null | undefined): string {
  if (s == null) return "—";
  if (s < 90) return `${Math.round(s)}s ago`;
  if (s < 5400) return `${Math.round(s / 60)}m ago`;
  return `${(s / 3600).toFixed(1)}h ago`;
}

export function Freshness({ ageS, source = "sample", className }: { ageS: number | null | undefined; source?: "sample" | "heartbeat"; className?: string }) {
  const kind = freshnessKind(ageS, source);
  const what = source === "heartbeat" ? "heartbeat" : "sample";
  const age = fmtAge(ageS == null ? ageS : Math.max(0, ageS));
  const text = kind === "none" ? `no ${what}s` : kind === "skew" ? "clock mismatch between runtime and browser" : `${what} ${kind} · ${age}`;
  const title = source === "heartbeat" ? "Heartbeats are sent every 60 s." : "Samples are published in one batch every 30 s.";
  return <span title={title} className={cn("tabular text-xs", kind === "live" ? "text-ok" : kind === "stale" || kind === "skew" ? "text-warn" : "text-muted-foreground", className)} data-testid="freshness" data-kind={kind}>{text}</span>;
}

/** Bounded error card: a short categorised message, optional index link, and collapsible sanitised details. Never overflows horizontally. */
export function ErrorState({ error, onRetry, title = "Could not load data" }: { error: Pick<ApiFailure, "message" | "code" | "extra"> & { correlationId?: string }; onRetry?: () => void; title?: string }) {
  const category = categoryOf(error.code, error.extra);
  const detail = typeof error.extra?.detail === "string" ? error.extra.detail : null;
  const indexUrl = typeof error.extra?.index_url === "string" && error.extra.index_url.startsWith("https://console.firebase.google.com/") ? error.extra.index_url : null;
  return (
    <Alert variant="destructive" role="alert" data-testid="error-state" data-category={category} className="min-w-0 max-w-full overflow-hidden">
      <AlertTriangle aria-hidden />
      <AlertTitle className="break-words">{title}</AlertTitle>
      <AlertDescription className="flex min-w-0 flex-col items-start gap-2">
        <span className="min-w-0 max-w-full break-words [overflow-wrap:anywhere]">{error.message}{error.correlationId ? <span className="tabular text-xs opacity-70"> · ref {error.correlationId.slice(0, 8)}</span> : null}</span>
        <span className="flex flex-wrap items-center gap-2">
          {onRetry ? <Button size="xs" variant="outline" onClick={onRetry}>Retry</Button> : null}
          {indexUrl ? <a className="inline-flex items-center gap-1 text-xs underline" href={indexUrl} target="_blank" rel="noopener noreferrer" data-testid="index-link">Create the index in the Firebase console (project administrators)<ExternalLink aria-hidden className="size-3" /></a> : null}
        </span>
        {detail || error.code ? (
          <details className="w-full min-w-0 text-xs" data-testid="error-details">
            <summary className="cursor-pointer select-none opacity-80">Technical details</summary>
            <pre className="mt-1 max-h-40 w-full overflow-auto whitespace-pre-wrap break-all rounded bg-muted/50 p-2 text-[11px]">{`category: ${category}\ncode: ${error.code}${detail ? `\n${detail}` : ""}`}</pre>
          </details>
        ) : null}
      </AlertDescription>
    </Alert>
  );
}

export function StaleBanner({ updatedAt, error }: { updatedAt: number | null; error: ApiFailure | null }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { if (!error) return; const t = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(t); }, [error]);
  if (!error || updatedAt == null) return null;
  const secs = Math.max(0, Math.round((now - updatedAt) / 1000));
  return (
    <Alert role="status" data-testid="stale-banner" className="border-warn/40">
      <WifiOff aria-hidden />
      <AlertTitle>Reconnecting…</AlertTitle>
      <AlertDescription>The server could not be reached. Showing the last data received {secs}s ago, which may be out of date.</AlertDescription>
    </Alert>
  );
}

export function EmptyState({ title, children, action }: { title: string; children?: React.ReactNode; action?: React.ReactNode }) {
  return (
    <div className="flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed p-10 text-center" data-testid="empty-state">
      <p className="font-medium">{title}</p>
      {children ? <div className="max-w-md text-sm text-muted-foreground">{children}</div> : null}
      {action}
    </div>
  );
}

export function Spinner({ label = "Loading" }: { label?: string }) {
  return <span role="status" className="inline-flex items-center gap-2 text-sm text-muted-foreground"><Loader2 aria-hidden className="size-4 animate-spin" />{label}</span>;
}

export const fmt = {
  pct: (v: number | null | undefined, d = 0) => (v == null ? "N/A" : `${v.toFixed(d)}%`),
  num: (v: number | null | undefined, d = 1) => (v == null ? "N/A" : v.toFixed(d)),
  mib: (v: number | null | undefined) => (v == null ? "N/A" : v >= 1024 ? `${(v / 1024).toFixed(1)} GiB` : `${v.toFixed(0)} MiB`),
  ms: (v: number | null | undefined) => (v == null ? "N/A" : v < 1000 ? `${v.toFixed(0)} ms` : `${(v / 1000).toFixed(2)} s`),
  s2ms: (v: number | null | undefined) => (v == null ? "N/A" : fmt.ms(v * 1000)),
};

"use client";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { SidebarInset, SidebarProvider, SidebarTrigger } from "@/components/ui/sidebar";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { AppSidebar } from "./app-sidebar";
import { ConsoleProvider, RANGES, useConsole, type Range } from "./console-context";
import { ErrorState, Spinner, StaleBanner } from "./status";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { isLiveStatus, shortId } from "@/lib/firebase/runtime-state";

/** The 2026-11-30 failure: the Kaggle runtime was online in project "Default" while the console showed another project's never-connected runtime. */
function LiveElsewhere() {
  const c = useConsole();
  if (!c.liveElsewhere.length || c.runtimes.some((r) => isLiveStatus(r.status))) return null;
  return (
    <Alert className="border-warn/40" data-testid="live-elsewhere">
      <AlertTitle>A runtime is connected in another project</AlertTitle>
      <AlertDescription className="flex min-w-0 flex-col items-start gap-1">
        {c.liveElsewhere.slice(0, 3).map((r) => {
          const proj = c.projects.find((p) => p.id === r.project_id);
          return (
            <span key={r.id} className="flex min-w-0 flex-wrap items-center gap-2 break-words">
              <span><b>{r.name}</b> <span className="tabular" title={r.id}>({shortId(r.id)})</span> is {r.status} in project <b>{proj?.name ?? shortId(r.project_id)}</b> <span className="tabular" title={r.project_id}>({shortId(r.project_id)})</span>.</span>
              {proj ? <Button size="xs" variant="outline" onClick={() => { c.setProjectId(proj.id); c.setRuntimeId(r.id); }} data-testid="switch-to-live">Switch to it</Button> : null}
            </span>
          );
        })}
      </AlertDescription>
    </Alert>
  );
}

function Header({ devAuth }: { devAuth: boolean }) {
  const c = useConsole();
  return (
    <header className="sticky top-0 z-10 flex h-12 items-center gap-2 border-b bg-background/80 px-3 backdrop-blur">
      <SidebarTrigger aria-label="Toggle navigation" />
      <Separator orientation="vertical" className="h-5" />
      <span className="min-w-0 truncate text-sm text-muted-foreground" data-testid="crumb" title={`workspace ${c.workspace?.id ?? "?"} · project ${c.project?.id ?? "?"}${c.runtime ? ` · runtime ${c.runtime.id}` : ""}`}>{c.workspace?.name ?? "…"} / {c.project?.name ?? "…"}{c.runtime ? <span className="hidden sm:inline"> / {c.runtime.name} <span className="tabular">({shortId(c.runtime.id)})</span></span> : null}</span>
      <div className="ml-auto flex items-center gap-2">
        {devAuth ? <span className="rounded-md border border-mock/60 px-2 py-0.5 text-xs text-mock" data-testid="dev-auth-banner" title="Local development login. Not available in production.">DEV AUTH</span> : null}
        <Select items={RANGES.map((r) => ({ value: r, label: `Last ${r}` }))} value={c.range} onValueChange={(v) => v && c.setRange(v as Range)}>
          <SelectTrigger size="sm" aria-label="Time range" data-testid="range-picker"><SelectValue /></SelectTrigger>
          <SelectContent>{RANGES.map((r) => <SelectItem key={r} value={r}>Last {r}</SelectItem>)}</SelectContent>
        </Select>
      </div>
    </header>
  );
}

function Gate({ children }: { children: React.ReactNode }) {
  const c = useConsole();
  const router = useRouter();
  const none = !c.loading && !c.error && c.workspaces !== null && c.workspaces.length === 0;
  useEffect(() => { if (none) router.replace("/onboarding"); }, [none, router]);
  if (c.error && !c.workspaces) return <div className="p-6"><ErrorState error={c.error} title="Could not load your workspace" onRetry={() => location.reload()} /></div>;
  if (c.loading || none) return <div className="p-6"><Spinner label="Loading workspace" /></div>;
  return <>{c.runtimesError ? <div className="px-4 pt-4"><StaleBanner updatedAt={c.runtimesUpdatedAt} error={c.runtimesError} /></div> : null}<div className="mb-4 empty:hidden"><LiveElsewhere /></div>{children}</>;
}

export function ConsoleShell({ children, authSlot, devAuth, publicApiUrl }: { children: React.ReactNode; authSlot?: React.ReactNode; devAuth: boolean; publicApiUrl: string }) {
  return (
    <ConsoleProvider publicApiUrl={publicApiUrl}>
      <SidebarProvider>
        <AppSidebar authSlot={authSlot} />
        <SidebarInset>
          <Header devAuth={devAuth} />
          <main className="flex-1 p-4 md:p-6" id="main"><Gate>{children}</Gate></main>
        </SidebarInset>
      </SidebarProvider>
    </ConsoleProvider>
  );
}

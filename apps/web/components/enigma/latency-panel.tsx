"use client";
import { useEffect, useSyncExternalStore } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { fmt } from "@/components/enigma/status";
import { useConsole } from "@/components/enigma/console-context";
import { auth } from "@/lib/firebase/client";
import { onDrop } from "@/lib/firebase/live";
import { buildExport, clearSamples, getSamples, setScope, subscribeSamples, summarize, toCsv, type Sample } from "@/lib/latency";

const KEY = "enigma.latency";
const listeners = new Set<() => void>();
const read = () => { try { return window.localStorage.getItem(KEY) === "1"; } catch { return false; } };
function write(on: boolean) { try { window.localStorage.setItem(KEY, on ? "1" : "0"); } catch { /* private mode: the choice lasts until reload */ } listeners.forEach((f) => f()); }
const subscribe = (f: () => void) => { listeners.add(f); return () => { listeners.delete(f); }; };

/** Off unless the user turns it on. */
export const useLatencyRecording = () => useSyncExternalStore(subscribe, read, () => false);

const NONE: Sample[] = [];
onDrop(clearSamples);                                                         // sign-out

async function download(kind: "json" | "csv") {
  const data = await buildExport(getSamples());
  const url = URL.createObjectURL(new Blob([kind === "json" ? JSON.stringify(data, null, 1) : toCsv(data)], { type: kind === "json" ? "application/json" : "text/csv" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = `enigma-latency-${data.exported_at.replace(/[:.]/g, "-")}.${kind}`;
  a.click();
  URL.revokeObjectURL(url);
}

export function LatencyPanel() {
  const on = useLatencyRecording();
  const workspace = useConsole().workspace?.id;
  useEffect(() => { if (workspace) setScope(`${auth().currentUser?.uid ?? ""}:${workspace}`); }, [workspace]);
  const samples = useSyncExternalStore(subscribeSamples, getSamples, () => NONE);
  const rows = summarize(samples);
  const widest = Math.max(1, ...rows.map((r) => r.last ?? 0));
  const newest = samples[samples.length - 1];
  const ok = samples.filter((s) => s.status === "succeeded").length;
  const t = newest?.timing;
  return (
    <Card size="sm" data-testid="latency-panel">
      <CardHeader><CardTitle>Latency</CardTitle></CardHeader>
      <CardContent className="flex flex-col gap-2 text-xs">
        <label className="flex items-center gap-2"><Switch checked={on} onCheckedChange={write} data-testid="latency-toggle" />Record timings in this tab</label>
        {!samples.length ? <p className="text-muted-foreground">{on ? "Send a prompt to record the first request." : "Off. Nothing is recorded."}</p> : (
          <>
            <p className="text-muted-foreground" data-testid="latency-count">Last request: {newest.status}, at {new Date(newest.at).toLocaleTimeString()}. Percentiles from {ok} successful request{ok === 1 ? "" : "s"}{ok < 20 ? "; p95 and p99 mean little below 20" : ""}.</p>
            <table className="w-full tabular">
              <caption className="sr-only">Time per phase in milliseconds: last request, then 50th, 95th and 99th percentile</caption>
              <thead><tr className="text-left text-muted-foreground"><th scope="col" className="font-normal">Phase</th><th scope="col" className="text-right font-normal">Last</th><th scope="col" className="text-right font-normal">p50</th><th scope="col" className="text-right font-normal">p95</th><th scope="col" className="text-right font-normal">p99</th></tr></thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.key} data-testid={`latency-${r.key}`} title={`measured by the ${r.source === "server" ? "Firestore server clock" : r.source === "connector" ? "connector's clock" : "this browser's clock"}; n=${r.n}`}>
                    <th scope="row" className="py-0.5 pr-1 text-left font-normal">
                      {r.label} <span className="text-muted-foreground">({r.source})</span>
                      <span aria-hidden className="mt-0.5 block h-1 rounded bg-primary/60" style={{ width: `${((r.last ?? 0) / widest) * 100}%` }} />
                    </th>
                    <td className="text-right">{fmt.ms(r.last)}</td><td className="text-right">{fmt.ms(r.p50)}</td><td className="text-right">{fmt.ms(r.p95)}</td><td className="text-right">{fmt.ms(r.p99)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <p className="text-muted-foreground">{t ? `Connector ${t.connector_version ?? "?"}, ${t.profile ?? "?"} profile, ${t.http ?? "?"} transport.` : "This runtime did not report connector timings (set ENIGMA_TIMING=1)."} Phases overlap and do not add up.</p>
            <div className="flex flex-wrap gap-1">
              <Button variant="outline" size="xs" onClick={() => void download("json")} data-testid="latency-export-json">Download JSON</Button>
              <Button variant="outline" size="xs" onClick={() => void download("csv")} data-testid="latency-export-csv">Download CSV</Button>
              <Button variant="ghost" size="xs" onClick={clearSamples}>Clear</Button>
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}

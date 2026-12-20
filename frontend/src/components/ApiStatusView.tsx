/*
Shared body of the API Status pages (issue #5): live health of each system component, any
scheduled maintenance, and API call volume. The merchant page passes its own calls; the admin
page passes platform-wide calls and adds a busiest-merchants section as children.

Chart colors were validated for colorblind readers (dataviz validator): green vs red fails
(protan ΔE 3.3), so succeeded calls are the neutral grey context and only failures are red.
Health states always pair their color with an icon and a text label.
*/

import { useState } from "react";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { formatPercent, pluralCalls } from "../lib/format";
import type { ApiStatus, EndpointUsage, HealthState, UsagePoint, UsageRange } from "../types";

const SUCCEEDED_COLOR = "#919191";
const FAILED_COLOR = "#FF5449";
const AXIS_TICK = { fontSize: 11, fill: "#919191", fontFamily: "IBM Plex Mono, monospace" };

const HEALTH: Record<HealthState, { color: string; glyph: string; glyphColor: string; label: string }> = {
  operational: { color: "#1E7A46", glyph: "✓", glyphColor: "#FFFFFF", label: "Operational" },
  degraded: { color: "#FBB315", glyph: "!", glyphColor: "#000000", label: "Degraded" },
  down: { color: "#FF5449", glyph: "✕", glyphColor: "#FFFFFF", label: "Down" },
};

const OVERALL_HEADLINE: Record<HealthState, string> = {
  operational: "All systems operational",
  degraded: "Some systems are degraded",
  down: "Major outage",
};

// ---------- formatting ----------

function formatCount(n: number): string {
  return n >= 10_000 ? new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(n) : n.toLocaleString();
}

function formatLatency(ms: number | null): string {
  if (ms === null) return "—";
  if (ms < 1) return "<1 ms";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)} s` : `${Math.round(ms)} ms`;
}

function bucketLabel(iso: string, range: UsageRange): string {
  const date = new Date(iso);
  return range === "24h"
    ? date.toLocaleTimeString("en-KE", { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString("en-KE", { weekday: "short", day: "numeric" });
}

function bucketRange(iso: string, range: UsageRange): string {
  const start = new Date(iso);
  if (range === "7d") return start.toLocaleDateString("en-KE", { weekday: "long", month: "short", day: "numeric" });
  const end = new Date(start.getTime() + 3_600_000);
  const time = (d: Date) => d.toLocaleTimeString("en-KE", { hour: "2-digit", minute: "2-digit" });
  return `${start.toLocaleDateString("en-KE", { month: "short", day: "numeric" })}, ${time(start)}–${time(end)}`;
}

function formatWindow(startsAt: string, endsAt: string): string {
  const start = new Date(startsAt);
  const end = new Date(endsAt);
  const day = start.toLocaleDateString("en-KE", { weekday: "short", month: "short", day: "numeric" });
  const time = (d: Date) => d.toLocaleTimeString("en-KE", { hour: "2-digit", minute: "2-digit" });
  return `${day}, ${time(start)}–${time(end)}`;
}

// ---------- small pieces ----------

function HealthBadge({ state, size = 20 }: { state: HealthState; size?: number }) {
  const h = HEALTH[state];
  return (
    <span
      aria-hidden
      className="inline-flex items-center justify-center rounded-full font-bold shrink-0"
      style={{ width: size, height: size, backgroundColor: h.color, color: h.glyphColor, fontSize: size * 0.55 }}
    >
      {h.glyph}
    </span>
  );
}

function StatTile({ label, value, sub }: { label: string; value: string; sub: string }) {
  return (
    <div className="rounded-neu-lg shadow-neu-raised-sm bg-surface p-5 flex-1 min-w-[180px]">
      <p className="text-xs text-secondary mb-2">{label}</p>
      <p className="font-display font-semibold text-2xl">{value}</p>
      <p className="text-xs text-secondary mt-1 font-mono">{sub}</p>
    </div>
  );
}

function UsageTooltip({ active, payload, range }: any) {
  if (!active || !payload?.length) return null;
  const point = payload[0].payload as UsagePoint & { succeeded: number };
  return (
    <div
      className="bg-surface px-3 py-2 font-mono text-xs"
      style={{ borderRadius: 14, boxShadow: "8px 8px 20px rgba(0,0,0,0.12), -8px -8px 20px rgba(255,255,255,0.9)" }}
    >
      <p className="mb-1">{bucketRange(point.bucket_start, range)}</p>
      <p><span style={{ color: SUCCEEDED_COLOR }}>■</span> Succeeded {point.succeeded.toLocaleString()}</p>
      <p><span style={{ color: FAILED_COLOR }}>■</span> Failed {point.failed.toLocaleString()}</p>
      <p className="text-secondary mt-1">Total {point.calls.toLocaleString()}</p>
    </div>
  );
}

function UsageChart({ series, range }: { series: UsagePoint[]; range: UsageRange }) {
  const [showTable, setShowTable] = useState(false);
  const data = series.map((p) => ({ ...p, succeeded: p.calls - p.failed, label: bucketLabel(p.bucket_start, range) }));

  return (
    <>
      <div className="flex items-center justify-between mb-4">
        <div className="flex items-center gap-4 text-xs text-secondary">
          <span className="flex items-center gap-1.5">
            <span className="inline-block w-3 h-3 rounded-sm" style={{ backgroundColor: SUCCEEDED_COLOR }} /> Succeeded
          </span>
          <span className="flex items-center gap-1.5">
            <span className="inline-block w-3 h-3 rounded-sm" style={{ backgroundColor: FAILED_COLOR }} /> Failed (4xx / 5xx)
          </span>
        </div>
        <button
          onClick={() => setShowTable((v) => !v)}
          className="text-xs uppercase tracking-wide px-2 py-1 rounded-neu-sm shadow-neu-raised-sm hover:shadow-neu-hover active:shadow-neu-inset-sm transition-shadow"
        >
          {showTable ? "Show chart" : "Show table"}
        </button>
      </div>

      {showTable ? (
        <table className="w-full text-sm font-mono">
          <thead>
            <tr className="text-xs text-secondary text-left">
              <th className="py-2 font-normal">{range === "24h" ? "Hour" : "Day"}</th>
              <th className="py-2 font-normal text-right">Calls</th>
              <th className="py-2 font-normal text-right">Failed</th>
            </tr>
          </thead>
          <tbody>
            {data.map((p) => (
              <tr key={p.bucket_start} className="border-t border-black/5">
                <td className="py-1.5">{bucketRange(p.bucket_start, range)}</td>
                <td className="py-1.5 text-right">{p.calls.toLocaleString()}</td>
                <td className="py-1.5 text-right">{p.failed.toLocaleString()}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <div style={{ width: "100%", height: 220 }}>
          <ResponsiveContainer>
            <BarChart data={data} margin={{ top: 4, right: 8, left: 0, bottom: 0 }} barCategoryGap={range === "24h" ? 3 : 16}>
              <CartesianGrid strokeDasharray="3 3" stroke="rgba(0,0,0,0.08)" vertical={false} />
              <XAxis
                dataKey="label"
                tick={AXIS_TICK}
                axisLine={{ stroke: "rgba(0,0,0,0.08)" }}
                tickLine={false}
                interval={range === "24h" ? 3 : 0}
              />
              <YAxis tick={AXIS_TICK} axisLine={false} tickLine={false} width={40} allowDecimals={false} />
              <Tooltip content={<UsageTooltip range={range} />} cursor={{ fill: "rgba(0,0,0,0.04)" }} />
              {/* 2px surface-colored stroke = the gap between stacked segments */}
              <Bar dataKey="succeeded" stackId="calls" fill={SUCCEEDED_COLOR} stroke="#FFFFFF" strokeWidth={2} radius={[4, 4, 0, 0]} />
              <Bar dataKey="failed" stackId="calls" fill={FAILED_COLOR} stroke="#FFFFFF" strokeWidth={2} radius={[4, 4, 0, 0]} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}
    </>
  );
}

function EndpointTable({ endpoints }: { endpoints: EndpointUsage[] }) {
  return (
    <div>
      {endpoints.map((e, index) => (
        <div key={`${e.method} ${e.path}`}>
          <div className="flex items-center justify-between py-3 gap-4">
            <div className="flex items-center gap-3 min-w-0">
              <span className="font-mono text-[11px] uppercase tracking-wider px-3 py-1 rounded-neu-full shadow-neu-raised-sm text-secondary shrink-0">
                {e.method}
              </span>
              <span className="font-mono text-sm truncate" title={e.path}>{e.path}</span>
            </div>
            <div className="flex items-center gap-6 font-mono text-sm shrink-0">
              <span className="whitespace-nowrap">{pluralCalls(e.calls)}</span>
              <span className="text-secondary w-28 text-right whitespace-nowrap">{formatPercent(e.failed, e.calls)} failed</span>
            </div>
          </div>
          {index < endpoints.length - 1 && <hr className="ledger-divider" />}
        </div>
      ))}
    </div>
  );
}

// ---------- page body ----------

export function ApiStatusView({
  data,
  error,
  updatedAt,
  range,
  onRangeChange,
  intro,
  emptyMessage,
  children,
}: {
  data: ApiStatus | null;
  error: string | null;
  updatedAt: Date | null;
  range: UsageRange;
  onRangeChange: (range: UsageRange) => void;
  intro: string;
  emptyMessage: string;
  children?: React.ReactNode;
}) {
  if (!data && error) return <p className="text-error text-sm">{error}</p>;
  if (!data) return <p className="text-secondary text-sm">Loading…</p>;

  const { health, maintenance, usage } = data;
  const now = Date.now();
  const failed = usage.client_errors + usage.server_errors;

  return (
    <div className="max-w-3xl flex flex-col gap-6">
      <div className="flex items-end justify-between gap-4 flex-wrap">
        <div>
          <p className="text-xs uppercase tracking-wide text-secondary mb-2">API Status</p>
          <p className="text-secondary text-sm">{intro}</p>
        </div>
        <div className="flex items-center gap-3">
          {updatedAt && (
            <span className="text-xs text-secondary font-mono" title="Refreshes every 30 seconds">
              {error ? "Refresh failed · " : "Updated "}
              {updatedAt.toLocaleTimeString("en-KE", { hour: "2-digit", minute: "2-digit", second: "2-digit" })}
            </span>
          )}
          <div className="flex rounded-neu-md shadow-neu-inset-sm p-1">
            {(["24h", "7d"] as UsageRange[]).map((option) => (
              <button
                key={option}
                onClick={() => onRangeChange(option)}
                className={`px-3 py-1 text-xs font-medium rounded-neu-sm transition-shadow ${
                  range === option ? "shadow-neu-raised-sm bg-surface" : "text-secondary"
                }`}
              >
                {option === "24h" ? "24 hours" : "7 days"}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* Health */}
      <section className="rounded-neu-lg shadow-neu-raised-sm bg-surface p-6">
        <div className="flex items-center gap-3 mb-4">
          <HealthBadge state={health.status} size={26} />
          <p className="font-display font-semibold text-lg">{OVERALL_HEADLINE[health.status]}</p>
        </div>
        <div>
          {health.components.map((component, index) => (
            <div key={component.key}>
              <div className="flex items-center justify-between py-3 gap-4">
                <div className="flex items-center gap-3 min-w-0">
                  <HealthBadge state={component.status} size={18} />
                  <div className="min-w-0">
                    <p className="text-sm font-medium">{component.name}</p>
                    <p className="text-xs text-secondary">{component.detail}</p>
                  </div>
                </div>
                <div className="flex items-center gap-4 shrink-0">
                  {component.latency_ms !== null && (
                    <span className="text-xs text-secondary font-mono">{formatLatency(component.latency_ms)}</span>
                  )}
                  <span className="font-mono text-[11px] uppercase tracking-wider">{HEALTH[component.status].label}</span>
                </div>
              </div>
              {index < health.components.length - 1 && <hr className="ledger-divider" />}
            </div>
          ))}
        </div>
      </section>

      {/* Maintenance */}
      {maintenance.length > 0 && (
        <section className="rounded-neu-lg shadow-neu-raised-sm bg-surface p-6">
          <p className="text-xs uppercase tracking-wide text-secondary mb-3">Scheduled maintenance</p>
          {maintenance.map((window) => {
            const inProgress = new Date(window.starts_at).getTime() <= now;
            return (
              <div key={window.id} className="py-2">
                <div className="flex items-center gap-2">
                  {inProgress && <HealthBadge state="degraded" size={16} />}
                  <p className="text-sm font-medium">
                    {window.title}
                    {inProgress && <span className="text-secondary font-normal"> · in progress</span>}
                  </p>
                </div>
                <p className="text-xs text-secondary font-mono mt-0.5">{formatWindow(window.starts_at, window.ends_at)}</p>
                {window.description && <p className="text-xs text-secondary mt-1">{window.description}</p>}
              </div>
            );
          })}
        </section>
      )}

      {/* Usage */}
      <div className="flex gap-4 flex-wrap">
        <StatTile
          label="API calls"
          value={formatCount(usage.total_calls)}
          sub={`${usage.test_calls.toLocaleString()} test · ${usage.live_calls.toLocaleString()} live`}
        />
        <StatTile
          label="Failed"
          value={formatPercent(failed, usage.total_calls)}
          sub={`${usage.client_errors.toLocaleString()} 4xx · ${usage.server_errors.toLocaleString()} 5xx`}
        />
        <StatTile
          label="Median response"
          value={formatLatency(usage.p50_latency_ms)}
          sub={`95th percentile ${formatLatency(usage.p95_latency_ms)}`}
        />
      </div>

      <section className="rounded-neu-lg shadow-neu-raised-sm bg-surface p-6">
        <p className="text-xs uppercase tracking-wide text-secondary mb-4">
          Calls per {range === "24h" ? "hour" : "day"} · last {range === "24h" ? "24 hours" : "7 days"}
        </p>
        {usage.total_calls === 0 ? (
          <p className="text-secondary text-sm">{emptyMessage}</p>
        ) : (
          <UsageChart series={usage.series} range={range} />
        )}
      </section>

      {usage.top_endpoints.length > 0 && (
        <section className="rounded-neu-lg shadow-neu-raised-sm bg-surface p-6">
          <p className="text-xs uppercase tracking-wide text-secondary mb-2">Busiest endpoints</p>
          <EndpointTable endpoints={usage.top_endpoints} />
        </section>
      )}

      {children}
    </div>
  );
}

/* Admin API Status page (issue #5): system health plus API calls across every merchant. */

import { useState } from "react";
import { ApiStatusView } from "../../components/ApiStatusView";
import { formatPercent, pluralCalls } from "../../lib/format";
import { useApiStatus } from "../../lib/useApiStatus";
import type { AdminApiStatus, UsageRange } from "../../types";

export function AdminApiStatusPage() {
  const [range, setRange] = useState<UsageRange>("24h");
  const { data, error, updatedAt } = useApiStatus<AdminApiStatus>("/api/v1/admin/api-status", range);
  const merchants = data?.top_merchants ?? [];

  return (
    <ApiStatusView
      data={data}
      error={error}
      updatedAt={updatedAt}
      range={range}
      onRangeChange={setRange}
      intro="System health, and API calls across every merchant (test and live). Dashboard activity isn't counted."
      emptyMessage="No API calls on the platform in this period."
    >
      {merchants.length > 0 && (
        <section className="rounded-neu-lg shadow-neu-raised-sm bg-surface p-6">
          <p className="text-xs uppercase tracking-wide text-secondary mb-2">Busiest merchants</p>
          {merchants.map((merchant, index) => (
            <div key={merchant.merchant_id}>
              <div className="flex items-center justify-between py-3 gap-4">
                <div className="min-w-0">
                  <p className="text-sm font-medium truncate">{merchant.business_name}</p>
                  <p className="text-xs text-secondary font-mono">{merchant.merchant_id.slice(0, 8)}…</p>
                </div>
                <div className="flex items-center gap-6 font-mono text-sm shrink-0">
                  <span className="whitespace-nowrap">{pluralCalls(merchant.calls)}</span>
                  <span className="text-secondary w-28 text-right whitespace-nowrap">
                    {formatPercent(merchant.failed, merchant.calls)} failed
                  </span>
                </div>
              </div>
              {index < merchants.length - 1 && <hr className="ledger-divider" />}
            </div>
          ))}
        </section>
      )}
    </ApiStatusView>
  );
}

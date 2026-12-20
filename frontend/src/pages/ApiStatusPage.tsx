/* Merchant API Status page (issue #5): system health plus this merchant's own API calls. */

import { useState } from "react";
import { ApiStatusView } from "../components/ApiStatusView";
import { useApiStatus } from "../lib/useApiStatus";
import type { ApiStatus, UsageRange } from "../types";

export function ApiStatusPage() {
  const [range, setRange] = useState<UsageRange>("24h");
  const { data, error, updatedAt } = useApiStatus<ApiStatus>("/api/v1/dashboard/api-status", range);

  return (
    <ApiStatusView
      data={data}
      error={error}
      updatedAt={updatedAt}
      range={range}
      onRangeChange={setRange}
      intro="System health, and the calls your integration makes with your API keys (secret and publishable). Dashboard activity isn't counted."
      emptyMessage="No API calls in this period. Calls made with your API keys show up here within seconds."
    />
  );
}

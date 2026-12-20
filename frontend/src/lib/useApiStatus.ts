/* Loads an API status payload and refreshes it every 30 seconds (issue #5). */

import { useCallback, useEffect, useState } from "react";
import { api } from "./api";
import type { ApiStatus, UsageRange } from "../types";

const REFRESH_MS = 30_000;

export function useApiStatus<T extends ApiStatus>(url: string, range: UsageRange) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await api.get<T>(url, { params: { range } });
      setData(res.data);
      setError(null);
      setUpdatedAt(new Date());
    } catch (err: any) {
      const detail = err.response?.data?.detail;
      setError(typeof detail === "string" ? detail : "Failed to load API status");
    }
  }, [url, range]);

  useEffect(() => {
    load();
    const timer = window.setInterval(load, REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [load]);

  return { data, error, updatedAt };
}

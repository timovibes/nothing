/*formats minor-unit integers (e.g. 2439875) into proper currency display (e.g. KES 24,398.75) —
used everywhere money appears in the UI. Each currency has its own number of decimal places
(KES 2, UGX 0, KWD 3), the same ISO 4217 values the backend's currencies table uses. */

const decimalPlacesCache = new Map<string, number>();

export function decimalPlaces(currency: string): number {
  let places = decimalPlacesCache.get(currency);
  if (places === undefined) {
    try {
      places = new Intl.NumberFormat("en", { style: "currency", currency }).resolvedOptions().maximumFractionDigits ?? 2;
    } catch {
      places = 2; // not a code the browser knows
    }
    decimalPlacesCache.set(currency, places);
  }
  return places;
}

export function formatMoney(amountMinor: number, currency: string): string {
  const places = decimalPlaces(currency);
  const major = amountMinor / 10 ** places;
  const formatted = major.toLocaleString("en-KE", {
    minimumFractionDigits: places,
    maximumFractionDigits: places,
  });
  return `${currency} ${formatted}`;
}

export function formatDate(isoString: string): string {
  const date = new Date(isoString);
  return date.toLocaleDateString("en-KE", {
    month: "short",
    day: "numeric",
  });
}

export function formatDateTime(isoString: string): string {
  return new Date(isoString).toLocaleString("en-KE", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function shortId(id: string): string {
  return id.slice(0, 8) + "…";
}

export function pluralCalls(n: number): string {
  return `${n.toLocaleString()} ${n === 1 ? "call" : "calls"}`;
}

export function formatPercent(part: number, total: number): string {
  if (total === 0 || part === 0) return "0%";
  const pct = (part / total) * 100;
  return pct < 0.1 ? "<0.1%" : `${pct.toFixed(pct < 10 ? 1 : 0)}%`;
}

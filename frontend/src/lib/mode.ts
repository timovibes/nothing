// Which money the dashboard shows: test (sandbox keys) or live. The two are kept apart on the
// backend; the dashboard asks for one at a time with ?mode=, added to every dashboard request
// by the interceptor in api.ts. Remembered per browser, and test by default, like the API.

export type Mode = "test" | "live";

const STORAGE_KEY = "dashboard_mode";

export function getMode(): Mode {
  return localStorage.getItem(STORAGE_KEY) === "live" ? "live" : "test";
}

export function setMode(mode: Mode) {
  localStorage.setItem(STORAGE_KEY, mode);
}

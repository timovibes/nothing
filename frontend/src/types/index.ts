// TypeScript types mirroring the exact shapes our backend actually returns — kept in sync with
// the Pydantic response schemas from Modules 2–7.

export interface Merchant {
  id: string;
  business_name: string;
  business_email: string;
  country: string;
  default_currency: string;
  kyc_status: "pending" | "under_review" | "approved" | "rejected";
  is_live_mode_enabled: boolean;
}

export interface WalletBalance {
  currency: string;
  livemode: boolean;
  available_balance_minor: number;
  total_settled_minor: number;
  updated_at: string;
}

export interface PaymentIntent {
  id: string;
  customer_id: string | null;
  amount_minor: number;
  currency: string;
  status:
    | "requires_payment_method"
    | "requires_confirmation"
    | "processing"
    | "succeeded"
    | "declined"
    | "canceled";
  description: string | null;
  failure_reason: string | null;
  livemode: boolean;
  fee_minor: number | null;
  processor_reference: string | null;
  created_at: string;
  updated_at: string;
}

export interface ApiKey {
  id: string;
  key_type: "pk_test" | "sk_test" | "pk_live" | "sk_live";
  display_prefix: string;
  is_active: boolean;
  created_at: string;
  revoked_at: string | null;
}

export interface ApiKeyCreated {
  id: string;
  key_type: "pk_test" | "sk_test" | "pk_live" | "sk_live";
  display_prefix: string;
  raw_key: string;
  created_at: string;
}

// The deliberately narrow shape the checkout-scoped backend route returns —
// no merchant_id, no customer_id, no internal fields. See PaymentIntentCheckoutResponse.
export interface CheckoutIntent {
  id: string;
  amount_minor: number;
  currency: string;
  description: string | null;
  status: PaymentIntent["status"];
}

export interface CheckoutPaymentMethodCreated {
  id: string;
  card_brand: string;
  card_last4: string;
  card_exp_month: number;
  card_exp_year: number;
  created_at: string;
}

export interface Refund {
  id: string;
  payment_intent_id: string;
  amount_minor: number;
  currency: string;
  livemode: boolean;
  status: "succeeded" | "failed";
  reason: string | null;
  created_at: string;
}

export interface MerchantProfile {
  id: string;
  business_name: string;
  business_email: string;
  country: string;
  default_currency: string;
  kyc_status: "pending" | "under_review" | "approved" | "rejected";
  kyc_rejection_reason: string | null;
  settlement_bank_name: string | null;
  settlement_account_number: string | null;
  settlement_account_name: string | null;
  is_live_mode_enabled: boolean;
  payouts_frozen_at: string | null; // set while the ledger check found their live money doesn't add up
  created_at: string;
}

// What the admin merchant endpoints return: the profile plus what only admins may see
export interface AdminMerchantProfile extends MerchantProfile {
  payouts_frozen_reason: string | null;
}

// Ledger reconciliation — mirrors backend app/schemas/reconciliation.py
export interface LedgerMismatch {
  check: "wallet" | "transaction" | "payout";
  merchant_id: string | null;
  business_name: string | null;
  livemode: boolean;
  currency: string;
  reference_id: string | null;
  detail: string;
}

export interface ReconciliationRun {
  id: string;
  wallets_checked: number;
  transactions_checked: number;
  mismatches: LedgerMismatch[];
  created_at: string;
}

export interface LiveApiKeyCreated {
  id: string;
  key_type: "pk_live" | "sk_live";
  display_prefix: string;
  raw_key: string;
  created_at: string;
}

export interface FraudCase {
  id: string;
  payment_intent_id: string;
  merchant_id: string;
  risk_score: number;
  status: "pending" | "approved" | "rejected";
  reviewed_by: string | null;
  reviewed_at: string | null;
  created_at: string;
}

export interface SystemSetting {
  id: string;
  key: string;
  value: Record<string, unknown>;
  description: string | null;
  updated_at: string;
}

export interface FeatureFlag {
  id: string;
  key: string;
  merchant_id: string | null;
  enabled: boolean;
  description: string | null;
  created_at: string;
}

export interface MaintenanceWindow {
  id: string;
  title: string;
  description: string | null;
  starts_at: string;
  ends_at: string;
  created_at: string;
}

// "format" added in Phase 1 (backend now supports CSV and PDF export) — was missing
// from this type before, which is what blocked AdminReportsPage from referencing it.
export interface ReportExport {
  id: string;
  report_type: string;
  format: "csv" | "pdf" | string;
  status: "pending" | "completed" | "failed" | string;
  file_path: string | null;
  error_message: string | null;
  created_at: string;
  completed_at: string | null;
}

// New in Phase 2 — mirrors backend's ReportSummaryResponse / DailyRevenuePoint /
// StatusBreakdownPoint schemas exactly, for the /admin/reports/summary endpoint.
export interface DailyRevenuePoint {
  date: string;
  amount_minor: number;
  count: number;
}

export interface StatusBreakdownPoint {
  status: string;
  count: number;
}

export interface ReportSummary {
  daily_revenue: DailyRevenuePoint[];
  status_breakdown: StatusBreakdownPoint[];
}

export interface StaffMember {
  id: string;
  email: string;
  full_name: string;
  role: "merchant_owner" | "merchant_staff" | "admin" | "customer";
  is_active: boolean;
  created_at: string;
}
// API status page (issue #5) — mirrors backend app/schemas/api_status.py
export type HealthState = "operational" | "degraded" | "down";
export type UsageRange = "24h" | "7d";

export interface ComponentHealth {
  key: "api" | "database" | "redis" | "worker";
  name: string;
  status: HealthState;
  detail: string;
  latency_ms: number | null;
}

export interface HealthReport {
  status: HealthState;
  checked_at: string;
  components: ComponentHealth[];
}

export interface UsagePoint {
  bucket_start: string;
  calls: number;
  failed: number;
}

export interface EndpointUsage {
  method: string;
  path: string;
  calls: number;
  failed: number;
}

export interface UsageSummary {
  range: UsageRange;
  total_calls: number;
  live_calls: number;
  test_calls: number;
  client_errors: number;
  server_errors: number;
  p50_latency_ms: number | null;
  p95_latency_ms: number | null;
  series: UsagePoint[];
  top_endpoints: EndpointUsage[];
}

export interface MerchantUsage {
  merchant_id: string;
  business_name: string;
  calls: number;
  failed: number;
}

export interface ApiStatus {
  health: HealthReport;
  maintenance: MaintenanceWindow[];
  usage: UsageSummary;
}

export interface AdminApiStatus extends ApiStatus {
  top_merchants: MerchantUsage[];
}

/*
Admin view of the nightly ledger check: the latest result, the merchants whose payouts it froze,
and the earlier checks. An admin can also run the check at any time, and unfreeze a merchant once
their books add up again. The backend checks that itself and says what is still wrong if not.
*/

import { useEffect, useState } from "react";
import { api } from "../../lib/api";
import { formatDateTime } from "../../lib/format";
import type { AdminMerchantProfile, LedgerMismatch, ReconciliationRun } from "../../types";

const STALE_AFTER_MS = 25 * 60 * 60 * 1000; // a nightly check older than this was missed

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString()} ${n === 1 ? one : many}`;
}

function resultText(run: ReconciliationRun): string {
  return run.mismatches.length === 0 ? "Everything adds up" : plural(run.mismatches.length, "mismatch", "mismatches");
}

function checkedText(run: ReconciliationRun): string {
  return `${plural(run.wallets_checked, "wallet", "wallets")} · ${plural(run.transactions_checked, "transaction", "transactions")}`;
}

function MismatchList({ mismatches }: { mismatches: LedgerMismatch[] }) {
  return (
    <ul className="flex flex-col gap-3">
      {mismatches.map((mismatch, index) => (
        <li key={index} className="text-sm">
          <span className="font-medium">{mismatch.business_name ?? "Unknown merchant"}</span>
          <span className="font-mono text-xs uppercase text-secondary ml-2">
            {mismatch.livemode ? "live" : "test"}
          </span>
          <p className="text-secondary wrap-break-word">{mismatch.detail}</p>
        </li>
      ))}
    </ul>
  );
}

export function AdminReconciliationPage() {
  const [runs, setRuns] = useState<ReconciliationRun[]>([]);
  const [frozen, setFrozen] = useState<AdminMerchantProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [actingOnId, setActingOnId] = useState<string | null>(null);
  const [unfreezeError, setUnfreezeError] = useState<{ merchantId: string; message: string } | null>(null);

  async function load() {
    try {
      const [runList, frozenList] = await Promise.all([
        api.get<ReconciliationRun[]>("/api/v1/admin/reconciliation/runs"),
        api.get<AdminMerchantProfile[]>("/api/v1/admin/merchants", { params: { payouts_frozen: true } }),
      ]);
      setRuns(runList.data);
      setFrozen(frozenList.data);
    } catch (err: any) {
      setError(err.response?.data?.detail ?? "Failed to load the ledger checks");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    load();
  }, []);

  async function handleCheckNow() {
    setChecking(true);
    setCheckError(null);
    try {
      await api.post("/api/v1/admin/reconciliation/runs");
      await load();
    } catch (err: any) {
      setCheckError(err.response?.data?.detail ?? "Failed to run the check");
    } finally {
      setChecking(false);
    }
  }

  async function handleUnfreeze(merchantId: string) {
    setActingOnId(merchantId);
    setUnfreezeError(null);
    try {
      await api.post(`/api/v1/admin/merchants/${merchantId}/unfreeze-payouts`);
      await load();
    } catch (err: any) {
      setUnfreezeError({ merchantId, message: err.response?.data?.detail ?? "Failed to unfreeze payouts" });
    } finally {
      setActingOnId(null);
    }
  }

  if (loading) return <p className="text-secondary text-sm">Loading…</p>;
  if (error) return <p className="text-error text-sm">{error}</p>;

  const [latest, ...earlier] = runs;
  const stale = latest && Date.now() - new Date(latest.created_at).getTime() > STALE_AFTER_MS;

  return (
    <div className="max-w-3xl flex flex-col gap-6">
      <div className="flex items-end justify-between gap-6">
        <div>
          <p className="text-xs uppercase tracking-wide text-secondary mb-2">Reconciliation</p>
          <p className="text-secondary text-sm">
            Every night the books are checked: each wallet and payout against the ledger, and each ledger transaction
            for balance. A mismatch in a merchant's live money freezes their payouts until it is put right.
          </p>
        </div>
        <button
          onClick={handleCheckNow}
          disabled={checking}
          className="bg-primary text-white px-4 py-2 text-sm font-medium rounded-neu-md shadow-neu-raised-sm hover:shadow-neu-hover active:shadow-neu-inset-sm disabled:opacity-50 transition-shadow shrink-0"
        >
          {checking ? "Checking…" : "Check now"}
        </button>
      </div>

      {checkError && <p className="text-error text-sm">{checkError}</p>}

      <section className="rounded-neu-lg shadow-neu-raised-sm bg-surface p-6">
        <p className="text-xs uppercase tracking-wide text-secondary mb-2">Latest check</p>
        {latest ? (
          <>
            <p className={`text-lg font-medium ${latest.mismatches.length === 0 ? "text-success" : "text-error"}`}>
              {resultText(latest)}
            </p>
            <p className="font-mono text-xs text-secondary mt-1">
              {formatDateTime(latest.created_at)} · {checkedText(latest)}
            </p>
            {stale && (
              <p className="text-sm mt-3">That is more than a day ago, so the nightly job may not be running.</p>
            )}
            {latest.mismatches.length > 0 && (
              <div className="mt-4">
                <MismatchList mismatches={latest.mismatches} />
              </div>
            )}
          </>
        ) : (
          <p className="text-secondary text-sm">No check has run yet.</p>
        )}
      </section>

      <section className="rounded-neu-lg shadow-neu-raised-sm bg-surface p-6">
        <p className="text-xs uppercase tracking-wide text-secondary mb-2">Frozen payouts</p>
        {frozen.length === 0 ? (
          <p className="text-secondary text-sm">No merchant's payouts are frozen.</p>
        ) : (
          frozen.map((merchant, index) => (
            <div key={merchant.id}>
              <div className="flex items-center justify-between gap-6 py-3">
                <div className="min-w-0">
                  <p className="text-sm font-medium">{merchant.business_name}</p>
                  <p className="text-secondary text-sm wrap-break-word">{merchant.payouts_frozen_reason}</p>
                  {merchant.payouts_frozen_at && (
                    <p className="font-mono text-xs text-secondary mt-1">
                      Since {formatDateTime(merchant.payouts_frozen_at)}
                    </p>
                  )}
                  {unfreezeError?.merchantId === merchant.id && (
                    <p className="text-error text-sm mt-2 wrap-break-word">{unfreezeError.message}</p>
                  )}
                </div>
                <button
                  onClick={() => handleUnfreeze(merchant.id)}
                  disabled={actingOnId === merchant.id}
                  className="text-white px-3 py-1.5 text-xs uppercase tracking-wide rounded-neu-sm shadow-neu-raised-sm hover:shadow-neu-hover active:shadow-neu-inset-sm disabled:opacity-50 transition-shadow shrink-0"
                  style={{ backgroundColor: "#1E7A46" }}
                >
                  Unfreeze
                </button>
              </div>
              {index < frozen.length - 1 && <hr className="ledger-divider" />}
            </div>
          ))
        )}
      </section>

      {earlier.length > 0 && (
        <section className="rounded-neu-lg shadow-neu-raised-sm bg-surface p-6">
          <p className="text-xs uppercase tracking-wide text-secondary mb-2">Earlier checks</p>
          {earlier.map((run, index) => (
            <div key={run.id}>
              <div className="py-3">
                <div className="flex items-center justify-between gap-6">
                  <span className="font-mono text-xs text-secondary">
                    {formatDateTime(run.created_at)} · {checkedText(run)}
                  </span>
                  <span
                    className={`text-sm shrink-0 ${run.mismatches.length === 0 ? "text-success" : "text-error"}`}
                  >
                    {resultText(run)}
                  </span>
                </div>
                {run.mismatches.length > 0 && (
                  <details className="mt-2">
                    <summary className="text-xs text-secondary cursor-pointer">Show what it found</summary>
                    <div className="mt-3">
                      <MismatchList mismatches={run.mismatches} />
                    </div>
                  </details>
                )}
              </div>
              {index < earlier.length - 1 && <hr className="ledger-divider" />}
            </div>
          ))}
        </section>
      )}
    </div>
  );
}

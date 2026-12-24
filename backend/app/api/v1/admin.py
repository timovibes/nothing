"""
every Admin route, all gated behind the admin role — settings, feature flags, maintenance
windows (plus a public status-page view), merchant verification, report generation/download,
merchant pricing, and the ledger reconciliation.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.api.deps import require_admin
from app.models.identity import User
from app.services.admin_service import AdminService
from app.services.merchant_service import MerchantService
from app.schemas.admin import (
    SystemSettingRequest,
    SystemSettingResponse,
    FeatureFlagRequest,
    FeatureFlagResponse,
    MaintenanceWindowRequest,
    MaintenanceWindowResponse,
    MerchantVerifyRequest,
    ReportGenerateRequest,
    ReportExportResponse,
    ReportSummaryResponse,
)
from app.schemas.merchant import AdminMerchantResponse
from app.schemas.pricing import PricingPlanResponse, PricingPlanSetRequest
from app.schemas.reconciliation import ReconciliationRunResponse
from app.services.pricing_service import PricingService
from app.services.reconciliation_service import ReconciliationService
from app.schemas.api_status import AdminApiStatusResponse, UsageRange
from app.services.api_status_service import ApiStatusService
from app.models.merchant import KycStatus
from app.repositories.merchant_repository import MerchantRepository

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


# --- System settings ---
@router.put("/settings", response_model=SystemSettingResponse)
def upsert_setting(payload: SystemSettingRequest, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = AdminService(db)
    return service.set_setting(payload.key, payload.value, payload.description)


@router.get("/settings", response_model=list[SystemSettingResponse])
def list_settings(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = AdminService(db)
    return service.list_settings()


# --- Feature flags ---
@router.post("/feature-flags", response_model=FeatureFlagResponse, status_code=status.HTTP_201_CREATED)
def create_flag(payload: FeatureFlagRequest, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = AdminService(db)
    return service.create_flag(payload.key, payload.merchant_id, payload.enabled, payload.description)


@router.get("/feature-flags", response_model=list[FeatureFlagResponse])
def list_flags(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = AdminService(db)
    return service.list_flags()


# --- Maintenance windows ---
@router.post("/maintenance-windows", response_model=MaintenanceWindowResponse, status_code=status.HTTP_201_CREATED)
def create_window(payload: MaintenanceWindowRequest, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = AdminService(db)
    return service.create_window(payload.title, payload.description, payload.starts_at, payload.ends_at, admin.id)


@router.get("/maintenance-windows", response_model=list[MaintenanceWindowResponse])
def list_all_windows(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = AdminService(db)
    return service.list_all_windows()


# --- Merchant verification ---
@router.post("/merchants/{merchant_id}/verify", response_model=AdminMerchantResponse)
def verify_merchant(
    merchant_id: uuid.UUID,
    payload: MerchantVerifyRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    service = AdminService(db)
    return service.verify_merchant(merchant_id, payload.approved, payload.reason)


# --- Report exports ---
@router.post("/reports/payments", response_model=ReportExportResponse, status_code=status.HTTP_201_CREATED)
def generate_payments_report(
    payload: ReportGenerateRequest, admin: User = Depends(require_admin), db: Session = Depends(get_db)
):
    service = AdminService(db)
    return service.generate_report(admin.id, payload.format)


@router.get("/reports", response_model=list[ReportExportResponse])
def list_reports(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = AdminService(db)
    return service.list_reports()


@router.get("/reports/summary", response_model=ReportSummaryResponse)
def get_reports_summary(days: int = 30, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = AdminService(db)
    return service.get_payments_summary(days)


@router.get("/reports/{report_id}/download")
def download_report(report_id: uuid.UUID, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = AdminService(db)
    report = service.get_report(report_id)
    if report.file_path is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Report has no file available")
    media_type = "application/pdf" if report.format.value == "pdf" else "text/csv"
    filename = f"{report.report_type}_{report.id}.{report.format.value}"
    return FileResponse(report.file_path, filename=filename, media_type=media_type)


# --- API status ---
@router.get("/api-status", response_model=AdminApiStatusResponse)
def get_api_status(range_: UsageRange = Query("24h", alias="range"), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """System health plus API calls across every merchant, and the busiest merchants."""
    return ApiStatusService(db).platform_status(range_)


# --- Public status page (no auth) ---
@router.get("/status-page/maintenance-windows", response_model=list[MaintenanceWindowResponse], tags=["public"])
def public_maintenance_windows(db: Session = Depends(get_db)):
    service = AdminService(db)
    return service.list_status_page_windows()

@router.get("/merchants", response_model=list[AdminMerchantResponse])
def list_merchants(
    kyc_status: KycStatus | None = None,
    payouts_frozen: bool | None = None,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    repo = MerchantRepository(db)
    return repo.list_merchants(kyc_status=kyc_status, payouts_frozen=payouts_frozen)

# --- Merchant pricing ---
@router.get("/merchants/{merchant_id}/pricing", response_model=list[PricingPlanResponse])
def get_merchant_pricing(merchant_id: uuid.UUID, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    service = PricingService(db)
    service.require_merchant(merchant_id)
    return service.plans_for_merchant(merchant_id)


@router.put("/merchants/{merchant_id}/pricing/{currency}", response_model=list[PricingPlanResponse])
def set_merchant_pricing(
    merchant_id: uuid.UUID,
    currency: str,
    payload: PricingPlanSetRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Gives the merchant its own fee in this currency, replacing the platform default for it."""
    return PricingService(db).set_merchant_plan(merchant_id, currency, payload.percentage_bps, payload.fixed_fee_minor)


@router.delete("/merchants/{merchant_id}/pricing/{currency}", response_model=list[PricingPlanResponse])
def reset_merchant_pricing(
    merchant_id: uuid.UUID, currency: str, admin: User = Depends(require_admin), db: Session = Depends(get_db)
):
    """Puts the merchant back on the platform default fee in this currency."""
    return PricingService(db).reset_merchant_plan(merchant_id, currency)


# --- Ledger reconciliation ---
@router.get("/reconciliation/runs", response_model=list[ReconciliationRunResponse])
def list_reconciliation_runs(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """The latest checks of the books, newest first, each with the mismatches it found."""
    return ReconciliationService(db).list_runs()


@router.post("/reconciliation/runs", response_model=ReconciliationRunResponse, status_code=status.HTTP_201_CREATED)
def run_reconciliation(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Checks the books now, exactly like the nightly job: a mismatch freezes payouts and emails the admins."""
    return ReconciliationService(db).run()


@router.post("/merchants/{merchant_id}/unfreeze-payouts", response_model=AdminMerchantResponse)
def unfreeze_merchant_payouts(merchant_id: uuid.UUID, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Lets the merchant be paid out again. Refused with a 409 while their live money still doesn't add up."""
    return ReconciliationService(db).unfreeze_payouts(merchant_id)

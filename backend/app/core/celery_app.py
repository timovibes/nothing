from celery import Celery
from celery.schedules import crontab

from app.core.config import settings

celery_app = Celery(
    "nothing",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=["app.workers.settlement_tasks", "app.workers.webhook_tasks", "app.workers.notification_tasks", "app.workers.report_tasks", "app.workers.status_tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
)

celery_app.conf.beat_schedule = {
    # The order of these three matters: the processor's money comes in, the books are checked, and
    # only then are merchants paid. A mismatch found at 01:30 stops that merchant's 02:00 payout.
    "settle-processor-receivables-daily": {
        "task": "app.workers.settlement_tasks.settle_processor_receivables_task",
        "schedule": crontab(hour=1, minute=0),  # 01:00 UTC daily
    },
    "reconcile-ledger-nightly": {
        "task": "app.workers.settlement_tasks.reconcile_ledger_task",
        "schedule": crontab(hour=1, minute=30),  # 01:30 UTC daily
    },
    "sweep-merchant-balances-daily": {
        "task": "app.workers.settlement_tasks.sweep_merchant_balances_task",
        "schedule": crontab(hour=2, minute=0),  # 02:00 UTC daily
    },
    "process-due-payouts-hourly": {
        "task": "app.workers.settlement_tasks.process_due_payouts_task",
        "schedule": crontab(minute=0),  # every hour, on the hour
    },
    "process-due-webhook-deliveries": {
        "task": "app.workers.webhook_tasks.process_due_webhook_deliveries_task",
        "schedule": 15.0,  # every 15 seconds — short interval matches our compressed retry schedule
    },
    "worker-heartbeat": {
        "task": "app.workers.status_tasks.worker_heartbeat_task",
        "schedule": 30.0,  # the API status page treats a heartbeat older than 2 minutes as "worker down"
    },
}
"""
Worker heartbeat for the API status page. Celery Beat schedules this every 30 seconds and a
worker runs it, so a fresh timestamp in Redis proves both are alive. If either stops, the
timestamp goes stale and the status page reports background jobs (webhooks, payouts) as down.
"""

from app.core.celery_app import celery_app
from app.services.api_status_service import record_heartbeat


@celery_app.task(name="app.workers.status_tasks.worker_heartbeat_task")
def worker_heartbeat_task():
    return {"heartbeat_at": record_heartbeat()}

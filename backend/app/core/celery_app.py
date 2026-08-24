"""Celery application.

One Celery app (``codelens``) backed by Redis serves four queues:

===========  ================================================================
``analysis`` pull-request analysis (the long, expensive pipeline)
``indexing`` full/incremental repository indexing
``publish``  writing check runs and review comments back to GitHub
``default``  installation sync plus the periodic housekeeping beats
===========  ================================================================

Reliability settings follow build-contract §4 and §9: late acknowledgement, prefetch of
one, requeue on worker loss, and explicit task->queue routing.
"""

from __future__ import annotations

from typing import Any, Final

from celery import Celery
from celery.schedules import crontab
from celery.signals import setup_logging as celery_setup_logging
from kombu import Queue

from app.core.config import settings
from app.core.logging import configure_logging

__all__ = [
    "QUEUE_ANALYSIS",
    "QUEUE_DEFAULT",
    "QUEUE_INDEXING",
    "QUEUE_PUBLISH",
    "TASK_ANALYZE_PULL_REQUEST",
    "TASK_CLEANUP_CLONES",
    "TASK_INDEX_REPOSITORY",
    "TASK_PUBLISH_REVIEW",
    "TASK_REAP_STALE_JOBS",
    "TASK_SYNC_INSTALLATION",
    "celery_app",
]

# ------------------------------------------------------------------ queue names ----
QUEUE_DEFAULT: Final[str] = "default"
QUEUE_ANALYSIS: Final[str] = "analysis"
QUEUE_INDEXING: Final[str] = "indexing"
QUEUE_PUBLISH: Final[str] = "publish"

# ------------------------------------------------------------------- task names ----
TASK_INDEX_REPOSITORY: Final[str] = "codelens.index_repository"
TASK_ANALYZE_PULL_REQUEST: Final[str] = "codelens.analyze_pull_request"
TASK_PUBLISH_REVIEW: Final[str] = "codelens.publish_review"
TASK_SYNC_INSTALLATION: Final[str] = "codelens.sync_installation"
TASK_REAP_STALE_JOBS: Final[str] = "codelens.reap_stale_jobs"
TASK_CLEANUP_CLONES: Final[str] = "codelens.cleanup_clones"

TASK_ROUTES: Final[dict[str, dict[str, str]]] = {
    TASK_INDEX_REPOSITORY: {"queue": QUEUE_INDEXING},
    TASK_ANALYZE_PULL_REQUEST: {"queue": QUEUE_ANALYSIS},
    TASK_PUBLISH_REVIEW: {"queue": QUEUE_PUBLISH},
    TASK_SYNC_INSTALLATION: {"queue": QUEUE_DEFAULT},
    TASK_REAP_STALE_JOBS: {"queue": QUEUE_DEFAULT},
    TASK_CLEANUP_CLONES: {"queue": QUEUE_DEFAULT},
}

TASK_QUEUES: Final[tuple[Queue, ...]] = (
    Queue(QUEUE_DEFAULT),
    Queue(QUEUE_ANALYSIS),
    Queue(QUEUE_INDEXING),
    Queue(QUEUE_PUBLISH),
)

BEAT_SCHEDULE: Final[dict[str, dict[str, Any]]] = {
    "reap-stale-jobs-every-minute": {
        "task": TASK_REAP_STALE_JOBS,
        "schedule": 60.0,
        "options": {"queue": QUEUE_DEFAULT, "expires": 55},
    },
    "cleanup-clones-hourly": {
        "task": TASK_CLEANUP_CLONES,
        "schedule": crontab(minute=0),
        "options": {"queue": QUEUE_DEFAULT, "expires": 3000},
    },
}


celery_app = Celery(
    "codelens",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)

celery_app.conf.update(
    # --- serialization -------------------------------------------------------------
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    result_accept_content=["json"],
    # --- time ----------------------------------------------------------------------
    timezone="UTC",
    enable_utc=True,
    # --- reliability -----------------------------------------------------------------
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_acks_on_failure_or_timeout=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    task_send_sent_event=True,
    worker_send_task_events=True,
    result_expires=86400,
    result_extended=True,
    broker_connection_retry_on_startup=True,
    broker_transport_options={
        # A task must be re-delivered if a worker dies mid-analysis; keep this above
        # ``analysis_timeout_seconds`` so long analyses are not double-dispatched.
        "visibility_timeout": max(settings.analysis_timeout_seconds * 2, 3600),
        "max_retries": 3,
    },
    result_backend_transport_options={"retry_policy": {"timeout": 5.0}},
    # --- time limits -----------------------------------------------------------------
    task_soft_time_limit=settings.analysis_timeout_seconds,
    task_time_limit=settings.analysis_timeout_seconds + 120,
    # --- routing -----------------------------------------------------------------------
    task_default_queue=QUEUE_DEFAULT,
    task_queues=TASK_QUEUES,
    task_routes=TASK_ROUTES,
    task_create_missing_queues=True,
    # --- scheduling ---------------------------------------------------------------------
    beat_schedule=BEAT_SCHEDULE,
    # --- worker lifecycle ---------------------------------------------------------------
    worker_max_tasks_per_child=200,
    worker_hijack_root_logger=False,
    worker_redirect_stdouts=False,
    worker_cancel_long_running_tasks_on_connection_loss=True,
)

# Task modules. ``autodiscover_tasks`` finds ``app/workers/tasks.py`` via the package,
# and the explicit ``imports`` guarantees registration even when autodiscovery is
# short-circuited (for example under ``celery beat`` or in tests).
celery_app.autodiscover_tasks(["app.workers"])
celery_app.conf.imports = ("app.workers.tasks",)


@celery_setup_logging.connect  # type: ignore[misc]
def _configure_worker_logging(**_kwargs: Any) -> None:
    """Keep Celery from installing its own handlers — structlog owns the log stream."""
    configure_logging()

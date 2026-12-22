"""Single-process durable job consumer and periodic scheduler."""
import logging
import os
import socket
import time
import threading
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import connections, transaction
from django.utils import timezone

from apps.core.job_queue import enqueue_periodic_tasks, load_task
from apps.core.models import DurableJob

log = logging.getLogger(__name__)


def _release_idle_database_connections():
    """Return this thread's connections without breaking an enclosing transaction."""
    for connection in connections.all():
        if not connection.in_atomic_block:
            connection.close()


class Command(BaseCommand):
    help = "Consume durable PostgreSQL jobs and enqueue periodic maintenance work."

    def add_arguments(self, parser):
        parser.add_argument("--poll-interval", type=float, default=1.0)
        parser.add_argument("--batch-size", type=int, default=4)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **opts):
        worker_id = f"{socket.gethostname()}:{os.getpid()}"
        poll = max(0.2, opts["poll_interval"])
        batch = max(1, min(16, opts["batch_size"]))
        log.info("durable_job_runtime.started worker_id=%s", worker_id)
        while True:
            # Management commands do not get Django's request-finished signal.
            # Explicitly return this thread's healthy pooled connection too.
            _release_idle_database_connections()
            try:
                enqueue_periodic_tasks()
                processed = 0
                for _ in range(batch):
                    job = self._claim(worker_id)
                    if job is None:
                        break
                    processed += 1
                    # Do not pin the claim transaction's connection while task
                    # code performs network or CPU work.
                    _release_idle_database_connections()
                    self._execute(job)
                _release_idle_database_connections()
                if opts["once"]:
                    return
                if not processed:
                    time.sleep(poll)
            except KeyboardInterrupt:
                log.info("durable_job_runtime.stopped worker_id=%s", worker_id)
                return
            except Exception:
                log.exception("durable_job_runtime.loop_failed")
                _release_idle_database_connections()
                time.sleep(min(5.0, poll * 3))

    def _claim(self, worker_id):
        now = timezone.now()
        with transaction.atomic():
            # Expired worker leases are returned to pending; task code must itself
            # preserve idempotency at external side-effect boundaries.
            DurableJob.objects.filter(status="running", locked_at__lt=now - timedelta(minutes=20)).update(status="pending", locked_at=None, worker_id="")
            job = (DurableJob.objects.select_for_update(skip_locked=True)
                   .filter(status="pending", scheduled_at__lte=now)
                   .order_by("priority", "scheduled_at", "id").first())
            if job is None:
                return None
            if job.expires_at and job.expires_at <= now:
                job.status = "expired"
                job.completed_at = now
                job.save(update_fields=["status", "completed_at", "updated_at"])
                return None
            job.status, job.locked_at, job.worker_id = "running", now, worker_id
            job.attempts += 1
            job.save(update_fields=["status", "locked_at", "worker_id", "attempts", "updated_at"])
            return job

    def _execute(self, job):
        stop_heartbeat = threading.Event()
        heartbeat = threading.Thread(
            target=self._heartbeat, args=(job.pk, job.worker_id, stop_heartbeat),
            name=f"job-heartbeat-{job.pk}", daemon=True,
        )
        heartbeat.start()
        try:
            task = load_task(job.task_name)
            payload = job.payload or {}
            result = task.run(*(payload.get("args") or []), **(payload.get("kwargs") or {}))
            from django.core.serializers.json import DjangoJSONEncoder
            import json
            safe_result = json.loads(json.dumps(result, cls=DjangoJSONEncoder, default=str))
            DurableJob.objects.filter(pk=job.pk, status="running", worker_id=job.worker_id).update(status="succeeded", result=safe_result, error="", locked_at=None, completed_at=timezone.now())
        except Exception as exc:
            log.exception("durable_job.failed job_id=%s task=%s", job.pk, job.task_name)
            DurableJob.objects.filter(pk=job.pk, status="running", worker_id=job.worker_id).update(status="failed", error=f"{type(exc).__name__}: {exc}"[:8000], locked_at=None, completed_at=timezone.now())
        finally:
            stop_heartbeat.set()
            heartbeat.join(timeout=2)
            # close_old_connections() only closes stale handles; it leaves a
            # healthy psycopg connection checked out indefinitely in this
            # long-lived management-command thread. Return it after every job.
            _release_idle_database_connections()

    @staticmethod
    def _heartbeat(job_id, worker_id, stop_event):
        while not stop_event.wait(30):
            try:
                from django.db import connections
                _release_idle_database_connections()
                DurableJob.objects.filter(pk=job_id, status="running", worker_id=worker_id).update(locked_at=timezone.now())
            except Exception:
                log.exception("durable_job.heartbeat_failed job_id=%s", job_id)
            finally:
                _release_idle_database_connections()

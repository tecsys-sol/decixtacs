"""Background jobs (Celery). Each task opens its own DB session and commits on success."""

from __future__ import annotations

import logging
import os
import uuid
from contextlib import contextmanager
from datetime import timedelta

from git.exc import GitCommandError
from sqlalchemy import delete, select, text

from app.core.config import get_settings
from app.db.base import aware, utcnow
from app.db.session import SessionLocal
from app.models import (
    Alert,
    ChangeRequest,
    CommandLog,
    ConfigBackup,
    ConfigRestore,
    Device,
    Integration,
    LoginHistory,
    ReportSchedule,
    SessionRecording,
    Tenant,
)
from app.services import metrics
from app.workers.celery_app import celery_app

log = logging.getLogger(__name__)
PARTITIONED = ("command_logs", "audit_events", "tacacs_auth_events")


@contextmanager
def session():
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# A concurrent writer on the shared Git volume (lock timeout, index.lock left by a killed worker,
# NFS hiccup) is transient: the whole chunk is retried with exponential backoff. Commits that made
# it into Git before the failure are picked up again by the retry (see engine.process_result).
BACKUP_RETRY = {
    "autoretry_for": (GitCommandError, OSError),
    "retry_backoff": 30,
    "retry_backoff_max": 600,
    "retry_jitter": True,
    "max_retries": 3,
}


@celery_app.task(name="app.workers.tasks.backup_devices", **BACKUP_RETRY)
def backup_devices(
    tenant_id: str,
    device_ids: list[str],
    trigger: str = "manual",
    reason: str | None = None,
    change_request_id: str | None = None,
    requested_by: str | None = None,
    phase: str | None = None,
) -> dict:
    from app.services.backup.engine import run_backups

    with session() as db:
        backups = run_backups(
            db,
            uuid.UUID(tenant_id),
            [uuid.UUID(d) for d in device_ids] or None,
            trigger=trigger,
            reason=reason,
            change_request_id=uuid.UUID(change_request_id) if change_request_id else None,
            requested_by=requested_by,
        )
        if change_request_id and phase in ("pre", "post"):
            cr = db.get(ChangeRequest, uuid.UUID(change_request_id))
            ids = [str(b.id) for b in backups]
            if phase == "pre":
                cr.pre_backup_ids = [*cr.pre_backup_ids, *ids]
            else:
                cr.post_backup_ids = [*cr.post_backup_ids, *ids]
        return {
            "total": len(backups),
            "failed": sum(b.status == "failed" for b in backups),
            "changed": sum(b.changed for b in backups),
        }


@celery_app.task(name="app.workers.tasks.run_backup_schedule")
def run_backup_schedule(chunk_size: int = 250) -> int:
    """Fan out: one task per chunk of devices so 10k devices spread across the collect workers."""
    n = 0
    with session() as db:
        for tenant in db.scalars(select(Tenant).where(Tenant.is_active)):
            ids = [
                str(i)
                for i in db.scalars(
                    select(Device.id).where(
                        Device.tenant_id == tenant.id, Device.backup_enabled, Device.status == "active"
                    )
                )
            ]
            for i in range(0, len(ids), chunk_size):
                backup_devices.delay(str(tenant.id), ids[i : i + chunk_size], "schedule")
                n += 1
    return n


def run_integration_sync(db, integration: Integration) -> dict:
    from app.services.integrations import ixpmanager, netbox

    if (integration.options or {}).get("demo"):
        return {"skipped": "demo integration"}
    try:
        if integration.kind == "netbox":
            stats = netbox.sync(db, integration)
            metrics.safe_refresh_device_gauge(db)
            return stats
        if integration.kind == "ixpmanager":
            stats = ixpmanager.sync_members(db, integration)
            # route servers discovered in IXP Manager's routers table: sync them now, not at the next run
            new_ids = stats.get("new_route_server_integrations") or []
            if new_ids:
                db.commit()
                for i in new_ids:
                    sync_integration.delay(i)
            return stats
        if integration.kind == "birdseye":
            return ixpmanager.sync_route_server(db, integration)
        raise ValueError(f"unknown integration kind {integration.kind}")
    except Exception as exc:
        from app.services.alerting import emit_event

        db.rollback()
        integration = db.get(Integration, integration.id)
        integration.last_sync_at, integration.last_sync_status = utcnow(), "failed"
        # keep what the last good sync learned (the IXP fabric behind the traffic graph pickers,
        # VLAN interface lookups ...): one failed run must not blank pages that still work
        previous = {k: v for k, v in (integration.last_sync_detail or {}).items() if k != "error"}
        integration.last_sync_detail = {**previous, "error": str(exc)[:500]}
        metrics.SYNC_RUNS.labels(kind=integration.kind, status="failed").inc()
        emit_event(
            db,
            integration.tenant_id,
            "sync_failed",
            severity="medium",
            title=f"{integration.kind} sync '{integration.name}' failed",
            body=str(exc)[:2000],
            dedup_key=f"sync:{integration.id}",
        )
        db.commit()
        raise


# years of RANCID history can take a while; the global 1 h limit would kill it mid-import
@celery_app.task(name="app.workers.tasks.import_rancid_history", soft_time_limit=4 * 3600, time_limit=4 * 3600 + 300)
def import_rancid_history(tenant_id: str) -> dict:
    from app.services.rancid_history import run_import

    with session() as db:
        return run_import(db, uuid.UUID(tenant_id))


@celery_app.task(name="app.workers.tasks.sync_integration")
def sync_integration(integration_id: str) -> dict:
    with session() as db:
        return run_integration_sync(db, db.get(Integration, uuid.UUID(integration_id)))


@celery_app.task(name="app.workers.tasks.sync_all_integrations")
def sync_all_integrations() -> int:
    with session() as db:
        ids = [str(i) for i in db.scalars(select(Integration.id).where(Integration.enabled))]
    for i in ids:
        sync_integration.delay(i)
    return len(ids)


@celery_app.task(name="app.workers.tasks.run_compliance_all")
def run_compliance_all() -> int:
    from app.services.compliance.runner import run_compliance

    with session() as db:
        tenants = list(db.scalars(select(Tenant.id).where(Tenant.is_active)))
    for t in tenants:
        with session() as db:
            run_compliance(db, t)
    return len(tenants)


@celery_app.task(name="app.workers.tasks.deliver_alert")
def deliver_alert(alert_id: str, channel_ids: list[str]) -> list[dict]:
    from app.services.alerting import deliver_now

    with session() as db:
        alert = db.get(Alert, uuid.UUID(alert_id))
        return deliver_now(db, alert, [uuid.UUID(c) for c in channel_ids])


@celery_app.task(name="app.workers.tasks.refresh_metrics")
def refresh_metrics() -> int:
    with session() as db:
        return metrics.refresh_device_gauge(db)


@celery_app.task(name="app.workers.tasks.apply_retention")
def apply_retention() -> dict:
    """Drop whole monthly partitions on PostgreSQL (cheap); row-delete elsewhere.

    Config backups: rows that recorded a change (and anything referenced by a restore or a change
    request) are kept forever - they index the Git history; routine 'unchanged'/'failed' poll rows
    are purged. Session recordings: rows and their .cast files. Alerts: rows."""
    s = get_settings()
    out = {}
    with session() as db:
        if db.bind.dialect.name == "postgresql":
            for table, days in (
                ("command_logs", s.retention_command_logs_days),
                ("audit_events", s.retention_audit_days),
                ("tacacs_auth_events", s.retention_command_logs_days),
            ):
                out[table] = db.execute(
                    text("SELECT nom_drop_old_partitions(:t, :d)"), {"t": table, "d": days}
                ).scalar()
        else:
            cutoff = utcnow() - timedelta(days=s.retention_command_logs_days)
            out["command_logs"] = db.execute(delete(CommandLog).where(CommandLog.timestamp < cutoff)).rowcount
        cutoff = utcnow() - timedelta(days=s.retention_login_history_days)
        out["login_history"] = db.execute(delete(LoginHistory).where(LoginHistory.timestamp < cutoff)).rowcount

        cutoff = utcnow() - timedelta(days=s.retention_backup_rows_days)
        referenced = select(ConfigRestore.backup_id).union(
            select(ConfigRestore.pre_restore_backup_id).where(ConfigRestore.pre_restore_backup_id.is_not(None))
        )
        out["config_backups"] = db.execute(
            delete(ConfigBackup)
            .where(
                ConfigBackup.status.in_(["unchanged", "failed"]),
                ConfigBackup.changed.is_(False),
                ConfigBackup.collected_at < cutoff,
                ConfigBackup.change_request_id.is_(None),
                ConfigBackup.id.not_in(referenced),
            )
            .execution_options(synchronize_session=False)
        ).rowcount

        cutoff = utcnow() - timedelta(days=s.retention_session_recordings_days)
        old = db.execute(
            select(SessionRecording.id, SessionRecording.storage_uri).where(SessionRecording.started_at < cutoff)
        ).all()
        for _, uri in old:
            if uri.startswith("file://"):
                try:
                    os.unlink(uri.removeprefix("file://"))
                except FileNotFoundError:
                    pass
                except OSError:
                    log.warning("retention: could not delete recording %s", uri, exc_info=True)
        if old:
            db.execute(delete(SessionRecording).where(SessionRecording.id.in_([i for i, _ in old])))
        out["session_recordings"] = len(old)

        cutoff = utcnow() - timedelta(days=s.retention_alerts_days)
        out["alerts"] = db.execute(delete(Alert).where(Alert.created_at < cutoff)).rowcount
    return out


@celery_app.task(name="app.workers.tasks.ensure_partitions")
def ensure_partitions(months_ahead: int = 3) -> None:
    with session() as db:
        if db.bind.dialect.name != "postgresql":
            return
        for table in PARTITIONED:
            db.execute(text("SELECT nom_ensure_partitions(:t, :m)"), {"t": table, "m": months_ahead})


@celery_app.task(name="app.workers.tasks.run_report_schedules")
def run_report_schedules() -> int:
    import smtplib
    from email.message import EmailMessage

    from app.services import reports

    s = get_settings()
    due_after = {"daily": timedelta(days=1), "weekly": timedelta(days=7), "monthly": timedelta(days=30)}
    sent = 0
    with session() as db:
        for sch in db.scalars(select(ReportSchedule).where(ReportSchedule.enabled)):
            if sch.last_run_at and aware(sch.last_run_at) + due_after[sch.period] > utcnow():
                continue
            r = reports.build(db, sch.tenant_id, sch.report_type, sch.period)
            fn, mime = reports.RENDERERS[sch.fmt]
            msg = EmailMessage()
            msg["Subject"] = f"[NetworkOps] {r.title}"
            msg["From"] = s.smtp_from
            msg["To"] = ", ".join(sch.recipients)
            msg.set_content(f"{r.title}\n{r.start:%Y-%m-%d %H:%M} - {r.end:%Y-%m-%d %H:%M} UTC\n")
            maintype, subtype = mime.split("/", 1)
            msg.add_attachment(fn(r), maintype=maintype, subtype=subtype, filename=f"{sch.report_type}.{sch.fmt}")
            try:
                with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
                    if s.smtp_starttls:
                        smtp.starttls()
                    if s.smtp_username:
                        smtp.login(s.smtp_username, s.smtp_password)
                    smtp.send_message(msg)
                sch.last_run_at = utcnow()
                sent += 1
            except OSError:
                log.exception("report email failed for schedule %s", sch.id)
    return sent


# measures every member port through IXP Manager's Grapher: minutes on a large exchange
@celery_app.task(name="app.workers.tasks.run_p2p_accuracy_plan", soft_time_limit=1800, time_limit=1900)
def run_p2p_accuracy_plan(tenant_id: str, period: str = "day") -> dict:
    from app.services import ixp_tools

    tid = uuid.UUID(tenant_id)
    started = utcnow().isoformat()
    with session() as db:
        try:
            result = ixp_tools.accuracy_plan(db, tid, period)
            payload = {**result, "status": "failed" if result.get("error") else "done"}
        except Exception as exc:  # noqa: BLE001 - recorded for the page, then re-raised for the worker log
            db.rollback()
            ixp_tools.store_plan(
                db, tid, period, {"status": "failed", "period": period, "error": str(exc)[:500], "started_at": started}
            )
            db.commit()
            raise
        payload.update(started_at=started, finished_at=utcnow().isoformat())
        ixp_tools.store_plan(db, tid, period, payload)
        db.commit()
    return {"status": payload["status"], "switches": len(payload.get("switches") or [])}

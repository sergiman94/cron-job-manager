import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.orm import Session

from backend.config import OUTPUT_DIR, TIMEZONE
from backend.database import SessionLocal, Job, Step, Execution, StepResult, JobVersion, VersionStep, utcnow
from backend.executor import run_script

logger = logging.getLogger("cron-job-manager")

scheduler = BackgroundScheduler(timezone=TIMEZONE)


def execute_job(job_id: int, trigger_type: str = "cron", version_id: int = None):
    """Execute all steps of a job in order.

    If version_id is provided, use that version's snapshotted steps.
    Otherwise use the job's current_version_id steps, falling back to live steps.
    """
    db = SessionLocal()
    execution = None
    try:
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            logger.error(f"Job {job_id} not found")
            return

        # Determine which version and steps to use
        effective_version_id = version_id or job.current_version_id
        use_version_steps = False
        steps_data = []  # list of dicts with name, script, mode, timeout, step_id

        if effective_version_id:
            version = db.query(JobVersion).filter(JobVersion.id == effective_version_id).first()
            if version:
                v_steps = db.query(VersionStep).filter(
                    VersionStep.version_id == version.id
                ).order_by(VersionStep.order).all()
                if v_steps:
                    use_version_steps = True
                    for vs in v_steps:
                        steps_data.append({
                            "name": vs.name,
                            "script": vs.script,
                            "mode": vs.mode,
                            "timeout": vs.timeout,
                            "step_id": None,  # version steps don't map to live step IDs
                        })

        if not use_version_steps:
            # Fallback: use live steps
            effective_version_id = None
            live_steps = db.query(Step).filter(Step.job_id == job_id).order_by(Step.order).all()
            if not live_steps:
                logger.warning(f"Job {job_id} has no steps")
                return
            for s in live_steps:
                steps_data.append({
                    "name": s.name,
                    "script": s.script,
                    "mode": s.mode,
                    "timeout": s.timeout,
                    "step_id": s.id,
                })

        # Create execution record
        execution = Execution(
            job_id=job_id,
            version_id=effective_version_id,
            started_at=utcnow(),
            status="running",
            trigger=trigger_type,
        )
        db.add(execution)
        db.commit()
        db.refresh(execution)

        overall_status = "completed"
        previous_return_value = None

        for sd in steps_data:
            step_result = StepResult(
                execution_id=execution.id,
                step_id=sd["step_id"],
                step_name=sd["name"],
                status="running",
                started_at=utcnow(),
                input_data="",
            )

            # Determine input data for chained steps
            input_data = None
            if sd["mode"] == "chained" and previous_return_value is not None:
                input_data = previous_return_value
                step_result.input_data = previous_return_value

            db.add(step_result)
            db.commit()

            # Execute the script
            result = run_script(
                script=sd["script"],
                input_data=input_data,
                timeout=sd["timeout"] or 300,
            )

            step_result.finished_at = utcnow()
            step_result.stdout = result.stdout
            step_result.stderr = result.stderr
            step_result.return_value = result.return_value

            if result.success:
                step_result.status = "completed"
                previous_return_value = result.return_value
            else:
                step_result.status = "failed"
                overall_status = "failed"
                db.commit()
                # Stop execution on failure
                break

            db.commit()

        execution.finished_at = utcnow()
        execution.status = overall_status
        db.commit()

        # Store outputs if enabled
        if job.store_outputs:
            _store_outputs(db, execution)

        logger.info(f"Job {job_id} execution {execution.id} finished: {overall_status}")

    except Exception as e:
        logger.exception(f"Error executing job {job_id}: {e}")
        try:
            if execution:
                execution.status = "failed"
                execution.finished_at = utcnow()
                db.commit()
        except Exception:
            pass
    finally:
        db.close()


def _store_outputs(db: Session, execution: Execution):
    """Save execution outputs to disk as JSON."""
    results = (
        db.query(StepResult)
        .filter(StepResult.execution_id == execution.id)
        .order_by(StepResult.id)
        .all()
    )

    output_data = {
        "execution_id": execution.id,
        "job_id": execution.job_id,
        "started_at": execution.started_at.isoformat() if execution.started_at else None,
        "finished_at": execution.finished_at.isoformat() if execution.finished_at else None,
        "status": execution.status,
        "trigger": execution.trigger,
        "steps": [],
    }

    for r in results:
        step_name = r.step_name
        if not step_name and r.step_id:
            step = db.query(Step).filter(Step.id == r.step_id).first()
            step_name = step.name if step else "Unknown"
        output_data["steps"].append({
            "step_name": step_name or "Unknown",
            "status": r.status,
            "stdout": r.stdout,
            "stderr": r.stderr,
            "return_value": r.return_value,
            "input_data": r.input_data,
        })

    output_file = OUTPUT_DIR / f"execution_{execution.id}.json"
    with open(output_file, "w") as f:
        json.dump(output_data, f, indent=2)


def add_job_to_scheduler(job: Job):
    """Add or update a job in the APScheduler."""
    job_id_str = f"job_{job.id}"

    # Remove existing if present
    if scheduler.get_job(job_id_str):
        scheduler.remove_job(job_id_str)

    if not job.enabled:
        return

    try:
        trigger = CronTrigger.from_crontab(job.cron_expression, timezone=TIMEZONE)
        scheduler.add_job(
            execute_job,
            trigger=trigger,
            id=job_id_str,
            args=[job.id, "cron"],
            name=job.name,
            replace_existing=True,
        )
        logger.info(f"Scheduled job {job.id}: '{job.name}' with cron '{job.cron_expression}'")
    except Exception as e:
        logger.error(f"Failed to schedule job {job.id}: {e}")


def remove_job_from_scheduler(job_id: int):
    """Remove a job from the APScheduler."""
    job_id_str = f"job_{job_id}"
    if scheduler.get_job(job_id_str):
        scheduler.remove_job(job_id_str)
        logger.info(f"Removed job {job_id} from scheduler")


def restore_jobs():
    """Restore all enabled jobs from the database into the scheduler."""
    db = SessionLocal()
    try:
        jobs = db.query(Job).filter(Job.enabled == True).all()
        for job in jobs:
            add_job_to_scheduler(job)
        logger.info(f"Restored {len(jobs)} jobs to scheduler")
    finally:
        db.close()


def start_scheduler():
    """Start the scheduler and restore jobs."""
    if not scheduler.running:
        scheduler.start()
        restore_jobs()
        logger.info("Scheduler started")


def shutdown_scheduler():
    """Shut down the scheduler."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Scheduler shut down")


def get_scheduler_status():
    """Get current scheduler status."""
    jobs = scheduler.get_jobs()
    return {
        "running": scheduler.running,
        "job_count": len(jobs),
        "jobs": [
            {
                "id": j.id,
                "name": j.name,
                "next_run": j.next_run_time.isoformat() if j.next_run_time else None,
            }
            for j in jobs
        ],
    }

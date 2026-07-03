import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.orm import Session

from backend.config import OUTPUT_DIR, TIMEZONE
from backend.database import SessionLocal, Job, Step, Execution, StepResult, utcnow
from backend.executor import run_script

logger = logging.getLogger("cron-job-manager")

scheduler = BackgroundScheduler(timezone=TIMEZONE)


def execute_job(job_id: int, trigger_type: str = "cron"):
    """Execute all steps of a job in order."""
    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            logger.error(f"Job {job_id} not found")
            return

        steps = db.query(Step).filter(Step.job_id == job_id).order_by(Step.order).all()
        if not steps:
            logger.warning(f"Job {job_id} has no steps")
            return

        # Create execution record
        execution = Execution(
            job_id=job_id,
            started_at=utcnow(),
            status="running",
            trigger=trigger_type,
        )
        db.add(execution)
        db.commit()
        db.refresh(execution)

        overall_status = "completed"
        previous_return_value = None

        for step in steps:
            step_result = StepResult(
                execution_id=execution.id,
                step_id=step.id,
                status="running",
                started_at=utcnow(),
                input_data="",
            )

            # Determine input data for chained steps
            input_data = None
            if step.mode == "chained" and previous_return_value is not None:
                input_data = previous_return_value
                step_result.input_data = previous_return_value

            db.add(step_result)
            db.commit()

            # Execute the script
            result = run_script(
                script=step.script,
                input_data=input_data,
                timeout=step.timeout or 300,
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
        step = db.query(Step).filter(Step.id == r.step_id).first()
        output_data["steps"].append({
            "step_name": step.name if step else "Unknown",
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

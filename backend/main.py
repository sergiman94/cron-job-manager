import logging
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, Depends, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator
from sqlalchemy.orm import Session

from backend.config import OUTPUT_DIR
from backend.database import init_db, get_db, Job, Step, Execution, StepResult, JobVersion, VersionStep, utcnow
from backend.scheduler import (
    start_scheduler, shutdown_scheduler, add_job_to_scheduler,
    remove_job_from_scheduler, execute_job, get_scheduler_status,
)
from backend.executor import run_script

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("cron-job-manager")


# --- Pydantic Schemas ---

class StepCreate(BaseModel):
    name: str
    order: int = 0
    script: str = ""
    mode: str = "independent"
    timeout: int = 300

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v):
        if v not in ("independent", "chained"):
            raise ValueError("mode must be 'independent' or 'chained'")
        return v


class StepUpdate(BaseModel):
    name: Optional[str] = None
    order: Optional[int] = None
    script: Optional[str] = None
    mode: Optional[str] = None
    timeout: Optional[int] = None


class StepResponse(BaseModel):
    id: int
    job_id: int
    name: str
    order: int
    script: str
    mode: str
    timeout: int
    created_at: Optional[str] = None

    class Config:
        from_attributes = True


class JobCreate(BaseModel):
    name: str
    description: str = ""
    cron_expression: str
    enabled: bool = True
    store_outputs: bool = False


class JobUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    cron_expression: Optional[str] = None
    enabled: Optional[bool] = None
    store_outputs: Optional[bool] = None


class JobResponse(BaseModel):
    id: int
    name: str
    description: str
    cron_expression: str
    enabled: bool
    store_outputs: bool
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    step_count: int = 0
    last_execution: Optional[dict] = None
    next_run: Optional[str] = None

    class Config:
        from_attributes = True


class ReorderRequest(BaseModel):
    step_ids: List[int]


class StepResultResponse(BaseModel):
    id: int
    step_id: int
    step_name: str = ""
    status: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    stdout: str
    stderr: str
    return_value: str
    input_data: str

    class Config:
        from_attributes = True


class ExecutionResponse(BaseModel):
    id: int
    job_id: int
    job_name: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    status: str
    trigger: str
    step_results: List[StepResultResponse] = []

    class Config:
        from_attributes = True


class TestRunRequest(BaseModel):
    script: str
    input_data: Optional[str] = None
    timeout: int = 30


# --- App lifecycle ---

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    start_scheduler()
    yield
    shutdown_scheduler()


app = FastAPI(title="Cron Job Manager", lifespan=lifespan)


# --- Helper functions ---

def _serialize_dt(dt):
    if dt is None:
        return None
    if hasattr(dt, "isoformat"):
        return dt.isoformat()
    return str(dt)


def _job_to_response(db: Session, job: Job) -> dict:
    step_count = db.query(Step).filter(Step.job_id == job.id).count()
    last_exec = (
        db.query(Execution)
        .filter(Execution.job_id == job.id)
        .order_by(Execution.started_at.desc())
        .first()
    )
    last_execution = None
    if last_exec:
        last_execution = {
            "id": last_exec.id,
            "status": last_exec.status,
            "started_at": _serialize_dt(last_exec.started_at),
            "finished_at": _serialize_dt(last_exec.finished_at),
            "trigger": last_exec.trigger,
        }

    # Get next run from scheduler
    from backend.scheduler import scheduler
    next_run = None
    sched_job = scheduler.get_job(f"job_{job.id}")
    if sched_job and sched_job.next_run_time:
        next_run = sched_job.next_run_time.isoformat()

    # Get current version number
    current_version_number = None
    if job.current_version_id:
        cv = db.query(JobVersion).filter(JobVersion.id == job.current_version_id).first()
        if cv:
            current_version_number = cv.version_number

    return {
        "id": job.id,
        "name": job.name,
        "description": job.description or "",
        "cron_expression": job.cron_expression,
        "enabled": job.enabled,
        "store_outputs": job.store_outputs,
        "created_at": _serialize_dt(job.created_at),
        "updated_at": _serialize_dt(job.updated_at),
        "step_count": step_count,
        "last_execution": last_execution,
        "next_run": next_run,
        "current_version_id": job.current_version_id,
        "current_version_number": current_version_number,
    }


# --- Versioning Helpers ---

def _snapshot_steps(db: Session, job_id: int):
    """Get a list of step dicts representing current live steps."""
    steps = db.query(Step).filter(Step.job_id == job_id).order_by(Step.order).all()
    return [
        {"name": s.name, "order": s.order, "script": s.script, "mode": s.mode, "timeout": s.timeout}
        for s in steps
    ]


def _version_steps_snapshot(db: Session, version_id: int):
    """Get a list of step dicts representing a version's steps."""
    vsteps = db.query(VersionStep).filter(VersionStep.version_id == version_id).order_by(VersionStep.order).all()
    return [
        {"name": vs.name, "order": vs.order, "script": vs.script, "mode": vs.mode, "timeout": vs.timeout}
        for vs in vsteps
    ]


def _steps_changed(old_steps, new_steps):
    """Compare two lists of step dicts to see if anything changed."""
    if len(old_steps) != len(new_steps):
        return True
    for old, new in zip(old_steps, new_steps):
        if (old["name"] != new["name"] or old["order"] != new["order"] or
                old["script"] != new["script"] or old["mode"] != new["mode"] or
                old["timeout"] != new["timeout"]):
            return True
    return False


def _generate_version_description(old_steps, new_steps):
    """Auto-generate a description of what changed between versions."""
    if not old_steps:
        if new_steps:
            names = [s["name"] for s in new_steps]
            return f"Initial version with {len(names)} step(s)"
        return "Initial version"

    changes = []

    old_names = {s["name"] for s in old_steps}
    new_names = {s["name"] for s in new_steps}

    # Added steps
    added = new_names - old_names
    for name in added:
        changes.append(f"Added step '{name}'")

    # Removed steps
    removed = old_names - new_names
    for name in removed:
        changes.append(f"Removed step '{name}'")

    # Changed steps (by matching name)
    old_by_name = {s["name"]: s for s in old_steps}
    new_by_name = {s["name"]: s for s in new_steps}
    common = old_names & new_names
    for name in common:
        o, n = old_by_name[name], new_by_name[name]
        if o["script"] != n["script"]:
            changes.append(f"Updated script in '{name}'")
        if o["mode"] != n["mode"]:
            changes.append(f"Changed mode of '{name}' to {n['mode']}")
        if o["timeout"] != n["timeout"]:
            changes.append(f"Changed timeout of '{name}'")

    # Reorder detection
    old_order = [s["name"] for s in sorted(old_steps, key=lambda x: x["order"])]
    new_order = [s["name"] for s in sorted(new_steps, key=lambda x: x["order"])]
    if old_order != new_order and not added and not removed:
        changes.append("Reordered steps")

    return "; ".join(changes) if changes else "Updated steps"


def _create_version_if_changed(db: Session, job_id: int, description: str = None):
    """Create a new version snapshot if current steps differ from latest version.

    Returns the new version or None if nothing changed.
    """
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        return None

    current_live = _snapshot_steps(db, job_id)
    if not current_live:
        return None

    # Get the latest version's steps for comparison
    old_steps = []
    if job.current_version_id:
        old_steps = _version_steps_snapshot(db, job.current_version_id)

    if not _steps_changed(old_steps, current_live):
        return None

    # Auto-generate description if not provided
    if not description:
        description = _generate_version_description(old_steps, current_live)

    # Determine next version number
    max_num = db.query(JobVersion.version_number).filter(
        JobVersion.job_id == job_id
    ).order_by(JobVersion.version_number.desc()).first()
    next_num = (max_num[0] + 1) if max_num else 1

    version = JobVersion(
        job_id=job_id,
        version_number=next_num,
        description=description,
        created_at=utcnow(),
    )
    db.add(version)
    db.flush()

    for s in current_live:
        vs = VersionStep(
            version_id=version.id,
            name=s["name"],
            order=s["order"],
            script=s["script"],
            mode=s["mode"],
            timeout=s["timeout"],
        )
        db.add(vs)

    job.current_version_id = version.id
    db.commit()
    logger.info(f"Created version {next_num} for job {job_id}: {description}")
    return version


# --- Jobs CRUD ---

@app.get("/api/jobs")
def list_jobs(db: Session = Depends(get_db)):
    jobs = db.query(Job).order_by(Job.created_at.desc()).all()
    return [_job_to_response(db, j) for j in jobs]


@app.post("/api/jobs", status_code=201)
def create_job(payload: JobCreate, db: Session = Depends(get_db)):
    job = Job(
        name=payload.name,
        description=payload.description,
        cron_expression=payload.cron_expression,
        enabled=payload.enabled,
        store_outputs=payload.store_outputs,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    add_job_to_scheduler(job)
    return _job_to_response(db, job)


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")
    return _job_to_response(db, job)


@app.put("/api/jobs/{job_id}")
def update_job(job_id: int, payload: JobUpdate, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")

    update_data = payload.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(job, key, value)
    job.updated_at = utcnow()

    db.commit()
    db.refresh(job)
    add_job_to_scheduler(job)
    return _job_to_response(db, job)


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: int, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")
    remove_job_from_scheduler(job_id)
    db.delete(job)
    db.commit()
    return {"ok": True}


# --- Steps CRUD ---

@app.get("/api/jobs/{job_id}/steps")
def list_steps(job_id: int, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")
    steps = db.query(Step).filter(Step.job_id == job_id).order_by(Step.order).all()
    return [
        {
            "id": s.id, "job_id": s.job_id, "name": s.name, "order": s.order,
            "script": s.script, "mode": s.mode, "timeout": s.timeout,
            "created_at": _serialize_dt(s.created_at),
        }
        for s in steps
    ]


@app.post("/api/jobs/{job_id}/steps", status_code=201)
def create_step(job_id: int, payload: StepCreate, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")

    step = Step(
        job_id=job_id,
        name=payload.name,
        order=payload.order,
        script=payload.script,
        mode=payload.mode,
        timeout=payload.timeout,
    )
    db.add(step)
    db.commit()
    db.refresh(step)

    # Auto-version
    _create_version_if_changed(db, job_id)

    return {
        "id": step.id, "job_id": step.job_id, "name": step.name,
        "order": step.order, "script": step.script, "mode": step.mode,
        "timeout": step.timeout, "created_at": _serialize_dt(step.created_at),
    }


@app.put("/api/jobs/{job_id}/steps/{step_id}")
def update_step(job_id: int, step_id: int, payload: StepUpdate, db: Session = Depends(get_db)):
    step = db.query(Step).filter(Step.id == step_id, Step.job_id == job_id).first()
    if not step:
        raise HTTPException(404, "Step not found")

    update_data = payload.model_dump(exclude_unset=True)
    if "mode" in update_data and update_data["mode"] not in ("independent", "chained"):
        raise HTTPException(400, "mode must be 'independent' or 'chained'")

    for key, value in update_data.items():
        setattr(step, key, value)
    db.commit()
    db.refresh(step)

    # Auto-version on script/mode/timeout changes
    if any(k in update_data for k in ("script", "mode", "timeout", "name")):
        _create_version_if_changed(db, job_id)

    return {
        "id": step.id, "job_id": step.job_id, "name": step.name,
        "order": step.order, "script": step.script, "mode": step.mode,
        "timeout": step.timeout, "created_at": _serialize_dt(step.created_at),
    }


@app.delete("/api/jobs/{job_id}/steps/{step_id}")
def delete_step(job_id: int, step_id: int, db: Session = Depends(get_db)):
    step = db.query(Step).filter(Step.id == step_id, Step.job_id == job_id).first()
    if not step:
        raise HTTPException(404, "Step not found")
    step_name = step.name
    db.delete(step)
    db.commit()

    # Auto-version
    _create_version_if_changed(db, job_id, description=f"Removed step '{step_name}'")

    return {"ok": True}


@app.put("/api/jobs/{job_id}/steps/reorder")
def reorder_steps(job_id: int, payload: ReorderRequest, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")

    for idx, step_id in enumerate(payload.step_ids):
        step = db.query(Step).filter(Step.id == step_id, Step.job_id == job_id).first()
        if step:
            step.order = idx
    db.commit()

    # Auto-version
    _create_version_if_changed(db, job_id)

    return {"ok": True}


# --- Manual Trigger ---

@app.post("/api/jobs/{job_id}/run")
def run_job(job_id: int, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")

    # Run in background thread using current version
    thread = threading.Thread(target=execute_job, args=(job_id, "manual", job.current_version_id))
    thread.start()
    return {"ok": True, "message": f"Job '{job.name}' triggered manually"}


# --- Test Run (single step) ---

@app.post("/api/test-run")
def test_run(payload: TestRunRequest):
    result = run_script(
        script=payload.script,
        input_data=payload.input_data,
        timeout=payload.timeout,
    )
    return {
        "stdout": result.stdout,
        "stderr": result.stderr,
        "return_value": result.return_value,
        "success": result.success,
    }


# --- Executions ---

@app.get("/api/jobs/{job_id}/executions")
def list_executions(job_id: int, limit: int = Query(50, le=200), db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")

    execs = (
        db.query(Execution)
        .filter(Execution.job_id == job_id)
        .order_by(Execution.started_at.desc())
        .limit(limit)
        .all()
    )
    results = []
    for e in execs:
        version_number = None
        if e.version_id:
            v = db.query(JobVersion).filter(JobVersion.id == e.version_id).first()
            if v:
                version_number = v.version_number
        results.append({
            "id": e.id, "job_id": e.job_id, "job_name": job.name,
            "started_at": _serialize_dt(e.started_at),
            "finished_at": _serialize_dt(e.finished_at),
            "status": e.status, "trigger": e.trigger,
            "version_id": e.version_id,
            "version_number": version_number,
        })
    return results


# --- Active / Running Executions ---

@app.get("/api/executions/active")
def list_active_executions(db: Session = Depends(get_db)):
    """Return all currently running or pending executions."""
    active = (
        db.query(Execution)
        .filter(Execution.status.in_(["running", "pending"]))
        .order_by(Execution.started_at.desc())
        .all()
    )
    results = []
    for e in active:
        job = db.query(Job).filter(Job.id == e.job_id).first()
        step_results = (
            db.query(StepResult)
            .filter(StepResult.execution_id == e.id)
            .order_by(StepResult.id)
            .all()
        )
        total_steps = db.query(Step).filter(Step.job_id == e.job_id).count()
        completed_steps = sum(1 for sr in step_results if sr.status == "completed")
        current_step = None
        for sr in step_results:
            if sr.status == "running":
                step = db.query(Step).filter(Step.id == sr.step_id).first()
                current_step = step.name if step else "Unknown"
                break

        results.append({
            "id": e.id,
            "job_id": e.job_id,
            "job_name": job.name if job else "Deleted Job",
            "started_at": _serialize_dt(e.started_at),
            "status": e.status,
            "trigger": e.trigger,
            "total_steps": total_steps,
            "completed_steps": completed_steps,
            "current_step": current_step,
        })
    return results


# --- Recent Executions (history across all jobs) ---

@app.get("/api/executions/recent")
def list_recent_executions(limit: int = Query(30, le=100), db: Session = Depends(get_db)):
    """Return recent completed/failed executions across all jobs."""
    execs = (
        db.query(Execution)
        .filter(Execution.status.in_(["completed", "failed"]))
        .order_by(Execution.started_at.desc())
        .limit(limit)
        .all()
    )
    results = []
    for e in execs:
        job = db.query(Job).filter(Job.id == e.job_id).first()
        version_number = None
        if e.version_id:
            v = db.query(JobVersion).filter(JobVersion.id == e.version_id).first()
            if v:
                version_number = v.version_number
        results.append({
            "id": e.id,
            "job_id": e.job_id,
            "job_name": job.name if job else "Deleted Job",
            "started_at": _serialize_dt(e.started_at),
            "finished_at": _serialize_dt(e.finished_at),
            "status": e.status,
            "trigger": e.trigger,
            "version_id": e.version_id,
            "version_number": version_number,
        })
    return results


# --- Execution Detail ---

@app.get("/api/executions/{execution_id}")
def get_execution(execution_id: int, db: Session = Depends(get_db)):
    exc = db.query(Execution).filter(Execution.id == execution_id).first()
    if not exc:
        raise HTTPException(404, "Execution not found")

    job = db.query(Job).filter(Job.id == exc.job_id).first()
    results = (
        db.query(StepResult)
        .filter(StepResult.execution_id == execution_id)
        .order_by(StepResult.id)
        .all()
    )

    step_results = []
    for r in results:
        # Use stored step_name first, fall back to looking up step
        name = r.step_name
        if not name and r.step_id:
            step = db.query(Step).filter(Step.id == r.step_id).first()
            name = step.name if step else "Deleted Step"
        if not name:
            name = "Deleted Step"
        step_results.append({
            "id": r.id, "step_id": r.step_id,
            "step_name": name,
            "status": r.status,
            "started_at": _serialize_dt(r.started_at),
            "finished_at": _serialize_dt(r.finished_at),
            "stdout": r.stdout or "",
            "stderr": r.stderr or "",
            "return_value": r.return_value or "",
            "input_data": r.input_data or "",
        })

    # Version info
    version_number = None
    version_id = exc.version_id
    if version_id:
        v = db.query(JobVersion).filter(JobVersion.id == version_id).first()
        if v:
            version_number = v.version_number

    return {
        "id": exc.id, "job_id": exc.job_id,
        "job_name": job.name if job else "Deleted Job",
        "started_at": _serialize_dt(exc.started_at),
        "finished_at": _serialize_dt(exc.finished_at),
        "status": exc.status, "trigger": exc.trigger,
        "version_id": version_id,
        "version_number": version_number,
        "step_results": step_results,
    }


@app.get("/api/executions/{execution_id}/results")
def get_execution_results(execution_id: int, db: Session = Depends(get_db)):
    exc = db.query(Execution).filter(Execution.id == execution_id).first()
    if not exc:
        raise HTTPException(404, "Execution not found")

    results = (
        db.query(StepResult)
        .filter(StepResult.execution_id == execution_id)
        .order_by(StepResult.id)
        .all()
    )

    out = []
    for r in results:
        step = db.query(Step).filter(Step.id == r.step_id).first()
        out.append({
            "id": r.id, "step_id": r.step_id,
            "step_name": step.name if step else "Deleted Step",
            "status": r.status,
            "started_at": _serialize_dt(r.started_at),
            "finished_at": _serialize_dt(r.finished_at),
            "stdout": r.stdout or "",
            "stderr": r.stderr or "",
            "return_value": r.return_value or "",
            "input_data": r.input_data or "",
        })
    return out




# --- Versions ---

@app.get("/api/jobs/{job_id}/versions")
def list_versions(job_id: int, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")

    versions = (
        db.query(JobVersion)
        .filter(JobVersion.job_id == job_id)
        .order_by(JobVersion.version_number.desc())
        .all()
    )

    results = []
    for v in versions:
        step_count = db.query(VersionStep).filter(VersionStep.version_id == v.id).count()
        results.append({
            "id": v.id,
            "job_id": v.job_id,
            "version_number": v.version_number,
            "description": v.description or "",
            "created_at": _serialize_dt(v.created_at),
            "step_count": step_count,
            "is_current": v.id == job.current_version_id,
        })
    return results


@app.get("/api/versions/{version_id}")
def get_version(version_id: int, db: Session = Depends(get_db)):
    version = db.query(JobVersion).filter(JobVersion.id == version_id).first()
    if not version:
        raise HTTPException(404, "Version not found")

    vsteps = (
        db.query(VersionStep)
        .filter(VersionStep.version_id == version_id)
        .order_by(VersionStep.order)
        .all()
    )

    job = db.query(Job).filter(Job.id == version.job_id).first()

    return {
        "id": version.id,
        "job_id": version.job_id,
        "job_name": job.name if job else "Deleted Job",
        "version_number": version.version_number,
        "description": version.description or "",
        "created_at": _serialize_dt(version.created_at),
        "is_current": job.current_version_id == version.id if job else False,
        "steps": [
            {
                "id": vs.id,
                "name": vs.name,
                "order": vs.order,
                "script": vs.script,
                "mode": vs.mode,
                "timeout": vs.timeout,
            }
            for vs in vsteps
        ],
    }


@app.post("/api/versions/{version_id}/run")
def run_version(version_id: int, db: Session = Depends(get_db)):
    version = db.query(JobVersion).filter(JobVersion.id == version_id).first()
    if not version:
        raise HTTPException(404, "Version not found")

    job = db.query(Job).filter(Job.id == version.job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")

    # Run in background thread with specific version
    thread = threading.Thread(target=execute_job, args=(job.id, "manual", version_id))
    thread.start()
    return {"ok": True, "message": f"Job '{job.name}' v{version.version_number} triggered"}


@app.post("/api/versions/{version_id}/restore")
def restore_version(version_id: int, db: Session = Depends(get_db)):
    version = db.query(JobVersion).filter(JobVersion.id == version_id).first()
    if not version:
        raise HTTPException(404, "Version not found")

    job = db.query(Job).filter(Job.id == version.job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")

    # Get the version's steps
    vsteps = (
        db.query(VersionStep)
        .filter(VersionStep.version_id == version_id)
        .order_by(VersionStep.order)
        .all()
    )

    # Delete current live steps
    db.query(Step).filter(Step.job_id == job.id).delete()
    db.flush()

    # Recreate steps from version snapshot
    for vs in vsteps:
        step = Step(
            job_id=job.id,
            name=vs.name,
            order=vs.order,
            script=vs.script,
            mode=vs.mode,
            timeout=vs.timeout,
        )
        db.add(step)

    db.commit()

    # Create a new version for this restore action
    new_version = _create_version_if_changed(
        db, job.id,
        description=f"Restored from version {version.version_number}"
    )

    # If nothing changed (already identical), just point to the restored version
    if not new_version:
        job.current_version_id = version.id
        db.commit()

    return {"ok": True, "message": f"Restored version {version.version_number}"}


# --- Outputs ---

@app.get("/api/outputs")
def list_outputs():
    output_files = sorted(OUTPUT_DIR.glob("execution_*.json"), reverse=True)
    results = []
    for f in output_files:
        stat = f.stat()
        results.append({
            "filename": f.name,
            "size": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        })
    return results


@app.get("/api/outputs/{filename}")
def get_output(filename: str):
    filepath = OUTPUT_DIR / filename
    if not filepath.exists() or not filepath.name.startswith("execution_"):
        raise HTTPException(404, "Output not found")
    return FileResponse(filepath, media_type="application/json", filename=filename)


# --- Scheduler Status ---

@app.get("/api/scheduler/status")
def scheduler_status():
    return get_scheduler_status()


# --- Serve Frontend ---

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
def serve_index():
    return FileResponse(str(FRONTEND_DIR / "index.html"))

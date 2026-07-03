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
from backend.database import init_db, get_db, Job, Step, Execution, StepResult, utcnow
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
    }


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
    db.delete(step)
    db.commit()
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
    return {"ok": True}


# --- Manual Trigger ---

@app.post("/api/jobs/{job_id}/run")
def run_job(job_id: int, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(404, "Job not found")

    # Run in background thread
    thread = threading.Thread(target=execute_job, args=(job_id, "manual"))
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
    return [
        {
            "id": e.id, "job_id": e.job_id, "job_name": job.name,
            "started_at": _serialize_dt(e.started_at),
            "finished_at": _serialize_dt(e.finished_at),
            "status": e.status, "trigger": e.trigger,
        }
        for e in execs
    ]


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
        step = db.query(Step).filter(Step.id == r.step_id).first()
        step_results.append({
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

    return {
        "id": exc.id, "job_id": exc.job_id,
        "job_name": job.name if job else "Deleted Job",
        "started_at": _serialize_dt(exc.started_at),
        "finished_at": _serialize_dt(exc.finished_at),
        "status": exc.status, "trigger": exc.trigger,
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

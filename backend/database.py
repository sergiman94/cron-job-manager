import logging
from datetime import datetime, timezone
from sqlalchemy import (
    create_engine, Column, Integer, String, Text, Boolean,
    DateTime, ForeignKey, event, func
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship

from backend.config import DATABASE_URL

logger = logging.getLogger("cron-job-manager")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
    echo=False,
)

# Enable WAL mode and foreign keys for SQLite
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def utcnow():
    return datetime.now(timezone.utc)


class Job(Base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, default="")
    cron_expression = Column(String(100), nullable=False)
    enabled = Column(Boolean, default=True)
    store_outputs = Column(Boolean, default=False)
    current_version_id = Column(Integer, ForeignKey("job_versions.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    steps = relationship("Step", back_populates="job", cascade="all, delete-orphan", order_by="Step.order")
    executions = relationship("Execution", back_populates="job", cascade="all, delete-orphan")
    versions = relationship("JobVersion", back_populates="job", cascade="all, delete-orphan",
                            foreign_keys="JobVersion.job_id", order_by="JobVersion.version_number")
    current_version = relationship("JobVersion", foreign_keys=[current_version_id], post_update=True)


class Step(Base):
    __tablename__ = "steps"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    order = Column(Integer, nullable=False, default=0)
    script = Column(Text, default="")
    mode = Column(String(20), default="independent")  # "independent" or "chained"
    timeout = Column(Integer, default=300)  # seconds, default 5 min
    created_at = Column(DateTime(timezone=True), default=utcnow)

    job = relationship("Job", back_populates="steps")
    results = relationship("StepResult", back_populates="step", cascade="all, delete-orphan")


class JobVersion(Base):
    __tablename__ = "job_versions"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    version_number = Column(Integer, nullable=False)
    description = Column(Text, default="")
    created_at = Column(DateTime(timezone=True), default=utcnow)

    job = relationship("Job", back_populates="versions", foreign_keys=[job_id])
    version_steps = relationship("VersionStep", back_populates="version", cascade="all, delete-orphan",
                                 order_by="VersionStep.order")


class VersionStep(Base):
    __tablename__ = "version_steps"

    id = Column(Integer, primary_key=True, index=True)
    version_id = Column(Integer, ForeignKey("job_versions.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    order = Column(Integer, nullable=False, default=0)
    script = Column(Text, default="")
    mode = Column(String(20), default="independent")
    timeout = Column(Integer, default=300)

    version = relationship("JobVersion", back_populates="version_steps")


class Execution(Base):
    __tablename__ = "executions"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    version_id = Column(Integer, ForeignKey("job_versions.id", ondelete="SET NULL"), nullable=True)
    started_at = Column(DateTime(timezone=True), default=utcnow)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(20), default="pending")  # pending, running, completed, failed
    trigger = Column(String(20), default="manual")  # cron, manual

    job = relationship("Job", back_populates="executions")
    version = relationship("JobVersion")
    step_results = relationship("StepResult", back_populates="execution", cascade="all, delete-orphan")


class StepResult(Base):
    __tablename__ = "step_results"

    id = Column(Integer, primary_key=True, index=True)
    execution_id = Column(Integer, ForeignKey("executions.id", ondelete="CASCADE"), nullable=False)
    step_id = Column(Integer, ForeignKey("steps.id", ondelete="SET NULL"), nullable=True)
    step_name = Column(String(255), default="")
    status = Column(String(20), default="pending")
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    stdout = Column(Text, default="")
    stderr = Column(Text, default="")
    return_value = Column(Text, default="")
    input_data = Column(Text, default="")

    execution = relationship("Execution", back_populates="step_results")
    step = relationship("Step", back_populates="results")


def _migrate_db():
    """Handle schema migrations for existing databases."""
    import sqlite3
    from backend.config import DATABASE_URL

    # Extract the file path from the database URL
    db_path = DATABASE_URL.replace("sqlite:///", "")
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        # Check existing columns in each table
        def get_columns(table):
            cursor.execute(f"PRAGMA table_info({table})")
            return {row[1] for row in cursor.fetchall()}

        def table_exists(table):
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
            return cursor.fetchone() is not None

        # Add current_version_id to jobs if missing
        if table_exists("jobs"):
            job_cols = get_columns("jobs")
            if "current_version_id" not in job_cols:
                cursor.execute("ALTER TABLE jobs ADD COLUMN current_version_id INTEGER REFERENCES job_versions(id) ON DELETE SET NULL")
                logger.info("Migration: added current_version_id to jobs")

        # Add version_id to executions if missing
        if table_exists("executions"):
            exec_cols = get_columns("executions")
            if "version_id" not in exec_cols:
                cursor.execute("ALTER TABLE executions ADD COLUMN version_id INTEGER REFERENCES job_versions(id) ON DELETE SET NULL")
                logger.info("Migration: added version_id to executions")

        # Add step_name to step_results if missing
        if table_exists("step_results"):
            sr_cols = get_columns("step_results")
            if "step_name" not in sr_cols:
                cursor.execute("ALTER TABLE step_results ADD COLUMN step_name TEXT DEFAULT ''")
                logger.info("Migration: added step_name to step_results")

        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"Migration check skipped or failed: {e}")


def _bootstrap_versions():
    """Create initial version 1 for any jobs that have steps but no versions."""
    db = SessionLocal()
    try:
        jobs = db.query(Job).all()
        for job in jobs:
            version_count = db.query(JobVersion).filter(JobVersion.job_id == job.id).count()
            if version_count == 0:
                steps = db.query(Step).filter(Step.job_id == job.id).order_by(Step.order).all()
                if steps:
                    version = JobVersion(
                        job_id=job.id,
                        version_number=1,
                        description="Initial version",
                        created_at=utcnow(),
                    )
                    db.add(version)
                    db.flush()
                    for s in steps:
                        vs = VersionStep(
                            version_id=version.id,
                            name=s.name,
                            order=s.order,
                            script=s.script,
                            mode=s.mode,
                            timeout=s.timeout,
                        )
                        db.add(vs)
                    job.current_version_id = version.id
                    db.commit()
                    logger.info(f"Bootstrap: created version 1 for job {job.id} '{job.name}'")
    except Exception as e:
        logger.warning(f"Version bootstrap failed: {e}")
        db.rollback()
    finally:
        db.close()


def init_db():
    _migrate_db()
    Base.metadata.create_all(bind=engine)
    _bootstrap_versions()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

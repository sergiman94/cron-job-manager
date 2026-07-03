import subprocess
import sys
import tempfile
import os
import json
from dataclasses import dataclass
from typing import Optional


@dataclass
class ExecutionResult:
    stdout: str
    stderr: str
    return_value: str
    success: bool


def run_script(script: str, input_data: Optional[str] = None, timeout: int = 300) -> ExecutionResult:
    """
    Execute a Python script in an isolated subprocess.

    For chained steps, INPUT_DATA is injected as a variable containing
    the previous step's return value.
    """
    # Build the full script to execute
    full_script_lines = []

    # Inject INPUT_DATA if provided (for chained steps)
    if input_data is not None:
        # Pass input_data via environment variable to avoid escaping issues
        os.environ["__CRON_INPUT_DATA__"] = input_data
        full_script_lines.append("import os as __os__")
        full_script_lines.append("INPUT_DATA = __os__.environ.get('__CRON_INPUT_DATA__', '')")
        full_script_lines.append("del __os__")

    # Wrap the user script to capture the last expression value
    # We append a special block that tries to capture a return value
    full_script_lines.append("")
    full_script_lines.append("# --- User Script ---")
    full_script_lines.append(script)

    full_script = "\n".join(full_script_lines)

    # Write script to a temporary file
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
        f.write(full_script)
        script_path = f.name

    try:
        result = subprocess.run(
            [sys.executable, script_path],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=os.getcwd(),
        )

        stdout = result.stdout
        stderr = result.stderr
        success = result.returncode == 0

        # Try to extract return value: last non-empty line of stdout
        return_value = ""
        if stdout.strip():
            lines = stdout.strip().split("\n")
            return_value = lines[-1]

        return ExecutionResult(
            stdout=stdout,
            stderr=stderr,
            return_value=return_value,
            success=success,
        )

    except subprocess.TimeoutExpired:
        return ExecutionResult(
            stdout="",
            stderr=f"Script timed out after {timeout} seconds",
            return_value="",
            success=False,
        )
    except Exception as e:
        return ExecutionResult(
            stdout="",
            stderr=str(e),
            return_value="",
            success=False,
        )
    finally:
        os.unlink(script_path)
        # Clean up env var
        os.environ.pop("__CRON_INPUT_DATA__", None)

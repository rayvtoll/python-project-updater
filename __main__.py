from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from dataclasses import dataclass
import logging
import os
import subprocess
import time

from decouple import config

VALID_TEST_FAILURE_ACTIONS = {"abort", "freeze_only"}
DEFAULT_TEST_FAILURE_ACTION = "abort"

LOG_LEVEL = config("LOG_LEVEL", default="INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)

VENV = config("VENV")
logger.debug(f"VENV: {VENV}")

REQUIREMENTS_FILE = config("REQUIREMENTS_FILE")
logger.debug(f"REQUIREMENTS_FILE: {REQUIREMENTS_FILE}")

TARGET_BRANCH = config("TARGET_BRANCH")
logger.debug(f"TARGET_BRANCH: {TARGET_BRANCH}")

UPDATE_DIRECTORIES_FILE = config("UPDATE_DIRECTORIES_FILE")
logger.debug(f"UPDATE_DIRECTORIES_FILE: {UPDATE_DIRECTORIES_FILE}")


@dataclass(frozen=True)
class ProjectConfig:
    """Configuration for a single project directory."""

    directory: str
    on_test_failure: str = DEFAULT_TEST_FAILURE_ACTION


def load_projects(file_path: str) -> list[ProjectConfig]:
    """Load project directories and failure policies from a CSV file."""
    with open(file_path, "r", newline="") as f:
        lines = [
            line
            for line in f
            if line.strip() != "" and not line.lstrip().startswith("#")
        ]

    if not lines:
        return []

    reader = csv.DictReader(lines)
    if reader.fieldnames is None:
        return []

    fieldnames = [name.strip() for name in reader.fieldnames]
    if "directory" not in fieldnames:
        raise ValueError(f"Missing required 'directory' column in {file_path}")
    reader.fieldnames = fieldnames

    projects: list[ProjectConfig] = []
    for row_num, raw_row in enumerate(reader, start=2):
        row = {
            k: (v.strip() if v is not None else "")
            for k, v in raw_row.items()
            if k is not None
        }
        directory = row.get("directory", "")
        if not directory:
            continue

        action = (row.get("on_test_failure") or DEFAULT_TEST_FAILURE_ACTION).lower()
        if action not in VALID_TEST_FAILURE_ACTIONS:
            raise ValueError(
                f"Invalid on_test_failure '{action}' at row {row_num} in {file_path}; "
                f"expected one of: {', '.join(sorted(VALID_TEST_FAILURE_ACTIONS))}"
            )
        projects.append(ProjectConfig(directory=directory, on_test_failure=action))

    return projects


PROJECTS = load_projects(UPDATE_DIRECTORIES_FILE)
logger.debug(f"PROJECTS: {PROJECTS}")

RUN_GIT_PULL = config("RUN_GIT_PULL", cast=bool, default=True)
logger.debug(f"RUN_GIT_PULL: {RUN_GIT_PULL}")

MAX_WORKERS = config(
    "MAX_WORKERS",
    cast=int,
    default=max(1, min(len(PROJECTS), os.cpu_count() or 4)),
)
logger.debug(f"MAX_WORKERS: {MAX_WORKERS}")

GIT_TIMEOUT = config("GIT_TIMEOUT", cast=int, default=10)
logger.debug(f"GIT_TIMEOUT: {GIT_TIMEOUT}")


@dataclass
class UpdateResult:
    """Outcome of updating a single project directory."""

    directory: str
    status: str
    duration: float
    detail: str = ""


def run_command(
    cmd: list[str],
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command with captured output and raise on non-zero exit."""
    return subprocess.run(
        cmd,
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        cwd=cwd,
    )


def _extract_pytest_summary(exc: subprocess.CalledProcessError) -> str:
    """Extract a concise summary line from a failed pytest invocation."""
    stdout_lines = [line.strip() for line in (exc.stdout or "").splitlines() if line.strip()]
    if stdout_lines:
        summary = stdout_lines[-1].strip("= ")
        if summary:
            return summary

    stderr_lines = [line.strip() for line in (exc.stderr or "").splitlines() if line.strip()]
    if stderr_lines:
        return stderr_lines[-1]

    return f"exit code {exc.returncode}"


def _extract_error_reason(exc: Exception) -> str:
    """Extract a concise single-line reason from a subprocess or OS exception."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"timed out after {exc.timeout}s"
    if isinstance(exc, subprocess.CalledProcessError):
        output = (exc.stderr or exc.stdout or "").strip()
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        for line in lines:
            lower = line.lower()
            if lower.startswith("fatal:") or lower.startswith("error:"):
                return line
        return lines[-1] if lines else f"exit code {exc.returncode}"
    return str(exc)


def _format_error_detail(step: str, exc: Exception) -> str:
    """Format a concise single-line error description for a failed step."""
    return f"{step} failed: {_extract_error_reason(exc)}"


def update_project(project: ProjectConfig) -> UpdateResult:
    """Update virtual environment, run pytest, and update requirements.txt for one project."""
    start = time.monotonic()
    directory = project.directory
    requirements_file = os.path.join(directory, REQUIREMENTS_FILE)
    if not os.path.exists(requirements_file):
        return UpdateResult(
            directory,
            "skipped",
            time.monotonic() - start,
            f"requirements file not found: {REQUIREMENTS_FILE}",
        )

    venv_path = os.path.join(directory, VENV)
    python_bin = os.path.join(venv_path, "bin", "python")
    pip_bin = os.path.join(venv_path, "bin", "pip")
    step = ""
    pytest_failed_reason: str | None = None

    try:
        step = "check git connection"
        logger.debug(f"[{directory}] Checking git remote connection")
        git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        try:
            run_command(
                ["git", "-C", directory, "ls-remote", "--heads"],
                timeout=GIT_TIMEOUT,
                env=git_env,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            return UpdateResult(
                directory,
                "skipped",
                time.monotonic() - start,
                f"no git remote connection: {_extract_error_reason(exc)}",
            )

        step = f"git checkout {TARGET_BRANCH}"
        logger.debug(f"[{directory}] Checking out {TARGET_BRANCH}")
        try:
            run_command(["git", "-C", directory, "checkout", TARGET_BRANCH])
        except subprocess.CalledProcessError as exc:
            return UpdateResult(
                directory,
                "skipped",
                time.monotonic() - start,
                f"could not switch to branch '{TARGET_BRANCH}': {_extract_error_reason(exc)}",
            )

        if RUN_GIT_PULL:
            step = "git pull"
            logger.debug(f"[{directory}] Pulling latest changes")
            run_command(["git", "-C", directory, "pull"])

        step = "remove venv"
        logger.debug(f"[{directory}] Removing old virtual environment at: {venv_path}")
        run_command(["rm", "-rf", venv_path])

        step = "create venv"
        logger.debug(f"[{directory}] Creating new virtual environment at: {venv_path}")
        run_command(["python3.15", "-m", "venv", venv_path])

        step = "upgrade pip"
        logger.debug(f"[{directory}] Upgrading pip in virtual environment at: {venv_path}")
        run_command([pip_bin, "install", "--upgrade", "pip"])

        step = "install dependencies"
        logger.debug(f"[{directory}] Installing dependencies from: {requirements_file}")
        run_command([pip_bin, "install", "-r", requirements_file, "--no-cache-dir"])

        step = "run pytest"
        logger.debug(f"[{directory}] Running unit tests with pytest")
        try:
            run_command([python_bin, "-m", "pytest"], cwd=directory)
        except subprocess.CalledProcessError as exc:
            pytest_failed_reason = _extract_pytest_summary(exc)
            logger.debug(
                f"[{directory}] pytest failed (policy={project.on_test_failure}): {pytest_failed_reason}\n"
                f"{(exc.stdout or '').strip()}\n{(exc.stderr or '').strip()}".strip()
            )
            if project.on_test_failure == "abort":
                return UpdateResult(
                    directory,
                    "tests_failed",
                    time.monotonic() - start,
                    f"aborted: {pytest_failed_reason}",
                )

        step = "freeze dependencies"
        logger.debug(f"[{directory}] Freezing installed dependencies to: {directory}/requirements.txt")
        freeze_result = run_command([pip_bin, "freeze"])
        with open(os.path.join(directory, "requirements.txt"), "w") as f:
            f.write(freeze_result.stdout)

        if pytest_failed_reason is not None:
            return UpdateResult(
                directory,
                "tests_failed",
                time.monotonic() - start,
                f"requirements.txt frozen (not committed/pushed): {pytest_failed_reason}",
            )

        step = "git add requirements.txt"
        run_command(["git", "-C", directory, "add", "requirements.txt"])

        step = "git diff"
        diff = subprocess.run(
            ["git", "-C", directory, "diff", "--cached", "--quiet"],
            capture_output=True,
            text=True,
        )
        if diff.returncode == 0:
            return UpdateResult(directory, "unchanged", time.monotonic() - start)
        if diff.returncode != 1:
            raise subprocess.CalledProcessError(
                diff.returncode,
                diff.args,
                output=diff.stdout,
                stderr=diff.stderr,
            )

        step = "git commit"
        logger.debug(f"[{directory}] Committing updated requirements.txt")
        run_command(["git", "-C", directory, "commit", "-m", "Update requirements.txt"])

        step = "git push"
        logger.debug(f"[{directory}] Pushing updated requirements.txt")
        run_command(["git", "-C", directory, "push"])

        return UpdateResult(directory, "updated", time.monotonic() - start)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        return UpdateResult(
            directory,
            "failed",
            time.monotonic() - start,
            _format_error_detail(step, exc),
        )


def main():
    if not PROJECTS:
        logger.warning("No directories configured for update.")
        return

    total_start = time.monotonic()
    workers = max(1, min(MAX_WORKERS, len(PROJECTS)))
    logger.info(f"Updating {len(PROJECTS)} projects with {workers} workers...")

    counts = {
        "updated": 0,
        "unchanged": 0,
        "skipped": 0,
        "tests_failed": 0,
        "failed": 0,
    }
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(update_project, project): project
            for project in PROJECTS
        }
        for future in as_completed(futures):
            result = future.result()
            counts[result.status] += 1
            suffix = f" - {result.detail}" if result.detail else ""
            if result.status == "failed":
                log_fn = logger.error
            elif result.status == "tests_failed":
                log_fn = logger.warning
            else:
                log_fn = logger.info
            log_fn(
                f"[{result.status.upper()}] {result.directory} ({result.duration:.1f}s){suffix}"
            )

    total_elapsed = time.monotonic() - total_start
    logger.info(
        "Done in %.1fs: %d updated, %d unchanged, %d skipped, %d tests_failed, %d failed",
        total_elapsed,
        counts["updated"],
        counts["unchanged"],
        counts["skipped"],
        counts["tests_failed"],
        counts["failed"],
    )


if __name__ == "__main__":
    main()

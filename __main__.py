from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import logging
import os
import subprocess
import time

from decouple import config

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

with open(UPDATE_DIRECTORIES_FILE, "r") as f:
    UPDATE_DIRECTORIES = [
        line
        for line in f.read().splitlines()
        if not line.startswith("#") and line.strip() != ""
    ]
logger.debug(f"UPDATE_DIRECTORIES: {UPDATE_DIRECTORIES}")

RUN_GIT_PULL = config("RUN_GIT_PULL", cast=bool, default=True)
logger.debug(f"RUN_GIT_PULL: {RUN_GIT_PULL}")

MAX_WORKERS = config(
    "MAX_WORKERS",
    cast=int,
    default=max(1, min(len(UPDATE_DIRECTORIES), os.cpu_count() or 4)),
)
logger.debug(f"MAX_WORKERS: {MAX_WORKERS}")


@dataclass
class UpdateResult:
    """Outcome of updating a single project directory."""

    directory: str
    status: str
    duration: float
    detail: str = ""


def run_command(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a command with captured output and raise on non-zero exit."""
    return subprocess.run(cmd, check=True, capture_output=True, text=True)


def _format_error_detail(step: str, exc: Exception) -> str:
    """Format a concise single-line error description for a failed step."""
    if isinstance(exc, subprocess.CalledProcessError):
        output = (exc.stderr or exc.stdout or "").strip()
        last_line = output.splitlines()[-1] if output else f"exit code {exc.returncode}"
        return f"{step} failed: {last_line}"
    return f"{step} failed: {exc}"


def update_project(directory: str) -> UpdateResult:
    """Update virtual environment, dependencies, and requirements.txt for one project."""
    start = time.monotonic()
    requirements_file = os.path.join(directory, REQUIREMENTS_FILE)
    if not os.path.exists(requirements_file):
        return UpdateResult(
            directory,
            "skipped",
            time.monotonic() - start,
            f"requirements file not found: {REQUIREMENTS_FILE}",
        )

    venv_path = os.path.join(directory, VENV)
    pip_bin = os.path.join(venv_path, "bin", "pip")
    step = ""

    try:
        step = f"git checkout {TARGET_BRANCH}"
        logger.debug(f"[{directory}] Checking out {TARGET_BRANCH}")
        run_command(["git", "-C", directory, "checkout", TARGET_BRANCH])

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

        step = "freeze dependencies"
        logger.debug(f"[{directory}] Freezing installed dependencies to: {directory}/requirements.txt")
        freeze_result = run_command([pip_bin, "freeze"])
        with open(os.path.join(directory, "requirements.txt"), "w") as f:
            f.write(freeze_result.stdout)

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
    except (subprocess.CalledProcessError, OSError) as exc:
        return UpdateResult(
            directory,
            "failed",
            time.monotonic() - start,
            _format_error_detail(step, exc),
        )


def main():
    if not UPDATE_DIRECTORIES:
        logger.warning("No directories configured for update.")
        return

    total_start = time.monotonic()
    workers = max(1, min(MAX_WORKERS, len(UPDATE_DIRECTORIES)))
    logger.info(f"Updating {len(UPDATE_DIRECTORIES)} projects with {workers} workers...")

    counts = {"updated": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(update_project, directory): directory
            for directory in UPDATE_DIRECTORIES
        }
        for future in as_completed(futures):
            result = future.result()
            counts[result.status] += 1
            suffix = f" - {result.detail}" if result.detail else ""
            log_fn = logger.error if result.status == "failed" else logger.info
            log_fn(
                f"[{result.status.upper()}] {result.directory} ({result.duration:.1f}s){suffix}"
            )

    total_elapsed = time.monotonic() - total_start
    logger.info(
        "Done in %.1fs: %d updated, %d unchanged, %d skipped, %d failed",
        total_elapsed,
        counts["updated"],
        counts["unchanged"],
        counts["skipped"],
        counts["failed"],
    )


if __name__ == "__main__":
    main()

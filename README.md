# Python project updater

## Why this project
I would like to update every project on a weekly to eventually daily basis. Let's automate this process!

## How to setup
1. Create a CSV file `update_directories.csv` with columns `directory,on_test_failure` listing each Python project directory and what to do if `pytest` fails (lines starting with `#` are ignored):
    ```csv
    directory,on_test_failure
    /path/to/project-a,abort
    /path/to/project-b,freeze_only
    ```
   - `abort` (default if left blank): stop updating that project without freezing, committing, or pushing `requirements.txt`.
   - `freeze_only`: freeze `requirements.txt` locally so you can inspect/fix failing tests manually, without committing or pushing.
2. Create a file `.env` containing the following rows:    
    ```
    TARGET_BRANCH=main
    VENV=.venv
    UPDATE_DIRECTORIES_FILE=update_directories.csv
    REQUIREMENTS_FILE=dev-requirements.txt
    ```

   Optional `.env` variables:
   - `RUN_GIT_PULL` (default: `True`): whether to run `git pull` before updating dependencies.
   - `MAX_WORKERS` (default: CPU count, capped at the number of projects): number of projects to update in parallel.
   - `LOG_LEVEL` (default: `INFO`): set to `DEBUG` for verbose per-step logging.
   - `GIT_TIMEOUT` (default: `10`): timeout in seconds when checking git remote connectivity before updating a project.

## How to run
```
# first run
python -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt --no-cache-dir

# every run
.venv/bin/python .
```
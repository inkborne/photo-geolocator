# Contributing

## Before contributing

- Read `DISCLAIMER.md`.
- Process only photos and data you are authorized to use.
- Never commit API keys, personal photos, run records, browser profiles or exact
  private locations.
- Remove personal information from screenshots and evidence reports.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m playwright install chromium
```

## Verification

```powershell
.venv\Scripts\python.exe -m compileall -q app tests run.py run_checks.py
.venv\Scripts\python.exe run_checks.py
```

The tests under `tests/` are self-checking modules driven by `run_checks.py`.

## Pull requests

- Keep changes focused and explain the user-visible behavior.
- Add regression coverage when changing pipeline, ranking, networking or UI behavior.
- Run the full self-check suite.
- Keep `data/`, `dist/`, `build/`, temporary run directories and credentials out
  of commits.

Contributions are accepted under the repository's MIT license.

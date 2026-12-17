# Local testing

This package-level guide covers the provider tests under `integrations/runfuel/tests`. The repository root has additional RunFuel API, Garmin analysis, Android and integration tests.

## Requirements

- Python 3.12
- Git
- Network access to install Python packages

The mocked tests do not require live Garmin or MyFitnessPal credentials, Redis, or production secrets.

## macOS / Linux

From the repository root:

```bash
cd integrations/runfuel
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
python -m compileall -q src
python -m pytest -q
```

## Windows PowerShell

From the repository root:

```powershell
Set-Location integrations/runfuel
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
python -m compileall -q src
python -m pytest -q
```

## Repository-level checks

From the repository root, install the root requirements and run:

```bash
python -m unittest discover -s tests -v
python -m pytest tests/test_garmin_analysis.py tests/test_garmin_plan_compare.py -q
```

GitHub Actions runs both the root tests and this provider package's tests. A passing mocked suite is not live-provider acceptance. Test actual Garmin and MyFitnessPal logins, reads and writes only with the appropriate account authorization and explicit approval for mutations.

Do not change production settings or the public repository as part of feature-branch development.
